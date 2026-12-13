"""
Local file system intelligence — least privilege, enforced in the backend
=========================================================================
The agent never sees the whole disk. It works inside folders the user authorized, with separate
permissions per folder:

  read    list, search, read metadata and (supported) document text
  write   save / copy / move files into the folder
  delete  delete files (to the Recycle Bin, never permanently)
  share   attach / upload / send a file from the folder (without it, each share asks the user)

Some locations are refused even inside an authorized folder: browser profiles, password and key stores,
credential vaults, SSH/cloud keys, ``.env`` files, Windows/system folders and DirectAct's own backend
folder. Folder authorizations for a drive root, the whole user profile or a system folder are refused.

All checks resolve symlinks/junctions first (``realpath``) so a link inside an authorized folder cannot
reach outside it.
"""
from __future__ import annotations

import asyncio
import fnmatch
import functools
import os
import re
import shutil
import sys
import time
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Iterable, Optional

READ, WRITE, DELETE, SHARE = "read", "write", "delete", "share"
OPS = (READ, WRITE, DELETE, SHARE)

_BACKEND_DIR = os.path.realpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))

# Path fragments that are never readable/writable by the agent (case-insensitive, any OS separator).
_SENSITIVE_PARTS = [
    r"\google\chrome\user data", r"\microsoft\edge\user data", r"\bravesoftware\brave-browser\user data",
    r"\mozilla\firefox\profiles", r"\opera software", r"\vivaldi\user data",
    r"\microsoft\credentials", r"\microsoft\protect", r"\microsoft\vault", r"\microsoft\crypto",
    r"\microsoft\systemcertificates", r"\.ssh", r"\.aws", r"\.azure", r"\.gnupg", r"\.kube", r"\.docker",
    r"\.config\gcloud", r"\appdata\local\packages\microsoft.aad.brokerplugin", r"\keepass", r"\1password",
    r"\bitwarden", r"\lastpass", r"\dashlane", r"\windows\system32", r"\windows\syswow64",
]
_SENSITIVE_NAMES = [
    ".env", ".env.*", "*.pem", "*.key", "*.pfx", "*.p12", "*.kdbx", "*.kdb", "id_rsa*", "id_ed25519*",
    "login data*", "cookies", "web data", "local state", "*.keychain*", "credentials*.json", "secrets*.*",
    "token*.json", "*.ovpn", "wallet.dat", "*.sqlite-wal",
]
_EXECUTABLE_EXT = {".exe", ".bat", ".cmd", ".com", ".ps1", ".psm1", ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh",
                   ".msi", ".msp", ".scr", ".lnk", ".url", ".reg", ".hta", ".cpl", ".jar", ".appref-ms", ".sys",
                   ".dll", ".application", ".msc", ".inf", ".py", ".pyw", ".sh"}
_SKIP_DIRS = {"node_modules", ".git", "__pycache__", ".venv", "venv", "$recycle.bin", "system volume information",
              ".cache", ".npm", ".pnpm-store", "appdata"}

TEXT_TYPES = {".txt", ".md", ".csv", ".json", ".log", ".xml", ".html", ".htm", ".rtf", ".ini", ".yaml", ".yml"}
SUPPORTED_READ = TEXT_TYPES | {".pdf", ".docx", ".xlsx", ".pptx"}
IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".tif", ".tiff"}


@dataclass
class FolderPermission:
    path: str
    read: bool = True
    write: bool = False
    delete: bool = False
    share: bool = False
    label: str = ""
    grant_id: str = ""

    def allows(self, op: str) -> bool:
        return bool(getattr(self, op, False))

    def to_dict(self) -> dict:
        return {"id": self.grant_id, "path": self.path, "label": self.label or os.path.basename(self.path) or self.path,
                "read": self.read, "write": self.write, "delete": self.delete, "share": self.share,
                "exists": os.path.isdir(self.path)}


@dataclass
class FileInfo:
    path: str
    name: str
    ext: str
    size: int
    modified: float
    folder: str = ""
    score: float = 0.0
    matched: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"path": self.path, "name": self.name, "ext": self.ext, "size": self.size,
                "size_label": human_size(self.size), "modified": datetime.fromtimestamp(self.modified).isoformat(),
                "folder": self.folder, "score": round(self.score, 2), "matched": self.matched}


@dataclass
class AccessDecision:
    allowed: bool
    reason: str
    grant: Optional[FolderPermission] = None
    needs_approval: bool = False       # e.g. share without the folder's share permission


@dataclass
class SearchCriteria:
    keywords: list[str] = field(default_factory=list)
    extensions: list[str] = field(default_factory=list)
    modified_after: Optional[float] = None
    modified_before: Optional[float] = None
    min_size: Optional[int] = None
    max_size: Optional[int] = None
    latest: bool = False
    name_exact: Optional[str] = None
    limit: int = 20


@dataclass
class FileChoice:
    """Result of picking a file for a task: one file, or a reason to ask the user."""
    file: Optional[FileInfo] = None
    candidates: list[FileInfo] = field(default_factory=list)
    ambiguous: bool = False
    reason: str = ""


def human_size(n: int) -> str:
    size = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{n} B"


def _real(path: str) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(os.path.expanduser(path))))


def _within_real(child: str, parent: str) -> bool:
    child, parent = os.path.normcase(child), os.path.normcase(parent)
    return child == parent or child.startswith(parent.rstrip("\\/") + os.sep)


def _within(child: str, parent: str) -> bool:
    child, parent = _real(child), _real(parent)
    return child == parent or child.startswith(parent.rstrip("\\/") + os.sep)


@functools.lru_cache(maxsize=8)
def _real_cached(path: str) -> str:
    return _real(path)


def is_sensitive(path: str) -> Optional[str]:
    """Why a path is off-limits, or None."""
    return _sensitive_real(_real(path))


def _sensitive_real(real: str) -> Optional[str]:
    """is_sensitive for a path that is already resolved (no links): string checks only, no disk access."""
    low = real.lower().replace("/", "\\")
    for part in _SENSITIVE_PARTS:
        if part in low + "\\":
            return "it is a browser profile, credential or key store, or a system folder"
    base = os.path.basename(low)
    for pat in _SENSITIVE_NAMES:
        if fnmatch.fnmatch(base, pat):
            return "it may contain passwords, keys or tokens"
    if _within_real(low, _real_cached(_BACKEND_DIR)):
        return "it is part of DirectAct's own backend (configuration and secrets)"
    win = os.environ.get("SystemRoot") or os.environ.get("WINDIR")
    if win and _within_real(low, _real_cached(win)):
        return "it is inside the Windows system folder"
    return None


def validate_grant_path(path: str) -> tuple[Optional[str], Optional[str]]:
    """(normalized path, error). Refuses roots, the whole profile, system and sensitive folders."""
    if not path or not str(path).strip():
        return None, "Choose a folder."
    raw = os.path.abspath(os.path.expanduser(str(path).strip().strip('"')))
    if not os.path.isdir(raw):
        return None, "That folder does not exist on this PC."
    real = os.path.realpath(raw)
    drive, tail = os.path.splitdrive(real)
    if not tail.strip("\\/"):
        return None, "A whole drive can't be authorized. Choose a specific folder (for example Documents)."
    home = os.path.realpath(os.path.expanduser("~"))
    if os.path.normcase(real) == os.path.normcase(home):
        return None, "Your whole user folder can't be authorized. Choose specific folders such as Documents or Downloads."
    import tempfile
    tmp = os.path.realpath(tempfile.gettempdir())
    in_temp = _within(real, tmp) and os.path.normcase(real) != os.path.normcase(tmp)   # a specific temp sub-folder
    for env in ("ProgramFiles", "ProgramFiles(x86)", "ProgramData", "SystemRoot", "APPDATA", "LOCALAPPDATA"):
        v = os.environ.get(env)
        if v and _within(real, v) and not in_temp:
            return None, "System, program and app-data folders can't be authorized."
    why = is_sensitive(real)
    if why:
        return None, f"This folder can't be authorized because {why}."
    return real, None


class FileAccessPolicy:
    """The only gate between the agent and the disk. Built from the user's folder grants."""

    def __init__(self, grants: Iterable[FolderPermission], extra_read_roots: Iterable[str] = ()) -> None:
        self.grants = [g for g in grants if g.path]
        # DirectAct's own per-user download folder (files the browser agent saved) is readable/shareable.
        for root in extra_read_roots:
            if root and os.path.isdir(root):
                self.grants.append(FolderPermission(path=root, read=True, share=True, label="DirectAct downloads"))

    def grant_for(self, path: str) -> Optional[FolderPermission]:
        best = None
        for g in self.grants:
            if _within(path, g.path) and (best is None or len(g.path) > len(best.path)):
                best = g
        return best

    def check(self, path: str, op: str) -> AccessDecision:
        if op not in OPS:
            return AccessDecision(False, f"Unknown file operation {op}.")
        if not path:
            return AccessDecision(False, "No file was given.")
        why = is_sensitive(path)
        if why:
            return AccessDecision(False, f"DirectAct never accesses this location because {why}.")
        grant = self.grant_for(path)
        if grant is None:
            return AccessDecision(False, "This location is not in your authorized folders. Add the folder in "
                                         "Settings → Desktop & files first.")
        if grant.allows(op):
            return AccessDecision(True, f"{op} allowed in {grant.label or grant.path}", grant)
        if op == SHARE and grant.read:
            return AccessDecision(True, f"{grant.label or grant.path} does not have share permission; you will be "
                                        "asked before this file is attached or sent", grant, needs_approval=True)
        return AccessDecision(False, f"{grant.label or grant.path} does not allow {op}. Change the folder's "
                                     "permissions in Settings → Desktop & files if you want this.", grant)

    @property
    def readable_roots(self) -> list[FolderPermission]:
        return [g for g in self.grants if g.read and os.path.isdir(g.path)]


class FileSystemProvider:
    MAX_SCAN = 25000
    MAX_DEPTH = 7

    def __init__(self, policy: FileAccessPolicy) -> None:
        self.policy = policy

    # ── discovery ────────────────────────────────────────────────────────────
    def search(self, criteria: SearchCriteria) -> list[FileInfo]:
        exts = {("." + e.lower().lstrip(".")) for e in criteria.extensions if e}
        kws = [k.lower() for k in criteria.keywords if k and len(k) >= 2]
        out: list[FileInfo] = []
        scanned = 0
        for grant in self.policy.readable_roots:
            # Walk from the resolved root without following links: every path below it is then already
            # resolved, so the off-limits check is a string check (a disk lookup per file made searches slow).
            root = os.path.realpath(grant.path)
            if is_sensitive(root):
                continue
            root_depth = root.rstrip("\\/").count(os.sep)
            for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
                if dirpath.count(os.sep) - root_depth >= self.MAX_DEPTH:
                    dirnames[:] = []
                kept = []
                for d in dirnames:
                    full = os.path.join(dirpath, d)
                    if d.lower() in _SKIP_DIRS or d.startswith(".") or os.path.islink(full) or \
                            (hasattr(os.path, "isjunction") and os.path.isjunction(full)) or _sensitive_real(full):
                        continue
                    kept.append(d)
                dirnames[:] = kept
                for fn in filenames:
                    scanned += 1
                    if scanned > self.MAX_SCAN:
                        break
                    ext = os.path.splitext(fn)[1].lower()
                    if exts and ext not in exts:
                        continue
                    if criteria.name_exact and fn.lower() != criteria.name_exact.lower():
                        continue
                    if fn.startswith("~$"):
                        continue
                    path = os.path.join(dirpath, fn)
                    if kws and _keyword_score(fn, os.path.relpath(dirpath, root), kws)[0] <= 0:
                        continue
                    if _sensitive_real(path) or os.path.islink(path) or is_sensitive(path):
                        continue
                    try:
                        st = os.stat(path)
                    except OSError:
                        continue
                    if criteria.modified_after and st.st_mtime < criteria.modified_after:
                        continue
                    if criteria.modified_before and st.st_mtime > criteria.modified_before:
                        continue
                    if criteria.min_size is not None and st.st_size < criteria.min_size:
                        continue
                    if criteria.max_size is not None and st.st_size > criteria.max_size:
                        continue
                    score, matched = _keyword_score(fn, os.path.relpath(dirpath, root), kws)
                    if kws and score <= 0:
                        continue
                    out.append(FileInfo(path=path, name=fn, ext=ext, size=st.st_size, modified=st.st_mtime,
                                        folder=grant.label or grant.path, score=score, matched=matched))
        out.sort(key=lambda f: (-f.score, -f.modified))
        return out[: max(1, criteria.limit)]

    def choose(self, criteria: SearchCriteria) -> FileChoice:
        """Pick the file a task means. Never guesses between equally plausible files: it reports them."""
        found = self.search(SearchCriteria(**{**criteria.__dict__, "limit": 50}))
        if not found:
            return FileChoice(reason="No matching file was found in your authorized folders.")
        best = found[0].score
        top = [f for f in found if abs(f.score - best) < 1e-6]
        full = bool(criteria.keywords) and all(k.lower() in " ".join(found[0].matched) for k in criteria.keywords
                                               if len(k) >= 2)
        if len(top) == 1 and (full or not criteria.keywords or len(found) == 1):
            return FileChoice(file=top[0], candidates=found[:5])
        if criteria.latest:
            newest = max(top, key=lambda f: f.modified)
            second = sorted((f.modified for f in top), reverse=True)[1] if len(top) > 1 else 0
            if len(top) == 1 or newest.modified - second > 60:
                return FileChoice(file=newest, candidates=sorted(top, key=lambda f: -f.modified)[:5],
                                  reason="newest of the matching files")
        return FileChoice(candidates=sorted(top, key=lambda f: -f.modified)[:6], ambiguous=True,
                          reason=f"{len(top)} files match equally well")

    def info(self, path: str) -> FileInfo:
        self._require(path, READ)
        st = os.stat(path)
        g = self.policy.grant_for(path)
        return FileInfo(path=os.path.realpath(path), name=os.path.basename(path),
                        ext=os.path.splitext(path)[1].lower(), size=st.st_size, modified=st.st_mtime,
                        folder=(g.label or g.path) if g else "")

    # ── content ──────────────────────────────────────────────────────────────
    def read_text(self, path: str, max_chars: int = 20000) -> str:
        self._require(path, READ)
        ext = os.path.splitext(path)[1].lower()
        if ext not in SUPPORTED_READ:
            raise PermissionError(f"Reading {ext or 'this'} files is not supported (supported: "
                                  f"{', '.join(sorted(SUPPORTED_READ))}).")
        if os.path.getsize(path) > 60 * 1024 * 1024:
            raise PermissionError("The file is larger than 60 MB; it is not read.")
        if ext in TEXT_TYPES:
            with open(path, "rb") as fh:
                data = fh.read(max_chars * 4)
            for enc in ("utf-8-sig", "utf-16", "cp1252"):
                try:
                    return data.decode(enc)[:max_chars]
                except UnicodeDecodeError:
                    continue
            return data.decode("utf-8", "ignore")[:max_chars]
        if ext == ".pdf":
            from pypdf import PdfReader
            reader = PdfReader(path)
            parts = []
            for page in reader.pages[:60]:
                try:
                    parts.append(page.extract_text() or "")
                except Exception:
                    continue
                if sum(map(len, parts)) > max_chars:
                    break
            return "\n".join(parts)[:max_chars]
        if ext in (".docx", ".pptx", ".xlsx"):
            return _office_text(path, ext, max_chars)
        return ""

    # ── changes (callers must have obtained approval where policy says so) ───
    def copy(self, src: str, dest_dir: str, overwrite: bool = False) -> str:
        self._require(src, READ)
        self._require(dest_dir, WRITE)
        target = os.path.join(dest_dir, os.path.basename(src))
        if os.path.exists(target) and not overwrite:
            raise FileExistsError(f"{os.path.basename(src)} already exists in the destination.")
        shutil.copy2(src, target)
        return target

    def move(self, src: str, dest_dir: str, overwrite: bool = False) -> str:
        self._require(src, WRITE)
        self._require(dest_dir, WRITE)
        target = os.path.join(dest_dir, os.path.basename(src))
        if os.path.exists(target) and not overwrite:
            raise FileExistsError(f"{os.path.basename(src)} already exists in the destination.")
        shutil.move(src, target)
        return target

    def write_text(self, path: str, text: str, overwrite: bool = False) -> str:
        self._require(os.path.dirname(path) or ".", WRITE)
        if os.path.splitext(path)[1].lower() in _EXECUTABLE_EXT:
            raise PermissionError("DirectAct does not create executable or script files.")
        if os.path.exists(path) and not overwrite:
            raise FileExistsError(f"{os.path.basename(path)} already exists.")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def delete_to_recycle_bin(self, path: str) -> None:
        self._require(path, DELETE)
        if not os.path.isfile(path):
            raise FileNotFoundError(path)
        _recycle(path)

    def _require(self, path: str, op: str) -> None:
        d = self.policy.check(path, op)
        if not d.allowed:
            raise PermissionError(d.reason)


# ── helpers ──────────────────────────────────────────────────────────────────

_STOP = {"my", "the", "a", "an", "file", "files", "document", "doc", "latest", "newest", "recent", "last", "most",
         "find", "open", "attach", "of", "for", "and", "to", "in", "on", "with", "from", "please", "pdf", "docx",
         "this", "that", "copy", "version", "final"}


def keywords_from(text: str) -> list[str]:
    words = re.findall(r"[a-zA-Z0-9]+", (text or "").lower())
    return [w for w in dict.fromkeys(words) if w not in _STOP and len(w) >= 2]


def _keyword_score(filename: str, reldir: str, kws: list[str]) -> tuple[float, list[str]]:
    if not kws:
        return 1.0, []
    name = re.sub(r"[_\-.]+", " ", os.path.splitext(filename)[0].lower())
    folder = re.sub(r"[_\-.\\/]+", " ", reldir.lower())
    score = 0.0
    matched = []
    for k in kws:
        stem = k[:-1] if len(k) > 4 and k.endswith("s") else k
        if re.search(rf"\b{re.escape(k)}\b", name) or (stem != k and re.search(rf"\b{re.escape(stem)}", name)):
            score += 2.0
            matched.append(k)
        elif k in name:
            score += 1.2
            matched.append(k)
        elif k in folder:
            score += 0.6
            matched.append(k)
    return score, matched


def _office_text(path: str, ext: str, max_chars: int) -> str:
    out: list[str] = []
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        if sum(i.file_size for i in z.infolist()) > 300 * 1024 * 1024:
            raise PermissionError("The document expands to more than 300 MB; it is not read.")
        if ext == ".docx":
            parts = [n for n in names if n == "word/document.xml"]
        elif ext == ".pptx":
            parts = sorted(n for n in names if re.match(r"ppt/slides/slide\d+\.xml$", n))
        else:
            parts = ["xl/sharedStrings.xml"] if "xl/sharedStrings.xml" in names else []
            parts += sorted(n for n in names if re.match(r"xl/worksheets/sheet\d+\.xml$", n))[:5]
        for p in parts:
            xml = z.read(p).decode("utf-8", "ignore")
            xml = re.sub(r"</w:p>|</a:p>|</row>", "\n", xml)
            text = re.sub(r"<[^>]+>", " ", xml)
            text = re.sub(r"[ \t]+", " ", text)
            out.append(text)
            if sum(map(len, out)) > max_chars:
                break
    import html
    return html.unescape("\n".join(out))[:max_chars]


def _recycle(path: str) -> None:
    """Delete to the Recycle Bin (recoverable). Windows only; elsewhere deletion is refused."""
    if sys.platform != "win32":
        raise PermissionError("Recoverable deletion is only implemented on Windows.")
    import ctypes
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", wintypes.LPCWSTR),
                    ("pTo", wintypes.LPCWSTR), ("fFlags", ctypes.c_uint16), ("fAnyOperationsAborted", wintypes.BOOL),
                    ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR)]

    FO_DELETE, FOF_ALLOWUNDO, FOF_NOCONFIRMATION, FOF_SILENT, FOF_NOERRORUI = 3, 0x40, 0x10, 0x4, 0x400
    op = SHFILEOPSTRUCTW(None, FO_DELETE, os.path.abspath(path) + "\0", None,
                         FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI, False, None, None)
    rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if rc != 0:
        raise OSError(f"Moving the file to the Recycle Bin failed (code {rc}).")


def is_executable(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in _EXECUTABLE_EXT


def parse_time_hint(text: str) -> Optional[float]:
    """'today', 'yesterday', 'this week', 'last 3 days' → modified-after timestamp."""
    t = (text or "").lower()
    now = datetime.now()
    if "today" in t:
        return datetime(now.year, now.month, now.day).timestamp()
    if "yesterday" in t:
        d = now - timedelta(days=1)
        return datetime(d.year, d.month, d.day).timestamp()
    m = re.search(r"last (\d{1,3}) days", t)
    if m:
        return (now - timedelta(days=int(m.group(1)))).timestamp()
    if "this week" in t or "last week" in t:
        return (now - timedelta(days=7)).timestamp()
    if "this month" in t or "last month" in t:
        return (now - timedelta(days=31)).timestamp()
    return None


# ── the user's standard folders, discovered from the OS (never from a fixed path) ─────────────────────────
# Windows Known Folder IDs: the shell resolves them, including OneDrive / redirected / renamed folders.
_KNOWN_FOLDER_IDS = {
    "desktop": "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}",
    "documents": "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}",
    "downloads": "{374DE290-123F-4565-9164-39C4925E467B}",
    "pictures": "{33E28130-4E1E-4676-835A-98395C3BC3BB}",
    "music": "{4BD8D571-6D19-48D3-BE97-422220080E43}",
    "videos": "{18989B1D-99B5-455B-841C-AB7C74E4DDFC}",
}
_XDG_KEYS = {"desktop": "DESKTOP", "documents": "DOCUMENTS", "downloads": "DOWNLOAD", "pictures": "PICTURES",
             "music": "MUSIC", "videos": "VIDEOS"}


def _windows_known_folder(guid: str) -> Optional[str]:
    import ctypes
    import uuid
    from ctypes import wintypes

    class GUID(ctypes.Structure):
        _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
                    ("Data4", ctypes.c_ubyte * 8)]

    u = uuid.UUID(guid)
    g = GUID(u.fields[0], u.fields[1], u.fields[2], (ctypes.c_ubyte * 8)(*u.bytes[8:]))
    out = ctypes.c_wchar_p()
    try:
        rc = ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(g), 0, None, ctypes.byref(out))
        if rc != 0 or not out.value:
            return None
        return out.value
    finally:
        if out:
            ctypes.windll.ole32.CoTaskMemFree(out)


def _xdg_folder(key: str) -> Optional[str]:
    try:
        import subprocess
        v = subprocess.run(["xdg-user-dir", _XDG_KEYS[key]], capture_output=True, text=True, timeout=3).stdout.strip()
        if v and os.path.realpath(v) != os.path.realpath(os.path.expanduser("~")):
            return v
    except Exception:
        pass
    guess = os.path.join(os.path.expanduser("~"), key.capitalize())
    return guess if os.path.isdir(guess) else None


_known_cache: dict[str, str] = {}


def known_folders(refresh: bool = False) -> dict[str, str]:
    """{kind: path} for the user's Desktop, Documents, Downloads, Pictures, Music and Videos folders that exist,
    as the operating system reports them right now."""
    if _known_cache and not refresh:
        return dict(_known_cache)
    found = {}
    for kind, guid in _KNOWN_FOLDER_IDS.items():
        try:
            path = _windows_known_folder(guid) if sys.platform == "win32" else _xdg_folder(kind)
        except Exception:
            path = None
        if path and os.path.isdir(path) and not is_sensitive(path):
            found[kind] = os.path.realpath(path)
    _known_cache.clear()
    _known_cache.update(found)
    return dict(found)


def known_folder_grants() -> list[FolderPermission]:
    """The standard folders as grants: read and write. Deleting is not included (it stays a separate, per-folder
    permission), and every sensitive-location rule still applies inside them."""
    return [FolderPermission(path=p, read=True, write=True, delete=False, share=False, label=kind.capitalize(),
                             grant_id=f"known:{kind}") for kind, p in known_folders().items()]


def drives() -> list[dict]:
    """Drives that are present now (fixed, removable, network), for describing the PC to the planner."""
    out = []
    if sys.platform == "win32":
        import ctypes
        mask = ctypes.windll.kernel32.GetLogicalDrives()
        kinds = {2: "removable", 3: "fixed", 4: "network", 5: "cd", 6: "ram"}
        for i in range(26):
            if mask & (1 << i):
                root = f"{chr(65 + i)}:\\"
                t = ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(root))
                if t in kinds and os.path.isdir(root):
                    out.append({"root": root, "type": kinds[t]})
    else:
        out.append({"root": "/", "type": "fixed"})
    return out


async def load_policy(user_id: str) -> FileAccessPolicy:
    """Folder grants for this user from the database + DirectAct's own download folder."""
    from sqlalchemy import select
    from app.core.database import AsyncSessionLocal
    from app.models.desktop import FolderGrant
    grants: list[FolderPermission] = []
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(select(FolderGrant).where(FolderGrant.user_id == user_id))).scalars().all()
        for r in rows:
            grants.append(FolderPermission(path=r.path, read=r.can_read, write=r.can_write, delete=r.can_delete,
                                           share=r.can_share, label=r.label, grant_id=r.id))
    try:
        from app.services.desktop.settings_store import get_prefs
        if (await get_prefs(user_id)).standard_folders:
            have = {os.path.normcase(os.path.realpath(g.path)) for g in grants}
            grants += [g for g in known_folder_grants() if os.path.normcase(g.path) not in have]
    except Exception:
        pass
    extra = []
    try:
        from app.services.browser.actions import user_files_root
        root = user_files_root((user_id, ""))
        if root:
            extra.append(root)
    except Exception:
        pass
    return FileAccessPolicy(grants, extra_read_roots=extra)
