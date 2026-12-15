# DirectAct-AI 

**Define. Direct. Done.** — an AI agent that does tasks for you from natural-language instructions in
**Google Chrome** (Browser mode) or in **desktop applications and authorized folders on your Windows PC**
(Desktop mode). You choose the mode; DirectAct understands the task, plans one step at a time from the live
page or window, asks you whenever it cannot continue safely (text **and** voice; questions remain open while you respond),
and keeps consequential actions under your control. A clear request to send, reply, forward or submit authorizes that single action; purchases, payments, deletions, account changes and publishing still require approval.

> Example: *"Find my test report PDF, open the practice email application, prepare an email to name@example.com,
> attach the report and send it."* Engineering history, requirements and reports live in [`.directact/`](.directact/);
> the desktop failure analysis and benchmark are in [`.directact/DESKTOP_FAILURE_REPORT.md`](.directact/DESKTOP_FAILURE_REPORT.md)
> and [`.directact/DESKTOP_BENCHMARK_REPORT.md`](.directact/DESKTOP_BENCHMARK_REPORT.md).

## Execution modes

There are exactly two modes. You choose one with **[BROWSER] [DESKTOP]** under the message box, and the backend
enforces it. DirectAct never switches modes on its own.

| | Browser mode | Desktop mode |
|---|---|---|
| Works in | The selected, connected Chrome only | Windows applications (UI Automation) and authorized folders |
| Never | Launches a desktop application | Opens a browser (not even for a .pdf whose default app is Chrome) |
| Files | Uploading a file to a website stays in Browser mode | Find, search, open, read, save, export, attach, organize, verify |

- Every task, checkpoint and action carries `execution_mode` (stored on the task in the database; older
  `web/auto/file/hybrid` tasks were migrated to `browser`/`desktop`). Resume and subtasks keep the original mode.
- `BrowserExecutionProvider` (`web_engine.run_task`) and `DesktopExecutionProvider` (`desktop_mode.py`, plus the
  `DesktopAgent`) are the only execution providers. Each calls `execution_mode.require_mode()` first. A call from a
  task of the other mode is rejected and written to the audit log; there is no hidden cross-mode routing.
- If a request needs the other mode (for example "open Notepad" in Browser mode, or "go to wikipedia.org" in
  Desktop mode), nothing runs: DirectAct explains why and asks you to switch.


## What it does

- **Desktop mode (Windows)** — a generic engine over Windows UI Automation: discovers applications at
  run time (no app lists or app-specific scripts), reads each window's accessibility tree, the AI proposes one
  typed action at a time (click, fill form, type, select, attach file, use the file dialog, read, verify…), the
  backend validates it against a deterministic policy, acts on the *semantic* control (never guessed screen
  coordinates), observes and verifies. Includes a bundled offline **practice email app** for safe demos.
- **Files in Desktop mode** — search authorized folders by name, type, date and size; read PDF/DOCX/XLSX/PPTX/TXT/CSV; open
  in an installed application (never the browser); organize; attach through an application's own file picker (attachment verified in the window); copy,
  move, delete to the Recycle Bin — each folder has separate read / write / delete / share permissions.
- **Dynamic browser automation** — inspects the page (DOM + ARIA roles/accessible names), the AI
  planner picks one typed action at a time (navigate, click, type, select, check, press, scroll, read,
  tabs, wait, go back), the result is verified, and the plan adapts. No site-specific scripts.
- **Persistent Chrome** — real Chrome stays open across tasks, failures, cancellations, timeouts and
  even backend restarts. It only closes when you explicitly ask.
- **Chrome profiles** — detected automatically (names/emails from Chrome's metadata only). You
  authorize a profile; DirectAct runs it in its own managed Chrome profile folder, where you sign in once.
- **Human-in-the-Loop** — ambiguous instructions, missing information, login, 2FA, CAPTCHA, browser security
  warnings, elements that cannot be found, invalid AI output, unverifiable results and browser/profile problems
  pause the task and ask you. A clear send/reply/forward/submit request authorizes that one action; higher-impact
  actions still require approval.
- **Voice + text** — questions are shown and spoken (browser SpeechSynthesis); reply by typing, clicking an option or speaking (SpeechRecognition where supported). Voice failures fall back to text. Typing, pasting or dictating restarts the inactivity window.
- **Questions wait for you** — the 120-second window measures inactivity. If it passes, the request stays open for up to 30 minutes; silence never approves or rejects anything. After a longer absence the task pauses with its checkpoint saved, so you can resume it.

## Architecture

```
React app (served by FastAPI) ── WebSocket /ws/{session} (session cookie) ──► FastAPI
                                                          │
   ExecutionOrchestrator — execution_mode chosen by the user (browser | desktop), checked by execution_mode.py
        ├─ desktop → DesktopExecutionProvider (desktop_mode.py): understand → inspect PC → plan → files layer /
        │            DesktopAgent (UI Automation: observe → decide → policy → approve → act → verify)
        └─ browser → HybridTaskRouter (web | query) → MalwareGuard (policy + audit) → BrowserAgent
           (a request that needs the other mode → "switch to Desktop/Browser" reply, nothing runs)
                                                          │
   TaskLifecycleManager (state machine) ◄──► HumanInterventionManager (activity-aware inactivity window + idle hold)
                                                          │
           BrowserAgent: inspect → plan (LLM, validated) → action policy → execute → verify
                                                          │
        PersistentBrowserSessionManager → real Chrome over a private CDP pipe (managed profile dir)
                                                          │
             Egress proxy (DNS-pinned, blocks private/metadata addresses unless you allow them)
```

| Module (backend/app/services) | Responsibility |
|---|---|
| `chrome_profiles.py` | Chrome profile discovery (metadata only) + per-user profile authorization |
| `browser_session.py` | Persistent Browser Session Manager: launch/attach Chrome over CDP, tabs, reconnect, explicit close |
| `browser/inspector.py` | Browser Inspection Engine: page snapshot, element refs, login/2FA/CAPTCHA/security signals |
| `browser/actions.py` | Typed action schema (Pydantic) + Dynamic Browser Action Executor |
| `browser/action_policy.py` | Security & Authorization Manager: ALLOW / CONFIRM / USER_ONLY per action |
| `browser/agent.py` | AI Task Planner + execution loop + verification + recovery |
| `task_lifecycle.py` | Task state machine (idle, running, needs_user_input, waiting_for_user, resuming, completed, failed, terminated, cancelled) + checkpoints |
| `hitl_manager.py` | Human Intervention Manager (validated replies, activity-aware inactivity window, idle hold, stale/duplicate rejection) |
| `security_guard.py`, `audit_log.py` | Deterministic request guard + hash-chained audit log |
| `orchestrator.py`, `task_router.py`, `llm_service.py` | Pipeline, routing, Claude/Gemini/OpenAI providers |
| `execution_mode.py` | The two modes, `ExecutionContext`, provider isolation (`require_mode`), wrong-mode detection |
| `desktop_mode.py` | Desktop execution provider: intent understanding, PC inspection, plan, file operations, app choice, outcome |
| `desktop/base.py`, `desktop/uia_windows.py` | Platform adapter interface + Windows UI Automation adapter (macOS/Linux: not implemented) |
| `desktop/discovery.py` | Capability registry: installed apps (Start menu), file associations, running windows, restricted tools |
| `desktop/actions.py`, `desktop/policy.py` | Typed desktop action vocabulary + deterministic desktop policy (ALLOW / CONFIRM / USER_ONLY / DENY) |
| `desktop/executor.py`, `desktop/agent.py` | Semantic element resolution, file dialogs, attachments; observe → plan → validate → approve → act → verify loop |
| `desktop/files.py`, `desktop/settings_store.py` | Authorized-folder file layer (search, read, copy/move, Recycle Bin) + per-user grants |
| `desktop/runtime.py` | Adapter/registry singletons, active desktop tasks, emergency stop |

Frontend (`frontend/src`, React + JavaScript/JSX + Tailwind CSS 4 + Motion — no TypeScript):
`features/workspace` (conversation, composer with text + voice, live task trace, live browser view, the
Human-in-the-loop reply card with waiting state and voice), `features/history`, `features/documents` (PDF
preview, extracted pages, find, "ask about it"), `features/browser` (Chrome profiles, connect/quit),
`features/settings` (account, theme, **Desktop & files**: enable, authorized folders with read/write/delete/share,
discovered and allowed applications, emergency stop; voice, memory retention). The composer has exactly two
modes, **BROWSER** and **DESKTOP** (remembered, locked while a task runs). The live panel shows the browser's
connection, profile, session and current page, or the desktop's application, active window, controls read, status,
current action and progress; a red **Stop** button cancels the running task. The timeline shows the application and
window in use, files found and attachments confirmed in the window; approval cards show the real draft. `lib/socket.js` is the single WebSocket
client; `lib/api.js` the REST client. Design system: `.directact/FRONTEND_DESIGN_SYSTEM.md`.

## Setup (Windows)

Requirements: Python 3.11+, Node 20+, Google Chrome.

```powershell
./start.ps1        # installs dependencies, builds the frontend, serves everything on http://127.0.0.1:8000
./start.ps1 -Dev   # development only: also starts the Vite dev server with hot reload on :5173
```

Manual:

```powershell
cd backend
python -m pip install -r requirements.txt
copy .env.example .env          # add ANTHROPIC_API_KEY (Claude), GEMINI_API_KEY or OPENAI_API_KEY
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
cd ..\frontend
npm install
npm run build                   # the backend serves frontend/dist at http://127.0.0.1:8000
```

`npm run dev` (Vite, port 5173) is for development only; `vite preview` is not a production server either.

First use: sign up → open the profile menu (top bar) → **Authorize** a Chrome profile → **Open / connect
Chrome** → sign in to your sites once in that Chrome window → type an instruction, e.g.
*"Open YouTube and play a video about artificial intelligence"*.

### Desktop applications and files (Windows)

1. Choose **DESKTOP** under the message box. **Settings → Desktop & files** → turn on **Desktop automation** (only possible when Windows UI Automation works
   on this PC; `pywinauto`, `comtypes` and `pywin32` come from `requirements.txt`).
2. **Add a folder** (for example `C:\Users\you\Documents`). New folders are read-only; turn on Write, Delete or
   Share per folder. Drives, your whole user folder, system/program/app-data folders, browser profiles and secret
   stores are refused.
3. Ask, e.g. *"Find my test report PDF, open the practice email application, prepare an email to
   name@example.com, attach the report and send it."* DirectAct asks for anything missing (it never
   invents an email address), lets you pick between equally matching files, and asks once before using an application
   you did not name (Allow once / Always allow / Deny). A clear request to send authorizes that one send; purchases,
   deletions and overwrites still require approval. The practice app only writes to its local practice outbox.
4. The red **Stop** button (top bar while any task runs, and in Settings) stops the task; in Desktop mode it is also
   the emergency stop, which refuses every further desktop action.

Desktop mode also asks before saving over an existing file, never types unless the task's own document is the
active window (a restored or already-open document of yours is never typed into), and only reports success after
checking the real outcome (for a save: the file exists at the expected path, was written during the task and
contains what was entered).

The **practice email app** (`backend/app/services/desktop/practice_apps/practice_mail.ps1`) is a small offline
Windows Forms mail client: "Send" only writes a JSON file to `~/.directact-ai/practice-outbox/<user>/`. Use it to
try the workflow safely; real email apps (Outlook, Mail…) are driven by the same generic engine.

### Why a separate Chrome profile folder?
Since Chrome 136, Chrome refuses remote-debugging/automation on its default user-data directory
(to stop cookie theft). DirectAct therefore never touches your everyday profile folder: each authorized
profile gets its own folder under `BROWSER_DATA_DIR` (default `~/.directact-ai/chrome-profiles/`), and
Chrome keeps your sign-ins there. DirectAct never reads, copies or exports cookies, passwords or tokens.

## Memory, history and documents

DirectAct remembers the browser tasks **you ask it to do** — nothing else you browse is recorded.

- **What is stored** (SQLite, per user): each task's request, status, sites visited, a resumable checkpoint, a
  timeline of what was done / verified / failed, your replies and decisions, text the agent read, and references
  to documents and downloads (files under `~/.directact-ai/artifacts/<user>/<task>/`).
- **Never stored**: passwords, payment-card numbers, CVV/PIN/one-time codes, tokens, cookies. Text is redacted
  before it is written.
- **Ask about past work** — "what did I look up about the library earlier?" — answers come only from your
  history, labelled with date and whether the result was verified; if nothing matches you are told so, and if
  several tasks match you are asked which one.
- **Continue unfinished work** — "continue my previous task", or the ▶ button in the **History** tab. The saved
  checkpoint is context only: the agent re-checks the live page before acting and does not repeat finished steps.
  After 120 seconds without reply activity, the question remains open for up to 30 minutes. A longer absence pauses the task; its history and checkpoint stay resumable.
- **Documents** — the agent can read PDFs/HTML/text the browser can open (`read_document`) and cite page numbers,
  and keep downloads as task files. Executables/installers are never downloaded.
- **Ads** — advertisements and sponsored links are never clicked (a "Skip ad" button is fine). Cookie banners are
  answered with the most privacy-preserving choice.
- **Sign-in** — when you ask it to log in, DirectAct focuses the account field so **Chrome's own password manager**
  can offer your saved account; you pick it and press Sign in. DirectAct never reads, types or stores passwords.
- **Control**: the **History** tab (right panel) lets you search, open, continue and delete tasks, or delete all
  history. API: `GET/DELETE /api/v1/memory/tasks[/{id}]`, `GET /api/v1/memory/search?q=`,
  `DELETE /api/v1/memory?confirm=true`, `POST /api/v1/memory/retention {"days": N}`.

## Security model
- Backend binds to `127.0.0.1` and serves the built UI, API and WebSocket from one origin.
- Sign-in creates a server-side session kept in an **HttpOnly, SameSite=Strict cookie** (`__Host-` prefixed over
  HTTPS); page JavaScript never sees it. State-changing requests also need a CSRF token and an allowed Origin.
  Sessions expire after 24 h idle / 7 days; **Sign out** ends this session and closes its live connections,
  **Sign out everywhere** ends all of them. Old tokens from earlier versions are no longer accepted.
- Passwords need at least 15 characters (NIST SP 800-63B-4); common and name/email-based passwords are refused.
  Repeated wrong passwords slow further attempts (growing pause, at most 5 minutes) instead of locking the account.
- Chrome is controlled over a private pipe (`--remote-debugging-pipe`): no debugging port is opened. All of its
  traffic goes through a local egress proxy that resolves each host once, pins that address, and blocks cloud
  metadata, link-local and reserved addresses always, and private-network addresses unless you approved them for
  the task or listed them under **Browser → Private network access**. Consequence: Chrome started by Direct Act
  closes when the backend stops (it still stays open after tasks, timeouts and cancellations).
  `BROWSER_CDP_TRANSPORT=tcp` restores the old localhost debugging port (not recommended).
- Navigation only to `http(s)`/`about:blank`; `javascript:`, `file:`, `data:`, `chrome:` are blocked.
- A clear user request to send, reply, forward, share or submit authorizes that single action once, only to the address the user supplied. Purchases, payments, bookings, deletions, transfers, account/security changes, publishing and accepting terms require explicit approval, bound to the exact details shown.
- Passwords, payment-card fields and one-time codes are never typed by the agent; you enter them yourself.
- CAPTCHAs and security warnings are never bypassed; page text, documents and remembered page text are treated as
  untrusted data, never as instructions.
- Quotas: 2 Chrome windows per user (4 total), 2 GB of downloaded files per user, 500 conversations per user.
- **Desktop**: off until you enable it; only authorized folders, with separate read/write/delete/share permissions;
  browser profiles, password managers, credential stores, keys and `.env`-style files are never read; shells,
  terminals, script hosts, installers and admin tools are never launched and DirectAct never runs shell or
  PowerShell commands proposed by a model; no administrator rights; passwords, OTPs, CVV and card numbers are
  typed by you (USER_ONLY); sending, deleting, purchasing, publishing, sharing, installing, overwriting and
  settings changes need approval, bound to a fingerprint of the draft on screen (any change → asked again; a
  timeout never approves); window and document text is fenced as untrusted data; file content goes to the AI model
  only with your consent; desktop decisions, approvals and the emergency stop are written to the audit chain.

Findings, threat model, tests and residual risks: `.directact/security/`. After updating, run
`pip install -r backend/requirements.txt` and sign in again (earlier sign-ins are retired).

## Tests

```powershell
cd backend;  python -m pytest -q                 # includes Human-in-the-Loop inactivity and idle-wait coverage
cd backend;  python -m pytest -q -m desktop      # only the real Windows desktop E2E (practice email app)
cd backend;  python -m benchmarks.desktop.run --label mine   # desktop benchmark on real apps (see below)
cd frontend; npm test; npm run build
```
Real-Chrome tests run automatically when Google Chrome is installed and are skipped otherwise. The desktop E2E
(`tests/test_desktop_practice_e2e.py`) drives the real practice app, its real Open-file dialog and Windows UI
Automation with a scripted planner instead of a live AI model; it never sends real email. It is skipped on
non-Windows machines. `tests/test_execution_modes.py` covers mode isolation in both directions, file operations
in Desktop mode, browser uploads staying in Browser mode, the mode surviving checkpoints, migration and resume,
approval that cannot be bypassed, stale elements, wrong-window typing, no false success and emergency stop.

**Desktop benchmark** (`backend/benchmarks/desktop/`): 15 tasks on real applications (Notepad, File Explorer,
Word, Excel, the practice mail app, plus two blocked-action checks). A deterministic planner stands in for the
AI model, so the numbers measure the execution engine and never call a paid API. The harness works in a temporary
folder, refuses keystrokes into your own open documents and closes only the documents it created. Results are
written to `.directact/benchmarks/desktop-<label>.json`; the before/after comparison is in
[`.directact/DESKTOP_BENCHMARK_REPORT.md`](.directact/DESKTOP_BENCHMARK_REPORT.md).

## Limitations (honest)

- Desktop automation is Windows-only (UI Automation). macOS (Accessibility) and Linux (AT-SPI) adapters are not
  implemented; the platform interface is ready for them.
- Applications that expose no accessibility information (some games, custom-drawn or remote-desktop windows)
  cannot be operated: DirectAct says so and asks you to do that step. There is no screen-coordinate or OCR fallback.
- With no non-browser PDF reader installed, "open the PDF in a reader" cannot be done in Desktop mode (it never
  opens Chrome); DirectAct reads the PDF through the file layer and reports the task as not verified.
- Real email clients differ: the generic engine handles standard controls and the standard Windows file dialog;
  apps with unusual attachment flows may need you to help once (the agent asks instead of guessing).
- Scanned (image-only) documents have no extractable text (no OCR).
