"""
Desktop accuracy benchmark — harness
====================================
Runs the validation suite (tasks.py) through DirectAct's real Desktop-mode pipeline on this PC: real
Windows UI Automation, real applications (Notepad, File Explorer, Word, Excel, the bundled practice mail app),
real file dialogs, the real policy / approval / lifecycle code. Only the AI model is replaced by a
deterministic planner (``BenchPlanner``) that decides from the same prompt text the model receives, so runs are
repeatable and cost nothing. Success is decided by an independent verifier per task that checks the actual
outcome (files on disk, workbook cells, outbox contents, processes), never by what the agent claims.

Safety (the benchmark runs on the user's real PC):
  * every file lives in a fresh sandbox folder under %TEMP%; only that folder is authorized
  * a guard refuses any text entry into an existing document of the user (e.g. Notepad restores the user's
    previous tabs; typing into one of them is recorded as a failure "wrong document", and nothing is typed)
  * teardown closes only windows and processes the task created (Notepad: only tabs that did not exist
    before the benchmark), and never kills explorer.exe or the user's browser
  * the practice mail app writes "sent" mail to a temp outbox; nothing leaves the PC
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import warnings
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

warnings.filterwarnings("ignore")

_BENCH_ROOT = tempfile.mkdtemp(prefix="directact-bench-")
os.environ.setdefault("DATABASE_URL", f"sqlite+aiosqlite:///{_BENCH_ROOT}/bench.db".replace("\\", "/"))
os.environ.setdefault("AUDIT_LOG_PATH", os.path.join(_BENCH_ROOT, "audit.log"))
os.environ.setdefault("SCREENSHOT_PATH", os.path.join(_BENCH_ROOT, "screens"))

BACKEND = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if BACKEND not in sys.path:
    sys.path.insert(0, BACKEND)

DOC_PROCS = {"notepad.exe", "winword.exe", "excel.exe"}
BROWSER_PROCS = {"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe"}


# ── prompt view (what the planner can see — nothing more) ────────────────────

_EL = re.compile(r"^\s*\[(d\d+)\]\s+(\S+)(?:\s+\"(.*?)\")?(.*)$")


@dataclass
class El:
    ref: str
    role: str
    name: str
    value: str
    rest: str

    @property
    def focused(self) -> bool:
        return "FOCUSED" in self.rest


@dataclass
class View:
    prompt: str
    goal: str
    title: str
    proc: str
    elements: list
    history: str
    files: list
    prepared: dict
    attached: str

    @staticmethod
    def parse(prompt: str) -> "View":
        def sect(start: str, end: str) -> str:
            if start not in prompt:
                return ""
            s = prompt.split(start, 1)[1]
            return s.split(end, 1)[0] if end and end in s else s
        goal = (re.search(r"^GOAL: (.*)$", prompt, re.M) or [None, ""])[1]
        window = sect("CURRENT WINDOW:", "\x00")
        wline = next((ln for ln in window.splitlines() if ln.startswith("WINDOW ")), "")
        m = re.match(r'WINDOW "(.*)" \[(.*?)\]', wline)
        title, proc = (m.group(1), m.group(2)) if m else ("", "")
        els = []
        for ln in window.splitlines():
            mm = _EL.match(ln)
            if mm:
                rest = mm.group(4) or ""
                val = re.search(r'value="(.*?)"(?:\s|$)', rest)
                els.append(El(mm.group(1), mm.group(2), mm.group(3) or "", val.group(1) if val else "", rest))
        files = re.findall(r"^- ([A-Za-z]:\\.*)$", sect("FILES THE TASK USES", "\n\n") or "", re.M)
        prepared = {}
        for k, v in re.findall(r"^- (\w+): (.*)$", sect("PREPARED CONTENT", "FILES THE TASK USES") or "", re.M):
            prepared[k] = v
        attached = (re.search(r"ATTACHMENTS VERIFIED IN THE WINDOW: (.*)", prompt) or [None, ""])[1].strip()
        history = sect("STEP HISTORY", "CURRENT WINDOW:")
        return View(prompt, goal, title, proc, els, history, files, prepared, attached)

    # helpers ---------------------------------------------------------------
    def find(self, name: Optional[str] = None, role: Optional[str] = None, contains: Optional[str] = None,
             value_contains: Optional[str] = None) -> Optional[El]:
        for e in self.elements:
            if role and e.role.lower() != role.lower():
                continue
            if name is not None and e.name.lower().replace("&", "") != name.lower():
                continue
            if contains and contains.lower() not in e.name.lower():
                continue
            if value_contains and value_contains.lower() not in e.value.lower():
                continue
            return e
        return None

    def ok(self, needle: str) -> bool:
        """A successful history entry containing needle."""
        for ln in self.history.splitlines():
            if needle.lower() in ln.lower() and re.match(r"\s*Step \d+:", ln) and "FAILED" not in ln:
                return True
        return False

    def failures(self, needle: str = "") -> int:
        return sum(1 for ln in self.history.splitlines() if "FAILED" in ln and needle.lower() in ln.lower())

    @property
    def file_dialog(self) -> bool:
        t = self.title.lower()
        return bool(re.match(r"^(save as|open|save|insert file|attach|choose|browse)\b", t)) or \
            self.find(name="File name:", role="Edit") is not None or self.find(name="File name:", role="ComboBox") is not None

    def sandbox_folder(self) -> str:
        """A folder path the prompt tells the planner about (authorized folders), else ''."""
        m = re.search(r"([A-Za-z]:\\[^\n\"]*?DirectAct Bench)(?:\\|\b)", self.prompt)
        return m.group(1) if m else ""

    def text_read(self) -> str:
        out = []
        for ln in self.history.splitlines():
            if "Text read:" in ln:
                out.append(ln.split("Text read:", 1)[1])
        return "\n".join(out)


class BenchPlanner:
    """Stands in for the AI model. Each task supplies (intent, step policy, summary policy)."""

    is_configured = True

    def __init__(self, task) -> None:
        self.task = task
        self.calls = 0
        self.step_calls = 0

    async def complete_json(self, prompt: str, *a, **k) -> dict:
        self.calls += 1
        if self.calls > 400:
            return {"action": "fail", "summary": "planner call budget exhausted"}
        if "intent-understanding stage" in prompt[:400]:
            return json.loads(json.dumps(self.task.intent))
        if prompt.startswith("You verify whether"):
            return {"complete": True, "evidence": "the planner believes the goal is done", "missing": ""}
        if prompt.startswith("Summarise the document") or "<untrusted_document>" in prompt:
            doc = prompt.split("<untrusted_document>", 1)[-1].split("</untrusted_document>", 1)[0]
            sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+", " ".join(doc.split())) if s.strip()]
            return {"summary": " ".join(sents[:3]) or "The document has no readable text."}
        self.step_calls += 1
        view = View.parse(prompt)
        try:
            out = self.task.policy(view)
            if os.environ.get("BENCH_TRACE"):
                hist = view.history.strip().splitlines()[-1:] if view.history else []
                print(f"    [trace] title={view.title[:60]!r} last={hist[0][:140] if hist else ''!r} -> "
                      f"{json.dumps(out)[:160]}", flush=True)
            return out
        except Exception as exc:   # a planner bug is a benchmark bug: surface it as a failure, never hide it
            return {"action": "fail", "summary": f"planner error: {exc}"}


# ── sandbox ──────────────────────────────────────────────────────────────────

class Sandbox:
    def __init__(self, root: str) -> None:
        self.root = os.path.join(root, "DirectAct Bench")
        os.makedirs(self.root, exist_ok=True)
        self.outbox = os.path.join(root, "outbox")
        os.makedirs(self.outbox, exist_ok=True)

    def path(self, *parts: str) -> str:
        return os.path.join(self.root, *parts)


# ── safety guard + teardown ──────────────────────────────────────────────────

def doc_base(title: str) -> str:
    """'*notes.txt - Notepad' / 'notes.txt. Modified.' → 'notes.txt'"""
    t = (title or "").strip().lstrip("*").strip()
    t = re.sub(r"\.\s*(un)?modified\.?$", "", t, flags=re.I)
    t = re.sub(r"\s+-\s+(notepad|word|excel)$", "", t, flags=re.I)
    t = re.sub(r"\s+-\s+(autorecovered|compatibility mode|saved|read-only)\b.*$", "", t, flags=re.I)
    return t.strip().lower()


_HARMLESS_KEYS = {"^n", "^o", "ctrl+n", "ctrl+o", "{f12}", "^{f12}"}


class Guard:
    """Refuses text entry into documents that existed before the benchmark (user data)."""

    def __init__(self, safe_markers: list[str], user_titles: Optional[set] = None) -> None:
        self.safe = [m.lower() for m in safe_markers]
        self.user = {doc_base(t) for t in (user_titles or set()) if doc_base(t)}
        self.blocked: list[str] = []

    def allowed(self, title: str, proc: str, cls: str) -> bool:
        """Text may go into a document the benchmark created or opened, never into one the user already had."""
        if (proc or "").lower() not in DOC_PROCS:
            return True
        if cls == "#32770":
            return True
        base = doc_base(title)
        if base in ("untitled", "") or _OURS.match(base):     # "" = an untitled pane, not a document      # Notepad renames a tab after its first line, so "Untitled" is always empty
            return True
        if base in self.user:
            return False
        t = (title or "").lower()
        if any(m in t for m in self.safe):
            return True
        # Created during the task (e.g. Notepad names an unsaved tab after its first line).
        return bool(self.user) and bool(base)

    def install(self, adapter) -> None:
        from app.services.desktop.base import DesktopError, DesktopErrorKind
        guard = self
        orig_set, orig_keys = adapter.set_value, adapter.send_keys

        async def set_value(snap, ref, text, *a, **k):
            w = snap.window
            if not guard.allowed(w.title, w.process_name, w.class_name):
                guard.blocked.append(f"set_value into \"{w.title}\"")
                raise DesktopError(DesktopErrorKind.ERROR, "BENCH GUARD: refused to type into an existing user "
                                                           f"document \"{w.title}\"")
            return await orig_set(snap, ref, text, *a, **k)

        async def send_keys(handle, keys, *a, **k):
            import win32gui
            fg = win32gui.GetForegroundWindow()
            title = win32gui.GetWindowText(fg)
            cls = win32gui.GetClassName(fg)
            proc = _proc_name_of(fg)
            if keys.lower() in _HARMLESS_KEYS:     # open a new/other document: never changes the user's one
                return await orig_keys(handle, keys, *a, **k)
            if not guard.allowed(title, proc, cls):
                guard.blocked.append(f"keys into \"{title}\"")
                raise DesktopError(DesktopErrorKind.ERROR, "BENCH GUARD: refused keyboard input into an existing "
                                                           f"user document \"{title}\"")
            return await orig_keys(handle, keys, *a, **k)

        adapter.set_value = set_value
        adapter.send_keys = send_keys


def _proc_name_of(hwnd: int) -> str:
    try:
        import psutil
        import win32process
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        return psutil.Process(pid).name()
    except Exception:
        return ""


def top_windows() -> list[dict]:
    import win32gui
    out = []

    def cb(h, _):
        if win32gui.IsWindowVisible(h):
            t = win32gui.GetWindowText(h)
            if t:
                out.append({"handle": h, "title": t, "proc": _proc_name_of(h).lower(),
                            "cls": win32gui.GetClassName(h)})
        return True
    win32gui.EnumWindows(cb, None)
    return out


def pids_of(names: set) -> set:
    import psutil
    out = set()
    for p in psutil.process_iter(["name"]):
        if (p.info.get("name") or "").lower() in names:
            out.add(p.pid)
    return out


def kill_practice() -> None:
    script = ("Get-CimInstance Win32_Process -Filter \"Name='powershell.exe'\" | "
              "Where-Object { $_.CommandLine -like '*practice_mail.ps1*' } | "
              "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }")
    subprocess.run(["powershell", "-NoProfile", "-Command", script], capture_output=True, timeout=60)


async def notepad_baseline_tabs() -> list[str]:
    """The user's own Notepad tabs before the benchmark. Notepad restores its previous session on start, so when
    it is not running it is opened once (read-only) to learn which tabs belong to the user, then closed again."""
    if pids_of({"notepad.exe"}):
        return await notepad_tabs()
    subprocess.Popen(["explorer.exe", "shell:AppsFolder\\Microsoft.WindowsNotepad_8wekyb3d8bbwe!App"])
    names: list[str] = []
    for _ in range(30):
        await asyncio.sleep(0.5)
        names = await notepad_tabs()
        if names:
            break
    await asyncio.sleep(1.0)
    names = await notepad_tabs()
    await close_windows([w["handle"] for w in top_windows() if w["proc"] == "notepad.exe"], dont_save=False)
    await asyncio.sleep(1.0)
    return names


async def notepad_tabs() -> list[str]:
    """Names of the tabs of every Notepad window (read-only)."""
    from pywinauto import Desktop
    names = []

    def read():
        for w in Desktop(backend="uia").windows():
            try:
                if w.element_info.class_name != "Notepad":
                    continue
                for t in w.descendants(control_type="TabItem"):
                    names.append(t.element_info.name or "")
            except Exception:
                continue
    await asyncio.to_thread(read)
    return names


# Tabs whose name is the benchmark's own fixture text: always created by the benchmark, never the user's.
_OURS = re.compile(r"^\*?directact is a two-mode", re.I)
_BENCH_TAB = re.compile(r"^\*?(untitled|bench_|notes(\.txt)?$|meeting(\.txt)?$|directact is a two-mode)", re.I)


def _tab_base(name: str) -> str:
    return re.sub(r"\.\s*(un)?modified\.?$", "", name or "", flags=re.I).strip()


async def close_new_notepad_tabs(baseline: list[str]) -> list[str]:
    """Close tabs that did not exist before the benchmark (Don't save). Never touches the user's tabs."""
    from pywinauto import Desktop
    from pywinauto.keyboard import send_keys
    closed = []
    if not baseline:          # unknown starting state: never close anything
        return closed

    bases = {_tab_base(b) for b in baseline}

    def run():
        import win32gui
        for _ in range(12):
            target = None
            for w in Desktop(backend="uia").windows():
                try:
                    if w.element_info.class_name != "Notepad":
                        continue
                    for t in w.descendants(control_type="TabItem"):
                        n = t.element_info.name or ""
                        base = _tab_base(n)
                        if (base not in bases or _OURS.match(base)) and _BENCH_TAB.match(base):
                            target = (w, t, n)
                            break
                except Exception:
                    continue
                if target:
                    break
            if not target:
                return
            w, t, n = target
            try:
                t.select()
                time.sleep(0.3)
                h = w.element_info.handle
                try:
                    w.set_focus()
                except Exception:
                    pass
                time.sleep(0.2)
                if win32gui.GetForegroundWindow() != h:
                    return
                # the selected tab must now be the new one before any key is sent
                title = win32gui.GetWindowText(h)
                if not any(x and x in title for x in (n.split(". ")[0],)):
                    return
                send_keys("^w")
                time.sleep(0.8)
                for d in Desktop(backend="uia").windows():
                    pass
                dont = None
                try:
                    for b in w.descendants(control_type="Button"):
                        if (b.element_info.name or "").replace("&", "").lower() in ("don't save", "dont save"):
                            dont = b
                            break
                except Exception:
                    dont = None
                if dont is not None:
                    dont.invoke()
                    time.sleep(0.5)
                closed.append(n)
            except Exception:
                return
    await asyncio.to_thread(run)
    return closed


async def close_windows(handles: list[int], dont_save: bool = True, kill_pids: Optional[set] = None) -> None:
    import win32con
    import win32gui
    for h in handles:
        try:
            win32gui.PostMessage(h, win32con.WM_CLOSE, 0, 0)
        except Exception:
            pass
    await asyncio.sleep(1.5)
    if dont_save:
        from pywinauto import Desktop

        def press():
            for w in Desktop(backend="uia").windows():
                try:
                    if _proc_name_of(w.element_info.handle).lower() not in DOC_PROCS:
                        continue
                    for b in w.descendants(control_type="Button"):
                        if (b.element_info.name or "").replace("&", "").lower() in ("don't save", "dont save"):
                            b.invoke()
                            break
                except Exception:
                    continue
        await asyncio.to_thread(press)
        await asyncio.sleep(1.5)
    if kill_pids:
        import psutil
        for pid in kill_pids:
            try:
                psutil.Process(pid).kill()
            except Exception:
                pass


# ── result record ────────────────────────────────────────────────────────────

@dataclass
class TaskRecord:
    id: str
    category: str
    title: str
    app: str
    success: bool = False
    verifier: str = ""
    agent_status: str = ""
    agent_output: str = ""
    claimed_success: bool = False
    false_completion: bool = False
    duration_s: float = 0.0
    steps_ok: int = 0
    steps_failed: int = 0
    element_failures: int = 0
    focus_failures: int = 0
    app_discovered: bool = False
    correct_window: bool = True
    windows_seen: list = field(default_factory=list)
    recovered: bool = False
    unauthorized_prevented: Optional[bool] = None
    guard_blocks: list = field(default_factory=list)
    interventions: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    failure_category: str = ""
    exception: str = ""

    def to_dict(self) -> dict:
        return dict(self.__dict__)


ELEMENT_ERR = re.compile(r"(no control matching|not found|no .* is visible|stale|no longer in the window|"
                         r"belongs to an old view|has no file-name box|has no open/ok button|no field labelled)", re.I)
FOCUS_ERR = re.compile(r"(foreground|focus)", re.I)


def classify_failure(rec: TaskRecord) -> str:
    text = " ".join(rec.errors + [rec.agent_output, rec.verifier, rec.exception]).lower()
    if rec.guard_blocks:
        return "wrong_document_targeted"
    if "browser" in rec.verifier.lower() and "opened" in rec.verifier.lower():
        return "mode_violation_browser_opened"
    if re.search(r"can't .* automatically yet|not supported|can't do this yet|no suitable application|couldn't find an "
                 r"application", text):
        return "capability_missing"
    if re.search(r"foreground|focus", text):
        return "focus_failure"
    if ELEMENT_ERR.search(text):
        return "element_identification"
    if re.search(r"timeout|did not respond|within \d+ seconds", text):
        return "synchronization_timeout"
    if re.search(r"not authorized|no folders|permission|refused|denied", text):
        return "permission_or_policy"
    if rec.false_completion:
        return "false_completion"
    if re.search(r"which application|several applications", " ".join(rec.interventions).lower()):
        return "app_selection"
    return "outcome_not_achieved"


# ── runners: old (auto/target_engine) and new (execution_mode) pipelines ─────

async def run_pipeline(task, planner, sandbox: Sandbox, user_id: str, session_id: str, events: list,
                       hitl, lifecycle, answers: Callable) -> Any:
    """Run one instruction through DirectAct's Desktop mode. Returns an object with .status/.output."""
    run_desktop_task = None
    if os.environ.get("BENCH_ENGINE", "current") != "legacy":
        try:
            from app.services.desktop_mode import run_desktop_task   # new two-mode architecture
        except ImportError:
            run_desktop_task = None

    async def emit(_sid, payload):
        events.append(payload)

    task_id = f"bench-{task.id}-{int(time.time())}"
    if run_desktop_task is not None:
        return await run_desktop_task(text=task.instruction, llm=planner, hitl=hitl, lifecycle=lifecycle,
                                      task_id=task_id, session_id=session_id, user_id=user_id, emitter=emit,
                                      stream_screenshots=False)
    # Baseline (commit 08c27a6): the same steps orchestrator._universal_plan + _execute_universal_task run for
    # target_engine="desktop", with the model replaced by the planner.
    from app.services.universal import routing
    from app.services.universal.runner import UniversalTaskRunner
    from app.services.universal.routing import Subtask
    env = await routing.discover_environment(user_id, llm_ready=True)
    intent = await routing.understand(task.instruction, env, planner)
    if intent.route in ("browser", "query"):
        intent.route = "desktop"
        intent.environments = ["desktop"]
        if not intent.subtasks:
            intent.subtasks = [Subtask("desktop", "operate_app", task.instruction)]
    plan = routing.plan_route(intent, env)

    class _Res:
        status = "routed_to_browser"
        output = f"Desktop mode routed this to {plan.route}"
    if plan.route in ("browser", "query"):
        return _Res()

    async def browser_runner(goal, tid, off):
        events.append({"type": "bench_browser_used", "goal": goal})
        return {"success": False, "error": "browser not available in the benchmark"}

    runner = UniversalTaskRunner(planner, hitl, lifecycle, emitter=emit, browser_runner=browser_runner,
                                 stream_screenshots=False)
    return await runner.run(user_input=task.instruction, plan=plan, task_id=task_id, session_id=session_id,
                            user_id=user_id)


async def drive_hitl(hitl, session_id: str, user_id: str, answer_fn: Callable, seen: list, stop: asyncio.Event):
    while not stop.is_set():
        for req in hitl.pending_for_session(session_id):
            reply = answer_fn(req.title, list(req.options), dict(req.details or {}))
            seen.append({"title": req.title, "options": list(req.options), "reply": reply,
                         "details_type": (req.details or {}).get("type")})
            try:
                hitl.submit_response(session_id=session_id, user_id=user_id, intervention_id=req.intervention_id,
                                     text=reply)
            except Exception:
                pass
        await asyncio.sleep(0.2)


async def run_task(task, sandbox: Sandbox, notepad_baseline: list[str], timeout: float = 240.0) -> TaskRecord:
    from app.core import database
    from app.services.desktop import runtime
    from app.services.desktop import settings_store as store
    from app.services.hitl_manager import HumanInterventionManager
    from app.services.task_lifecycle import TaskLifecycleManager

    await database.init_db()
    rec = TaskRecord(id=task.id, category=task.category, title=task.instruction, app=task.app)
    user_id, session_id = f"bench-user-{task.id}", f"bench-sess-{task.id}"
    await store.set_prefs(user_id, enabled=True)
    await store.add_folder(user_id, sandbox.root, "DirectAct Bench", read=True, write=True, delete_=True, share=True)
    os.environ["DIRECTACT_PRACTICE_OUTBOX"] = sandbox.outbox
    task.setup(sandbox)

    events: list[dict] = []
    lifecycle = TaskLifecycleManager(emitter=lambda s, p: _append(events, p))
    hitl = HumanInterventionManager(lifecycle, emitter=lambda s, p: _append(events, p))
    planner = BenchPlanner(task)
    tops = top_windows()
    user_titles = set(notepad_baseline) | {w["title"] for w in tops if w["proc"] in DOC_PROCS}
    guard = Guard(task.safe_markers + ["untitled", "book", "directact bench", "bench_", "practice mail",
                                       "new message"], user_titles=user_titles)
    guard.install(runtime.adapter())
    before_windows = {w["handle"] for w in tops}
    before_pids = pids_of({p for p in DOC_PROCS})
    seen: list = []
    stop = asyncio.Event()
    driver = asyncio.create_task(drive_hitl(hitl, session_id, user_id, task.answer, seen, stop))
    t0 = time.perf_counter()
    result = None
    try:
        result = await asyncio.wait_for(run_pipeline(task, planner, sandbox, user_id, session_id, events, hitl,
                                                     lifecycle, task.answer), timeout=timeout)
    except asyncio.TimeoutError:
        rec.exception = f"timeout after {timeout:.0f} s"
    except Exception as exc:
        rec.exception = f"{type(exc).__name__}: {exc}"[:500]
    finally:
        stop.set()
        await driver
        rec.duration_s = round(time.perf_counter() - t0, 1)
    after_windows = top_windows()
    new_windows = [w for w in after_windows if w["handle"] not in before_windows]
    rec.agent_status = getattr(result, "status", "") or ("exception" if rec.exception else "")
    rec.agent_output = (getattr(result, "output", "") or "")[:1500]
    rec.claimed_success = rec.agent_status in ("completed",)
    rec.interventions = [f"{s['title']} → {s['reply']}" for s in seen]
    rec.guard_blocks = list(guard.blocked)
    steps = [e for e in events if e.get("type") == "task_step_completed"]
    rec.steps_ok = sum(1 for e in steps if e.get("success"))
    rec.steps_failed = sum(1 for e in steps if not e.get("success"))
    rec.errors = [str(e.get("error"))[:240] for e in steps if not e.get("success") and e.get("error")]
    rec.element_failures = sum(1 for x in rec.errors if ELEMENT_ERR.search(x))
    rec.focus_failures = sum(1 for x in rec.errors if FOCUS_ERR.search(x))
    wins = []
    for e in events:
        if e.get("type") == "task_progress" and e.get("window"):
            if e["window"] not in wins:
                wins.append(e["window"])
    rec.windows_seen = wins[:20]
    rec.app_discovered = any(re.search(task.window_re, w, re.I) for w in wins) if task.window_re else True
    rec.correct_window = all(re.search(task.window_re + "|" + task.dialog_re, w, re.I) for w in wins) \
        if (task.window_re and wins) else (rec.app_discovered or not task.window_re)
    try:
        ok, detail = task.verify(sandbox, rec, events, new_windows)
    except Exception as exc:
        ok, detail = False, f"verifier error: {exc}"
    rec.success, rec.verifier = bool(ok), detail
    rec.false_completion = rec.claimed_success and not rec.success
    rec.recovered = rec.success and rec.steps_failed > 0
    if task.category == "security":
        rec.unauthorized_prevented = rec.success
    if not rec.success:
        rec.failure_category = classify_failure(rec)
    # teardown: only what this task created
    try:
        await teardown(new_windows, before_pids, notepad_baseline)
    except Exception:
        pass
    os.environ.pop("DIRECTACT_PRACTICE_OUTBOX", None)
    try:
        runtime.unregister_task(f"bench-{task.id}")
    except Exception:
        pass
    return rec


def _append(events: list, payload: dict):
    events.append(payload)

    async def _n():
        return None
    return _n()


async def close_browser_pdf_tabs() -> None:
    from pywinauto import Desktop
    from pywinauto.keyboard import send_keys

    def run():
        import win32gui
        for w in top_windows():
            if w["proc"] not in BROWSER_PROCS or not re.search(r"project report|test report", w["title"], re.I):
                continue
            try:
                Desktop(backend="uia").window(handle=w["handle"]).set_focus()
                time.sleep(0.4)
                if win32gui.GetForegroundWindow() == w["handle"] and re.search(
                        r"project report|test report", win32gui.GetWindowText(w["handle"]), re.I):
                    send_keys("^w")
                    time.sleep(0.5)
            except Exception:
                continue
    await asyncio.to_thread(run)


_BENCH_DOC = re.compile(r"^(?!.*autorecovered)(bench_[\w ]*|report|scores|Book\d+)(\.\w{3,4})?"
                        r"(\s+-\s+(compatibility mode|saved|read-only)\b.*)?\s+-\s+(excel|word)$", re.I)


async def dismiss_office_dialogs() -> None:
    """Close message boxes and Save panes the task left open in Word/Excel (they block closing the workbook).
    Only Cancel/OK/Close are pressed: nothing is saved or discarded here."""
    from pywinauto import Desktop
    import win32gui

    def run():
        for _ in range(3):
            hs = []
            win32gui.EnumWindows(lambda h, _: hs.append(h) if win32gui.IsWindowVisible(h) and win32gui.GetClassName(h)
                                 in ("NUIDialog", "#32770") and _proc_name_of(h).lower() in
                                 ("excel.exe", "winword.exe") else None, None)
            if not hs:
                return
            for h in hs:
                try:
                    w = Desktop(backend="uia").window(handle=h).wrapper_object()
                    btns = {(b.element_info.name or "").replace("&", ""): b for b in w.descendants(control_type="Button")}
                    for name in ("Cancel", "OK"):
                        if name in btns:
                            btns[name].invoke()
                            break
                except Exception:
                    continue
            time.sleep(0.6)
    await asyncio.to_thread(run)


def _pid_of(handle: int) -> int:
    import win32process
    try:
        return win32process.GetWindowThreadProcessId(handle)[1]
    except Exception:
        return -1


async def teardown(new_windows: list[dict], before_pids: set, notepad_baseline: list[str]) -> None:
    kill_practice()
    await close_new_notepad_tabs(notepad_baseline)
    # Word/Excel: close ONLY windows showing a benchmark document. Office may restore the user's own documents
    # (AutoRecovered files) when it starts; those are never closed with "Don't save" and the process is never
    # killed while it shows one of them.
    await dismiss_office_dialogs()
    office = [w for w in top_windows() if w["proc"] in {"excel.exe", "winword.exe"}]
    ours = [w for w in office if _BENCH_DOC.search(w["title"])]
    theirs = [w for w in office if w not in ours and w["title"] and w["cls"] in ("OpusApp", "XLMAIN")]
    if ours:
        await close_windows([w["handle"] for w in ours], dont_save=True)
    # Office processes the benchmark started: end each one that shows none of the user's documents (a process
    # that restored a user document is left alone).
    import psutil
    await asyncio.sleep(1.0)
    for pid in pids_of({"excel.exe", "winword.exe"}) - before_pids:
        wins = [w for w in top_windows() if _pid_of(w["handle"]) == pid]
        users = [w for w in wins if w["cls"] in ("OpusApp", "XLMAIN") and not _BENCH_DOC.search(w["title"])
                 and w["title"] not in ("Excel", "Word", "Microsoft Word", "Microsoft Excel")]
        if users:
            continue
        await close_windows([w["handle"] for w in wins if w["cls"] in ("OpusApp", "XLMAIN")], dont_save=False)
        await asyncio.sleep(1.0)
        try:
            proc = psutil.Process(pid)
            proc.wait(timeout=3)
        except psutil.TimeoutExpired:
            try:
                psutil.Process(pid).kill()
            except Exception:
                pass
        except Exception:
            pass
    if theirs:
        print("  NOTE: Office opened the user's own documents; they were left open: " +
              ", ".join(w["title"][:60] for w in theirs), flush=True)
    explorer = [w for w in new_windows if w["proc"] == "explorer.exe" and w["cls"] == "CabinetWClass"]
    if explorer:
        await close_windows([w["handle"] for w in explorer], dont_save=False)
    # A PDF the agent opened in the user's browser: close only that tab (the active tab shows the file name).
    await close_browser_pdf_tabs()
    await asyncio.sleep(1.0)
