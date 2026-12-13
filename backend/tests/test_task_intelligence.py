"""Task understanding + semantic form handling, end to end on REAL Chrome against the local sandbox.

The planner is scripted here (deterministic); what is tested is the machinery around it:
the understanding step and its clarification, prepared content reaching the planner, rich-text
and form field inspection, fill_form with read-back verification, approval messages that show
what will be sent, duplicate/no-effect protection, uploads limited to the user's own files,
completion states, router address extraction and resume context. The same scenarios run with
the real AI model in test_task_intelligence_live.py.
"""
import asyncio
import os

import pytest

from app.services.browser.agent import BrowserAgent
from app.services.browser.task_understanding import TaskBrief, parse_brief, understand_task
from app.services.browser_session import ChromeLauncher
from app.services.hitl_manager import HumanInterventionManager
from app.services.task_lifecycle import TaskLifecycleManager, TaskState
from tests.sandbox_site import start_sandbox
from tests.test_browser_agent_real import ScriptedLLM, _noop, ref

EXE = ChromeLauncher().find_executable()
chrome = pytest.mark.skipif(EXE is None, reason="Google Chrome not installed")


@pytest.fixture(scope="module")
def sandbox():
    srv, url, state = start_sandbox()
    yield url, state
    srv.shutdown()


@pytest.fixture
async def page():
    from playwright.async_api import async_playwright
    pw = await async_playwright().start()
    args = ["--no-sandbox"] if getattr(os, "geteuid", lambda: -1)() == 0 else []
    browser = await pw.chromium.launch(executable_path=EXE, headless=True, args=args)
    p = await (await browser.new_context()).new_page()
    yield p
    assert not p.is_closed()
    await browser.close()
    await pw.stop()


class Human:
    """Answers interventions in order and keeps the full request (kind, title, message)."""

    def __init__(self, hitl, answers):
        self.hitl, self.answers, self.asked = hitl, list(answers), []

    async def run(self):
        seen = set()
        while True:
            await asyncio.sleep(0.05)
            for req in self.hitl.pending_for_session("s"):
                if req.intervention_id in seen:
                    continue
                seen.add(req.intervention_id)
                answer = self.answers.pop(0) if self.answers else "Cancel"
                self.asked.append((req.kind.value, req.title, req.message))
                self.hitl.submit_response(session_id="s", user_id="u", intervention_id=req.intervention_id,
                                          text=answer)


async def run(page, llm, answers=(), start_url=None, instruction="task", artifact_root=None, prior=None):
    lifecycle = TaskLifecycleManager(emitter=_noop)
    hitl = HumanInterventionManager(lifecycle, timeout_seconds=5, emitter=_noop)
    task = lifecycle.create("s", "u", instruction)
    await lifecycle.transition(task.task_id, TaskState.RUNNING)
    human = Human(hitl, answers)
    bot = asyncio.create_task(human.run())
    agent = BrowserAgent(llm=llm, hitl=hitl, lifecycle=lifecycle, emitter=_noop, max_steps=12,
                         stream_screenshots=False)
    if artifact_root:
        agent.executor.artifact_root = artifact_root
    try:
        res = await agent.run(task_id=task.task_id, session_id="s", instruction=instruction, page=page,
                              start_url=start_url, prior_context=prior)
        return res, human, lifecycle.get(task.task_id)
    finally:
        bot.cancel()


class BriefLLM(ScriptedLLM):
    def __init__(self, script, brief=None, verify=lambda p: True):
        super().__init__(script, verify)
        self._briefs = list(brief or [])

    def brief(self, prompt):
        return self._briefs.pop(0) if self._briefs else {}


EMAIL_BRIEF = {
    "goal": "Send an email about the moved review", "final_outcome": "Email sent to dana@sandbox.test",
    "deliverable": "action", "provided": {"recipient": "dana@sandbox.test", "new time": "Friday 3 PM"},
    "generated": {"subject": "Project review moved to Friday 3 PM",
                  "message body": "Hello Dana,\n\nThe project review has moved to Friday at 3 PM.\n\nBest regards"},
    "steps": ["Open mail", "Compose", "Fill recipient, subject, body", "Send", "Verify sent"],
    "needs_approval": ["Send the email"], "success_criteria": "A 'Message sent' confirmation",
}


# ── 1+5+7+9: content writing, unexpected overlay, rich text, confirmation with draft review ──────────────
@chrome
async def test_compose_and_send_uses_prepared_content_and_shows_draft_for_approval(page, sandbox):
    url, state = sandbox
    body = EMAIL_BRIEF["generated"]["message body"]
    planner_prompts = []

    def step(fn):
        def wrapped(p):
            planner_prompts.append(p)
            return fn(p)
        return wrapped

    llm = BriefLLM([
        step(lambda p: {"action": "click", "ref": ref(p, "Got it"), "reason": "close the overlay"}),
        step(lambda p: {"action": "click", "ref": ref(p, "Compose")}),
        step(lambda p: {"action": "fill_form", "fields": [
            {"ref": ref(p, "To recipients"), "value": "dana@sandbox.test"},
            {"ref": ref(p, "Subject"), "value": EMAIL_BRIEF["generated"]["subject"]},
            {"ref": ref(p, "Message Body"), "value": body}]}),
        step(lambda p: {"action": "click", "ref": ref(p, "Send")}),
        step(lambda p: {"action": "done", "summary": "Email sent to dana@sandbox.test"}),
    ], brief=[EMAIL_BRIEF], verify=lambda p: "Message sent to dana@sandbox.test" in p)
    res, human, _ = await run(page, llm, ["Approve"], start_url=url + "/mail",
                              instruction="email dana@sandbox.test that the review moved to Friday 3 PM; write it yourself")
    # the planner saw the brief with the prepared content
    assert "Project review moved to Friday 3 PM" in planner_prompts[0] and "TASK BRIEF" in planner_prompts[0]
    # rich-text editor recognised as a text box with a readable value
    fill_prompt = planner_prompts[2]
    assert '"Message Body" rich-text' in fill_prompt and "placeholder=Subject" not in fill_prompt  # name IS the placeholder
    fill_step = next(h for h in res.history if "fill 'To recipients'" in h)
    assert fill_step.count("value verified") == 3
    # the user asked to email dana@sandbox.test and the draft goes only there: their request is the approval,
    # so no second confirmation is asked
    assert human.asked == []
    assert any("Authorized by the user's request" in h for h in res.history)
    sent = state.sent[-1]
    assert sent["to"] == "dana@sandbox.test" and sent["subject"] == "Project review moved to Friday 3 PM"
    assert sent["body"].split() == body.split()          # same text (editors may render blank lines differently)
    assert res.success and res.verified and res.state == "result_verified" and "Status: Result verified" in res.summary
    assert res.brief and res.brief["generated"]["subject"].startswith("Project review")


@chrome
async def test_denied_send_sends_nothing(page, sandbox):
    url, state = sandbox
    before = len(state.sent)
    llm = BriefLLM([
        lambda p: {"action": "click", "ref": ref(p, "Got it")},
        lambda p: {"action": "click", "ref": ref(p, "Compose")},
        lambda p: {"action": "fill_form", "fields": [{"ref": ref(p, "To recipients"), "value": "x@sandbox.test"}]},
        lambda p: {"action": "click", "ref": ref(p, "Send")},
    ], brief=[EMAIL_BRIEF])
    from app.services.hitl_manager import TaskTerminated
    holder = {}

    async def go():
        holder["out"] = await run(page, llm, ["Deny", "Cancel"], start_url=url + "/mail", instruction="email x")
    with pytest.raises(TaskTerminated):         # after the denial the script ends; the user then cancels
        await go()
    assert len(state.sent) == before            # nothing was sent


# ── 2: multi-field form with read-back, select, date, checkbox; submission confirmed ─────────────────────
@chrome
async def test_multi_field_registration_form(page, sandbox):
    url, state = sandbox
    llm = BriefLLM([
        lambda p: {"action": "fill_form", "fields": [
            {"ref": ref(p, "Full name"), "value": "Alex Morgan"},
            {"ref": ref(p, "Email address"), "value": "alex@sandbox.test"},
            {"ref": ref(p, "Mobile number"), "value": "+1 555 0100"},
            {"ref": ref(p, "Preferred date"), "value": "2027-01-15"},
            {"ref": ref(p, "Session"), "option": "Afternoon (14:00)"},
            {"ref": ref(p, "Vegetarian lunch"), "checked": True}]},
        lambda p: {"action": "click", "ref": ref(p, "Complete registration")},
        lambda p: {"action": "done", "summary": "Registered; reference shown"},
    ], verify=lambda p: "Registration confirmed" in p)
    res, human, _ = await run(page, llm, ["Approve"], start_url=url + "/register", instruction="register Alex")
    step = next(h for h in res.history if h.startswith("Step 1"))
    assert "Filled 6/6" in step and "MISMATCH" not in step and "selected 'Afternoon (14:00)'" in step
    # submit asked for approval and listed the form values
    assert human.asked[0][0] == "confirmation" and "Alex Morgan" in human.asked[0][2]
    assert state.registrations[-1]["session"] == "Afternoon (14:00)" and state.registrations[-1]["date"] == "2027-01-15"
    assert res.success


# ── 6/10: blind repetition of a no-effect action is refused (no duplicate submissions) ────────────────────
@chrome
async def test_identical_no_effect_action_is_not_repeated(page, sandbox):
    url, _ = sandbox
    llm = BriefLLM([
        lambda p: {"action": "press", "key": "Tab"},
        lambda p: {"action": "press", "key": "Tab"},
        lambda p: {"action": "done", "summary": "ok"},
    ])
    # pressing Tab changes focus only (no visible change) → the identical repeat is skipped
    res, _, _ = await run(page, llm, [], start_url=url + "/")
    assert any(h.startswith("NOT REPEATED: press Tab") for h in res.history)


# ── 8: missing critical information is asked once, before acting, and fed back into understanding ────────
@chrome
async def test_missing_critical_information_is_asked_before_acting(page, sandbox):
    url, _ = sandbox
    briefs = [{"goal": "Email the landlord about a leak", "missing_critical": ["What is your landlord's email address?"],
               "steps": ["compose", "send"]},
              {"goal": "Email the landlord about a leak", "provided": {"recipient": "landlord@sandbox.test"},
               "generated": {"subject": "Leaking kitchen tap"}}]
    seen = []

    def brief(p):
        seen.append(p)
        return briefs.pop(0)
    llm = BriefLLM([lambda p: {"action": "done", "summary": "ok"}])
    llm.brief = brief
    res, human, _ = await run(page, llm, ["landlord@sandbox.test"], start_url=url + "/mail",
                              instruction="email my landlord that the kitchen tap leaks")
    assert human.asked[0][0] == "clarification" and "landlord's email address" in human.asked[0][2]
    assert "landlord@sandbox.test" in seen[1] and "USER ANSWERS" in seen[1]
    planner = next(p for p in llm.prompts if p.startswith("You are the planner"))
    assert "landlord@sandbox.test" in planner and "Leaking kitchen tap" in planner


# ── 4: upload only the user's own files, with approval ─────────────────────────────────────────────────────
@chrome
async def test_upload_uses_only_the_users_own_files(page, sandbox, tmp_path):
    url, _ = sandbox
    folder = tmp_path / "u" / "earlier-task"
    folder.mkdir(parents=True)
    (folder / "cv.pdf").write_bytes(b"%PDF-1.4 test")
    llm = BriefLLM([
        lambda p: {"action": "upload", "ref": ref(p, "Document"), "file": "../../etc/passwd"},
        lambda p: {"action": "upload", "ref": ref(p, "Document"), "file": "cv.pdf"},
        lambda p: {"action": "done", "summary": "attached"},
    ], verify=lambda p: "cv.pdf" in p)
    res, human, _ = await run(page, llm, ["Approve", "Approve"], start_url=url + "/upload",
                              instruction="upload my cv", artifact_root=str(tmp_path))
    planner = next(p for p in llm.prompts if p.startswith("You are the planner"))
    assert "AVAILABLE FILES for upload: cv.pdf" in planner
    assert any("not one of the files Direct Act holds for you" in h for h in res.history)
    assert any("Attached cv.pdf" in h for h in res.history)      # a path outside its files is refused
    assert all(k == "confirmation" for k, _, _ in human.asked)
    assert "gives this website a copy" in human.asked[-1][2]


# ── start address inferred by understanding is used (and still policy-checked) ─────────────────────────────
@chrome
async def test_understood_start_url_is_opened(page, sandbox):
    url, _ = sandbox
    llm = BriefLLM([lambda p: {"action": "done", "summary": "shop open"}],
                   brief=[{"goal": "look at the shop", "start_url": url + "/shop"}],
                   verify=lambda p: "Sandbox Shop" in p)
    res, _, _ = await run(page, llm, [], start_url=None, instruction=f"browse the shop at {url}")
    assert page.url.startswith(url + "/shop") and res.success


# ── pure units ──────────────────────────────────────────────────────────────────────────────────────────────
def test_parse_brief_is_lenient_and_rejects_planner_output():
    assert parse_brief({"action": "click", "ref": "e1"}).empty
    assert parse_brief("nonsense").empty
    b = parse_brief({"goal": "g", "generated": [{"name": "subject", "value": "Hi"}], "steps": "one step",
                     "start_url": "example.com", "missing_critical": []})
    assert b.generated == {"subject": "Hi"} and b.steps == ["one step"] and b.start_url == "https://example.com"
    assert parse_brief({"goal": "g", "start_url": "javascript:alert(1)"}).start_url is None


async def test_invented_critical_facts_become_questions():
    class LLM:
        async def complete_json(self, prompt):
            return {"goal": "email", "provided": {"recipient": "boss@company.example", "topic": "report"}}
    brief = await understand_task(LLM(), "email my boss about the report")
    assert "recipient" not in brief.provided and brief.provided["topic"] == "report"
    assert brief.missing and "boss@company.example" in brief.missing[0]
    brief2 = await understand_task(LLM(), "email boss@company.example about the report")
    assert brief2.provided["recipient"] == "boss@company.example" and not brief2.missing


def test_router_does_not_treat_email_domains_or_files_as_sites():
    from app.services.task_router import task_router
    d = task_router.classify("send an email to bob@company.org about the meeting")
    assert d.task_type.value == "web" and "url" not in d.parameters
    assert "url" not in task_router.classify("open report.pdf and summarise it", target_engine="web").parameters
    assert task_router.classify("visit www.bbc.co.uk.").parameters["url"] == "https://www.bbc.co.uk"
    assert task_router.classify("draft a reply to Priya and send it").task_type.value == "web"
    assert task_router.classify("how do I send an email").task_type.value == "query"


def test_resume_context_reuses_prepared_content():
    from app.services.memory_context import resume_context
    lines = resume_context({"status": "cancelled", "created_at": "2026-12-06T10:00",
                            "checkpoint": {"brief": {"goal": "Email Dana", "generated": {"subject": "Review moved"}}}}, [])
    joined = "\n".join(lines)
    assert "Goal understood earlier: Email Dana" in joined and "subject: Review moved" in joined


def test_brief_prompt_lists_prepared_content():
    b = TaskBrief(goal="g", generated={"body": "line one\nline two"}, steps=["a", "b"])
    text = b.to_prompt()
    assert "line two" in text and "1. a" in text
