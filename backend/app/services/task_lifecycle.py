"""
Task Lifecycle Manager — single source of truth for task execution state
=========================================================================
Every browser task owned by DirectAct-AI is tracked here: its state-machine
state, its last saved execution checkpoint and its pending intervention.

The task lifecycle is deliberately independent from the browser lifecycle:
completing, failing, cancelling or terminating a task NEVER closes Chrome,
its windows, tabs or browser context (see MASTER_REQUIREMENTS R3/R7).
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Awaitable, Callable, Optional

logger = logging.getLogger(__name__)


class TaskState(str, Enum):
    IDLE = "idle"
    RUNNING = "running"
    NEEDS_USER_INPUT = "needs_user_input"
    WAITING_FOR_USER = "waiting_for_user"
    RESUMING = "resuming"
    COMPLETED = "completed"
    FAILED = "failed"
    TERMINATED = "terminated"   # stopped by the system (e.g. 120 s intervention timeout)
    CANCELLED = "cancelled"     # stopped on the user's request


TERMINAL_STATES = frozenset({
    TaskState.COMPLETED, TaskState.FAILED, TaskState.TERMINATED, TaskState.CANCELLED,
})

_ALLOWED_TRANSITIONS: dict[TaskState, frozenset[TaskState]] = {
    TaskState.IDLE: frozenset({TaskState.RUNNING, TaskState.FAILED, TaskState.CANCELLED}),
    TaskState.RUNNING: frozenset({
        TaskState.NEEDS_USER_INPUT, TaskState.COMPLETED, TaskState.FAILED,
        TaskState.TERMINATED, TaskState.CANCELLED,
    }),
    TaskState.NEEDS_USER_INPUT: frozenset({
        TaskState.WAITING_FOR_USER, TaskState.FAILED, TaskState.TERMINATED, TaskState.CANCELLED,
    }),
    TaskState.WAITING_FOR_USER: frozenset({
        TaskState.RESUMING, TaskState.FAILED, TaskState.TERMINATED, TaskState.CANCELLED,
    }),
    TaskState.RESUMING: frozenset({
        TaskState.RUNNING, TaskState.FAILED, TaskState.TERMINATED, TaskState.CANCELLED,
    }),
}

Emitter = Callable[[str, dict], Awaitable[None]]


class InvalidTransition(RuntimeError):
    """Raised when a state change is not allowed by the task state machine."""


@dataclass
class TaskRecord:
    task_id: str
    session_id: str
    user_id: str
    instruction: str
    state: TaskState = TaskState.IDLE
    checkpoint: dict[str, Any] = field(default_factory=dict)
    pending_intervention_id: Optional[str] = None
    result: Optional[str] = None
    error: Optional[str] = None
    created_at: datetime = field(default_factory=datetime.utcnow)
    updated_at: datetime = field(default_factory=datetime.utcnow)
    history: list[tuple[str, Optional[str], datetime]] = field(default_factory=list)

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL_STATES


async def _default_emitter(session_id: str, payload: dict) -> None:
    from app.core.websocket_manager import manager  # local import: avoids import cycles
    await manager.send_to_session(session_id, payload)


class TaskLifecycleManager:
    """Owns all TaskRecords and enforces the task state machine."""

    MAX_FINISHED_RECORDS = 500

    def __init__(self, emitter: Optional[Emitter] = None) -> None:
        self._tasks: "OrderedDict[str, TaskRecord]" = OrderedDict()
        self._runners: dict[str, asyncio.Task] = {}
        self._cancel_hooks: list[Callable[[str, str], Awaitable[None]]] = []
        self._emitter: Emitter = emitter or _default_emitter
        self._observers: list[Callable[[str, TaskRecord, dict], None]] = []

    def add_observer(self, observer: Callable[[str, "TaskRecord", dict], None]) -> None:
        """Synchronous observer called as ``observer(event, record, data)`` for
        events "created", "state" and "checkpoint". Used by persistent memory;
        an observer failure never affects the task."""
        if observer not in self._observers:
            self._observers.append(observer)

    def remove_observer(self, observer) -> None:
        if observer in self._observers:
            self._observers.remove(observer)

    def _notify(self, event: str, record: "TaskRecord", data: dict) -> None:
        for obs in list(self._observers):
            try:
                obs(event, record, data)
            except Exception:
                logger.exception("Task observer failed")

    # ── configuration ────────────────────────────────────────────────────────
    def set_emitter(self, emitter: Emitter) -> None:
        self._emitter = emitter

    def add_cancel_hook(self, hook: Callable[[str, str], Awaitable[None]]) -> None:
        """Hook called as ``hook(task_id, reason)`` when a task is cancelled/terminated."""
        self._cancel_hooks.append(hook)

    # ── queries ──────────────────────────────────────────────────────────────
    def get(self, task_id: str) -> Optional[TaskRecord]:
        return self._tasks.get(task_id)

    def require(self, task_id: str) -> TaskRecord:
        record = self._tasks.get(task_id)
        if record is None:
            raise KeyError(f"Unknown task {task_id}")
        return record

    def active_for_user(self, user_id: str) -> list[TaskRecord]:
        return [t for t in self._tasks.values() if t.user_id == user_id and not t.is_terminal]

    def active_for_session(self, session_id: str) -> list[TaskRecord]:
        return [t for t in self._tasks.values() if t.session_id == session_id and not t.is_terminal]

    # ── mutations ────────────────────────────────────────────────────────────
    def create(self, session_id: str, user_id: str, instruction: str, task_id: Optional[str] = None) -> TaskRecord:
        record = TaskRecord(
            task_id=task_id or str(uuid.uuid4()),
            session_id=session_id,
            user_id=user_id,
            instruction=instruction,
        )
        record.history.append((record.state.value, "created", record.created_at))
        self._tasks[record.task_id] = record
        self._prune()
        self._notify("created", record, {})
        return record

    async def transition(self, task_id: str, new_state: TaskState, reason: Optional[str] = None) -> TaskRecord:
        record = self.require(task_id)
        old = record.state
        if new_state not in _ALLOWED_TRANSITIONS.get(old, frozenset()):
            raise InvalidTransition(f"Task {task_id}: {old.value} → {new_state.value} is not allowed")
        record.state = new_state
        record.updated_at = datetime.utcnow()
        record.history.append((new_state.value, reason, record.updated_at))
        if new_state in (TaskState.FAILED, TaskState.TERMINATED, TaskState.CANCELLED) and reason:
            record.error = reason
        logger.info("Task %s: %s → %s%s", task_id[:8], old.value, new_state.value, f" ({reason})" if reason else "")
        self._notify("state", record, {"old": old.value, "new": new_state.value, "reason": reason})
        await self._emit_state(record, old, reason)
        if new_state in TERMINAL_STATES:
            self._runners.pop(task_id, None)
        return record

    def save_checkpoint(self, task_id: str, **data: Any) -> dict[str, Any]:
        """Merge execution-position data into the task checkpoint (resume point)."""
        record = self.require(task_id)
        record.checkpoint.update(data)
        record.updated_at = datetime.utcnow()
        self._notify("checkpoint", record, dict(data))
        return record.checkpoint

    def attach_runner(self, task_id: str, runner: asyncio.Task) -> None:
        self.require(task_id)
        self._runners[task_id] = runner

    async def stop(self, task_id: str, state: TaskState, reason: str) -> bool:
        """Stop a task (CANCELLED by user or TERMINATED by system).

        Cancels the task's runner coroutine and pending interventions. Never
        touches the browser session. Returns False if the task already ended.
        """
        if state not in (TaskState.CANCELLED, TaskState.TERMINATED):
            raise ValueError("stop() only supports CANCELLED or TERMINATED")
        record = self._tasks.get(task_id)
        if record is None or record.is_terminal:
            return False
        await self.transition(task_id, state, reason)
        for hook in list(self._cancel_hooks):
            try:
                await hook(task_id, reason)
            except Exception:  # a hook failure must not prevent stopping the task
                logger.exception("Task cancel hook failed for %s", task_id)
        runner = self._runners.pop(task_id, None)
        current = asyncio.current_task()
        if runner is not None and runner is not current and not runner.done():
            runner.cancel()
        return True

    # ── internals ────────────────────────────────────────────────────────────
    async def _emit_state(self, record: TaskRecord, old: TaskState, reason: Optional[str]) -> None:
        from app.schemas.events import EventType, TaskStateChangedEvent
        event = TaskStateChangedEvent(
            type=EventType.TASK_STATE_CHANGED,
            session_id=record.session_id,
            task_id=record.task_id,
            state=record.state.value,
            previous_state=old.value,
            reason=reason,
            instruction=record.instruction[:300],
        )
        try:
            await self._emitter(record.session_id, event.to_ws_payload())
        except Exception as exc:  # the UI may be disconnected; state stays authoritative here
            logger.debug("Task state emit failed: %s", exc)

    def _prune(self) -> None:
        finished = [tid for tid, t in self._tasks.items() if t.is_terminal]
        excess = len(finished) - self.MAX_FINISHED_RECORDS
        for tid in finished[:max(0, excess)]:
            self._tasks.pop(tid, None)
