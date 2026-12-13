# Desktop mode as a general PC agent: engineering report (13 Dec 2026)

This work is scoped to Desktop mode. The Browser-mode code (`web_engine`, `browser/`, Playwright/CDP) was not changed. The only shared change is the Desktop-mode check in `execution_mode.mode_mismatch`: it used to send web requests made in Desktop mode to Browser mode, and now returns nothing. The Browser-mode checks in that function are unchanged.

## 1. Audit: why tasks failed before

| Symptom | Root cause |
|---|---|
| "Which application should I use?" with unrelated apps | When the named app wasn't found, the app picker fell back to every installed app. Fixed in `33a67cc`: the named app is matched against discovery, and a missing app is reported. |
| "Create a folder on my Desktop" failed or asked for setup | File work only used folders the user had added in Settings. `create_folder` wrote into the *first* writable grant and had no notion of "Desktop". |
| WhatsApp messages not sent | Desktop mode had no messaging flow: no recipient or message fields in the plan, and the only send path was email. Pressing Enter in a chat box was classified as a harmless key, so a send could happen without the send rules. Nothing checked that the message appeared in the chat. |
| Marathi/Hinglish requests misunderstood | The intent prompt was English-only and had no translation field. |
| "Open Chrome and search …" refused | Desktop mode excluded browsers and redirected web requests to Browser mode. |
| Multi-step "folder + editor + save inside it" | There was no "the folder from the previous step". Save dialogs whose purpose the model left out were filled like Open dialogs (wrong name and folder), and a reused tabbed editor was not recognised as having a new document. |

## 2. Architecture (one engine, no per-app code)

Request → **Intent engine** (LLM, structured JSON plan, multilingual) → **Environment discovery** (OS folders, drives, installed and running apps) → **Planner validation** (backend checks every step and parameter) → **Tool layer** → **Observe → think → act → verify loop** → verified result.

- **Folders from the OS** (`files.known_folders`): Windows Known Folder IDs through `SHGetKnownFolderPath`, so OneDrive-redirected and renamed folders resolve correctly (here, Desktop is `~\OneDrive\Desktop`). On Linux it uses XDG. There are no fixed paths or usernames. A new setting, **Use my standard folders** (on by default, Settings → Desktop & files), gives read and write access to Desktop, Documents, Downloads, Pictures, Music and Videos. Delete is not included, and the sensitive-location rules still apply inside them (`.env` files, keys, browser profiles, DirectAct's backend).
- **Location resolution** (`DesktopExecutionProvider.resolve_location`) maps what the user called a place to a real folder. It accepts:
  - a standard folder;
  - a folder the user added;
  - "that folder" (the folder an earlier step used);
  - a folder of that name found inside these (shallow search);
  - otherwise "I couldn't find a folder called …". It never invents one.
- **File tools**, each checked on disk:
  - `create_folder`;
  - `create_file`: plain-text formats, content read back, and asks before replacing a different existing file;
  - `copy_files`: by type or keywords, each copy size-checked, originals untouched;
  - existing tools: find, read/summarize, organize (move, with approval), copy/move/rename, delete to the Recycle Bin.
- **Apps**: any discovered app, browsers included. Restricted tools (shells, installers, admin tools) are still never launched. A named app is used directly; a missing named app is reported.
- **Messaging (generic, any chat app)**: the plan carries `message {recipient, original, language, text}`, where `text` is the final, translated message. The agent goal is built from these fields, not from per-app code:
  1. Search for the contact.
  2. Use `ask_user` when more than one chat matches.
  3. Ask the user to sign in if a QR or link screen appears.
  4. Type exactly the prepared text.
  5. Send it.
- **Send rules** (`policy.enter_sends`, `agent.authorized_send_check`):
  - Enter in a chat message box counts as a send (an email body is excluded by its Subject field).
  - A send the user's own request asked for is approved without a card only when the message box holds exactly the requested text and the open conversation shows the recipient.
  - If a second conversation matches the recipient, the send is **not** pre-approved: the user gets a card listing the matches.
  - "Draft only" requests never send.
- **Verification**:
  - `message_sent:<text>` passes only after a send, when the text is visible in the conversation (outside the message box) and no longer in the box.
  - `chat_with:<name>` checks the conversation is shown.
  - `file_saved` checks the content on disk; text typed into dialog boxes no longer counts as document content.
- **Chrome in Desktop mode**: operated through Windows UI Automation (address bar, links, page text). When Chrome is already open with the user's pages, the agent is told to open a new tab first, and in the live test it did (ctrl+t).
- **Recovery**:
  - an app that is already running is activated;
  - Save dialogs are recognised by their title even when the model didn't say "save";
  - file-name boxes are filled the way the dialog accepts them, and the name is read back;
  - "Confirm Save As → Yes" now needs approval (it replaces a file);
  - Save As itself (ctrl+shift+s) no longer asks, because the chosen file is checked anyway;
  - the app permission question is asked once per task, not once per step;
  - existing loop guards, step budget, model-failure limits and emergency stop still apply.

## 3. Changed files

- `backend/app/services/desktop/files.py`: OS standard folders, drives, standard-folder grants in the policy.
- `backend/app/services/desktop/settings_store.py`, `backend/app/models/desktop.py`, `backend/app/core/database.py` (additive migration), `backend/app/api/routes/desktop.py`: `standard_folders` setting and listing.
- `backend/app/services/desktop_mode.py`:
  - multilingual intent prompt; `message` and `location`/`path`/`content` parameters;
  - location resolution; `create_folder`, `create_file`, `copy_files`;
  - messaging and browser goals; browsers allowed;
  - "do it in the named application" plan correction; save target from the plan's path.
- `backend/app/services/desktop/agent.py`: authorized sends, ambiguity check, `message_sent`/`chat_with` verification, "don't touch the user's open content" rule, Save-dialog rule, `ask_user` answer narrows the recipient.
- `backend/app/services/desktop/policy.py`: Enter-sends rule, Save-dialog write check, overwrite confirmation, Save As no longer confirmed.
- `backend/app/services/desktop/executor.py`: Save dialog detection, file-name box entry, new document in a reused tabbed editor, typed-content tracking.
- `backend/app/services/execution_mode.py`: Desktop mode no longer redirects web requests (the Browser-mode checks are unchanged).
- `frontend/src/features/settings/DesktopSettings.jsx`, `frontend/src/lib/api.js`: "Use my standard folders" toggle and the list of found folders.
- Tests: new `backend/tests/test_desktop_pc_agent.py` (13 tests); `backend/tests/test_execution_modes.py` (two tests updated for the new web-request behaviour).

## 4. Test results

**Automated tests:**
- Full backend suite: 411 passed, 17 skipped. Two tests failed in that run because they now saw the user's real standard folders and installed apps; both were fixed to use only their own temp folders. The affected files then passed: 61 in modes + PC agent, and 88 in components, security and engine (one failure in a first re-run did not repeat).
- Frontend: vitest 32 passed, and the vite build passes.

**Live runs on this PC** (real AI planner on the configured Gemini key, real apps, real disk):

| Spec test | Request | Result |
|---|---|---|
| 1 Folder | "Create a folder named DirectActTest on my Desktop." | ✅ completed, verified. Created in `OneDrive\Desktop` (the OS's Desktop). No questions. |
| 2 File | "Inside the DirectActTest folder, create a text file called hello.txt containing Hello Direct Act." | ✅ completed, verified. The content was read back. |
| 3 App discovery | "Open Calculator and calculate 25 times 4" | ✅ completed, verified (display shows 100). The only question was the first-use app permission. |
| 4 Chrome | "Open Chrome and search for artificial intelligence." | ✅ completed, verified. It reused the open Chrome, opened a **new tab** (ctrl+t), typed into the address bar, and the results page showed. |
| 5/6 WhatsApp | — | ⏳ Not sent yet: waiting for the user to confirm a test recipient. WhatsApp Desktop is signed in, and its search box, chat list (DataItems) and buttons are readable through accessibility (checked read-only). |
| 7 Multi-step | "Create a folder called College Project, open a text editor, create a project notes file and save it inside that folder." | ✅ completed, verified on the final run (Notepad new tab, Save dialog, file on disk with the typed content). Earlier runs exposed the Save-dialog, overwrite and new-tab bugs fixed above. |
| Example 3 | "Open Chrome, search for the latest AI news and open the first relevant result." | ✅ completed, verified: a new tab, a search, then the first result (TechCrunch AI) opened and the page title checked. |
| Example 4 | "Open Excel, create a monthly expense sheet and save it in my Documents folder." | ❌ not completed. Excel opened and the headings were typed, but the planner model went round in circles on Excel's Save screen. Two causes were fixed (the untitled Save pane wasn't recognised as a file dialog, and the file-name box was refused there), but a full run still did not finish. Nothing was saved, and the Excel processes the test started were closed. |
| 8 Recovery | "Open Spotify and play the first song." | ✅ blocked honestly: "I couldn't find Spotify on this PC, so nothing was done …". No other app was offered. |
| Example 5 | "Find all PDF files in my Downloads folder and put copies into a new folder called PDF Backup." | ✅ completed, verified: 361 PDFs copied to `Downloads\PDF Backup`, each size-checked. |

## 5. Remaining limitations

- The Excel "create a sheet and save it" flow is not reliable with the current planner model (see Example 4). The benchmark's scripted Excel tasks pass, so the engine can do it; the free-tier model's planning is the weak point. A stronger model (the Claude provider is supported via `LLM_PROVIDER=anthropic`) is the next thing to try.

- The live WhatsApp send (tests 5/6) is not done yet; it needs the user's confirmation of the recipient.
- The planner model (Gemini flash-lite) sometimes picks a shortcut, for example writing the file directly when the user asked to open an editor. A backend correction now forces the application route when the user asked for an app, but plan quality still depends on the model.
- A chat counts as "shown" if the recipient's name appears outside the message box. The ambiguity check is what protects against the wrong chat. A group whose last message mentions the same name counts as a match, so the user is asked (safe, but an extra question).
- There is no OCR or screenshot-vision fallback. Apps that expose nothing to accessibility are handed to the user. Coordinates are never used.
- Drive roots and external drives can be searched only after the user adds a folder on them. Whole-drive authorization is still refused by design.
- Downloads and uploads in Chrome through Desktop mode were not tested live.
- macOS and Linux adapters are not implemented; Windows only.
