"""Desktop mode as a general PC agent: OS folder discovery, folder/file/copy steps checked on disk, the messaging
flow (send authorized by the request, ambiguity, verification), multilingual plans and the Enter-sends rule.
No real application is driven and no AI model is called (a scripted planner stands in for the model)."""
from __future__ import annotations

import asyncio
import os
import sys
import time

import pytest

from app.services import desktop_mode as dm
from app.services.desktop.base import UIElement, UISnapshot, WindowInfo


# ── OS folder discovery ──────────────────────────────────────────────────────

@pytest.mark.skipif(sys.platform != "win32", reason="Windows known folders")
def test_standard_folders_come_from_the_os():
    from app.services.desktop.files import known_folders, known_folder_grants
    found = known_folders(refresh=True)
    assert "desktop" in found and os.path.isdir(found["desktop"])
    for g in known_folder_grants():
        assert g.read and g.write and not g.delete and not g.share


# ── a scripted planner (stands in for the model; returns what the model would) ──

class _Planner:
    is_configured = True

    def __init__(self, plan: dict):
        self.plan = plan

    async def complete_json(self, prompt: str) -> dict:
        assert "intent-understanding stage" in prompt[:200], "only the intent stage is expected here"
        return self.plan


async def _run(monkeypatch, tmp_path, plan: dict, answers=lambda t: "Cancel", text="task"):
    from app.services.desktop.files import FileAccessPolicy, FolderPermission
    from app.services.hitl_manager import HumanInterventionManager
    from app.services.task_lifecycle import TaskLifecycleManager
    desk, docs = tmp_path / "Desktop", tmp_path / "Documents"
    desk.mkdir(exist_ok=True)
    docs.mkdir(exist_ok=True)
    monkeypatch.setattr(dm, "known_folders", lambda refresh=False: {"desktop": str(desk), "documents": str(docs)})

    async def env(user_id, *, llm_ready):
        return dm.Environment(enabled=True, available=True, llm_ready=True, apps=[],
                              folders=[{"label": "Desktop", "path": str(desk), "read": True, "write": True},
                                       {"label": "Documents", "path": str(docs), "read": True, "write": True}])

    async def pol(user_id):
        return FileAccessPolicy([FolderPermission(path=str(desk), read=True, write=True, label="Desktop"),
                                 FolderPermission(path=str(docs), read=True, write=True, label="Documents")])
    monkeypatch.setattr(dm, "discover_environment", env)
    monkeypatch.setattr(dm, "load_policy", pol)
    lc = TaskLifecycleManager()
    hitl = HumanInterventionManager(lc)
    tid = f"pc-{time.time_ns()}"
    asked = []

    async def answer():
        for _ in range(400):
            await asyncio.sleep(0.02)
            for req in hitl.pending_for_session("s"):
                asked.append(req.title)
                hitl.submit_response(session_id="s", user_id="u", intervention_id=req.intervention_id,
                                     text=answers(req.title), channel="text", task_id=tid)

    async def emit(sid, p):
        pass
    bg = asyncio.create_task(answer())
    try:
        res = await asyncio.wait_for(dm.run_desktop_task(text=text, llm=_Planner(plan), hitl=hitl, lifecycle=lc,
                                                         task_id=tid, session_id="s", user_id="u", emitter=emit), 20)
    finally:
        bg.cancel()
    return res, asked, desk, docs


async def test_folder_on_the_desktop_then_a_file_inside_it(monkeypatch, tmp_path):
    plan = {"objective": "Create DirectActTest on the Desktop with hello.txt", "subtasks": [
        {"operation": "create_folder", "goal": "create the folder",
         "params": {"location": "desktop", "path": "DirectActTest"}},
        {"operation": "create_file", "goal": "create hello.txt",
         "params": {"location": "previous", "path": "hello.txt", "content": "Hello Direct Act"}}]}
    res, asked, desk, _ = await _run(monkeypatch, tmp_path, plan)
    assert res.status == "completed", res.output
    assert asked == []                                    # nothing to ask: place and names are clear
    assert (desk / "DirectActTest" / "hello.txt").read_text(encoding="utf-8") == "Hello Direct Act"


async def test_folder_without_a_place_goes_to_documents_and_is_reported(monkeypatch, tmp_path):
    plan = {"objective": "Create a folder College Project", "subtasks": [
        {"operation": "create_folder", "goal": "create", "params": {"path": "College Project"}}]}
    res, asked, _, docs = await _run(monkeypatch, tmp_path, plan)
    assert res.status == "completed" and (docs / "College Project").is_dir()
    assert str(docs / "College Project") in res.output and asked == []


async def test_copy_matching_files_into_a_new_folder(monkeypatch, tmp_path):
    (tmp_path / "Documents").mkdir()
    for n in ("a.pdf", "b.PDF", "notes.txt"):
        (tmp_path / "Documents" / n).write_bytes(b"%PDF data " + n.encode())
    plan = {"objective": "Copy PDFs into PDF Backup", "subtasks": [
        {"operation": "copy_files", "goal": "copy", "params": {"location": "documents", "extensions": [".pdf"],
                                                               "into": "PDF Backup"}}]}
    res, asked, _, docs = await _run(monkeypatch, tmp_path, plan)
    assert res.status == "completed", res.output
    assert sorted(os.listdir(docs / "PDF Backup")) == ["a.pdf", "b.PDF"]
    assert (docs / "a.pdf").exists() and (docs / "notes.txt").exists()        # originals untouched


async def test_overwriting_a_file_asks_first(monkeypatch, tmp_path):
    (tmp_path / "Desktop").mkdir()
    (tmp_path / "Desktop" / "x.txt").write_text("old", encoding="utf-8")
    plan = {"objective": "write x", "subtasks": [{"operation": "create_file", "goal": "write",
                                                  "params": {"location": "desktop", "path": "x.txt", "content": "new"}}]}
    res, asked, desk, _ = await _run(monkeypatch, tmp_path, plan, answers=lambda t: "Keep the existing file")
    assert asked == ["Replace the existing file?"] and res.status == "denied"
    assert (desk / "x.txt").read_text(encoding="utf-8") == "old"


async def test_unknown_folder_is_reported_not_invented(monkeypatch, tmp_path):
    plan = {"objective": "file in Nowhere", "subtasks": [{"operation": "create_file", "goal": "w",
                                                         "params": {"location": "Nowhere Folder", "path": "a.txt"}}]}
    res, _, _, _ = await _run(monkeypatch, tmp_path, plan)
    assert res.status == "failed" and "couldn't find a folder" in res.output
    assert not any(p.name == "a.txt" for p in tmp_path.rglob("a.txt"))


def test_paths_from_the_model_cannot_escape():
    assert dm._safe_rel("..\\..\\Windows\\x.txt") == os.path.join("Windows", "x.txt")
    assert not os.path.isabs(dm._safe_rel("C:/Users/x"))


# ── multilingual messaging plans ─────────────────────────────────────────────

def test_mixed_language_message_plan_keeps_the_translation_and_recipient():
    raw = {"objective": "Send Rahul a WhatsApp message in English", "app_hint": "WhatsApp",
           "message": {"recipient": "Rahul", "original": "mi 10 minutes madhe yetoy", "language": "English",
                       "text": "I'll be there in 10 minutes."},
           "subtasks": [{"operation": "operate_app", "goal": "send", "capability": "messaging", "app_hint": "WhatsApp"}]}
    plan = dm.plan_from_model(raw, "WhatsApp var Rahul la message kar ki mi 10 minutes madhe yetoy. English madhe send kar.")
    assert plan.message["text"] == "I'll be there in 10 minutes." and plan.message["recipient"] == "Rahul"
    assert [s.capability for s in plan.steps] == ["messaging"] and plan.missing == []


def test_message_without_recipient_asks_for_it():
    raw = {"objective": "send a message", "message": {"text": "hi"}, "subtasks": []}
    plan = dm.plan_from_model(raw, "send hi on whatsapp")
    assert plan.steps[0].capability == "messaging"
    assert [m["field"] for m in plan.missing] == ["recipient"]


def test_web_request_becomes_a_browser_step_in_desktop_mode():
    plan = dm.plan_from_model({"objective": "search", "needs_web": True, "subtasks": []}, "search the web for AI")
    assert plan.steps[0].capability == "browser"


# ── sending: Enter in a message box, authorized sends, ambiguity, verification ──

def _el(ref, role, name="", value=None, focused=False):
    return UIElement(ref=ref, role=role, name=name, value=value, focused=focused)


def _chat(*els, title="WhatsApp"):
    snap = UISnapshot(snapshot_id="t", window=WindowInfo(handle=1, title=title, process_name="WhatsApp.exe", process_id=1),
                      elements=list(els))
    for e in els:
        if e.focused:
            snap.focused_ref = e.ref
    return snap


def test_enter_in_a_chat_box_is_a_send_but_not_in_an_email_body():
    from app.services.desktop.actions import parse_action
    from app.services.desktop.policy import Level, classify
    enter = parse_action({"action": "press_key", "key": "enter"})
    chat = _chat(_el("d1", "Edit", "Type a message", "hello", focused=True), _el("d2", "Button", "Send"))
    d = classify(enter, chat)
    assert d.level == Level.CONFIRM and d.category == "send"
    mail = _chat(_el("d0", "Edit", "Subject", "x"), _el("d1", "Document", "Message body", "hi", focused=True),
                 _el("d2", "Button", "Send"))
    assert classify(enter, mail).level == Level.ALLOW
    search = _chat(_el("s", "Edit", "Search or start a new chat", "Saurabh", focused=True), _el("d2", "Button", "Send"))
    assert classify(enter, search).level == Level.ALLOW


def test_send_authorized_by_the_request_only_when_everything_matches():
    from app.services.desktop.agent import authorized_send_check
    auth = {"recipient": "Rahul", "text": "Hey bro, where are you?"}
    ok_snap = _chat(_el("h", "Text", "Rahul Patil"), _el("d1", "Edit", "Type a message", "Hey bro, where are you?"))
    assert authorized_send_check(ok_snap, auth)[0]
    wrong_text = _chat(_el("h", "Text", "Rahul Patil"), _el("d1", "Edit", "Type a message", "Hey bro"))
    assert not authorized_send_check(wrong_text, auth)[0]
    wrong_chat = _chat(_el("h", "Text", "Amit"), _el("d1", "Edit", "Type a message", "Hey bro, where are you?"))
    assert not authorized_send_check(wrong_chat, auth)[0]
    two = _chat(_el("a", "ListItem", "Rahul Patil"), _el("b", "ListItem", "Rahul Sharma"),
                _el("d1", "Edit", "Type a message", "Hey bro, where are you?"))
    grp = _chat(_el("h", "Text", "Rahul Patil"), _el("g", "ListItem", "Trip 2K25 Rahul Patil is also in this group"),
                _el("d1", "Edit", "Type a message", "Hey bro, where are you?"))
    assert authorized_send_check(grp, auth)[0]                 # a group that mentions Rahul is not another Rahul
    ok, why, others = authorized_send_check(two, auth)
    assert not ok and others == ["Rahul Patil", "Rahul Sharma"]


def test_sent_message_is_verified_in_the_conversation_not_in_the_box():
    from app.services.desktop.agent import message_visible
    text = "I'll be there in 10 minutes."
    assert not message_visible(_chat(_el("d1", "Edit", "Type a message", text)), text)
    assert message_visible(_chat(_el("m", "ListItem", f"{text} 11:02 am Delivered"),
                                 _el("d1", "Edit", "Type a message", "")), text)
