# Universal Desktop, File and Browser Agent — Report

> **Superseded in part (2026-12-13).** The auto routing described in §1 (`universal/routing.py`,
> `universal/runner.py`, routes `file`/`hybrid`) was removed. DirectAct now has exactly two user-chosen modes,
> Browser and Desktop, enforced by the backend (`execution_mode.py`, `desktop_mode.py`). File operations are Desktop
> capabilities. See README §Execution modes and `DESKTOP_FAILURE_REPORT.md`. The desktop modules in §2 remain.

Date: 2026-12-12. Scope: upgrade of DirectAct from a Chrome-only agent into a universal agent for the browser,
Windows desktop applications and local files. Principle kept throughout: **the model reasons about what needs to
be done; the backend decides how it can safely be done.**

## 1. Architecture

```
chat / voice ─► ExecutionOrchestrator.process
                 ├─ memory recall / resume (unchanged)
                 ├─ universal routing  (app/services/universal/routing.py)
                 │    1 fast cue screen (no local cues → browser pipeline, zero added latency)
                 │    2 environment discovery: desktop on/off + adapter health, authorized folders,
                 │      installed apps (Start menu), file associations, running windows
                 │    3 intent understanding: AI proposal (objective, entities, file query, ordered subtasks,
                 │      prepared content, missing info) validated by intent_from_model; rule fallback
                 │    4 route planner: scores candidates on availability, permissions, interaction reliability
                 │      and risk; keeps every rejected alternative with its reason (task_route event)
                 ├─ desktop | file | hybrid ─► UniversalTaskRunner (app/services/universal/runner.py)
                 │      missing info → file search/choice → consent → app choice + authorization
                 │      → DesktopAgent (observe → plan → validate → approve → act → verify) → browser step
                 └─ browser | query ─► existing TaskRouter → MalwareGuard → BrowserAgent (unchanged)
```

Shared by every environment: TaskLifecycleManager (states, checkpoints, stop), HumanInterventionManager
(120 s, validators, typed `details` for review cards), memory recording (environment + apps per task), the
hash-chained audit log, typed WebSocket events.

## 2. Modules

| Module | Role |
|---|---|
| `desktop/base.py` | Platform abstraction: `DesktopAdapter`, `WindowInfo`, `UIElement`, `UISnapshot` (bounded, fingerprinted, accessibility quality), `UnsupportedPlatformAdapter` |
| `desktop/uia_windows.py` | Windows UI Automation adapter (pywinauto UIA backend) on one MTA COM worker thread; bounded tree reads; Invoke/Value/Toggle/SelectionItem/ExpandCollapse/Scroll patterns; modal-safe native button clicks; keyboard only after foreground verification |
| `desktop/discovery.py` | Capability registry from the live system: Start-menu apps, `AssocQueryString` handlers (.pdf, .docx, mailto…), running windows; generic capability tags; restricted tools marked |
| `desktop/actions.py` | Typed action vocabulary (Pydantic discriminated union) — 26 actions incl. attach_file, select_file_in_dialog, fill_form, verify_state, ask_user, done/fail; unknown actions and Win-key combos are unrepresentable |
| `desktop/policy.py` | Deterministic policy: ALLOW / CONFIRM / USER_ONLY / DENY from the control's role and accessible name, key combo, file type and folder permission — never from window text |
| `desktop/executor.py` | Semantic element resolution (automation id → name → label → synonyms; ambiguity → ask), file dialogs (id 1148 / IDOK), attachment verification in the window, launch-or-focus, stale-element re-location, one retry on STALE/TIMEOUT, cancellation |
| `desktop/agent.py` | Desktop agent loop with loop/stagnation detection, poor-accessibility hand-off, approval cards built from the on-screen draft and bound to its fingerprint, evidence collection, success-criteria verification |
| `desktop/files.py` | Authorized-folder file layer: search (name/ext/date/size, keyword scoring), choose (unique / latest / ambiguous), read PDF/DOCX/XLSX/PPTX/text, copy/move/write, Recycle-Bin delete, sensitive-path and grant validation |
| `desktop/settings_store.py`, `models/desktop.py` | Per-user desktop settings, folder grants (read/write/delete/share), app grants (new tables) |
| `desktop/runtime.py` | Adapter + registry singletons, active desktop tasks, emergency stop |
| `universal/routing.py`, `universal/runner.py` | Intent, route planning, multi-environment execution |
| `api/routes/desktop.py` | REST API (below) |

## 3. Interaction mechanisms (in order of preference)

1. UI Automation patterns on the semantic control (ValuePattern.SetValue, InvokePattern, SelectionItem…).
2. Native button messages for standard Win32 buttons when a modal dialog would block Invoke.
3. Keyboard input, only after verifying that the target window is in the foreground.
4. The application's own file picker for attachments (filename box + IDOK), then verification that the file name
   is visible in the draft. A closed dialog is not treated as proof.
5. No coordinate clicking or OCR: windows without usable accessibility information are reported and the user is
   asked to do that step (`allow_visual_fallback` is stored but reported as unsupported).

## 4. File-system security

Off until desktop automation is enabled; only folders the user adds; separate read / write / delete / share;
refused grants: drive roots, the whole user folder, Program Files, ProgramData, Windows, AppData (except specific
temp sub-folders), browser profiles, password managers, credential/vault folders, `.ssh`/`.aws`/…; sensitive files
(`.env`, keys, `Login Data`, cookies, `.kdbx`…) are skipped by search and refused by every operation; executables
are never opened or attached; share without the share permission → approval; delete → approval + Recycle Bin;
overwrite → approval; document text goes to the AI model only with consent (setting or per-task Allow once).

## 5. Email-with-attachment workflow

Generic, not tied to any client: missing recipient → asked (validator requires an address; never invented) →
file found in authorized folders (choice card if ambiguous) → email-capable app chosen from discovered
capabilities (user choice if several; practice app only when asked for) → app authorization (Allow once /
Always allow / Deny) → DesktopAgent opens a new message, fills To/Subject/Body by field semantics, attaches via
the app's file picker and verifies the file name in the draft → Send is classified CONFIRM → approval card with
recipient, subject, message preview, attachment name/size/verified, application and expected result → the draft
is re-read right before clicking (any change → re-approval) → evidence collected after sending → truthful result.
Deny → "nothing was sent; the draft is still open". A timeout never approves.

## 6. Frontend

Composer: Auto routing + advanced Browser / Desktop / Files selector. Timeline: route pill and "Route" panel
(reason, subtasks, alternatives), application and window, desktop step labels, file chips (name, type, size),
attachments confirmed in the window. Approval card: real draft details (`details` on the intervention). Settings →
Desktop & files: enable (only when the adapter works), document-AI consent, folders with permission toggles,
discovered and always-allowed apps, running tasks, emergency stop. History: environment label + Browser /
Desktop & files filters, apps used. Live view: browser and application windows. Welcome text and suggestions no
longer describe a browser-only product.

## 7. API and database

REST (`/api/v1/desktop`): `GET status`, `PUT settings`, `GET apps`, `GET/DELETE apps/authorized`,
`GET/POST/PATCH/DELETE folders`, `GET files/search`, `GET tasks`, `POST emergency-stop`.
WebSocket: `chat_message.target_engine` accepts auto/web/desktop/file/hybrid; new `emergency_stop` message;
new events `task_route`, desktop `task_progress`, `emergency_stop_result`; step events carry `environment`, `app`,
`artifact`; `intervention_requested.details`.
Database: new tables `desktop_settings`, `folder_grants`, `app_grants`; `browser_tasks.environment` and
`browser_tasks.apps` added by an idempotent compatibility migration (old rows read as browser).

## 8. Tests

Run on the Windows development PC, 2026-12-12:
- Backend full suite (`python -m pytest -q --ignore=tests/test_task_intelligence_live.py`): 370 passed, 5 skipped,
  1 failed — `test_existing_chrome_real.py::test_existing_signed_in_session_is_reused_and_survives_restart`, which
  depends on the state of the user's own running Chrome; it passed when re-run alone (5/5 in that file).
  Baseline before the upgrade: 330 passed, 5 skipped.
- Desktop E2E on the real desktop: 2 passed (~30 s). Unit tests for the new layer: 39 passed.
- Frontend: vitest 31 passed (9 files); `npm run build` OK.
- `tests/test_desktop_universal.py` — routing cues, rule and model intent validation, route planning, file
  permissions/search/choice/sensitive paths, typed actions, desktop policy (send, passwords/OTP, Enter on Send,
  shortcuts, executables, settings windows, prompt injection in window text), semantic element finding, file
  dialog parts, emergency stop isolation, orchestrator integration, REST routes.
- `tests/test_desktop_practice_e2e.py` (marker `desktop`) — the safe demo on the real Windows desktop with the
  practice app: deny → nothing in the outbox; approve → exactly one sent message with the verified attachment.
- Frontend `src/lib/__tests__/desktop.test.js` — step labels, route/progress events, emergency stop notice.

## 9. Limitations

Windows only; no visual/OCR fallback; apps without accessibility cannot be operated; real email clients with
unusual attach flows may need a user step; scanned PDFs have no text; resume of a desktop task re-plans from the
live screen instead of replaying the checkpoint; document AI summaries need a configured model.
