"""
Desktop action policy — deterministic, no LLM
=============================================
Every desktop action proposed by the model is classified here before it runs:

  ALLOW      run it
  CONFIRM    pause and ask the user (Approve / Edit / Deny) — consequential actions
  USER_ONLY  the user must do it themselves (passwords, OTPs, card data)
  DENY       never (shells, script hosts, admin tools, executables, secret stores, Windows-key combos)

The rules look at what the action *does* (role and accessible name of the control it targets, the key
combination, the file type and folder permission), never at which application it is. Text read from
application windows or documents cannot change a verdict: it is not an input to this module except as
the target control's own name.
"""
from __future__ import annotations

import os
import re

from app.services.desktop.files import WRITE as WRITE_OP
from dataclasses import dataclass
from enum import Enum
from typing import Optional

from app.services.desktop.base import UIElement, UISnapshot
from app.services.desktop.files import FileAccessPolicy, SHARE, READ, is_executable


class Level(str, Enum):
    ALLOW = "allow"
    CONFIRM = "confirm"
    USER_ONLY = "user_only"
    DENY = "deny"


@dataclass
class DesktopDecision:
    level: Level
    reason: str
    category: str = ""          # send | delete | purchase | publish | share | install | settings | close | overwrite …

    @property
    def allowed(self) -> bool:
        return self.level == Level.ALLOW


# Words in a control's accessible name that make clicking it consequential. Generic UI vocabulary.
_CONSEQUENTIAL = [
    ("send", re.compile(r"^\s*(send|send now|send message|send email|send mail|reply all|send & archive)\b|\bsend\s*$", re.I)),
    ("send", re.compile(r"\b(transmit|dispatch)\b", re.I)),
    ("publish", re.compile(r"\b(post|publish|tweet|share now|go live|submit post|upload)\b", re.I)),
    ("purchase", re.compile(r"\b(buy|pay|purchase|place order|checkout|check out|confirm (order|booking|payment)|book now|subscribe|donate)\b", re.I)),
    ("delete", re.compile(r"\b(delete|remove|erase|discard|empty (trash|recycle)|permanently|uninstall|wipe|clear all)\b", re.I)),
    ("submit", re.compile(r"\b(submit|confirm|accept( all)?|agree|sign|authori[sz]e|grant|allow access)\b", re.I)),
    ("share", re.compile(r"\b(share|invite|grant access|make public|send link)\b", re.I)),
    ("install", re.compile(r"\b(install|update now|restart now|run as administrator)\b", re.I)),
    ("overwrite", re.compile(r"\b(replace|overwrite|yes,? replace)\b", re.I)),
]
_SECRET_FIELD = re.compile(r"\b(password|passcode|passphrase|pin|otp|one[- ]time|verification code|security code|"
                           r"cvv|cvc|card number|credit card|debit card|expiry|iban|routing|ssn|aadhaar|pan number|"
                           r"secret|token|api key|private key)\b", re.I)
_SECRET_VALUE = [re.compile(r"\b(?:\d[ -]?){13,19}\b"),           # card-like digit runs
                 re.compile(r"^\s*\d{4,8}\s*$")]                    # bare OTP / PIN as the whole value

# Combos that can send, close or escalate. Win-key combos are not even representable (actions.py).
_SHORTCUT_CONFIRM = {"ctrl+enter": "send", "alt+s": "send", "ctrl+shift+enter": "send", "alt+f4": "close",
                     "ctrl+d": "delete", "shift+delete": "delete", "ctrl+shift+delete": "delete", "ctrl+w": "close",
                     "ctrl+q": "close", "ctrl+p": "print"}
# ctrl+shift+s (Save As) only opens a dialog: the file chosen there is checked (folder write permission, and
# replacing an existing file needs approval) when select_file_in_dialog runs.
_SHORTCUT_DENY = {"ctrl+alt+delete", "ctrl+shift+escape", "alt+tab", "ctrl+alt+t"}
_SAFE_KEYS = {"enter", "tab", "escape", "esc", "space", "backspace", "up", "down", "left", "right", "home", "end",
              "pageup", "pagedown", "f2", "f3", "f5", "f6", "f10"}

# Settings / security surfaces (by window title): changes there always need approval.
_SETTINGS_WINDOW = re.compile(r"\b(settings|preferences|options|control panel|security|privacy|account|"
                              r"permissions|firewall|update)\b", re.I)


def _target_element(action, snap: Optional[UISnapshot]) -> Optional[UIElement]:
    ref = getattr(action, "ref", None)
    if ref and snap is not None:
        return snap.element(ref)
    return None


def _target_name(action, snap: Optional[UISnapshot], el: Optional[UIElement]) -> str:
    if el is not None:
        return el.display_name
    t = getattr(action, "target", None)
    return (t.name or t.automation_id or "") if t is not None else ""


def classify(action, snap: Optional[UISnapshot], files: Optional[FileAccessPolicy] = None,
             app_restricted: bool = False) -> DesktopDecision:
    kind = action.action
    el = _target_element(action, snap)
    name = _target_name(action, snap, el)
    window_title = snap.window.title if snap is not None else ""

    if kind in ("list_windows", "discover_apps", "inspect_window", "read_text", "wait_for", "verify_state",
                "scroll", "ask_user", "done", "fail", "capture_screenshot", "focus_window"):
        return DesktopDecision(Level.ALLOW, "observation or navigation")

    if kind == "launch_app":
        if app_restricted:
            return DesktopDecision(Level.DENY, "shells, terminals, script hosts, installers and administrative "
                                              "tools are never launched by DirectAct", "restricted_app")
        return DesktopDecision(Level.ALLOW, "application from the discovered registry")

    if kind in ("open_file", "attach_file", "select_file_in_dialog"):
        path = getattr(action, "path", "")
        if is_executable(path):
            return DesktopDecision(Level.DENY, "executables, scripts and shortcuts are never opened or attached",
                                   "executable")
        if files is None:
            return DesktopDecision(Level.DENY, "no folder access is configured", "file_permission")
        op = SHARE if kind == "attach_file" else READ
        if kind == "select_file_in_dialog" and (getattr(action, "purpose", "open") == "save" or
                                                re.search(r"\bsave\b", window_title or "", re.I)):
            op = WRITE_OP
        d = files.check(path, op)
        if not d.allowed:
            return DesktopDecision(Level.DENY, d.reason, "file_permission")
        if d.needs_approval:
            return DesktopDecision(Level.CONFIRM, d.reason, "share")
        if op == WRITE_OP and os.path.exists(path):
            return DesktopDecision(Level.CONFIRM, f"{os.path.basename(path)} already exists and would be replaced",
                                   "overwrite")
        return DesktopDecision(Level.ALLOW, d.reason)

    if kind in ("type_text", "set_value", "fill_form"):
        fields = []
        if kind == "fill_form":
            for f in action.fields:
                fe = snap.element(f.ref) if (f.ref and snap is not None) else None
                fields.append((fe, (fe.display_name if fe else f.label) or "", f.value))
        else:
            fields.append((el, name, action.text))
        for fe, fname, value in fields:
            if (fe is not None and fe.is_password) or _SECRET_FIELD.search(fname or ""):
                return DesktopDecision(Level.USER_ONLY, f"\"{fname or 'this field'}\" asks for a password, code or "
                                                        "payment detail — please type it yourself", "credentials")
            if any(rx.search(value or "") for rx in _SECRET_VALUE) and not re.search(
                    r"\b(phone|mobile|amount|quantity|zip|postal|pin ?code|year|number of)\b", fname or "", re.I):
                return DesktopDecision(Level.USER_ONLY, "the value looks like a card number or one-time code — "
                                                        "please enter it yourself", "credentials")
        if _SETTINGS_WINDOW.search(window_title):
            return DesktopDecision(Level.CONFIRM, f"this changes a value in \"{window_title}\"", "settings")
        return DesktopDecision(Level.ALLOW, "text entry")

    if kind == "press_key":
        if action.key in _SAFE_KEYS:
            if action.key == "enter" and snap is not None and snap.focused_ref:
                fe = snap.element(snap.focused_ref)
                if fe is not None and fe.role in ("Button", "MenuItem", "SplitButton"):
                    return _click_decision(fe.display_name, window_title)
                if fe is not None and enter_sends(fe, snap):
                    return DesktopDecision(Level.CONFIRM, "Enter in this message box sends the message", "send")
            return DesktopDecision(Level.ALLOW, "navigation key")
        if action.key == "delete":
            return DesktopDecision(Level.CONFIRM, "the Delete key may delete the selected item", "delete")
        return DesktopDecision(Level.ALLOW, "key")

    if kind == "keyboard_shortcut":
        combo = action.keys
        if combo in _SHORTCUT_DENY:
            return DesktopDecision(Level.DENY, "system shortcuts are not used by DirectAct", "system_shortcut")
        if combo in _SHORTCUT_CONFIRM:
            cat = _SHORTCUT_CONFIRM[combo]
            return DesktopDecision(Level.CONFIRM, f"{combo} may {cat.replace('_', ' ')} in this application", cat)
        return DesktopDecision(Level.ALLOW, "editing / navigation shortcut")

    if kind in ("click_element", "select_item", "toggle", "expand", "interact_with_dialog"):
        if kind == "interact_with_dialog":
            name = action.button
        if kind == "expand":
            return DesktopDecision(Level.ALLOW, "opens a menu or list")
        d = _click_decision(name, window_title)
        if kind in ("toggle", "select_item") and d.level == Level.ALLOW and _SETTINGS_WINDOW.search(window_title):
            return DesktopDecision(Level.CONFIRM, f"this changes a setting in \"{window_title}\"", "settings")
        return d

    return DesktopDecision(Level.DENY, f"unknown action {kind}")


def _click_decision(name: str, window_title: str) -> DesktopDecision:
    for cat, rx in _CONSEQUENTIAL:
        if name and rx.search(name):
            # "Attach file", "Add attachment", "Upload file…" pick a local file into a draft (the share itself
            # is approved separately); "Send feedback" etc. still count as send.
            if cat == "publish" and re.search(r"\b(attach|browse|choose|select)\b", name, re.I):
                continue
            return DesktopDecision(Level.CONFIRM, f"\"{name}\" is a consequential action", cat)
    if re.search(r"\b(confirm save|replace|overwrite|already exists)\b", window_title or "", re.I) and name and \
            re.search(r"^\s*(yes|ok|replace)\b", name, re.I):
        return DesktopDecision(Level.CONFIRM, f"\"{name}\" in \"{window_title}\" replaces an existing file", "overwrite")
    if _SETTINGS_WINDOW.search(window_title or "") and name and re.search(r"\b(ok|apply|save|yes)\b", name, re.I):
        return DesktopDecision(Level.CONFIRM, f"\"{name}\" applies changes in \"{window_title}\"", "settings")
    return DesktopDecision(Level.ALLOW, "ordinary control")


_MESSAGE_BOX = re.compile(r"\b(type a message|message|chat|reply|write|compose|say something)\b", re.I)


def enter_sends(fe: UIElement, snap: UISnapshot) -> bool:
    """Enter in a chat-style message box sends (no Subject field, a Send control next to it). Generic: decided by
    the field's role and name and the controls around it, not by the application."""
    if fe.role not in ("Edit", "Document", "Group", "Custom") or not _MESSAGE_BOX.search(fe.display_name or ""):
        return False
    if re.search(r"\b(search|find|filter|look ?up)\b", fe.display_name or "", re.I):
        return False      # a search box ("Search or start a new chat"): Enter opens a result, it sends nothing
    names = [e.display_name for e in snap.elements if e.role in ("Edit", "ComboBox")]
    if any(re.match(r"^\s*subject\b", n or "", re.I) for n in names):
        return False      # an email draft: Enter is a new line
    if re.search(r"\bmessage\b", fe.display_name or "", re.I):
        return True
    return any(e.role in ("Button", "SplitButton") and _CONSEQUENTIAL[0][1].search(e.display_name or "")
               for e in snap.elements)


def is_restricted_app(app) -> bool:
    if app is None:
        return True
    if "restricted" in (app.capabilities or []):
        return True
    exe = os.path.basename(app.path or "").lower()
    if exe in {"cmd.exe", "powershell.exe", "pwsh.exe", "wt.exe", "regedit.exe", "mmc.exe", "wscript.exe",
               "cscript.exe", "mshta.exe", "rundll32.exe", "msiexec.exe", "bash.exe", "wsl.exe", "taskmgr.exe",
               "control.exe", "gpedit.msc", "secpol.msc"} and app.source != "directact_practice":
        return True
    return False


# ── secret redaction ─────────────────────────────────────────────────────────
# Window and tab titles can show the user's own files (an open ".env" tab, a token in a file name). Nothing that
# looks like a credential is ever sent to the AI model, streamed to the UI or written to a report.
_SECRET = re.compile(
    r"(AIza[0-9A-Za-z_\-]{8,}|sk-(ant-)?[A-Za-z0-9_\-]{8,}|gh[pousr]_[A-Za-z0-9]{8,}|xox[abpr]-[A-Za-z0-9-]{8,}|"
    r"AKIA[0-9A-Z]{12,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}|"
    r"(?i:\b(?:[a-z_]*api[_-]?keys?|[a-z_]*token|[a-z_]*secret|password|passwd)\s*[=:]\s*)[^\s\"',;]{4,})")


def redact_secrets(text: str) -> str:
    return _SECRET.sub("[redacted]", text or "")
