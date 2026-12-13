"""
Typed desktop action vocabulary
===============================
The AI planner proposes exactly one of these per step as JSON. Anything else fails Pydantic validation
and is treated as an invalid model output. There is no action that runs a command, a script or a shell:
applications are launched only from the discovered capability registry, files are opened only from
authorized folders, and every action passes the desktop policy (``policy.py``) before it runs.

Targets are snapshot refs (``d12``) or a semantic selector ``{"name", "role", "automation_id"}`` that the
executor resolves against the live accessibility tree. There are no coordinates.
"""
from __future__ import annotations

import re
from typing import Annotated, Literal, Optional, Union

from pydantic import BaseModel, Field, TypeAdapter, field_validator, model_validator

_REF = r"^d\d{1,5}$"

# Keys the planner may press. Modifier combos are checked by the policy (send/close shortcuts need approval).
ALLOWED_KEYS = frozenset({
    "enter", "tab", "escape", "esc", "space", "backspace", "delete", "up", "down", "left", "right", "home", "end",
    "pageup", "pagedown", "f2", "f3", "f5", "f6", "f10", "f12",
})
_MODIFIERS = frozenset({"ctrl", "alt", "shift"})


class Target(BaseModel):
    name: Optional[str] = Field(default=None, max_length=200)
    role: Optional[str] = Field(default=None, max_length=40)
    automation_id: Optional[str] = Field(default=None, max_length=200)
    model_config = {"extra": "ignore"}

    @model_validator(mode="after")
    def _some(self):
        if not (self.name or self.automation_id):
            raise ValueError("a target needs a name or an automation_id")
        return self

    def describe(self) -> str:
        bits = [f"\"{self.name}\"" if self.name else "", self.role or "", f"id={self.automation_id}" if self.automation_id else ""]
        return " ".join(b for b in bits if b)


class _Base(BaseModel):
    reason: str = Field(default="", max_length=1000)
    model_config = {"extra": "ignore"}

    @field_validator("reason", mode="before")
    @classmethod
    def _short(cls, v):
        return str(v or "")[:1000]


class _Targeted(_Base):
    ref: Optional[str] = Field(default=None, pattern=_REF)
    target: Optional[Target] = None

    @model_validator(mode="before")
    @classmethod
    def _coerce(cls, v):
        if isinstance(v, dict):
            t = v.get("target")
            if isinstance(t, str):
                v = {**v, "target": {"name": t}}
            if v.get("ref") in ("", None) and "element" in v and isinstance(v["element"], str):
                el = v["element"]
                v = {**v, ("ref" if re.match(_REF, el) else "target"): (el if re.match(_REF, el) else {"name": el})}
        return v

    @model_validator(mode="after")
    def _has_target(self):
        if not self.ref and self.target is None:
            raise ValueError("ref or target is required")
        return self


class ListWindows(_Base):
    action: Literal["list_windows"]


class DiscoverApps(_Base):
    action: Literal["discover_apps"]
    capability: Optional[str] = Field(default=None, max_length=60)


class LaunchApp(_Base):
    action: Literal["launch_app"]
    app_id: str = Field(min_length=1, max_length=500)


class OpenFile(_Base):
    action: Literal["open_file"]
    path: str = Field(min_length=1, max_length=1000)


class FocusWindow(_Base):
    action: Literal["focus_window"]
    title: Optional[str] = Field(default=None, max_length=300)
    handle: Optional[int] = None

    @model_validator(mode="after")
    def _one(self):
        if not self.title and not self.handle:
            raise ValueError("title or handle is required")
        return self


class InspectWindow(_Base):
    action: Literal["inspect_window"]


class ClickElement(_Targeted):
    action: Literal["click_element"]


class SetValue(_Targeted):
    action: Literal["set_value"]
    text: str = Field(max_length=20000)


class TypeText(_Targeted):
    """Type into a field. Uses the accessibility value first; keyboard only with focus verification."""
    action: Literal["type_text"]
    text: str = Field(max_length=20000)
    append: bool = False


class FormField(BaseModel):
    label: Optional[str] = Field(default=None, max_length=200)
    ref: Optional[str] = Field(default=None, pattern=_REF)
    value: str = Field(max_length=20000)
    model_config = {"extra": "ignore"}

    @model_validator(mode="after")
    def _one(self):
        if not self.label and not self.ref:
            raise ValueError("each field needs a label or ref")
        return self


class FillForm(_Base):
    action: Literal["fill_form"]
    fields: list[FormField] = Field(min_length=1, max_length=25)


class PressKey(_Base):
    action: Literal["press_key"]
    key: str = Field(min_length=1, max_length=40)

    @field_validator("key")
    @classmethod
    def _key(cls, v: str) -> str:
        k = v.strip().lower()
        if k not in ALLOWED_KEYS:
            raise ValueError(f"key must be one of {sorted(ALLOWED_KEYS)}")
        return k


class KeyboardShortcut(_Base):
    action: Literal["keyboard_shortcut"]
    keys: str = Field(min_length=3, max_length=40, description="e.g. ctrl+s, ctrl+shift+n")

    @field_validator("keys")
    @classmethod
    def _combo(cls, v: str) -> str:
        parts = [p.strip().lower() for p in v.replace(" ", "").split("+") if p.strip()]
        if len(parts) < 2 or not all(p in _MODIFIERS for p in parts[:-1]):
            raise ValueError("a shortcut is modifiers + one key, e.g. ctrl+s")
        last = parts[-1]
        if not (len(last) == 1 and last.isalnum()) and last not in ALLOWED_KEYS:
            raise ValueError("unsupported key in shortcut")
        return "+".join(parts)


class Scroll(_Base):
    action: Literal["scroll"]
    direction: Literal["up", "down", "left", "right"] = "down"
    ref: Optional[str] = Field(default=None, pattern=_REF)


class SelectItem(_Targeted):
    action: Literal["select_item"]
    item: Optional[str] = Field(default=None, max_length=300)


class Toggle(_Targeted):
    action: Literal["toggle"]
    checked: bool = True


class ExpandElement(_Targeted):
    action: Literal["expand"]
    expand: bool = True


class AttachFile(_Base):
    """Generic attachment workflow: attachment control → file dialog → select → verify in the window."""
    action: Literal["attach_file"]
    path: str = Field(min_length=1, max_length=1000)
    ref: Optional[str] = Field(default=None, pattern=_REF)
    target: Optional[Target] = None


class SelectFileInDialog(_Base):
    action: Literal["select_file_in_dialog"]
    path: str = Field(min_length=1, max_length=1000)
    purpose: Literal["open", "save"] = "open"


class InteractWithDialog(_Base):
    action: Literal["interact_with_dialog"]
    button: str = Field(min_length=1, max_length=100)


class ReadText(_Base):
    action: Literal["read_text"]
    ref: Optional[str] = Field(default=None, pattern=_REF)


class WaitFor(_Base):
    action: Literal["wait_for"]
    text: Optional[str] = Field(default=None, max_length=300)
    target: Optional[Target] = None
    gone: bool = False
    seconds: float = Field(default=8.0, ge=0.5, le=30)


class VerifyState(_Base):
    action: Literal["verify_state"]
    expect_text: list[str] = Field(default_factory=list, max_length=10)
    expect_absent: list[str] = Field(default_factory=list, max_length=10)


class CaptureScreenshot(_Base):
    action: Literal["capture_screenshot"]


class AskUser(_Base):
    action: Literal["ask_user"]
    question: str = Field(min_length=3, max_length=1000)
    options: list[str] = Field(default_factory=list, max_length=8)


class Done(_Base):
    action: Literal["done"]
    summary: str = Field(min_length=1, max_length=4000)
    # exact texts visible in the CURRENT window that prove the result (checked by the system, not trusted)
    evidence_text: list[str] = Field(default_factory=list, max_length=4)

    @field_validator("evidence_text", mode="before")
    @classmethod
    def _ev(cls, v):
        if isinstance(v, str):
            v = [v]
        return [str(x)[:200] for x in (v or []) if str(x).strip()][:4]


class Fail(_Base):
    action: Literal["fail"]
    summary: str = Field(min_length=1, max_length=2000)


DesktopAction = Annotated[Union[
    ListWindows, DiscoverApps, LaunchApp, OpenFile, FocusWindow, InspectWindow, ClickElement, SetValue, TypeText,
    FillForm, PressKey, KeyboardShortcut, Scroll, SelectItem, Toggle, ExpandElement, AttachFile, SelectFileInDialog,
    InteractWithDialog, ReadText, WaitFor, VerifyState, CaptureScreenshot, AskUser, Done, Fail,
], Field(discriminator="action")]

_ADAPTER = TypeAdapter(DesktopAction)

ACTION_NAMES = sorted(m.model_fields["action"].annotation.__args__[0] for m in (
    ListWindows, DiscoverApps, LaunchApp, OpenFile, FocusWindow, InspectWindow, ClickElement, SetValue, TypeText,
    FillForm, PressKey, KeyboardShortcut, Scroll, SelectItem, Toggle, ExpandElement, AttachFile, SelectFileInDialog,
    InteractWithDialog, ReadText, WaitFor, VerifyState, CaptureScreenshot, AskUser, Done, Fail))

# Aliases the planner sometimes uses for the same thing.
_ALIASES = {"click": "click_element", "type": "type_text", "open_app": "launch_app", "focus": "focus_window",
            "press": "press_key", "shortcut": "keyboard_shortcut", "select": "select_item", "attach": "attach_file",
            "read": "read_text", "wait": "wait_for", "verify": "verify_state", "inspect": "inspect_window",
            "screenshot": "capture_screenshot", "ask": "ask_user", "finish": "done", "complete": "done"}


MAX_FOLLOW_UPS = 5


def split_follow_ups(raw) -> tuple[dict, list[dict]]:
    """A model answer may carry a short plan: the first action plus "then": [up to 5 more]. Returns the first
    action's JSON and the follow-ups (each still validated and policy-checked when its turn comes)."""
    if not isinstance(raw, dict):
        return raw, []
    data = raw.get("next_action") if isinstance(raw.get("next_action"), dict) else raw
    then = data.get("then") if isinstance(data, dict) else None
    if then is None and isinstance(raw.get("then"), list):
        then = raw.get("then")
    rest = [t for t in (then or []) if isinstance(t, dict)][:MAX_FOLLOW_UPS] if isinstance(then, list) else []
    first = {k: v for k, v in data.items() if k != "then"} if isinstance(data, dict) else data
    return first, rest


def parse_action(raw) -> DesktopAction:
    """Validate a model proposal into a typed action (raises ValueError with a readable message)."""
    if not isinstance(raw, dict):
        raise ValueError("the action must be a JSON object")
    data = dict(raw.get("next_action") or raw.get("action_json") or raw) if isinstance(
        raw.get("next_action") or raw.get("action_json"), dict) else dict(raw)
    name = str(data.get("action") or "").strip().lower()
    data["action"] = _ALIASES.get(name, name)
    try:
        return _ADAPTER.validate_python(data)
    except Exception as exc:
        msg = str(exc).split("\n")
        raise ValueError("; ".join(m.strip() for m in msg[:4] if m.strip())) from None


def action_label(action, snap=None) -> str:
    """Short human description for the timeline (never includes typed secrets)."""
    kind = action.action
    def tgt():
        if getattr(action, "ref", None) and snap is not None:
            el = snap.element(action.ref)
            if el is not None:
                return f"\"{el.display_name or el.role}\""
        t = getattr(action, "target", None)
        return t.describe() if t else (getattr(action, "ref", None) or "")
    if kind == "click_element":
        return f"click {tgt()}"
    if kind in ("type_text", "set_value"):
        text = action.text
        return f"type \"{text[:60]}{'…' if len(text) > 60 else ''}\" into {tgt()}"
    if kind == "fill_form":
        return "fill " + ", ".join(f"\"{(f.label or f.ref)}\"" for f in action.fields[:6])
    if kind == "launch_app":
        return f"open application {action.app_id.split(':', 1)[-1]}"
    if kind == "open_file":
        return f"open file {action.path.replace(chr(92), '/').rsplit('/', 1)[-1]}"
    if kind == "attach_file":
        return f"attach {action.path.replace(chr(92), '/').rsplit('/', 1)[-1]}"
    if kind == "select_file_in_dialog":
        return f"choose {action.path.replace(chr(92), '/').rsplit('/', 1)[-1]} in the file dialog"
    if kind == "interact_with_dialog":
        return f"press \"{action.button}\" in the dialog"
    if kind == "focus_window":
        return f"switch to window \"{action.title or action.handle}\""
    if kind == "press_key":
        return f"press {action.key}"
    if kind == "keyboard_shortcut":
        return f"press {action.keys}"
    if kind == "select_item":
        return f"select \"{action.item}\" in {tgt()}" if action.item else f"select {tgt()}"
    if kind == "toggle":
        return f"{'check' if action.checked else 'uncheck'} {tgt()}"
    if kind == "wait_for":
        return f"wait for \"{action.text or (action.target.describe() if action.target else '')}\""
    return kind.replace("_", " ")
