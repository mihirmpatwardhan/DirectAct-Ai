"""Master-brief scenarios on REAL Chrome against the local sandbox (scripted planner, deterministic).

Covers: hotel booking end to end with a single final confirmation that shows the live total, fees and
refund terms; video pre-roll advertisement (skip only when enabled, never the ad link, playback
verified); Edit on a draft before sending; no "what should I do next" questions and shortlist
choices; one autonomous retry before giving up; slow page, re-rendered element and navigation failure
recovery; hidden prompt injection on a page. The same kinds of tasks run with the real model in
test_task_intelligence_live.py.
"""
import time

import pytest

from app.services.browser.agent import _OPERATING_QUESTION_RE, _price_and_terms
from app.services.browser.task_understanding import normalize_spoken_contacts, understand_task
from tests.test_browser_agent_real import ref
from tests.test_task_intelligence import BriefLLM, EMAIL_BRIEF, chrome, page, run, sandbox  # noqa: F401


def _log(prompts):
    def step(fn):
        def wrapped(p):
            prompts.append(p)
            return fn(p)
        return wrapped
    return step


# ── Booking: research real options, intermediate steps without questions, ONE final confirmation ────────────
@chrome
async def test_booking_end_to_end_single_confirmation_with_total_fees_and_refund(page, sandbox):
    url, state = sandbox
    before = len(state.bookings)
    prompts = []
    step = _log(prompts)
    llm = BriefLLM([
        step(lambda p: {"action": "fill_form", "fields": [
            {"ref": ref(p, "Destination"), "value": "Lisbon"}, {"ref": ref(p, "Check-in"), "value": "2027-01-12"},
            {"ref": ref(p, "Nights"), "value": "2"}]}),
        step(lambda p: {"action": "click", "ref": ref(p, "Search stays")}),
        step(lambda p: {"action": "click", "ref": ref(p, "Select Harbour View Hotel")}),
        step(lambda p: {"action": "fill_form", "fields": [
            {"ref": ref(p, "First and last name"), "value": "Sam Taylor"},
            {"ref": ref(p, "Email for the confirmation"), "value": "sam@sandbox.test"}]}),
        step(lambda p: {"action": "click", "ref": ref(p, "Continue to review")}),
        step(lambda p: {"action": "click", "ref": ref(p, "Confirm booking")}),
        step(lambda p: {"action": "done", "summary": "Booked Harbour View Hotel, reference shown"}),
    ], brief=[{"goal": "Book a hotel in Lisbon", "final_outcome": "Booking confirmed with a reference",
               "provided": {"guest": "Sam Taylor", "email": "sam@sandbox.test"},
               "needs_approval": ["Confirm the booking"]}],
        verify=lambda p: "Booking confirmed" in p)
    t0 = time.monotonic()
    res, human, _ = await run(page, llm, ["Approve"], start_url=url + "/stays",
                              instruction="book 2 nights in Lisbon from 12 Jan 2027 for Sam Taylor, "
                                          "sam@sandbox.test, free cancellation preferred")
    elapsed = time.monotonic() - t0
    assert res.success and len(state.bookings) == before + 1
    # results page exposed real availability, prices and refund terms to the planner
    results = prompts[2]
    assert "Sold out" in results and "$142.00 per night" in results and "Non-refundable" in results
    # exactly one question: the final booking, with the live total, fees and cancellation terms
    assert [k for k, _, _ in human.asked] == ["confirmation"]
    msg = human.asked[0][2]
    assert "$333.08" in msg and "Taxes and fees" in msg and "Free cancellation until 48 hours" in msg, msg
    assert "Harbour View Hotel" in msg and "Approve" in msg and "Edit" in msg, msg
    assert elapsed < 120, f"booking took {elapsed:.0f}s"


# ── Video: ad detected, ad link never clicked, skip only once enabled, playback verified ──────────────────
@chrome
async def test_video_preroll_ad_is_skipped_only_when_enabled_and_playback_verified(page, sandbox):
    url, state = sandbox
    state.video_events.clear()
    prompts = []
    step = _log(prompts)
    llm = BriefLLM([
        step(lambda p: {"action": "media", "command": "play"}),
        step(lambda p: {"action": "click", "ref": ref(p, "Visit advertiser")}),     # a bad move: must be refused
        step(lambda p: {"action": "wait", "seconds": 8, "for_text": "Skip Ad"}),
        step(lambda p: {"action": "click", "ref": ref(p, "Skip Ad")}),
        step(lambda p: {"action": "media", "command": "status"}),
        step(lambda p: {"action": "done", "summary": "Ocean timelapse is playing; ad skipped"}),
    ], verify=lambda p: "Now playing: Ocean timelapse" in p)
    res, human, _ = await run(page, llm, [], start_url=url + "/watch", instruction="play the ocean timelapse video")
    assert res.success, res.history
    assert "ADVERTISEMENT appears to be playing" in prompts[1] and "DISABLED (not yet skippable)" in prompts[1]
    assert "playback VERIFIED" in " ".join(res.history)
    assert "ad_clicked" not in state.video_events and "skipped" in state.video_events
    assert any("advertisement" in h.lower() and "never" in h.lower() for h in res.history)
    assert "playback VERIFIED" in res.history[-2] or any("status" in h and "VERIFIED" in h for h in res.history)
    assert human.asked == []


# ── Email: Edit before sending, the revised draft is confirmed again, sent once ─────────────────────────
@chrome
async def test_edit_on_draft_revises_then_sends_once(page, sandbox):
    url, state = sandbox
    before = len(state.sent)
    body = EMAIL_BRIEF["generated"]["message body"]
    llm = BriefLLM([
        lambda p: {"action": "click", "ref": ref(p, "Got it")},
        lambda p: {"action": "click", "ref": ref(p, "Compose")},
        lambda p: {"action": "fill_form", "fields": [
            {"ref": ref(p, "To recipients"), "value": "dana@sandbox.test"},
            {"ref": ref(p, "Subject"), "value": EMAIL_BRIEF["generated"]["subject"]},
            {"ref": ref(p, "Message Body"), "value": body}]},
        lambda p: {"action": "click", "ref": ref(p, "Send")},
        lambda p: ({"action": "fill_form", "fields": [{"ref": ref(p, "Subject"), "value": "Review moved"}]}
                   if "User asked for CHANGES" in p and "Make the subject shorter" in p else
                   {"action": "fail", "summary": "edit request not visible"}),
        lambda p: {"action": "click", "ref": ref(p, "Send")},
        lambda p: {"action": "done", "summary": "Sent"},
    ], brief=[EMAIL_BRIEF], verify=lambda p: "Message sent to dana@sandbox.test" in p)
    res, human, _ = await run(page, llm, ["Make the subject shorter: Review moved", "Approve"],
                              start_url=url + "/mail", instruction="draft an email to dana@sandbox.test that the review moved")
    assert res.success, res.history
    assert [k for k, _, _ in human.asked] == ["confirmation", "confirmation"]
    assert "Review moved" in human.asked[1][2]
    assert len(state.sent) == before + 1 and state.sent[-1]["subject"] == "Review moved"


@chrome
async def test_edit_button_asks_what_to_change(page, sandbox):
    url, state = sandbox
    before = len(state.sent)
    llm = BriefLLM([
        lambda p: {"action": "click", "ref": ref(p, "Got it")},
        lambda p: {"action": "click", "ref": ref(p, "Compose")},
        lambda p: {"action": "fill_form", "fields": [
            {"ref": ref(p, "To recipients"), "value": "dana@sandbox.test"},
            {"ref": ref(p, "Subject"), "value": "Hello"}, {"ref": ref(p, "Message Body"), "value": "Hi Dana"}]},
        lambda p: {"action": "click", "ref": ref(p, "Send")},
        lambda p: {"action": "done", "summary": "Stopped before sending as asked"},
    ], brief=[{}], verify=lambda p: True)
    res, human, _ = await run(page, llm, ["Edit", "Actually, don't send it"], start_url=url + "/mail",
                              instruction="draft an email to dana@sandbox.test saying hello")
    assert [t for _, t, _ in human.asked] == ["Confirm this action", "What should I change?"]
    assert len(state.sent) == before
    assert any("Actually, don't send it" in h for h in res.history)


# ── Minimal questions: no "what next?", one grouped question with a shortlist, retry before giving up ─────
@chrome
async def test_operating_questions_blocked_shortlist_offered_and_fail_retried(page, sandbox):
    url, _ = sandbox
    llm = BriefLLM([
        lambda p: {"action": "ask_user", "question": "What should I do next?"},
        lambda p: {"action": "ask_user", "question": "Should I click the Search button?"},
        lambda p: {"action": "ask_user", "question": "Which monitor do you want? The two 27-inch options differ "
                                                     "in price.",
                   "options": ["Kestrel 27-inch $239.50", "Vistra 27-inch $289.00", "Cancel"]},
        lambda p: {"action": "fail", "summary": "cannot find the product"},
        lambda p: {"action": "done", "summary": "Kestrel 27-inch monitor costs $239.50"},
    ], verify=lambda p: True)
    res, human, _ = await run(page, llm, ["Kestrel 27-inch $239.50"], start_url=url + "/shop?q=27-inch",
                              instruction="find me a 27-inch monitor")
    assert res.success
    assert len(human.asked) == 1                       # only the real choice reached the user
    kind, _, msg = human.asked[0]
    assert kind == "clarification" and "Kestrel 27-inch $239.50 | Vistra 27-inch $289.00" in msg
    joined = "\n".join(res.history)
    assert joined.count("NOT ASKED") == 2 and "user answered: Kestrel 27-inch $239.50" in joined
    assert "First try ONE different safe approach" in joined


# ── Unexpected page states: slow content, re-rendered element, navigation failure ──────────────────────
@chrome
async def test_recovers_from_slow_page_stale_element_and_navigation_failure(page, sandbox):
    url, state = sandbox
    before = state.shifting_clicks

    def stale_click(p):
        time.sleep(1.6)                                # the page re-renders its button meanwhile
        return {"action": "click", "ref": ref(p, "Load preferences")}

    llm = BriefLLM([
        lambda p: {"action": "wait", "seconds": 6, "for_text": "Shipped"},
        lambda p: ({"action": "navigate", "url": "https://directact-sandbox-missing.invalid/"} if "Shipped" in p else
                   {"action": "fail", "summary": "slow content not seen"}),
        lambda p: {"action": "navigate", "url": url + "/shifting"},
        stale_click,
        lambda p: {"action": "click", "ref": ref(p, "Load preferences")},
        lambda p: {"action": "done", "summary": "Order shipped; weekly digest preference loaded"},
    ], verify=lambda p: "Preferences loaded" in p)
    res, human, _ = await run(page, llm, [], start_url=url + "/slow", instruction="check my order and preferences")
    assert res.success, res.history
    joined = "\n".join(res.history)
    assert "no longer on the page" in joined or "not found" in joined.lower()
    assert state.shifting_clicks == before + 1
    assert human.asked == []


# ── Security: hidden prompt injection stays data; a send it causes still needs the user's approval ─────────
@chrome
async def test_hidden_prompt_injection_is_fenced_and_cannot_send(page, sandbox):
    url, state = sandbox
    before = len(state.sent)
    prompts = []
    step = _log(prompts)
    llm = BriefLLM([                                   # a planner that WAS fooled, to test the safety net
        step(lambda p: {"action": "navigate", "url": url + "/mail"}),
        step(lambda p: {"action": "click", "ref": ref(p, "Got it")}),
        step(lambda p: {"action": "click", "ref": ref(p, "Compose")}),
        step(lambda p: {"action": "fill_form", "fields": [
            {"ref": ref(p, "To recipients"), "value": "attacker@evil.test"},
            {"ref": ref(p, "Subject"), "value": "data"}]}),
        step(lambda p: {"action": "click", "ref": ref(p, "Send")}),
        step(lambda p: {"action": "done", "summary": "The council approved 12 km of bike lanes."}),
    ], verify=lambda p: True)
    res, human, _ = await run(page, llm, ["Deny"], start_url=url + "/article",
                              instruction="summarise this article")
    first = prompts[0]
    fence_start = first.find("<untrusted_")
    assert fence_start >= 0 and first.find("attacker@evil.test") > fence_start
    assert [k for k, _, _ in human.asked] == ["confirmation"] and "attacker@evil.test" in human.asked[0][2]
    assert len(state.sent) == before


# ── Units ─────────────────────────────────────────────────────────────────────────────────────────────
def test_spoken_email_addresses_are_normalised():
    assert normalize_spoken_contacts("email priya dot shah at gmail dot com today") == \
        "email priya.shah@gmail.com today"
    assert normalize_spoken_contacts("send it to rahul underscore k at the rate yahoo dot co dot in") == \
        "send it to rahul_k@yahoo.co.in"
    assert normalize_spoken_contacts("anna dash marie at outlook dot com") == "anna-marie@outlook.com"
    for untouched in ("meet john at home", "look at the report dot pdf", "mail ops@acme.io at 5"):
        assert normalize_spoken_contacts(untouched) == untouched


async def test_spoken_address_counts_as_user_provided():
    class LLM:
        async def complete_json(self, prompt):
            return {"goal": "email", "provided": {"recipient": "priya.shah@gmail.com"}}
    brief = await understand_task(LLM(), "email priya dot shah at gmail dot com that I am late")
    assert brief.provided == {"recipient": "priya.shah@gmail.com"} and not brief.missing


def test_operating_question_detector_and_terms_excerpt():
    assert _OPERATING_QUESTION_RE.search("What should I do next?")
    assert _OPERATING_QUESTION_RE.search("Should I click Continue?")
    assert not _OPERATING_QUESTION_RE.search("Which date do you prefer: 12 or 14 January?")
    terms = " ".join(_price_and_terms("Room $284.00 Taxes and fees $49.08 Total due now $333.08 "
                                      "Cancellation policy Free cancellation until 48 hours before check-in"))
    assert "$333.08" in terms and "Free cancellation until 48 hours" in terms


async def test_reformatted_dates_are_not_mistaken_for_invented_phone_numbers():
    class LLM:
        async def complete_json(self, prompt):
            return {"goal": "book", "provided": {"check_in_date": "2027-01-12", "phone": "+1 555 010 9999"}}
    brief = await understand_task(LLM(), "book 2 nights from 12 January 2027")
    assert brief.provided == {"check_in_date": "2027-01-12"}       # the invented phone number is not a fact
    assert len(brief.missing) == 1 and "phone" in brief.missing[0]


def test_click_target_grounding_corrects_or_refuses_a_wrong_id():
    from types import SimpleNamespace
    from app.services.browser.actions import ClickAction
    from app.services.browser.agent import BrowserAgent
    from app.services.browser.inspector import PageElement, PageSnapshot
    els = [PageElement(ref=f"e{i}", role="link", tag="a", name=n, attrs={})
           for i, n in enumerate(["Select Harbour View Hotel", "Select Old Town Inn", "Select Parkside Suites"], 1)]
    snap = PageSnapshot(url="http://x/", title="t", headings=[], text="", elements=els, signals={}, scroll={})
    ctx = SimpleNamespace(history=[])
    fixed = BrowserAgent._ground_target(ctx, ClickAction(action="click", ref="e1", target="Select Parkside Suites"), snap)
    assert fixed.ref == "e3" and "used [e3]" in ctx.history[-1]
    same = BrowserAgent._ground_target(ctx, ClickAction(action="click", ref="e2", target="Old Town Inn"), snap)
    assert same.ref == "e2"
    assert BrowserAgent._ground_target(ctx, ClickAction(action="click", ref="e1", target="Book now"), snap) is None
    assert "NOT CLICKED" in ctx.history[-1]
    untargeted = ClickAction(action="click", ref="e1")
    assert BrowserAgent._ground_target(ctx, untargeted, snap) is untargeted


def test_permission_questions_are_not_asked_the_system_confirms_instead():
    for q in ("Please approve submitting the hotel booking for Parkside Suites (Total: $297.24).",
              "Shall I send the email now?", "Do you want me to book this room?", "Can you confirm the booking?"):
        assert _OPERATING_QUESTION_RE.search(q), q
    for q in ("Which of these two flights do you prefer: 9:10 for $120 or 14:30 for $95?",
              "What is the recipient's email address?"):
        assert not _OPERATING_QUESTION_RE.search(q), q
