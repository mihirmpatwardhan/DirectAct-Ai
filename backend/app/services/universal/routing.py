"""
Universal task routing — browser, desktop application, local files, or a hybrid of them
=======================================================================================
Layered so that the model reasons and the backend decides:

  1. Fast cue screen (deterministic, < 1 ms). Requests with no sign of local files, folders or desktop
     applications keep the existing browser/query routing untouched (no extra AI call, no added latency).
  2. Environment discovery. Desktop automation enabled? Platform adapter available? Which folders are
     authorized? Which applications exist (Start menu, file associations, running windows)?
  3. Intent understanding (AI). The model receives the request plus a compact description of the
     environment and returns a structured proposal: objective, entities (recipient, file description,
     app hint), ordered subtasks per environment, prepared content (subject/body), missing information.
     Without a model a deterministic understanding is used, and says so.
  4. Route planning (deterministic). Candidate routes are scored on availability, permissions,
     reliability of the interaction mechanism and risk; the best available route is chosen and every
     rejected alternative keeps its reason (shown in the UI). The model cannot pick an environment the
     user has not enabled or an application/folder the user has not authorized.
"""
from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any, Optional

from app.services.desktop.files import keywords_from

logger = logging.getLogger(__name__)

ROUTES = ("browser", "desktop", "file", "hybrid", "query")

_FILE_EXT = r"pdf|docx?|xlsx?|csv|txt|pptx?|md|rtf|odt|png|jpe?g|json"
_LOCAL_FILE_CUE = re.compile(
    rf"(\b[a-z]:\\|\\\\|\b(my|the|this|our|latest|newest|recent|last|local|downloaded|saved|attached)\b[^.?!]{{0,40}}"
    rf"\b(file|files|document|documents|report|pdf|resume|cv|invoice|spreadsheet|presentation|folder|photo|"
    rf"screenshot|attachment|notes)\b|\.(?:{_FILE_EXT})\b|\b(downloads|documents|desktop) folder\b|"
    rf"\bin my (downloads|documents|desktop|folder|pc|computer|laptop)\b|\bon my (pc|computer|laptop|disk|drive)\b|"
    rf"\b(attach|attachment)\b)", re.I)
_APP_CUE = re.compile(
    r"\b(app|application|program|software|client|desktop|installed|notepad|pdf reader|pdf viewer|text editor|"
    r"email (app|application|client)|mail (app|client)|word processor|spreadsheet app|file explorer|"
    r"calculator)\b", re.I)
_FILE_OP_CUE = re.compile(r"\b(rename|move|copy|delete|organi[sz]e|sort)\b[^.?!]{0,40}\b(file|files|folder|pdf|"
                          r"documents?|photos?)\b", re.I)
_BROWSER_CUE = re.compile(r"(https?://|www\.|\b(google|search the web|search online|website|web page|online|"
                          r"browser|youtube|wikipedia)\b|\b[a-z0-9-]+\.(com|org|net|io|in|ai|edu)\b)", re.I)
_DOWNLOAD_CUE = re.compile(r"\b(download|save)\b[^.?!]{0,60}\b(from|on|off)\b|\bdownload\b", re.I)
_EMAIL_CUE = re.compile(r"\b(e-?mail|mail|compose|send (it|this|the report|the file) to|message to)\b", re.I)
_DRAFT_ONLY = re.compile(r"\b(draft only|just (a |the )?draft|don'?t send|do not send|without sending|save (it )?as "
                         r"(a )?draft|prepare (a |the )?draft and stop)\b", re.I)
_LATEST = re.compile(r"\b(latest|newest|most recent|last|recent)\b", re.I)
_EMAIL_ADDR = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


@dataclass
class Subtask:
    environment: str                  # file | desktop | browser
    operation: str                    # find | read | summarize | open | copy | move | delete | operate_app | browse
    goal: str
    capability: str = ""              # desktop: capability the app needs (email, pdf_viewer, text_editing …)
    app_hint: str = ""
    success_criteria: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"environment": self.environment, "operation": self.operation, "goal": self.goal,
                "capability": self.capability, "app_hint": self.app_hint}


@dataclass
class FileQuery:
    description: str = ""
    keywords: list[str] = field(default_factory=list)
    extensions: list[str] = field(default_factory=list)
    latest: bool = False
    time_hint: str = ""


@dataclass
class Intent:
    objective: str
    route: str
    environments: list[str]
    subtasks: list[Subtask]
    confidence: float = 0.7
    recipient: str = ""
    recipient_is_address: bool = False
    app_hint: str = ""
    file: Optional[FileQuery] = None
    prepared: dict = field(default_factory=dict)
    missing: list[dict] = field(default_factory=list)
    stop_before_send: bool = False
    understood_by: str = "rules"       # ai | rules

    def to_dict(self) -> dict:
        return {"objective": self.objective, "route": self.route, "environments": self.environments,
                "subtasks": [s.to_dict() for s in self.subtasks], "confidence": self.confidence,
                "recipient": self.recipient, "app_hint": self.app_hint,
                "file": self.file.__dict__ if self.file else None, "missing": self.missing,
                "stop_before_send": self.stop_before_send, "understood_by": self.understood_by}


@dataclass
class RouteCandidate:
    route: str
    score: float
    available: bool
    why: str

    def to_dict(self) -> dict:
        return {"route": self.route, "score": round(self.score, 2), "available": self.available, "why": self.why}


@dataclass
class Environment:
    desktop_enabled: bool = False
    desktop_available: bool = False
    desktop_reason: str = ""
    platform: str = ""
    folders: list[dict] = field(default_factory=list)
    apps: list[Any] = field(default_factory=list)                 # AppInfo
    browser_ready: bool = True
    llm_ready: bool = False

    def describe(self, limit: int = 40) -> str:
        caps = []
        for a in self.apps:
            if "restricted" in a.capabilities:
                continue
            tags = [c for c in a.capabilities if not c.startswith("default:")][:5]
            if tags or a.running:
                caps.append(f"- {a.name}{' (running)' if a.running else ''}: {', '.join(tags) or 'app'}")
            if len(caps) >= limit:
                break
        return (f"Desktop automation: {'ON' if self.desktop_enabled else 'OFF'}"
                f"{'' if self.desktop_available else ' (not available: ' + self.desktop_reason + ')'}\n"
                f"Authorized folders: {', '.join(f['label'] + ' [' + ','.join(k for k in ('read', 'write', 'delete', 'share') if f.get(k)) + ']' for f in self.folders) or 'none'}\n"
                f"Browser automation: {'ready' if self.browser_ready else 'not configured'}\n"
                "Applications with relevant capabilities:\n" + ("\n".join(caps) or "- (none discovered)"))


@dataclass
class RoutePlan:
    route: str
    intent: Intent
    candidates: list[RouteCandidate]
    reason: str
    blocked: bool = False             # the needed environment is unavailable/disabled — explain instead
    limitation: str = ""

    def to_event(self) -> dict:
        return {"route": self.route, "reason": self.reason, "environments": self.intent.environments,
                "candidates": [c.to_dict() for c in self.candidates],
                "subtasks": [s.to_dict() for s in self.intent.subtasks], "objective": self.intent.objective,
                "understood_by": self.intent.understood_by, "blocked": self.blocked, "limitation": self.limitation}


def has_local_cues(text: str, app_names: Optional[list[str]] = None) -> bool:
    """Fast screen: does the request mention local files/folders/applications at all?"""
    t = text or ""
    if _LOCAL_FILE_CUE.search(t) or _APP_CUE.search(t) or _FILE_OP_CUE.search(t):
        return True
    low = t.lower()
    for name in app_names or []:
        n = name.lower().strip()
        if len(n) >= 4 and re.search(rf"\b(open|launch|start|use|in|with)\s+(the\s+)?{re.escape(n)}\b", low):
            return True
    return False


# ── deterministic understanding (no model) ────────────────────────────────────

def understand_with_rules(text: str) -> Intent:
    t = text.strip()
    browser = bool(_BROWSER_CUE.search(t))
    local_file = bool(_LOCAL_FILE_CUE.search(t))
    app = bool(_APP_CUE.search(t))
    email = bool(_EMAIL_CUE.search(t))
    download = bool(_DOWNLOAD_CUE.search(t)) and browser
    file_q = None
    subtasks: list[Subtask] = []
    exts = [e.lower() for e in re.findall(rf"\b({_FILE_EXT})\b", t, re.I)]
    exts = ["." + ("jpg" if e == "jpeg" else e) for e in dict.fromkeys(exts)]
    if local_file and not download:
        desc = _file_description(t)
        file_q = FileQuery(description=desc, keywords=keywords_from(desc), extensions=exts,
                           latest=bool(_LATEST.search(t)))
        subtasks.append(Subtask("file", "find", f"Find {desc or 'the file'} in the authorized folders"))
    if download:
        subtasks.append(Subtask("browser", "browse", t))
        file_q = FileQuery(description="the downloaded file", extensions=exts, latest=True)
        subtasks.append(Subtask("file", "find_download", "Locate the file the browser downloaded"))
    if email and (app or local_file):
        subtasks.append(Subtask("desktop", "operate_app", "Compose an email" + (" with the file attached" if file_q else ""),
                                capability="email", app_hint=_app_hint(t)))
    elif re.search(r"\b(summari[sz]e|read|what does|tell me what)\b", t, re.I) and file_q:
        subtasks.append(Subtask("file", "summarize", "Read and summarise the file"))
        if re.search(r"\bopen\b", t, re.I):
            subtasks.insert(len(subtasks) - 1, Subtask("desktop", "open", "Open the file in its application",
                                                       capability="open"))
    elif re.search(r"\bopen\b", t, re.I) and file_q:
        subtasks.append(Subtask("desktop", "open", "Open the file in its application", capability="open",
                                app_hint=_app_hint(t)))
    elif _FILE_OP_CUE.search(t):
        op = _FILE_OP_CUE.search(t).group(1).lower()
        subtasks.append(Subtask("file", op, t))
    elif app and not subtasks:
        subtasks.append(Subtask("desktop", "operate_app", t, capability=_capability_from(t), app_hint=_app_hint(t)))
    envs = list(dict.fromkeys(s.environment for s in subtasks))
    route = "hybrid" if len(envs) > 1 else (envs[0] if envs else ("browser" if browser else "query"))
    recipient = (_EMAIL_ADDR.search(t).group(0) if _EMAIL_ADDR.search(t) else _recipient_phrase(t))
    intent = Intent(objective=t, route=route, environments=envs, subtasks=subtasks, confidence=0.55,
                    recipient=recipient, recipient_is_address=bool(_EMAIL_ADDR.search(t)), app_hint=_app_hint(t),
                    file=file_q, stop_before_send=bool(_DRAFT_ONLY.search(t)), understood_by="rules")
    if email and not intent.recipient_is_address:
        intent.missing.append({"field": "recipient", "question": f"What email address should I send it to"
                               f"{(' (' + recipient + ')') if recipient else ''}?"})
    if email:
        intent.prepared = default_email_content(t, file_q)
    return intent


def _file_description(t: str) -> str:
    m = re.search(rf"\b(?:my|the|this|our|latest|newest|recent|last|downloaded|saved)\b\s+((?:[\w-]+\s+){{0,5}}?"
                  rf"(?:file|document|report|pdf|resume|cv|invoice|spreadsheet|presentation|notes|photo|{_FILE_EXT}))\b",
                  t, re.I)
    return m.group(1).strip() if m else ""


def _app_hint(t: str) -> str:
    m = re.search(r"\b(?:open|launch|start|use|in|with|using)\s+(?:my\s+|the\s+)?((?:[\w-]+\s+){0,3}?"
                  r"(?:app|application|client|reader|viewer|editor|program))\b", t, re.I)
    return m.group(1).strip() if m else ""


def _capability_from(t: str) -> str:
    low = t.lower()
    if re.search(r"\b(e-?mail|mail)\b", low):
        return "email"
    if re.search(r"\b(note|text editor|notepad|write)\b", low):
        return "text_editing"
    if re.search(r"\bpdf\b", low):
        return "pdf_viewer"
    if re.search(r"\b(spreadsheet|excel|csv)\b", low):
        return "spreadsheets"
    return ""


def _recipient_phrase(t: str) -> str:
    m = re.search(r"\bto (my |our |the )?([a-z][\w .'-]{1,40}?)(?=,| and | with | attach|\.|$)", t, re.I)
    if not m:
        return ""
    phrase = m.group(2).strip()
    if re.match(r"(attach|send|prepare|write|compose|open|find|the|a|an)\b", phrase, re.I):
        return ""
    return ((m.group(1) or "") + phrase).strip()


def default_email_content(t: str, file_q: Optional[FileQuery]) -> dict:
    """Plain, professional content when no AI model is available. Never invents names or addresses."""
    topic = (file_q.description if file_q and file_q.description else "the document").strip()
    subject = topic[:1].upper() + topic[1:] if topic else "Document"
    body = ("Dear Sir/Madam,\n\nPlease find attached " + topic + ".\n\nKind regards")
    return {"subject": subject, "body": body}


# ── AI understanding ─────────────────────────────────────────────────────────

INTENT_PROMPT_HEADER = "You are the intent-understanding stage of DirectAct, a desktop, file and browser assistant."


def intent_prompt(text: str, env: Environment) -> str:
    return (
        f"{INTENT_PROMPT_HEADER} Understand the user's request and propose how to do it. The backend validates "
        "your proposal; you do not execute anything.\n\n"
        f"USER REQUEST: {text}\n\nENVIRONMENT ON THIS PC:\n{env.describe()}\n\n"
        "Return ONLY JSON:\n"
        '{"objective": "one sentence", "route": "browser|desktop|file|hybrid|query", "confidence": 0.0-1.0,\n'
        ' "recipient": "email address or person mentioned, else empty", "recipient_is_address": true|false,\n'
        ' "app_hint": "words the user used for the application, else empty",\n'
        ' "file": {"description": "…", "keywords": ["…"], "extensions": [".pdf"], "latest": true|false, '
        '"time_hint": "today|this week|…"} or null,\n'
        ' "subtasks": [{"environment": "file|desktop|browser", "operation": "find|find_download|read|summarize|open|copy|'
        'move|delete|operate_app|browse", "goal": "…", "capability": "email|pdf_viewer|text_editing|documents|'
        'spreadsheets|images|open|", "app_hint": "…"}],\n'
        ' "prepared_content": {"subject": "…", "body": "…"} (only for messages; professional, no invented names, '
        'sign off without a name),\n'
        ' "missing_information": [{"field": "recipient", "question": "…"}],\n'
        ' "stop_before_send": true|false}\n'
        "RULES: route=file for pure file work, desktop when a local application must be operated, browser for "
        "websites/online search, hybrid when several environments are needed (list subtasks in order). Never "
        "invent an email address: if the user did not give one, put it in missing_information. Keywords are words "
        "likely to appear in the file name."
    )


def intent_from_model(raw: dict, text: str) -> Intent:
    """Validate the model's proposal into an Intent. Unknown values fall back to safe defaults."""
    if not isinstance(raw, dict):
        raise ValueError("intent must be an object")
    route = str(raw.get("route") or "").lower()
    if route not in ROUTES:
        raise ValueError(f"unknown route {route}")
    subs = []
    for s in (raw.get("subtasks") or [])[:6]:
        if not isinstance(s, dict):
            continue
        env = str(s.get("environment") or "").lower()
        if env not in ("file", "desktop", "browser"):
            continue
        subs.append(Subtask(env, str(s.get("operation") or "operate_app")[:40].lower(), str(s.get("goal") or text)[:500],
                            capability=str(s.get("capability") or "")[:40].lower(),
                            app_hint=str(s.get("app_hint") or "")[:120]))
    f = raw.get("file")
    fq = None
    if isinstance(f, dict):
        exts = [("." + str(e).lower().lstrip(".")) for e in (f.get("extensions") or []) if str(e).strip()][:5]
        kws = [str(k).lower() for k in (f.get("keywords") or []) if str(k).strip()][:8]
        desc = str(f.get("description") or "")[:200]
        fq = FileQuery(description=desc, keywords=kws or keywords_from(desc), extensions=exts,
                       latest=bool(f.get("latest")), time_hint=str(f.get("time_hint") or "")[:40])
    recipient = str(raw.get("recipient") or "").strip()[:200]
    is_addr = bool(_EMAIL_ADDR.fullmatch(recipient)) if recipient else False
    missing = [m for m in (raw.get("missing_information") or []) if isinstance(m, dict) and m.get("field")][:4]
    # The backend, not the model, decides that an address is missing.
    if any(s.capability == "email" for s in subs) and not is_addr and not any(m["field"] == "recipient" for m in missing):
        missing.append({"field": "recipient", "question": "What email address should I send it to?"})
    if is_addr:
        missing = [m for m in missing if m["field"] != "recipient"]
    prepared = raw.get("prepared_content") if isinstance(raw.get("prepared_content"), dict) else {}
    prepared = {k: str(v)[:5000] for k, v in prepared.items() if k in ("subject", "body") and v}
    envs = list(dict.fromkeys(s.environment for s in subs)) or ([] if route == "query" else [route])
    if route == "hybrid" and len(envs) < 2 and envs:
        route = envs[0]
    if route in ("desktop", "file") and len(envs) > 1:
        route = "hybrid"
    try:
        conf = max(0.0, min(1.0, float(raw.get("confidence", 0.7))))
    except (TypeError, ValueError):
        conf = 0.7
    return Intent(objective=str(raw.get("objective") or text)[:300], route=route, environments=envs, subtasks=subs,
                  confidence=conf, recipient=recipient, recipient_is_address=is_addr,
                  app_hint=str(raw.get("app_hint") or "")[:120], file=fq, prepared=prepared, missing=missing,
                  stop_before_send=bool(raw.get("stop_before_send")) or bool(_DRAFT_ONLY.search(text)),
                  understood_by="ai")


# ── route planning (deterministic) ────────────────────────────────────────────

def plan_route(intent: Intent, env: Environment) -> RoutePlan:
    cands: list[RouteCandidate] = []
    needs_desktop = "desktop" in intent.environments
    needs_files = "file" in intent.environments or intent.file is not None
    needs_browser = "browser" in intent.environments
    email = any(s.capability == "email" for s in intent.subtasks)

    desktop_ok = env.desktop_enabled and env.desktop_available
    files_ok = bool(env.folders) and env.desktop_enabled
    email_apps = [a for a in env.apps if "email" in a.capabilities and "restricted" not in a.capabilities]

    if needs_desktop or needs_files:
        why, score, avail = [], 0.0, True
        if needs_desktop:
            if not env.desktop_enabled:
                avail, _ = False, why.append("desktop automation is turned off (Settings → Desktop & files)")
            elif not env.desktop_available:
                avail, _ = False, why.append(env.desktop_reason or "no desktop adapter for this platform")
            else:
                score += 0.5
                why.append("Windows UI Automation can read and operate application controls")
                if email and email_apps:
                    score += 0.3 if any(a.running for a in email_apps) else 0.2
                    why.append("email-capable apps: " + ", ".join(a.name for a in email_apps[:3]))
                elif email:
                    score -= 0.3
                    why.append("no email application was found on this PC")
        if needs_files:
            if not env.desktop_enabled:
                avail, _ = False, why.append("local file access is part of desktop automation, which is turned off (Settings → Desktop & files)")
            elif not env.folders:
                avail, _ = False, why.append("no folders are authorized yet (Settings → Desktop & files)")
            else:
                score += 0.3
                why.append(f"{len(env.folders)} authorized folder(s)")
        if needs_browser:
            score += 0.1 if env.browser_ready else -0.3
            why.append("browser step " + ("ready" if env.browser_ready else "needs a Chrome profile"))
        cands.append(RouteCandidate(intent.route, score + 0.2, avail, "; ".join(why)))
        if email:
            # Alternative: webmail in the browser. Local files outside DirectAct's downloads cannot be uploaded
            # by the browser agent, so this is less reliable whenever a local attachment is involved.
            penalty = 0.4 if intent.file is not None else 0.0
            cands.append(RouteCandidate("browser", 0.45 - penalty, env.browser_ready,
                                        "webmail in Chrome" + (" (cannot attach a local file from your folders)"
                                                               if penalty else "")))
    else:
        cands.append(RouteCandidate(intent.route, 0.8, True, "no local files or applications involved"))

    usable = [c for c in cands if c.available]
    if not usable:
        best = cands[0]
        return RoutePlan(route=best.route, intent=intent, candidates=cands, blocked=True,
                         reason=f"The best route is {best.route}, but it can't run now: {best.why}.",
                         limitation=best.why)
    best = max(usable, key=lambda c: c.score)
    if best.route != intent.route and best.route == "browser" and email:
        intent.route, intent.environments = "browser", ["browser"]
        intent.subtasks = [Subtask("browser", "browse", intent.objective)]
    return RoutePlan(route=best.route, intent=intent, candidates=cands,
                     reason=f"{best.route} route chosen: {best.why}.")


async def discover_environment(user_id: str, *, llm_ready: bool) -> Environment:
    from app.services.desktop import runtime
    from app.services.desktop.settings_store import get_prefs, list_folders
    prefs = await get_prefs(user_id) if user_id else None
    env = Environment(desktop_enabled=bool(prefs and prefs.enabled), llm_ready=llm_ready)
    ok, reason = await runtime.desktop_available()
    env.desktop_available, env.desktop_reason, env.platform = ok, reason, runtime.platform_name()
    if user_id:
        env.folders = [{"label": f.label or os.path.basename(f.path) or f.path, "path": f.path, "read": f.can_read,
                        "write": f.can_write, "delete": f.can_delete, "share": f.can_share}
                       for f in await list_folders(user_id)]
    if ok and env.desktop_enabled:
        try:
            env.apps = (await runtime.registry().discover()).apps
        except Exception as exc:
            logger.info("App discovery failed: %s", exc)
    try:
        from app.services.browser_session import browser_sessions  # noqa: F401
        env.browser_ready = True
    except Exception:
        env.browser_ready = False
    return env


async def understand(text: str, env: Environment, llm: Any) -> Intent:
    """AI understanding with validation; deterministic understanding if no model or the model fails."""
    if env.llm_ready and llm is not None:
        try:
            raw = await llm.complete_json(intent_prompt(text, env))
            if isinstance(raw, dict) and raw.get("_error"):
                raise RuntimeError(raw["_error"])
            return intent_from_model(raw, text)
        except Exception as exc:
            logger.info("Intent model failed (%s); using rule-based understanding", exc)
    return understand_with_rules(text)


def plan_summary(plan: RoutePlan) -> str:
    return json.dumps(plan.to_event())[:2000]
