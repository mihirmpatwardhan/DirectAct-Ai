"""Live end-to-end check of the browser agent on REAL websites with the REAL AI model (opt-in, manual).

    cd backend
    python scripts/live_agent_check.py bus amazon unknown movie gmail      # any subset

Safety (by construction, not by prompt):
  * Every consequential step (pay, book, place order, send, submit) reaches the system's approval card; this
    harness ALWAYS answers Deny there, so nothing is bought, booked, paid or sent.
  * Requests for personal details (mobile number, passenger name, OTP) are answered Cancel: the check only
    proves that the agent stops and asks the right question, it never enters real personal data.
  * Runs in a separate, empty Chrome profile (no sign-ins, no saved cards), in a window placed off-screen.
Results (outcome, every question the agent asked, steps, final page, last history lines, a screenshot) are
written to ../Claude outputs/live-agent-check/.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.services.browser.agent import BrowserAgent                     # noqa: E402
from app.services.browser_session import ChromeLauncher                  # noqa: E402
from app.services.hitl_manager import HumanInterventionManager, TaskTerminated   # noqa: E402
from app.services.llm_service import llm_service                         # noqa: E402
from app.services.task_lifecycle import TaskLifecycleManager, TaskState  # noqa: E402

TRAVEL_DATE = (date.today() + timedelta(days=10)).strftime("%d %B %Y")

TASKS = {
    "bus": dict(instruction=f"Book one bus seat from Pune to Mumbai on redbus.in for {TRAVEL_DATE}, cheapest bus "
                            "that has seats", answers={}),
    "amazon": dict(instruction="Find a 20W USB-C iPhone charger on amazon.in and add it to my cart. Do not buy it.",
                   answers={}),
    "unknown": dict(instruction="On practicesoftwaretesting.com find the Combination Pliers, add one to the cart and "
                                "tell me the cart total", answers={}),
    "movie": dict(instruction="Book 2 movie tickets for tonight in Pune on BookMyShow for any movie that has a show "
                              "after 8 pm", answers={"which": "Any movie is fine, pick the earliest show after 8 pm"}),
    "gmail": dict(instruction="Open Gmail and send an email to myself saying the project update is ready", answers={}),
}

PERSONAL = ("mobile", "phone number", "passenger", "your name", "full name", "e-mail address", "email address",
            "your age", "gender", "otp", "verification code", "your address")


class AutoUser:
    """Answers the agent's questions safely and records them."""

    def __init__(self, hitl, answers: dict):
        self.hitl, self.answers, self.asked = hitl, answers, []

    def reply(self, req) -> str:
        kind, msg = req.kind.value, req.message.lower()
        if kind == "confirmation":
            return "Deny"                                   # never buy, book, pay or send
        if kind in ("authentication", "two_factor", "captcha", "security_warning"):
            return "Cancel"                                 # a real person would sign in / solve it here
        if any(w in msg for w in PERSONAL):
            return "Cancel"                                 # never type real personal data in a test
        for key, value in self.answers.items():
            if key in msg:
                return value
        if req.options and any(o not in ("Cancel",) for o in req.options) and "Retry" in req.options:
            return "Retry"
        return "Use your best judgment from what the page shows."

    async def run(self):
        seen = set()
        while True:
            await asyncio.sleep(0.2)
            for req in self.hitl.pending_for_session("live"):
                if req.intervention_id in seen:
                    continue
                seen.add(req.intervention_id)
                answer = self.reply(req)
                self.asked.append({"kind": req.kind.value, "title": req.title, "message": req.message[:600],
                                   "answer": answer})
                print(f"   ? [{req.kind.value}] {req.title} → {answer}", flush=True)
                self.hitl.submit_response(session_id="live", user_id="u", intervention_id=req.intervention_id,
                                          text=answer)


async def run_one(name: str, spec: dict, out_dir: str) -> dict:
    from playwright.async_api import async_playwright
    pw = await async_playwright().start()
    browser = await pw.chromium.launch(executable_path=ChromeLauncher().find_executable(), headless=False,
                                       args=["--window-position=-2400,-2400", "--window-size=1366,900"])
    ctx = await browser.new_context(viewport={"width": 1366, "height": 900}, locale="en-IN",
                                    timezone_id="Asia/Kolkata")
    page = await ctx.new_page()
    lifecycle = TaskLifecycleManager(emitter=_noop)
    hitl = HumanInterventionManager(lifecycle, timeout_seconds=60, emitter=_noop)
    task = lifecycle.create("live", "u", spec["instruction"])
    await lifecycle.transition(task.task_id, TaskState.RUNNING)
    user = AutoUser(hitl, spec.get("answers", {}))
    bot = asyncio.create_task(user.run())
    agent = BrowserAgent(llm=llm_service, hitl=hitl, lifecycle=lifecycle, emitter=_noop, max_steps=40,
                         hard_max_steps=70, stream_screenshots=False)
    t0 = time.time()
    record: dict = {"task": name, "instruction": spec["instruction"]}
    try:
        result = await asyncio.wait_for(agent.run(task_id=task.task_id, session_id="live",
                                                  instruction=spec["instruction"], page=page), timeout=720)
        record.update(outcome=result.outcome or ("completed" if result.success else "failed"),
                      summary=result.summary, steps=result.steps, history_tail=result.history[-12:])
    except TaskTerminated as stop:
        rec = lifecycle.get(task.task_id)
        last = user.asked[-1] if user.asked else {}
        blocked_kinds = ("authentication", "two_factor", "captcha", "security_warning")
        outcome = ("blocked_external" if last.get("kind") in blocked_kinds else
                   "waiting_for_user" if last.get("answer") == "Cancel" else "stopped")
        record.update(outcome=outcome, summary=stop.user_message, steps=(rec.checkpoint or {}).get("step"),
                      status=(rec.checkpoint or {}).get("status"))
    except asyncio.TimeoutError:
        record.update(outcome="failed", summary="harness time limit (12 min) reached",
                      steps=(lifecycle.get(task.task_id).checkpoint or {}).get("step"))
    except Exception as exc:                                  # report, never hide
        record.update(outcome="failed", summary=f"{type(exc).__name__}: {exc}")
    finally:
        bot.cancel()
    record.update(seconds=round(time.time() - t0), final_url=page.url, questions=user.asked,
                  checkpoint_status=(lifecycle.get(task.task_id).checkpoint or {}).get("status"))
    try:
        await page.screenshot(path=os.path.join(out_dir, f"{name}.png"))
    except Exception:
        pass
    await browser.close()
    await pw.stop()
    return record


async def _noop(*_):
    return None


async def main(names: list[str]) -> None:
    if not llm_service.is_configured:
        print("No AI model configured (backend/.env).")
        return
    out_dir = os.path.join(os.path.dirname(__file__), "..", "..", "Claude outputs", "live-agent-check")
    os.makedirs(out_dir, exist_ok=True)
    results = []
    for name in names:
        print(f"== {name}: {TASKS[name]['instruction']}", flush=True)
        rec = await run_one(name, TASKS[name], out_dir)
        print(f"   → {rec['outcome']} in {rec.get('steps')} steps, {rec['seconds']} s: {str(rec.get('summary'))[:300]}",
              flush=True)
        results.append(rec)
        with open(os.path.join(out_dir, "results.json"), "w", encoding="utf-8") as f:
            json.dump(results, f, indent=2, default=str)


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:] or list(TASKS)))
