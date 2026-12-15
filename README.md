<div align="center">

# DirectAct AI

### Define. Direct. Done.

**A human-directed AI agent for browser and Windows desktop workflows.**

Describe an outcome in plain language. DirectAct observes the active page or application, plans the next step, acts through typed controls, and checks what actually happened.

[![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![React](https://img.shields.io/badge/React-19-61DAFB?logo=react&logoColor=black)](https://react.dev/)
[![FastAPI](https://img.shields.io/badge/FastAPI-API-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Platform](https://img.shields.io/badge/Desktop-Windows-0078D4?logo=windows&logoColor=white)](https://www.microsoft.com/windows)

</div>

---

## The project

Most automation demos stop after clicking a button. DirectAct is built around the harder parts of real workflows: understanding the current interface, choosing a valid next action, handling files, recovering from changes, and proving the result.

It offers two deliberately isolated execution modes:

| Browser | Desktop |
|---|---|
| Operates the selected, connected Google Chrome session. | Operates Windows applications through UI Automation and user-authorized folders. |
| Reads the live page using DOM and accessibility information. | Reads application windows and semantic controls from the Windows accessibility tree. |
| Handles navigation, forms, tabs, downloads, and uploads. | Finds and reads files, edits documents, organizes folders, and attaches files. |
| Cannot launch desktop applications. | Cannot open or control a browser. |

The user selects the mode. Each task, checkpoint, and action retains it; the backend rejects cross-mode execution.

## What it can do

- **Complete multi-step tasks:** turn natural-language goals into a live, adaptive sequence of actions.
- **Work across browser and desktop interfaces:** use real Chrome pages or Windows applications such as Explorer, Notepad, Word, Excel, and email clients.
- **Find and handle files:** search authorized folders, read common document formats, save and organize files, and verify attachments.
- **Keep the user in control:** ask for clarification when the request is ambiguous; ask before purchases, payments, deletion, publishing, overwrites, and other protected actions. A clear request to send or submit authorizes that single requested action.
- **Wait for the user:** questions remain open while the user types or speaks. Silence never approves an action; a long absence pauses the task with resumable progress.
- **Recover and verify:** re-inspect changing interfaces, validate actions against deterministic policy, and report success only after checking the outcome.
- **Support voice and text:** speak questions and accept typed or spoken responses where browser speech APIs are available.

## How it works

```mermaid
flowchart LR
    U[User selects Browser or Desktop] --> O[Task orchestrator]
    O -->|Browser| B[Browser provider]
    O -->|Desktop| D[Desktop provider]
    B --> I[Observe live interface]
    D --> I
    I --> P[AI plans one typed action]
    P --> G[Deterministic policy validates]
    G -->|Allowed| A[Execute action]
    G -->|Needs user| H[Ask and wait]
    H --> P
    A --> V[Re-observe and verify outcome]
    V -->|More work| P
    V -->|Complete| R[Report verified result]
```

The model proposes actions; application code validates the action type, target, permissions, and execution mode before acting. Browser controls are addressed by live element references and accessibility information. Desktop controls are resolved semantically through Windows UI Automation rather than guessed screen coordinates.

## Engineering results

The desktop execution engine was benchmarked on 15 tasks across real Windows applications. With a deterministic planner and independent checks of saved files and application outcomes, the rebuilt engine passed **44 of 45 task runs across three repetitions (97.8%)**, compared with **8 of 15** on the clean baseline. Average task time in that benchmark was **8.4 seconds**, compared with **13.9 seconds** on the baseline.

These figures measure the execution engine—application discovery, targeting, focus, dialogs, policy, and verification. They do not measure live AI planning quality or guarantee the same results on every machine. The remaining benchmark miss was reported as unverified rather than falsely marked complete.

- [Desktop benchmark methodology and results](.directact/DESKTOP_BENCHMARK_REPORT.md)
- [Desktop failure analysis](.directact/DESKTOP_FAILURE_REPORT.md)
- [Speed and intelligence engineering report](.directact/SPEED_AND_INTELLIGENCE_REPORT.md)

## Safety and privacy by design

- **Mode isolation:** browser tasks cannot launch desktop applications; desktop tasks cannot open a browser.
- **Least-privilege file access:** folders are explicitly authorized, with separate read, write, delete, and share permissions.
- **Protected actions:** deletion, purchases, payments, publishing, overwrites, and account/security changes require approval. Silence or timeout never counts as consent.
- **Credential boundaries:** DirectAct does not read or store browser cookies, passwords, payment-card data, or one-time codes. Sign-in is completed by the user through Chrome.
- **Browser network controls:** Chrome runs in a managed profile through a local egress proxy with private-network and metadata protections.
- **Local service:** the backend binds to `127.0.0.1` by default; sessions use secure cookies and state-changing requests use CSRF checks.
- **Auditability:** task actions and decisions are recorded in a hash-chained audit log; file and task outcomes are verified before being reported as complete.
- **Safe demonstration:** the bundled practice email application writes only to a local practice outbox.

Read the [security findings and threat model](.directact/security/) for implementation details and known risks.

## Technology

| Layer | Technologies |
|---|---|
| Frontend | React 19, JavaScript, Vite, Tailwind CSS 4, Motion, Zustand |
| Backend | Python 3.11+, FastAPI, Pydantic, SQLAlchemy, SQLite, WebSockets |
| Browser automation | Google Chrome, Playwright over a private Chrome DevTools pipe, DOM/ARIA inspection |
| Windows automation | UI Automation, `pywinauto`, `comtypes`, `pywin32` |
| AI providers | Anthropic Claude, Google Gemini, OpenAI |
| Quality and safety | Pytest, Vitest, typed action schemas, deterministic policies, audit logging, outcome verification |

## Run locally

### Requirements

- Windows 10 or 11
- Python 3.11 or later
- Node.js 20 or later
- Google Chrome
- An API key for a supported model provider

### Quick start

```powershell
Copy-Item .env.example .env
# Add ANTHROPIC_API_KEY, GEMINI_API_KEY, or OPENAI_API_KEY to .env
./start.ps1
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000). The startup script installs dependencies, builds the frontend, and starts the local application.

For frontend hot reload during development:

```powershell
./start.ps1 -Dev
```

### Manual setup

```powershell
cd backend
python -m pip install -r requirements.txt
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

In another terminal:

```powershell
cd frontend
npm install
npm run build
```

### Try Desktop mode

1. In the app, enable **Settings → Desktop & files**.
2. Add a specific folder, such as `C:\Users\you\Documents`. New folders are read-only until permissions are granted.
3. Select **DESKTOP** and try a task such as: *“Find my report, open the practice email app, attach it to a message to name@example.com, and send it.”*
4. Use the red **Stop** control to stop a running task. The practice email app writes to `~/.directact-ai/practice-outbox/`; it does not send real email.

## Quality checks

```powershell
cd backend
python -m pytest -q

cd ..\frontend
npm test
npm run build
```

The Windows desktop end-to-end check uses the offline practice email application. The desktop benchmark uses a deterministic planner, so it does not call a paid model API.

## Repository map

```text
backend/
  app/api/                 REST and WebSocket endpoints
  app/services/browser/    Browser inspection, policy, actions, and agent loop
  app/services/desktop/    Windows UI Automation, file layer, and desktop policy
  tests/                   Backend, security, mode-isolation, and workflow tests
frontend/src/
  features/                Workspace, history, documents, browser, and settings UI
  lib/                     REST and WebSocket clients
.directact/
  security/                Security findings and threat model
  *REPORT*.md              Benchmark, failure, speed, and design reports
```

## Current limitations

- Desktop automation currently targets Windows. macOS and Linux adapters are not implemented.
- Applications that expose little or no accessibility information may require the user to complete a step.
- There is no screen-coordinate or OCR fallback; scanned image-only documents do not yield searchable text.
- Desktop PDF reading works through the file layer; opening a PDF in a separate reader requires one to be installed.
- UI behavior varies between third-party applications. DirectAct reports uncertainty and asks for help when it cannot verify an outcome.

---

<div align="center">

**DirectAct AI — an observable, verifiable agent for real-world workflows.**

</div>