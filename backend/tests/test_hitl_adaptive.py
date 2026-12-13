"""The 2-minute window is an inactivity window: typing extends it, silence keeps the request open (never an
approval or rejection), late replies are accepted, and only a long absence pauses the task (resumable)."""
import asyncio

import pytest

from app.services.hitl_manager import (
    HumanInterventionManager, InterventionKind, ManualClock, SubmitStatus, TaskTerminated,
)
from app.services.task_lifecycle import TaskLifecycleManager, TaskState
from tests.test_hitl_manager import Recorder, _ask, _pending_id, _start_task

HOLD = 1800


@pytest.fixture
def env():
    rec = Recorder()
    clock = ManualClock()
    lifecycle = TaskLifecycleManager(emitter=rec)
    hitl = HumanInterventionManager(lifecycle, clock=clock, timeout_seconds=120, emitter=rec, idle_hold_seconds=HOLD)
    return rec, clock, lifecycle, hitl


async def test_typing_for_more_than_two_minutes_keeps_the_request_active(env):
    rec, clock, lifecycle, hitl = env
    task = await _start_task(lifecycle)
    waiter = await _ask(hitl, task.task_id, kind=InterventionKind.CONFIRMATION, title="Approve?",
                        options=["Approve", "Deny"])
    iid = _pending_id(hitl)
    for _ in range(10):                       # 5 minutes of typing, a signal every 30 s
        await clock.advance(30)
        assert await hitl.activity(session_id="s1", user_id="u1", intervention_id=iid)
    assert not waiter.done() and hitl.get(iid).hitl_state == "user_active"
    assert "intervention_updated" in rec.types()
    assert hitl.submit_response(session_id="s1", user_id="u1", intervention_id=iid, text="Approve").accepted
    assert (await waiter).option == "Approve"
    assert lifecycle.get(task.task_id).state == TaskState.RUNNING


async def test_silence_is_not_rejection_or_failure_and_a_late_reply_resumes(env):
    rec, clock, lifecycle, hitl = env
    task = await _start_task(lifecycle)
    lifecycle.save_checkpoint(task.task_id, step=4)
    waiter = await _ask(hitl, task.task_id, kind=InterventionKind.CONFIRMATION, title="Delete it?",
                        options=["Approve", "Deny"])
    iid = _pending_id(hitl)
    await clock.advance(121)
    assert not waiter.done()                                    # not failed, not approved, not denied
    assert hitl.get(iid).hitl_state == "idle"
    assert rec.last("intervention_updated")["hitl_state"] == "idle"
    assert lifecycle.get(task.task_id).state == TaskState.WAITING_FOR_USER
    await clock.advance(5 * 60)                                  # back after 5 minutes
    res = hitl.submit_response(session_id="s1", user_id="u1", intervention_id=iid, text="Deny")
    assert res.status == SubmitStatus.ACCEPTED
    assert (await waiter).option == "Deny"
    assert lifecycle.get(task.task_id).checkpoint["step"] == 4  # completed work kept


async def test_typing_after_going_idle_reopens_the_window(env):
    _, clock, lifecycle, hitl = env
    task = await _start_task(lifecycle)
    waiter = await _ask(hitl, task.task_id)
    iid = _pending_id(hitl)
    await clock.advance(200)
    assert hitl.get(iid).hitl_state == "idle"
    assert await hitl.activity(session_id="s1", user_id="u1", intervention_id=iid, kind="paste")
    assert hitl.get(iid).hitl_state == "user_active"
    await clock.advance(119)
    assert not waiter.done()
    assert hitl.submit_response(session_id="s1", user_id="u1", intervention_id=iid, text="x" * 3000).accepted
    assert len((await waiter).text) == 3000


async def test_only_the_owner_can_extend_and_unknown_signals_do_nothing(env):
    _, clock, lifecycle, hitl = env
    task = await _start_task(lifecycle)
    waiter = await _ask(hitl, task.task_id)
    iid = _pending_id(hitl)
    assert not await hitl.activity(session_id="s2", user_id="u1", intervention_id=iid)
    assert not await hitl.activity(session_id="s1", user_id="u2", intervention_id=iid)
    assert not await hitl.activity(session_id="s1", user_id="u1", intervention_id=iid, kind="heartbeat")
    await clock.advance(121)
    assert hitl.get(iid).hitl_state == "idle"
    waiter.cancel()


async def test_a_long_absence_pauses_the_task_resumably_and_never_approves(env):
    rec, clock, lifecycle, hitl = env
    task = await _start_task(lifecycle)
    waiter = await _ask(hitl, task.task_id, kind=InterventionKind.CONFIRMATION, title="Send?",
                        options=["Approve", "Deny"])
    iid = _pending_id(hitl)
    await clock.advance(120 + HOLD + 1)
    with pytest.raises(TaskTerminated):
        await waiter
    assert hitl.get(iid).response is None                      # nothing was approved
    assert hitl.paused_for_session("s1", "u1") is not None      # resumable from the chat
    late = hitl.submit_response(session_id="s1", user_id="u1", intervention_id=iid, text="Approve")
    assert late.status == SubmitStatus.EXPIRED


async def test_reply_at_the_moment_the_window_passes_is_accepted_once(env):
    _, clock, lifecycle, hitl = env
    task = await _start_task(lifecycle)
    waiter = await _ask(hitl, task.task_id, options=["Approve", "Deny"])
    iid = _pending_id(hitl)
    await clock.advance(119.999)
    first = hitl.submit_response(session_id="s1", user_id="u1", intervention_id=iid, text="Approve")
    await clock.advance(0.001)
    second = hitl.submit_response(session_id="s1", user_id="u1", intervention_id=iid, text="Approve")
    assert first.accepted and second.status == SubmitStatus.ALREADY_RESOLVED
    assert (await waiter).option == "Approve"
