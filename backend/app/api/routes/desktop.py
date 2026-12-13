"""Desktop, application and local-file routes (JWT-protected, always scoped to the caller).

  GET    /desktop/status                 platform adapter, enabled flag, active tasks
  PUT    /desktop/settings               enable desktop automation, document-AI consent, visual fallback
  GET    /desktop/apps?refresh=          discovered applications with capability tags (+ running windows)
  GET    /desktop/apps/authorized        applications the user allowed permanently
  DELETE /desktop/apps/authorized/{id}   revoke an application
  GET    /desktop/folders                authorized folders with read / write / delete / share permissions
  POST   /desktop/folders                authorize a folder (validated: no drives, system, profile or secrets)
  PATCH  /desktop/folders/{id}           change permissions
  DELETE /desktop/folders/{id}           remove the authorization (files are untouched)
  GET    /desktop/files/search?q=        search the authorized folders (names and metadata only)
  GET    /desktop/tasks                  active desktop / file / hybrid tasks
  POST   /desktop/emergency-stop         stop every running task of the user and refuse further actions
"""
from __future__ import annotations

import asyncio
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.core.auth_utils import get_current_user
from app.models.models import User
from app.services.desktop import runtime
from app.services.desktop import settings_store as store
from app.services.desktop.files import (
    FileSystemProvider, SearchCriteria, keywords_from, load_policy, validate_grant_path,
)

router = APIRouter(prefix="/desktop", tags=["desktop"])


class SettingsIn(BaseModel):
    enabled: Optional[bool] = None
    allow_document_ai: Optional[bool] = None
    allow_visual_fallback: Optional[bool] = None
    standard_folders: Optional[bool] = None


class FolderIn(BaseModel):
    path: str = Field(min_length=1, max_length=1000)
    label: str = Field(default="", max_length=200)
    read: bool = True
    write: bool = False
    delete: bool = False
    share: bool = False


class FolderPatch(BaseModel):
    label: Optional[str] = Field(default=None, max_length=200)
    read: Optional[bool] = None
    write: Optional[bool] = None
    delete: Optional[bool] = None
    share: Optional[bool] = None


def _folder_dict(f) -> dict:
    import os
    return {"id": f.id, "path": f.path, "label": f.label or os.path.basename(f.path) or f.path, "read": f.can_read,
            "write": f.can_write, "delete": f.can_delete, "share": f.can_share, "exists": os.path.isdir(f.path)}


@router.get("/status")
async def status(user: User = Depends(get_current_user)):
    ok, reason = await runtime.desktop_available()
    prefs = await store.get_prefs(user.id)
    return {"platform": runtime.platform_name(), "available": ok, "detail": reason, **prefs.to_dict(),
            # Visual (coordinate) fallback is not implemented: never report it as working.
            "visual_fallback_supported": False,
            "supported_platforms": {"windows": "UI Automation", "macos": "not implemented yet",
                                    "linux": "not implemented yet"},
            "active_tasks": runtime.active_tasks(user.id)}


@router.put("/settings")
async def update_settings(body: SettingsIn, user: User = Depends(get_current_user)):
    if body.enabled:
        ok, reason = await runtime.desktop_available()
        if not ok:
            raise HTTPException(409, f"Desktop automation can't be enabled on this computer: {reason}")
    prefs = await store.set_prefs(user.id, enabled=body.enabled, allow_document_ai=body.allow_document_ai,
                                  standard_folders=body.standard_folders,
                                  allow_visual_fallback=False if body.allow_visual_fallback is not None else None)
    return prefs.to_dict()


@router.get("/apps")
async def apps(refresh: bool = False, user: User = Depends(get_current_user)):
    ok, reason = await runtime.desktop_available()
    if not ok:
        return {"available": False, "detail": reason, "apps": [], "windows": []}
    res = await runtime.registry().discover(refresh=refresh)
    granted = {g["app_id"] for g in await store.list_app_grants(user.id)}
    out = res.to_dict()
    for a in out["apps"]:
        a["authorized"] = a["app_id"] in granted or a.get("source") == "directact_practice"
    return {"available": True, **out}


@router.get("/apps/authorized")
async def authorized_apps(user: User = Depends(get_current_user)):
    return {"apps": await store.list_app_grants(user.id)}


@router.delete("/apps/authorized/{app_id:path}")
async def revoke_app(app_id: str, user: User = Depends(get_current_user)):
    if not await store.revoke_app(user.id, app_id):
        raise HTTPException(404, "That application is not authorized")
    return {"revoked": app_id}


@router.get("/folders")
async def folders(user: User = Depends(get_current_user)):
    from app.services.desktop.files import known_folders
    prefs = await store.get_prefs(user.id)
    standard = [{"kind": k, "label": k.capitalize(), "path": p} for k, p in known_folders().items()]
    return {"folders": [_folder_dict(f) for f in await store.list_folders(user.id)],
            "standard_folders": standard if prefs.standard_folders else [],
            "standard_folders_enabled": prefs.standard_folders}


@router.post("/folders")
async def add_folder(body: FolderIn, user: User = Depends(get_current_user)):
    path, err = validate_grant_path(body.path)
    if err:
        raise HTTPException(400, err)
    row = await store.add_folder(user.id, path, body.label, read=body.read, write=body.write, delete_=body.delete,
                                 share=body.share)
    return _folder_dict(row)


@router.patch("/folders/{grant_id}")
async def patch_folder(grant_id: str, body: FolderPatch, user: User = Depends(get_current_user)):
    row = await store.update_folder(user.id, grant_id, **body.model_dump())
    if row is None:
        raise HTTPException(404, "Folder not found")
    return _folder_dict(row)


@router.delete("/folders/{grant_id}")
async def delete_folder(grant_id: str, user: User = Depends(get_current_user)):
    if not await store.remove_folder(user.id, grant_id):
        raise HTTPException(404, "Folder not found")
    return {"removed": grant_id}


@router.get("/files/search")
async def search_files(q: str = Query("", max_length=200), ext: str = Query("", max_length=60),
                       latest: bool = False, limit: int = Query(20, ge=1, le=50),
                       user: User = Depends(get_current_user)):
    policy = await load_policy(user.id)
    exts = [e.strip() for e in ext.split(",") if e.strip()]
    crit = SearchCriteria(keywords=keywords_from(q), extensions=exts, latest=latest, limit=limit)
    found = await asyncio.to_thread(FileSystemProvider(policy).search, crit)
    return {"files": [f.to_dict() for f in found], "folders": len(policy.readable_roots)}


@router.get("/tasks")
async def active_tasks(user: User = Depends(get_current_user)):
    return {"tasks": runtime.active_tasks(user.id)}


@router.post("/emergency-stop")
async def emergency_stop(user: User = Depends(get_current_user)):
    from app.services.hitl_manager import task_lifecycle
    from app.services.task_lifecycle import TaskState
    ids = set(runtime.emergency_stop(user.id))
    for record in task_lifecycle.active_for_user(user.id):
        if await task_lifecycle.stop(record.task_id, TaskState.CANCELLED, "Emergency stop"):
            ids.add(record.task_id)
    try:
        from app.services.audit_log import audit_logger
        audit_logger.append(action_id="emergency-stop", session_id="", check_name="emergency_stop", verdict="BLOCK",
                            risk_level="high", reason=f"User pressed Stop: {len(ids)} task(s) stopped")
    except Exception:
        pass
    return {"stopped": sorted(ids)}
