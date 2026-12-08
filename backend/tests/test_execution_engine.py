"""Regression tests for the execution-engine root causes (December 2026 directive).

Each test reproduces one root cause on REAL Chrome with local pages (nothing leaves the machine), using a
scripted planner so the behaviour is deterministic:

  RC1  autocomplete widgets that only react to real key events (city pickers, recipient boxes): fill() showed
       no suggestions and the field was reset → the agent typed the same city again and again.
  RC2  pop-ups/dialogs appended at the end of a big page (webmail compose, seat maps, suggestion lists) were
       cut off by a fixed 150-element cap in document order → the planner never saw To/Subject/Send.
  RC3  repeat detection compared element numbers + a hash of the page text, which rotating banners change on
       every read → loops were never detected and ran until the step budget was gone.
  RC4  a question for a real missing fact was swallowed when it contained "next step"/"proceed".
  RC5  long flows hit the 25-step limit and stopped to ask "continue?" even while progressing.
  RC6  a Human-in-the-Loop question unanswered for 120 s killed the task; a later answer could not resume it.
  RC7  site error pages were not recognised as errors.
Pure-logic parts (ProgressMonitor, paused-task routing) are tested without a browser.
"""
import asyncio
import os
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import pytest

from app.services.browser.actions import BrowserActionExecutor, TypeAction
from app.services.browser.agent import BrowserAgent
from app.services.browser.inspector import inspect_page
from app.services.browser.progress import ProgressMonitor
from app.services.browser_session import ChromeLauncher
from app.services.hitl_manager import (
    HumanInterventionManager, InterventionKind, ManualClock, TaskTerminated, TIMEOUT_TERMINATION_MESSAGE,
)
from app.services.task_lifecycle import TaskLifecycleManager, TaskState

EXE = ChromeLauncher().find_executable()
needs_chrome = pytest.mark.skipif(EXE is None, reason="Google Chrome not installed")

# ── local pages ──────────────────────────────────────────────────────────────
# A travel-search form whose city boxes behave like real autocomplete widgets: suggestions are built on
# keyup only, rendered as plain <li> elements with cursor:pointer (no role/tabindex), and a value only
# counts once a suggestion is clicked (the box then becomes a label; typing alone is reset on blur).
TRAVEL = """<title>Bus search</title><style>li{cursor:pointer;padding:4px} .chip{font-weight:bold}</style>
<h1>Search buses</h1><div id=banner>Offer of the moment: <span id=offer>1</span></div>
<div id=fromWrap><input id=from aria-label='From' autocomplete=off></div><ul id=fromList></ul>
<div id=toWrap><input id=to aria-label='To' autocomplete=off></div><ul id=toList></ul>
<button id=search>Search</button><p id=result></p>
<script>
const CITIES = ['Pune', 'Pune Station', 'Mumbai', 'Mumbai Central', 'Nashik'];
let tick = 0; setInterval(() => { document.getElementById('offer').textContent = 'deal ' + (++tick) + ' ' + Math.random(); }, 150);
function wire(id) {
  const inp = document.getElementById(id), list = document.getElementById(id + 'List');
  inp.addEventListener('keyup', () => {
    list.innerHTML = '';
    const q = inp.value.trim().toLowerCase(); if (!q) return;
    for (const c of CITIES.filter(c => c.toLowerCase().startsWith(q))) {
      const li = document.createElement('li'); li.textContent = c;
      li.addEventListener('click', () => {
        document.getElementById(id + 'Wrap').innerHTML = `<span class=chip data-v="${c}">${id === 'from' ? 'From' : 'To'}: ${c}</span>`;
        list.innerHTML = '';
      });
      list.appendChild(li);
    }
  });
  inp.addEventListener('blur', () => setTimeout(() => { if (document.getElementById(id)) inp.value = ''; }, 300));
}
wire('from'); wire('to');
document.getElementById('search').onclick = () => {
  const f = document.querySelector('#fromWrap .chip'), t = document.querySelector('#toWrap .chip');
  document.getElementById('result').textContent = (f && t) ? `3 buses found from ${f.dataset.v} to ${t.dataset.v}` : 'Please select From and To';
};
</script>"""

# A webmail-like page: hundreds of inbox controls first, the compose dialog appended at the end of <body>.
_ROWS = "".join(f"<div><input type=checkbox aria-label='Select {i}'><a href='#m{i}'>Message {i} subject</a>"
                f"<button aria-label='Star {i}'>☆</button></div>" for i in range(160))
MAIL = ("<title>Inbox</title><h1>Inbox</h1><button id=compose>Compose</button>" + _ROWS +
        "<script>document.getElementById('compose').onclick = () => document.body.insertAdjacentHTML('beforeend',"
        "`<div role=dialog aria-label='New message' style='position:fixed;bottom:0;right:0;background:#fff'>"
        "<input aria-label='To recipients'><input aria-label='Subject'><div contenteditable=true "
        "aria-label='Message Body' style='min-height:40px'></div><button id=send>Send</button></div>`);</script>")

ERROR = "<title>Error</title><h1>500 Internal Server Error</h1><p>Something went wrong, try again later.</p>"
STEPS = {f"/s{i}": f"<title>Step {i}</title><h1>Step {i}</h1><a href='/s{i + 1}'>Next</a>" for i in range(1, 12)}
BLOCKED = "<title>Attention Required!</title><h1>Sorry, you have been blocked</h1><p>Error 1020 · Access denied</p>"
# A cookie layer that covers the page: a real pointer click on the button lands on the overlay instead.
COVERED = ("<title>Product</title><h1>Charger</h1><button id=add onclick=\"document.getElementById('msg')"
           ".textContent='Added to cart'\">Add to cart</button><p id=msg></p>"
           "<div style='position:fixed;inset:0;background:rgba(0,0,0,0.01)'></div>")
PAGES = {"/travel": TRAVEL, "/mail": MAIL, "/error": ERROR, "/blocked": BLOCKED, "/covered": COVERED, **STEPS}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = PAGES.get(urlparse(self.path).path)
        if body is None:
            self.send_response(404); self.end_headers(); return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def site():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


@pytest.fixture
async def page():
    from playwright.async_api import async_playwright
    pw = await async_playwright().start()
    args = ["--no-sandbox"] if getattr(os, "geteuid", lambda: -1)() == 0 else []
    browser = await pw.chromium.launch(executable_path=EXE, headless=True, args=args)
    p = await (await browser.new_context()).new_page()
    yield p
    await browser.close()
    await pw.stop()


def ref(prompt, name, role=r"[\w-]+"):
    m = re.search(r"\[(e\d+)\] " + role + r" \"" + re.escape(name), prompt)
    assert m, f"element '{name}' not found in prompt"
    return m.group(1)


class ScriptedLLM:
    is_configured = True

    def __init__(self, script, verify=lambda p: True, repeat_last=False):
        self.script, self.verify, self.repeat_last, self.prompts = list(script), verify, repeat_last, []

    async def complete_json(self, prompt):
        self.prompts.append(prompt)
        if prompt.startswith("You analyse a user's request"):
            return {}
        if prompt.startswith("You verify"):
            ok = self.verify(prompt)
            return {"complete": ok, "evidence": "seen" if ok else "", "missing": "" if ok else "not seen"}
        if not self.script:
            return {"action": "fail", "summary": "script exhausted"}
        step = self.script[0] if (self.repeat_last and len(self.script) == 1) else self.script.pop(0)
        return step(prompt)


class Human:
    def __init__(self, hitl, answers):
        self.hitl, self.answers, self.asked = hitl, list(answers), []

    async def run(self):
        while True:
            await asyncio.sleep(0.05)
            for req in self.hitl.pending_for_session("s"):
                if req.intervention_id in [a[0] for a in self.asked]:
                    continue
                answer = self.answers.pop(0) if self.answers else "Cancel"
                self.asked.append((req.intervention_id, req.kind.value, req.title, req.message))
                self.hitl.submit_response(session_id="s", user_id="u", intervention_id=req.intervention_id, text=answer)


async def _noop(*_):
    return None


async def run_agent(page, llm, answers=(), start_url=None, instruction="task", max_steps=30, **kw):
    lifecycle = TaskLifecycleManager(emitter=_noop)
    hitl = HumanInterventionManager(lifecycle, timeout_seconds=5, emitter=_noop)
    task = lifecycle.create("s", "u", instruction)
    await lifecycle.transition(task.task_id, TaskState.RUNNING)
    human = Human(hitl, answers)
    bot = asyncio.create_task(human.run())
    agent = BrowserAgent(llm=llm, hitl=hitl, lifecycle=lifecycle, emitter=_noop, max_steps=max_steps)
    try:
        try:
            result = await agent.run(task_id=task.task_id, session_id="s", instruction=instruction, page=page,
                                     start_url=start_url, **kw)
        except TaskTerminated:
            result = None
        return result, human, lifecycle.get(task.task_id)
    finally:
        bot.cancel()


# ── RC1: autocomplete ────────────────────────────────────────────────────────
@needs_chrome
async def test_rc1_fill_alone_shows_no_suggestions_but_keyed_typing_does(page, site):
    await page.goto(site + "/travel")
    await page.locator("#from").fill("Pu")              # the old implementation
    assert await page.locator("#fromList li").count() == 0
    snap = await inspect_page(page)
    from_ref = next(e.ref for e in snap.elements if e.name == "From")
    result = await BrowserActionExecutor().execute(TypeAction(action="type", ref=from_ref, text="Pune"), page)
    assert await page.locator("#fromList li").count() == 2       # Pune, Pune Station
    assert "typed key by key" in result.detail
    snap = await inspect_page(page)
    names = [(e.role, e.name) for e in snap.elements]
    assert ("clickable", "Pune") in names and ("clickable", "Pune Station") in names   # suggestions are visible


@needs_chrome
async def test_rc1_agent_picks_suggestions_and_moves_on_to_search(page, site):
    llm = ScriptedLLM([
        lambda p: {"action": "type", "ref": ref(p, "From"), "text": "Pune"},
        lambda p: {"action": "click", "ref": ref(p, "Pune", "clickable"), "target": "Pune"},
        lambda p: {"action": "type", "ref": ref(p, "To"), "text": "Mumbai"},
        lambda p: {"action": "click", "ref": ref(p, "Mumbai", "clickable"), "target": "Mumbai"},
        lambda p: {"action": "click", "ref": ref(p, "Search"), "target": "Search"},
        lambda p: {"action": "done", "summary": "3 buses found from Pune to Mumbai"},
    ], verify=lambda p: "3 buses found from Pune to Mumbai" in p)
    result, human, _ = await run_agent(page, llm, start_url=site + "/travel", instruction="Find buses Pune to Mumbai")
    assert result is not None and result.success and result.outcome == "completed"
    assert await page.locator("#result").inner_text() == "3 buses found from Pune to Mumbai"
    typed = [h for h in result.history if "Typed into" in h]
    assert typed and all("suggestion list opened" in h for h in typed)
    assert human.asked == []


# ── RC2: dialogs at the end of a big page ────────────────────────────────────
@needs_chrome
async def test_rc2_dialog_after_hundreds_of_controls_is_visible_to_the_planner(page, site):
    await page.goto(site + "/mail")
    await page.click("#compose")
    total = await page.evaluate("document.querySelectorAll('a,button,input,[contenteditable]').length")
    assert total > 450            # the old fixed cap (150 in page order) could never reach the dialog
    snap = await inspect_page(page)
    prompt = snap.to_prompt()
    for name in ("To recipients", "Subject", "Message Body", "Send"):
        assert f'"{name}' in prompt, name
    assert "[open dialog]" in snap.text


# ── RC3: loops ───────────────────────────────────────────────────────────────
@needs_chrome
async def test_rc3_repeated_action_with_rotating_banner_is_detected_and_escalated(page, site):
    """The RedBus-style loop: the planner keeps re-entering the source city while a banner rotates."""
    llm = ScriptedLLM([lambda p: {"action": "type", "ref": ref(p, "From"), "text": "Pune"}], repeat_last=True)
    result, human, record = await run_agent(page, llm, ["Cancel"], start_url=site + "/travel",
                                            instruction="Book a bus from Pune to Mumbai", max_steps=40)
    assert result is None and record.state == TaskState.CANCELLED
    assert len(human.asked) == 1 and human.asked[0][2] == "I am going in circles on this page"
    assert "What the page shows:" in human.asked[0][3]
    executed = [p for p in llm.prompts if not p.startswith(("You verify", "You analyse"))]
    assert len(executed) < 15        # stopped long before the step budget, with a diagnosis for the user


def test_rc3_monitor_detects_repeat_oscillation_and_stagnation():
    m = ProgressMonitor()
    for _ in range(3):
        m.record("type|textbox:from||pune", "type Pune", "S1", "S1", True)
    f = m.check()
    assert f and f.kind == "repeat"
    m = ProgressMonitor()
    for _ in range(3):
        m.record("click|clickable:pune||", "click Pune", "S1", "S2", True)
        m.record("click|button:swap||", "click swap", "S2", "S1", True)
    f = m.check()
    assert f and f.kind in ("oscillation", "repeat")
    m = ProgressMonitor(stagnation_limit=8)
    m.record("click|a||", "a", "S0", "S1", True)
    for i in range(8):
        m.record(f"click|x{i}||", f"x{i}", "S1", "S1", True)
    f = m.check()
    assert f and f.kind == "stagnation"
    m = ProgressMonitor()
    for i in range(12):                       # always reaching new states = progress, never a loop
        m.record(f"click|next{i}||", "next", f"S{i}", f"S{i + 1}", True)
    assert m.check() is None and m.recent_progress()


# ── RC4: real questions are asked ────────────────────────────────────────────
@needs_chrome
async def test_rc4_missing_fact_question_reaches_the_user_and_the_answer_is_used(page, site):
    llm = ScriptedLLM([
        lambda p: {"action": "ask_user",
                   "question": "The next step requires the passenger's mobile number to proceed. What is it?"},
        lambda p: {"action": "done", "summary": "ok"},
    ])
    result, human, _ = await run_agent(page, llm, ["9876543210"], start_url=site + "/travel")
    assert [a[1] for a in human.asked] == ["clarification"]
    assert any("9876543210" in h for h in result.history)


# ── RC5: progress-based step budget ──────────────────────────────────────────
@needs_chrome
async def test_rc5_budget_extends_while_progressing_without_asking(page, site):
    script = [lambda p: {"action": "click", "ref": ref(p, "Next"), "target": "Next"} for _ in range(9)]
    script.append(lambda p: {"action": "done", "summary": "reached step 10"})
    llm = ScriptedLLM(script, verify=lambda p: "Step 10" in p)
    result, human, _ = await run_agent(page, llm, start_url=site + "/s1", max_steps=4)
    assert result is not None and result.success and human.asked == [], human.asked
    assert any("budget extended" in h for h in result.history)


# ── RC6: pause and resume ────────────────────────────────────────────────────
async def test_rc6_timeout_pauses_the_task_and_keeps_the_question():
    clock = ManualClock()
    lifecycle = TaskLifecycleManager(emitter=_noop)
    hitl = HumanInterventionManager(lifecycle, clock=clock, timeout_seconds=120, emitter=_noop)
    task = lifecycle.create("sess", "user", "book a bus")
    await lifecycle.transition(task.task_id, TaskState.RUNNING)
    waiter = asyncio.create_task(hitl.request(task.task_id, InterventionKind.MISSING_INFORMATION, "Mobile number",
                                              "The site needs your mobile number."))
    for _ in range(5):
        await asyncio.sleep(0)
    await clock.advance(121)
    with pytest.raises(TaskTerminated) as exc:
        await waiter
    assert exc.value.user_message == TIMEOUT_TERMINATION_MESSAGE and "resume" in TIMEOUT_TERMINATION_MESSAGE
    paused = hitl.paused_for_session("sess", "user")
    assert paused and paused.task_id == task.task_id and "mobile number" in paused.message
    assert lifecycle.get(task.task_id).checkpoint["paused_on"]["title"] == "Mobile number"
    assert hitl.paused_for_session("sess", "someone-else") is None


async def test_rc6_next_chat_message_is_routed_as_the_answer(monkeypatch):
    from app.services import hitl_manager as hm
    from app.services.orchestrator import ExecutionOrchestrator
    clock = ManualClock()
    lifecycle = TaskLifecycleManager(emitter=_noop)
    hitl = HumanInterventionManager(lifecycle, clock=clock, timeout_seconds=120, emitter=_noop)
    monkeypatch.setattr(hm, "hitl_manager", hitl)
    monkeypatch.setattr(hm, "task_lifecycle", lifecycle)
    task = lifecycle.create("sess", "user", "send the email")
    await lifecycle.transition(task.task_id, TaskState.RUNNING)
    lifecycle.save_checkpoint(task.task_id, pending_confirmation={"category": "send", "label": "click 'Send'",
                                                                  "url": "https://mail.example/compose"})
    waiter = asyncio.create_task(hitl.request(task.task_id, InterventionKind.CONFIRMATION, "Confirm this action",
                                              "I am about to click 'Send'."))
    for _ in range(5):
        await asyncio.sleep(0)
    await clock.advance(121)
    with pytest.raises(TaskTerminated):
        await waiter
    orch = ExecutionOrchestrator()
    task_id, answers, pre, dropped = await orch._paused_answer("yes, send it", "sess", "user", None)
    assert task_id == task.task_id and not dropped
    assert answers[0]["answer"] == "Approve" and pre["label"] == "click 'Send'"
    assert hitl.paused_for_session("sess", "user") is None          # consumed once
    assert await orch._paused_answer("anything", "sess", "user", None) is None


@needs_chrome
async def test_rc6_resumed_task_uses_the_answer_and_the_earlier_approval_once(page, site):
    await page.goto(site + "/mail")
    await page.click("#compose")
    url = page.url
    llm = ScriptedLLM([
        lambda p: {"action": "click", "ref": ref(p, "Send"), "target": "Send"},
        lambda p: {"action": "done", "summary": "sent"},
    ])
    result, human, _ = await run_agent(
        page, llm, start_url=url, prior_context=["RESUMING an earlier task"],
        resume_answers=[{"question": "I am about to click 'Send'.", "answer": "Approve"}],
        preapproved={"category": "send", "label": "click 'Send'", "url": url})
    assert result is not None and result.success
    assert human.asked == []                                   # the approval given before the pause was used
    assert any("Using the approval you gave before the pause" in h for h in result.history)
    assert any("RESUMED" in h for h in result.history)
    assert any("continuing there without reloading" in h for h in result.history)


# ── RC7: error pages ─────────────────────────────────────────────────────────
@needs_chrome
async def test_rc7_error_page_is_recognised_and_diagnosed(page, site):
    await page.goto(site + "/error")
    snap = await inspect_page(page)
    assert snap.signals["error_page"]
    assert "ERROR page" in snap.to_prompt()
    assert "the site shows an error" in BrowserAgent._diagnose(snap)


# ── Fixes from the live runs ─────────────────────────────────────────────────
class DownLLM(ScriptedLLM):
    """A model whose quota is used up: every planning call fails."""
    async def complete_json(self, prompt):
        self.prompts.append(prompt)
        return {"_error": "the AI model call failed (rate limit/quota reached)"}


@needs_chrome
async def test_model_outage_stops_with_blocked_external_instead_of_retrying_forever(page, site):
    llm = DownLLM([])
    result, human, _ = await run_agent(page, llm, ["Retry"] * 10, start_url=site + "/s1")
    assert result is not None and not result.success and result.outcome == "blocked_external"
    assert "AI model is not answering" in result.summary
    assert 1 <= len(human.asked) <= 4 and len(llm.prompts) <= 6


@needs_chrome
async def test_bot_wall_is_recognised_and_ends_the_task_as_blocked(page, site):
    await page.goto(site + "/blocked")
    snap = await inspect_page(page)
    assert snap.signals["access_blocked"]
    llm = ScriptedLLM([lambda p: {"action": "fail", "summary": "The site blocked access"}], repeat_last=True)
    result, human, _ = await run_agent(page, llm, ["Retry"] * 10, start_url=site + "/blocked")
    assert result is not None and not result.success and result.outcome == "blocked_external"
    assert len(human.asked) <= 2


@needs_chrome
async def test_covered_button_is_activated_without_a_pointer_click(page, site):
    llm = ScriptedLLM([
        lambda p: {"action": "click", "ref": ref(p, "Add to cart"), "target": "Add to cart"},
        lambda p: {"action": "done", "summary": "Added to cart"},
    ], verify=lambda p: "Added to cart" in p)
    result, human, _ = await run_agent(page, llm, start_url=site + "/covered", instruction="Add the charger to my cart")
    assert await page.locator("#msg").inner_text() == "Added to cart"
    assert result is not None and result.success
    assert any("pointer click failed" in h for h in result.history), result.history
