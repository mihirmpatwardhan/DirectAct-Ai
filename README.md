# DirectAct-AI (Lakshya-AI)

**Define. Direct. Done.** — an AI agent that operates **Google Chrome** for you from natural-language
instructions. It plans each step from the live page, asks you whenever it cannot continue safely
(text **and** voice, strict 120-second reply window), and never closes your browser.

> Browser-only. Desktop/OS automation was removed. Engineering history, requirements and the
> implementation state live in [`.directact/`](.directact/).

## What it does

- **Dynamic browser automation** — inspects the page (DOM + ARIA roles/accessible names), the AI
  planner picks one typed action at a time (navigate, click, type, select, check, press, scroll, read,
  tabs, wait, go back), the result is verified, and the plan adapts. No site-specific scripts.
- **Persistent Chrome** — real Chrome stays open across tasks, failures, cancellations, timeouts and
  even backend restarts. It only closes when you explicitly ask.
- **Chrome profiles** — detected automatically (names/emails from Chrome's metadata only). You
  authorize a profile; DirectAct runs it in its own managed Chrome profile folder, where you sign in once.
- **Human-in-the-Loop everywhere** — ambiguous instructions, missing information, login, 2FA, CAPTCHA,
  browser security warnings, elements that cannot be found, invalid AI output, unverifiable results,
  browser/profile problems and consequential actions all pause the task and ask you.
- **Voice + text** — every question is shown and spoken (browser SpeechSynthesis); reply by typing,
  clicking an option or speaking (SpeechRecognition where supported). Voice failures fall back to text.
- **Strict 120 s timeout** — no valid reply within 120 seconds ⇒ the *task* is terminated with
  "Task terminated because no user response was received within 120 seconds." Chrome stays open.

## Architecture

```
React app (served by FastAPI) ── WebSocket /ws/{session} (session cookie) ──► FastAPI
                                                          │
            HybridTaskRouter (web | query) → ExecutionOrchestrator → MalwareGuard (policy + audit)
                                                          │
   TaskLifecycleManager (state machine) ◄──► HumanInterventionManager (120 s server-side timer)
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
| `hitl_manager.py` | Human Intervention Manager (validation, stale/duplicate rejection, 120 s timeout) |
| `security_guard.py`, `audit_log.py` | Deterministic request guard + hash-chained audit log |
| `orchestrator.py`, `task_router.py`, `llm_service.py` | Pipeline, routing, Claude/Gemini/OpenAI providers |

Frontend (`frontend/src`, React + JavaScript/JSX + Tailwind CSS 4 + Motion — no TypeScript):
`features/workspace` (conversation, composer with text + voice, live task trace, live browser view, the
Human-in-the-loop card with 120 s countdown and voice), `features/history`, `features/documents` (PDF
preview, extracted pages, find, "ask about it"), `features/browser` (Chrome profiles, connect/quit),
`features/settings` (account, theme, voice, memory retention). `lib/socket.js` is the single WebSocket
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
  A 120-second timeout ends only the task; its history and checkpoint stay.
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
- Consequential actions (send, post, buy, pay, book, delete, transfer, account/security changes, sign out,
  accepting terms) need your explicit Approve **each time**, bound to the exact text, address and page shown.
- Passwords, payment-card fields and one-time codes are never typed by the agent; you enter them yourself.
- CAPTCHAs and security warnings are never bypassed; page text, documents and remembered page text are treated as
  untrusted data, never as instructions.
- Quotas: 2 Chrome windows per user (4 total), 2 GB of downloaded files per user, 500 conversations per user.

Findings, threat model, tests and residual risks: `.directact/security/`. After updating, run
`pip install -r backend/requirements.txt` and sign in again (earlier sign-ins are retired).

## Tests

```powershell
cd backend;  python -m pytest -q                 # set RUN_FULL_120S_TEST=1 to include the real 120 s test
cd frontend; npm test; npm run build
```
Real-Chrome tests run automatically when Google Chrome is installed and are skipped otherwise.
