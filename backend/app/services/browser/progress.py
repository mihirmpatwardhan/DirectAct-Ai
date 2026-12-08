"""
Execution progress monitor — loop, oscillation and stagnation detection
=======================================================================
Generic (no site knowledge). The agent tells the monitor every action it executed, as a *semantic*
key (what kind of action, on which element by role + accessible name, with which value) together with the
coarse page state before and after (``PageSnapshot.progress_key``: URL, headings, open dialog, form values).

Why semantic keys: element refs ("e12") are renumbered on every page read, and the raw page text changes
all the time (carousels, timers, live prices). The earlier guard compared refs + a hash of the page text,
so "type Pune into From" was never recognised as the same action twice and every action looked like it
"changed the page" — the RedBus-style loop (select source, select destination, select source again …) ran
until the step budget was gone.

The monitor reports three situations:
  * repeat      — the same semantic action executed again and again (≥3 times in the recent window)
  * oscillation — a short cycle of actions repeating (A B A B …, A B C A B C …)
  * stagnation  — many actions in a row without reaching any page state not seen before
It also says whether recent steps made real progress (used to extend the step budget automatically
instead of asking the user while the task is clearly moving forward).
"""
from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Optional

# Actions that only look around; they may repeat a bit more before it counts as a loop.
_PASSIVE = frozenset({"scroll", "read", "wait", "read_document", "media"})
_IGNORED = frozenset({"done", "fail", "ask_user"})


def _norm(text: str, limit: int = 60) -> str:
    return " ".join(re.findall(r"\w+", (text or "").lower()))[:limit]


def semantic_key(action: Any, snap: Any) -> str:
    """Identity of an action independent of element numbering: kind + element role/name + value."""
    kind = getattr(action, "action", "")
    el = None
    ref = getattr(action, "ref", None)
    if ref and snap is not None:
        try:
            el = snap.element(ref)
        except Exception:
            el = None
    target = ""
    if el is not None:
        target = f"{el.role}:{_norm(el.name)}:{_norm(str(el.attrs.get('field') or ''), 30)}"
    elif ref:
        target = f"ref:{ref}"
    value = ""
    if kind == "type":
        value = _norm(getattr(action, "text", ""), 80)
    elif kind == "select":
        value = _norm(getattr(action, "option", ""))
    elif kind == "check":
        value = str(getattr(action, "checked", True))
    elif kind in ("navigate", "new_tab", "read_document"):
        value = (getattr(action, "url", "") or "").split("#", 1)[0][:200]
    elif kind == "press":
        value = getattr(action, "key", "")
    elif kind == "scroll":
        value = getattr(action, "direction", "")
    elif kind == "fill_form":
        parts = []
        for f in getattr(action, "fields", [])[:12]:
            fe = snap.element(f.ref) if snap is not None else None
            parts.append(f"{_norm(fe.name if fe else f.ref, 30)}={_norm(f.value or f.option or str(f.checked), 40)}")
        value = ";".join(sorted(parts))
    elif kind == "switch_tab":
        value = str(getattr(action, "index", ""))
    return f"{kind}|{target}|{value}"


@dataclass
class _Entry:
    key: str
    label: str
    before: str
    after: str
    ok: bool
    new_state: bool


@dataclass
class LoopFinding:
    kind: str                 # "repeat" | "oscillation" | "stagnation"
    detail: str               # human-readable diagnosis
    keys: list[str] = field(default_factory=list)   # semantic keys involved (blocked for a while)


class ProgressMonitor:
    def __init__(self, window: int = 10, repeat_limit: int = 3, passive_repeat_limit: int = 6,
                 stagnation_limit: int = 8) -> None:
        self.window = window
        self.repeat_limit = repeat_limit
        self.passive_repeat_limit = passive_repeat_limit
        self.stagnation_limit = stagnation_limit
        self.entries: deque[_Entry] = deque(maxlen=60)
        self.seen_states: set[str] = set()
        self.blocked: dict[str, int] = {}          # semantic key → steps it stays blocked
        self.findings = 0
        self.last_new_state_step = 0
        self.steps = 0

    # ── recording ────────────────────────────────────────────────────────────
    def observe_state(self, progress_key: str) -> bool:
        """Register a page state; True when it was never seen before in this task."""
        if progress_key in self.seen_states:
            return False
        self.seen_states.add(progress_key)
        self.last_new_state_step = self.steps
        return True

    def record(self, key: str, label: str, before: str, after: str, ok: bool) -> None:
        self.steps += 1
        self.observe_state(before)
        new_state = self.observe_state(after)
        self.entries.append(_Entry(key, label, before, after, ok, new_state))
        for k in list(self.blocked):
            self.blocked[k] -= 1
            if self.blocked[k] <= 0:
                del self.blocked[k]

    def is_blocked(self, key: str) -> bool:
        return key in self.blocked

    def block(self, keys: list[str], steps: int = 6) -> None:
        for k in keys:
            self.blocked[k] = steps

    # ── analysis ─────────────────────────────────────────────────────────────
    def recent_progress(self, steps: int = 10) -> bool:
        """Did the last ``steps`` executed actions reach a page state not seen before?"""
        recent = list(self.entries)[-steps:]
        return any(e.new_state for e in recent)

    def check(self) -> Optional[LoopFinding]:
        recent = [e for e in list(self.entries)[-self.window:] if not e.key.split("|", 1)[0] in _IGNORED]
        if not recent:
            return None
        last = recent[-1]
        kind = last.key.split("|", 1)[0]
        # Only repetitions that did not lead anywhere new count ("Next" → page 2 → "Next" → page 3 is progress).
        same = [e for e in recent if e.key == last.key and not e.new_state]
        limit = self.passive_repeat_limit if kind in _PASSIVE else self.repeat_limit
        if len(same) >= limit and not last.new_state:
            states = {e.after for e in same}
            return LoopFinding(
                "repeat",
                f"\"{last.label}\" was done {len(same)} times in the last {len(recent)} steps"
                + (" and the page ended in the same state each time" if len(states) == 1 else
                   " without reaching the goal"), [last.key])
        keys = [e.key for e in recent]
        for period in (2, 3):
            if len(keys) >= period * 2 + (1 if period == 2 else 0):
                tail = keys[-period * 2:]
                if tail[:period] == tail[period:] and len(set(tail[:period])) == period \
                        and not any(e.new_state for e in recent[-period:]):
                    labels = [e.label for e in recent[-period:]]
                    return LoopFinding("oscillation",
                                       "the same cycle of actions keeps repeating: " + " → ".join(labels),
                                       list(dict.fromkeys(tail)))
        since = self.steps - self.last_new_state_step
        if since >= self.stagnation_limit:
            labels = list(dict.fromkeys(e.label for e in recent[-self.stagnation_limit:]))
            return LoopFinding("stagnation",
                               f"{since} actions in a row did not reach any new page state "
                               f"(tried: {'; '.join(labels[:6])})",
                               [e.key for e in recent[-3:] if e.key.split('|', 1)[0] not in _PASSIVE])
        return None

    def reset_stagnation(self) -> None:
        self.last_new_state_step = self.steps
