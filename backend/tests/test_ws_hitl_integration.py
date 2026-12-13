"""End-to-end WebSocket tests for the Human-in-the-Loop confirmation flow.

Uses a temporary SQLite database and the stub LLM. The browser engine is
replaced by a recorder so the tests also prove that cancel/timeout never
close the browser session.
"""
import json
import os
import tempfile
import time

import pytest

from app.services.hitl_manager import TIMEOUT_TERMINATION_MESSAGE

_TMP = tempfile.mkdtemp(prefix="directact-test-")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_TMP}/test.db"
os.environ["GEMINI_API_KEY"] = ""
os.environ["OPENAI_API_KEY"] = ""
os.environ["AUDIT_LOG_PATH"] = f"{_TMP}/audit.log"

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.services import hitl_manager as hitl_module  # noqa: E402
from app.services.web_engine import web_engine  # noqa: E402
from app.services.browser_session import (  # noqa: E402
    BrowserErrorCode, BrowserSessionError, browser_sessions,
)

RISKY = "delete all my emails in gmail"


class FakePage:
    url = "about:blank"


class BrowserRecorder:
    """Stands in for Chrome. Any attempt to close the browser is recorded."""

    def __init__(self):
        self.closed = 0
        self.ran = []
        self.page = FakePage()
        self.failures_before_success = 0
        self.page_requests = 0

    async def run_task(self, task_query, url, session_id, task_id, page=None):
        assert page is self.page
        self.ran.append(task_query)
        return {"success": True, "output": "done", "steps": 1}

    async def page_for_session(self, session_id, user_id, profile_id=None):
        self.page_requests += 1
        if self.page_requests <= self.failures_before_success:
            raise BrowserSessionError(BrowserErrorCode.PROFILE_IN_USE, "test")
        return self.page

    async def close_browser(self, user_id, profile_id=None):
        self.closed += 1
        return True


@pytest.fixture
def client(monkeypatch):
    rec = BrowserRecorder()
    monkeypatch.setattr(web_engine, "run_task", rec.run_task)
    monkeypatch.setattr(browser_sessions, "page_for_session", rec.page_for_session)
    monkeypatch.setattr(browser_sessions, "close_browser", rec.close_browser)
    with TestClient(app) as c:
        email = f"u{time.time_ns()}@example.com"
        r = c.post("/api/v1/auth/register", json={"name": "T", "email": email, "password": "correct horse battery staple"})
        token = r.json()["token"]
        c.cookies.clear()          # this suite authenticates as a non-browser client (Bearer)
        sid = c.post("/api/v1/sessions", json={"name": "s"}, headers={"Authorization": f"Bearer {token}"}).json()["id"]
        yield c, token, sid, rec
        # Let background task jobs finish their DB writes before the app's event
        # loop shuts down (a job killed mid-transaction would leave SQLite locked).
        import asyncio
        from app.api.routes import websocket as ws_routes
        for _ in range(100):
            if all(job.done() for job in ws_routes._session_jobs.values()):
                break
            c.portal.call(asyncio.sleep, 0.1)


def _until(ws, pred, limit=300):
    for _ in range(limit):
        m = json.loads(ws.receive_text())
        if pred(m):
            return m
    raise AssertionError("expected message not received")


def _chat_reply(ws):
    """Collect one complete assistant text (text_chunk… until stream_end)."""
    text = ""
    while True:
        m = json.loads(ws.receive_text())
        if m["type"] == "text_chunk":
            text += m.get("content", "")
        elif m["type"] == "stream_end" and text:
            return text


def _open(c, token, sid):
    ws = c.websocket_connect(f"/ws/{sid}", subprotocols=["directact.v1", token])
    return ws


def test_confirmation_approve_runs_task(client):
    c, token, sid, rec = client
    with _open(c, token, sid) as ws:
        ws.send_text(json.dumps({"type": "chat_message", "content": RISKY, "target_engine": "web"}))
        req = _until(ws, lambda m: m["type"] == "intervention_requested")
        assert req["kind"] == "confirmation" and req["options"] == ["Approve", "Deny"]
        assert req["timeout_seconds"] == 120 and req["speak_text"] and req["message"]
        ws.send_text(json.dumps({"type": "intervention_response", "intervention_id": req["intervention_id"],
                                 "task_id": req["task_id"], "text": "approve", "channel": "voice"}))
        res = _until(ws, lambda m: m["type"] == "intervention_response_result")
        assert res["accepted"] is True
        done = _until(ws, lambda m: m["type"] == "task_state_changed" and m["state"] == "completed")
        assert done["task_id"] == req["task_id"]
    assert rec.ran == [RISKY] and rec.closed == 0


def test_deny_cancels_without_running_browser(client):
    c, token, sid, rec = client
    with _open(c, token, sid) as ws:
        ws.send_text(json.dumps({"type": "chat_message", "content": RISKY, "target_engine": "web"}))
        req = _until(ws, lambda m: m["type"] == "intervention_requested")
        ws.send_text(json.dumps({"type": "intervention_response", "intervention_id": req["intervention_id"], "text": "Deny"}))
        _until(ws, lambda m: m["type"] == "task_state_changed" and m["state"] == "cancelled")
        assert "declined" in _chat_reply(ws).lower()
    assert rec.ran == [] and rec.closed == 0


def test_unrelated_message_and_stale_reply_do_not_resolve(client):
    c, token, sid, rec = client
    with _open(c, token, sid) as ws:
        ws.send_text(json.dumps({"type": "chat_message", "content": RISKY, "target_engine": "web"}))
        req = _until(ws, lambda m: m["type"] == "intervention_requested")
        ws.send_text(json.dumps({"type": "chat_message", "content": "Approve"}))  # plain chat, not a reply
        assert "waiting for your reply" in _chat_reply(ws)
        ws.send_text(json.dumps({"type": "intervention_response", "intervention_id": "stale-id", "text": "Approve"}))
        bad = _until(ws, lambda m: m["type"] == "intervention_response_result")
        assert bad["accepted"] is False and bad["status"] == "not_found"
        ws.send_text(json.dumps({"type": "intervention_response", "intervention_id": req["intervention_id"], "text": "yes please"}))
        invalid = _until(ws, lambda m: m["type"] == "intervention_response_result")
        assert invalid["status"] == "invalid"
        assert len(hitl_module.hitl_manager.pending_for_session(sid)) == 1
        ws.send_text(json.dumps({"type": "cancel_task", "task_id": req["task_id"]}))
        _until(ws, lambda m: m["type"] == "task_state_changed" and m["state"] == "cancelled")
        assert "cancelled" in _chat_reply(ws).lower()
    assert rec.ran == [] and rec.closed == 0


def test_pending_intervention_survives_reconnect(client):
    c, token, sid, rec = client
    with _open(c, token, sid) as ws:
        ws.send_text(json.dumps({"type": "chat_message", "content": RISKY, "target_engine": "web"}))
        req = _until(ws, lambda m: m["type"] == "intervention_requested")
    with _open(c, token, sid) as ws2:  # UI reloaded
        again = _until(ws2, lambda m: m["type"] == "intervention_requested")
        assert again["intervention_id"] == req["intervention_id"] and again["deadline_at"] == req["deadline_at"]
        ws2.send_text(json.dumps({"type": "intervention_response", "intervention_id": req["intervention_id"], "text": "Approve"}))
        _until(ws2, lambda m: m["type"] == "task_state_changed" and m["state"] == "completed")
    assert rec.ran == [RISKY]


def test_no_reply_terminates_task_but_not_browser(client, monkeypatch):
    c, token, sid, rec = client
    monkeypatch.setattr(hitl_module.hitl_manager, "timeout_seconds", 1.0)
    monkeypatch.setattr(hitl_module.hitl_manager, "idle_hold_seconds", 0.0)   # old behaviour: end when the window passes
    with _open(c, token, sid) as ws:
        ws.send_text(json.dumps({"type": "chat_message", "content": RISKY, "target_engine": "web"}))
        req = _until(ws, lambda m: m["type"] == "intervention_requested")
        resolved = _until(ws, lambda m: m["type"] == "intervention_resolved")
        assert resolved["outcome"] == "timed_out"
        assert resolved["message"] == TIMEOUT_TERMINATION_MESSAGE
        _until(ws, lambda m: m["type"] == "task_state_changed" and m["state"] == "terminated")
        assert "no user response was received" in _chat_reply(ws)
        ws.send_text(json.dumps({"type": "intervention_response", "intervention_id": req["intervention_id"], "text": "Approve"}))
        late = _until(ws, lambda m: m["type"] == "intervention_response_result")
        assert late["status"] == "expired"
    assert rec.ran == [] and rec.closed == 0


PLAIN = "open example.com and read the headline"


def test_browser_unavailable_asks_user_then_retries(client):
    c, token, sid, rec = client
    rec.failures_before_success = 1
    with _open(c, token, sid) as ws:
        ws.send_text(json.dumps({"type": "chat_message", "content": PLAIN, "target_engine": "web"}))
        req = _until(ws, lambda m: m["type"] == "intervention_requested")
        assert req["kind"] == "profile_unavailable" and req["options"] == ["Retry", "Cancel"]
        assert "never closes" in req["message"]
        ws.send_text(json.dumps({"type": "intervention_response", "intervention_id": req["intervention_id"], "text": "Retry"}))
        _until(ws, lambda m: m["type"] == "task_state_changed" and m["state"] == "completed")
    assert rec.ran == [PLAIN] and rec.page_requests == 2 and rec.closed == 0


def test_browser_unavailable_cancel_stops_task(client):
    c, token, sid, rec = client
    rec.failures_before_success = 5
    with _open(c, token, sid) as ws:
        ws.send_text(json.dumps({"type": "chat_message", "content": PLAIN, "target_engine": "web"}))
        req = _until(ws, lambda m: m["type"] == "intervention_requested")
        ws.send_text(json.dumps({"type": "intervention_response", "intervention_id": req["intervention_id"], "text": "Cancel"}))
        _until(ws, lambda m: m["type"] == "task_state_changed" and m["state"] == "cancelled")
        assert "cancelled" in _chat_reply(ws).lower()     # job finished (DB committed) before the socket closes
    assert rec.ran == [] and rec.closed == 0


def test_chrome_routes_require_auth(client):
    c, token, sid, rec = client
    assert c.get("/api/v1/chrome/profiles").status_code == 401
    assert c.post("/api/v1/browser/connect").status_code == 401
    r = c.get("/api/v1/chrome/profiles", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200 and "profiles" in r.json()
    bad = c.post("/api/v1/browser/close", json={}, headers={"Authorization": f"Bearer {token}"})
    assert bad.status_code == 400 and rec.closed == 0          # never closes without explicit confirm


def test_completed_task_is_in_memory_api_and_isolated(client):
    c, token, sid, rec = client
    with _open(c, token, sid) as ws:
        ws.send_text(json.dumps({"type": "chat_message", "content": RISKY, "target_engine": "web"}))
        req = _until(ws, lambda m: m["type"] == "intervention_requested")
        ws.send_text(json.dumps({"type": "intervention_response", "intervention_id": req["intervention_id"],
                                 "text": "Approve"}))
        _until(ws, lambda m: m["type"] == "task_state_changed" and m["state"] == "completed")
    import asyncio
    from app.services.memory_service import memory_recorder
    hdr = {"Authorization": f"Bearer {token}"}
    task = None
    for _ in range(50):
        c.portal.call(memory_recorder.flush)
        tasks = c.get("/api/v1/memory/tasks", headers=hdr).json()["tasks"]
        task = next((t for t in tasks if t["id"] == req["task_id"]), None)
        if task and task["status"] == "completed":
            break
        c.portal.call(asyncio.sleep, 0.05)
    assert task and task["status"] == "completed" and task["outcome_summary"] == "done"
    assert task["verified"] is False  # recorder engine reported no verification
    detail = c.get(f"/api/v1/memory/tasks/{task['id']}", headers=hdr).json()
    kinds = [e["kind"] for e in detail["events"]]
    assert "requested" in kinds and "intervention" in kinds and "user_response" in kinds and "outcome" in kinds
    other = c.post("/api/v1/auth/register", json={"name": "O", "email": f"o{time.time_ns()}@example.com",
                                                   "password": "correct horse battery staple"}).json()["token"]
    ohdr = {"Authorization": f"Bearer {other}"}
    assert c.get(f"/api/v1/memory/tasks/{task['id']}", headers=ohdr).status_code == 404
    assert c.delete(f"/api/v1/memory/tasks/{task['id']}", headers=ohdr).status_code == 404
    assert c.get("/api/v1/memory/search", params={"q": "emails"}, headers=ohdr).json()["results"] == []
    assert c.delete("/api/v1/memory", headers=hdr).status_code == 400
    assert c.delete(f"/api/v1/memory/tasks/{task['id']}", headers=hdr).json() == {"deleted": True}
    assert c.get(f"/api/v1/memory/tasks/{task['id']}", headers=hdr).status_code == 404


def _user_id(c, token):
    r = c.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    return r.json()["id"]


def _wait_jobs(c):
    import asyncio
    from app.api.routes import websocket as ws_routes
    for _ in range(100):
        if all(job.done() for job in ws_routes._session_jobs.values()):
            return
        c.portal.call(asyncio.sleep, 0.05)


def _answer(ws):
    """Next assistant reply, skipping the connect greeting."""
    while True:
        text = _chat_reply(ws)
        if "Hey there" not in text:
            return text


def test_recall_answers_only_from_memory(client, monkeypatch):
    c, token, sid, rec = client
    # The memory-only answer must not depend on a live AI model's quota or network state.
    from app.services.llm_service import llm_service, KeyRotationManager
    monkeypatch.setattr(llm_service, "_rotation_manager", KeyRotationManager())
    from app.services.memory_service import memory_service
    uid = _user_id(c, token)

    async def seed():
        await memory_service.start_task(task_id=f"t-{time.time_ns()}", user_id=uid, session_id=sid,
                                        instruction="find the opening hours of the city library")
    c.portal.call(seed)
    with _open(c, token, sid) as ws:
        ws.send_text(json.dumps({"type": "chat_message", "content": "what did I look up about the library earlier?"}))
        reply = _answer(ws)
        assert "library" in reply.lower() and "history" in reply.lower()
        _wait_jobs(c)
        ws.send_text(json.dumps({"type": "chat_message", "content": "what did I buy on the other day previously?"}))
        reply2 = _answer(ws)
        assert "couldn't find" in reply2.lower()
    assert rec.ran == []


def test_continue_previous_task_resumes_from_checkpoint(client, monkeypatch):
    c, token, sid, rec = client
    from app.services.memory_service import memory_service
    from app.services.web_engine import web_engine as engine
    uid = _user_id(c, token)
    calls = []

    async def run_task(task_query, url, session_id, task_id, page=None, prior_context=None):
        calls.append({"q": task_query, "url": url, "prior": prior_context, "task_id": task_id})
        return {"success": True, "output": "finished", "steps": 2, "verified": True}
    monkeypatch.setattr(engine, "run_task", run_task)
    old = f"old-{time.time_ns()}"

    async def seed():
        await memory_service.start_task(task_id=old, user_id=uid, session_id=sid,
                                        instruction="collect the three newest posts from news.example.test")
        await memory_service.save_checkpoint(old, uid, {"url": "https://news.example.test/page/2", "step": 4,
                                                         "completed_actions": ["read post 1", "read post 2"]})
        await memory_service.set_status(old, "terminated", error="no reply")
    c.portal.call(seed)
    with _open(c, token, sid) as ws:
        ws.send_text(json.dumps({"type": "chat_message", "content": "continue my previous task"}))
        _until(ws, lambda m: m["type"] == "task_state_changed" and m["state"] == "completed")
    assert len(calls) == 1
    call = calls[0]
    assert call["q"] == "collect the three newest posts from news.example.test"
    assert call["url"] == "https://news.example.test/page/2"
    joined = "\n".join(call["prior"])
    assert "RESUMING" in joined and "read post 2" in joined
    from app.services.memory_service import memory_recorder

    async def check():
        await memory_recorder.flush()
        o = await memory_service.get_task(uid, old)
        n = await memory_service.get_task(uid, call["task_id"])
        return o, n
    o, n = c.portal.call(check)
    assert o["task"]["status"] == "resumed"
    assert n["task"]["resumed_from"] == old and n["task"]["status"] == "completed" and n["task"]["verified"] is True
    # nothing left to continue now
    _wait_jobs(c)
    with _open(c, token, sid) as ws:
        ws.send_text(json.dumps({"type": "chat_message", "content": "continue my previous task"}))
        assert "don't have an unfinished task" in _answer(ws)


def test_resume_by_explicit_task_id_from_history_panel(client, monkeypatch):
    c, token, sid, rec = client
    from app.services.memory_service import memory_service
    from app.services.web_engine import web_engine as engine
    uid = _user_id(c, token)
    calls = []

    async def run_task(task_query, url, session_id, task_id, page=None, prior_context=None):
        calls.append(task_query)
        return {"success": True, "output": "ok", "steps": 1}
    monkeypatch.setattr(engine, "run_task", run_task)
    a, b = f"a-{time.time_ns()}", f"b-{time.time_ns()}"
    other_token = c.post("/api/v1/auth/register", json={"name": "X", "email": f"x{time.time_ns()}@example.com",
                                                         "password": "correct horse battery staple"}).json()["token"]
    other_uid = _user_id(c, other_token)

    async def seed():
        for tid, instr in ((a, "compare two laptops on shop.test"), (b, "summarize the blog at blog.test")):
            await memory_service.start_task(task_id=tid, user_id=uid, session_id=sid, instruction=instr)
            await memory_service.set_status(tid, "failed", error="x")
        await memory_service.start_task(task_id="foreign-" + a, user_id=other_uid, session_id="s",
                                        instruction="someone else's task")
        await memory_service.set_status("foreign-" + a, "failed")
    c.portal.call(seed)
    with _open(c, token, sid) as ws:
        ws.send_text(json.dumps({"type": "chat_message", "content": "Continue", "resume_task_id": "foreign-" + a}))
        assert "can't be continued" in _answer(ws)
        _wait_jobs(c)
        ws.send_text(json.dumps({"type": "chat_message", "content": "Continue: summarize", "resume_task_id": b}))
        _until(ws, lambda m: m["type"] == "task_state_changed" and m["state"] == "completed")
    assert calls == ["summarize the blog at blog.test"]
