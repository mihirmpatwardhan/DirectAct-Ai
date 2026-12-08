# Execution engine report — loops, stalls, Human-in-the-Loop, completion (7–8 Dec 2026)

Scope: the browser agent (`backend/app/services/browser/*`), the Human-in-the-Loop manager, the orchestrator and
the WebSocket reply path. Everything is generic: no site URL, selector, coordinate, form field or workflow was
added for any website. Earlier work (9949da8, e81fcb0, 77f6f9e, the creators page) is untouched.

## A. Root causes

| # | Symptom | Root cause | Component | Fix | Verification |
|---|---------|-----------|-----------|-----|--------------|
| 1 | RedBus: picks Pune / Mumbai, then repeats it forever | `type` used Playwright `fill()`: it sets the value and fires one `input` event, no key events. Autocomplete city boxes build suggestions on keyup and only accept a value when a suggestion is clicked, and reset the box on blur. The agent saw an empty/unchanged box and typed the city again. The suggestions were also invisible to it (plain `<li>`/`<div>` with a click handler, no role, so the inspector skipped them). | `actions.py` (type/fill_form), `inspector.py` | Short single-line text is now typed key by key (after clearing); the executor reports "a suggestion list opened with N options: …" and the planner is told the next step is picking one. The inspector now also lists generic clickable elements (cursor:pointer, outermost, short text) as role `clickable`: suggestions, seats, calendar days, result cards. | `test_rc1_*` (real Chrome): `fill()` shows 0 suggestions, new typing shows 2; agent goes type → pick → type → pick → Search → "3 buses found" with no question |
| 2 | Same steps repeated, never detected | Repeat guard compared element numbers (renumbered on every read) plus a hash of the page text (rotating banners/timers change it every read), so a repeated action never looked repeated and every action "changed the page". Only an *immediately* repeated identical action was caught; A→B→A→B cycles never. | `agent.py`, `inspector.py` | New `progress.py`: semantic action keys (kind + element role/name + value) and a coarse page state (`progress_key`: URL, headings, dialog, form values; no free text). Detects repeat (same action ≥3× without reaching a new state), oscillation (A B A B, A B C A B C) and stagnation (8 actions with no new state). First finding: those actions are blocked and the planner gets a page DIAGNOSIS (errors, invalid/required-empty fields, open list/dialog, disabled buttons, more content below). Second finding: the user gets "I am going in circles", with what was tried and what the page shows. Third round with no progress: the task ends as `failed`/`blocked_external` with the reason. | `test_rc3_*`: the RedBus-style loop with a rotating banner is stopped in < 15 planner calls with a diagnosis; unit test for repeat/oscillation/stagnation and no false alarm on real progress ("Next" → page 2 → "Next" …) |
| 3 | Gmail opens, then nothing | Gmail's compose window (like seat maps, suggestion lists, cookie and login pop-ups) is appended at the end of the page. The inspector kept the first 150 controls in page order and the prompt showed 120: with Gmail's inbox (hundreds of checkboxes, stars, links) the To/Subject/Body/Send controls never reached the planner, so it clicked Compose again or gave up. | `inspector.py` | Elements are ranked before the cap: open dialog / suggestion list first, then the focused form, then what is on screen, then the rest; shown in page order. Cap raised to 220 (150 in the prompt, the most relevant). Page text now starts with the open dialog and the on-screen text. | `test_rc2_*`: a page with 480+ controls and the dialog at the end; To, Subject, Body and Send are all in the prompt |
| 4 | "Does not tell me what is missing" | Planner questions were dropped by a regex meant to stop "what should I do next?" questions. It also matched real requests such as "The next step needs your mobile number" ("next step", "proceed", "permission"). | `agent.py` | Questions asking for a fact (mobile, name, e-mail, date, seat, passenger, which option, …) always reach the user; only pure permission/"what next" questions are still refused (approval has its own card). Planner rules now say personal details are facts to ask for in one question, never invented. | `test_rc4_*` |
| 5 | Stops mid-booking, nothing reported | (a) A hard 25-step budget: a booking needs more, so the agent stopped and asked "continue?". (b) Every question had a 120 s limit after which the task was **terminated** and could not be resumed; the late answer was rejected as "expired". | `agent.py`, `hitl_manager.py`, `orchestrator.py`, `websocket.py` | (a) Budget 40, extended by 20 automatically while recent steps reach new page states (up to 150); the user is asked only when there is no progress, and after 3 such asks or the hard limit the task ends with an explained failure. (b) The 120 s limit now **pauses** the task: the question and checkpoint are kept (also in persistent memory, `paused_on`); the user's next chat message (within 30 min, or "continue" any time) is taken as the answer and the task resumes on the same tab without reloading, from the blocked step. An approval given after the pause is used once for exactly that action on that page. A reply that arrives just after the deadline is used the same way. | `test_rc5_*`, `test_rc6_*` (pause keeps the question; next message routed as the answer, used once; resumed task uses the answer and the earlier approval, no reload) |
| 6 | Cannot recover from site errors / changes | Error pages were not recognised; clicks on covered elements waited 15 s and failed with a raw Playwright message. | `inspector.py`, `actions.py`, `agent.py` | `error_page` signal (HTTP error/"something went wrong" in title or main headings, Chrome error pages) shown to the planner and in the diagnosis; when a pointer click is blocked by an overlay but the element is visible, it is activated by keyboard (focus + Enter) or a DOM click and the result says so; otherwise the click fails fast with a plain reason ("covered by <div> — close the overlay"). `access_blocked` signal for bot walls ("you have been blocked", "Error 1020", "unusual traffic", …): the planner is told, and repeated failures on a blocked site end the task as `blocked_external` after at most two asks. | `test_rc7_*`, `test_bot_wall_*`, `test_covered_button_*` |
| 7 | Cannot tell success from failure | Completion check existed but outcomes were not classified, and a stalled task had no record of where it was. | `agent.py`, `web_engine.py` | Every result carries `outcome`: `completed` (verified on the page), `completed_unverified` (user confirmed), `failed`, `blocked_external`; a timed-out question is reported as paused/waiting. A structured status per task: goal, phase, step/budget, URL, page, last successful action, current action, result, error, retries, loop warnings; saved in the checkpoint, logged, and sent to the UI as `task_progress`. | covered by the tests above; visible in the live runs below |
| 9 | Endless "AI model not responding → Retry" | When the model quota ran out, every step asked the user to retry, forever. | `agent.py` | After more than 3 consecutive model failures the task ends as `blocked_external` with "the AI model is not answering … say continue later"; nothing on the page is touched. The counter resets on any successful call. | `test_model_outage_*`; live run 3 (Amazon) |
| 8 | Two-step sign-in pages not seen as sign-in | Sign-in was detected only by a visible password field; Google/Microsoft show the account field first. | `inspector.py` | Also a sign-in heading/title together with an e-mail/phone/username field. | live Gmail run |

## B. Files changed
- `backend/app/services/browser/inspector.py` — ranked element capture, generic clickables, dialog/on-screen-first text, `progress_key`, `error_page`/`listbox_open` signals, two-step sign-in detection.
- `backend/app/services/browser/actions.py` — key-by-key typing for single-line fields, suggestion-list detection, clearer click failures.
- `backend/app/services/browser/progress.py` (new) — loop/oscillation/stagnation monitor.
- `backend/app/services/browser/agent.py` — monitor wiring, diagnosis, escalation, explicit give-up outcomes, progress-based budget, fact questions, resume with answers / one-time pre-approval, no reload on resume, task status.
- `backend/app/services/hitl_manager.py` — timeout pauses (resumable) instead of a dead end.
- `backend/app/services/orchestrator.py`, `backend/app/services/web_engine.py`, `backend/app/api/routes/websocket.py` — route the next reply to the paused task, pass answers/approval through.
- `frontend/src/lib/socket.js` — pause notice icon.
- Tests: `backend/tests/test_execution_engine.py` (new); updated literal in `test_ws_hitl_integration.py`, `socket.test.js`.
- `backend/scripts/live_agent_check.py` (new) — opt-in live check on real sites with the real model, safe by construction (always denies confirmations, cancels sign-in/CAPTCHA/personal-data questions), plus a pause → answer → resume check on a local sandbox.
- `backend/app/services/llm_service.py`, `backend/app/core/config.py`, `backend/.env.example`, `requirements.txt` — Claude (Anthropic API) provider, see section O.
- Tests: `test_anthropic_provider.py` (new, 13), 3 more engine tests for the live-run fixes; `test_recall_answers_only_from_memory` no longer depends on the live model's quota.

## C/D. Architecture and hardcoding
The lifecycle is now UNDERSTAND (task brief) → PLAN → DISCOVER (ranked inspection) → EXECUTE (typed action) →
OBSERVE (re-inspect, progress state) → VERIFY (strict completion check) → RECOVER (loop guard + diagnosis) →
COMPLETE / explained failure; blocked → HITL → pause → answer → RESUME on the same page.
No site-specific code exists or was added (checked: no URLs, selectors or workflows for RedBus, Amazon, BookMyShow,
Gmail or WhatsApp anywhere in `app/`). The only site-independent heuristics are ARIA roles, cursor:pointer,
form semantics and generic words for errors and sign-in.

## E/F. Human-in-the-Loop and loops — see rows 2, 4, 5 above.

## G. Gmail
Fixed: the compose window is now always visible to the planner (row 3); recipient boxes get real key events and
the planner is told to confirm the chip (row 1); "Send" still needs the user's approval; completion requires
evidence on the page (e.g. "Message sent"). A Gmail tab that is not signed in is now recognised as a sign-in page.
Not verified on the person's own signed-in Gmail (see L).

## H–K, L, M, N — status and evidence
### H. Test results (automated)
- Backend suite, 8 Dec 2026: 327 passed, 17 skipped, 1 failed (`test_websocket_cookie_auth_requires_browser_origin`, order-dependent, passes alone). No network; local pages on real Chrome.
  `test_execution_engine.py`: 14/14. `test_anthropic_provider.py`: 13/13.
- Known, not caused by this work: `test_existing_chrome_real::test_other_profile_and_other_account_are_refused` also fails
  on the commit before this work when it runs (needs a specific local Chrome setup); `test_websocket_cookie_auth_requires_browser_origin`
  is order-dependent and passes alone.

### I. Live runs on real sites (real Chrome, real Gemini model, no payment, nothing sent)
Evidence: `Claude outputs/live-agent-check/results-run1-headless.json`, `results-run2.json`, `results-run3.json` and screenshots.

| # | Task | Result | Outcome reported | Honest status |
|---|------|--------|------------------|---------------|
| 1 | Movie (BookMyShow, 2 tickets tonight in Pune) | Site answered with a Cloudflare "Error 1020 / you have been blocked" page to automated Chrome. Run 2 asked about it repeatedly; fixed (bot-wall signal, bounded asks). Run 3 could not start: model quota used up. | `blocked_external` (after fix) | **Not completed. Blocked by the site.** Engine behaviour verified by test, not on the live site after the fix. |
| 2 | Bus (RedBus, Pune → Mumbai) | Run 1 headless: CAPTCHA. Run 2 headful: typed cities, picked suggestions, searched, chose a bus and boarding/dropping points (no loop), then asked for passenger name, age, gender, e-mail and mobile in one question. The harness cancels personal-data questions by design. | `waiting_for_user`, 17 steps | **Loop fixed and verified live.** Stopped correctly at missing passenger details. Payment never reached (would need approval). |
| 3 | Amazon cart (20W USB-C charger) | Run 2: reached the product page; "Add to cart" was covered → loop guard → `failed`. Fixed with the keyboard/DOM click fallback. Run 3: model quota exhausted after 1 step → stopped cleanly in 16 s. | `failed` (run 2), `blocked_external` (run 3) | **Not verified live after the fix**; fix verified by `test_covered_button_*`. |
| 4 | Gmail (send to myself) | Run 2: the model's daily quota ran out mid-task → endless retry asks (fixed, row 9). Run 3: no model available. The test Chrome is not signed in to the person's Google account. | `failed` | **Not verified.** Needs the person's own signed-in Chrome (remote debugging) and a working model. Send always needs approval. |
| 5 | Missing info + resume (local registration form, asks for a mobile number) | Question asked; nobody answered for 15 s → task **paused**, question kept. The next chat message "My mobile number is 90000 12345" was routed as the answer (`routed_as_answer: true`). The resumed run then hit the model quota and stopped honestly ("AI model is not responding"); no registration was sent. | paused → `stopped` | **Pause and routing verified live**; resume-to-completion verified by `test_rc6_*` only. |
| 6 | Authentication | Two-step sign-in pages are detected (row 8). The harness cancels sign-in questions. | — | Detection implemented and tested; not verified on a live sign-in. The agent never types passwords. |
| 7 | Unexpected error | Error pages and bot walls are recognised and reported (rows 6, 9). | `blocked_external` | Verified by tests; bot wall seen live (BookMyShow, Amazon bot page, RedBus CAPTCHA). |
| 8 | Unknown website (practicesoftwaretesting.com, add a product to cart) | Completed in 8 steps, cart $14.15, verified on the page. | `completed` | **Verified live.** |

### J. Observability
Each step writes a structured status (goal, phase, step/budget, URL, page title, last successful action, current
action, result, error, retries, loop warnings) to the task checkpoint, the log and the UI (`task_progress`).
Implemented and tested; the UI view of `task_progress` was not checked visually.

### K. Payment safety
Unchanged and re-checked: every purchase/pay/send/submit action needs the user's approval; a resumed task can use an
approval only once, for the same action on the same page. In all live runs the harness denied every confirmation.
No payment, booking, order or e-mail was made.

### L. WhatsApp ticket and QR delivery
**Not implemented as a feature and not verified.** There is no WhatsApp integration in the code. The generic agent
could open WhatsApp Web in the person's signed-in Chrome and attach a downloaded ticket, but this was not built or
tested, and it would need the person's approval to send. No ticket or QR code was produced or faked.

### M. What is blocked and why
- The Gemini free tier ran out during the live checks (gemini-3.5-flash-lite: 500 requests/day; gemini-3.5-flash: 20/day).
  This stopped live runs 2 and 3 early. Claude is now available as a provider (section O) once a key is set.
- BookMyShow (Cloudflare 1020), RedBus (CAPTCHA when headless) and Amazon (bot page when headless) block automated
  browsers. Running in the person's own signed-in Chrome is the realistic path; CAPTCHAs are always handed to the person.
- Gmail and WhatsApp need the person's signed-in Chrome over remote debugging, which is not set up on this machine.

### N. Summary
| Feature | Implemented | Tested (automated) | Verified live |
|---|---|---|---|
| Autocomplete / suggestion handling | yes | yes | yes (RedBus) |
| Loop, oscillation, stagnation detection | yes | yes | yes (Amazon run 2 stopped, not looping) |
| Dialogs on big pages (Gmail compose) | yes | yes | no |
| Missing-information questions | yes | yes | yes (RedBus passenger details, sandbox mobile number) |
| Pause on timeout, resume with the next message | yes | yes | partly (pause + routing live; completion by test) |
| Progress-based step budget | yes | yes | yes (no budget asks in run 2) |
| Error pages / bot walls / covered buttons | yes | yes | bot walls seen; fixes not re-run live |
| Model outage handling | yes | yes | yes (run 3) |
| Outcome classification | yes | yes | yes |
| Movie booking end to end | — | — | no (site blocks automation) |
| Gmail send | — | — | no (no signed-in Chrome, no model quota) |
| WhatsApp ticket delivery | no | no | no |

### O. Claude (Anthropic API) as a model provider
Added `AnthropicProvider` using the official `anthropic` Python SDK (pinned to 0.125.0, the installed version).
- Settings in `backend/.env`: `ANTHROPIC_API_KEY`, `ANTHROPIC_MODEL` (default `claude-opus-5-5`), `ANTHROPIC_EFFORT`
  (default `medium`; low / medium / high / xhigh / max). `LLM_PROVIDER=anthropic` (or `claude`) puts Claude first;
  otherwise Claude is the automatic fallback when the preferred provider fails or its quota runs out. Gemini keeps working.
- Requests stream and use adaptive thinking with the effort setting; no temperature is sent (current Claude models reject it).
  Planner/verifier calls use the strict JSON system prompt. On Opus 5.5 / Sonnet 5.5 the server-side refusal fallback
  (`fallbacks: "default"`) is on; a refusal is reported as a failed model call, never as a decision.
- Rate-limit and "credit balance too low" errors trip that key's circuit breaker so the next provider answers.
- Tested without a key or network (request shape checked through the real SDK with a mock transport). **Not yet
  verified against the live API**: no key was configured during this work.
