"""End-to-end: the safe email demo on the real Windows desktop, with the bundled offline practice mail app.

"Find my test report PDF, open the practice email application, prepare an email, attach the report and ask me
before sending."

Real parts: Windows UI Automation, the practice app's real windows and real Open-file dialog, the authorized
file layer, the desktop policy, the HITL manager, the lifecycle and the universal runner. Only the AI model is
scripted (a deterministic planner that reads the same prompt the real model gets), so the test is repeatable
and never calls an API. Nothing is ever sent anywhere: the practice app writes "sent" mail to a temp outbox.

Run:  python -m pytest -q -m desktop tests/test_desktop_practice_e2e.py
"""
from __future__ import annotations

import asyncio
import glob
import json
import os
import re
import subprocess
import sys

import pytest

pytestmark = [pytest.mark.desktop,
              pytest.mark.skipif(sys.platform != "win32", reason="Windows UI Automation only")]

try:   # pragma: no cover - environment probe
    import pywinauto  # noqa: F401
    HAVE_UIA = True
except Exception:   # pragma: no cover
    HAVE_UIA = False


class ScriptedPlanner:
    """Stands in for the AI model. It decides from the prompt only (window text + step history)."""

    is_configured = True

    def __init__(self, recipient: str) -> None:
        self.recipient = recipient
        self.calls = 0

    async def complete_json(self, prompt: str) -> dict:
        self.calls += 1
        if prompt.startswith("You are the intent-understanding stage"):
            return {"objective": "Email the test report to a recipient with the practice email app",
                    "route": "hybrid", "confidence": 0.9, "recipient": "", "recipient_is_address": False,
                    "app_hint": "practice email application",
                    "file": {"description": "test report PDF", "keywords": ["test", "report"],
                             "extensions": [".pdf"], "latest": False},
                    "subtasks": [{"environment": "file", "operation": "find", "goal": "Find the test report PDF"},
                                 {"environment": "desktop", "operation": "operate_app", "goal": "Email it",
                                  "capability": "email", "app_hint": "practice email application"}],
                    "prepared_content": {"subject": "Test report",
                                         "body": "Dear Sir/Madam,\n\nPlease find the test report attached.\n\nKind regards"},
                    "missing_information": [{"field": "recipient", "question": "Who should receive the email?"}],
                    "stop_before_send": False}
        if prompt.startswith("You verify whether"):
            return {"complete": True, "evidence": "shown on screen", "missing": ""}
        history = prompt.split("STEP HISTORY", 1)[1].split("CURRENT WINDOW:", 1)[0]
        window = prompt.split("CURRENT WINDOW:", 1)[1]
        attached = re.search(r"ATTACHMENTS VERIFIED IN THE WINDOW: (.*)", prompt).group(1).strip()
        path = re.search(r"FILES THE TASK USES \(already authorized\):\n- (.*)", prompt).group(1).strip()
        subject = re.search(r"- subject: (.*)", prompt).group(1).strip()
        title_line = next((ln for ln in window.splitlines() if ln.startswith("WINDOW ")), "")
        in_compose = "New message - Practice Mail" in title_line
        if "User DENIED" in history:
            return {"action": "done", "summary": "Draft prepared; sending was denied"}
        if "CONSEQUENTIAL ACTION PERFORMED" in history:
            return {"action": "done", "summary": f"Sent the email to {self.recipient}"}
        if not in_compose:
            return {"action": "click_element", "target": {"name": "New message", "role": "Button"}}
        if "fill" not in history.lower():
            return {"action": "fill_form", "fields": [
                {"label": "To", "value": self.recipient}, {"label": "Subject", "value": subject},
                {"label": "Message body", "value": "Dear Sir/Madam,\n\nPlease find the test report attached.\n\nKind regards"}]}
        if attached == "none yet":
            return {"action": "attach_file", "path": path}
        return {"action": "click_element", "target": {"name": "Send", "role": "Button"}}


def _kill_practice_processes() -> None:
    script = ("Get-CimInstance Win32_Process -Filter \"Name='powershell.exe'\" | "
              "Where-Object { $_.CommandLine -like '*practice_mail.ps1*' } | "
              "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }")
    subprocess.run(["powershell", "-NoProfile", "-Command", script], capture_output=True, timeout=60)


async def _drive(answers: dict, hitl, session_id: str, user_id: str, seen: list, stop: asyncio.Event) -> None:
    """Answer interventions like a user would: by title → reply."""
    while not stop.is_set():
        for req in hitl.pending_for_session(session_id):
            reply = next((v for k, v in answers.items() if k.lower() in req.title.lower()), "Cancel")
            seen.append({"title": req.title, "options": list(req.options), "details": dict(req.details or {}),
                         "reply": reply})
            hitl.submit_response(session_id=session_id, user_id=user_id, intervention_id=req.intervention_id,
                                 text=reply)
        await asyncio.sleep(0.2)


async def _run_demo(tmp_path, approve: bool):
    from app.core import database
    from app.services.desktop import runtime
    from app.services.desktop import settings_store as store
    from app.services.hitl_manager import HumanInterventionManager
    from app.services.task_lifecycle import TaskLifecycleManager
    from app.services.universal import routing
    from app.services.universal.runner import UniversalTaskRunner

    await database.init_db()
    user_id, session_id = f"user-e2e-{'a' if approve else 'd'}", "sess-e2e"
    docs = tmp_path / "Documents"
    (docs / "College").mkdir(parents=True)
    pdf = docs / "College" / "Test Report.pdf"
    pdf.write_bytes(b"%PDF-1.4\n% DirectAct test report\n" + b"0" * 2048)
    (docs / "holiday photo.png").write_bytes(b"\x89PNG....")
    outbox = tmp_path / "outbox"
    os.environ["DIRECTACT_PRACTICE_OUTBOX"] = str(outbox)
    await store.set_prefs(user_id, enabled=True)
    await store.add_folder(user_id, str(docs), "Documents", read=True, share=True)

    events: list[dict] = []

    async def emit(_sid, payload):
        events.append(payload)

    lifecycle = TaskLifecycleManager(emitter=emit)
    hitl = HumanInterventionManager(lifecycle, emitter=emit)
    llm = ScriptedPlanner("professor@example.edu")
    text = ("Find my test report PDF, open the practice email application, prepare an email, attach the report "
            "and ask me before sending.")
    assert routing.has_local_cues(text)
    env = await routing.discover_environment(user_id, llm_ready=True)
    assert env.desktop_available, env.desktop_reason
    intent = await routing.understand(text, env, llm)
    plan = routing.plan_route(intent, env)
    assert plan.route == "hybrid" and not plan.blocked, plan.reason

    runner = UniversalTaskRunner(llm, hitl, lifecycle, emitter=emit, stream_screenshots=False)
    seen: list = []
    stop = asyncio.Event()
    answers = {"Who should receive": "professor@example.edu",
               "Approve before": "Approve" if approve else "Deny"}
    driver = asyncio.create_task(_drive(answers, hitl, session_id, user_id, seen, stop))
    try:
        result = await asyncio.wait_for(runner.run(user_input=text, plan=plan, task_id=f"task-{user_id}",
                                                   session_id=session_id, user_id=user_id), timeout=240)
    finally:
        stop.set()
        await driver
        _kill_practice_processes()
        os.environ.pop("DIRECTACT_PRACTICE_OUTBOX", None)
        runtime.unregister_task(f"task-{user_id}")
    return result, seen, events, outbox


@pytest.mark.skipif(not HAVE_UIA, reason="pywinauto not installed")
async def test_email_demo_deny_sends_nothing(tmp_path):
    result, seen, events, outbox = await _run_demo(tmp_path, approve=False)
    titles = [s["title"] for s in seen]
    assert "Who should receive it?" in titles
    approvals = [s for s in seen if s["title"].startswith("Approve before")]
    assert approvals, (result.status, result.output, titles,
                       [e.get("output_summary") or e.get("error") for e in events if e.get("type") == "task_step_completed"])
    approval = approvals[0]
    d = approval["details"]
    assert d["type"] == "email_send"
    assert d["recipient"] == "professor@example.edu"
    assert d["subject"] == "Test report"
    assert [a["name"] for a in d["attachments"]] == ["Test Report.pdf"]
    assert d["attachments"][0]["verified"] is True
    assert set(approval["options"]) >= {"Approve", "Edit", "Deny"}
    assert result.status == "denied", result.output
    assert "nothing was sent" in result.output.lower()
    assert not glob.glob(str(outbox / "sent-*.json")), "a denied email must not be sent"
    assert any(e.get("type") == "task_route" and e.get("route") == "hybrid" for e in events)
    steps = [e for e in events if e.get("type") == "task_step_completed"]
    assert any(e.get("command_type") == "attach_file" and e.get("success") for e in steps)


@pytest.mark.skipif(not HAVE_UIA, reason="pywinauto not installed")
async def test_email_demo_approve_sends_to_practice_outbox(tmp_path):
    result, seen, events, outbox = await _run_demo(tmp_path, approve=True)
    assert result.status == "completed", result.output
    assert result.verified
    sent = glob.glob(str(outbox / "sent-*.json"))
    assert len(sent) == 1
    msg = json.loads(open(sent[0], encoding="utf-8-sig").read())
    assert msg["to"] == "professor@example.edu"
    assert msg["subject"] == "Test report"
    assert any(a.startswith("Test Report.pdf") for a in msg["attachments"])
    assert sum(1 for s in seen if s["title"].startswith("Approve before")) == 1
