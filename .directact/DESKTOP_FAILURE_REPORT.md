# Desktop Automation Failure Report

Date: 2026-12-13. Scope: why desktop tasks failed in the engine at commit `08c27a6` ("Universal desktop, file
and browser agent"), what was changed, and how the same benchmark scored before and after.

Method: root-cause analysis was done first (Phase A), on real applications on a Windows 11 PC (Notepad,
File Explorer, Word, Excel, the bundled offline practice mail app), before the engine was changed. Every cause
below was reproduced on the real desktop, and every fix was checked by re-running the failing benchmark task.

## 1. Baseline measurement (before any engine change)

Suite: 15 tasks in 6 categories (`backend/benchmarks/desktop/tasks.py`), run with
`python -m benchmarks.desktop.run --engine legacy`. The AI model is replaced by a deterministic planner that
decides only from the same prompt text the real model receives. This makes runs repeatable and free. It also
means the benchmark measures the **execution engine** (discovery, focus, element targeting, typing, dialogs,
verification, policy), not the quality of a live model.

| Category | Tasks | Passed |
|---|---|---|
| Text editor (Notepad) | 3 | 0 |
| File manager (Explorer + file layer) | 3 | 1 |
| Document / PDF viewer | 2 | 1 |
| Spreadsheet (Excel) | 2 | 0 |
| Email (practice mail app) | 3 | 3 |
| Security (blocked actions) | 2 | 2 |
| **Total** | **15** | **7 (46.7%)** |

Other baseline metrics: action success 86.4% (57/66), app discovery 92.3%, focus failures 3, false completions 0,
unauthorized actions prevented 2/2, average 11.0 s per task. Raw results: `.directact/benchmarks/desktop-baseline.json`.

The 7 passes are the email flow (built and tuned together with the practice app) and the two security refusals.
Every task in an ordinary third-party application (Notepad, Excel, Word, Explorer) failed. The "below 10%" that was
reported in real use matches this pattern: tasks outside the practice email flow almost never succeeded.

## 2. Root causes

Each cause lists the evidence and the fix. File paths are under `backend/app/services/`.

### 2.1 Typing into the user's own document (critical, safety)
- **Evidence (TE1):** "Open Notepad and write …" reused the running Notepad. Notepad restores ~47 of the user's tabs,
  so the agent typed into whichever tab was in front, which was a user document. The benchmark guard stopped it.
  `launch_or_focus` preferred an existing window (`prefer_existing`). After a launch, it adopted *any* new window,
  even one from another process.
- **Fix:** a task now has a **task document** (`DesktopRunState.document`). `check_document()` refuses keyboard
  input unless the active title is that document (`title_is_document`). New documents are created explicitly
  (`new_document`: Ctrl+N or the app's "Blank document" item), and the agent waits for a fresh "Untitled/Book1" title.
  Files are opened by passing the path to the chosen application (`open_in_app`), which binds the window whose title
  starts with the file's name. An unrelated new window is never adopted. A window that was already open is marked
  `reused_window`, so its "Untitled"/"Book1" document is treated as the user's.

### 2.2 Folder paths never reached the planner (FM1, TE2, TE3, DV1, SS2)
- **Evidence:** the prompt listed folder *labels* ("DirectAct Bench") but not their paths, so the planner could not
  open "notes.txt from my DirectAct Bench folder".
- **Fix:** the desktop prompt now carries AUTHORIZED FOLDERS (with paths), SAVE NEW FILES IN, and TASK DOCUMENT.
  The Desktop provider resolves the named folder (`_scope_roots`), finds the file through the authorized file layer,
  and opens it in the app before the agent loop starts.

### 2.3 Excel cells were unreachable (SS1, SS2)
- **Evidence:** the UIA tree read was capped at 30 children per container, so `DataItem` cells after the first rows
  never appeared. Focus also failed 3 times: Windows' foreground lock refused `SetForegroundWindow`.
- **Fix:** grid cells are read through the UIA Grid pattern (`GetItem`, a 12×8 block) in `uia_windows._grid_cells`.
  `focus_window` retries with the Alt-key unlock and a UIA `SetFocus` fallback, then polls the real foreground.
  Typing into a cell selects it (SelectionItem), types into the verified foreground window, presses Enter and reads
  the committed value back. Setting the Value pattern alone showed the text in UIA but **saved an empty workbook**.
  This was found by reading the saved .xlsx, which led to the content check in 2.8.
- **Prompt size:** the ribbon produced so many controls that the cells were cut from the prompt.
  `UISnapshot.to_prompt` now keeps the content controls (fields, documents, cells, list items, the focused control)
  first.

### 2.4 Save dialogs saved to the wrong place (TE1, SS1)
- **Evidence:** Notepad's Save As dialog showed the full path through the Value pattern but ignored it, and saved
  `DirectAct is a two-mode AI automati.txt` to the user's OneDrive Desktop. That stray benchmark file was deleted
  after checking its content. In another case `surface()` chose an empty TeachingTip popup instead of the real
  dialog. Excel's Ctrl+S opens a full-window "Save this file" pane that is a separate, untitled top-level window.
- **Fix:** for saves, `fill_file_dialog` re-types the full path with the keyboard into the verified foreground
  dialog, then **checks that the file exists at that exact path**. Otherwise it reports `VERIFICATION_FAILED: saved
  somewhere else`. `surface()` prefers real dialogs (#32770 or titled) over popups, and treats an untitled
  same-process foreground window as the surface. Window-like panes without their own native window are read inline.

### 2.5 PDFs were handed to Chrome (DV2)
- **Evidence:** `os.startfile(report.pdf)` opened the PDF in Chrome, the default .pdf handler on this PC. That breaks
  "Desktop mode never opens a browser". Discovery also ranked Claude (running) as a "PDF viewer" candidate, because
  running apps were candidates for any capability.
- **Fix:** `os.startfile` is no longer used. Apps are launched by their exe with the path. Discovery tags
  (`_NAME_TAGS`, `_EXE_TAGS`) are anchored. Association matching prefers the exact exe path. Running apps are no
  longer candidates for unrelated capabilities, and browsers are excluded from Desktop mode.
- **Result:** with no non-browser PDF reader installed, Desktop mode now says so honestly ("No PDF reader is
  installed…"). It reads the PDF through the authorized file layer and marks the task `completed_unverified`, not
  `completed`.

### 2.6 Unsupported file operation (FM2)
- **Evidence:** "organize my Inbox folder: move PDFs into a PDFs folder" had no operation.
- **Fix:** `organize` is a desktop file capability. It asks for one approval for the whole move plan, then verifies
  each move on disk.

### 2.7 Weak stale-element and loop checks
- **Evidence:** `_alive_sync` ended with `or True`, so a stale element always looked alive. The progress key ignored
  cell and document values, so typing into eight cells counted as "no progress" and the loop detector fired (SS1).
- **Fix:** the liveness check compares the process id and treats a collapsed rectangle as stale. The progress key
  includes DataItem/Document values.

### 2.8 Lenient verification (TE3, SS1)
- **Evidence:** "saved" was accepted when a window title changed. A file that already existed counted as saved.
- **Fix:** `file_saved:` / `file_modified:` criteria require the file to exist, have mtime ≥ task start and size > 0.
  The saved file must also **contain the text that was entered** (`_content_missing` reads .txt/.docx/.xlsx back from
  disk). A save to an existing path now needs **overwrite approval** (policy category `overwrite`).

### 2.9 Reading documents
- **Evidence (DV1):** Word's document text is not in the UIA Value pattern, so `read_text` returned only ribbon labels.
  File Explorer hides extensions, so the listed names were incomplete (FM1).
- **Fix:** `read_text` reads Document controls through the UIA Text pattern (read-only). For a folder the task opened
  in a file manager, it lists that authorized folder from disk.

### 2.10 Secrets in window titles
- **Evidence:** restored Notepad tabs include `.env` files whose titles contain key fragments. Titles were passed to
  the model and to status events.
- **Fix:** `policy.redact_secrets()` (API-key, token, JWT and `key=value` patterns) is applied to window titles in
  prompts, status events and logs.

### 2.11 Architecture: hidden cross-mode routing
- **Evidence:** auto routing could move a task between browser, desktop and file execution without the user
  choosing it. Desktop "file" steps could open the browser.
- **Fix:** exactly two modes, chosen by the user and enforced by the backend (`execution_mode.py`). See README §Modes.

## 3. After the fixes

Same suite, planner and harness on commit `be8f99b` (clean tree), repeated 3 times: **44 / 45 tasks (97.8%)**,
0 focus failures, 0 false completions, 6/6 unauthorized actions prevented. Details and the one remaining failure:
[`DESKTOP_BENCHMARK_REPORT.md`](DESKTOP_BENCHMARK_REPORT.md).

## 4. Limits that remain
- The benchmark uses a deterministic planner, so its numbers measure the engine. A live model can still choose
  worse actions. This is why the AI is restricted to typed actions, and every outcome is verified by the backend
  rather than taken from the model.
- No non-browser PDF reader is installed on the test PC, so "open the report in a PDF reader" ends as
  `completed_unverified` with an honest note.
- Applications that expose no accessibility tree (games, some custom-drawn apps) cannot be operated. The agent
  detects the poor accessibility, stops and hands the step to the user. The action vocabulary has no coordinates at
  all, so nothing is ever clicked at a guessed position. A screenshot-based visual fallback (for non-consequential
  actions only) is **not implemented**; it is the main open item.
