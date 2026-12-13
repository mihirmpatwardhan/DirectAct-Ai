"""MemoryService — persistent, user-isolated browser-activity memory.

Records only tasks the user asked DirectAct to perform. Every read filters by
user_id. Sensitive values are redacted before storage. Results are labelled
with provenance so answers can distinguish remembered, verified, observed and
user-provided information (see .directact/UNIVERSAL_MEMORY_SPEC.md).
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Iterable, Optional
from urllib.parse import urlparse

from sqlalchemy import delete, select, text, or_

from app.core import database
from app.models.memory import ArtifactReference, BrowserTask, MemoryRecord, TaskEvent
from app.services.memory_redaction import redact, redact_obj

logger = logging.getLogger(__name__)

EVENT_KINDS = {
    "requested", "planned", "executed", "verified", "failed", "navigation", "extracted",
    "intervention", "user_response", "user_decision", "checkpoint", "outcome", "resumed", "artifact",
}
CATEGORIES = {"conversation", "task", "artifact", "knowledge", "decision", "execution"}
PROVENANCE = {"observed", "verified", "user_provided", "agent_summary"}
UNFINISHED = ("running", "waiting", "terminated", "failed", "cancelled")

_STOPWORDS = set("""a an the and or of to in on for with at by from is are was were be been it this that these those
i me my we our you your what which who whom when where why how did do does done about please can could would should
show tell find give get last previous earlier yesterday today ago time task tasks again""".split())


def _host(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    try:
        h = urlparse(url).hostname
    except ValueError:
        return None
    return h.lower().removeprefix("www.") if h else None


def _session():
    return database.AsyncSessionLocal()


@dataclass
class SearchHit:
    kind: str                # "task" | "memory"
    id: str
    title: str
    snippet: str
    category: str
    provenance: str
    status: Optional[str]
    source_url: Optional[str]
    task_id: Optional[str]
    created_at: datetime
    score: float = 0.0
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        d = self.__dict__.copy()
        d["created_at"] = self.created_at.isoformat() + "Z"
        return d


class MemoryService:
    # ── tasks ──────────────────────────────────────────────────────────────
    async def start_task(self, *, task_id: str, user_id: str, session_id: str, instruction: str,
                         url: Optional[str] = None, resumed_from: Optional[str] = None) -> None:
        async with _session() as db:
            existing = await db.get(BrowserTask, task_id)
            if existing is None:
                db.add(BrowserTask(
                    id=task_id, user_id=user_id, session_id=session_id, instruction=redact(instruction),
                    status="running", sites=[h for h in [_host(url)] if h], checkpoint={},
                    resumed_from=resumed_from,
                ))
            db.add(TaskEvent(task_id=task_id, user_id=user_id, kind="requested",
                             summary=redact(instruction)[:2000], url=url, data={}))
            await db.commit()

    async def set_status(self, task_id: str, status: str, *, error: Optional[str] = None) -> None:
        async with _session() as db:
            row = await db.get(BrowserTask, task_id)
            if row is None:
                return
            row.status = status
            row.updated_at = datetime.utcnow()
            if error:
                row.error = redact(error)[:2000]
            if status in ("completed", "failed", "terminated", "cancelled"):
                row.completed_at = datetime.utcnow()
            await db.commit()

    async def add_event(self, task_id: str, user_id: str, kind: str, summary: str, *,
                        url: Optional[str] = None, data: Optional[dict] = None) -> None:
        if kind not in EVENT_KINDS:
            raise ValueError(f"unknown event kind {kind}")
        async with _session() as db:
            row = await db.get(BrowserTask, task_id)
            if row is None or row.user_id != user_id:
                return
            db.add(TaskEvent(task_id=task_id, user_id=user_id, kind=kind, summary=redact(summary)[:4000],
                             url=redact(url) if url else None, data=redact_obj(data or {})))
            host = _host(url)
            if host and host not in (row.sites or []):
                row.sites = [*(row.sites or []), host][-20:]
            if url and kind in ("navigation", "executed", "verified", "checkpoint"):
                row.final_url = redact(url)
            row.updated_at = datetime.utcnow()
            await db.commit()

    async def save_checkpoint(self, task_id: str, user_id: str, checkpoint: dict) -> None:
        """Persist the resumable position. Never erased by timeout/cancel."""
        async with _session() as db:
            row = await db.get(BrowserTask, task_id)
            if row is None or row.user_id != user_id:
                return
            merged = dict(row.checkpoint or {})
            merged.update(redact_obj(checkpoint))
            row.checkpoint = merged
            url = checkpoint.get("url")
            if url:
                row.final_url = redact(url)
                host = _host(url)
                if host and host not in (row.sites or []):
                    row.sites = [*(row.sites or []), host][-20:]
            row.updated_at = datetime.utcnow()
            await db.commit()

    async def finish_task(self, task_id: str, user_id: str, *, status: str, summary: Optional[str],
                          verified: bool, final_url: Optional[str] = None,
                          extracted: Optional[Iterable[str]] = None) -> None:
        """Record the outcome. ``verified`` must come from the agent's own
        verification — an unverified summary is stored as agent_summary."""
        async with _session() as db:
            row = await db.get(BrowserTask, task_id)
            if row is None or row.user_id != user_id:
                return
            row.status = status
            row.verified = 1 if (verified and status == "completed") else 0
            row.outcome_summary = redact(summary)[:4000] if summary else None
            if final_url:
                row.final_url = redact(final_url)
            row.completed_at = row.updated_at = datetime.utcnow()
            db.add(TaskEvent(task_id=task_id, user_id=user_id, kind="outcome",
                             summary=redact(summary or status)[:4000], url=row.final_url,
                             data={"status": status, "verified": bool(row.verified)}))
            await db.commit()
            session_id = row.session_id
        if summary:
            await self.add_memory(
                user_id=user_id, category="task", title=f"Task: {row.instruction[:180]}",
                content=f"Request: {row.instruction}\nStatus: {status}\nResult: {summary}",
                provenance="verified" if row.verified else "agent_summary",
                source_url=row.final_url, task_id=task_id, session_id=session_id,
            )
        for item in extracted or []:
            await self.add_memory(user_id=user_id, category="knowledge", title=item[:180], content=item,
                                  provenance="observed", source_url=row.final_url, task_id=task_id,
                                  session_id=session_id)

    async def set_execution_mode(self, task_id: str, mode: str) -> None:
        from app.services.execution_mode import normalize_mode
        async with _session() as db:
            row = await db.get(BrowserTask, task_id)
            if row is None:
                return
            row.execution_mode = row.environment = normalize_mode(mode)
            await db.commit()

    async def set_environment(self, task_id: str, environment: str, apps: Optional[list] = None) -> None:
        from app.services.execution_mode import normalize_mode
        async with _session() as db:
            row = await db.get(BrowserTask, task_id)
            if row is None:
                return
            row.execution_mode = row.environment = normalize_mode(environment)
            if apps:
                row.apps = list(dict.fromkeys([*(row.apps or []), *[str(a)[:120] for a in apps]]))[:10]
            await db.commit()

    async def mark_resumed(self, new_task_id: str, old_task_id: str, user_id: str) -> None:
        """Link a continuation to the task it resumes; the old task stops being 'unfinished'."""
        async with _session() as db:
            old = await db.get(BrowserTask, old_task_id)
            new = await db.get(BrowserTask, new_task_id)
            if old is None or old.user_id != user_id:
                return
            old.status = "resumed"
            old.updated_at = datetime.utcnow()
            db.add(TaskEvent(task_id=old_task_id, user_id=user_id, kind="resumed",
                             summary=f"Continued as task {new_task_id}", data={"continued_by": new_task_id}))
            if new is not None and new.user_id == user_id:
                new.resumed_from = old_task_id
                new.checkpoint = {**(old.checkpoint or {}), **(new.checkpoint or {})}
                db.add(TaskEvent(task_id=new_task_id, user_id=user_id, kind="resumed",
                                 summary=f"Continuing earlier task {old_task_id}", data={"resumed_from": old_task_id}))
            await db.commit()

    # ── memory records ─────────────────────────────────────────────────────
    async def add_memory(self, *, user_id: str, category: str, title: str, content: str,
                         provenance: str = "observed", source_url: Optional[str] = None,
                         task_id: Optional[str] = None, session_id: Optional[str] = None,
                         meta: Optional[dict] = None) -> str:
        if category not in CATEGORIES:
            raise ValueError(f"unknown category {category}")
        if provenance not in PROVENANCE:
            raise ValueError(f"unknown provenance {provenance}")
        # Trust is derived from provenance by code, never from the content: text that came from a
        # website or document stays "external" forever and can't become a user preference.
        trust = {"user_provided": "user", "verified": "agent_verified", "agent_summary": "agent_unverified",
                 "observed": "external"}[provenance]
        origin = None
        if source_url:
            from urllib.parse import urlsplit
            origin = (urlsplit(source_url).hostname or None)
        full_meta = {**redact_obj(meta or {}), "trust": trust, "origin": origin,
                     "verified": provenance == "verified", "user_confirmed": provenance == "user_provided"}
        rec = MemoryRecord(user_id=user_id, category=category, provenance=provenance,
                           title=redact(title)[:500], content=redact(content)[:20000],
                           source_url=redact(source_url) if source_url else None,
                           task_id=task_id, session_id=session_id, meta=full_meta)
        async with _session() as db:
            db.add(rec)
            await db.flush()
            await self._fts_insert(db, rec)
            await db.commit()
            return rec.id

    async def _fts_insert(self, db, rec: MemoryRecord) -> None:
        try:
            await db.execute(text("INSERT INTO memory_fts(record_id, user_id, title, content) VALUES (:i,:u,:t,:c)"),
                             {"i": rec.id, "u": rec.user_id, "t": rec.title, "c": rec.content})
        except Exception:
            pass

    async def _fts_delete(self, db, ids: list[str]) -> None:
        if not ids:
            return
        try:
            for i in ids:
                await db.execute(text("DELETE FROM memory_fts WHERE record_id = :i"), {"i": i})
        except Exception:
            pass

    async def add_artifact(self, *, user_id: str, task_id: Optional[str], kind: str, filename: str,
                           source_url: Optional[str], storage_path: Optional[str], sha256: Optional[str],
                           size: Optional[int], mime: Optional[str], page_count: Optional[int],
                           summary: Optional[str]) -> str:
        art = ArtifactReference(user_id=user_id, task_id=task_id, kind=kind, filename=filename[:500],
                                source_url=redact(source_url) if source_url else None,
                                storage_path=storage_path, sha256=sha256, size=size, mime=mime,
                                page_count=page_count, summary=redact(summary) if summary else None)
        async with _session() as db:
            db.add(art)
            await db.commit()
            return art.id

    async def record_artifact(self, *, task_id: str, user_id: str, session_id: Optional[str], artifact: dict) -> str:
        """Store a document/download reference plus its page-tagged text as knowledge."""
        content = artifact.get("content") or ""
        title = artifact.get("title") or artifact.get("filename") or "document"
        art_id = await self.add_artifact(
            user_id=user_id, task_id=task_id, kind=artifact.get("kind") or "document",
            filename=artifact.get("filename") or "document", source_url=artifact.get("source_url"),
            storage_path=artifact.get("storage_path"), sha256=artifact.get("sha256"), size=artifact.get("size"),
            mime=artifact.get("mime"), page_count=artifact.get("page_count"), summary=content[:500] or None)
        await self.add_event(task_id, user_id, "artifact",
                             f"{artifact.get('kind')}: {artifact.get('filename')} "
                             f"({artifact.get('page_count') or '?'} page(s))",
                             url=artifact.get("source_url"),
                             data={"artifact_id": art_id, "filename": artifact.get("filename"),
                                   "page_count": artifact.get("page_count"), "sha256": artifact.get("sha256")})
        if content:
            await self.add_memory(user_id=user_id, category="artifact", title=f"Document: {title}"[:500],
                                  content=content, provenance="observed", source_url=artifact.get("source_url"),
                                  task_id=task_id, session_id=session_id,
                                  meta={"artifact_id": art_id, "page_count": artifact.get("page_count")})
        return art_id

    async def list_artifacts(self, user_id: str, limit: int = 200) -> list[dict]:
        """Documents and downloads of this user, newest first, with their task's request."""
        async with _session() as db:
            rows = (await db.execute(
                select(ArtifactReference, BrowserTask.instruction)
                .join(BrowserTask, BrowserTask.id == ArtifactReference.task_id, isouter=True)
                .where(ArtifactReference.user_id == user_id)
                .order_by(ArtifactReference.created_at.desc()).limit(min(max(limit, 1), 500)))).all()
        out = []
        for art, instruction in rows:
            d = artifact_to_dict(art)
            d["task_id"] = art.task_id
            d["task_instruction"] = instruction
            out.append(d)
        return out

    async def artifact_detail(self, user_id: str, artifact_id: str) -> Optional[dict]:
        """One artifact plus the page-tagged text DirectAct extracted from it (if any)."""
        async with _session() as db:
            art = await db.get(ArtifactReference, artifact_id)
            if art is None or art.user_id != user_id:
                return None
            recs = (await db.execute(select(MemoryRecord).where(
                MemoryRecord.user_id == user_id, MemoryRecord.category == "artifact",
                MemoryRecord.task_id == art.task_id))).scalars().all()
            task = await db.get(BrowserTask, art.task_id) if art.task_id else None
        content = next((r.content for r in recs if (r.meta or {}).get("artifact_id") == artifact_id), None)
        d = artifact_to_dict(art)
        d.update(task_id=art.task_id, task_instruction=task.instruction if task else None, content=content)
        return d

    async def get_artifact(self, user_id: str, artifact_id: str) -> Optional[ArtifactReference]:
        async with _session() as db:
            art = await db.get(ArtifactReference, artifact_id)
            return art if art is not None and art.user_id == user_id else None

    # ── queries (always user-scoped) ───────────────────────────────────────
    async def list_tasks(self, user_id: str, *, limit: int = 50, status: Optional[str] = None,
                         since: Optional[datetime] = None) -> list[BrowserTask]:
        async with _session() as db:
            q = select(BrowserTask).where(BrowserTask.user_id == user_id)
            if status:
                q = q.where(BrowserTask.status == status)
            if since:
                q = q.where(BrowserTask.created_at >= since)
            q = q.order_by(BrowserTask.created_at.desc()).limit(min(max(limit, 1), 500))
            return list((await db.execute(q)).scalars())

    async def get_task(self, user_id: str, task_id: str) -> Optional[dict]:
        async with _session() as db:
            row = await db.get(BrowserTask, task_id)
            if row is None or row.user_id != user_id:
                return None
            events = (await db.execute(select(TaskEvent).where(TaskEvent.task_id == task_id)
                                       .order_by(TaskEvent.created_at))).scalars().all()
            arts = (await db.execute(select(ArtifactReference).where(
                ArtifactReference.task_id == task_id, ArtifactReference.user_id == user_id))).scalars().all()
            return {"task": task_to_dict(row), "events": [event_to_dict(e) for e in events],
                    "artifacts": [artifact_to_dict(a) for a in arts]}

    async def unfinished_tasks(self, user_id: str, *, limit: int = 10) -> list[BrowserTask]:
        async with _session() as db:
            q = (select(BrowserTask).where(BrowserTask.user_id == user_id, BrowserTask.status.in_(UNFINISHED))
                 .order_by(BrowserTask.updated_at.desc()).limit(limit))
            return list((await db.execute(q)).scalars())

    async def search(self, user_id: str, query: str, *, limit: int = 10,
                     since: Optional[datetime] = None) -> list[SearchHit]:
        terms = [t for t in re.findall(r"[\w.-]+", (query or "").lower()) if t not in _STOPWORDS and len(t) > 1]
        hits: dict[str, SearchHit] = {}
        async with _session() as db:
            # memory records — FTS5 first, LIKE fallback
            rec_ids: list[str] = []
            if terms:
                fts_q = " OR ".join('"' + t.replace('"', "") + '"' for t in terms[:12])
                try:
                    res = await db.execute(text(
                        "SELECT record_id, bm25(memory_fts) AS s FROM memory_fts "
                        "WHERE memory_fts MATCH :q AND user_id = :u ORDER BY s LIMIT :n"),
                        {"q": fts_q, "u": user_id, "n": limit * 3})
                    rec_ids = [r[0] for r in res]
                except Exception:
                    rec_ids = []
            q = select(MemoryRecord).where(MemoryRecord.user_id == user_id)
            if rec_ids:
                q = q.where(MemoryRecord.id.in_(rec_ids))
            elif terms:
                q = q.where(or_(*[MemoryRecord.content.ilike(f"%{t}%") for t in terms],
                                *[MemoryRecord.title.ilike(f"%{t}%") for t in terms]))
            if since:
                q = q.where(MemoryRecord.created_at >= since)
            for rec in (await db.execute(q.order_by(MemoryRecord.created_at.desc()).limit(limit * 3))).scalars():
                score = _score(terms, f"{rec.title} {rec.content} {rec.source_url or ''}")
                if terms and score == 0:
                    continue
                hits[rec.id] = SearchHit("memory", rec.id, rec.title, _snippet(rec.content, terms), rec.category,
                                         rec.provenance, None, rec.source_url, rec.task_id, rec.created_at, score,
                                         {"trust": (rec.meta or {}).get("trust", "external")})
            # tasks — instruction / outcome / sites
            tq = select(BrowserTask).where(BrowserTask.user_id == user_id)
            if since:
                tq = tq.where(BrowserTask.created_at >= since)
            if terms:
                tq = tq.where(or_(*[BrowserTask.instruction.ilike(f"%{t}%") for t in terms],
                                  *[BrowserTask.outcome_summary.ilike(f"%{t}%") for t in terms],
                                  *[BrowserTask.final_url.ilike(f"%{t}%") for t in terms]))
            for t in (await db.execute(tq.order_by(BrowserTask.created_at.desc()).limit(limit * 3))).scalars():
                hay = f"{t.instruction} {t.outcome_summary or ''} {t.final_url or ''} {' '.join(t.sites or [])}"
                score = _score(terms, hay) + 0.5
                key = f"task:{t.id}"
                hits[key] = SearchHit("task", t.id, t.instruction[:200], (t.outcome_summary or "")[:400], "task",
                                      "verified" if t.verified else "agent_summary", t.status, t.final_url, t.id,
                                      t.created_at, score, {"sites": t.sites or [], "checkpoint": t.checkpoint or {}})
        ordered = sorted(hits.values(), key=lambda h: (h.score, h.created_at), reverse=True)
        # drop task-summary memory records duplicated by their task hit
        task_ids = {h.id for h in ordered if h.kind == "task"}
        ordered = [h for h in ordered if not (h.kind == "memory" and h.category == "task" and h.task_id in task_ids)]
        return ordered[:limit]

    # ── deletion / retention ───────────────────────────────────────────────
    async def delete_task(self, user_id: str, task_id: str) -> bool:
        async with _session() as db:
            row = await db.get(BrowserTask, task_id)
            if row is None or row.user_id != user_id:
                return False
            mem_ids = [r for r in (await db.execute(select(MemoryRecord.id).where(
                MemoryRecord.task_id == task_id, MemoryRecord.user_id == user_id))).scalars()]
            await self._fts_delete(db, mem_ids)
            await db.execute(delete(MemoryRecord).where(MemoryRecord.task_id == task_id, MemoryRecord.user_id == user_id))
            paths = [a.storage_path for a in (await db.execute(select(ArtifactReference).where(
                ArtifactReference.task_id == task_id, ArtifactReference.user_id == user_id))).scalars()]
            await db.execute(delete(ArtifactReference).where(ArtifactReference.task_id == task_id,
                                                             ArtifactReference.user_id == user_id))
            await db.execute(delete(TaskEvent).where(TaskEvent.task_id == task_id))
            await db.delete(row)
            await db.commit()
        for p in paths:
            _safe_unlink(p)
        return True

    async def delete_memory(self, user_id: str, memory_id: str) -> bool:
        async with _session() as db:
            rec = await db.get(MemoryRecord, memory_id)
            if rec is None or rec.user_id != user_id:
                return False
            await self._fts_delete(db, [memory_id])
            await db.delete(rec)
            await db.commit()
            return True

    async def delete_all(self, user_id: str) -> int:
        tasks = [t.id for t in await self.list_tasks(user_id, limit=500)]
        n = 0
        while tasks:
            for tid in tasks:
                n += int(await self.delete_task(user_id, tid))
            tasks = [t.id for t in await self.list_tasks(user_id, limit=500)]
        async with _session() as db:
            ids = [r for r in (await db.execute(select(MemoryRecord.id).where(MemoryRecord.user_id == user_id))).scalars()]
            await self._fts_delete(db, ids)
            await db.execute(delete(MemoryRecord).where(MemoryRecord.user_id == user_id))
            paths = [a.storage_path for a in (await db.execute(select(ArtifactReference).where(
                ArtifactReference.user_id == user_id))).scalars()]
            await db.execute(delete(ArtifactReference).where(ArtifactReference.user_id == user_id))
            await db.commit()
        for p in paths:
            _safe_unlink(p)
        return n

    async def apply_retention(self, user_id: str, days: int) -> int:
        cutoff = datetime.utcnow() - timedelta(days=max(days, 1))
        old = [t.id for t in await self.list_tasks(user_id, limit=500) if t.created_at < cutoff]
        for tid in old:
            await self.delete_task(user_id, tid)
        return len(old)


def _score(terms: list[str], hay: str) -> float:
    if not terms:
        return 1.0
    hay = hay.lower()
    return float(sum(1 for t in terms if t in hay))


def _snippet(content: str, terms: list[str], width: int = 300) -> str:
    low = content.lower()
    pos = min([low.find(t) for t in terms if t in low] or [0])
    start = max(0, pos - width // 3)
    return ("…" if start else "") + content[start:start + width] + ("…" if start + width < len(content) else "")


def _safe_unlink(path: Optional[str]) -> None:
    if not path:
        return
    from app.core.config import settings
    root = os.path.realpath(os.path.join(os.path.expanduser(settings.browser_data_dir), "artifacts"))
    real = os.path.realpath(path)
    if real.startswith(root + os.sep) and os.path.isfile(real):
        try:
            os.remove(real)
        except OSError:
            logger.warning("Could not delete artifact file %s", real)


def task_to_dict(t: BrowserTask) -> dict:
    return {"id": t.id, "session_id": t.session_id, "instruction": t.instruction, "status": t.status,
            "outcome_summary": t.outcome_summary, "verified": bool(t.verified), "final_url": t.final_url,
            "sites": t.sites or [], "checkpoint": t.checkpoint or {}, "error": t.error,
            "resumed_from": t.resumed_from, "environment": t.execution_mode or t.environment or "browser",
            "execution_mode": t.execution_mode or "browser", "apps": t.apps or [],
            "created_at": t.created_at.isoformat() + "Z" if t.created_at else None,
            "updated_at": t.updated_at.isoformat() + "Z" if t.updated_at else None,
            "completed_at": t.completed_at.isoformat() + "Z" if t.completed_at else None}


def event_to_dict(e: TaskEvent) -> dict:
    return {"id": e.id, "kind": e.kind, "summary": e.summary, "url": e.url, "data": e.data or {},
            "created_at": e.created_at.isoformat() + "Z"}


def artifact_to_dict(a: ArtifactReference) -> dict:
    return {"id": a.id, "kind": a.kind, "filename": a.filename, "source_url": a.source_url,
            "sha256": a.sha256, "size": a.size, "mime": a.mime, "page_count": a.page_count,
            "summary": a.summary, "available": bool(a.storage_path and os.path.isfile(a.storage_path)),
            "created_at": a.created_at.isoformat() + "Z"}


memory_service = MemoryService()


class MemoryRecorder:
    """Fire-and-forget bridge used from sync/async hot paths. Recording must
    never break or slow a task, so failures are logged and swallowed."""

    def __init__(self, service: MemoryService) -> None:
        self.service = service
        self._pending: set[asyncio.Task] = set()
        self._lock: Optional[asyncio.Lock] = None
        self._lock_loop = None
        self.enabled = True

    def submit(self, coro) -> None:
        if not self.enabled:
            coro.close()
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            coro.close()
            return
        task = loop.create_task(self._guard(coro))
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    async def _guard(self, coro) -> None:
        # Writes are applied strictly in submission order (asyncio.Lock is FIFO).
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock, self._lock_loop = asyncio.Lock(), loop
        async with self._lock:
            try:
                await coro
            except Exception:
                logger.exception("Memory recording failed")

    async def flush(self) -> None:
        while self._pending:
            await asyncio.gather(*list(self._pending), return_exceptions=True)


memory_recorder = MemoryRecorder(memory_service)
