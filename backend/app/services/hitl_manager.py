"""
Human Intervention Manager — global Human-in-the-Loop with a strict 120 s deadline
==================================================================================
One shared mechanism used by every subsystem (router, planner, browser engine,
security guard, session manager) whenever DirectAct-AI cannot safely or reliably
continue on its own.

Workflow (MASTER_REQUIREMENTS R5/R7):
  Detect → Pause (task enters NEEDS_USER_INPUT → WAITING_FOR_USER)
  → Explain + Communicate (InterventionRequestedEvent: shown as text and spoken by the UI)
  → Wait at most ``timeout_seconds`` (default 120) on a SERVER-SIDE timer
  → valid reply: RESUMING → RUNNING, caller continues from its checkpoint
  → no valid reply in time: task TERMINATED with the standard timeout message.

Guarantees:
  - The deadline is fixed when the intervention is created. Heartbeats, system
    messages, reconnects or unrelated chat messages never extend or resolve it.
  - A reply must name the exact intervention_id (and, if given, task_id) and come
    from the same session and user; duplicate, late or stale replies are rejected.
  - The timer lives in the backend, so it also fires while the UI is disconnected.
  - Termination stops only the task — the browser session is never touched.
"""
from __future__ import annotations

import asyncio
import heapq
import itertools
import logging
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from typing import Awaitable, Callable, Optional, Protocol

from app.services.task_lifecycle import (
    TaskLifecycleManager, TaskState, Emitter, _default_emitter,
)

logger = logging.getLogger(__name__)

DEFAULT_INTERVENTION_TIMEOUT_S = 120.0
TIMEOUT_TERMINATION_MESSAGE = (
    "Task paused because no user response was received for a while. Your progress is saved: reply here "
    "with your answer (or say \"continue\") and I will resume from the same step."
)
# How long a reply typed into the chat still counts as the answer to the question the task paused on.
PAUSED_ANSWER_WINDOW_S = 30 * 60.0
# The 120 s window is an INACTIVITY threshold. When it passes with no reply, the question is NOT withdrawn and
# the task does not fail: the request stays open ("awaiting you") for this much longer, and any typing, pasting
# or voice input in the reply box restarts the window. Silence is never an approval or a rejection.
IDLE_HOLD_S = 30 * 60.0
# Activity from the reply box refreshes the window at most this often (typing sends a stream of signals).
ACTIVITY_MIN_INTERVAL_S = 5.0
MAX_RESPONSE_LENGTH = 4000
VALID_CHANNELS = frozenset({"text", "voice"})


# ──────────────────────────────────────────────────────────────────────────────
# Clocks (injectable so timeout logic is deterministic under test)
# ──────────────────────────────────────────────────────────────────────────────

class Clock(Protocol):
    def now(self) -> float: ...                    # monotonic seconds
    def wall(self) -> datetime: ...                # UTC wall time for display
    async def sleep(self, seconds: float) -> None: ...


class SystemClock:
    def now(self) -> float:
        return time.monotonic()

    def wall(self) -> datetime:
        return datetime.utcnow()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(max(0.0, seconds))


class ManualClock:
    """Deterministic clock for tests: time only moves when ``advance`` is awaited."""

    def __init__(self, start: float = 1000.0, wall_start: Optional[datetime] = None) -> None:
        self._t = start
        self._start = start
        self._wall_start = wall_start or datetime(2026, 1, 1, 12, 0, 0)
        self._sleepers: list[tuple[float, int, asyncio.Future]] = []
        self._seq = itertools.count()

    def now(self) -> float:
        return self._t

    def wall(self) -> datetime:
        return self._wall_start + timedelta(seconds=self._t - self._start)

    async def sleep(self, seconds: float) -> None:
        wake = self._t + max(0.0, seconds)
        fut = asyncio.get_running_loop().create_future()
        heapq.heappush(self._sleepers, (wake, next(self._seq), fut))
        await fut

    async def advance(self, seconds: float) -> None:
        target = self._t + seconds
        while self._sleepers and self._sleepers[0][0] <= target:
            wake, _, fut = heapq.heappop(self._sleepers)
            self._t = max(self._t, wake)
            if not fut.done():
                fut.set_result(None)
            await _drain()
        self._t = target
        await _drain()


async def _drain(rounds: int = 10) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)


# ──────────────────────────────────────────────────────────────────────────────
# Data model
# ──────────────────────────────────────────────────────────────────────────────

class InterventionKind(str, Enum):
    CLARIFICATION = "clarification"              # instruction ambiguous / not understood
    MISSING_INFORMATION = "missing_information"
    CONFIRMATION = "confirmation"                # consequential action needs approval
    AUTHENTICATION = "authentication"            # login required
    TWO_FACTOR = "two_factor"
    CAPTCHA = "captcha"
    SITE_PERMISSION = "site_permission"          # site asks for camera/location/notifications...
    SECURITY_WARNING = "security_warning"        # browser security interstitial
    ELEMENT_NOT_FOUND = "element_not_found"
    NAVIGATION_FAILED = "navigation_failed"
    UNEXPECTED_PAGE = "unexpected_page"
    VERIFICATION_FAILED = "verification_failed"
    BROWSER_UNAVAILABLE = "browser_unavailable"
    PROFILE_UNAVAILABLE = "profile_unavailable"
    INVALID_MODEL_OUTPUT = "invalid_model_output"
    TOOL_ERROR = "tool_error"
    NO_NEXT_STEP = "no_next_step"
    OTHER = "other"


class InterventionStatus(str, Enum):
    PENDING = "pending"
    ANSWERED = "answered"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"


@dataclass
class InterventionResponse:
    intervention_id: str
    task_id: str
    text: str
    channel: str
    option: Optional[str]          # matched quick-reply option (case-insensitive), if any
    received_at: datetime


@dataclass
class InterventionRequest:
    intervention_id: str
    task_id: str
    session_id: str
    user_id: str
    kind: InterventionKind
    title: str
    message: str
    speak_text: str
    options: list[str]
    allow_free_text: bool
    timeout_seconds: float
    created_monotonic: float
    deadline_monotonic: float
    created_at: datetime
    deadline_at: datetime
    validator: Optional[Callable[[str], Optional[str]]] = None
    details: dict = field(default_factory=dict)      # structured review data for the approval card
    status: InterventionStatus = InterventionStatus.PENDING
    response: Optional[InterventionResponse] = None
    future: Optional[asyncio.Future] = field(default=None, repr=False)
    # HITL lifecycle, separate from the task's own state: awaiting_user → user_active (typing) → idle (no input
    # for the inactivity window; still open) → response_received | cancelled | expired.
    hitl_state: str = "awaiting_user"
    last_activity: float = 0.0
    last_extension_emit: float = 0.0

    def to_event_payload(self) -> dict:
        from app.schemas.events import EventType, InterventionRequestedEvent
        return InterventionRequestedEvent(
            type=EventType.INTERVENTION_REQUESTED,
            session_id=self.session_id,
            task_id=self.task_id,
            intervention_id=self.intervention_id,
            kind=self.kind.value,
            title=self.title,
            message=self.message,
            speak_text=self.speak_text,
            options=list(self.options),
            allow_free_text=self.allow_free_text,
            timeout_seconds=self.timeout_seconds,
            created_at=self.created_at,
            deadline_at=self.deadline_at,
            details=dict(self.details or {}),
        ).to_ws_payload() | {"hitl_state": self.hitl_state}


@dataclass
class PausedTask:
    """A task stopped by the 120 s deadline. Its checkpoint (lifecycle record + persistent memory) is kept so the
    next reply from the same user in the same session resumes it from the blocked step."""
    task_id: str
    session_id: str
    user_id: str
    kind: InterventionKind
    title: str
    message: str
    paused_monotonic: float
    paused_at: datetime


class SubmitStatus(str, Enum):
    ACCEPTED = "accepted"
    NOT_FOUND = "not_found"            # unknown / stale id
    WRONG_SESSION = "wrong_session"    # different session, user or task
    ALREADY_RESOLVED = "already_resolved"
    EXPIRED = "expired"
    INVALID = "invalid"


@dataclass
class SubmitResult:
    status: SubmitStatus
    message: str

    @property
    def accepted(self) -> bool:
        return self.status == SubmitStatus.ACCEPTED


class TaskTerminated(Exception):
    """Raised inside a task when it must stop (timeout, cancellation, or ended task)."""

    def __init__(self, task_id: str, state: TaskState, user_message: str) -> None:
        super().__init__(user_message)
        self.task_id = task_id
        self.state = state
        self.user_message = user_message


# ──────────────────────────────────────────────────────────────────────────────
# Manager
# ──────────────────────────────────────────────────────────────────────────────

class HumanInterventionManager:
    MAX_RESOLVED_RECORDS = 1000

    def __init__(
        self,
        lifecycle: TaskLifecycleManager,
        clock: Optional[Clock] = None,
        timeout_seconds: float = DEFAULT_INTERVENTION_TIMEOUT_S,
        emitter: Optional[Emitter] = None,
        idle_hold_seconds: float = 0.0,
    ) -> None:
        self.lifecycle = lifecycle
        self.clock: Clock = clock or SystemClock()
        self.timeout_seconds = float(timeout_seconds)
        # 0 = the request ends when the inactivity window passes (tests, benchmarks); the app keeps it open.
        self.idle_hold_seconds = float(idle_hold_seconds)
        self._emitter: Emitter = emitter or _default_emitter
        self._pending: dict[str, InterventionRequest] = {}
        self._resolved: "OrderedDict[str, InterventionRequest]" = OrderedDict()
        self._paused: dict[str, PausedTask] = {}        # session_id → most recent paused task
        self._observers: list[Callable[[str, "InterventionRequest", Optional["InterventionResponse"]], None]] = []
        lifecycle.add_cancel_hook(self._on_task_stopped)

    def add_observer(self, observer) -> None:
        """``observer(event, request, response)`` for "requested", "answered",
        "timed_out" and "cancelled". Failures are logged, never raised."""
        if observer not in self._observers:
            self._observers.append(observer)

    def remove_observer(self, observer) -> None:
        if observer in self._observers:
            self._observers.remove(observer)

    def _notify(self, event: str, req, response=None) -> None:
        for obs in list(self._observers):
            try:
                obs(event, req, response)
            except Exception:
                logger.exception("HITL observer failed")

    def set_emitter(self, emitter: Emitter) -> None:
        self._emitter = emitter

    # ── queries ──────────────────────────────────────────────────────────────
    def pending_for_session(self, session_id: str) -> list[InterventionRequest]:
        return [r for r in self._pending.values() if r.session_id == session_id]

    def get(self, intervention_id: str) -> Optional[InterventionRequest]:
        return self._pending.get(intervention_id) or self._resolved.get(intervention_id)

    def paused_for_session(self, session_id: str, user_id: str) -> Optional[PausedTask]:
        p = self._paused.get(session_id)
        return p if p is not None and p.user_id == user_id else None

    def paused_age_seconds(self, paused: PausedTask) -> float:
        return max(0.0, self.clock.now() - paused.paused_monotonic)

    def clear_paused(self, session_id: str, task_id: Optional[str] = None) -> None:
        p = self._paused.get(session_id)
        if p is not None and (task_id is None or p.task_id == task_id):
            self._paused.pop(session_id, None)

    def seconds_remaining(self, intervention_id: str) -> Optional[float]:
        req = self._pending.get(intervention_id)
        return None if req is None else max(0.0, req.deadline_monotonic - self.clock.now())

    # ── request (called from inside a running task) ─────────────────────────
    async def request(
        self,
        task_id: str,
        kind: InterventionKind,
        title: str,
        message: str,
        *,
        speak_text: Optional[str] = None,
        options: Optional[list[str]] = None,
        allow_free_text: bool = True,
        validator: Optional[Callable[[str], Optional[str]]] = None,
        details: Optional[dict] = None,
    ) -> InterventionResponse:
        """Pause the task, ask the user and wait (≤ timeout) for a validated reply.

        Raises TaskTerminated when the deadline passes (task → TERMINATED) or the
        task is stopped while waiting. Only one intervention may be pending per task.
        """
        record = self.lifecycle.require(task_id)
        if record.is_terminal:
            raise TaskTerminated(task_id, record.state, f"Task already {record.state.value}.")
        if record.pending_intervention_id:
            raise RuntimeError(f"Task {task_id} already has a pending intervention")
        if not allow_free_text and not options:
            raise ValueError("An intervention without free text must offer options")

        created = self.clock.now()
        created_wall = self.clock.wall()
        req = InterventionRequest(
            intervention_id=str(uuid.uuid4()),
            task_id=task_id,
            session_id=record.session_id,
            user_id=record.user_id,
            kind=kind,
            title=title.strip(),
            message=message.strip(),
            speak_text=(speak_text or message).strip(),
            options=list(options or []),
            allow_free_text=allow_free_text,
            timeout_seconds=self.timeout_seconds,
            created_monotonic=created,
            deadline_monotonic=created + self.timeout_seconds,
            created_at=created_wall,
            deadline_at=created_wall + timedelta(seconds=self.timeout_seconds),
            validator=validator,
            details=dict(details or {}),
            future=asyncio.get_running_loop().create_future(),
        )

        # Detect → Pause
        await self.lifecycle.transition(task_id, TaskState.NEEDS_USER_INPUT, f"{kind.value}: {req.title}")
        record.pending_intervention_id = req.intervention_id
        self.lifecycle.save_checkpoint(task_id, pending_intervention=req.intervention_id)
        self._pending[req.intervention_id] = req
        self._notify("requested", req)
        # Explain + Communicate
        await self._emit(req.session_id, req.to_event_payload())
        await self.lifecycle.transition(task_id, TaskState.WAITING_FOR_USER, req.title)
        logger.info("HITL %s: waiting ≤%.0fs for task %s (%s)", req.intervention_id[:8],
                    self.timeout_seconds, task_id[:8], kind.value)

        req.last_activity = created
        try:
            while True:
                sleeper = asyncio.ensure_future(self.clock.sleep(max(0.0, req.deadline_monotonic - self.clock.now())))
                try:
                    await asyncio.wait({req.future, sleeper}, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    if not sleeper.done():
                        sleeper.cancel()
                if req.future.done() or req.status != InterventionStatus.PENDING:
                    break
                if self.lifecycle.require(task_id).is_terminal:
                    break
                if self.clock.now() < req.deadline_monotonic:
                    continue                      # the user was typing: the window moved on
                if req.hitl_state != "idle" and self.idle_hold_seconds > 0:
                    # Inactive for the window: keep the question open (not failed, not rejected, not approved).
                    req.hitl_state = "idle"
                    self._move_deadline(req, self.clock.now() + self.idle_hold_seconds)
                    self.lifecycle.save_checkpoint(task_id, pending_intervention=req.intervention_id,
                                                   hitl_state="idle")
                    await self._emit_update(req, "No reply yet. The request stays open: answer whenever you are "
                                                 "ready, nothing happens without you.")
                    continue
                break
        except asyncio.CancelledError:
            # Task runner cancelled (user cancel / shutdown) while waiting.
            self._finish(req, InterventionStatus.CANCELLED)
            raise
        finally:
            record.pending_intervention_id = None

        if req.future.done() and not req.future.cancelled() and req.status == InterventionStatus.ANSWERED:
            response: InterventionResponse = req.future.result()
            self._finish(req, InterventionStatus.ANSWERED)
            self._notify("answered", req, response)
            await self._emit_resolved(req, "answered", f"Reply received via {response.channel}.", response.channel)
            await self.lifecycle.transition(task_id, TaskState.RESUMING, "user replied")
            await self.lifecycle.transition(task_id, TaskState.RUNNING, "resuming from checkpoint")
            return response

        if req.status == InterventionStatus.CANCELLED or self.lifecycle.require(task_id).is_terminal:
            self._finish(req, InterventionStatus.CANCELLED)
            self._notify("cancelled", req)
            state = self.lifecycle.require(task_id).state
            raise TaskTerminated(task_id, state, f"Task {state.value} while waiting for your reply.")

        # Timeout: stop ONLY the task (browser untouched) and keep it resumable from this exact step.
        self._finish(req, InterventionStatus.TIMED_OUT)
        self._paused[req.session_id] = PausedTask(
            task_id=task_id, session_id=req.session_id, user_id=req.user_id, kind=req.kind, title=req.title,
            message=req.message, paused_monotonic=self.clock.now(), paused_at=self.clock.wall())
        self.lifecycle.save_checkpoint(task_id, paused_on={"kind": req.kind.value, "title": req.title,
                                                           "message": req.message[:1500]})
        self._notify("timed_out", req)
        await self._emit_resolved(req, "timed_out", TIMEOUT_TERMINATION_MESSAGE, None)
        await self.lifecycle.stop(task_id, TaskState.TERMINATED, TIMEOUT_TERMINATION_MESSAGE)
        raise TaskTerminated(task_id, TaskState.TERMINATED, TIMEOUT_TERMINATION_MESSAGE)

    # ── replies (text or voice, from the WebSocket handler) ─────────────────
    def submit_response(
        self,
        *,
        session_id: str,
        user_id: str,
        intervention_id: str,
        text: str,
        channel: str = "text",
        task_id: Optional[str] = None,
    ) -> SubmitResult:
        req = self._pending.get(intervention_id)
        if req is None:
            old = self._resolved.get(intervention_id)
            if old is not None and old.session_id == session_id and old.user_id == user_id:
                if old.status == InterventionStatus.TIMED_OUT:
                    return SubmitResult(SubmitStatus.EXPIRED, "This request expired and the task was paused. Send your "
                                        "answer in the chat and I will resume from the same step.")
                return SubmitResult(SubmitStatus.ALREADY_RESOLVED, "This request was already resolved.")
            return SubmitResult(SubmitStatus.NOT_FOUND, "No pending request with this id.")
        if req.session_id != session_id or req.user_id != user_id or (task_id and task_id != req.task_id):
            return SubmitResult(SubmitStatus.WRONG_SESSION, "This reply does not belong to the pending request.")
        if req.status != InterventionStatus.PENDING or req.future is None or req.future.done():
            return SubmitResult(SubmitStatus.ALREADY_RESOLVED, "This request was already resolved.")
        if self.clock.now() >= req.deadline_monotonic and self.idle_hold_seconds <= 0:
            return SubmitResult(SubmitStatus.EXPIRED, "The 120-second response window has passed; the task is "
                                "paused. Send your answer in the chat to resume.")
        if channel not in VALID_CHANNELS:
            return SubmitResult(SubmitStatus.INVALID, f"Unsupported reply channel '{channel}'.")

        cleaned = (text or "").strip()
        if not cleaned:
            return SubmitResult(SubmitStatus.INVALID, "The reply is empty.")
        if len(cleaned) > MAX_RESPONSE_LENGTH:
            return SubmitResult(SubmitStatus.INVALID, f"The reply is longer than {MAX_RESPONSE_LENGTH} characters.")
        option = next((o for o in req.options if o.casefold() == cleaned.casefold()), None)
        if option is None and not req.allow_free_text:
            return SubmitResult(SubmitStatus.INVALID, f"Please answer with one of: {', '.join(req.options)}.")
        if req.validator is not None:
            problem = req.validator(cleaned)
            if problem:
                return SubmitResult(SubmitStatus.INVALID, problem)

        response = InterventionResponse(
            intervention_id=req.intervention_id,
            task_id=req.task_id,
            text=cleaned,
            channel=channel,
            option=option,
            received_at=self.clock.wall(),
        )
        req.status = InterventionStatus.ANSWERED
        req.hitl_state = "response_received"
        req.response = response
        req.future.set_result(response)
        return SubmitResult(SubmitStatus.ACCEPTED, "Reply accepted.")

    # ── activity (the user is typing, pasting or dictating a reply) ─────────
    async def activity(self, *, session_id: str, user_id: str, intervention_id: str, kind: str = "typing") -> bool:
        """Real input in the reply box restarts the inactivity window. Only the request's own session and user can
        do this; heartbeats, reconnects and other messages never do. Returns True when the window moved."""
        req = self._pending.get(intervention_id)
        if req is None or req.session_id != session_id or req.user_id != user_id \
                or req.status != InterventionStatus.PENDING:
            return False
        if kind not in ("typing", "paste", "voice", "composition", "focus"):
            return False
        now = self.clock.now()
        was_idle = req.hitl_state == "idle"
        req.last_activity = now
        req.hitl_state = "user_active"
        target = now + self.timeout_seconds
        if target <= req.deadline_monotonic and not was_idle:
            return False                          # an earlier activity already covers this moment
        if not was_idle and now - req.last_extension_emit < ACTIVITY_MIN_INTERVAL_S:
            # move the server-side window now, tell the UI at most every few seconds
            self._move_deadline(req, max(target, req.deadline_monotonic))
            return True
        self._move_deadline(req, max(target, req.deadline_monotonic))
        req.last_extension_emit = now
        await self._emit_update(req, "")
        return True

    def _move_deadline(self, req: InterventionRequest, deadline: float) -> None:
        req.deadline_at = req.deadline_at + timedelta(seconds=deadline - req.deadline_monotonic)
        req.deadline_monotonic = deadline

    async def _emit_update(self, req: InterventionRequest, message: str) -> None:
        await self._emit(req.session_id, {"type": "intervention_updated", "session_id": req.session_id,
                                          "task_id": req.task_id, "intervention_id": req.intervention_id,
                                          "hitl_state": req.hitl_state, "deadline_at": req.deadline_at.isoformat(),
                                          "window_seconds": self.timeout_seconds, "message": message})

    # ── internals ────────────────────────────────────────────────────────────
    def _finish(self, req: InterventionRequest, status: InterventionStatus) -> None:
        if req.status == InterventionStatus.PENDING:
            req.status = status
        self._pending.pop(req.intervention_id, None)
        self._resolved[req.intervention_id] = req
        while len(self._resolved) > self.MAX_RESOLVED_RECORDS:
            self._resolved.popitem(last=False)

    async def _on_task_stopped(self, task_id: str, reason: str) -> None:
        for req in [r for r in self._pending.values() if r.task_id == task_id]:
            req.status = InterventionStatus.CANCELLED
            if req.future is not None and not req.future.done():
                req.future.cancel()
            self._finish(req, InterventionStatus.CANCELLED)
            if reason != TIMEOUT_TERMINATION_MESSAGE:
                await self._emit_resolved(req, "cancelled", reason, None)

    async def _emit_resolved(self, req: InterventionRequest, outcome: str, message: str, channel: Optional[str]) -> None:
        from app.schemas.events import EventType, InterventionResolvedEvent
        await self._emit(req.session_id, InterventionResolvedEvent(
            type=EventType.INTERVENTION_RESOLVED,
            session_id=req.session_id,
            task_id=req.task_id,
            intervention_id=req.intervention_id,
            outcome=outcome,
            channel=channel,
            message=message,
        ).to_ws_payload())

    async def _emit(self, session_id: str, payload: dict) -> None:
        try:
            await self._emitter(session_id, payload)
        except Exception as exc:  # UI may be offline; the server-side timer keeps running
            logger.debug("HITL emit failed: %s", exc)


# Application singletons — the one task registry and the one intervention manager.
task_lifecycle = TaskLifecycleManager()
hitl_manager = HumanInterventionManager(task_lifecycle, idle_hold_seconds=IDLE_HOLD_S)
