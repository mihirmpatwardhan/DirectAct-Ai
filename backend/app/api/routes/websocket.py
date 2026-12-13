"""
WebSocket Route — Phase 2–4: Full pipeline integration.
  - Real Gemini LLM streaming
  - Hybrid Task Router classification
  - Orchestrator → Security Guard → Action Log
  - Viewport screenshot streaming
  - Session authentication: HttpOnly cookie (browsers) or opaque token in the subprotocol (CLI)
  - Per-message session revalidation; sign-out closes the socket (4001)
  - Per-user session ownership enforcement
"""
import json
import uuid
import random
import logging
import asyncio
from datetime import datetime
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from sqlalchemy import select
from app.core.config import settings
from app.core.rate_limit import limiter
from app.core.websocket_manager import manager
from app.core.database import AsyncSessionLocal
from app.core.auth_utils import origin_allowed, session_still_valid, user_for_websocket
from app.models.models import Message, MessageRole, Session as SessionModel
from app.services.llm_service import llm_service, strip_planner_artifacts
from app.services.orchestrator import orchestrator

from app.services.hitl_manager import hitl_manager, task_lifecycle
from app.services.task_lifecycle import TaskState

logger = logging.getLogger(__name__)

_greeting_locks: dict[str, asyncio.Lock] = {}
router = APIRouter()


@router.websocket("/ws/{session_id}")
async def websocket_endpoint(websocket: WebSocket, session_id: str):
    """
    Real-time channel for one conversation.

    Authentication happens on the handshake: the browser's HttpOnly session cookie
    (Origin must be an allowed app origin), or for non-browser clients an opaque
    session token as the second Sec-WebSocket-Protocol value. Tokens are never
    accepted in the URL. Every incoming message re-checks the session, and signing
    out closes the socket with code 4001.
    """
    # ── 1. Authenticate ──────────────────────────────────────────────────────
    subprotocol, header_token = _token_from_subprotocol(websocket.headers.get("sec-websocket-protocol", ""))
    if websocket.query_params.get("token"):
        await websocket.close(code=4001, reason="Tokens in URLs are not accepted")
        logger.warning("WS rejected (token in query string): session=%s", session_id)
        return
    if not origin_allowed(websocket.headers.get("origin"), websocket.headers.get("host")):
        await websocket.close(code=4003, reason="Origin not allowed")
        logger.warning("WS rejected (origin %r): session=%s", websocket.headers.get("origin"), session_id)
        return
    async with AsyncSessionLocal() as auth_db:
        user, auth_sid = await user_for_websocket(websocket, auth_db, header_token)

    if user is None:
        await websocket.close(code=4001, reason="Authentication required")
        logger.warning("WS rejected (no auth): session=%s", session_id)
        return

    user_id = str(user.id)

    # ── 2. Verify session ownership ──────────────────────────────────────────
    async with AsyncSessionLocal() as sess_db:
        result = await sess_db.execute(
            select(SessionModel).where(SessionModel.id == session_id)
        )
        session_record = result.scalar_one_or_none()

    if session_record is None:
        await websocket.close(code=4004, reason="Session not found")
        logger.warning(f"WS rejected (session not found): session={session_id}, user={user_id}")
        return

    if session_record.user_id != user_id:
        await websocket.close(code=4003, reason="Access denied")
        logger.warning(
            f"WS rejected (ownership mismatch): session={session_id}, "
            f"owner={session_record.user_id}, requester={user_id}"
        )
        return

    # ── 3. Accept & Run ──────────────────────────────────────────────────────
    await manager.connect(websocket, session_id, subprotocol=subprotocol, auth_session_id=auth_sid, user_id=user_id)
    logger.info(f"WS connected: session={session_id}, user={user_id}")

    # Run the optional greeting in the background. This lets the receive loop
    # accept a command immediately after the socket opens instead of making
    # the first user message race the greeting handshake.
    greeting_started = asyncio.Event()
    greeting_task = asyncio.create_task(_send_greeting_if_empty(session_id, greeting_started))

    await manager.send_status(session_id, "connected", {
        "session_id": session_id,
        "message": "Direct Act connected",
        "llm_provider": llm_service.active_provider,
        "llm_ready": llm_service.is_configured,
    })

    # Re-deliver interventions still waiting for this session (e.g. after a
    # reload or reconnect). Their server-side deadline is unchanged.
    for pending in hitl_manager.pending_for_session(session_id):
        await manager.send_to_session(session_id, pending.to_event_payload())

    try:
        while True:
            data = await websocket.receive_text()
            if not await session_still_valid(auth_sid):
                manager.disconnect(websocket, session_id)
                await websocket.close(code=4001, reason="Session ended")
                logger.info("WS closed (session no longer valid): session=%s", session_id)
                return
            if len(data) > MAX_WS_FRAME_CHARS:
                await manager.send_error(session_id, "Message too large.")
                continue
            if limiter.hit(f"ws:{user_id}", limit=120, window_s=60):
                await manager.send_error(session_id, "Too many messages — slow down a little.")
                continue
            try:
                payload = json.loads(data)
                if not isinstance(payload, dict):
                    raise ValueError("payload must be an object")
                event_type = payload.get("type", "unknown")
                logger.debug(f"WS event: type={event_type}, session={session_id}")

                if event_type == "ping":
                    await manager.send_to_session(session_id, {"type": "pong"})

                elif event_type == "chat_message":
                    # A first message that arrives before the greeting began makes the greeting pointless (it would
                    # appear as a reply to that message): drop it. One already streaming is finished first.
                    if not greeting_task.done() and not greeting_started.is_set():
                        greeting_task.cancel()
                    try:
                        await greeting_task
                    except asyncio.CancelledError:
                        pass
                    await _start_chat_job(
                        session_id=session_id,
                        user_content=payload.get("content", ""),
                        target_engine=payload.get("execution_mode") or payload.get("target_engine"),
                        user_id=user_id,
                        resume_task_id=payload.get("resume_task_id"),
                    )

                elif event_type == "intervention_response":
                    await _handle_intervention_response(session_id, user_id, payload)

                elif event_type == "intervention_activity":
                    # The user is typing / pasting / dictating a reply: restart the inactivity window.
                    await hitl_manager.activity(session_id=session_id, user_id=user_id,
                                                intervention_id=str(payload.get("intervention_id") or ""),
                                                kind=str(payload.get("kind") or "typing"))

                elif event_type == "cancel_task":
                    await _handle_cancel_task(session_id, user_id, payload.get("task_id", ""))

                elif event_type == "emergency_stop":
                    await _handle_emergency_stop(session_id, user_id)

                elif event_type == "connect_browser":
                    await _handle_connect_browser(session_id, user_id)

                elif event_type == "close_browser":
                    # Closing Chrome is never automatic; the UI must send confirm=true.
                    await _handle_close_browser(session_id, user_id, bool(payload.get("confirm")))

                else:
                    await manager.send_to_session(session_id, {
                        "type": "ack",
                        "received_type": event_type,
                    })

            except json.JSONDecodeError:
                await manager.send_error(session_id, "Invalid JSON payload")
            except Exception as e:
                logger.error(f"Error handling WS message in session {session_id}: {e}", exc_info=True)
                await manager.send_error(session_id, f"Error processing message: {str(e)[:150]}")

    except (WebSocketDisconnect, RuntimeError):
        manager.disconnect(websocket, session_id)
        logger.info(f"WS disconnected: session={session_id}, user={user_id}")
    finally:
        # FIX: always cancel the greeting task to avoid orphaned coroutines
        if not greeting_task.done():
            greeting_task.cancel()
            try:
                await greeting_task
            except asyncio.CancelledError:
                pass


WS_SUBPROTOCOL = "directact.v1"
MAX_WS_FRAME_CHARS = 64_000
MAX_CHAT_CHARS = 8_000


def _token_from_subprotocol(header: str) -> tuple[str | None, str | None]:
    """Parse "directact.v1, <opaque session token>" → ("directact.v1", token)."""
    parts = [p.strip() for p in (header or "").split(",") if p.strip()]
    if WS_SUBPROTOCOL in parts:
        others = [p for p in parts if p != WS_SUBPROTOCOL]
        return WS_SUBPROTOCOL, (others[0] if others else None)
    return None, None


_origin_allowed = origin_allowed   # kept for older imports


GREETING_MESSAGES = [
    "👋 Hey there — I'm **Direct Act**. Tell me what you need done on the web: I work in your own Chrome, "
    "show every step, and ask before sending, buying, posting or deleting anything.",
]


async def _send_greeting_if_empty(session_id: str, started: "asyncio.Event | None" = None) -> None:
    """
    Stream a greeting assistant message if the session has no prior messages.
    Persists the greeting to the DB so it loads on reconnect. Waits a moment first so that a message the
    app sends right after connecting (a new conversation's first request) can cancel it.
    """
    await asyncio.sleep(0.8)
    lock = _greeting_locks.setdefault(session_id, asyncio.Lock())
    async with lock:
        async with AsyncSessionLocal() as db:
            result = await db.execute(
                select(Message)
                .where(Message.session_id == session_id)
                .limit(1)
            )
            existing = result.scalar_one_or_none()
            if existing:
                return  # Already has messages — skip greeting

            greeting = random.choice(GREETING_MESSAGES)
            msg_id = str(uuid.uuid4())
            if started is not None:
                started.set()

            words = greeting.split(" ")
            for i in range(0, len(words), 4):
                chunk = " ".join(words[i:i + 4]) + " "
                await manager.send_text_chunk(session_id, chunk, msg_id)
                await asyncio.sleep(0.04)

            await manager.send_stream_end(session_id, msg_id)

            greeting_msg = Message(
                id=msg_id,
                session_id=session_id,
                role=MessageRole.ASSISTANT,
                content=greeting,
                created_at=datetime.utcnow(),
            )
            db.add(greeting_msg)
            await db.commit()


# ────────────────────────────────────────────────
# Event Handlers
# ────────────────────────────────────────────────

# ────────────────────────────────────────────────
# Task jobs, interventions and cancellation
# ────────────────────────────────────────────────

# One running chat/task job per session. Jobs run outside the receive loop so
# the socket can still deliver intervention replies, cancels and pings while a
# browser task is executing or waiting for the user.
_session_jobs: dict[str, asyncio.Task] = {}


async def _send_notice(session_id: str, text: str) -> None:
    msg_id = str(uuid.uuid4())
    await manager.send_text_chunk(session_id, text, msg_id)
    await manager.send_stream_end(session_id, msg_id)


async def _start_chat_job(session_id: str, user_content: str, target_engine, user_id: str,
                          resume_task_id: str | None = None) -> None:
    if not isinstance(user_content, str) or not user_content.strip():
        return
    if len(user_content) > MAX_CHAT_CHARS:
        await _send_notice(session_id, f"⚠️ That message is too long (limit {MAX_CHAT_CHARS:,} characters).")
        return
    # Exactly two execution modes, chosen by the user: browser | desktop. Older clients sent web/auto
    # (→ browser) or file/hybrid (→ desktop); anything else is refused rather than guessed.
    from app.services.execution_mode import normalize_mode
    raw_mode = target_engine
    target_engine = normalize_mode(raw_mode, default="") if raw_mode is not None else "browser"
    if raw_mode == "web":
        target_engine = "web"          # browser mode, explicitly a web task (no query classification)
    if not target_engine:
        await _send_notice(session_id, "⚠️ Choose Browser or Desktop mode before sending a task.")
        return
    if limiter.hit(f"chat:{user_id}", limit=20, window_s=60):
        await _send_notice(session_id, "⏳ You're sending instructions very quickly — wait a moment and try again.")
        return
    running = _session_jobs.get(session_id)
    if (running is not None and not running.done()) or task_lifecycle.active_for_session(session_id):
        pending = hitl_manager.pending_for_session(session_id)
        if pending:
            notice = ("⏸️ A task is waiting for your reply to: **" + pending[0].title + "**. "
                      "Answer that request (or cancel the task) before starting something new.")
        else:
            notice = "⏳ A task is still running in this session. Wait for it to finish or cancel it first."
        await _send_notice(session_id, notice)
        return

    async def _job() -> None:
        try:
            await _handle_chat_message(
                session_id=session_id, user_content=user_content,
                target_engine=target_engine, user_id=user_id, resume_task_id=resume_task_id,
            )
        except asyncio.CancelledError:
            await _send_notice(session_id, "⏹️ Task cancelled. Your browser and applications were left open.")
        except Exception as exc:
            logger.error(f"Chat job failed in session {session_id}: {exc}", exc_info=True)
            await manager.send_error(session_id, f"Error processing message: {str(exc)[:150]}")
        finally:
            if _session_jobs.get(session_id) is asyncio.current_task():
                _session_jobs.pop(session_id, None)

    _session_jobs[session_id] = asyncio.create_task(_job())


async def _handle_intervention_response(session_id: str, user_id: str, payload: dict) -> None:
    """Route a text or voice reply to the exact pending intervention it names."""
    intervention_id = str(payload.get("intervention_id") or "")
    result = hitl_manager.submit_response(
        session_id=session_id,
        user_id=user_id,
        intervention_id=intervention_id,
        text=str(payload.get("text") or ""),
        channel=str(payload.get("channel") or "text"),
        task_id=payload.get("task_id") or None,
    )
    await manager.send_to_session(session_id, {
        "type": "intervention_response_result",
        "intervention_id": intervention_id,
        "status": result.status.value,
        "accepted": result.accepted,
        "message": result.message,
    })
    # A reply that arrives just after the 120 s deadline is still the user's answer: resume the paused task
    # from its checkpoint with it instead of dropping it.
    text = str(payload.get("text") or "").strip()
    if result.status.value == "expired" and text and hitl_manager.paused_for_session(session_id, user_id):
        await _start_chat_job(session_id, text, None, user_id)


async def _handle_cancel_task(session_id: str, user_id: str, task_id: str) -> None:
    record = task_lifecycle.get(task_id)
    if record is None or record.session_id != session_id or record.user_id != user_id:
        await manager.send_error(session_id, "No such task in this session")
        return
    stopped = await task_lifecycle.stop(task_id, TaskState.CANCELLED, "Cancelled by user")
    if not stopped:
        await manager.send_error(session_id, f"Task already {record.state.value}")


async def _handle_emergency_stop(session_id: str, user_id: str) -> None:
    """Stop button: refuse every further desktop action and cancel all of this user's running tasks."""
    from app.services.desktop import runtime as desktop_runtime
    stopped_desktop = desktop_runtime.emergency_stop(user_id)
    stopped = []
    for record in task_lifecycle.active_for_user(user_id):
        if await task_lifecycle.stop(record.task_id, TaskState.CANCELLED, "Emergency stop"):
            stopped.append(record.task_id)
    try:
        from app.services.audit_log import audit_logger
        audit_logger.append(action_id="emergency-stop", session_id=session_id, check_name="emergency_stop",
                            verdict="BLOCK", risk_level="high",
                            reason=f"User pressed Stop: {len(set(stopped) | set(stopped_desktop))} task(s) stopped")
    except Exception:
        pass
    await manager.send_to_session(session_id, {"type": "emergency_stop_result", "stopped": sorted(set(stopped) |
                                                                                                set(stopped_desktop))})


async def _handle_chat_message(
    session_id: str,
    user_content: str,
    target_engine: str = None,
    user_id: str = "",
    resume_task_id: str | None = None,
) -> None:
    """
    Full pipeline:
      1. Persist user message
      2. Run orchestrator (route → security → action log → approval gate)
      3. Stream LLM response
      4. Persist assistant message
    Session ownership is already verified by the websocket_endpoint caller.
    """
    if not user_content.strip():
        return

    async with AsyncSessionLocal() as db:
        # Verify session (existence only — ownership already confirmed at connect time)
        result = await db.execute(select(SessionModel).where(SessionModel.id == session_id))
        session = result.scalar_one_or_none()
        if not session:
            await manager.send_error(session_id, f"Session {session_id} not found")
            return

        # 1. Persist user message
        user_msg = Message(
            id=str(uuid.uuid4()),
            session_id=session_id,
            role=MessageRole.USER,
            content=user_content,
            created_at=datetime.utcnow(),
        )
        db.add(user_msg)
        # Commit now: a flushed-but-open write transaction would hold SQLite's write lock for the whole task
        # (minutes for desktop/browser work), and every other write during it — app permissions, task
        # records, memory — failed with "database is locked".
        await db.commit()

        # 2. Orchestrator pipeline (routing + security + action log)
        try:
            orch_result = await orchestrator.process(
                user_input=user_content,
                session_id=session_id,
                db=db,
                target_engine=target_engine,
                user_id=user_id,
                resume_task_id=resume_task_id if isinstance(resume_task_id, str) else None,
            )
        except Exception as orch_err:
            logger.error(f"Orchestrator pipeline error: {orch_err}", exc_info=True)
            msg_id = str(uuid.uuid4())
            error_msg = "⚠️ Something went wrong while running this request. Details were written to the server log."
            await manager.send_text_chunk(session_id, error_msg, msg_id)
            await manager.send_stream_end(session_id, msg_id)
            return

        # 3. Load conversation history for LLM context
        history_result = await db.execute(
            select(Message)
            .where(Message.session_id == session_id)
            .where(Message.role != MessageRole.SYSTEM)
            .order_by(Message.created_at)
            .limit(20)
        )
        history_msgs = history_result.scalars().all()
        history = [
            {"role": m.role.value, "content": m.content}
            for m in history_msgs
            if m.id != user_msg.id
        ]

        # Build enriched prompt if orchestrator has context
        enriched_prompt = _build_enriched_prompt(user_content, orch_result)

        # 4. Stream a response. Automation tasks already executed through the
        # deterministic engines above, so do not make a second LLM call just
        # to narrate them. This keeps actions fast and works when API quota is
        # exhausted; only pure questions need the LLM.
        msg_id = str(uuid.uuid4())
        full_response = ""
        start_time = datetime.utcnow()

        if orch_result.status == "memory_answer" and not (orch_result.memory_usable and llm_service.is_configured):
            # Deterministic, memory-grounded reply (no records, ambiguity, or no LLM):
            # nothing is invented.
            full_response = orch_result.output
            await manager.send_text_chunk(session_id, full_response, msg_id)
            await manager.send_stream_end(session_id, msg_id)
        elif orch_result.task_type in ("desktop", "mode"):
            out = orch_result.output or ""
            icon = {"completed": "✅", "completed_unverified": "⚠️", "denied": "🛑", "blocked": "🛡️",
                    "cancelled": "⏹️", "terminated": "⏹️", "failed": "⚠️", "wrong_mode": "🔀"}.get(orch_result.status, "ℹ️")
            if orch_result.status == "completed_unverified":
                out = f"{out}\n\n(I could not fully verify this on screen — please check.)"
            full_response = f"{icon} {out}".strip()
            await manager.send_text_chunk(session_id, full_response, msg_id)
            await manager.send_stream_end(session_id, msg_id)
        elif orch_result.task_type == "web":
            if orch_result.status in {"cancelled", "terminated"}:
                full_response = f"⏹️ {orch_result.output} Your browser was left open."
            elif orch_result.status == "blocked":
                full_response = f"🛡️ Action blocked: {orch_result.block_reason or 'security policy'}"
            elif orch_result.status == "failed":
                out = getattr(orch_result, "output", "")
                full_response = f"⚠️ Task could not be completed: {out}" if out else "⚠️ The action could not be completed. Check the Timeline for the exact error."
            else:
                out = getattr(orch_result, "output", "")
                if out:
                    full_response = out if out.startswith("✅") else f"✅ {out}"
                else:
                    full_response = "✅ Action executed. Check the Timeline for details."
            await manager.send_text_chunk(session_id, full_response, msg_id)
            await manager.send_stream_end(session_id, msg_id)
        else:
            try:
                sanitized_sent = ""
                async for chunk in llm_service.stream_response(history, enriched_prompt):
                    full_response += chunk
                    sanitized = strip_planner_artifacts(full_response)
                    if not sanitized:
                        continue
                    if sanitized.startswith(sanitized_sent):
                        delta = sanitized[len(sanitized_sent):]
                    else:
                        delta = sanitized
                    sanitized_sent = sanitized
                    if delta:
                        await manager.send_text_chunk(session_id, delta, msg_id)
                full_response = strip_planner_artifacts(full_response) or full_response
            except Exception as e:
                logger.error(f"LLM streaming failed: {e}", exc_info=True)
                error_msg = f"\n\n⚠️ *Streaming error: {str(e)[:200]}*"
                full_response += error_msg
                await manager.send_text_chunk(session_id, error_msg, msg_id)
            finally:
                await manager.send_stream_end(session_id, msg_id)

        # 5. Persist assistant message
        duration_ms = (datetime.utcnow() - start_time).total_seconds() * 1000
        assistant_msg = Message(
            id=msg_id,
            session_id=session_id,
            role=MessageRole.ASSISTANT,
            content=full_response,
            created_at=datetime.utcnow(),
            tokens_used=len(full_response.split()),
        )
        db.add(assistant_msg)
        session.updated_at = datetime.utcnow()
        await db.commit()

        logger.info(
            f"Chat: session={session_id}, provider={llm_service.active_provider}, "
            f"task={orch_result.decision.task_type.value}, duration={duration_ms:.0f}ms"
        )


async def _handle_connect_browser(session_id: str, user_id: str) -> None:
    """Start or attach the persistent Chrome session for the user's active profile."""
    from app.services.browser_session import BrowserSessionError, browser_sessions
    try:
        status = await browser_sessions.connect(user_id)
        await manager.send_status(session_id, "browser_ready", status.as_dict())
    except BrowserSessionError as exc:
        await manager.send_status(session_id, "browser_error", {"code": exc.code.value, "message": exc.user_message})


async def _handle_close_browser(session_id: str, user_id: str, confirmed: bool) -> None:
    """Quit Chrome — only on an explicit, confirmed user request."""
    from app.services.browser_session import browser_sessions
    if not confirmed:
        await manager.send_error(session_id, "Closing Chrome requires confirmation")
        return
    closed = await browser_sessions.close_browser(user_id)
    await manager.send_status(session_id, "browser_closed" if closed else "browser_not_connected", {})


# ────────────────────────────────────────────────
# Helpers
# ────────────────────────────────────────────────

def _build_enriched_prompt(user_input: str, orch_result) -> str:
    """
    Enrich the user prompt with routing context so the LLM can give
    a more precise, action-aware response.
    """
    if getattr(orch_result, "status", "") == "memory_answer":
        from app.services.memory_context import MEMORY_ANSWER_RULES
        return (f"[SYSTEM CONTEXT — do not repeat this header]\n{MEMORY_ANSWER_RULES}\n\n"
                f"{orch_result.memory_prompt}\n\nUSER QUESTION: {user_input}")
    decision = orch_result.decision
    task_type = decision.task_type.value

    if task_type == "query":
        return user_input  # Pure query — pass through unchanged

    context_lines = [
        f"[SYSTEM CONTEXT — do not repeat this to user]",
        f"Task classified as: {task_type.upper()}",
        f"Intent: {decision.extracted_intent}",
        f"Confidence: {decision.confidence:.0%}",
        f"Orchestrator status: {orch_result.status}",
        f"Threat level: {orch_result.threat_level}",
    ]

    if orch_result.status == "blocked":
        context_lines.append(f"BLOCKED REASON: {orch_result.block_reason}")
        context_lines.append("Tell the user this action was blocked by the security guard and why.")
    elif orch_result.status == "awaiting_approval":
        context_lines.append("Tell the user this action requires approval before executing. It is shown in the Approvals panel on the right.")
    elif task_type == "web":
        url = decision.parameters.get("url", "")
        if url:
            context_lines.append(f"Target URL: {url}")
        context_lines.append("Briefly describe what you will do on the web. Mention the Viewport panel will show live progress.")

    context = "\n".join(context_lines)
    return f"{user_input}\n\n---\n{context}"
