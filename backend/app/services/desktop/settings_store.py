"""Per-user desktop settings and grants (database access only — the policy lives in files.py / policy.py)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from sqlalchemy import delete, select

from app.core.database import AsyncSessionLocal
from app.models.desktop import AppGrant, DesktopSettings, FolderGrant


@dataclass
class DesktopPrefs:
    enabled: bool = False
    allow_visual_fallback: bool = False
    allow_document_ai: bool = False
    standard_folders: bool = True     # Desktop, Documents, Downloads, Pictures, Music, Videos: read + write

    def to_dict(self) -> dict:
        return {"enabled": self.enabled, "allow_visual_fallback": self.allow_visual_fallback,
                "allow_document_ai": self.allow_document_ai, "standard_folders": self.standard_folders}


async def get_prefs(user_id: str) -> DesktopPrefs:
    async with AsyncSessionLocal() as db:
        row = await db.get(DesktopSettings, user_id)
        if row is None:
            return DesktopPrefs()
        return DesktopPrefs(enabled=bool(row.enabled), allow_visual_fallback=bool(row.allow_visual_fallback),
                            allow_document_ai=bool(row.allow_document_ai),
                            standard_folders=row.standard_folders is not False)


async def set_prefs(user_id: str, **changes) -> DesktopPrefs:
    async with AsyncSessionLocal() as db:
        row = await db.get(DesktopSettings, user_id)
        if row is None:
            row = DesktopSettings(user_id=user_id)
            db.add(row)
        for k in ("enabled", "allow_visual_fallback", "allow_document_ai", "standard_folders"):
            if changes.get(k) is not None:
                setattr(row, k, bool(changes[k]))
        row.updated_at = datetime.utcnow()
        await db.commit()
    return await get_prefs(user_id)


async def list_app_grants(user_id: str) -> list[dict]:
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(select(AppGrant).where(AppGrant.user_id == user_id)
                                 .order_by(AppGrant.created_at))).scalars().all()
        return [{"app_id": r.app_id, "name": r.name, "uses": r.uses, "created_at": r.created_at.isoformat()}
                for r in rows]


async def app_authorized(user_id: str, app_id: str) -> bool:
    async with AsyncSessionLocal() as db:
        row = (await db.execute(select(AppGrant).where(AppGrant.user_id == user_id,
                                                       AppGrant.app_id == app_id))).scalar_one_or_none()
        if row is not None:
            row.uses = (row.uses or 0) + 1
            await db.commit()
        return row is not None


async def grant_app(user_id: str, app_id: str, name: str) -> None:
    async with AsyncSessionLocal() as db:
        exists = (await db.execute(select(AppGrant).where(AppGrant.user_id == user_id,
                                                          AppGrant.app_id == app_id))).scalar_one_or_none()
        if exists is None:
            db.add(AppGrant(user_id=user_id, app_id=app_id, name=name[:300]))
            await db.commit()


async def revoke_app(user_id: str, app_id: str) -> bool:
    async with AsyncSessionLocal() as db:
        res = await db.execute(delete(AppGrant).where(AppGrant.user_id == user_id, AppGrant.app_id == app_id))
        await db.commit()
        return (res.rowcount or 0) > 0


async def list_folders(user_id: str) -> list[FolderGrant]:
    async with AsyncSessionLocal() as db:
        return list((await db.execute(select(FolderGrant).where(FolderGrant.user_id == user_id)
                                      .order_by(FolderGrant.created_at))).scalars().all())


async def add_folder(user_id: str, path: str, label: str = "", read: bool = True, write: bool = False,
                     delete_: bool = False, share: bool = False) -> FolderGrant:
    async with AsyncSessionLocal() as db:
        existing = (await db.execute(select(FolderGrant).where(FolderGrant.user_id == user_id,
                                                               FolderGrant.path == path))).scalar_one_or_none()
        row = existing or FolderGrant(user_id=user_id, path=path)
        row.label = label[:200] if label else (row.label or "")
        row.can_read, row.can_write, row.can_delete, row.can_share = bool(read), bool(write), bool(delete_), bool(share)
        if existing is None:
            db.add(row)
        await db.commit()
        await db.refresh(row)
        return row


async def update_folder(user_id: str, grant_id: str, **perms) -> Optional[FolderGrant]:
    async with AsyncSessionLocal() as db:
        row = await db.get(FolderGrant, grant_id)
        if row is None or row.user_id != user_id:
            return None
        mapping = {"read": "can_read", "write": "can_write", "delete": "can_delete", "share": "can_share"}
        for k, col in mapping.items():
            if perms.get(k) is not None:
                setattr(row, col, bool(perms[k]))
        if perms.get("label") is not None:
            row.label = str(perms["label"])[:200]
        await db.commit()
        await db.refresh(row)
        return row


async def remove_folder(user_id: str, grant_id: str) -> bool:
    async with AsyncSessionLocal() as db:
        row = await db.get(FolderGrant, grant_id)
        if row is None or row.user_id != user_id:
            return False
        await db.delete(row)
        await db.commit()
        return True
