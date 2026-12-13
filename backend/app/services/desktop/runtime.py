"""
Desktop runtime — one platform adapter, one capability registry, and the emergency stop
=======================================================================================
The platform adapter is chosen once per process:
  * Windows → Windows UI Automation (pywinauto UIA backend)
  * macOS / Linux → UnsupportedPlatformAdapter. The abstraction is ready for macOS Accessibility (AX) and
    Linux AT-SPI adapters, but they are not implemented, and DirectAct says so instead of pretending.

The emergency stop is process-wide state checked before every desktop action: once a user presses Stop,
every running desktop task of that user is cancelled and further actions are refused until a new task starts.
"""
from __future__ import annotations

import logging
import sys
import time
from typing import Optional

from app.services.desktop.base import DesktopAdapter, UnsupportedPlatformAdapter

logger = logging.getLogger(__name__)

_adapter: Optional[DesktopAdapter] = None
_registry = None
_avail_cache: tuple[float, bool, str] = (0.0, False, "")
_stopped_tasks: set[str] = set()
_active: dict[str, dict] = {}          # task_id → {user_id, session_id, route, app, started_at}


def platform_name() -> str:
    return {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux" if sys.platform.startswith("linux")
                                                       else sys.platform)


def adapter() -> DesktopAdapter:
    global _adapter
    if _adapter is None:
        if sys.platform == "win32":
            from app.services.desktop.uia_windows import WindowsUIAAdapter
            _adapter = WindowsUIAAdapter()
        else:
            _adapter = UnsupportedPlatformAdapter(platform_name())
    return _adapter


def set_adapter(a: Optional[DesktopAdapter]) -> None:
    """Tests inject fake adapters here."""
    global _adapter, _avail_cache
    _adapter = a
    _avail_cache = (0.0, False, "")
    if _registry is not None:
        _registry.set_adapter(a)


def registry():
    global _registry
    if _registry is None:
        from app.services.desktop.discovery import capability_registry
        _registry = capability_registry
        _registry.set_adapter(adapter())
    return _registry


async def prefetch() -> None:
    """Warm the installed-application list (never raises; desktop mode works without it)."""
    try:
        ok, _ = await desktop_available()
        if ok:
            await registry().discover()
    except Exception as exc:  # pragma: no cover - best effort
        logger.info("Desktop app prefetch skipped: %s", exc)


def set_registry(r) -> None:
    global _registry
    _registry = r


async def desktop_available() -> tuple[bool, str]:
    global _avail_cache
    at, ok, reason = _avail_cache
    if time.time() - at < 60 and at:
        return ok, reason
    ok, reason = await adapter().available()
    _avail_cache = (time.time(), ok, reason)
    return ok, reason


def executor():
    from app.services.desktop.executor import DesktopExecutor
    return DesktopExecutor(adapter(), registry())


# ── active tasks and emergency stop ──────────────────────────────────────────

def register_task(task_id: str, user_id: str, session_id: str, route: str, goal: str) -> None:
    _stopped_tasks.discard(task_id)
    _active[task_id] = {"task_id": task_id, "user_id": user_id, "session_id": session_id, "route": route,
                        "goal": goal[:200], "app": "", "started_at": time.time()}


def update_task(task_id: str, **fields) -> None:
    if task_id in _active:
        _active[task_id].update({k: v for k, v in fields.items() if v is not None})


def unregister_task(task_id: str) -> None:
    _active.pop(task_id, None)


def active_tasks(user_id: Optional[str] = None) -> list[dict]:
    return [dict(v) for v in _active.values() if user_id is None or v["user_id"] == user_id]


def is_stopped(task_id: str) -> bool:
    return task_id in _stopped_tasks


def stop_task(task_id: str) -> None:
    _stopped_tasks.add(task_id)


def emergency_stop(user_id: Optional[str]) -> list[str]:
    """Mark every active desktop/file/hybrid task of the user as stopped. Returns the stopped task ids."""
    ids = [t for t, v in _active.items() if user_id is None or v["user_id"] == user_id]
    _stopped_tasks.update(ids)
    return ids
