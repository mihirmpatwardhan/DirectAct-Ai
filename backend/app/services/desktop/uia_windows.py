"""
Windows desktop adapter — Windows UI Automation (UIA) through pywinauto's UIA backend
====================================================================================
Why UIA: it is the accessibility API every modern Windows UI framework implements (Win32, WinForms, WPF,
UWP/WinUI, Qt with accessibility, Chromium/Electron with accessibility on). It gives roles, names,
automation ids, values and control patterns, so the agent can act on *what a control is* instead of
where it happens to be drawn.

How interactions are performed (no mouse movement, no coordinates):
  * buttons / menu items      → InvokePattern; for native Win32/WinForms push buttons a posted BM_CLICK
                                 (non-blocking — UIA Invoke blocks while a modal dialog it opened is up)
  * text fields               → ValuePattern.SetValue, then read back
  * check boxes / toggles     → TogglePattern; list items → SelectionItemPattern; menus → ExpandCollapse
  * keyboard input            → only after verifying the target window is the foreground window
                                 (SendInput goes to whatever has focus; typing into the wrong window is refused)

Threading: UIA is COM. All calls run on one dedicated worker thread joined to the multithreaded
apartment (MTA), so the asyncio event loop never blocks on a slow application. Potentially blocking
calls (Invoke) run on a short-lived helper thread with a timeout.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import itertools
import logging
import os
import subprocess
import sys
import threading
import time
import uuid
from collections import OrderedDict
from typing import Any, Callable, Optional

from app.services.desktop.base import (
    DesktopAdapter, DesktopError, DesktopErrorKind, UIElement, UISnapshot, WindowInfo,
)

logger = logging.getLogger(__name__)

# Containers whose children can be huge (file lists, mail folders): only the first items are read.
_BIG_CONTAINERS = {"List", "DataGrid", "Tree", "Table"}
_CONTAINER_CHILD_CAP = 30
_GRID_ROWS, _GRID_COLS = 12, 8      # top-left block of a grid read through the Grid pattern
_SKIP_SUBTREE_ROLES = {"ScrollBar"}
# Items inside big containers: their inner cells (Name/Date/Size columns …) are not read one by one.
_ITEM_ROLES = {"ListItem", "DataItem", "TreeItem"}
_INTERACTIVE_ROLES = {"Button", "Edit", "ComboBox", "CheckBox", "RadioButton", "ListItem", "MenuItem", "TabItem",
                      "TreeItem", "Hyperlink", "SplitButton", "Slider", "Spinner", "DataItem", "Document"}
_BUTTON_CLASSES = ("BUTTON",)   # Win32 "Button" and WinForms "WindowsForms10.BUTTON…"


class _ComWorker:
    """One MTA thread that owns every UIA call."""

    def __init__(self) -> None:
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="directact-uia",
                                                           initializer=self._init)
        self.ready_error: Optional[str] = None

    @staticmethod
    def _init() -> None:
        _co_initialize_mta()

    async def run(self, fn: Callable, *args, timeout: float = 30.0):
        loop = asyncio.get_running_loop()
        fut = loop.run_in_executor(self._pool, lambda: fn(*args))
        try:
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            raise DesktopError(DesktopErrorKind.TIMEOUT, "The application did not respond in time "
                                                         f"({timeout:.0f} s).") from None


def _co_initialize_mta() -> None:
    if not hasattr(sys, "coinit_flags"):
        sys.coinit_flags = 0   # COINIT_MULTITHREADED for comtypes/pywinauto imported in this process
    try:
        import comtypes
        comtypes.CoInitializeEx(0)
    except OSError:
        pass   # already initialised in this thread
    except Exception as exc:  # pragma: no cover
        logger.debug("CoInitializeEx failed: %s", exc)


class WindowsUIAAdapter(DesktopAdapter):
    platform = "windows"
    MAX_SNAPSHOTS = 24     # a short multi-step plan refers to the window as it was when it was planned

    def __init__(self) -> None:
        self._worker = _ComWorker()
        self._snaps: "OrderedDict[str, dict[str, Any]]" = OrderedDict()   # snapshot_id → {ref: element wrapper}
        self._lock = threading.Lock()
        self._imported = False
        self._import_error: Optional[str] = None

    # ── availability ─────────────────────────────────────────────────────────
    def _ensure(self) -> None:
        if self._imported:
            return
        if self._import_error:
            raise DesktopError(DesktopErrorKind.NOT_AVAILABLE, self._import_error)
        try:
            _co_initialize_mta()
            import warnings
            warnings.filterwarnings("ignore", message="Apply externally defined coinit_flags")
            import pywinauto  # noqa: F401
            from pywinauto import Desktop  # noqa: F401
            import win32gui  # noqa: F401
            self._imported = True
        except Exception as exc:
            self._import_error = (f"Windows UI Automation is not available: {exc}. Install the backend "
                                  "requirements (pywinauto, comtypes, pywin32).")
            raise DesktopError(DesktopErrorKind.NOT_AVAILABLE, self._import_error) from None

    async def available(self) -> tuple[bool, str]:
        if sys.platform != "win32":
            return False, "This adapter only runs on Windows."
        try:
            await self._worker.run(self._ensure, timeout=60)
            count = await self._worker.run(lambda: len(self._desktop().windows()), timeout=20)
            return True, f"Windows UI Automation ready ({count} top-level windows visible)."
        except DesktopError as exc:
            return False, str(exc)
        except Exception as exc:
            return False, f"Windows UI Automation check failed: {exc}"

    # ── windows ──────────────────────────────────────────────────────────────
    def _desktop(self):
        from pywinauto import Desktop
        return Desktop(backend="uia")

    def _process_name(self, pid: int) -> str:
        try:
            import psutil
            return psutil.Process(pid).name()
        except Exception:
            return ""

    def _window_info(self, wrapper, owner: Optional[int] = None, fg: Optional[int] = None) -> WindowInfo:
        ei = wrapper.element_info
        try:
            r = ei.rectangle
            rect = (r.left, r.top, r.right, r.bottom)
        except Exception:
            rect = (0, 0, 0, 0)
        cls = ei.class_name or ""
        handle = int(ei.handle or 0)
        return WindowInfo(handle=handle, title=ei.name or "", process_id=int(ei.process_id or 0),
                          process_name=self._process_name(int(ei.process_id or 0)), class_name=cls,
                          is_dialog=cls == "#32770" or owner is not None, owner_handle=owner,
                          focused=bool(fg and handle == fg), rect=rect)

    def _list_windows_sync(self, include_owned: bool) -> list[WindowInfo]:
        self._ensure()
        import win32gui
        fg = win32gui.GetForegroundWindow()
        out: list[WindowInfo] = []
        for w in self._desktop().windows():
            try:
                if not w.element_info.name and not w.element_info.class_name:
                    continue
                info = self._window_info(w, fg=fg)
                out.append(info)
                if include_owned:
                    self._owned(w, info.handle, fg, out, 0)
            except Exception:
                continue
        return out

    def _owned(self, wrapper, owner: int, fg, out: list, depth: int) -> None:
        if depth > 3:
            return
        try:
            kids = [c for c in wrapper.children() if c.element_info.control_type == "Window"]
        except Exception:
            return
        for c in kids:
            try:
                info = self._window_info(c, owner=owner, fg=fg)
                out.append(info)
                self._owned(c, info.handle, fg, out, depth + 1)
            except Exception:
                continue

    async def list_windows(self, include_owned: bool = True) -> list[WindowInfo]:
        return await self._worker.run(self._list_windows_sync, include_owned, timeout=30)

    async def window_handles(self) -> set[int]:
        """Handles of the visible top-level windows (owned dialogs included), read natively in a few
        milliseconds: used to notice that an action opened a window without a full accessibility listing."""
        def _do() -> set[int]:
            import win32gui
            out: set[int] = set()

            def cb(h, _):
                if win32gui.IsWindowVisible(h):
                    out.add(int(h))
                return True
            win32gui.EnumWindows(cb, None)
            return out
        return await asyncio.to_thread(_do)

    async def foreground_window(self) -> Optional[WindowInfo]:
        def _fg():
            self._ensure()
            import win32gui
            h = win32gui.GetForegroundWindow()
            if not h:
                return None
            try:
                w = self._desktop().window(handle=h).wrapper_object()
                return self._window_info(w, fg=h)
            except Exception:
                return None
        return await self._worker.run(_fg, timeout=15)

    def _wrapper_for(self, handle: int):
        try:
            return self._desktop().window(handle=handle).wrapper_object()
        except Exception:
            raise DesktopError(DesktopErrorKind.WINDOW_NOT_FOUND,
                               f"The window ({handle}) is no longer open.") from None

    # ── snapshot ─────────────────────────────────────────────────────────────
    def _snapshot_sync(self, handle: int, max_elements: int) -> UISnapshot:
        self._ensure()
        import win32gui
        t0 = time.perf_counter()
        root = self._wrapper_for(handle)
        fg = win32gui.GetForegroundWindow()
        info = self._window_info(root, fg=fg)
        sid = uuid.uuid4().hex[:10]
        snap = UISnapshot(snapshot_id=sid, window=info, foreground_handle=fg)
        refs: dict[str, Any] = {}
        counter = itertools.count(1)
        last_label = [""]

        def visit(wrapper, depth: int, parent_ref: Optional[str]) -> None:
            if len(snap.elements) >= max_elements:
                snap.truncated = True
                return
            role_parent = wrapper.element_info.control_type
            kids = self._grid_cells(wrapper) if role_parent in ("DataGrid", "Table") else None
            if kids is None:
                try:
                    kids = wrapper.children()
                except Exception:
                    return
            cap = _CONTAINER_CHILD_CAP if role_parent in _BIG_CONTAINERS else 400
            if role_parent in ("DataGrid", "Table"):
                cap = max(cap, _GRID_ROWS * _GRID_COLS)
            if len(kids) > cap:
                snap.element_cap_notes.append(f"(only the first {cap} of {len(kids)} items of "
                                              f"\"{wrapper.element_info.name or role_parent}\" were read)")
                kids = kids[:cap]
            for child in kids:
                if len(snap.elements) >= max_elements:
                    snap.truncated = True
                    return
                try:
                    el, is_window = self._element(child, f"d{next(counter)}", depth, parent_ref, last_label[0])
                except Exception:
                    continue
                pos = getattr(child, "_directact_grid_pos", None)
                if pos is not None:
                    el.grid_pos = pos
                if is_window and not el.handle:
                    is_window = False        # a window-like pane without its own native window: read it inline
                if is_window:
                    snap.dialogs.append(self._window_info(child, owner=info.handle, fg=fg))
                if el.role == "Text" and el.name:
                    last_label[0] = el.name
                elif el.role in ("Edit", "ComboBox"):
                    last_label[0] = ""
                refs[el.ref] = child
                snap.elements.append(el)
                if el.focused:
                    snap.focused_ref = el.ref
                if is_window or el.role in _SKIP_SUBTREE_ROLES or depth > 14 or (
                        el.role in _ITEM_ROLES and role_parent in _BIG_CONTAINERS | _ITEM_ROLES):
                    continue   # owned windows / dialogs are separate targets (listed in snap.dialogs)
                visit(child, depth + 1, el.ref)

        visit(root, 1, None)
        snap.read_ms = (time.perf_counter() - t0) * 1000
        with self._lock:
            self._snaps[sid] = refs
            while len(self._snaps) > self.MAX_SNAPSHOTS:
                self._snaps.popitem(last=False)
        return snap

    def _grid_cells(self, wrapper) -> Optional[list]:
        """A grid (spreadsheet, table) exposes millions of virtual cells: read the top-left block through the
        Grid pattern (row-major) instead of the first N children, which are mostly column headers."""
        from pywinauto.uia_defines import get_elem_interface
        from pywinauto.uia_element_info import UIAElementInfo
        from pywinauto.controls.uiawrapper import UIAWrapper
        try:
            grid = get_elem_interface(wrapper.element_info.element, "Grid")
            rows, cols = int(grid.CurrentRowCount), int(grid.CurrentColumnCount)
        except Exception:
            return None
        if rows <= 0 or cols <= 0:
            return None
        out = []
        for r in range(min(rows, _GRID_ROWS)):
            for c in range(min(cols, _GRID_COLS)):
                try:
                    w = UIAWrapper(UIAElementInfo(grid.GetItem(r, c)))
                    w._directact_grid_pos = (r, c)
                    out.append(w)
                except Exception:
                    continue
        return out or None

    def _element(self, wrapper, ref: str, depth: int, parent_ref: Optional[str], label: str):
        from pywinauto.uia_defines import get_elem_interface
        ei = wrapper.element_info
        raw = ei.element
        role = ei.control_type or "Custom"
        patterns: list[str] = []
        value = None
        toggle = None
        selected = None
        expanded = None
        read_only = False

        def has(name: str):
            try:
                return get_elem_interface(raw, name)
            except Exception:
                return None

        if has("Invoke") is not None:
            patterns.append("invoke")
        iv = has("Value")
        if iv is not None:
            patterns.append("value")
            try:
                value = iv.CurrentValue
                read_only = bool(iv.CurrentIsReadOnly)
            except Exception:
                value = None
        it = has("Toggle")
        if it is not None:
            patterns.append("toggle")
            try:
                toggle = {0: "off", 1: "on", 2: "indeterminate"}.get(int(it.CurrentToggleState))
            except Exception:
                pass
        isel = has("SelectionItem")
        if isel is not None:
            patterns.append("selection_item")
            try:
                selected = bool(isel.CurrentIsSelected)
            except Exception:
                pass
        iexp = has("ExpandCollapse")
        if iexp is not None:
            patterns.append("expand_collapse")
            try:
                expanded = int(iexp.CurrentExpandCollapseState) in (1, 2)
            except Exception:
                pass
        if role in ("List", "Pane", "Document", "DataGrid", "Tree", "Window") and has("Scroll") is not None:
            patterns.append("scroll")
        if role in ("Document", "Edit") and has("Text") is not None:
            patterns.append("text")
        try:
            is_password = bool(raw.CurrentIsPassword)
        except Exception:
            is_password = False
        try:
            focused = bool(raw.CurrentHasKeyboardFocus)
        except Exception:
            focused = False
        try:
            offscreen = bool(raw.CurrentIsOffscreen)
        except Exception:
            offscreen = False
        try:
            r = ei.rectangle
            rect = (r.left, r.top, r.right, r.bottom)
        except Exception:
            rect = (0, 0, 0, 0)
        try:
            rid = tuple(ei.runtime_id or ())
        except Exception:
            rid = ()
        if is_password:
            value = "••••" if value else ""
        elif value is not None and len(value) > 4000:
            value = value[:4000]
        if (role in ("Edit", "ComboBox") and not patterns) or role == "Custom" and not patterns and not ei.name:
            pass
        el = UIElement(ref=ref, role=role, name=(ei.name or "").strip(), automation_id=str(ei.automation_id or ""),
                       class_name=ei.class_name or "", value=value, enabled=bool(ei.enabled), focused=focused,
                       offscreen=offscreen, is_password=is_password, patterns=tuple(patterns), toggle_state=toggle,
                       selected=selected, expanded=expanded, depth=depth, parent_ref=parent_ref,
                       label=label if role in ("Edit", "ComboBox", "Document") and not ei.name else "",
                       handle=int(ei.handle or 0), runtime_id=rid, rect=rect, read_only=read_only)
        return el, role == "Window"

    async def snapshot(self, handle: int, max_elements: int = 350) -> UISnapshot:
        return await self._worker.run(self._snapshot_sync, handle, max_elements, timeout=45)

    def _resolve(self, snap: UISnapshot, ref: str):
        with self._lock:
            refs = self._snaps.get(snap.snapshot_id)
        if refs is None or ref not in refs:
            raise DesktopError(DesktopErrorKind.STALE_ELEMENT, f"Element {ref} belongs to an old view of the window.")
        return refs[ref]

    def _alive_sync(self, snap: UISnapshot, ref: str) -> bool:
        w = self._resolve(snap, ref)
        el = snap.element(ref)
        try:
            ei = w.element_info
            rid = tuple(ei.runtime_id or ())
            if el is not None and el.runtime_id and rid and rid != el.runtime_id:
                return False
            _ = ei.element.CurrentProcessId      # raises UIA_E_ELEMENTNOTAVAILABLE once the control is gone
            r = ei.rectangle
            if el is not None and el.rect != (0, 0, 0, 0) and (r.right - r.left) <= 0 and (r.bottom - r.top) <= 0 \
                    and not el.offscreen:
                return False                          # collapsed to nothing: the view was rebuilt
            return True
        except Exception:
            return False

    async def element_alive(self, snap: UISnapshot, ref: str) -> bool:
        try:
            return await self._worker.run(self._alive_sync, snap, ref, timeout=10)
        except DesktopError:
            return False

    # ── interactions ─────────────────────────────────────────────────────────
    async def invoke(self, snap: UISnapshot, ref: str) -> str:
        def _do():
            w = self._resolve(snap, ref)
            el = snap.element(ref)
            ei = w.element_info
            if not ei.enabled:
                raise DesktopError(DesktopErrorKind.NOT_SUPPORTED, f"\"{el.display_name if el else ref}\" is disabled.")
            cls = (ei.class_name or "").upper()
            hwnd = int(ei.handle or 0)
            if hwnd and any(c in cls for c in _BUTTON_CLASSES) and ei.control_type in ("Button", "SplitButton"):
                import win32api
                import win32con
                if ei.control_type in ("Button", "SplitButton"):
                    import win32gui
                    top = win32gui.GetAncestor(hwnd, win32con.GA_ROOT)
                    fg = win32gui.GetForegroundWindow()
                    ctrl_id = win32gui.GetDlgCtrlID(hwnd)
                    parent = win32gui.GetParent(hwnd)
                    if top != fg and ctrl_id and parent:
                        # BM_CLICK is unreliable when the dialog is not the active window; send the
                        # notification the button itself would send (BN_CLICKED) to its parent.
                        win32api.PostMessage(parent, win32con.WM_COMMAND,
                                             (win32con.BN_CLICKED << 16) | (ctrl_id & 0xFFFF), hwnd)
                        return "clicked (button notification)"
                    win32api.PostMessage(hwnd, win32con.BM_CLICK, 0, 0)
                    return "clicked (button message)"
            from pywinauto.uia_defines import get_elem_interface
            raw = ei.element
            for pattern, call, detail in (("Invoke", "Invoke", "invoked"),
                                          ("SelectionItem", "Select", "selected"),
                                          ("Toggle", "Toggle", "toggled"),
                                          ("ExpandCollapse", "Expand", "expanded"),
                                          ("LegacyIAccessible", "DoDefaultAction", "default action")):
                try:
                    iface = get_elem_interface(raw, pattern)
                except Exception:
                    continue
                if pattern == "ExpandCollapse":
                    try:
                        if int(iface.CurrentExpandCollapseState) in (1, 2):
                            iface.Collapse()
                            return "collapsed"
                    except Exception:
                        pass
                return _call_with_timeout(lambda: getattr(iface, call)(), 2.5, detail)
            raise DesktopError(DesktopErrorKind.NOT_SUPPORTED,
                               f"\"{el.display_name if el else ref}\" ({ei.control_type}) cannot be activated through "
                               "accessibility (no Invoke/Select/Toggle pattern).")
        return await self._worker.run(_do, timeout=20)

    async def click_element_center(self, snap: UISnapshot, ref: str) -> str:
        """A real left click at the centre of the element's CURRENT bounding rectangle (read from UI Automation
        now, never a stored or guessed coordinate). Used when an element exposes no working accessibility action
        (web content inside desktop apps). Refuses unless the point belongs to the task window, which must be in
        the foreground, so the click cannot land in another application."""
        def _do():
            import win32api
            import win32con
            import win32gui
            w = self._resolve(snap, ref)
            r = w.element_info.rectangle
            wl, wt, wr, wb = win32gui.GetWindowRect(snap.window.handle)
            if not (wl <= (r.left + r.right) // 2 <= wr and wt <= (r.top + r.bottom) // 2 <= wb):
                # scrolled out of view: ask the element's own list to bring it into view, then read it again
                try:
                    from pywinauto.uia_defines import get_elem_interface
                    get_elem_interface(w.element_info.element, "ScrollItem").ScrollIntoView()
                except Exception:
                    raise DesktopError(DesktopErrorKind.NOT_SUPPORTED, "The element is out of view and its list "
                                                                       "cannot scroll it into view; scroll first.")
                time.sleep(0.5)
                r = w.element_info.rectangle
            if r.width() <= 2 or r.height() <= 2:
                raise DesktopError(DesktopErrorKind.NOT_SUPPORTED, "The element has no visible area to click.")
            x, y = (r.left + r.right) // 2, (r.top + r.bottom) // 2
            top = snap.window.handle
            if not same_app_window(win32gui.GetForegroundWindow(), top):
                raise DesktopError(DesktopErrorKind.FOCUS_LOST, "The task window is not in the foreground.")
            import ctypes
            from ctypes import wintypes
            u32 = ctypes.windll.user32
            u32.WindowFromPoint.restype = wintypes.HWND
            u32.WindowFromPoint.argtypes = [wintypes.POINT]
            u32.GetAncestor.restype = wintypes.HWND
            u32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
            hit = u32.WindowFromPoint(wintypes.POINT(x, y))
            root = u32.GetAncestor(hit, 2) if hit else None      # GA_ROOT
            if not hit or not same_app_window(int(root or 0), int(top)):
                raise DesktopError(DesktopErrorKind.FOCUS_LOST, "Another window covers the element; not clicking.")
            old = win32api.GetCursorPos()
            win32api.SetCursorPos((x, y))
            win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
            win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
            try:
                win32api.SetCursorPos(old)
            except Exception:
                pass
            return "clicked the element (pointer click at its accessibility bounds)"
        await self.focus_window(snap.window.handle)
        return await self._worker.run(_do, timeout=10)

    async def set_value(self, snap: UISnapshot, ref: str, text: str) -> str:
        def _do():
            w = self._resolve(snap, ref)
            ei = w.element_info
            from pywinauto.uia_defines import get_elem_interface
            try:
                iface = get_elem_interface(ei.element, "Value")
            except Exception:
                raise DesktopError(DesktopErrorKind.NOT_SUPPORTED, "This field does not accept a value through "
                                                                   "accessibility.") from None
            if iface.CurrentIsReadOnly:
                raise DesktopError(DesktopErrorKind.NOT_SUPPORTED, "This field is read-only.")
            iface.SetValue(text)
            return "value set"
        return await self._worker.run(_do, timeout=20)

    async def get_value(self, snap: UISnapshot, ref: str) -> Optional[str]:
        def _do():
            w = self._resolve(snap, ref)
            from pywinauto.uia_defines import get_elem_interface
            try:
                return get_elem_interface(w.element_info.element, "Value").CurrentValue
            except Exception:
                try:
                    return w.window_text()
                except Exception:
                    return None
        return await self._worker.run(_do, timeout=15)

    async def select_element(self, snap: UISnapshot, ref: str) -> None:
        """Make a grid cell / list item the current one (SelectionItem), without clicking."""
        def _do():
            w = self._resolve(snap, ref)
            from pywinauto.uia_defines import get_elem_interface
            try:
                get_elem_interface(w.element_info.element, "SelectionItem").Select()
            except Exception:
                try:
                    get_elem_interface(w.element_info.element, "Invoke").Invoke()
                except Exception:
                    raise DesktopError(DesktopErrorKind.NOT_SUPPORTED, "This item cannot be selected.") from None
        await self._worker.run(_do, timeout=10)

    async def document_text(self, snap: UISnapshot, ref: str, max_chars: int = 20000) -> Optional[str]:
        """Text of a document control through the Text pattern (word processors, rich editors) — read-only."""
        def _do():
            w = self._resolve(snap, ref)
            from pywinauto.uia_defines import get_elem_interface
            try:
                rng = get_elem_interface(w.element_info.element, "Text").DocumentRange
                return rng.GetText(max_chars)
            except Exception:
                return None
        return await self._worker.run(_do, timeout=20)

    async def toggle(self, snap: UISnapshot, ref: str, checked: bool) -> str:
        def _do():
            w = self._resolve(snap, ref)
            from pywinauto.uia_defines import get_elem_interface
            try:
                iface = get_elem_interface(w.element_info.element, "Toggle")
            except Exception:
                raise DesktopError(DesktopErrorKind.NOT_SUPPORTED, "This control cannot be toggled.") from None
            for _ in range(3):
                state = int(iface.CurrentToggleState)
                if (state == 1) == checked:
                    return "on" if checked else "off"
                iface.Toggle()
            raise DesktopError(DesktopErrorKind.VERIFICATION_FAILED, "The control did not change state.")
        return await self._worker.run(_do, timeout=15)

    async def select(self, snap: UISnapshot, ref: str, item: Optional[str]) -> str:
        def _do():
            w = self._resolve(snap, ref)
            from pywinauto.uia_defines import get_elem_interface
            ei = w.element_info
            if item:
                # Selecting an option inside a list/combo box by its visible name.
                try:
                    get_elem_interface(ei.element, "ExpandCollapse").Expand()
                except Exception:
                    pass
                want = " ".join(item.lower().split())
                best = None
                for c in w.descendants():
                    n = " ".join((c.element_info.name or "").lower().split())
                    if n == want:
                        best = c
                        break
                    if best is None and want and want in n:
                        best = c
                if best is None:
                    raise DesktopError(DesktopErrorKind.ELEMENT_NOT_FOUND, f"No option named \"{item}\".")
                get_elem_interface(best.element_info.element, "SelectionItem").Select()
                try:
                    get_elem_interface(ei.element, "ExpandCollapse").Collapse()
                except Exception:
                    pass
                return f"selected \"{best.element_info.name}\""
            try:
                get_elem_interface(ei.element, "SelectionItem").Select()
                return "selected"
            except Exception:
                raise DesktopError(DesktopErrorKind.NOT_SUPPORTED, "This element cannot be selected.") from None
        return await self._worker.run(_do, timeout=20)

    async def expand(self, snap: UISnapshot, ref: str, expand: bool = True) -> str:
        def _do():
            w = self._resolve(snap, ref)
            from pywinauto.uia_defines import get_elem_interface
            try:
                iface = get_elem_interface(w.element_info.element, "ExpandCollapse")
            except Exception:
                raise DesktopError(DesktopErrorKind.NOT_SUPPORTED, "This element cannot be expanded.") from None
            return _call_with_timeout(iface.Expand if expand else iface.Collapse, 2.5,
                                      "expanded" if expand else "collapsed")
        return await self._worker.run(_do, timeout=15)

    async def scroll(self, snap: UISnapshot, ref: Optional[str], direction: str) -> str:
        def _do():
            from pywinauto.uia_defines import get_elem_interface
            targets = []
            if ref:
                targets.append(self._resolve(snap, ref))
            else:
                with self._lock:
                    refs = dict(self._snaps.get(snap.snapshot_id) or {})
                for e in snap.elements:
                    if "scroll" in e.patterns and e.ref in refs:
                        targets.append(refs[e.ref])
            amounts = {"down": (2, 4), "up": (2, 1), "right": (4, 2), "left": (1, 2)}   # (h, v) ScrollAmount
            h, v = amounts.get(direction, (2, 4))
            for t in targets:
                try:
                    iface = get_elem_interface(t.element_info.element, "Scroll")
                    iface.Scroll(h, v)
                    return f"scrolled {direction}"
                except Exception:
                    continue
            raise DesktopError(DesktopErrorKind.NOT_SUPPORTED, "Nothing scrollable was found.")
        return await self._worker.run(_do, timeout=15)

    async def focus_element(self, snap: UISnapshot, ref: str) -> None:
        def _do():
            w = self._resolve(snap, ref)
            try:
                w.element_info.element.SetFocus()
            except Exception as exc:
                raise DesktopError(DesktopErrorKind.FOCUS_LOST, f"Could not focus the element: {exc}") from None
        await self._worker.run(_do, timeout=15)

    async def focus_window(self, handle: int) -> bool:
        def _do():
            self._ensure()
            import win32gui
            import win32con
            try:
                if win32gui.IsIconic(handle):
                    win32gui.ShowWindow(handle, win32con.SW_RESTORE)
                def is_fg() -> bool:
                    # the window itself, or its own embedded web-content host (keeps keyboard focus where it is)
                    return same_app_window(win32gui.GetForegroundWindow(), handle)

                if is_fg():
                    return True
                for attempt in range(3):
                    try:
                        if attempt:
                            # Windows only lets the thread that owns the foreground input change the foreground
                            # window. Share its input state for this one call (AttachThreadInput) instead of
                            # injecting a key: a synthetic ALT tap turns on Office's ribbon KeyTips, and the next
                            # typed letters then run ribbon commands (seen in the benchmark: a recent workbook was
                            # opened from the File menu).
                            _foreground_via_attach(handle)
                        else:
                            win32gui.SetForegroundWindow(handle)
                    except Exception:
                        try:
                            self._wrapper_for(handle).element_info.element.SetFocus()
                        except Exception:
                            pass
                    for _ in range(6):
                        time.sleep(0.05)
                        if is_fg():
                            return True
                return is_fg()
            except DesktopError:
                raise
            except Exception:
                return False
        return await self._worker.run(_do, timeout=15)

    async def send_keys(self, handle: int, keys: str) -> None:
        def _do():
            self._ensure()
            import win32gui
            from pywinauto.keyboard import send_keys
            fg = win32gui.GetForegroundWindow()
            if not same_app_window(fg, handle):
                raise DesktopError(DesktopErrorKind.FOCUS_LOST,
                                   "The target window is not in the foreground; keyboard input was not sent so "
                                   "nothing is typed into another application.")
            send_keys(keys, with_spaces=True, with_tabs=True, with_newlines=True, pause=0.01)
        await self._worker.run(_do, timeout=30)

    async def launch(self, path: str, args: list[str]) -> int:
        def _do():
            flags = 0
            proc = subprocess.Popen([path, *args], close_fds=True, creationflags=flags,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return proc.pid
        try:
            return await self._worker.run(_do, timeout=30)
        except DesktopError:
            raise
        except Exception as exc:
            raise DesktopError(DesktopErrorKind.APP_LAUNCH_FAILED, f"Could not start the application: {exc}") from None

    async def open_with_default(self, path: str) -> None:
        def _do():
            os.startfile(path)  # type: ignore[attr-defined]   # opens with the user's registered application
        try:
            await self._worker.run(_do, timeout=30)
        except DesktopError:
            raise
        except Exception as exc:
            raise DesktopError(DesktopErrorKind.APP_LAUNCH_FAILED, f"Windows could not open the file: {exc}") from None

    async def close_window(self, handle: int) -> bool:
        def _do():
            import win32gui
            import win32con
            try:
                win32gui.PostMessage(handle, win32con.WM_CLOSE, 0, 0)
                return True
            except Exception:
                return False
        return await self._worker.run(_do, timeout=10)

    async def capture_window(self, handle: int) -> Optional[bytes]:
        def _do():
            try:
                from PIL import ImageGrab
                import io
                import win32gui
                l, t, r, b = win32gui.GetWindowRect(handle)
                if r - l < 10 or b - t < 10:
                    return None
                img = ImageGrab.grab(bbox=(l, t, r, b), all_screens=True)
                img.thumbnail((1280, 1280))
                buf = io.BytesIO()
                img.convert("RGB").save(buf, format="JPEG", quality=60)
                return buf.getvalue()
            except Exception as exc:
                logger.debug("Window capture failed: %s", exc)
                return None
        # Pixel capture needs no UI Automation: keep it off the UIA worker so it never delays the next read.
        return await asyncio.wait_for(asyncio.to_thread(_do), 15)


def _foreground_via_attach(handle: int) -> None:
    import win32api
    import win32gui
    import win32process
    fg = win32gui.GetForegroundWindow()
    mine = win32api.GetCurrentThreadId()
    theirs = win32process.GetWindowThreadProcessId(fg)[0] if fg else 0
    attached = False
    try:
        if theirs and theirs != mine:
            win32process.AttachThreadInput(mine, theirs, True)
            attached = True
        win32gui.BringWindowToTop(handle)
        win32gui.SetForegroundWindow(handle)
    finally:
        if attached:
            win32process.AttachThreadInput(mine, theirs, False)


def _root_owner(hwnd: int) -> int:
    try:
        import win32gui
        import win32con
        return win32gui.GetAncestor(hwnd, win32con.GA_ROOTOWNER) or hwnd
    except Exception:
        return hwnd


def same_app_window(fg: int, target: int) -> bool:
    """fg is the target window, belongs to it (owner chain), or is an embedded web-content host of it: a top-level
    window of a CHILD process of the target's process lying over the target window (WebView2/CEF apps)."""
    if not fg or not target:
        return False
    if fg == target or _root_owner(fg) == _root_owner(target):
        return True
    try:
        import psutil
        import win32gui
        import win32process
        tpid = win32process.GetWindowThreadProcessId(target)[1]
        fpid = win32process.GetWindowThreadProcessId(fg)[1]
        if fpid != tpid and tpid not in {p.pid for p in psutil.Process(fpid).parents()}:
            return False
        fl, ft, fr, fb = win32gui.GetWindowRect(fg)
        tl, tt, tr, tb = win32gui.GetWindowRect(target)
        cx, cy = (fl + fr) // 2, (ft + fb) // 2
        return tl <= cx <= tr and tt <= cy <= tb
    except Exception:
        return False


def _call_with_timeout(fn: Callable, seconds: float, detail: str) -> str:
    """Run a UIA call that may block (e.g. Invoke on a button that opens a modal dialog). If it does not
    return in time the click was delivered and the app is busy (usually a dialog is up): report that."""
    result: dict[str, Any] = {}

    def target():
        _co_initialize_mta()
        try:
            fn()
            result["ok"] = True
        except Exception as exc:  # COM timeout from the provider is the modal-dialog case
            result["error"] = exc

    th = threading.Thread(target=target, daemon=True, name="directact-uia-invoke")
    th.start()
    th.join(seconds)
    if th.is_alive():
        return f"{detail} (the application is busy — a dialog may have opened)"
    err = result.get("error")
    if err is not None:
        code = getattr(err, "hresult", None) or (err.args[0] if getattr(err, "args", None) else None)
        if code in (-2146233083,):   # provider-side timeout: the action ran and opened a modal UI
            return f"{detail} (the application is busy — a dialog may have opened)"
        raise DesktopError(DesktopErrorKind.ERROR, f"The control rejected the action: {err}")
    return detail
