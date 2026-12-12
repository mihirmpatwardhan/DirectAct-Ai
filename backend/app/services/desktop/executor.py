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
           "f2": "{F2}", "f3": "{F3}", "f5": "{F5}", "f6": "{F6}", "f10": "{F10}"}
_MOD = {"ctrl": "^", "alt": "%", "shift": "+"}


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
                raise
        parent = None
        depth = 0
        while snap.dialogs and depth < 3:
            top = snap.dialogs[-1]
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
        before = {w.handle for w in await self.adapter.list_windows()}
        detail = await self.adapter.invoke(snap, el.ref)
        new = await self._new_window_after(before, state, timeout=1.2)
        if new is not None:
            state.window = new if not new.is_dialog or new.owner_handle is None else state.window
            return ExecResult(f"{detail}; a new window opened: {new.label()}", window=new)
        return ExecResult(detail)

    async def _do_set_value(self, action, state, snap, app) -> ExecResult:
        return await self._type(action, state, snap, append=False)

    async def _do_type_text(self, action, state, snap, app) -> ExecResult:
        return await self._type(action, state, snap, append=action.append)

    async def _type(self, action, state, snap, append: bool) -> ExecResult:
        snap, el = await self.resolve(action, state, snap, roles={"Edit", "ComboBox", "Document", "Custom", "Pane"})
        text = action.text
        if "value" in el.patterns and not el.read_only:
            value = text
            if append:
                current = await self.adapter.get_value(snap, el.ref) or ""
                value = current + text
            await self.adapter.set_value(snap, el.ref, value)
            got = await self.adapter.get_value(snap, el.ref)
            if got is not None and norm(got) != norm(value):
                raise DesktopError(DesktopErrorKind.VERIFICATION_FAILED,
                                   f"After typing, \"{el.display_name}\" shows \"{(got or '')[:80]}\" instead.")
            return ExecResult(f"typed into \"{el.display_name or el.role}\" (read back OK)", verified=True)
        # Keyboard fallback: only into the verified foreground window, focus on the element first.
        await self.adapter.focus_window(state.window.handle)
        await self.adapter.focus_element(snap, el.ref)
        await self.adapter.send_keys(state.window.handle, ("" if append else "^a{BACKSPACE}") + _escape_keys(text))
        return ExecResult(f"typed into \"{el.display_name or el.role}\" with the keyboard", verified=None)

    async def _do_fill_form(self, action, state, snap, app) -> ExecResult:
        if snap is None:
            snap, _ = await self.surface(state)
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
        return ExecResult(f"read the window \"{snap.window.title}\"", text=snap.all_text()[:6000])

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
        path = os.path.realpath(action.path)
        if not os.path.isfile(path):
            raise DesktopError(DesktopErrorKind.ELEMENT_NOT_FOUND, f"The file {os.path.basename(path)} does not exist.")
        before = {w.handle for w in await self.adapter.list_windows()}
        await self.adapter.open_with_default(path)
        stem = norm(os.path.splitext(os.path.basename(path))[0])
        deadline = time.monotonic() + 25
        fallback = None
        while time.monotonic() < deadline:
            self._check_cancel(state)
            await asyncio.sleep(0.6)
            for w in await self.adapter.list_windows():
                if stem and stem in norm(w.title):
                    state.window = w
                    state.opened_files.append(path)
                    return ExecResult(f"opened {os.path.basename(path)} in {w.label()}", verified=True, window=w)
                if w.handle not in before and w.title and fallback is None:
                    fallback = w
        if fallback is not None:
            state.window = fallback
            state.opened_files.append(path)
            return ExecResult(f"opened {os.path.basename(path)}; a new window appeared: {fallback.label()} (its title "
                              "does not show the file name)", verified=False, window=fallback)
        return ExecResult(f"asked Windows to open {os.path.basename(path)}, but no window showing it appeared "
                          "(it may have opened in an existing tab)", verified=False)

    # ── generic file dialog + attachment interactions ────────────────────────
    async def _do_select_file_in_dialog(self, action, state, snap, app) -> ExecResult:
        dialog = await self.find_file_dialog(state, timeout=3)
        if dialog is None:
            raise DesktopError(DesktopErrorKind.WINDOW_NOT_FOUND, "No Open/Save file dialog is open.")
        name = await self.fill_file_dialog(dialog, action.path, state)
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
        await self.adapter.invoke(s, ctrl.ref)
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
            if s2.contains_text(name) or s2.contains_text(stem):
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

    async def find_file_dialog(self, state: DesktopRunState, timeout: float) -> Optional[WindowInfo]:
        """A standard Open/Save dialog (or any dialog with a file-name box) belonging to the task's app."""
        pids = set(state.launched_pids)
        if state.window is not None:
            pids.add(state.window.process_id)
        deadline = time.monotonic() + timeout
        while True:
            self._check_cancel(state)
            for w in reversed(await self.adapter.list_windows()):
                if pids and w.process_id not in pids:
                    continue
                if w.class_name == "#32770" or re.search(r"\b(open|attach|insert|choose|select|browse|upload|save)\b",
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

    async def fill_file_dialog(self, dialog: WindowInfo, path: str, state: DesktopRunState) -> str:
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
        got = await self.adapter.get_value(s, box.ref)
        if got is not None and os.path.normcase(got.strip('"')) != os.path.normcase(path):
            raise DesktopError(DesktopErrorKind.VERIFICATION_FAILED, "The file dialog did not accept the path.")
        await self.adapter.invoke(s, ok.ref)
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            self._check_cancel(state)
            await asyncio.sleep(0.4)
            if not any(w.handle == dialog.handle for w in await self.adapter.list_windows()):
                return os.path.basename(path)
            try:
                s2 = await self.adapter.snapshot(dialog.handle, 200)
            except DesktopError:
                return os.path.basename(path)
            msg = next((d for d in s2.dialogs), None)
            err = [e.name for e in s2.elements if e.role == "Text" and _DIALOG_ERROR.search(e.name or "")]
            if msg is not None or err:
                raise DesktopError(DesktopErrorKind.VERIFICATION_FAILED,
                                   f"The file dialog reported a problem: {(err or [msg.title])[0][:200]}")
        raise DesktopError(DesktopErrorKind.TIMEOUT, "The file dialog did not close after choosing the file.")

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
                    return ExecResult(f"started {app.name}: {w.label()}", window=w, verified=True)
                candidate = candidate or w
        if candidate is not None:
            state.window = candidate
            state.launched_pids.add(candidate.process_id)
            return ExecResult(f"started {app.name}; using the new window {candidate.label()}", window=candidate,
                              verified=False)
        raise DesktopError(DesktopErrorKind.APP_LAUNCH_FAILED, f"{app.name} was started but no window appeared "
                                                               "within 30 seconds.")

    async def _new_window_after(self, before: set, state: DesktopRunState, timeout: float) -> Optional[WindowInfo]:
        pid = state.window.process_id if state.window else None
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            await asyncio.sleep(0.3)
            for w in await self.adapter.list_windows():
                if w.handle not in before and w.title and (pid is None or w.process_id == pid):
                    return w
        return None


# ── pure helpers (unit-tested) ────────────────────────────────────────────────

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
