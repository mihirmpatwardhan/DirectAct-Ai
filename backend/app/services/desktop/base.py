"""
Desktop automation — platform-neutral data model and adapter interface
======================================================================
Everything above the platform adapter (executor, agent, policy, discovery, UI) works with these types
only. A platform adapter turns the operating system's accessibility API into them:

  * Windows  → ``uia_windows.WindowsUIAAdapter`` (Windows UI Automation through pywinauto's UIA backend)
  * macOS    → not implemented (would wrap the Accessibility API, AXUIElement)
  * Linux    → not implemented (would wrap AT-SPI)

Elements are addressed by snapshot refs (``d12``) that the adapter maps back to live accessibility
elements, never by screen coordinates. A ref is only valid for the snapshot that produced it; the
executor detects stale refs and re-locates the element semantically (role + name + automation id).
"""
from __future__ import annotations

import hashlib
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional


class DesktopErrorKind(str, Enum):
    UNSUPPORTED_PLATFORM = "unsupported_platform"
    NOT_AVAILABLE = "not_available"          # adapter library missing / UIA not reachable
    WINDOW_NOT_FOUND = "window_not_found"
    ELEMENT_NOT_FOUND = "element_not_found"
    STALE_ELEMENT = "stale_element"
    NOT_SUPPORTED = "not_supported"          # control has no pattern for the requested interaction
    FOCUS_LOST = "focus_lost"                # foreground changed before keyboard input
    TIMEOUT = "timeout"
    BLOCKED_BY_POLICY = "blocked_by_policy"
    PERMISSION_DENIED = "permission_denied"
    VERIFICATION_FAILED = "verification_failed"
    APP_LAUNCH_FAILED = "app_launch_failed"
    CANCELLED = "cancelled"
    ERROR = "error"


class DesktopError(Exception):
    def __init__(self, kind: DesktopErrorKind, message: str) -> None:
        super().__init__(message)
        self.kind = kind


@dataclass
class WindowInfo:
    handle: int
    title: str
    process_id: int
    process_name: str = ""
    class_name: str = ""
    is_dialog: bool = False
    owner_handle: Optional[int] = None       # owned/child window (compose window, modal dialog)
    focused: bool = False
    rect: tuple[int, int, int, int] = (0, 0, 0, 0)

    def to_dict(self) -> dict:
        return {"handle": self.handle, "title": self.title, "process_id": self.process_id,
                "process_name": self.process_name, "class_name": self.class_name, "is_dialog": self.is_dialog,
                "owner_handle": self.owner_handle, "focused": self.focused}

    def label(self) -> str:
        app = f" [{self.process_name}]" if self.process_name else ""
        return f"\"{self.title or '(untitled)'}\"{app}"


@dataclass
class UIElement:
    ref: str
    role: str                                 # UIA control type: Button, Edit, List, ListItem, Text, Window …
    name: str = ""
    automation_id: str = ""
    class_name: str = ""
    value: Optional[str] = None               # current value (masked for password fields)
    enabled: bool = True
    focused: bool = False
    offscreen: bool = False
    is_password: bool = False
    patterns: tuple[str, ...] = ()            # invoke, value, toggle, selection_item, expand_collapse, scroll, text
    toggle_state: Optional[str] = None
    selected: Optional[bool] = None
    expanded: Optional[bool] = None
    depth: int = 0
    parent_ref: Optional[str] = None
    label: str = ""                           # nearest preceding label text (for unnamed fields)
    handle: int = 0
    runtime_id: tuple = ()
    rect: tuple[int, int, int, int] = (0, 0, 0, 0)
    read_only: bool = False
    grid_pos: Optional[tuple] = None          # (row, column) of a grid cell, from the Grid pattern

    @property
    def display_name(self) -> str:
        return self.name or self.label or self.automation_id or ""

    def identity(self) -> tuple:
        """Semantic identity used to re-locate an element in a newer snapshot."""
        return (self.role, _norm(self.name), self.automation_id, _norm(self.label))

    def to_prompt(self) -> str:
        bits = [f"[{self.ref}] {self.role}"]
        if self.name:
            bits.append(f"\"{self.name[:80]}\"")
        elif self.label:
            bits.append(f"(label \"{self.label[:60]}\")")
        if self.automation_id and not self.automation_id.isdigit():
            bits.append(f"id={self.automation_id[:40]}")
        if self.is_password:
            bits.append("PASSWORD-FIELD")
        elif self.value not in (None, "") and self.role not in ("Button",):
            bits.append(f"value=\"{_clip(self.value, 160)}\"")
        if self.toggle_state:
            bits.append(f"toggle={self.toggle_state}")
        if self.selected:
            bits.append("selected")
        if self.expanded is not None:
            bits.append("expanded" if self.expanded else "collapsed")
        if not self.enabled:
            bits.append("DISABLED")
        if self.read_only:
            bits.append("read-only")
        if self.focused:
            bits.append("FOCUSED")
        if self.offscreen:
            bits.append("offscreen")
        return "  " * min(self.depth, 6) + " ".join(bits)

    def to_dict(self) -> dict:
        return {"ref": self.ref, "role": self.role, "name": self.name, "automation_id": self.automation_id,
                "value": None if self.is_password else self.value, "enabled": self.enabled,
                "focused": self.focused, "is_password": self.is_password, "patterns": list(self.patterns),
                "label": self.label}


@dataclass
class UISnapshot:
    snapshot_id: str
    window: WindowInfo
    elements: list[UIElement] = field(default_factory=list)
    dialogs: list[WindowInfo] = field(default_factory=list)       # modal/owned windows on top of this one
    truncated: bool = False
    element_cap_notes: list[str] = field(default_factory=list)
    focused_ref: Optional[str] = None
    foreground_handle: Optional[int] = None
    read_ms: float = 0.0

    def element(self, ref: str) -> Optional[UIElement]:
        for e in self.elements:
            if e.ref == ref:
                return e
        return None

    @property
    def texts(self) -> list[str]:
        out = []
        for e in self.elements:
            if e.role in ("Text", "ListItem", "DataItem", "TreeItem", "Document", "StatusBar", "Hyperlink",
                          "Header", "HeaderItem", "TitleBar", "Group", "Pane") and e.name:
                out.append(e.name)
            if e.role in ("Document", "Edit") and e.value and not e.is_password:
                out.append(e.value)
        return out

    def all_text(self) -> str:
        return "\n".join(dict.fromkeys(t.strip() for t in self.texts if t and t.strip()))

    def contains_text(self, needle: str) -> bool:
        n = _norm(needle)
        if not n:
            return False
        hay = _norm(self.window.title + " " + " ".join(
            (e.name or "") + " " + ("" if e.is_password else (e.value or "")) for e in self.elements))
        return n in hay

    @property
    def fingerprint(self) -> str:
        """Changes whenever names, values, states or the dialog stack change."""
        h = hashlib.sha256()
        h.update(self.window.title.encode("utf-8", "ignore"))
        for d in self.dialogs:
            h.update(f"D:{d.handle}:{d.title}".encode("utf-8", "ignore"))
        for e in self.elements:
            h.update(f"{e.role}|{e.name}|{'' if e.is_password else (e.value or '')}|{e.enabled}|{e.toggle_state}|"
                     f"{e.selected}|{e.expanded}".encode("utf-8", "ignore"))
        return h.hexdigest()[:24]

    @property
    def progress_key(self) -> str:
        """Coarse state for loop detection: window + dialogs + editable values (not volatile text)."""
        parts = [self.window.title, *(d.title for d in self.dialogs)]
        parts += [f"{e.name}={e.value}" for e in self.elements
                  if e.role in ("Edit", "ComboBox", "DataItem", "Document") and e.value and not e.is_password]
        parts += [e.name for e in self.elements if e.role in ("ListItem",)][:30]
        return hashlib.sha256("|".join(parts).encode("utf-8", "ignore")).hexdigest()[:20]

    def accessibility_quality(self) -> str:
        """'good' when the window exposes named, actionable controls; 'poor' when it is a blank surface
        (custom-drawn UI, games, some Electron/Java apps) that cannot be operated semantically."""
        actionable = [e for e in self.elements if e.patterns and e.role not in ("TitleBar", "MenuBar", "ScrollBar")
                      and e.name not in ("Minimize", "Maximize", "Close", "Restore", "System")]
        named = [e for e in actionable if e.display_name]
        if named and len([e for e in self.elements if e.display_name]) >= 2:
            return "good"
        if actionable:
            return "limited"
        return "poor"

    def to_prompt(self, max_elements: int = 160) -> str:
        lines = [f"WINDOW {self.window.label()} handle={self.window.handle}"]
        if self.dialogs:
            lines.append("OPEN DIALOGS ON TOP: " + "; ".join(d.label() for d in self.dialogs))
        skip = {"Minimize", "Maximize", "Close", "Restore", "System"}
        cands = [e for e in self.elements if not (e.role in ("TitleBar", "MenuBar") or
                                                  (e.role in ("Button", "MenuItem") and e.name in skip and e.depth <= 2))]
        if len(cands) > max_elements:
            # Too many controls (e.g. a ribbon): keep the content the task works on — fields, documents, grid
            # cells, list items, the focused control — and fill the rest in tree order.
            content = {"Edit", "Document", "DataItem", "ListItem", "ComboBox", "TreeItem", "CheckBox", "RadioButton"}
            first = [id(e) for e in cands if e.focused or (e.role in content and (e.value or e.name))]
            keep = set(first[: int(max_elements * 0.7)])
            for e in cands:
                if len(keep) >= max_elements:
                    break
                keep.add(id(e))
            picked = [e for e in cands if id(e) in keep]
        else:
            picked = cands
        for e in picked:
            lines.append(e.to_prompt())
        if len(picked) < len(cands):
            lines.append(f"… {len(cands) - len(picked)} more controls not shown")
        if self.truncated:
            lines.append("(the accessibility tree was large; only the first part was read)")
        lines.extend(self.element_cap_notes[:5])
        return "\n".join(lines)

    def summary(self) -> dict:
        return {"window": self.window.to_dict(), "elements": len(self.elements),
                "dialogs": [d.to_dict() for d in self.dialogs], "quality": self.accessibility_quality(),
                "read_ms": round(self.read_ms, 1)}


@dataclass
class AppInfo:
    """An application discovered on this PC (never from a hardcoded catalog)."""
    app_id: str
    name: str
    path: str = ""                       # executable or shortcut target
    source: str = ""                     # start_menu | app_paths | file_association | running | directact_practice
    capabilities: list[str] = field(default_factory=list)   # e.g. open:.pdf, protocol:mailto, email, text_editing
    running: bool = False
    window_titles: list[str] = field(default_factory=list)
    process_ids: list[int] = field(default_factory=list)
    launch_args: list[str] = field(default_factory=list)    # fixed args (practice apps only)
    description: str = ""

    def to_dict(self) -> dict:
        return {"app_id": self.app_id, "name": self.name, "path": self.path, "source": self.source,
                "capabilities": list(self.capabilities), "running": self.running,
                "window_titles": self.window_titles[:5], "description": self.description}


class DesktopAdapter(ABC):
    """Platform adapter. Every method is async and safe to call from the event loop."""

    platform: str = "unknown"

    @abstractmethod
    async def available(self) -> tuple[bool, str]: ...

    @abstractmethod
    async def list_windows(self, include_owned: bool = True) -> list[WindowInfo]: ...

    @abstractmethod
    async def foreground_window(self) -> Optional[WindowInfo]: ...

    @abstractmethod
    async def snapshot(self, handle: int, max_elements: int = 350) -> UISnapshot: ...

    @abstractmethod
    async def invoke(self, snap: UISnapshot, ref: str) -> str: ...

    @abstractmethod
    async def set_value(self, snap: UISnapshot, ref: str, text: str) -> str: ...

    @abstractmethod
    async def get_value(self, snap: UISnapshot, ref: str) -> Optional[str]: ...

    async def document_text(self, snap: UISnapshot, ref: str, max_chars: int = 20000) -> Optional[str]:
        return None

    async def select_element(self, snap: UISnapshot, ref: str) -> None:
        raise DesktopError(DesktopErrorKind.NOT_SUPPORTED, "Selecting items is not supported here.")

    @abstractmethod
    async def toggle(self, snap: UISnapshot, ref: str, checked: bool) -> str: ...

    @abstractmethod
    async def select(self, snap: UISnapshot, ref: str, item: Optional[str]) -> str: ...

    @abstractmethod
    async def expand(self, snap: UISnapshot, ref: str, expand: bool = True) -> str: ...

    @abstractmethod
    async def scroll(self, snap: UISnapshot, ref: Optional[str], direction: str) -> str: ...

    @abstractmethod
    async def focus_element(self, snap: UISnapshot, ref: str) -> None: ...

    @abstractmethod
    async def focus_window(self, handle: int) -> bool: ...

    @abstractmethod
    async def send_keys(self, handle: int, keys: str) -> None:
        """Keyboard input into ``handle``. Must verify that ``handle`` is the foreground window first."""

    @abstractmethod
    async def element_alive(self, snap: UISnapshot, ref: str) -> bool: ...

    @abstractmethod
    async def launch(self, path: str, args: list[str]) -> int: ...

    @abstractmethod
    async def open_with_default(self, path: str) -> None: ...

    @abstractmethod
    async def close_window(self, handle: int) -> bool: ...

    @abstractmethod
    async def capture_window(self, handle: int) -> Optional[bytes]: ...


class UnsupportedPlatformAdapter(DesktopAdapter):
    """Used on platforms without an implemented adapter: every call explains the limitation."""

    def __init__(self, platform: str, reason: str = "") -> None:
        self.platform = platform
        self.reason = reason or (f"Desktop automation is not implemented for {platform} yet. Only Windows "
                                 "(UI Automation) is supported.")

    async def available(self) -> tuple[bool, str]:
        return False, self.reason

    def _no(self, *_a, **_k):
        raise DesktopError(DesktopErrorKind.UNSUPPORTED_PLATFORM, self.reason)

    async def list_windows(self, include_owned: bool = True): self._no()
    async def foreground_window(self): self._no()
    async def snapshot(self, handle, max_elements=350): self._no()
    async def invoke(self, snap, ref): self._no()
    async def set_value(self, snap, ref, text): self._no()
    async def get_value(self, snap, ref): self._no()
    async def toggle(self, snap, ref, checked): self._no()
    async def select(self, snap, ref, item): self._no()
    async def expand(self, snap, ref, expand=True): self._no()
    async def scroll(self, snap, ref, direction): self._no()
    async def focus_element(self, snap, ref): self._no()
    async def focus_window(self, handle): self._no()
    async def send_keys(self, handle, keys): self._no()
    async def element_alive(self, snap, ref): self._no()
    async def launch(self, path, args): self._no()
    async def open_with_default(self, path): self._no()
    async def close_window(self, handle): self._no()
    async def capture_window(self, handle): self._no()


# ── helpers ──────────────────────────────────────────────────────────────────

def _norm(text: Any) -> str:
    return " ".join(re.findall(r"\w+", str(text or "").lower()))


def _clip(text: str, n: int) -> str:
    t = " ".join(str(text).split())
    return t if len(t) <= n else t[: n - 1] + "…"


def norm(text: Any) -> str:
    return _norm(text)
