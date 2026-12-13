"""Wires persistent memory into the task lifecycle, HITL manager and agent.

Recording is fire-and-forget through ``memory_recorder`` (ordered, failures
swallowed) so a memory problem can never break, slow or end a task. Only
DirectAct tasks are recorded — no ambient browsing capture.
"""
from __future__ import annotations

from typing import Optional

from app.services.memory_service import memory_recorder, memory_service

_STATE_TO_STATUS = {
    "running": "running", "resuming": "running", "needs_user_input": "waiting",
    "waiting_for_user": "waiting", "completed": "completed", "failed": "failed",
    "terminated": "terminated", "cancelled": "cancelled",
}
_installed = False


def _lifecycle_observer(event: str, record, data: dict) -> None:
    if not record.user_id:
        return
    if event == "created":
        memory_recorder.submit(memory_service.start_task(
            task_id=record.task_id, user_id=record.user_id, session_id=record.session_id,
            instruction=record.instruction, resumed_from=record.checkpoint.get("resumed_from")))
    elif event == "state":
        status = _STATE_TO_STATUS.get(data.get("new"))
        if status:
            err = data.get("reason") if status in ("failed", "terminated", "cancelled") else None
            memory_recorder.submit(memory_service.set_status(record.task_id, status, error=err))
    elif event == "checkpoint":
        clean = {k: v for k, v in data.items() if k != "pending_intervention"}
        if clean:
            if clean.get("execution_mode"):
                memory_recorder.submit(memory_service.set_execution_mode(record.task_id, clean["execution_mode"]))
            memory_recorder.submit(memory_service.save_checkpoint(record.task_id, record.user_id, clean))
            if "step" in clean:
                memory_recorder.submit(memory_service.add_event(
                    record.task_id, record.user_id, "checkpoint", f"Step {clean['step']}: {clean.get('title') or ''}",
                    url=clean.get("url"), data={"step": clean["step"]}))


def _hitl_observer(event: str, req, response) -> None:
    if not req.user_id:
        return
    if event == "requested":
        memory_recorder.submit(memory_service.add_event(
            req.task_id, req.user_id, "intervention", f"{req.title}: {req.message}",
            data={"kind": req.kind.value, "options": req.options, "intervention_id": req.intervention_id}))
    elif event == "answered" and response is not None:
        memory_recorder.submit(memory_service.add_event(
            req.task_id, req.user_id, "user_response", response.option or response.text,
            data={"channel": response.channel, "intervention_id": req.intervention_id, "kind": req.kind.value}))
    elif event in ("timed_out", "cancelled"):
        memory_recorder.submit(memory_service.add_event(
            req.task_id, req.user_id, "intervention",
            f"{req.title}: no reply ({event.replace('_', ' ')})",
            data={"intervention_id": req.intervention_id, "status": event}))


def agent_event_hook(lifecycle):
    def hook(task_id: str, kind: str, summary: str, url: Optional[str], data: dict) -> None:
        record = lifecycle.get(task_id)
        if record is None or not record.user_id:
            return
        if kind == "artifact":
            memory_recorder.submit(memory_service.record_artifact(
                task_id=task_id, user_id=record.user_id, session_id=record.session_id, artifact=data))
            return
        memory_recorder.submit(memory_service.add_event(task_id, record.user_id, kind, summary, url=url, data=data))
    return hook


def install(lifecycle=None, hitl=None, agent=None) -> None:
    """Idempotently connect memory recording to the singletons."""
    global _installed
    from app.services.hitl_manager import hitl_manager, task_lifecycle
    lifecycle = lifecycle or task_lifecycle
    hitl = hitl or hitl_manager
    lifecycle.add_observer(_lifecycle_observer)
    hitl.add_observer(_hitl_observer)
    if agent is None:
        from app.services.web_engine import web_engine
        agent = web_engine.agent
    agent.on_event = agent_event_hook(lifecycle)
    _installed = True
