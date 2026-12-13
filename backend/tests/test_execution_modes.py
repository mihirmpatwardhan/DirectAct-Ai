"""Two execution modes (Browser, Desktop): backend isolation, persistence, resume and the desktop engine's
safety rules. No real application or browser is driven and no AI model is called."""
from __future__ import annotations

import asyncio
import importlib
import os
import time

import pytest

from app.services import execution_mode as modes
from app.services.desktop.base import AppInfo, DesktopError, DesktopErrorKind, UIElement, UISnapshot, WindowInfo


# ── mode values ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,mode", [("browser", "browser"), ("desktop", "desktop"), ("web", "browser"),
                                      ("auto", "browser"), (None, "browser"), ("file", "desktop"),
                                      ("hybrid", "desktop"), ("DESKTOP", "desktop")])
def test_normalize_mode_has_exactly_two_values(raw, mode):
    assert modes.normalize_mode(raw) == mode


def test_unknown_mode_is_not_guessed():
    assert modes.normalize_mode("teleport", default="") == ""
    with pytest.raises(ValueError):
        modes.ExecutionContext("files", "x")


def test_subtasks_inherit_the_mode():
    ctx = modes.ExecutionContext(modes.DESKTOP, "goal", task_id="t1")
    assert ctx.child("sub").execution_mode == modes.DESKTOP


# ── isolation ────────────────────────────────────────────────────────────────

def test_browser_task_cannot_run_desktop_actions():
    modes.register(modes.ExecutionContext(modes.BROWSER, "x", task_id="iso-b"))
    try:
        with pytest.raises(modes.ModeViolation):
            modes.require_mode("iso-b", modes.DESKTOP, "click")
        modes.require_mode("iso-b", modes.BROWSER)          # its own provider is fine
    finally:
        modes.unregister("iso-b")


def test_desktop_task_cannot_run_browser_actions():
    modes.register(modes.ExecutionContext(modes.DESKTOP, "x", task_id="iso-d"))
    try:
        with pytest.raises(modes.ModeViolation):
            modes.require_mode("iso-d", modes.BROWSER)
    finally:
        modes.unregister("iso-d")


async def test_desktop_agent_refuses_a_browser_task():
    from app.services.desktop.agent import DesktopAgent, DesktopTaskSpec
    from app.services.desktop.files import FileAccessPolicy
    modes.register(modes.ExecutionContext(modes.BROWSER, "x", task_id="iso-agent"))
    try:
        agent = DesktopAgent(llm=None, hitl=None, lifecycle=None, executor=None)
        with pytest.raises(modes.ModeViolation):
            await agent.run(task_id="iso-agent", session_id="s", user_id="u", spec=DesktopTaskSpec(goal="x"),
                            files=FileAccessPolicy([]))
    finally:
        modes.unregister("iso-agent")


async def test_web_engine_refuses_a_desktop_task():
    from app.services.web_engine import web_engine
    modes.register(modes.ExecutionContext(modes.DESKTOP, "x", task_id="iso-web"))
    try:
        res = await web_engine.run_task(task_query="search", task_id="iso-web", page=object())
        assert res["success"] is False and res.get("mode_violation")
    finally:
        modes.unregister("iso-web")


@pytest.mark.parametrize("text", ["Open Notepad and write a shopping list", "open excel and make a table",
                                  "Open the PDF in a PDF reader on my PC"])
def test_browser_mode_explains_desktop_requests(text):
    adv = modes.mode_mismatch(text, modes.BROWSER)
    assert adv is not None and adv.needed_mode == modes.DESKTOP and "Switch to Desktop" in adv.message


@pytest.mark.parametrize("text", ["Search YouTube for cricket highlights", "open https://example.com",
                                  "find flights on makemytrip.com"])
def test_desktop_mode_takes_web_requests_itself(text):
    # Desktop mode operates the installed browser as a desktop application, so it no longer redirects.
    assert modes.mode_mismatch(text, modes.DESKTOP) is None


@pytest.mark.parametrize("text", ["Upload my resume to the job application on naukri.com",
                                  "Attach the invoice in the website's upload form",
                                  "Book a bus ticket on redbus", "what is the capital of France"])
def test_browser_uploads_and_web_tasks_stay_in_browser_mode(text):
    assert modes.mode_mismatch(text, modes.BROWSER) is None


@pytest.mark.parametrize("text", ["Organize my Downloads folder", "Find my latest project report",
                                  "Open notes.txt in Notepad and add a line"])
def test_file_operations_are_desktop_capabilities(text):
    assert modes.mode_mismatch(text, modes.DESKTOP) is None


# ── orchestrator: no hidden routing ──────────────────────────────────────────

async def test_orchestrator_desktop_mode_never_uses_the_browser(monkeypatch):
    from app.core import database
    orch_mod = importlib.import_module("app.services.orchestrator")
    await database.init_db()
    seen = {}

    async def fake_desktop(self, user_input, action_id, session_id, db, user_id, resumed_from=None):
        seen["desktop"] = user_input
        return orch_mod.OrchestratorResult(action_id=action_id, status="completed", task_type="desktop")

    async def no_web(*a, **k):
        raise AssertionError("Desktop mode must never reach the browser pipeline")
    monkeypatch.setattr(orch_mod.ExecutionOrchestrator, "_execute_desktop_task", fake_desktop)
    monkeypatch.setattr(orch_mod.ExecutionOrchestrator, "_execute_web_task", no_web)
    async with database.AsyncSessionLocal() as db:
        res = await orch_mod.orchestrator.process("Search Google for cricket scores", "s-mode", db,
                                                  target_engine="desktop", user_id="")
    assert res.task_type == "desktop" and seen["desktop"].startswith("Search Google")


async def test_orchestrator_browser_mode_never_launches_desktop(monkeypatch):
    from app.core import database
    orch_mod = importlib.import_module("app.services.orchestrator")
    await database.init_db()

    async def no_desktop(*a, **k):
        raise AssertionError("Browser mode must never start the desktop provider")
    monkeypatch.setattr(orch_mod.ExecutionOrchestrator, "_execute_desktop_task", no_desktop)
    async with database.AsyncSessionLocal() as db:
        res = await orch_mod.orchestrator.process("Open Notepad and write my shopping list", "s-mode2", db,
                                                  target_engine="browser", user_id="")
    assert res.status == "wrong_mode" and res.parameters["needed_mode"] == "desktop"


# ── persistence + resume ─────────────────────────────────────────────────────

def test_existing_tasks_are_migrated_to_two_modes(tmp_path):
    from sqlalchemy import create_engine, text
    from app.core.database import _apply_compatibility_migrations
    eng = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with eng.begin() as c:
        c.execute(text("CREATE TABLE sessions (id VARCHAR(36), user_id VARCHAR(36))"))
        c.execute(text("CREATE TABLE users (id VARCHAR(36), token_version INTEGER)"))
        c.execute(text("CREATE TABLE browser_tasks (id VARCHAR(36), environment VARCHAR(16), apps JSON)"))
        for i, env in enumerate(["browser", "desktop", "file", "hybrid", None]):
            c.execute(text("INSERT INTO browser_tasks (id, environment) VALUES (:i, :e)"), {"i": str(i), "e": env})
        _apply_compatibility_migrations(c)
        rows = dict(c.execute(text("SELECT id, execution_mode FROM browser_tasks")).all())
        envs = {r[0] for r in c.execute(text("SELECT environment FROM browser_tasks")).all()}
    assert rows == {"0": "browser", "1": "desktop", "2": "desktop", "3": "desktop", "4": "browser"}
    assert envs <= {"browser", "desktop"}


async def test_mode_persists_with_the_task_and_resume_keeps_it(monkeypatch):
    from app.core import database
    orch_mod = importlib.import_module("app.services.orchestrator")
    from app.services.memory_service import memory_service
    await database.init_db()
    uid, tid = "mode-user", "mode-task-1"
    await memory_service.start_task(task_id=tid, user_id=uid, session_id="s-r", instruction="Open notes in Notepad")
    await memory_service.set_execution_mode(tid, "desktop")
    await memory_service.set_status(tid, "failed")
    detail = await memory_service.get_task(uid, tid)
    assert detail["task"]["execution_mode"] == "desktop"
    seen = {}

    async def fake_desktop(self, user_input, action_id, session_id, db, user_id, resumed_from=None):
        seen.update(text=user_input, resumed_from=resumed_from)
        return orch_mod.OrchestratorResult(action_id=action_id, status="completed", task_type="desktop")

    async def no_web(*a, **k):
        raise AssertionError("a desktop task must not resume in the browser")
    monkeypatch.setattr(orch_mod.ExecutionOrchestrator, "_execute_desktop_task", fake_desktop)
    monkeypatch.setattr(orch_mod.ExecutionOrchestrator, "_execute_web_task", no_web)
    async with database.AsyncSessionLocal() as db:
        await orch_mod.orchestrator.process("continue", "s-r2", db, target_engine="browser", user_id=uid,
                                            resume_task_id=tid)
    assert seen["resumed_from"] == tid


async def test_checkpoint_saves_the_mode(monkeypatch):
    from app.core import database
    from app.services import memory_hooks
    from app.services.memory_service import memory_recorder, memory_service
    from app.services.task_lifecycle import TaskLifecycleManager
    await database.init_db()
    lc = TaskLifecycleManager()
    lc.add_observer(memory_hooks._lifecycle_observer)    # only this lifecycle: no global hooks left behind
    rec = lc.create("s-cp", "cp-user", "Open Excel", task_id="cp-task")
    lc.save_checkpoint(rec.task_id, execution_mode="desktop")
    await memory_recorder.drain() if hasattr(memory_recorder, "drain") else await asyncio.sleep(0.5)
    detail = await memory_service.get_task("cp-user", "cp-task")
    assert detail and detail["task"]["execution_mode"] == "desktop"


# ── desktop engine safety ────────────────────────────────────────────────────

def _snap(title, *els, handle=1, cls="Notepad"):
    return UISnapshot(snapshot_id="x", window=WindowInfo(handle=handle, title=title, process_id=1, class_name=cls),
                      elements=list(els))


def test_document_titles():
    from app.services.desktop.executor import document_stem, looks_new_document, title_is_document
    assert title_is_document("notes.txt - Notepad", "notes")
    assert not title_is_document("notes2.txt - Notepad", "notes")
    assert not title_is_document("first page report - Word", "report")     # never someone else's "report"
    assert title_is_document("*DirectAct summary - Notepad", "DirectAct summary")
    assert looks_new_document("Untitled - Notepad") and looks_new_document("Book1 - Excel")
    assert not looks_new_document("start.ps1 - Notepad")
    assert document_stem("*Shopping list - Notepad") == "Shopping list"


class _FakeAdapter:
    def __init__(self, title="start.ps1 - Notepad", alive=True):
        self.title, self.alive, self.typed = title, alive, []

    async def list_windows(self, include_owned=True):
        return [WindowInfo(handle=1, title=self.title, process_id=1, class_name="Notepad")]

    async def element_alive(self, snap, ref):
        return self.alive

    async def snapshot(self, handle, max_elements=350):
        return _snap(self.title, UIElement(ref="d9", role="Document", name="Text editor", patterns=("value",)))

    async def set_value(self, snap, ref, text):
        self.typed.append(text)

    async def get_value(self, snap, ref):
        return self.typed[-1] if self.typed else ""


async def test_wrong_window_typing_is_prevented():
    from app.services.desktop.actions import parse_action
    from app.services.desktop.executor import DesktopExecutor, DesktopRunState
    ad = _FakeAdapter(title="start.ps1 - Notepad")          # the user's own document is in front
    ex = DesktopExecutor(ad)
    st = DesktopRunState(window=WindowInfo(handle=1, title="Untitled - Notepad", process_id=1), document="Untitled")
    act = parse_action({"action": "type_text", "ref": "d1", "text": "hello"})
    s = _snap("start.ps1 - Notepad", UIElement(ref="d1", role="Document", name="Text editor", patterns=("value",)))
    with pytest.raises(DesktopError) as e:
        await ex.execute(act, st, s)
    assert e.value.kind == DesktopErrorKind.FOCUS_LOST and not ad.typed


async def test_stale_elements_are_detected():
    from app.services.desktop.actions import parse_action
    from app.services.desktop.executor import DesktopExecutor, DesktopRunState
    ad = _FakeAdapter(title="Untitled - Notepad", alive=False)
    ex = DesktopExecutor(ad)
    st = DesktopRunState(window=WindowInfo(handle=1, title="Untitled - Notepad", process_id=1))
    s = _snap("Untitled - Notepad", UIElement(ref="d1", role="Button", name="Gone", runtime_id=(1, 2)))
    with pytest.raises(DesktopError) as e:
        await ex.execute(parse_action({"action": "click_element", "ref": "d1"}), st, s)
    assert e.value.kind == DesktopErrorKind.STALE_ELEMENT


async def test_emergency_stop_blocks_later_actions():
    from app.services.desktop.actions import parse_action
    from app.services.desktop.executor import DesktopExecutor, DesktopRunState
    ad = _FakeAdapter(title="Untitled - Notepad")
    stopped = {"v": False}
    st = DesktopRunState(window=WindowInfo(handle=1, title="Untitled - Notepad", process_id=1),
                         cancelled=lambda: stopped["v"])
    stopped["v"] = True
    with pytest.raises(DesktopError) as e:
        await DesktopExecutor(ad).execute(parse_action({"action": "type_text", "ref": "d9", "text": "x"}), st, None)
    assert e.value.kind == DesktopErrorKind.CANCELLED and not ad.typed


def test_saving_over_an_existing_file_needs_approval(tmp_path):
    from app.services.desktop.actions import parse_action
    from app.services.desktop.files import FileAccessPolicy, FolderPermission
    from app.services.desktop.policy import Level, classify
    pol = FileAccessPolicy([FolderPermission(path=str(tmp_path), read=True, write=True)])
    target = tmp_path / "report.txt"
    act = parse_action({"action": "select_file_in_dialog", "path": str(target), "purpose": "save"})
    assert classify(act, _snap("Save as", cls="#32770"), pol).level == Level.ALLOW
    target.write_text("old")
    d = classify(act, _snap("Save as", cls="#32770"), pol)
    assert d.level == Level.CONFIRM and d.category == "overwrite"


def test_no_false_success_without_the_file_on_disk(tmp_path):
    from app.services.desktop.agent import DesktopTaskSpec, _Ctx
    from app.services.desktop.executor import DesktopRunState
    from app.services.desktop.files import FileAccessPolicy
    target = tmp_path / "summary.txt"
    ctx = _Ctx(task_id="t", session_id="s", user_id="u", files=FileAccessPolicy([]),
               spec=DesktopTaskSpec(goal="g", success_criteria=[f"file_saved:{target}"]),
               state=DesktopRunState())
    from app.services.desktop.agent import DesktopAgent
    ok, missing = DesktopAgent._criteria_met(None, ctx)
    assert not ok and "summary.txt" in missing[0]
    target.write_text("done")
    ok, _ = DesktopAgent._criteria_met(None, ctx)
    assert ok and any(e.startswith("file_saved:") for e in ctx.evidence)


def test_stale_file_does_not_count_as_saved(tmp_path):
    from app.services.desktop.agent import DesktopAgent, DesktopTaskSpec, _Ctx
    from app.services.desktop.executor import DesktopRunState
    from app.services.desktop.files import FileAccessPolicy
    target = tmp_path / "old.txt"
    target.write_text("from yesterday")
    past = time.time() - 86400
    os.utime(target, (past, past))
    ctx = _Ctx(task_id="t", session_id="s", user_id="u", files=FileAccessPolicy([]),
               spec=DesktopTaskSpec(goal="g", success_criteria=[f"file_modified:{target}"]), state=DesktopRunState())
    assert not DesktopAgent._criteria_met(None, ctx)[0]


def test_secrets_are_redacted_before_the_model_sees_the_window():
    from app.services.desktop.agent import _fence
    out = _fence('[d1] TabItem "GEMINI_API_KEY=AIzaSyExampleExample123 - .env"\n[d2] Edit "password: hunter22"')
    assert "AIza" not in out and "hunter22" not in out and "[redacted]" in out


def test_discovery_does_not_mistag_apps():
    from app.services.desktop.discovery import _name_tags
    assert "pdf_viewer" not in _name_tags("NI ELVISmx Digital Reader")
    assert "documents" not in _name_tags("NI ELVISmx Digital Writer")
    assert "file_manager" not in _name_tags("VLC media player - reset preferences and cache files")
    assert _name_tags("Registry Editor") == ["restricted"]
    assert "documents" in _name_tags("Word", "Microsoft.Office.WINWORD.EXE.15")
    assert "file_manager" in _name_tags("File Explorer")


async def test_running_apps_are_not_candidates_for_unrelated_capabilities():
    from app.services.desktop.discovery import CapabilityRegistry, DiscoveryResult
    reg = CapabilityRegistry()
    apps = [AppInfo(app_id="a", name="Claude", capabilities=[], running=True),
            AppInfo(app_id="b", name="Sumatra PDF", capabilities=["pdf_viewer"])]

    async def disc(*a, **k):
        return DiscoveryResult(apps=apps)
    reg.discover = disc
    assert [a.name for a in await reg.find(capability="pdf_viewer")] == ["Sumatra PDF"]


# ── desktop provider: files are desktop capabilities ─────────────────────────

class _Planner:
    is_configured = False


async def _provider_run(monkeypatch, tmp_path, text, answers):
    from app.services import desktop_mode as dm
    from app.services.desktop.files import FileAccessPolicy, FolderPermission
    from app.services.hitl_manager import HumanInterventionManager
    from app.services.task_lifecycle import TaskLifecycleManager
    folder = {"label": "Work", "path": str(tmp_path), "read": True, "write": True, "delete": False, "share": False}

    async def env(user_id, *, llm_ready):
        return dm.Environment(enabled=True, available=True, folders=[folder], apps=[], llm_ready=False)

    async def pol(user_id):
        return FileAccessPolicy([FolderPermission(path=str(tmp_path), read=True, write=True, label="Work")])
    monkeypatch.setattr(dm, "discover_environment", env)
    monkeypatch.setattr(dm, "load_policy", pol)
    from app.services.desktop.discovery import CapabilityRegistry, DiscoveryResult
    reg = CapabilityRegistry()

    async def no_apps(*a, **k):
        return DiscoveryResult(apps=[])
    reg.discover = no_apps
    monkeypatch.setattr(dm.runtime, "registry", lambda: reg)     # no real applications in these tests
    events = []

    async def emit(sid, p):
        events.append(p)
    lc = TaskLifecycleManager()
    hitl = HumanInterventionManager(lc)
    tid = f"dm-{time.time_ns()}"

    async def answer():
        for _ in range(200):
            await asyncio.sleep(0.02)
            for req in hitl.pending_for_session("s"):
                hitl.submit_response(session_id="s", user_id="u", intervention_id=req.intervention_id,
                                     text=answers(req.title), channel="text", task_id=tid)
    bg = asyncio.create_task(answer())
    try:
        res = await asyncio.wait_for(dm.run_desktop_task(text=text, llm=_Planner(), hitl=hitl, lifecycle=lc,
                                                         task_id=tid, session_id="s", user_id="u", emitter=emit),
                                     20)
    finally:
        bg.cancel()
    return res, events


async def test_desktop_mode_organizes_files_with_approval(monkeypatch, tmp_path):
    (tmp_path / "Inbox").mkdir()
    for n in ("a.pdf", "b.pdf", "todo.txt"):
        (tmp_path / "Inbox" / n).write_text("x")
    res, events = await _provider_run(monkeypatch, tmp_path,
                                      "Organize my Inbox folder: move the pdf files into a folder called PDFs",
                                      lambda title: "Approve")
    if res.status == "blocked" and "not available" in res.output:
        pytest.skip("desktop adapter unavailable on this platform")
    assert res.status == "completed", res.output
    assert sorted(os.listdir(tmp_path / "Inbox" / "PDFs")) == ["a.pdf", "b.pdf"]
    assert (tmp_path / "Inbox" / "todo.txt").exists()
    assert all(e.get("execution_mode", "desktop") == "desktop" for e in events if "execution_mode" in e)


async def test_desktop_mode_uses_the_installed_browser_for_web_requests(monkeypatch, tmp_path):
    # No browser is discovered in this test environment: the request is handled in Desktop mode (no redirect to
    # Browser mode) and fails honestly because no application can do it.
    res, _ = await _provider_run(monkeypatch, tmp_path, "Search YouTube for the latest cricket highlights",
                                 lambda t: "Cancel")
    assert res.status == "blocked" and "Browser mode" not in res.output, res.output


# ── a named application is used directly; nothing is guessed ────────────────

def test_named_application_is_found_from_discovery_not_a_list():
    from app.services.desktop_mode import app_words, named_app
    apps = [AppInfo(app_id="s", name="Spotify", path=r"C:\Users\u\AppData\Roaming\Spotify\Spotify.exe"),
            AppInfo(app_id="w", name="Word", path=r"C:\Program Files\Microsoft Office\root\Office16\WINWORD.EXE"),
            AppInfo(app_id="v", name="Visual Studio Code", path=r"C:\VS\Code.exe"),
            AppInfo(app_id="f", name="File Explorer", path=r"C:\Windows\explorer.exe")]
    assert named_app("open spotify and play first song", apps).name == "Spotify"
    assert named_app("Open report.docx in Word", apps).name == "Word"
    assert named_app("open my folder in file explorer", apps).name == "File Explorer"
    assert named_app("open visual studio code", apps).name == "Visual Studio Code"
    assert named_app("play some music", apps) is None
    assert named_app("open spotify", apps[1:]) is None
    assert app_words("open spotify and play first song") == "spotify"
    assert app_words("Open Excel, create a table") == "Excel"


async def _choose(monkeypatch, text, apps, hint="", capability=""):
    from app.services import desktop_mode as dm
    from app.services.desktop.discovery import CapabilityRegistry, DiscoveryResult
    reg = CapabilityRegistry()

    async def disc(*a, **k):
        return DiscoveryResult(apps=apps)
    reg.discover = disc
    monkeypatch.setattr(dm.runtime, "registry", lambda: reg)
    provider = dm.DesktopExecutionProvider(None, None, None)
    asked = []

    async def ask(*a, **k):
        asked.append(a)
        return "Cancel"

    async def step(*a, **k):
        return None
    provider._ask = ask
    provider._step = step
    run = dm._Run(ctx=modes.ExecutionContext(modes.DESKTOP, text, task_id="t"), plan=dm.DesktopPlan(objective=text, steps=[]),
                  env=None, policy=None)
    app = await provider._choose_app(run, dm.Step("operate_app", text, capability=capability, app_hint=hint))
    return app, run, asked


async def test_named_app_is_launched_without_asking(monkeypatch):
    apps = [AppInfo(app_id="c", name="Claude", running=True), AppInfo(app_id="x", name="File Explorer"),
            AppInfo(app_id="s", name="Spotify", path=r"C:\S\Spotify.exe")]
    app, run, asked = await _choose(monkeypatch, "open spotify and play first song", apps)
    assert app.name == "Spotify" and not asked


async def test_missing_named_app_is_reported_not_replaced(monkeypatch):
    apps = [AppInfo(app_id="c", name="Claude", running=True), AppInfo(app_id="x", name="File Explorer"),
            AppInfo(app_id="v", name="Visual Studio Code"), AppInfo(app_id="w", name="Word")]
    app, run, asked = await _choose(monkeypatch, "open spotify and play first song", apps, hint="Spotify",
                                    capability="music")
    assert app is None and run.missing_app == "Spotify" and not asked


async def test_no_app_question_with_unrelated_options(monkeypatch):
    apps = [AppInfo(app_id="c", name="Claude", running=True), AppInfo(app_id="x", name="File Explorer")]
    app, run, asked = await _choose(monkeypatch, "do the thing", apps)
    assert app is None and not asked
