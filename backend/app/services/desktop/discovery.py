"""
Capability discovery — what this PC can actually do, found at run time
======================================================================
Nothing here is a list of "supported applications". The registry is rebuilt from the live system:

  1. Installed applications  — the Windows Start menu (``Get-StartApps``: classic and Store/UWP apps)
                               plus App Paths registrations.
  2. File-type handlers      — which application Windows opens for .pdf, .docx, .txt … and the mailto:
                               handler (AssocQueryString), i.e. the user's own defaults.
  3. Running applications    — current top-level windows (title, process) through the desktop adapter.
  4. DirectAct practice apps — the bundled offline practice mail client used for safe demos and tests.

Capabilities are *inferred* tags (``open:.pdf``, ``protocol:mailto``, ``email``, ``text_editing`` …) that
the route planner uses to rank candidate applications. Inference uses associations first and only then
generic words in the app's own name (``mail``, ``editor`` …). Whether an app can really do the job is
decided later by inspecting its live accessibility tree, never assumed.

Restricted tools (shells, terminals, registry/policy editors, admin consoles, installers) are discovered
but marked ``restricted``: the policy never lets the agent launch them.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Optional

from app.services.desktop.base import AppInfo, WindowInfo

logger = logging.getLogger(__name__)

PRACTICE_MAIL_SCRIPT = os.path.join(os.path.dirname(__file__), "practice_apps", "practice_mail.ps1")
PRACTICE_MAIL_ID = "directact.practice-mail"

# File types whose default handler is looked up (user's own associations).
_ASSOC_TYPES = [".pdf", ".docx", ".doc", ".txt", ".md", ".csv", ".xlsx", ".pptx", ".png", ".jpg", ".rtf", ".odt"]

# Generic capability words found in application names. Tags, not workflows.
_NAME_TAGS: list[tuple[str, re.Pattern]] = [
    ("email", re.compile(r"\b(mail|outlook|thunderbird|mailbird|em ?client|mailspring)\b", re.I)),
    ("text_editing", re.compile(r"\b(notepad|editor|wordpad|text ?edit|sublime|notepad\+\+|vs ?code|visual studio code)\b", re.I)),
    ("documents", re.compile(r"(^(microsoft )?word$|\b(libreoffice|openoffice) writer\b|\bwordpad\b|^writer$|^pages$|\bonlyoffice\b|\bwps (office|writer)\b)", re.I)),
    ("spreadsheets", re.compile(r"\b(excel|calc|sheets?|spreadsheet)\b", re.I)),
    ("pdf_viewer", re.compile(r"\b(acrobat|pdf|sumatra(pdf)?|foxit|okular|evince|nitro)\b", re.I)),
    ("browser", re.compile(r"\b(chrome|edge|firefox|brave|opera|vivaldi|browser)\b", re.I)),
    ("file_manager", re.compile(r"(^(windows )?(file )?explorer$|^files$|\b(total commander|directory opus|files app|nautilus|dolphin|finder)\b)", re.I)),
    ("images", re.compile(r"\b(photos?|paint|image|viewer|gimp)\b", re.I)),
    ("calculator", re.compile(r"\bcalculator\b", re.I)),
    ("messaging", re.compile(r"\b(whatsapp|teams|slack|discord|telegram|signal|messenger|skype)\b", re.I)),
]

# Tools the agent may discover but must never launch (deterministic security rule, not a workflow).
_RESTRICTED = re.compile(
    r"\b(powershell|pwsh|command prompt|cmd(\.exe)?|terminal|wsl|bash|git bash|git cmd|anaconda (powershell )?prompt|"
    r"registry editor|regedit|group policy|gpedit|computer management|services|event viewer|task scheduler|"
    r"component services|device manager|disk management|defragment|disk cleanup|system configuration|msconfig|"
    r"control panel|settings|windows security|security|firewall|credential manager|certificate|iscsi|"
    r"resource monitor|performance monitor|task manager|uninstall|installer|setup|odbc|"
    r"internet information services|iis manager|local security policy|recovery drive|remote desktop|"
    r"sdk shell|developer command prompt|vm|virtualbox|hyper-v|docker)\b", re.I)


@dataclass
class DiscoveryResult:
    apps: list[AppInfo] = field(default_factory=list)
    windows: list[WindowInfo] = field(default_factory=list)
    associations: dict[str, dict] = field(default_factory=dict)   # ".pdf" → {"name", "exe"}
    mailto_handler: Optional[dict] = None
    errors: list[str] = field(default_factory=list)
    discovered_at: float = 0.0

    def to_dict(self, include_restricted: bool = True) -> dict:
        apps = [a for a in self.apps if include_restricted or "restricted" not in a.capabilities]
        return {"apps": [a.to_dict() for a in apps], "windows": [w.to_dict() for w in self.windows],
                "associations": self.associations, "mailto_handler": self.mailto_handler,
                "errors": self.errors, "discovered_at": self.discovered_at}


class CapabilityRegistry:
    """Discovers apps and capabilities; cached briefly (installed apps rarely change mid-task)."""

    INSTALLED_TTL_S = 300.0

    def __init__(self, adapter=None) -> None:
        self._adapter = adapter
        self._installed: Optional[list[AppInfo]] = None
        self._assoc: dict[str, dict] = {}
        self._mailto: Optional[dict] = None
        self._installed_at = 0.0
        self._lock = asyncio.Lock()
        self._refreshing: Optional[asyncio.Task] = None
        self.include_practice_apps = True

    def set_adapter(self, adapter) -> None:
        self._adapter = adapter

    # ── discovery ────────────────────────────────────────────────────────────
    async def discover(self, refresh: bool = False) -> DiscoveryResult:
        result = DiscoveryResult(discovered_at=time.time())
        stale = self._installed is not None and time.time() - self._installed_at > self.INSTALLED_TTL_S
        if stale and not refresh:
            # Serve the known list now and refresh it in the background (installed apps rarely change).
            if self._refreshing is None or self._refreshing.done():
                self._refreshing = asyncio.create_task(self._scan(DiscoveryResult()))
        async with self._lock:
            if refresh or self._installed is None:
                await self._scan_locked(result)
        apps = [AppInfo(**{**a.__dict__, "capabilities": list(a.capabilities), "window_titles": [],
                           "process_ids": []}) for a in (self._installed or [])]
        if self.include_practice_apps and os.path.isfile(PRACTICE_MAIL_SCRIPT) and sys.platform == "win32":
            apps.insert(0, practice_mail_app())
        result.associations = dict(self._assoc)
        result.mailto_handler = self._mailto
        _apply_associations(apps, self._assoc, self._mailto)
        if self._adapter is not None:
            try:
                result.windows = await self._adapter.list_windows(include_owned=False)
            except Exception as exc:
                result.errors.append(f"running windows: {exc}")
        _mark_running(apps, result.windows)
        result.apps = apps
        return result

    async def _scan(self, result: DiscoveryResult) -> None:
        async with self._lock:
            await self._scan_locked(result)

    async def _scan_locked(self, result: DiscoveryResult) -> None:
        try:
            self._assoc, self._mailto = await asyncio.to_thread(_associations)
        except Exception as exc:
            result.errors.append(f"file associations: {exc}")
        try:
            self._installed = await asyncio.to_thread(_installed_apps)
        except Exception as exc:
            result.errors.append(f"installed apps: {exc}")
            self._installed = self._installed or []
        self._installed_at = time.time()

    async def find(self, *, capability: Optional[str] = None, name_hint: str = "",
                   include_practice: bool = True) -> list[AppInfo]:
        """Rank candidate apps for a capability (+ optional words from the user, e.g. 'practice email')."""
        res = await self.discover()
        hint = name_hint.lower()
        out = []
        for a in res.apps:
            if "restricted" in a.capabilities:
                continue
            if not include_practice and a.source == "directact_practice":
                continue
            score = 0.0
            if capability and capability in a.capabilities:
                score += 3
            if capability and any(c.startswith(capability + ":") or c == f"open:{capability}" for c in a.capabilities):
                score += 3
            words = [w for w in re.findall(r"[a-z0-9]{3,}", hint) if w not in {"the", "app", "application", "my", "open",
                                                                              "available", "use", "with"}]
            name = (a.name + " " + a.description).lower()
            if words:
                hits = sum(1 for w in words if w in name)
                score += 2 * hits / len(words) * 2
            relevant = score > 0        # matches the capability or the user's words
            if a.running:
                score += 1              # a tie-breaker only: running is not a capability
            if "default:" + (capability or "") in a.capabilities:
                score += 1
            if relevant or (not capability and not words and score > 0):
                out.append((score, a))
        out.sort(key=lambda x: -x[0])
        return [a for _, a in out]

    async def get(self, app_id: str) -> Optional[AppInfo]:
        res = await self.discover()
        return next((a for a in res.apps if a.app_id == app_id), None)


def practice_mail_app() -> AppInfo:
    return AppInfo(
        app_id=PRACTICE_MAIL_ID, name="DirectAct Practice Mail", path="powershell.exe", source="directact_practice",
        capabilities=["email", "attachments", "practice", "offline"],
        launch_args=["-NoProfile", "-ExecutionPolicy", "Bypass", "-STA", "-WindowStyle", "Hidden", "-File",
                     PRACTICE_MAIL_SCRIPT],
        description="Offline practice email application bundled with DirectAct (never sends real mail; "
                    "'sent' messages are written to a local outbox folder).",
    )


# ── system probes (blocking; run in a thread) ─────────────────────────────────

def _assoc_query(kind: int, assoc: str) -> str:
    import ctypes
    from ctypes import wintypes
    f = ctypes.windll.shlwapi.AssocQueryStringW
    n = wintypes.DWORD(0)
    f(0, kind, assoc, None, None, ctypes.byref(n))
    if n.value == 0:
        return ""
    buf = ctypes.create_unicode_buffer(n.value + 1)
    if f(0, kind, assoc, None, buf, ctypes.byref(n)) != 0:
        return ""
    return buf.value


def _associations() -> tuple[dict, Optional[dict]]:
    if sys.platform != "win32":
        return {}, None
    out: dict[str, dict] = {}
    for ext in _ASSOC_TYPES:
        name, exe = _assoc_query(4, ext), _assoc_query(2, ext)   # ASSOCSTR_FRIENDLYAPPNAME, ASSOCSTR_EXECUTABLE
        if name or exe:
            out[ext] = {"name": name, "exe": exe}
    name, exe = _assoc_query(4, "mailto"), _assoc_query(2, "mailto")
    mailto = None
    if exe and not exe.lower().endswith("openwith.exe"):
        mailto = {"name": name, "exe": exe}
    return out, mailto


def _installed_apps() -> list[AppInfo]:
    if sys.platform != "win32":
        return []
    apps: dict[str, AppInfo] = {}
    try:
        proc = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                               "Get-StartApps | Select-Object Name, AppID | ConvertTo-Json -Compress"],
                              capture_output=True, timeout=40, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        raw = proc.stdout.decode("utf-8", "ignore").strip()
        items = json.loads(raw) if raw else []
        if isinstance(items, dict):
            items = [items]
        for it in items:
            name, appid = str(it.get("Name") or "").strip(), str(it.get("AppID") or "").strip()
            if not name or not appid or re.search(r"\.(pdf|html?|txt|chm|url)$", appid, re.I):
                continue   # documentation shortcuts are documents, not applications
            if re.search(r"\b(uninstall|readme|release notes|documentation|manual|help|website|faq)\b", name, re.I):
                continue
            key = "start:" + appid
            if key in apps:
                continue
            path = appid if re.match(r"^[a-zA-Z]:\\", appid) and appid.lower().endswith(".exe") else ""
            apps[key] = AppInfo(app_id=key, name=name, path=path, source="start_menu",
                                capabilities=_name_tags(name, appid))
    except Exception as exc:
        logger.info("Start menu discovery failed: %s", exc)
    return list(apps.values())


_EXE_TAGS = {"winword": "documents", "excel": "spreadsheets", "notepad": "text_editing", "explorer": "file_manager",
             "acrord32": "pdf_viewer", "acrobat": "pdf_viewer", "sumatrapdf": "pdf_viewer", "foxitpdfreader":
             "pdf_viewer", "outlook": "email", "olk": "email", "thunderbird": "email", "powerpnt": "presentations"}


def _name_tags(name: str, appid: str = "") -> list[str]:
    """Capabilities from the application's display name (anchored, so "NI Digital Reader" is not a PDF reader
    and "Reset preferences files" is not a file manager) plus its executable or package name."""
    tags = [tag for tag, rx in _NAME_TAGS if rx.search(name.strip())]
    for tok in re.findall(r"[a-z0-9]+", (appid or "").lower()):
        tag = _EXE_TAGS.get(tok)
        if tag and tag not in tags:
            tags.append(tag)
    if _RESTRICTED.search(name + " " + appid):
        tags.append("restricted")
    if "restricted" in tags:   # a restricted tool is never offered for any capability
        tags = ["restricted"] + [t for t in tags if t == "browser"]
    return tags


def _apply_associations(apps: list[AppInfo], assoc: dict, mailto: Optional[dict]) -> None:
    def match(handler: dict) -> Optional[AppInfo]:
        hname = (handler.get("name") or "").lower().strip()
        exe = (handler.get("exe") or "").lower()
        exe_base = os.path.splitext(os.path.basename(exe))[0]
        pool = [a for a in apps if a.source != "directact_practice" and "restricted" not in a.capabilities]
        # Strongest evidence first: same executable, then same display name, then a close name.
        for a in pool:
            if exe and a.path and os.path.normcase(a.path) == os.path.normcase(handler.get("exe") or ""):
                return a
        for a in pool:
            if hname and a.name.lower() == hname:
                return a
        for a in pool:
            an = a.name.lower()
            if hname and len(an) > 3 and (hname.startswith(an) or an.startswith(hname)):
                return a
        for a in pool:
            if exe_base and len(exe_base) > 3 and (exe_base == a.name.lower().replace(" ", "") or
                                                  re.search(rf"\b{re.escape(exe_base)}\b", a.app_id.lower())):
                return a
        return None

    for ext, handler in assoc.items():
        a = match(handler)
        if a is not None:
            for cap in (f"open:{ext}", f"default:{ext}"):
                if cap not in a.capabilities:
                    a.capabilities.append(cap)
            if not a.path and handler.get("exe"):
                a.path = handler["exe"]
    if mailto:
        a = match(mailto)
        if a is not None:
            for cap in ("protocol:mailto", "email", "default:email"):
                if cap not in a.capabilities:
                    a.capabilities.append(cap)


def _mark_running(apps: list[AppInfo], windows: list[WindowInfo]) -> None:
    for w in windows:
        proc = (w.process_name or "").lower().removesuffix(".exe")
        title = (w.title or "").lower()
        for a in apps:
            an = a.name.lower()
            exe = os.path.splitext(os.path.basename(a.path or ""))[0].lower()
            hit = (exe and exe == proc and a.source != "directact_practice") or \
                  (an and len(an) > 3 and (title.endswith(an) or f"- {an}" in title or title == an)) or \
                  (a.source == "directact_practice" and "practice mail" in title)
            if hit:
                a.running = True
                if w.title and w.title not in a.window_titles:
                    a.window_titles.append(w.title)
                if w.process_id not in a.process_ids:
                    a.process_ids.append(w.process_id)


capability_registry = CapabilityRegistry()
