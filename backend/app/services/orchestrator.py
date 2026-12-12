"""
Execution Orchestrator — universal pipeline (browser, desktop applications, local files)
=======================================================================================
Central coordinator for a user instruction.

Data flow:
  User input → universal routing (app/services/universal/routing.py):
      fast cue screen → environment discovery → AI intent (validated) → deterministic route planner
    ├─ desktop | file | hybrid → UniversalTaskRunner (files → desktop agent → browser, with approvals)
    └─ browser | query         → TaskRouter (web | query) → MalwareGuard → web_engine (browser agent)
  → typed events → WebSocket → UI

Requests with no sign of local files or applications skip the universal layer entirely, so the browser
path keeps its latency and behaviour. Typed intervention / approval handling is provided by the
Human-in-the-Loop manager for every environment.

Security guarantee:
  The Orchestrator does NOT contain security logic. Security is entirely within
  MalwareGuard; every task passes through it before execution.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime
from enum import Enum
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.action_vocabulary import ActionPlan, OpenURL
from app.schemas.events import (
    EventType, TaskStartedEvent, TaskCompletedEvent, TaskFailedEvent,
)
from app.services.security_guard import MalwareGuard, GuardContext, PipelineResult
from app.services.task_router import task_router, TaskType
from app.core.websocket_manager import manager

logger = logging.getLogger(__name__)

malware_guard = MalwareGuard()


class ExecutionMode(str, Enum):
    AUTONOMOUS = "autonomous"       # Auto-execute routine actions; guard still runs
    HUMAN_IN_LOOP = "hitl"         # Require approval at every step boundary


# ──────────────────────────────────────────────────────────────────────────────
# Orchestrator Result
# ──────────────────────────────────────────────────────────────────────────────

class OrchestratorResult:
    def __init__(
        self,
        action_id: str,
        status: str,
        task_type: str = "query",
        intent: str = "",
        confidence: float = 1.0,
        routing_method: str = "rule_based",
        threat_level: str = "none",
        requires_approval: bool = False,
        parameters: dict = None,
        block_reason: str = "",
        plan: Optional[ActionPlan] = None,
        output: str = "",
        memory_prompt: str = "",
        memory_usable: bool = False,
    ):
        self.action_id = action_id
        self.status = status
        self.task_type = task_type
        self.intent = intent
        self.confidence = confidence
        self.routing_method = routing_method
        self.threat_level = threat_level
        self.requires_approval = requires_approval
        self.parameters = parameters or {}
        self.block_reason = block_reason
        self.plan = plan
        self.output = output
        # Memory-grounded answers: prompt block with provenance labels, and whether
        # an LLM may phrase the answer (False → send the deterministic output).
        self.memory_prompt = memory_prompt
        self.memory_usable = memory_usable

    def to_dict(self) -> dict:
        return {
            "id": self.action_id,
            "status": self.status,
            "task_type": self.task_type,
            "intent": self.intent,
            "confidence": self.confidence,
            "routing_method": self.routing_method,
            "threat_level": self.threat_level,
            "requires_approval": self.requires_approval,
            "parameters": self.parameters,
            "block_reason": self.block_reason,
            "output": self.output,
        }

    # Backward compat: expose decision-like interface
    @property
    def decision(self):
        class _D:
            def __init__(self, parent):
                self.task_type = type("T", (), {"value": parent.task_type})()
                self.extracted_intent = parent.intent
                self.confidence = parent.confidence
                self.routing_method = type("R", (), {"value": parent.routing_method})()
                self.parameters = parent.parameters
        return _D(self)


# ──────────────────────────────────────────────────────────────────────────────
# Event Emitter (wraps WebSocket manager)
# ──────────────────────────────────────────────────────────────────────────────

async def _emit(session_id: str, event):
    """Emit a typed event to the WebSocket manager."""
    try:
        await manager.send_to_session(session_id, event.to_ws_payload())
    except Exception as e:
        logger.debug(f"Event emit failed: {e}")


# ──────────────────────────────────────────────────────────────────────────────
# ExecutionOrchestrator
# ──────────────────────────────────────────────────────────────────────────────

class ExecutionOrchestrator:
    """Routes → Guards → executes browser tasks, emitting typed events throughout."""

    async def process(
        self,
        user_input: str,
        session_id: str,
        db: AsyncSession,
        target_engine: Optional[str] = None,
        execution_mode: str = ExecutionMode.AUTONOMOUS,
        user_id: str = "",
        resume_task_id: Optional[str] = None,
    ) -> OrchestratorResult:
        """Process user input through the full pipeline."""
        action_id = str(uuid.uuid4())
        logger.info(f"Orchestrator: processing action={action_id[:8]} session={session_id}")

        # Step 0: requests about earlier work → memory (recall) or task continuation.
        from app.services.memory_context import detect_memory_intent
        memory_intent = detect_memory_intent(user_input) if user_id else None
        # Step 0a: a task paused on a question (no reply within 120 s) takes this message as its answer and
        # resumes from the blocked step — Human-in-the-Loop is part of execution, not a chat message.
        if user_id and not resume_task_id:
            paused = await self._paused_answer(user_input, session_id, user_id, memory_intent)
            if paused is not None:
                task_id, answers, preapproved, dropped = paused
                if dropped:
                    return OrchestratorResult(action_id=action_id, status="memory_answer", task_type="query",
                                              intent="Drop a paused task", routing_method="memory",
                                              output="OK, I dropped the paused task. Your browser was left as it is.")
                return await self._resume_previous_task(user_input, action_id, session_id, db, execution_mode,
                                                        user_id, task_id=task_id, resume_answers=answers,
                                                        preapproved=preapproved)
        if user_id and resume_task_id:
            return await self._resume_previous_task(user_input, action_id, session_id, db, execution_mode, user_id,
                                                    task_id=resume_task_id)
        if memory_intent == "resume":
            return await self._resume_previous_task(user_input, action_id, session_id, db, execution_mode, user_id)
        if memory_intent == "recall" and target_engine != "web":
            return await self._answer_from_memory(user_input, action_id, user_id)

        # Step 0b: universal routing — local files, desktop applications or a hybrid of environments.
        if target_engine != "web":
            plan = await self._universal_plan(user_input, target_engine, user_id)
            if plan is not None:
                return await self._execute_universal_task(user_input, plan, action_id, session_id, db, user_id)

        # Step 1: Route (web | query). Ambiguous requests use the LLM classifier.
        decision = task_router.classify(user_input, target_engine=target_engine)
        if decision.task_type == TaskType.AMBIGUOUS and target_engine != "web":
            decision = await task_router.classify_with_llm(user_input)
        logger.info(f"Router: type={decision.task_type.value} confidence={decision.confidence:.2f}")

        # Step 2: Log action
        await self._log_action(
            db=db, action_id=action_id, session_id=session_id,
            action_type=decision.task_type.value,
            description=decision.extracted_intent,
            command=user_input, status="pending",
            threat_level="none", requires_approval=False,
        )

        # Step 3: Pure queries — answered by the LLM stream, no browser needed
        if decision.task_type == TaskType.QUERY:
            await self._update_action(db, action_id, "completed")
            return OrchestratorResult(
                action_id=action_id, status="dispatched",
                task_type="query", intent=decision.extracted_intent,
                confidence=decision.confidence,
                routing_method=decision.routing_method.value,
            )

        # Step 4: Everything else is browser work.
        return await self._execute_web_task(
            user_input=user_input,
            decision=decision,
            action_id=action_id,
            session_id=session_id,
            db=db,
            execution_mode=execution_mode,
            user_id=user_id,
        )

    async def _universal_plan(self, user_input: str, target_engine: Optional[str], user_id: str):
        """Return a RoutePlan for desktop/file/hybrid work, or None to keep the browser/query pipeline."""
        from app.services.llm_service import llm_service
        from app.services.universal import routing
        forced = target_engine in ("desktop", "file", "hybrid")
        if not forced and not routing.has_local_cues(user_input):
            return None
        try:
            env = await routing.discover_environment(user_id, llm_ready=llm_service.is_configured)
            intent = await routing.understand(user_input, env, llm_service)
        except Exception as exc:
            logger.warning("Universal routing failed (%s); using the browser pipeline", exc)
            return None
        if forced and intent.route in ("browser", "query"):
            from app.services.universal.routing import Subtask
            intent.route = target_engine if target_engine != "hybrid" else "desktop"
            intent.environments = ["desktop"] if intent.route != "file" else ["file"]
            if not intent.subtasks:
                intent.subtasks = [Subtask("desktop", "operate_app", user_input)] if intent.route != "file" else \
                    [Subtask("file", "find", user_input)]
        if intent.route in ("browser", "query"):
            return None
        plan = routing.plan_route(intent, env)
        if plan.route in ("browser", "query") and not forced:
            return None                      # e.g. webmail chosen as the more reliable route
        if plan.blocked and not forced and "browser" in intent.environments and not env.desktop_enabled:
            return None                      # desktop off: keep the previous browser behaviour
        logger.info("Universal route: %s (%s)", plan.route, plan.reason)
        return plan

    async def _execute_universal_task(self, user_input: str, plan, action_id: str, session_id: str,
                                      db: AsyncSession, user_id: str) -> OrchestratorResult:
        from app.services.hitl_manager import hitl_manager, task_lifecycle
        from app.services.llm_service import llm_service
        from app.services.memory_hooks import agent_event_hook
        from app.services.universal.runner import UniversalTaskRunner

        await self._log_action(db=db, action_id=action_id, session_id=session_id, action_type=plan.route,
                               description=plan.intent.objective[:500], command=user_input, status="running",
                               threat_level="none", requires_approval=False)

        async def browser_runner(goal: str, task_id: str, step_offset: int) -> dict:
            from app.services.web_engine import web_engine
            page = await self._acquire_browser_page(task_id, session_id, user_id)
            return await web_engine.run_task(task_query=goal, url="", session_id=session_id, task_id=task_id,
                                             page=page)

        runner = UniversalTaskRunner(llm_service, hitl_manager, task_lifecycle, browser_runner=browser_runner,
                                     on_event=agent_event_hook(task_lifecycle))
        res = await runner.run(user_input=user_input, plan=plan, task_id=action_id, session_id=session_id,
                               user_id=user_id)
        db_status = {"completed": "completed", "completed_unverified": "completed", "denied": "cancelled",
                     "cancelled": "cancelled", "terminated": "cancelled"}.get(res.status, "failed")
        await self._update_action(db, action_id, db_status, result={"output": res.output, "steps": res.steps,
                                                                     "apps": res.apps, "route": plan.route},
                                  error_message=None if db_status == "completed" else res.output[:500])
        return OrchestratorResult(action_id=action_id, status=res.status, task_type=plan.route,
                                  intent=plan.intent.objective, confidence=plan.intent.confidence,
                                  routing_method="universal_" + plan.intent.understood_by,
                                  parameters={"route": plan.route, "apps": res.apps, "files": res.files,
                                              "attachments": res.attachments}, output=res.output)

    async def _answer_from_memory(self, user_input: str, action_id: str, user_id: str) -> OrchestratorResult:
        from app.services.memory_context import build_memory_context
        ctx = await build_memory_context(user_id, user_input)
        return OrchestratorResult(
            action_id=action_id, status="memory_answer", task_type="query", intent="Answer from task history",
            routing_method="memory", output=ctx.plain_answer(), memory_prompt=ctx.prompt_block(),
            memory_usable=not ctx.empty and not ctx.ambiguous,
        )

    async def _paused_answer(self, user_input: str, session_id: str, user_id: str, memory_intent: Optional[str]):
        """Decide whether this chat message answers the question a paused task is waiting on.

        Returns (task_id, resume_answers, preapproved, dropped) or None (treat as a new request)."""
        import re as _re
        from app.services.hitl_manager import PAUSED_ANSWER_WINDOW_S, InterventionKind, hitl_manager, task_lifecycle

        paused = hitl_manager.paused_for_session(session_id, user_id)
        if paused is None:
            return None
        text = (user_input or "").strip()
        if _re.match(r"^(new task|forget (it|that|the (last|previous) task)|never ?mind|drop (it|that|the task)|"
                     r"cancel( it| that| the task)?)\b", text, _re.I):
            hitl_manager.clear_paused(session_id, paused.task_id)
            return paused.task_id, [], None, True
        fresh = hitl_manager.paused_age_seconds(paused) <= PAUSED_ANSWER_WINDOW_S
        if not (memory_intent == "resume" or fresh):
            return None
        hitl_manager.clear_paused(session_id, paused.task_id)
        answer = text
        preapproved = None
        if paused.kind == InterventionKind.CONFIRMATION:
            if _re.match(r"^(approve[d]?|yes|yep|ok(ay)?|go ahead|do it|confirm(ed)?|sure|proceed)\b", text, _re.I):
                answer = "Approve"
                record = task_lifecycle.get(paused.task_id)
                pending = (record.checkpoint.get("pending_confirmation") if record else None) or None
                preapproved = dict(pending) if isinstance(pending, dict) else None
            elif _re.match(r"^(deny|denied|no|don'?t|do not|skip)\b", text, _re.I):
                answer = "Deny"
        elif memory_intent == "resume" and not fresh:
            answer = "Continue"
        return paused.task_id, [{"kind": paused.kind.value, "question": paused.message, "answer": answer}], \
            preapproved, False

    async def _resume_previous_task(self, user_input: str, action_id: str, session_id: str, db: AsyncSession,
                                    execution_mode: str, user_id: str,
                                    task_id: Optional[str] = None, resume_answers: Optional[list] = None,
                                    preapproved: Optional[dict] = None) -> OrchestratorResult:
        """Continue an unfinished task from its saved checkpoint. The agent re-inspects
        the live page before acting; nothing is assumed from the checkpoint alone."""
        import re as _re
        from app.services.memory_context import resume_context
        from app.services.memory_service import memory_service
        from app.services.hitl_manager import task_lifecycle

        live = {t.task_id for t in task_lifecycle.active_for_session(session_id)}
        candidates = [t for t in await memory_service.unfinished_tasks(user_id, limit=500 if task_id else 6) if t.id not in live]
        if task_id:  # explicit choice from the History panel (must be the caller's own unfinished task)
            candidates = [t for t in candidates if t.id == task_id]
            if not candidates:
                return OrchestratorResult(action_id=action_id, status="memory_answer", task_type="query",
                                          intent="Continue a previous task", routing_method="memory",
                                          output="That task can't be continued: it is not an unfinished task of yours.")

        def _msg(text: str) -> OrchestratorResult:
            return OrchestratorResult(action_id=action_id, status="memory_answer", task_type="query",
                                      intent="Continue a previous task", routing_method="memory", output=text)

        if not candidates:
            return _msg("I don't have an unfinished task to continue in your history. Tell me what you'd like to do.")
        chosen = None
        num = _re.search(r"\b(?:task\s*|#|number\s*)?(\d{1,2})\b", user_input)
        if len(candidates) == 1:
            chosen = candidates[0]
        elif num and 1 <= int(num.group(1)) <= len(candidates):
            chosen = candidates[int(num.group(1)) - 1]
        else:
            words = {w for w in _re.findall(r"[a-z0-9]{4,}", user_input.lower())} - {
                "continue", "resume", "previous", "last", "task", "where", "left", "finish", "earlier", "unfinished",
                "that", "with", "from", "please", "stopped"}
            scored = sorted(((sum(w in (c.instruction + " " + " ".join(c.sites or [])).lower() for w in words), c)
                             for c in candidates), key=lambda x: x[0], reverse=True)
            if scored[0][0] > 0 and (len(scored) == 1 or scored[0][0] > scored[1][0]):
                chosen = scored[0][1]
        if chosen is None:
            listing = "\n".join(f"{i}. {c.instruction[:120]} — {c.status}, {c.updated_at:%Y-%m-%d %H:%M} UTC"
                                 for i, c in enumerate(candidates, 1))
            return _msg(f"You have several unfinished tasks:\n{listing}\n"
                        "Which one should I continue? Reply for example \"continue task 2\".")

        if (getattr(chosen, "environment", None) or "browser") in ("desktop", "file", "hybrid"):
            # Desktop work is re-planned and re-inspected from the live screen; nothing is replayed blindly.
            plan = await self._universal_plan(chosen.instruction, chosen.environment, user_id)
            if plan is not None:
                from app.services.memory_service import memory_recorder
                from app.services.hitl_manager import task_lifecycle as _lc
                _lc.create(session_id, user_id, chosen.instruction, task_id=action_id)
                memory_recorder.submit(memory_service.mark_resumed(action_id, chosen.id, user_id))
                return await self._execute_universal_task(chosen.instruction, plan, action_id, session_id, db,
                                                          user_id)
        detail = await memory_service.get_task(user_id, chosen.id) or {"task": {}, "events": []}
        prior = resume_context(detail["task"], detail["events"])
        decision = task_router.classify(chosen.instruction, target_engine="web")
        cp_url = (chosen.checkpoint or {}).get("url")
        if cp_url and cp_url.startswith(("http://", "https://")):
            decision.parameters["url"] = cp_url
        await self._log_action(
            db=db, action_id=action_id, session_id=session_id, action_type="web",
            description=f"Continue: {chosen.instruction[:200]}", command=user_input, status="pending",
            threat_level="none", requires_approval=False,
        )
        return await self._execute_web_task(
            user_input=chosen.instruction, decision=decision, action_id=action_id, session_id=session_id, db=db,
            execution_mode=execution_mode, user_id=user_id, prior_context=prior, resumed_from=chosen.id,
            resume_answers=resume_answers, preapproved=preapproved,
        )

    async def _execute_web_task(
        self,
        user_input: str,
        decision,
        action_id: str,
        session_id: str,
        db: AsyncSession,
        execution_mode: str = ExecutionMode.AUTONOMOUS,
        user_id: str = "",
        prior_context: Optional[list] = None,
        resumed_from: Optional[str] = None,
        resume_answers: Optional[list] = None,
        preapproved: Optional[dict] = None,
    ) -> OrchestratorResult:
        """Run one browser task under the task lifecycle + Human-in-the-Loop manager.

        The task (not the browser) moves through the TaskState machine. Whatever
        the outcome — completed, failed, cancelled or terminated after a 120 s
        intervention timeout — the browser session is left open.
        """
        import time as _time
        from app.services.hitl_manager import (
            hitl_manager, task_lifecycle, InterventionKind, TaskTerminated,
        )
        from app.services.task_lifecycle import TaskState

        t0 = _time.perf_counter()
        url = decision.parameters.get("url") or ""
        task_lifecycle.create(session_id, user_id, user_input, task_id=action_id)
        current = asyncio.current_task()
        if current is not None:
            task_lifecycle.attach_runner(action_id, current)
        await task_lifecycle.transition(action_id, TaskState.RUNNING, "task accepted")
        task_lifecycle.save_checkpoint(action_id, phase="security_check", url=url)
        from app.services.memory_service import memory_recorder, memory_service
        if resumed_from and user_id:
            memory_recorder.submit(memory_service.mark_resumed(action_id, resumed_from, user_id))

        def _result(status: str, output: str, threat: str = "none", block_reason: str = "") -> OrchestratorResult:
            return OrchestratorResult(
                action_id=action_id, status=status, task_type="web",
                intent=decision.extracted_intent, confidence=decision.confidence,
                routing_method=decision.routing_method.value, threat_level=threat,
                block_reason=block_reason, parameters=decision.parameters, output=output,
            )

        try:
            # 1. Security inspection via MalwareGuard (deterministic, no LLM)
            check_cmd = OpenURL(
                url=url or "about:blank",
                description=user_input,
                requires_approval=bool(decision.requires_approval),
            )
            ctx = GuardContext(
                action_id=action_id, task_id=action_id, session_id=session_id,
                execution_mode=execution_mode, raw_input=user_input,
                event_emitter=lambda evt: _emit(session_id, evt),
            )
            guard_result: PipelineResult = await malware_guard.validate(check_cmd, ctx)
            if not guard_result.allowed:
                reason = guard_result.block_reason or "Blocked by Malware Guard"
                await task_lifecycle.transition(action_id, TaskState.FAILED, reason)
                await _emit(session_id, TaskFailedEvent(
                    type=EventType.TASK_FAILED, session_id=session_id, task_id=action_id,
                    failed_at_step=0, reason=reason,
                ))
                await self._update_action(db, action_id, "failed",
                                          threat_level=guard_result.highest_risk.value, error_message=reason)
                return _result("blocked", f"Action blocked by Malware Guard: {reason}",
                               guard_result.highest_risk.value, reason)

            # 2. Consequential request → explicit user confirmation (same 120 s rule)
            if guard_result.requires_approval:
                await self._update_action(db, action_id, "awaiting_approval", requires_approval=True)
                answer = await hitl_manager.request(
                    action_id,
                    InterventionKind.CONFIRMATION,
                    "Confirmation required",
                    (
                        f"Your request \"{user_input[:200]}\" may have consequences that cannot be undone. "
                        "I paused before doing anything. Reply Approve to continue or Deny to stop this task."
                    ),
                    speak_text="I need your confirmation before I continue. Please approve or deny this task.",
                    options=["Approve", "Deny"],
                    allow_free_text=False,
                )
                if answer.option != "Approve":
                    await task_lifecycle.stop(action_id, TaskState.CANCELLED, "Declined by user")
                    await self._update_action(db, action_id, "cancelled", error_message="Declined by user")
                    return _result("cancelled", "Task cancelled — you declined the confirmation.")
                task_lifecycle.save_checkpoint(action_id, phase="confirmed")

            # 3. Execute in the browser
            await _emit(session_id, TaskStartedEvent(
                type=EventType.TASK_STARTED, session_id=session_id, task_id=action_id,
                original_intent=user_input, total_steps=20,
                highest_risk=guard_result.highest_risk.value, requires_any_approval=guard_result.requires_approval,
            ))
            await self._update_action(db, action_id, "running")
            page = await self._acquire_browser_page(action_id, session_id, user_id)
            task_lifecycle.save_checkpoint(action_id, phase="browser_execution")
            from app.services.web_engine import web_engine
            try:
                extra = {"prior_context": prior_context} if prior_context else {}
                if resume_answers:
                    extra["resume_answers"] = resume_answers
                if preapproved:
                    extra["preapproved"] = preapproved
                web_result = await web_engine.run_task(
                    task_query=user_input, url=url, session_id=session_id, task_id=action_id, page=page, **extra,
                )
            except TaskTerminated:
                raise
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Web engine execution error: {e}", exc_info=True)
                web_result = {"success": False, "error": str(e), "steps": 0}

            elapsed = (_time.perf_counter() - t0) * 1000
            steps = web_result.get("steps", 1)
            output = web_result.get("output", "")
            if user_id:
                ok = bool(web_result.get("success", False))
                # Outcome is stored as verified ONLY when the agent verified it.
                memory_recorder.submit(memory_service.finish_task(
                    action_id, user_id, status="completed" if ok else "failed",
                    summary=output if ok else (web_result.get("error") or output),
                    verified=ok and bool(web_result.get("verified")),
                    final_url=web_result.get("final_url"), extracted=web_result.get("extracted") or []))
            if web_result.get("success", False):
                await task_lifecycle.transition(action_id, TaskState.COMPLETED, "task completed")
                await _emit(session_id, TaskCompletedEvent(
                    type=EventType.TASK_COMPLETED, session_id=session_id, task_id=action_id,
                    steps_completed=steps, steps_failed=0, total_duration_ms=elapsed,
                ))
                await self._update_action(db, action_id, "completed",
                                          result={"output": output, "steps": steps, "duration_ms": elapsed})
                return _result("completed", output or f"Successfully executed web task across {steps} step(s).")

            fail_reason = web_result.get("error", "") or "Web task could not be completed"
            await task_lifecycle.transition(action_id, TaskState.FAILED, fail_reason)
            await _emit(session_id, TaskFailedEvent(
                type=EventType.TASK_FAILED, session_id=session_id, task_id=action_id,
                failed_at_step=steps, reason=fail_reason,
            ))
            await self._update_action(db, action_id, "failed", error_message=fail_reason,
                                      result={"error": fail_reason, "steps": steps, "duration_ms": elapsed})
            return _result("failed", fail_reason)

        except TaskTerminated as stop:
            final = "cancelled" if stop.state == TaskState.CANCELLED else "terminated"
            await self._update_action(db, action_id, "cancelled", error_message=stop.user_message)
            return _result(final, stop.user_message)
        except asyncio.CancelledError:
            # Runner cancelled (user cancel / shutdown). Record it, then propagate.
            record = task_lifecycle.get(action_id)
            if record is not None and not record.is_terminal:
                await task_lifecycle.transition(action_id, TaskState.CANCELLED, "Task runner cancelled")
            await self._update_action(db, action_id, "cancelled", error_message="Task cancelled")
            raise
        except Exception as e:
            record = task_lifecycle.get(action_id)
            if record is not None and not record.is_terminal:
                await task_lifecycle.transition(action_id, TaskState.FAILED, f"Internal error: {e}")
            await self._update_action(db, action_id, "failed", error_message=str(e)[:500])
            raise

    async def _acquire_browser_page(self, task_id: str, session_id: str, user_id: str):
        """Get the agent tab of the persistent Chrome session.

        Profile/browser problems are never guessed around: the user is asked
        (Retry / Cancel) through the shared HITL manager with the 120 s rule.
        """
        from app.services.browser_session import BrowserErrorCode, BrowserSessionError, browser_sessions
        from app.services.hitl_manager import InterventionKind, TaskTerminated, hitl_manager, task_lifecycle
        from app.services.task_lifecycle import TaskState

        profile_codes = {
            BrowserErrorCode.NO_PROFILE_SELECTED, BrowserErrorCode.PROFILE_NOT_AUTHORIZED,
            BrowserErrorCode.PROFILE_NOT_FOUND, BrowserErrorCode.PROFILE_IN_USE,
            BrowserErrorCode.PROFILE_NOT_OPEN, BrowserErrorCode.PROFILE_CONFLICT,
            BrowserErrorCode.EXISTING_DEBUGGING_DISABLED, BrowserErrorCode.CONSENT_NOT_GRANTED,
        }
        while True:
            try:
                page = await browser_sessions.page_for_session(session_id, user_id)
                task_lifecycle.save_checkpoint(task_id, browser_tab_url=page.url)
                return page
            except BrowserSessionError as exc:
                kind = (InterventionKind.PROFILE_UNAVAILABLE if exc.code in profile_codes
                        else InterventionKind.BROWSER_UNAVAILABLE)
                answer = await hitl_manager.request(
                    task_id, kind, "Browser access needed",
                    f"I could not open your Chrome session for this task. {exc.user_message} "
                    "Reply Retry when it is ready, or Cancel to stop this task.",
                    speak_text="I am having a problem accessing your Chrome profile. "
                               "Please check the browser and reply retry or cancel.",
                    options=["Retry", "Cancel"],
                    allow_free_text=False,
                )
                if answer.option != "Retry":
                    await task_lifecycle.stop(task_id, TaskState.CANCELLED, "Cancelled by user")
                    raise TaskTerminated(task_id, TaskState.CANCELLED, "Task cancelled.")

    async def _log_action(self, db, action_id, session_id, action_type, description,
                          command, status, threat_level, requires_approval, error_message=""):
        from app.models.models import ActionLog, ActionStatus, ThreatLevel as TL
        from app.services.memory_redaction import redact
        command, description = redact(command or ""), redact(description or "")   # no secrets at rest
        try:
            status_map = {
                "pending": ActionStatus.PENDING, "awaiting_approval": ActionStatus.AWAITING_APPROVAL,
                "completed": ActionStatus.COMPLETED, "failed": ActionStatus.FAILED,
                "cancelled": ActionStatus.CANCELLED, "dispatched": ActionStatus.RUNNING,
            }
            threat_map = {
                "none": TL.NONE, "low": TL.LOW, "medium": TL.MEDIUM,
                "high": TL.HIGH, "critical": TL.CRITICAL,
            }
            log = ActionLog(
                id=action_id, session_id=session_id, action_type=action_type,
                description=description, command=command[:1000],
                status=status_map.get(status, ActionStatus.PENDING),
                threat_level=threat_map.get(threat_level, TL.NONE),
                requires_approval=requires_approval, error_message=error_message,
                created_at=datetime.utcnow(),
            )
            db.add(log)
            await db.flush()
        except Exception as e:
            logger.error(f"Failed to log action: {e}")

    async def _update_action(
        self,
        db,
        action_id,
        status,
        requires_approval=None,
        threat_level=None,
        result=None,
        error_message=None,
    ):
        from app.models.models import ActionLog, ActionStatus, ThreatLevel as TL
        from sqlalchemy import select, update
        try:
            status_map = {
                "pending": ActionStatus.PENDING, "running": ActionStatus.RUNNING,
                "completed": ActionStatus.COMPLETED, "failed": ActionStatus.FAILED,
                "awaiting_approval": ActionStatus.AWAITING_APPROVAL, "cancelled": ActionStatus.CANCELLED,
            }
            update_vals = {
                "status": status_map.get(status, ActionStatus.COMPLETED),
            }
            if status not in {"pending", "running", "awaiting_approval"}:
                update_vals["completed_at"] = datetime.utcnow()
            if requires_approval is not None:
                update_vals["requires_approval"] = requires_approval
            if threat_level:
                threat_map = {"none": TL.NONE, "low": TL.LOW, "medium": TL.MEDIUM,
                              "high": TL.HIGH, "critical": TL.CRITICAL}
                update_vals["threat_level"] = threat_map.get(threat_level, TL.NONE)
            if result is not None:
                update_vals["result"] = result
            if error_message is not None:
                update_vals["error_message"] = error_message
            await db.execute(
                update(ActionLog).where(ActionLog.id == action_id).values(**update_vals)
            )
            await db.commit()
        except Exception as e:
            logger.error(f"Failed to update action: {e}")


# Singleton
orchestrator = ExecutionOrchestrator()
