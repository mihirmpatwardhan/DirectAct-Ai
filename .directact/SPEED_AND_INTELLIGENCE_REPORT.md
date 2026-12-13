# DirectAct speed and accuracy pass: Browser + Desktop (13 Dec 2026)

All numbers below were measured on this PC with the real AI model (Gemini `gemini-3.5-flash-lite`, free tier, 5-key rotation), real Chrome, and the real Windows desktop. Each task ran 2 times before the changes and 2 times after.

The harness checks every result itself and does not trust the agent's claim:
- the local test site's server records whether the registration arrived;
- the disk shows whether the file exists and what it contains;
- the browser shows which address it ended on.

The raw data is in these files:
- `.directact/benchmarks/speed-before.json`
- `.directact/benchmarks/speed-after.json`

To reproduce:

```
cd backend
python -m benchmarks.speed --label <name> --repeat 2
```

## 1. Root causes (found by profiling real runs, not by reading prompts)

| # | Symptom | Root cause in the code |
|---|---|---|
| 1 | Calculator "25 × 4" took 21–41 s with 8–13 model calls | The Desktop agent asked the model again after every single click (one action per call). |
| 2 | 22 window reads and 21 window listings for 5 clicks | Every step read the window twice: right after the action, then again at the top of the loop. Every click was also followed by a fixed 1.2 s wait that listed all windows through UI Automation (about 0.27 s each) to detect a new window. |
| 3 | The browser "download the report" task failed both times and took 68–116 s | The link opens the PDF in the tab instead of downloading it. The executor still waited the full 60 s for a download event that never comes. |
| 4 | About 1 in 6 model answers was silently ignored | The lite model sometimes emits slightly broken JSON (an unquoted key, or a `- ` list marker before a key). The parser returned `{}`, and the router passed `{}` on without retrying. Desktop mode then quietly fell back to its keyword rules, which turned "Rename speed.txt …" into a search for "rename speed txt" and asked "Which file did you mean?". |
| 5 | Some single tasks took 92–183 s | A model call could hang until the 180 s timeout. |
| 6 | "Rename speed.txt in the DA Speed Test folder" failed even when understood correctly | Rename, delete and move only worked after a separate *find* step. The file named in the request was never resolved. |
| 7 | "Find the PDF in the DA Speed Test folder" asked which file | The search ran over all authorized folders (this PC has 361+ PDFs), not just the folder the user named. |
| 8 | A correct browser answer ("cheapest monitor is Kestrel at $239.50") was rejected | Only a second model call verified the result, and it sometimes said no. Nothing checked whether the quoted evidence was actually on the page. |
| 9 | The first desktop task paid 3–8 s extra | The list of installed apps was scanned inside the first task. |
| 10 | Screenshots for the live view delayed every step | The screenshot was taken before the model call (browser) or after the action (desktop), always awaited, and on the same thread as UI Automation. |

## 2. What changed (architecture)

- **Short multi-step plans (Desktop and Browser).**
  - The model may now return its next action plus up to 5 (desktop) or 4 (browser) follow-up actions in `"then"`.
  - Follow-ups run without another model call only while all of these hold:
    - the previous step succeeded;
    - the same window or page is in front;
    - no dialog opened or closed;
    - the policy allows the step without approval.
  - Otherwise the plan is dropped and the model looks again.
  - Element refs are re-bound to the same element by identity: on desktop through the existing semantic re-location, in the browser by tag + role + name + field. If a ref no longer matches exactly one element, the step is refused.
- **No duplicate reads.** The window state read right after an action is reused for the next decision.
- **Event-driven new-window detection.**
  - Window handles are polled natively (milliseconds) instead of through UI Automation listings.
  - The wait is 0.45 s for ordinary controls. Controls that by UI convention open windows get 1.2 s: an ellipsis, menu items, Open/Save/Settings and the like.
  - This is a generic convention, not app-specific.
- **Evidence checked by the system.**
  - `done` may carry `evidence_text`.
  - On desktop, the agent completes without the extra verifier call only if every quote is really shown in the window. Text the agent itself typed into an edit box does not count.
  - In the browser, this applies to information requests, and the quotes must appear on the page or in text read from it.
  - Every other case still uses the strict model verifier or the deterministic success criteria.
- **Model calls.**
  - Broken JSON is repaired outside strings.
  - An unusable answer is retried once with another key instead of being returned empty.
  - A call still running after 12 s is also sent through another key, and the first usable answer wins.
  - The hard timeout is now 40 s (it was 180 s).
- **Downloads.** Clicking a download link now also notices when the tab opened the file (any non-HTML content type) and fetches it with the same browser session. If the link only opened a web page, the agent says so after 4 s instead of waiting 60 s.
- **Files.**
  - Find uses only the folder the user named.
  - Rename, delete and move resolve the file named in the request (location + path) before falling back to a search.
- **Start-up.**
  - The installed-app list is read in the background when the server starts (`runtime.prefetch()`). When it gets old, it is refreshed in the background (stale-while-revalidate).
  - Screenshots for the live view run in the background, off the UI Automation thread, while the model is thinking.

## 3. Measured results (median of 2 runs; passed = independently verified)

| Task | Before: passed | Before: median s | Before: model calls | After: passed | After: median s | After: model calls |
|---|---|---|---|---|---|---|
| B_SEARCH: cheapest item on a shop page | 1/2 | 8.6 | 5 | 2/2 | 3.0 | 2 |
| B_FORM: fill + submit a registration form | 2/2 | 8.4 | 5 | 2/2 | 12.9 * | 4 |
| B_DOWNLOAD: download a PDF, count pages | 0/2 | 92.2 | 5 | 2/2 | 3.9 | 3 |
| B_WEB: open the Wikipedia AI article (real web) | 2/2 | 9.8 | 3.5 | 2/2 | 32.1 * | 3.5 |
| D_FOLDER: folder on the Desktop | 2/2 | 12.4 | 1 | 2/2 | 7.2 * | 1 |
| D_FILE: text file with content | 2/2 | 3.0 | 1 | 2/2 | 7.7 * | 1 |
| D_RENAME: rename a named file | 0/2 | 1.5 | 1 | 2/2 | 1.4 | 1 |
| D_FIND_PDF: find the PDF in a named folder | 0/2 | 7.2 | 1 | 2/2 | 1.4 | 1 |
| D_MARATHI: "Desktop var … todo.txt file banav ani tyat 'doodh aan' lih" | 2/2 | 3.0 | 1 | 2/2 | 1.2 | 1 |
| D_HINDI: "Desktop par … notes.txt … likho 'kal meeting hai'" | 1/2 | 92.3 | 1 | 2/2 | 1.9 | 1 |
| D_CALC: open Calculator, 25 × 4 | 2/2 | 21.6 | 8 | 2/2 | 9.8 | 3 |
| D_CHROME: open Chrome and search (Desktop mode) | 2/2 | 11.7 | 4.5 | 2/2 | 7.1 | 3 |

\* With 2 runs, one slow outlier sets the median.
- B_FORM: one run had a model call that triggered the 12 s fallback through another key (the other run took 7.5 s).
- D_FOLDER and D_FILE: one run each had the same 12 s fallback (the other runs took 1.2 s and 1.7 s).
- B_WEB: one run had a single browser action on Wikipedia take 47 s (network or page load); the other run took 9.4 s.

These outliers come from model and network latency, not from the agent's own work.

**By environment:**

| | Browser: before | Browser: after | Desktop: before | Desktop: after |
|---|---|---|---|---|
| Tasks verified | 5/8 (63%) | **8/8 (100%)** | 11/16 (69%) | **16/16 (100%)** |
| Mean task time | 29.8 s | **13.0 s** | 19.1 s | **4.7 s** |
| Median task time | 9.4 s | 6.1 s | 5.3 s | **1.6 s** |
| Model calls per task (mean) | 4.6 | **3.1** | 2.3 | **1.5** |
| Time waiting for the model per task | 12.0 s | 4.7 s | 15.1 s | 3.2 s |
| Time in the agent's own work per task (total minus model) | 17.7 s | 8.3 s | 4.0 s | 1.5 s |
| Window/page reads per task | 3.4 page | 3.1 page | 3.2 window + 3.8 listings | 1.6 window + 1.8 listings |
| Screenshots per task | 2.4 | 1.8 (in background) | 1.1 | 0.9 (in background) |

Calculator, task by task: 22 → 12 window reads, 21 → about 6 window listings, 8 → 3 model calls, 21.6 → 9.8 s.

**Other measurements:**
- **Start-up cost moved out of tasks:** the installed-app list takes 7.0 s to read on this PC, now once at server start.
- **Chrome launch:** headless Chrome launch for the browser suite took about 1 s, the same before and after (the existing session reuse was not changed).
- **Harness process:** CPU about 7% in both runs. Memory (RSS) was 101 MB before and 194 MB after. The higher figure comes from the browser and desktop suites running in one process plus the larger snapshot cache (24 instead of 8). The agent was not measured separately.

## 4. Files changed

**Backend:**
- `app/services/desktop/agent.py`: multi-step plans, read reuse, background screenshots, evidence check, model call counts.
- `app/services/desktop/actions.py`: `then` follow-ups (`split_follow_ups`) and `done.evidence_text`.
- `app/services/desktop/executor.py`: native new-window polling, `open_wait`.
- `app/services/desktop/uia_windows.py`:
  - `window_handles()`;
  - capture moved off the UI Automation worker;
  - snapshot cache raised to 24;
  - also, from the WhatsApp work committed earlier as `65530b4`: pointer-click fallback and focus within embedded web content.
- `app/services/desktop/discovery.py`: stale-while-revalidate app list.
- `app/services/desktop/runtime.py`: `prefetch()`.
- `app/main.py`: app-list prefetch at start-up.
- `app/services/desktop_mode.py`: search scoped to the named folder; rename/delete/move resolve the named file.
- `app/services/browser/agent.py`: multi-step plans with ref re-binding, quote-checked completion for information requests, screenshot taken while the model thinks.
- `app/services/browser/actions.py`: opened-in-tab downloads, `done.evidence_text`, schema help.
- `app/services/llm_service.py`: JSON repair, retry of unusable answers, call to another key after 12 s, 40 s timeout, `get_available(exclude=…)`.

**Benchmarks and tests:**
- `backend/benchmarks/perf.py`: profiler that wraps the real functions (model, page/window reads, screenshots, actions, discovery).
- `backend/benchmarks/speed.py`: the live speed suite.
- `backend/tests/test_speed_paths.py`: 11 tests.

**Dependencies added:** none. `psutil`, `pywin32` and `playwright` were already in use.

## 5. Tests

- **New tests:** `tests/test_speed_paths.py`, 11 passed.
- **Desktop and mode tests:** 81 passed.
- **Full backend suite:** 412 passed, 17 skipped, 1 failed.
  - The failing test is `test_existing_chrome_real.py::test_other_profile_and_other_account_are_refused`.
  - It fails the same way on the code from before these changes. It depends on the profiles in the person's running Chrome.

## 6. Known limitations and open items (not claimed as done)

- **Model latency still dominates.** Model calls are 1–3 s each on the free tier. The fallback through another key bounds a slow call at about 12–15 s, but it is not eliminated. A paid or faster model would help more than anything else left in the code.
- **Real-web variance:** one Wikipedia action took 47 s in one run. Network and page loads are outside the agent's control.
- **Not done in this pass:**
  - cross-task conversational memory ("create a folder Project A" and then, as a new request, "create a notes file inside it"). Inside one request, "that folder" already works.
  - the complex research → document → folder workflow;
  - a browser form/download test on a real third-party site;
  - an Excel monthly-sheet task (still not completed, as reported earlier);
  - the WhatsApp translated message (test 6). The earlier WhatsApp send reached Saurabh Joshi twice; the single-send fix is committed, but the next live send waits for the person to choose the message text.
- **Medians come from 2 runs per task,** so single slow model calls move them. The per-environment means and the model-call and read counts are the more stable comparison.

## 7. Follow-up (13 Dec, evening): act on the request, find files by name, no double confirmation

**Root causes, from the Gmail task log** ("email OOPS COMPLETE NOTES - Shivansh Vasu to saurabhpvt123@…"):
- **Asked for a file path:** Browser mode could attach only files DirectAct had downloaded itself. It had no search of the PC, so it asked for a path, and even a typed path was refused ("not one of the files Direct Act holds for you").
- **Message body typed into Subject:** page element IDs (e187 …) were renumbered on every page read. After Gmail re-rendered the To field, a planned ID pointed at the Subject box.
- **"Attach files" had no visible change:** it was clicked as a plain button, which opens the Windows file window outside the browser.
- **The PDF sent to WhatsApp crashed with "database is locked":** the chat handler held a database write open for the whole task (fixed in `3d64403`).

**Changes:**
- **Browser uploads.** The planner names the file as the user did. DirectAct searches the authorized folders, picks the match (asking only if several are equally good or none matches), and sets it through the page's file input or the chooser the Attach button opens. It then checks that the page shows the file.
- **Stable element IDs.** An element keeps its ID while it stays on the page. Multi-line text into a one-line box is refused, with a hint to use the message editor.
- **The request is the approval** (Browser and Desktop):
  - An explicit send/reply/forward/share or submit/register/apply in the user's own words (English, Hindi, Marathi) authorizes that one action, once per task.
  - This holds only if every e-mail address it goes to is one the user gave.
  - A file the user named counts as consent to attach it.
  - "Draft", "don't send" and similar requests authorize nothing.
  - Purchases, payments, deletions, account or security changes, agreements and publishing always ask.
- **File search 30 s → about 3 s.** On a search over the standard folders here (about 27,000 files), the off-limits check had resolved the full path on disk for every file. It is now a string check on already-resolved paths, run only for files that match.

**Measured:**
- New sandbox task B_ATTACH ("email the file named … to …" with a PDF on the Desktop): 2/2 passed, 12.1–13.7 s.
- It asked no questions, the body went into the body box, and the attachment arrived.
- B_SEARCH, B_FORM and B_DOWNLOAD: still 2/2 each.
- Tests: full suite 427 passed. The 2 live-Chrome profile tests depend on the person's open Chrome profiles. One of them failed once and passed on a rerun.

## 8. Seamless execution pass (13 Dec, night)

**Prompts removed** (the user's request already covers them):
- using an application the user named in the request;
- organising (moving) files the user asked to organise. Moves stay inside the user's folder and never overwrite.
- attaching the file the user named when sending it in a chat app.

The send rule from section 7 already covered explicit sends.

**Still asked:**
- deleting, overwriting a file, payments, passwords and one-time codes, agreements, publishing;
- an application the user did not name;
- sending a document's text to the AI model, unless "Always allow" was chosen once;
- a choice between equally good matches (files, chats).

**Live UI:**
- Desktop tasks emit `task_stage` events (running → completed / failed / blocked) for every planned subtask.
- The task card shows a pipeline built only from those events, with Completed / In progress / Pending / Failed / Blocked / Stopped and times.
- A stage that was still running when the task ended shows as Stopped, never as done.
- A paused task says "Awaiting your approval" or "Needs your answer", depending on what it waits for.
- The plan no longer says "I will ask before: send …".

**Measured** (live desktop suite, 1 run):
- 8/8 tasks passed, with 0 questions asked. Before this pass, Calculator and Chrome asked "Allow DirectAct to use …?".
- D_CHROME took 94 s in this run, against 7 s earlier: Chrome's window reads were slow (36 s) while the person's own Chrome was open.

**Tests:** backend 427 passed, frontend 36 passed, production build OK.

## 9. Adaptive question timer (13 Dec, night)

**Root cause:** when a question's 120 s deadline passed, the task stopped (TERMINATED), even while the person was still typing a reply.

**Now:**
- **Typing keeps it open.** The 120 s count only inactivity. The reply box reports typing, paste, IME composition and voice input (`intervention_activity`), and each restarts the window. The client sends at most one signal every 3 s, only while connected. Only the request's own session and user can extend it.
- **The question waits.** When the window passes, the question stays open as "idle / Waiting for you" for up to 30 more minutes. Any input restarts the window, and a late reply is accepted.
- **Silence decides nothing.** It is never an approval or a rejection.
- **After a long absence, the task pauses.** It is resumable from the same step with completed work kept (the existing paused-task resume), and a reply to the old request is refused as expired.
- **A late approval is checked first.** The browser re-reads the page. If the page or the target element changed, the approved action is not run and it is decided and confirmed again.
- **Reply card:**
  - a text area: Enter sends, Shift+Enter adds a new line;
  - the unsent draft is kept in local storage for 24 h, never for sign-in or captcha requests or code-like text;
  - a calm "Waiting for you" replaces the red countdown;
  - the server sends `intervention_updated` events with the new deadline and state.
- **HITL states are kept separately from task states:** awaiting_user, user_active, idle, response_received, plus the existing answered, timed_out and cancelled.
- **Website copy updated:** it no longer promises a 120-second timer.

**Tests** (`tests/test_hitl_adaptive.py`, 6 tests):
- typing for 5 minutes keeps the request active;
- a reply after 5 minutes of silence is accepted, and the silence counted as neither yes nor no;
- typing after going idle reopens the window;
- another session or user cannot extend the window;
- a long absence never approves;
- a reply at the exact moment the window ends is accepted exactly once.

**Full suite:** every test passed. One older test had to be updated: it expects the old instant stop, so it now turns the hold off. The browser-reload, network-loss and voice scenarios are covered by the existing re-delivery of pending questions on reconnect. They were not run in a real browser.
