"""
Generic desktop action executor
===============================
Turns one validated, policy-approved desktop action into accessibility calls on the platform adapter,
with the reliability rules the agent relies on:

  * semantic targeting — refs from the last snapshot, or a selector resolved by role + accessible name +
    automation id + nearby label (with alternative spellings: "Attach file…", "&Send", partial words)
  * stale-element detection — a ref whose element is gone is re-located semantically once, never guessed
  * focus verification — keyboard input only goes to the verified foreground window
  * bounded waits and retries — every wait has a deadline; transient failures are retried once
  * cancellation — the emergency stop / task cancel is checked between every sub-step

Reusable interactions (not tied to any application):
  attach_file            attachment control → standard file dialog → choose file → wait → verify the
                         file name is shown in the window (a closed dialog is NOT proof)
  select_file_in_dialog  fill the file-name box of an open Open/Save dialog and confirm it
  fill_form              label → field matching, value set, then read back
  interact_with_dialog   press a named button in the topmost dialog
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from app.services.desktop.base import (
    AppInfo, DesktopAdapter, DesktopError, DesktopErrorKind, UIElement, UISnapshot, WindowInfo, norm,
)
from app.services.desktop.files import human_size

logger = logging.getLogger(__name__)

_ATTACH_NAME = re.compile(r"\b(attach(ment)?s?|attach file|add (a )?file|insert file|add attachment|paperclip|"
                          r"browse|upload|choose file|select file)\b", re.I)
_DIALOG_OK = re.compile(r"^(open|ok|select|choose|attach|insert|upload|save|add)$", re.I)
_FILE_NAME_LABEL = re.compile(r"file\s*name|filename", re.I)
_DIALOG_ERROR = re.compile(r"(not found|cannot find|can't find|does not exist|access (is )?denied|invalid|"
                           r"check the file name|already exists|replace it)", re.I)
_KEYMAP = {"enter": "{ENTER}", "tab": "{TAB}", "escape": "{ESC}", "esc": "{ESC}", "space": "{SPACE}",
           "backspace": "{BACKSPACE}", "delete": "{DELETE}", "up": "{UP}", "down": "{DOWN}", "left": "{LEFT}",
           "right": "{RIGHT}", "home": "{HOME}", "end": "{END}", "pageup": "{PGUP}", "pagedown": "{PGDN}",
           "f2": "{F2}", "f3": "{F3}", "f5": "{F5}", "f6": "{F6}", "f10": "{F10}", "f12": "{F12}"}
_MOD = {"ctrl": "^", "alt": "%", "shift": "+"}
_EXT_CAPS = {".txt": ("text_editing",), ".md": ("text_editing",), ".csv": ("spreadsheets", "text_editing"),
             ".docx": ("documents",), ".doc": ("documents",), ".rtf": ("documents",), ".xlsx": ("spreadsheets",),
             ".xls": ("spreadsheets",), ".pdf": ("pdf_viewer",), ".pptx": ("presentations",)}
_NEW_DOC = re.compile(r"^(untitled|new (text )?document|document\s?\d+|book\s?\d+|presentation\s?\d+|"
                      r"new message|\*untitled)\b", re.I)


@dataclass
class ExecResult:
    detail: str
    text: str = ""
    verified: Optional[bool] = None
    window: Optional[WindowInfo] = None          # window that should be the agent's focus afterwards
    artifact: Optional[dict] = None              # e.g. {"kind": "attachment", "name", "size", "verified"}
    screenshot: Optional[bytes] = None


@dataclass
class DesktopRunState:
    """What the executor needs to know about the running task."""
    window: Optional[WindowInfo] = None
    cancelled: Callable[[], bool] = lambda: False
    launched_pids: set = field(default_factory=set)
    attachments: list = field(default_factory=list)     # verified attachment dicts
    opened_files: list = field(default_factory=list)
    # The document this task works on. Text is only ever entered into a window whose title starts with it
    # (a new document the task created, or the file it opened) — never into another document of the user.
    document: Optional[str] = None
    folder: Optional[str] = None                       # folder the task opened in a file manager
    reused_window: bool = False                        # the app was already open: its windows are the user's
    typed: list = field(default_factory=list)          # text entered into the task document (content check)
    started_at: float = field(default_factory=time.time)


class DesktopExecutor:
    def __init__(self, adapter: DesktopAdapter, registry=None) -> None:
        self.adapter = adapter
        self.registry = registry

    # ── observation ──────────────────────────────────────────────────────────
    async def surface(self, state: DesktopRunState, max_elements: int = 350) -> tuple[UISnapshot, Optional[UISnapshot]]:
        """(active surface, parent): the topmost open dialog/owned window, else the task window itself."""
        if state.window is None:
            raise DesktopError(DesktopErrorKind.WINDOW_NOT_FOUND, "No application window is selected yet.")
        try:
            snap = await self.adapter.snapshot(state.window.handle, max_elements)
        except DesktopError as exc:
            if exc.kind != DesktopErrorKind.WINDOW_NOT_FOUND:
                raise
            # The window closed (e.g. compose window after Send): fall back to its owner if still open.
            if state.window.owner_handle:
                owner = await self._window_by_handle(state.window.owner_handle)
                if owner is not None:
                    state.window = owner
                    snap = await self.adapter.snapshot(owner.handle, max_elements)
                else:
                    raise
            else:
                # Some applications re-create their main window while starting (the document moves to a new
                # top-level window). Follow it only when the new window shows this task's own document.
                again = None
                if state.document and not state.reused_window:
                    await asyncio.sleep(0.8)
                    for w in await self.adapter.list_windows(include_owned=False):
                        if w.handle != state.window.handle and title_is_document(w.title, state.document) and \
                                (w.process_name or "").lower() == (state.window.process_name or "").lower():
                            again = w
                            break
                if again is None:
                    raise
                state.window = again
                snap = await self.adapter.snapshot(again.handle, max_elements)
        parent = None
        depth = 0
        if not [d for d in snap.dialogs if d.class_name == "#32770" or (d.title or "").strip()]:
            # Some applications show full-window panes (e.g. Office's Save/Open backstage) as a separate top-level
            # window of the same process. When such a window is in front, it is the surface to act on.
            try:
                fg = await self.adapter.foreground_window()
            except Exception:
                fg = None
            if fg is not None and fg.handle != state.window.handle and fg.process_id == state.window.process_id \
                    and not (fg.title or "").strip():
                try:
                    over = await self.adapter.snapshot(fg.handle, max_elements)
                    if len(over.elements) > 3:
                        parent, snap = snap, over
                        depth = 1
                except DesktopError:
                    pass
        while snap.dialogs and depth < 3:
            # A real dialog (modal #32770 / titled window) wins over transient popups such as tooltips and
            # teaching tips, which are empty, untitled owned windows.
            real = [d for d in snap.dialogs if d.class_name == "#32770" or (d.title or "").strip()]
            if not real:
                break
            top = real[-1]
            try:
                child = await self.adapter.snapshot(top.handle, max_elements)
            except DesktopError:
                break
            parent, snap = snap, child
            depth += 1
        return snap, parent

    async def _window_by_handle(self, handle: int) -> Optional[WindowInfo]:
        for w in await self.adapter.list_windows():
            if w.handle == handle:
                return w
        return None

    # ── dispatch ─────────────────────────────────────────────────────────────
    async def execute(self, action: Any, state: DesktopRunState, snap: Optional[UISnapshot],
                      app: Optional[AppInfo] = None) -> ExecResult:
        self._check_cancel(state)
        kind = action.action
        handler = getattr(self, f"_do_{kind}", None)
        if handler is None:
            raise DesktopError(DesktopErrorKind.NOT_SUPPORTED, f"Action {kind} is not supported.")
        try:
            return await handler(action, state, snap, app)
        except DesktopError as exc:
            if exc.kind in (DesktopErrorKind.STALE_ELEMENT, DesktopErrorKind.TIMEOUT) and kind in (
                    "click_element", "set_value", "type_text", "select_item", "toggle", "expand"):
                # One retry against a fresh view of the window (the UI changed under us).
                self._check_cancel(state)
                fresh, _ = await self.surface(state)
                return await handler(action, state, fresh, app)
            raise

    def _check_cancel(self, state: DesktopRunState) -> None:
        if state.cancelled():
            raise DesktopError(DesktopErrorKind.CANCELLED, "The task was stopped.")

    # ── target resolution ────────────────────────────────────────────────────
    async def resolve(self, action_or_target: Any, state: DesktopRunState, snap: Optional[UISnapshot],
                      roles: Optional[set] = None) -> tuple[UISnapshot, UIElement]:
        ref = getattr(action_or_target, "ref", None)
        target = getattr(action_or_target, "target", None)
        if snap is None:
            snap, _ = await self.surface(state)
        if ref:
            el = snap.element(ref)
            if el is not None and await self.adapter.element_alive(snap, ref):
                return snap, el
            # Stale: re-locate by semantic identity in a fresh snapshot.
            fresh, _ = await self.surface(state)
            if el is not None:
                same = [e for e in fresh.elements if e.identity() == el.identity()]
                if len(same) == 1:
                    return fresh, same[0]
            raise DesktopError(DesktopErrorKind.STALE_ELEMENT,
                               f"Element {ref} is no longer in the window (the window changed). Re-inspect it.")
        if target is None:
            raise DesktopError(DesktopErrorKind.ELEMENT_NOT_FOUND, "No target was given.")
        el = find_element(snap, target.name, target.role or None, target.automation_id, roles)
        if el is None:
            fresh, _ = await self.surface(state)
            el = find_element(fresh, target.name, target.role or None, target.automation_id, roles)
            snap = fresh
        if el is None:
            raise DesktopError(DesktopErrorKind.ELEMENT_NOT_FOUND,
                               f"No control matching {target.describe()} is visible in \"{snap.window.title}\".")
        return snap, el

    # ── basic actions ────────────────────────────────────────────────────────
    async def _do_list_windows(self, action, state, snap, app) -> ExecResult:
        wins = await self.adapter.list_windows()
        lines = [f"{w.label()} handle={w.handle}{' (dialog)' if w.is_dialog else ''}" for w in wins if w.title][:40]
        return ExecResult(f"{len(wins)} windows", text="\n".join(lines))

    async def _do_discover_apps(self, action, state, snap, app) -> ExecResult:
        if self.registry is None:
            return ExecResult("no registry", text="")
        apps = await self.registry.find(capability=action.capability) if action.capability else \
            (await self.registry.discover()).apps
        apps = [a for a in apps if "restricted" not in a.capabilities][:30]
        return ExecResult(f"{len(apps)} applications", text="\n".join(
            f"{a.app_id}: {a.name} [{', '.join(a.capabilities[:6])}]{' running' if a.running else ''}" for a in apps))

    async def _do_inspect_window(self, action, state, snap, app) -> ExecResult:
        s, _ = await self.surface(state)
        return ExecResult(f"inspected \"{s.window.title}\" ({len(s.elements)} elements, "
                          f"accessibility {s.accessibility_quality()})")

    async def _do_focus_window(self, action, state, snap, app) -> ExecResult:
        wins = await self.adapter.list_windows()
        target = None
        if action.handle:
            target = next((w for w in wins if w.handle == action.handle), None)
        if target is None and action.title:
            want = norm(action.title)
            exact = [w for w in wins if norm(w.title) == want]
            part = [w for w in wins if want and want in norm(w.title)]
            target = (exact or part or [None])[0]
        if target is None:
            raise DesktopError(DesktopErrorKind.WINDOW_NOT_FOUND, f"No open window matches \"{action.title or action.handle}\".")
        focused = await self.adapter.focus_window(target.handle)
        state.window = target
        return ExecResult(f"switched to {target.label()}" + ("" if focused else " (Windows kept another window in front)"),
                          window=target)

    async def _do_click_element(self, action, state, snap, app) -> ExecResult:
        snap, el = await self.resolve(action, state, snap)
        before = await self._handles()
        detail = await self._activate(snap, el)
        new = await self._new_window_after(before, state, timeout=self.open_wait(el))
        if new is not None:
            state.window = new if not new.is_dialog or new.owner_handle is None else state.window
            return ExecResult(f"{detail}; a new window opened: {new.label()}", window=new)
        return ExecResult(detail)

    async def _activate(self, snap: UISnapshot, el: UIElement) -> str:
        """Activate a control through accessibility. Web content inside desktop apps often reports a default
        action that does nothing: if the window did not change, click the element itself at its CURRENT
        accessibility bounds (never a stored coordinate)."""
        detail = await self.adapter.invoke(snap, el.ref)
        if detail == "default action" and hasattr(self.adapter, "click_element_center"):
            await asyncio.sleep(0.6)
            try:
                after = await self.adapter.snapshot(snap.window.handle, 400)
                unchanged = after.progress_key == snap.progress_key
            except DesktopError:
                unchanged = False
            if unchanged:
                detail = await self.adapter.click_element_center(snap, el.ref)
        return detail

    async def _do_set_value(self, action, state, snap, app) -> ExecResult:
        return await self._type(action, state, snap, append=False)

    async def _do_type_text(self, action, state, snap, app) -> ExecResult:
        return await self._type(action, state, snap, append=action.append)

    async def _type(self, action, state, snap, append: bool) -> ExecResult:
        snap, el = await self.resolve(action, state, snap, roles={"Edit", "ComboBox", "Document", "Custom", "Pane",
                                                                  "DataItem"})
        text = action.text
        file_name_box_ = bool(_FILE_NAME_LABEL.search(el.display_name or "")) and el.role in ("Edit", "ComboBox")
        if not file_name_box_:
            await self.check_document(state, snap)
        if file_name_box_:
            # The file-name box of an Open/Save dialog: enter the name the way the dialog accepts it (some dialogs
            # keep their own suggestion when only the Value pattern is set), then read it back. Confirming stays a
            # separate step.
            await self.adapter.set_value(snap, el.ref, text)
            if await self.adapter.focus_window(snap.window.handle):
                await self.adapter.focus_element(snap, el.ref)
                await self.adapter.send_keys(snap.window.handle, "^a" + _escape_keys(text))
            got = await self.adapter.get_value(snap, el.ref)
            if got is not None and norm(got.strip('"')) != norm(text.strip('"')):
                raise DesktopError(DesktopErrorKind.VERIFICATION_FAILED, "The file name box did not accept the name.")
            return ExecResult(f"entered the file name {text}", verified=True)
        if not (snap.window.is_dialog or _FILE_NAME_LABEL.search(el.display_name or "")):
            state.typed.append(text)    # content of the task document (not a dialog's file name or search box)
        if el.role == "DataItem":
            # A grid cell: its Value pattern reports a new value without committing it to the workbook, so enter
            # it like a user does — make it the current cell, type into the verified foreground window, Enter —
            # then read the committed value back from a fresh view.
            key = el.automation_id or el.name
            nav = ""
            for attempt in range(3):
                try:
                    await self.adapter.select_element(snap, el.ref)
                    break
                except DesktopError:
                    # Grid cells are virtual: after an edit the application may replace them. Re-read the grid
                    # and select the same cell again (by its name, e.g. "B4").
                    if attempt == 2:
                        if el.grid_pos is None:
                            raise
                        # Last resort, still semantic: move from the grid's first cell by the cell's Grid-pattern
                        # row/column with the arrow keys (no screen coordinates).
                        r, c = el.grid_pos
                        nav = "^{HOME}" + "{DOWN}" * int(r) + "{RIGHT}" * int(c)
                        break
                    await asyncio.sleep(0.4)
                    snap, _ = await self.surface(state)
                    again = [e for e in snap.elements if e.role == "DataItem" and (e.automation_id or e.name) == key]
                    if not again:
                        raise DesktopError(DesktopErrorKind.STALE_ELEMENT,
                                           f"Cell {el.name} is no longer shown; nothing was typed.") from None
                    el = again[0]
            if not await self.adapter.focus_window(state.window.handle):
                raise DesktopError(DesktopErrorKind.FOCUS_LOST, f"Could not bring \"{state.window.title}\" to "
                                                                "the front; nothing was typed.")
            await self.adapter.send_keys(state.window.handle, nav + _escape_keys(text.replace("\n", " ")) + "{ENTER}")
            fresh, _ = await self.surface(state)
            same = [e for e in fresh.elements if e.role == "DataItem" and (e.automation_id or e.name) ==
                    (el.automation_id or el.name)]
            got = same[0].value if same else None
            if got is not None and norm(got) != norm(text):
                raise DesktopError(DesktopErrorKind.VERIFICATION_FAILED,
                                   f"Cell {el.name} shows \"{(got or '')[:60]}\" after typing.")
            return ExecResult(f"entered \"{text[:40]}\" in cell {el.name}" + (" (read back OK)" if got is not None
                                                                              else ""), verified=got is not None)
        if "value" in el.patterns and not el.read_only:
            value = text
            if append:
                current = await self.adapter.get_value(snap, el.ref) or ""
                value = current + text
            await self.adapter.set_value(snap, el.ref, value)
            got = await self.adapter.get_value(snap, el.ref)
            if got is None or norm(got) == norm(value):
                await self._follow_new_document(state)
                return ExecResult(f"typed into \"{el.display_name or el.role}\" (read back OK)", verified=True)
            # Rich text boxes (web content) can ignore the Value pattern: type it with the keyboard instead and
            # read it back the same way.
            logger.info("Value pattern not applied to %s; typing with the keyboard", el.role)
        # Keyboard fallback: only into the verified foreground window, focus on the element first.
        if not await self.adapter.focus_window(state.window.handle):
            raise DesktopError(DesktopErrorKind.FOCUS_LOST, f"Could not bring \"{state.window.title}\" to the front; "
                                                            "nothing was typed.")
        await self.adapter.focus_element(snap, el.ref)
        await self.adapter.send_keys(state.window.handle, ("" if append else "^a{BACKSPACE}") + _escape_keys(text))
        await self._follow_new_document(state)
        if "value" in el.patterns and not append:
            await asyncio.sleep(0.3)
            got = await self.adapter.get_value(snap, el.ref)
            if got is not None and norm(got) != norm(text):
                raise DesktopError(DesktopErrorKind.VERIFICATION_FAILED,
                                   f"After typing, \"{el.display_name}\" shows \"{(got or '')[:80]}\" instead.")
            return ExecResult(f"typed into \"{el.display_name or el.role}\" with the keyboard (read back OK)",
                              verified=got is not None)
        return ExecResult(f"typed into \"{el.display_name or el.role}\" with the keyboard", verified=None)

    async def _do_fill_form(self, action, state, snap, app) -> ExecResult:
        if snap is None:
            snap, _ = await self.surface(state)
        await self.check_document(state, snap)
        done = []
        for f in action.fields:
            self._check_cancel(state)
            el = snap.element(f.ref) if f.ref else find_field(snap, f.label or "")
            if el is None:
                raise DesktopError(DesktopErrorKind.ELEMENT_NOT_FOUND,
                                   f"No field labelled \"{f.label or f.ref}\" in \"{snap.window.title}\".")
            if "value" not in el.patterns or el.read_only:
                raise DesktopError(DesktopErrorKind.NOT_SUPPORTED, f"\"{el.display_name}\" does not accept text through "
                                                                   "accessibility; use type_text on it.")
            await self.adapter.set_value(snap, el.ref, f.value)
            got = await self.adapter.get_value(snap, el.ref)
            if got is not None and norm(got) != norm(f.value):
                raise DesktopError(DesktopErrorKind.VERIFICATION_FAILED,
                                   f"\"{el.display_name}\" shows \"{(got or '')[:60]}\" after filling.")
            done.append(el.display_name or el.ref)
        return ExecResult(f"filled {', '.join(done)} (read back OK)", verified=True)

    async def _do_press_key(self, action, state, snap, app) -> ExecResult:
        await self.adapter.focus_window(state.window.handle)
        if snap is not None and snap.focused_ref and snap.window.handle == state.window.handle:
            try:   # the key goes to the control that had focus when the action was decided (and approved)
                await self.adapter.focus_element(snap, snap.focused_ref)
            except DesktopError:
                pass
        await self.adapter.send_keys(state.window.handle, _KEYMAP[action.key])
        return ExecResult(f"pressed {action.key}")

    async def _do_keyboard_shortcut(self, action, state, snap, app) -> ExecResult:
        parts = action.keys.split("+")
        seq = "".join(_MOD[p] for p in parts[:-1]) + (_KEYMAP.get(parts[-1]) or parts[-1])
        await self.adapter.focus_window(state.window.handle)
        await self.adapter.send_keys(state.window.handle, seq)
        return ExecResult(f"pressed {action.keys}")

    async def _do_scroll(self, action, state, snap, app) -> ExecResult:
        if snap is None:
            snap, _ = await self.surface(state)
        return ExecResult(await self.adapter.scroll(snap, action.ref, action.direction))

    async def _do_select_item(self, action, state, snap, app) -> ExecResult:
        snap, el = await self.resolve(action, state, snap)
        return ExecResult(await self.adapter.select(snap, el.ref, action.item))

    async def _do_toggle(self, action, state, snap, app) -> ExecResult:
        snap, el = await self.resolve(action, state, snap)
        return ExecResult(f"\"{el.display_name}\" is {await self.adapter.toggle(snap, el.ref, action.checked)}",
                          verified=True)

    async def _do_expand(self, action, state, snap, app) -> ExecResult:
        snap, el = await self.resolve(action, state, snap)
        return ExecResult(await self.adapter.expand(snap, el.ref, action.expand))

    async def _do_read_text(self, action, state, snap, app) -> ExecResult:
        if snap is None:
            snap, _ = await self.surface(state)
        if action.ref:
            el = snap.element(action.ref)
            if el is None:
                raise DesktopError(DesktopErrorKind.STALE_ELEMENT, f"Element {action.ref} is not in the window.")
            val = "" if el.is_password else (await self.adapter.get_value(snap, el.ref) or el.name)
            return ExecResult(f"read \"{el.display_name or el.role}\"", text=(val or "")[:6000])
        parts = []
        if state.folder and title_is_document(snap.window.title, os.path.basename(state.folder.rstrip("\\/"))):
            # A file manager hides extensions and details: list the folder from disk (it is authorized — the task
            # opened it) so names are exact.
            try:
                names = sorted(os.listdir(state.folder), key=str.lower)[:80]
                parts.append("Folder contents (" + state.folder + "): " + ", ".join(
                    n + ("\\" if os.path.isdir(os.path.join(state.folder, n)) else "") for n in names))
            except OSError:
                pass
        for e in snap.elements:
            if e.role in ("Document", "Edit") and "text" in e.patterns and not e.is_password:
                body = await self.adapter.document_text(snap, e.ref)
                if body and body.strip() and body.strip() not in (e.value or ""):
                    parts.append(f"{e.display_name or e.role} text: " + " ".join(body.split())[:5000])
        parts.append(snap.all_text())
        return ExecResult(f"read the window \"{snap.window.title}\"", text="\n".join(parts)[:8000])

    async def _do_wait_for(self, action, state, snap, app) -> ExecResult:
        deadline = time.monotonic() + action.seconds
        while True:
            self._check_cancel(state)
            s, _ = await self.surface(state)
            present = False
            if action.text:
                present = s.contains_text(action.text)
            elif action.target is not None:
                present = find_element(s, action.target.name, action.target.role, action.target.automation_id) is not None
            if present != action.gone:
                return ExecResult(f"{'gone' if action.gone else 'appeared'}: {action.text or action.target.describe()}",
                                  verified=True)
            if time.monotonic() >= deadline:
                raise DesktopError(DesktopErrorKind.TIMEOUT, f"Waited {action.seconds:.0f} s; "
                                   f"\"{action.text or action.target.describe()}\" did not "
                                   f"{'disappear' if action.gone else 'appear'}.")
            await asyncio.sleep(0.4)

    async def _do_verify_state(self, action, state, snap, app) -> ExecResult:
        s, parent = await self.surface(state)
        missing = [t for t in action.expect_text if not (s.contains_text(t) or (parent and parent.contains_text(t)))]
        present = [t for t in action.expect_absent if s.contains_text(t)]
        ok = not missing and not present
        detail = "verified" if ok else ("missing: " + ", ".join(missing) if missing else "") + \
            ("; still shown: " + ", ".join(present) if present else "")
        return ExecResult(detail, verified=ok)

    async def _do_capture_screenshot(self, action, state, snap, app) -> ExecResult:
        data = await self.adapter.capture_window(state.window.handle) if state.window else None
        return ExecResult("captured the window image" if data else "could not capture the window", screenshot=data)

    async def _do_launch_app(self, action, state, snap, app) -> ExecResult:
        if app is None:
            raise DesktopError(DesktopErrorKind.APP_LAUNCH_FAILED, f"Unknown application {action.app_id}.")
        return await self.launch_or_focus(app, state)

    async def _do_open_file(self, action, state, snap, app) -> ExecResult:
        """Open a file in the task's application. Desktop mode never hands a file to the default handler: on
        many PCs that is a browser, and Desktop mode must never open one."""
        path = os.path.realpath(action.path)
        if not os.path.exists(path):
            raise DesktopError(DesktopErrorKind.ELEMENT_NOT_FOUND, f"The file {os.path.basename(path)} does not exist.")
        if app is None:
            raise DesktopError(DesktopErrorKind.NOT_SUPPORTED, "No application is selected to open the file.")
        ext = os.path.splitext(path)[1].lower()
        can = os.path.isdir(path) and "file_manager" in app.capabilities or f"open:{ext}" in app.capabilities \
            or any(c in app.capabilities for c in _EXT_CAPS.get(ext, ()))
        if not can:
            raise DesktopError(DesktopErrorKind.NOT_SUPPORTED,
                               f"{app.name} is not known to open {ext or 'this'} files. Use its Open dialog "
                               "(ctrl+o) and select_file_in_dialog, or tell the user.")
        return await self.open_in_app(app, path, state)

    # ── generic file dialog + attachment interactions ────────────────────────
    async def _do_select_file_in_dialog(self, action, state, snap, app) -> ExecResult:
        dialog = await self.find_file_dialog(state, timeout=3)
        if dialog is None:
            raise DesktopError(DesktopErrorKind.WINDOW_NOT_FOUND, "No Open/Save file dialog is open.")
        purpose = getattr(action, "purpose", "open")
        if purpose != "save" and re.search(r"\bsave\b", dialog.title or "", re.I):
            purpose = "save"          # the dialog itself is a Save dialog, whatever the planner said
        name = await self.fill_file_dialog(dialog, action.path, state, purpose)
        if purpose == "save":
            # The document now has this name: it is still the task's own document.
            state.document = os.path.splitext(os.path.basename(action.path))[0]
            if os.path.exists(action.path):
                return ExecResult(f"saved as {name} in \"{dialog.title}\" (file exists on disk)", verified=True)
        elif state.document is None:
            state.document = os.path.splitext(os.path.basename(action.path))[0]
        return ExecResult(f"chose {name} in \"{dialog.title}\"")

    async def _do_interact_with_dialog(self, action, state, snap, app) -> ExecResult:
        s, _ = await self.surface(state)
        btn = find_element(s, action.button, "Button") or find_element(s, action.button)
        if btn is None:
            raise DesktopError(DesktopErrorKind.ELEMENT_NOT_FOUND, f"The dialog \"{s.window.title}\" has no "
                                                                   f"\"{action.button}\" button.")
        return ExecResult(await self.adapter.invoke(s, btn.ref) + f" (\"{btn.display_name}\" in \"{s.window.title}\")")

    async def _do_attach_file(self, action, state, snap, app) -> ExecResult:
        path = os.path.realpath(action.path)
        if not os.path.isfile(path):
            raise DesktopError(DesktopErrorKind.ELEMENT_NOT_FOUND, f"The file {os.path.basename(path)} does not exist.")
        work = state.window
        s, _ = await self.surface(state)
        if action.ref or action.target is not None:
            s, ctrl = await self.resolve(action, state, s)
        else:
            ctrl = find_attach_control(s)
        if ctrl is None:
            raise DesktopError(DesktopErrorKind.ELEMENT_NOT_FOUND,
                               "No attachment control (Attach / Insert file / Add file / Browse) is visible in "
                               f"\"{s.window.title}\". It may be inside a menu such as Insert or a '+' button.")
        await self._activate(s, ctrl)
        dialog = await self.find_file_dialog(state, timeout=10)
        if dialog is None:
            raise DesktopError(DesktopErrorKind.TIMEOUT, f"\"{ctrl.display_name}\" was pressed but no file dialog "
                                                         "opened within 10 seconds.")
        await self.fill_file_dialog(dialog, path, state)
        state.window = work
        # Proof: the file name must appear in the application window (dialog closing is not proof).
        name = os.path.basename(path)
        stem = os.path.splitext(name)[0]
        deadline = time.monotonic() + 15
        seen = False
        while time.monotonic() < deadline:
            self._check_cancel(state)
            s2, _ = await self.surface(state)
            if s2.contains_text(name) or s2.contains_text(stem) or await self._documents_show(s2, stem):
                seen = True
                break
            await asyncio.sleep(0.5)
        size = os.path.getsize(path)
        art = {"kind": "attachment", "name": name, "path": path, "size": size, "size_label": human_size(size),
               "verified": seen, "window": s2.window.title if seen else (state.window.title if state.window else "")}
        if seen:
            state.attachments = [a for a in state.attachments if a["path"] != path] + [art]
            return ExecResult(f"attached {name} ({human_size(size)}); the window now shows it", verified=True, artifact=art)
        return ExecResult(f"selected {name} in the file dialog, but the application does not show it as attached "
                          "yet", verified=False, artifact=art)

    async def _documents_show(self, snap: UISnapshot, text: str) -> bool:
        """Apps built on web views show their content only as document text, not as named controls."""
        getter = getattr(self.adapter, "document_text", None)
        if getter is None or not text:
            return False
        for e in snap.elements:
            if e.role == "Document":
                try:
                    t = await getter(snap, e.ref)
                except Exception:
                    t = None
                if t and norm(text) in norm(t):
                    return True
        return False

    async def find_file_dialog(self, state: DesktopRunState, timeout: float) -> Optional[WindowInfo]:
        """A standard Open/Save dialog (or any dialog with a file-name box) belonging to the task's app — the app's
        own process or one of its child processes (embedded web content opens file pickers from those)."""
        pids = set(state.launched_pids)
        if state.window is not None:
            pids.add(state.window.process_id)
            pids |= _child_pids(state.window.process_id)
        deadline = time.monotonic() + timeout
        while True:
            self._check_cancel(state)
            for w in reversed(await self.adapter.list_windows()):
                if pids and w.process_id not in pids:
                    continue
                # Standard dialogs, dialogs titled like one, and untitled same-app panes (Office's Save pane)
                if w.class_name == "#32770" or not (w.title or "").strip() or re.search(r"\b(open|attach|insert|choose|select|browse|upload|save)\b",
                                                         w.title or "", re.I):
                    try:
                        s = await self.adapter.snapshot(w.handle, 400)
                    except DesktopError:
                        continue
                    if file_name_box(s) is not None:
                        return w
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(0.4)

    async def fill_file_dialog(self, dialog: WindowInfo, path: str, state: DesktopRunState,
                               purpose: str = "open") -> str:
        # The dialog builds its controls lazily: wait until both the file-name box and the confirm button exist.
        deadline = time.monotonic() + 8
        while True:
            self._check_cancel(state)
            s = await self.adapter.snapshot(dialog.handle, 400)
            box, ok = file_name_box(s), dialog_confirm_button(s)
            if (box is not None and ok is not None) or time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.4)
        if box is None:
            raise DesktopError(DesktopErrorKind.ELEMENT_NOT_FOUND, f"\"{dialog.title}\" has no file-name box.")
        if ok is None:
            logger.info("File dialog without confirm button: %s elements, truncated=%s, buttons=%s", len(s.elements),
                        s.truncated, [(e.role, e.name, e.automation_id) for e in s.elements if "Button" in e.role][:30])
            raise DesktopError(DesktopErrorKind.ELEMENT_NOT_FOUND, f"\"{dialog.title}\" has no Open/OK button.")
        await self.adapter.set_value(s, box.ref, path)
        if purpose == "save":
            # Some Save dialogs keep their own suggested name unless the box is edited like a user would:
            # re-enter the full path with the keyboard into the verified foreground dialog.
            if await self.adapter.focus_window(dialog.handle):
                await self.adapter.focus_element(s, box.ref)
                await self.adapter.send_keys(dialog.handle, "^a" + _escape_keys(path))
        got = await self.adapter.get_value(s, box.ref)
        if got is not None and os.path.normcase(got.strip('"')) != os.path.normcase(path):
            raise DesktopError(DesktopErrorKind.VERIFICATION_FAILED, "The file dialog did not accept the path.")
        await self.adapter.invoke(s, ok.ref)

        async def closed_ok() -> str:
            if purpose != "save":
                return os.path.basename(path)
            end = time.monotonic() + 6
            while time.monotonic() < end:
                if os.path.exists(path):
                    return os.path.basename(path)
                await asyncio.sleep(0.3)
            raise DesktopError(DesktopErrorKind.VERIFICATION_FAILED,
                               f"The dialog closed but {os.path.basename(path)} is not in the chosen folder: the "
                               "application saved it somewhere else or under another name.")

        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            self._check_cancel(state)
            await asyncio.sleep(0.4)
            if not any(w.handle == dialog.handle for w in await self.adapter.list_windows()):
                return await closed_ok()
            try:
                s2 = await self.adapter.snapshot(dialog.handle, 200)
            except DesktopError:
                return await closed_ok()
            msg = next((d for d in s2.dialogs), None)
            err = [e.name for e in s2.elements if e.role == "Text" and _DIALOG_ERROR.search(e.name or "")]
            if msg is not None or err:
                raise DesktopError(DesktopErrorKind.VERIFICATION_FAILED,
                                   f"The file dialog reported a problem: {(err or [msg.title])[0][:200]}")
        raise DesktopError(DesktopErrorKind.TIMEOUT, "The file dialog did not close after choosing the file.")

    # ── task document: open the task's own file / create a new document, bind to it ──
    def launch_target(self, app: AppInfo) -> Optional[str]:
        """An executable that accepts a file argument. Packaged (Store) apps are started through their app
        execution alias, because their install folder cannot be executed directly."""
        path = app.path or ""
        base = os.path.basename(path)
        if path.lower().endswith(".exe") and os.path.isfile(path) and "\\windowsapps\\" not in path.lower():
            return path
        if "file_manager" in app.capabilities and not path:
            base = "explorer.exe"
        if base:
            for d in (os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "WindowsApps"),
                      os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32"),
                      os.environ.get("SystemRoot", r"C:\Windows")):
                cand = os.path.join(d, base)
                if d and os.path.isfile(cand):
                    return cand
        return None

    async def open_in_app(self, app: AppInfo, path: str, state: DesktopRunState, timeout: float = 30) -> ExecResult:
        """Open ``path`` (a file or, for a file manager, a folder) in ``app`` itself — never through the
        user's default handler, which may be a browser — and make the window showing it the task window."""
        path = os.path.realpath(path)
        is_dir = os.path.isdir(path)
        if not (os.path.isfile(path) or is_dir):
            raise DesktopError(DesktopErrorKind.ELEMENT_NOT_FOUND, f"{os.path.basename(path)} does not exist.")
        exe = self.launch_target(app)
        if exe is None:
            raise DesktopError(DesktopErrorKind.APP_LAUNCH_FAILED, f"{app.name} cannot be started with a file.")
        before = {w.handle for w in await self.adapter.list_windows(include_owned=False)}
        pid = await self.adapter.launch(exe, [path])
        state.launched_pids.add(pid)
        stem = os.path.basename(path.rstrip("\\/")) if is_dir else os.path.splitext(os.path.basename(path))[0]
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self._check_cancel(state)
            await asyncio.sleep(0.5)
            for w in await self.adapter.list_windows(include_owned=False):
                if title_is_document(w.title, stem) and (_window_belongs(w, app) or w.process_id == pid
                                                         or w.handle not in before):
                    state.window = w
                    state.document = stem
                    state.launched_pids.add(w.process_id)
                    if not is_dir:
                        state.opened_files.append(path)
                    else:
                        state.folder = path
                    await self.adapter.focus_window(w.handle)
                    return ExecResult(f"opened {os.path.basename(path)} in {app.name}: {w.label()}", window=w,
                                      verified=True)
        raise DesktopError(DesktopErrorKind.TIMEOUT, f"{app.name} did not show {os.path.basename(path)} within "
                                                     f"{timeout:.0f} seconds.")

    async def new_document(self, app: AppInfo, state: DesktopRunState) -> ExecResult:
        """Make sure the task window shows a NEW, empty document (applications often restore the user's previous
        documents on start). Uses the universal New command, or the start screen's blank-document item."""
        w = state.window
        if w is None:
            raise DesktopError(DesktopErrorKind.WINDOW_NOT_FOUND, "No application window is open.")
        if looks_new_document(w.title) and not state.reused_window:
            # Only a blank document this task's own launch produced; an existing "Book1"/"Untitled" window may
            # hold the user's unsaved work.
            state.document = new_document_stem(w.title)
            return ExecResult(f"a new document is open: {w.label()}", verified=True, window=w)
        before = {x.handle for x in await self.adapter.list_windows(include_owned=False)}
        snap = await self.adapter.snapshot(w.handle, 300)
        blank = next((e for e in snap.elements if re.match(r"^blank (workbook|document|presentation)$",
                                                          e.name or "", re.I) and e.enabled), None)
        if blank is not None:
            await self.adapter.invoke(snap, blank.ref)
        else:
            if not await self.adapter.focus_window(w.handle):
                raise DesktopError(DesktopErrorKind.FOCUS_LOST, f"Could not bring {app.name} to the front to "
                                                                "create a new document.")
            await self.adapter.send_keys(w.handle, "^n")       # opens a new document; never edits the current one
        tabs_before = sum(1 for e in snap.elements if e.role == "TabItem")
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            self._check_cancel(state)
            await asyncio.sleep(0.4)
            more_tabs = False
            if state.reused_window:
                try:
                    s2 = await self.adapter.snapshot(w.handle, 300)
                    editors = [e for e in s2.elements if e.role in ("Document", "Edit") and not e.is_password]
                    # one more tab, or the document now shown is empty (typing there cannot touch the user's work)
                    more_tabs = (bool(tabs_before) and sum(1 for e in s2.elements if e.role == "TabItem") > tabs_before) \
                        or (bool(editors) and all(not (e.value or "").strip() for e in editors))
                except DesktopError:
                    pass
            for x in await self.adapter.list_windows(include_owned=False):
                # A tabbed window whose title already read "Untitled": a NEW tab (one more tab) is the new document.
                same_window_ok = x.handle == w.handle and (not state.reused_window or x.title != w.title or more_tabs)
                if (same_window_ok or x.handle not in before) and _window_belongs(x, app) \
                        and looks_new_document(x.title):
                    state.window = x
                    state.document = new_document_stem(x.title)
                    await self.adapter.focus_window(x.handle)
                    return ExecResult(f"created a new document: {x.label()}", verified=True, window=x)
        raise DesktopError(DesktopErrorKind.VERIFICATION_FAILED, f"{app.name} did not show a new document.")

    async def _follow_new_document(self, state: DesktopRunState) -> None:
        """Some editors name an unsaved document after its first line once text is typed: keep the binding."""
        if not state.document or not looks_new_document(state.document) or state.window is None:
            return
        await asyncio.sleep(0.3)
        w = await self._window_by_handle(state.window.handle)
        if w is not None and w.title and not looks_new_document(w.title):
            state.document = document_stem(w.title)
            state.window = w

    async def check_document(self, state: DesktopRunState, snap: Optional[UISnapshot]) -> None:
        """Refuse text entry unless the task window still shows the task's own document."""
        if not state.document or snap is None:
            return
        if snap.window.is_dialog or snap.window.class_name == "#32770" or snap.window.owner_handle:
            return                                   # a dialog of the app (Save As, Open …), not a document
        title = snap.window.title
        if state.window is not None and snap.window.handle == state.window.handle:
            current = await self._window_by_handle(state.window.handle)
            title = current.title if current is not None else title
        if not title_is_document(title, state.document) and not looks_new_document(title):
            raise DesktopError(DesktopErrorKind.FOCUS_LOST,
                               f"The window now shows \"{title}\", not the task's document \"{state.document}\". "
                               "Nothing was typed. Switch back to the task's document first.")

    # ── application lifecycle ────────────────────────────────────────────────
    async def launch_or_focus(self, app: AppInfo, state: DesktopRunState, prefer_existing: bool = True,
                              extra_args: Optional[list[str]] = None) -> ExecResult:
        wins = await self.adapter.list_windows(include_owned=False)
        if prefer_existing:
            existing = [w for w in wins if _window_belongs(w, app)]
            if existing:
                w = existing[0]
                await self.adapter.focus_window(w.handle)
                state.window = w
                state.reused_window = True
                state.launched_pids.add(w.process_id)
                return ExecResult(f"{app.name} is already open: using {w.label()}", window=w, verified=True)
        before = {w.handle for w in wins}
        if app.source == "directact_practice":
            pid = await self.adapter.launch(app.path, [*app.launch_args, *(extra_args or [])])
        elif app.path and app.path.lower().endswith(".exe") and os.path.isfile(app.path):
            pid = await self.adapter.launch(app.path, [])
        elif app.app_id.startswith("start:"):
            pid = await self.adapter.launch("explorer.exe", ["shell:AppsFolder\\" + app.app_id[len("start:"):]])
        else:
            raise DesktopError(DesktopErrorKind.APP_LAUNCH_FAILED, f"{app.name} has no launchable location.")
        state.launched_pids.add(pid)
        deadline = time.monotonic() + 30
        candidate = None
        while time.monotonic() < deadline:
            self._check_cancel(state)
            await asyncio.sleep(0.5)
            for w in await self.adapter.list_windows(include_owned=False):
                if w.handle in before or not w.title:
                    continue
                if w.process_id == pid or _window_belongs(w, app):
                    state.window = w
                    state.launched_pids.add(w.process_id)
                    await self.adapter.focus_window(w.handle)
                    return ExecResult(f"started {app.name}: {w.label()}", window=w, verified=True)
                candidate = candidate or w
        # A window that appeared meanwhile but belongs to another program is never adopted: acting in it would
        # mean typing into the wrong application.
        if candidate is not None:
            logger.info("Ignored an unrelated new window while starting %s: %s", app.name, candidate.process_name)
        raise DesktopError(DesktopErrorKind.APP_LAUNCH_FAILED, f"{app.name} was started but no window appeared "
                                                               "within 30 seconds.")

    async def _handles(self) -> set:
        """Current window handles: natively when the adapter can (milliseconds), else from the full listing."""
        fast = getattr(self.adapter, "window_handles", None)
        if fast is not None:
            try:
                return {"fast", *(await fast())}
            except Exception:
                pass
        return {w.handle for w in await self.adapter.list_windows()}

    async def _new_window_after(self, before: set, state: DesktopRunState, timeout: float) -> Optional[WindowInfo]:
        """A window of the task's process that appeared after an action. Polls the cheap native handle list and
        reads the full window details only once something new has appeared (no fixed wait for actions that do
        not open windows beyond the short grace period)."""
        pid = state.window.process_id if state.window else None
        deadline = time.monotonic() + timeout
        fast = "fast" in before
        while time.monotonic() < deadline:
            await asyncio.sleep(0.08 if fast else 0.3)
            if fast:
                try:
                    now = await self.adapter.window_handles()
                except Exception:
                    fast = False
                    continue
                if not (now - before):
                    continue
            # something new (or no fast listing): identify it, giving its title a moment to appear
            for _ in range(4):
                for w in await self.adapter.list_windows():
                    if w.handle not in before and w.title and (pid is None or w.process_id == pid):
                        return w
                if not fast:
                    break
                await asyncio.sleep(0.15)
            if fast:
                before = before | now
        return None

    @staticmethod
    def open_wait(el: Optional[UIElement]) -> float:
        """How long to watch for a window an activated control may open. Controls that by UI convention open
        windows (an ellipsis, menus, split buttons, Open/Save/Browse/Settings…) get longer than plain buttons."""
        if el is None:
            return 1.2
        name = (el.display_name or el.name or "").strip().lower()
        if el.role in ("MenuItem", "SplitButton", "Hyperlink") or name.endswith(("...", "…")) or re.search(
                r"\b(open|save|browse|settings|options|preferences|properties|attach|insert|print|new|add|"
                r"edit|sign in|log ?in|more|details|help|about|export|import|share)\b", name):
            return 1.2
        return 0.45


def _child_pids(pid: int) -> set:
    try:
        import psutil
        return {c.pid for c in psutil.Process(pid).children(recursive=True)}
    except Exception:
        return set()


# ── pure helpers (unit-tested) ────────────────────────────────────────────────

def title_is_document(title: str, stem: str) -> bool:
    """Window titles name the document first ("notes.txt - Notepad", "report - Word", "DirectAct Bench")."""
    t, s = norm((title or "").strip().lstrip("*")), norm((stem or "").strip().lstrip("*"))
    if not s or not t.startswith(s):
        return False
    rest = t[len(s):]
    return rest == "" or not rest[0].isalnum()


def document_stem(title: str) -> str:
    """'*DirectAct is a two-mode … - Notepad' → 'DirectAct is a two-mode …' (the part naming the document)."""
    t = (title or "").strip().lstrip("*").strip()
    return re.split(r"\s+-\s+", t)[0].strip() if " - " in t else t


def looks_new_document(title: str) -> bool:
    return bool(_NEW_DOC.match((title or "").strip()))


def new_document_stem(title: str) -> str:
    m = _NEW_DOC.match((title or "").strip())
    return m.group(0) if m else ""


def _variants(name: str) -> list[str]:
    base = (name or "").replace("&", "").strip()
    out = [base, re.sub(r"[.…]+$", "", base).strip(), re.sub(r"\s*\(.*?\)\s*$", "", base).strip()]
    return [norm(v) for v in dict.fromkeys(out) if v]


def find_element(snap: UISnapshot, name: Optional[str], role: Optional[str] = None,
                 automation_id: Optional[str] = None, roles: Optional[set] = None) -> Optional[UIElement]:
    """Semantic lookup: automation id, exact name, label, then alternative spellings and partial words.
    Ambiguity is resolved only by enabled/on-screen state; otherwise None (the caller asks)."""
    cands = [e for e in snap.elements if e.role not in ("TitleBar", "MenuBar")]
    if role:
        r = role.lower()
        cands = [e for e in cands if e.role.lower() == r] or cands
    if roles:
        cands = [e for e in cands if e.role in roles] or cands
    if automation_id:
        hit = [e for e in cands if e.automation_id == automation_id]
        if hit:
            return _pick(hit)
    if not name:
        return None
    want = _variants(name)
    tiers = [
        [e for e in cands if norm(e.name) in want],
        [e for e in cands if not e.name and norm(e.label) in want],
        [e for e in cands if any(norm(v) in want for v in _variants(e.name))],
        [e for e in cands if any(w and w in norm(e.name) for w in want) and len(norm(e.name)) <= 3 * max(map(len, want))],
        [e for e in cands if any(w and norm(e.name) and norm(e.name) in w for w in want)],
    ]
    for tier in tiers:
        if tier:
            return _pick(tier)
    return None


def _pick(items: list[UIElement]) -> Optional[UIElement]:
    if len(items) == 1:
        return items[0]
    actionable = [e for e in items if e.enabled and not e.offscreen and e.patterns]
    if len(actionable) == 1:
        return actionable[0]
    pool = actionable or items
    # Prefer interactive roles over static text with the same name (e.g. Text "To" + Edit "To").
    interactive = [e for e in pool if e.role not in ("Text", "Group", "Pane")]
    if len(interactive) == 1:
        return interactive[0]
    return (interactive or pool)[0] if len({(e.role, norm(e.name)) for e in (interactive or pool)}) == 1 else None


def find_field(snap: UISnapshot, label: str) -> Optional[UIElement]:
    roles = {"Edit", "ComboBox", "Document"}
    el = find_element(snap, label, roles=roles)
    if el is not None and el.role in roles:
        return el
    # Common synonyms for e-mail style forms (generic vocabulary, any application).
    syn = {"to": ["recipient", "recipients", "to:"], "recipient": ["to"], "subject": ["subject:", "title"],
           "body": ["message", "message body", "content", "text"], "message": ["body", "message body", "content"],
           "cc": ["cc:"], "bcc": ["bcc:"]}
    for alt in syn.get(norm(label), []):
        el = find_element(snap, alt, roles=roles)
        if el is not None and el.role in roles:
            return el
    return None


def find_attach_control(snap: UISnapshot) -> Optional[UIElement]:
    cands = [e for e in snap.elements if e.role in ("Button", "MenuItem", "SplitButton", "Hyperlink")
             and e.enabled and _ATTACH_NAME.search(e.display_name or "")]
    if not cands:
        return None
    exact = [e for e in cands if norm(e.display_name) in ("attach file", "attach", "add attachment", "attach files",
                                                         "insert file", "add file")]
    return (exact or cands)[0]


def dialog_confirm_button(snap: UISnapshot) -> Optional[UIElement]:
    """The dialog's own confirm button (IDOK = automation id 1), never a drop-down arrow next to it."""
    buttons = [e for e in snap.elements if e.role in ("Button", "SplitButton") and e.automation_id not in ("DropDown",)]
    return next((e for e in buttons if e.automation_id == "1"), None) or \
        next((e for e in buttons if _DIALOG_OK.match(e.name.replace("&", "").strip()) and e.enabled), None)


def file_name_box(snap: UISnapshot) -> Optional[UIElement]:
    """The file-name entry of a standard (or custom) Open/Save dialog."""
    for e in snap.elements:
        if e.role == "Edit" and e.automation_id == "1148":
            return e
    for e in snap.elements:
        if e.role == "Edit" and _FILE_NAME_LABEL.search(e.display_name or "") and "value" in e.patterns:
            return e
    return None


def _window_belongs(w: WindowInfo, app: AppInfo) -> bool:
    title = (w.title or "").lower()
    if app.source == "directact_practice":
        return "practice mail" in title
    exe = os.path.splitext(os.path.basename(app.path or ""))[0].lower()
    if exe and (w.process_name or "").lower().removesuffix(".exe") == exe:
        return True
    name = app.name.lower()
    return bool(name) and len(name) > 3 and (title == name or title.endswith(" - " + name) or title.endswith(name))


def _escape_keys(text: str) -> str:
    out = []
    for ch in text:
        if ch in "{}+^%~()[]":
            out.append("{" + ch + "}")
        elif ch == "\n":
            out.append("{ENTER}")
        else:
            out.append(ch)
    return "".join(out)
