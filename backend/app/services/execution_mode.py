"""
Execution modes — exactly two: BROWSER and DESKTOP, chosen by the user, enforced by the backend
===============================================================================================
The user picks the environment; the AI only understands the task; the backend controls where it runs.

  browser  → BrowserExecutionProvider is the only provider that may act (the user's selected, connected
             browser session). A file chosen in a website's upload dialog is part of the browser workflow.
  desktop  → DesktopExecutionProvider is the only provider that may act (installed applications through the
             platform accessibility API, plus authorized local file operations, which are desktop capabilities —
             there is no third "files" provider).

Every task carries an ``ExecutionContext``. Every provider entry point calls ``require_mode`` first, so a
desktop action can never run inside a browser task (and vice versa), whatever the model proposes. A task's mode
is stored with the task and a resumed task keeps it: an unfinished desktop task never continues in the browser.
There is no automatic routing between the modes. When a request clearly needs the other mode, DirectAct says so
and asks the user to switch (``mode_mismatch``) — it never switches by itself.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Optional

logger = logging.getLogger(__name__)

BROWSER = "browser"
DESKTOP = "desktop"
MODES = (BROWSER, DESKTOP)

# Values older clients and stored tasks used. "auto" never meant "desktop": the old default ran web tasks.
_LEGACY = {"web": BROWSER, "browser": BROWSER, "auto": BROWSER, "": BROWSER, "query": BROWSER,
           "desktop": DESKTOP, "file": DESKTOP, "files": DESKTOP, "hybrid": DESKTOP}


class ModeViolation(RuntimeError):
    """An execution provider outside the task's selected mode tried to act. Always refused."""

    def __init__(self, mode: str, provider: str, what: str = "") -> None:
        self.mode, self.provider = mode, provider
        super().__init__(f"Refused: this is a {mode.capitalize()}-mode task, so the {provider} provider may not "
                         f"act{(' (' + what + ')') if what else ''}.")


def normalize_mode(value: Optional[str], default: str = BROWSER) -> str:
    """Map a client value (or a legacy one) to exactly 'browser' or 'desktop'."""
    if value is None:
        return default
    v = str(value).strip().lower()
    if v in MODES:
        return v
    return _LEGACY.get(v, default)


def mode_from_environment(environment: Optional[str]) -> str:
    """Stored tasks from before the two-mode model: desktop/file/hybrid work was desktop work."""
    return DESKTOP if (environment or "").lower() in ("desktop", "file", "files", "hybrid") else BROWSER


@dataclass(frozen=True)
class ExecutionContext:
    execution_mode: str
    task_goal: str
    task_id: str = ""
    session_id: str = ""
    user_id: str = ""
    target_application: Optional[str] = None      # discovered from the task and the environment, never assumed
    resumed_from: Optional[str] = None

    def __post_init__(self) -> None:
        if self.execution_mode not in MODES:
            raise ValueError(f"execution_mode must be one of {MODES}")

    def child(self, goal: str) -> "ExecutionContext":
        """Subtasks inherit the mode (and cannot change it)."""
        return ExecutionContext(self.execution_mode, goal, self.task_id, self.session_id, self.user_id,
                                self.target_application, self.resumed_from)

    def to_dict(self) -> dict:
        return {"execution_mode": self.execution_mode, "task_goal": self.task_goal[:500],
                "target_application": self.target_application, "task_id": self.task_id}


# ── per-task registry: lets low-level code (adapters, executors) refuse cross-mode calls ──

_ACTIVE: dict[str, str] = {}


def register(ctx: ExecutionContext) -> None:
    if ctx.task_id:
        _ACTIVE.pop(ctx.task_id, None)
        _ACTIVE[ctx.task_id] = ctx.execution_mode
        while len(_ACTIVE) > 2000:        # finished tasks that were never unregistered
            _ACTIVE.pop(next(iter(_ACTIVE)))


def unregister(task_id: str) -> None:
    _ACTIVE.pop(task_id, None)


def mode_of(task_id: str) -> Optional[str]:
    return _ACTIVE.get(task_id)


def require_mode(task_id_or_ctx, provider: str, what: str = "") -> None:
    """Raise ModeViolation (and audit it) unless the task's mode is ``provider``."""
    if isinstance(task_id_or_ctx, ExecutionContext):
        mode, task_id, session_id = task_id_or_ctx.execution_mode, task_id_or_ctx.task_id, task_id_or_ctx.session_id
    else:
        task_id, session_id = str(task_id_or_ctx or ""), ""
        mode = _ACTIVE.get(task_id)
        if mode is None:
            return            # not a mode-scoped task (tools, tests of a single component)
    if mode == provider:
        return
    err = ModeViolation(mode, provider, what)
    try:
        from app.services.audit_log import audit_logger
        audit_logger.append(action_id=task_id or "mode", session_id=session_id or "", check_name="mode_isolation",
                            verdict="BLOCK", risk_level="high", reason=str(err)[:500], task_id=task_id or None)
    except Exception:
        logger.debug("audit append failed", exc_info=True)
    logger.warning("%s", err)
    raise err


# ── explicit mismatch detection (explain + ask to switch; never switch) ──────

_WEB_STRONG = re.compile(
    r"(https?://|\bwww\.|\b[a-z0-9-]+\.(com|org|net|io|in|ai|edu|gov|co)\b|\b(youtube|gmail|google|wikipedia|amazon|"
    r"flipkart|netflix|linkedin|instagram|facebook|twitter|redbus|bookmyshow|irctc|makemytrip)\b|"
    r"\b(search (the )?(web|internet|online)|on the (web|internet)|website|web ?site|web page|webpage|in (the|my) "
    r"browser|online)\b)", re.I)
_LOCAL_APP_STRONG = re.compile(
    r"\b(notepad|wordpad|microsoft word|ms word|word document|excel|spreadsheet app|powerpoint|file explorer|"
    r"explorer window|outlook (app|desktop)|desktop (app|application|email|mail)|installed (app|application)|"
    r"pdf reader|pdf viewer|text editor|on my (pc|computer|laptop|desktop)|local (app|application|folder|file)|"
    r"my (documents|downloads|desktop) folder|practice (email|mail) app(lication)?)\b", re.I)
_WEB_UPLOAD = re.compile(r"\b(upload|attach)\b", re.I)


@dataclass
class MismatchAdvice:
    needed_mode: str
    reason: str
    message: str = field(default="")


def mode_mismatch(text: str, mode: str) -> Optional[MismatchAdvice]:
    """Only strong, explicit signals count. Ambiguous requests run in the user's chosen mode."""
    t = text or ""
    web = bool(_WEB_STRONG.search(t))
    local = bool(_LOCAL_APP_STRONG.search(t))
    if mode == BROWSER and local and not web:
        app = _LOCAL_APP_STRONG.search(t).group(0)
        return MismatchAdvice(DESKTOP, f"it asks for \"{app}\", which runs on this PC, not in a website",
                              f"This needs Desktop mode: it asks for \"{app}\", which is an application on your PC, "
                              "and Browser mode only works inside your selected browser. Switch to Desktop at the top "
                              "of the message box and send it again. (Uploading a file to a website stays in Browser "
                              "mode.)")
    if mode == DESKTOP and web and not local:
        site = _WEB_STRONG.search(t).group(0)
        return MismatchAdvice(BROWSER, f"it asks for \"{site}\", which is on the web",
                              f"This needs Browser mode: it refers to \"{site}\", which is a website. Desktop mode "
                              "works only with applications installed on this PC and never opens a browser. Switch "
                              "to Browser at the top of the message box and send it again.")
    if mode == BROWSER and local and web and not _WEB_UPLOAD.search(t):
        app = _LOCAL_APP_STRONG.search(t).group(0)
        return MismatchAdvice(DESKTOP, "it combines a website with a desktop application",
                              f"This combines a website with \"{app}\" on your PC. DirectAct runs one mode at a time: "
                              "do the website part in Browser mode, then switch to Desktop for the application part.")
    return None
