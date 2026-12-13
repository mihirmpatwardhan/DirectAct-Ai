"""
Dynamic Browser Action Executor
===============================
Typed, reusable browser primitives. The AI planner must emit exactly one of
these per step; anything else fails Pydantic validation and is treated as an
invalid model output (→ retry, then Human-in-the-Loop).

Elements are addressed by inspector refs (``e12``), never by guessed selectors.
"""
from __future__ import annotations

import asyncio
import re
from enum import Enum
from typing import Annotated, Any, Literal, Optional, Union

from pydantic import BaseModel, Field, TypeAdapter, field_validator, model_validator

from app.services.browser.inspector import REF_ATTR
from app.services.security_guard import security_guard

_REF_PATTERN = r"^e\d{1,4}$"
ALLOWED_KEYS = frozenset({"Enter", "Tab", "Escape", "ArrowDown", "ArrowUp", "PageDown", "PageUp", "Space"})


class _Base(BaseModel):
    reason: str = Field(default="", max_length=1000)
    model_config = {"extra": "ignore"}

    @field_validator("reason", mode="before")
    @classmethod
    def _short_reason(cls, v):
        # The reason is commentary (the model's comparison of options); a long one is shortened, not rejected.
        return str(v or "")[:1000]


class NavigateAction(_Base):
    action: Literal["navigate"]
    url: str = Field(min_length=1, max_length=2000)

    @field_validator("url")
    @classmethod
    def _scheme(cls, v: str) -> str:
        v = v.strip()
        # Keep any explicit scheme (javascript:, file:, data:, chrome:, http:…) so the
        # guard's scheme policy judges it; only bare hosts ("example.com",
        # "localhost:8080") get https:// prepended.
        if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:(?!\d)", v):
            return v
        return "https://" + v


class ClickAction(_Base):
    action: Literal["click"]
    ref: str = Field(pattern=_REF_PATTERN)
    target: Optional[str] = Field(default=None, max_length=200)   # visible name of the element meant (grounding check)

    @model_validator(mode="before")
    @classmethod
    def _target_alias(cls, v):
        # models sometimes name the element as "text"/"name"; treat it as the grounding target
        if isinstance(v, dict) and not v.get("target"):
            alias = v.get("text") or v.get("name")
            if isinstance(alias, str) and alias.strip():
                v = {**v, "target": alias[:200]}
        return v


class TypeAction(_Base):
    action: Literal["type"]
    ref: str = Field(pattern=_REF_PATTERN)
    text: str = Field(max_length=8000)
    submit: bool = False            # press Enter afterwards


class FormField(BaseModel):
    """One field of a fill_form step: text for inputs/editors, option for dropdowns, checked for boxes."""
    ref: str = Field(pattern=_REF_PATTERN)
    value: Optional[str] = Field(default=None, max_length=8000)
    option: Optional[str] = Field(default=None, max_length=200)
    checked: Optional[bool] = None
    model_config = {"extra": "ignore"}


class FillFormAction(_Base):
    """Fill several fields of the current page in one step (never submits). Each value is read back."""
    action: Literal["fill_form"]
    fields: list[FormField] = Field(min_length=1, max_length=30)


class UploadAction(_Base):
    """Attach a file that Direct Act already holds for this user (downloaded earlier) to a file input."""
    action: Literal["upload"]
    ref: str = Field(pattern=_REF_PATTERN)
    file: str = Field(min_length=1, max_length=255)


class SelectAction(_Base):
    action: Literal["select"]
    ref: str = Field(pattern=_REF_PATTERN)
    option: str = Field(min_length=1, max_length=200)


class CheckAction(_Base):
    action: Literal["check"]
    ref: str = Field(pattern=_REF_PATTERN)
    checked: bool = True


class PressAction(_Base):
    action: Literal["press"]
    key: str

    @field_validator("key")
    @classmethod
    def _key(cls, v: str) -> str:
        if v not in ALLOWED_KEYS:
            raise ValueError(f"key must be one of {sorted(ALLOWED_KEYS)}")
        return v


class ScrollAction(_Base):
    action: Literal["scroll"]
    direction: Literal["up", "down", "top", "bottom"] = "down"


class ReadAction(_Base):
    action: Literal["read"]
    ref: Optional[str] = Field(default=None, pattern=_REF_PATTERN)


class ReadDocumentAction(_Base):
    """Read a PDF/HTML/text document (current tab when url is omitted) with page references."""
    action: Literal["read_document"]
    url: Optional[str] = Field(default=None, max_length=2000)
    pages: Optional[str] = Field(default=None, max_length=50)      # e.g. "1-3,7"
    query: Optional[str] = Field(default=None, max_length=300)     # what to look for


class DownloadAction(_Base):
    """Click an element that starts a file download and keep the file as a task artifact."""
    action: Literal["download"]
    ref: str = Field(pattern=_REF_PATTERN)


class NewTabAction(_Base):
    action: Literal["new_tab"]
    url: Optional[str] = None


class SwitchTabAction(_Base):
    action: Literal["switch_tab"]
    index: int = Field(ge=0, le=50)


class GoBackAction(_Base):
    action: Literal["go_back"]


class WaitAction(_Base):
    action: Literal["wait"]
    seconds: float = Field(default=1.0, ge=0.1, le=10)
    for_text: Optional[str] = Field(default=None, max_length=200)


class AskUserAction(_Base):
    action: Literal["ask_user"]
    question: str = Field(min_length=3, max_length=1200)
    options: list[str] = Field(default_factory=list, max_length=6)   # shortlist the user can pick from

    @field_validator("options")
    @classmethod
    def _opts(cls, v: list[str]) -> list[str]:
        return [str(o).strip()[:120] for o in v if str(o).strip() and str(o).strip().lower() != "cancel"]


class MediaAction(_Base):
    """Control or inspect the main video/audio on the page (play, pause, mute, unmute, status).
    Runs fixed, built-in code on the media element — never model-written JavaScript."""
    action: Literal["media"]
    command: Literal["play", "pause", "mute", "unmute", "status"] = "status"


class DoneAction(_Base):
    action: Literal["done"]
    summary: str = Field(min_length=1, max_length=2000)
    # exact quotes from the CURRENT page that prove the result (the system checks they are really there)
    evidence_text: list[str] = Field(default_factory=list)

    @field_validator("evidence_text", mode="before")
    @classmethod
    def _ev(cls, v):
        if isinstance(v, str):
            v = [v]
        return [str(x)[:300] for x in (v or []) if str(x).strip()][:4]


class FailAction(_Base):
    action: Literal["fail"]
    summary: str = Field(min_length=1, max_length=1000)


BrowserAction = Annotated[
    Union[NavigateAction, ClickAction, TypeAction, FillFormAction, UploadAction, SelectAction, CheckAction, PressAction, ScrollAction,
          ReadAction, ReadDocumentAction, DownloadAction, NewTabAction, SwitchTabAction, GoBackAction, WaitAction, MediaAction, AskUserAction, DoneAction, FailAction],
    Field(discriminator="action"),
]
_ADAPTER = TypeAdapter(BrowserAction)

ACTION_SCHEMA_HELP = """Respond with ONE JSON object, one of the shapes below. Write "reason" FIRST — work out the choice there (compare the options against the task) — and only then the action and the ref that match it.
When the actions right after this one are already certain from the CURRENT page (e.g. fill_form then click the button that submits it, type in a search box then press Enter), add them as "then": [ … ] (at most 4, same shapes, refs from this page). They run in order and stop automatically if a step fails, the page changes to another address, or a step needs the user's approval; you then see the page again. Never plan past something you cannot see yet:
{"reason":"…","action":"navigate","url":"https://…"}
{"reason":"…","action":"click","ref":"e12","target":"the element's visible name, copied from the list"}
{"reason":"…","action":"type","ref":"e7","text":"…","submit":false}
{"reason":"fill several fields at once (never submits)","action":"fill_form","fields":[{"ref":"e7","value":"text"},{"ref":"e9","option":"visible option"},{"ref":"e4","checked":true}]}
{"reason":"…","action":"upload","ref":"<the file input, or the Attach/Upload button>","file":"<one of the AVAILABLE FILES, or the name of a file on the user's PC as the user said it — Direct Act finds it in their authorized folders; never ask the user for a path>"}
{"reason":"…","action":"select","ref":"e9","option":"<visible option text>"}
{"reason":"…","action":"check","ref":"e4","checked":true}
{"reason":"…","action":"press","key":"Enter|Tab|Escape|ArrowDown|ArrowUp|PageDown|PageUp|Space"}
{"reason":"…","action":"scroll","direction":"down|up|top|bottom"}
{"reason":"…","action":"read","ref":"e3"(optional)}
{"reason":"…","action":"read_document","url":"optional, default current tab","pages":"optional e.g. 1-3","query":"what to look for"}
{"reason":"element that starts the file download","action":"download","ref":"e5"}
{"reason":"…","action":"new_tab","url":"https://…"(optional)} | {"reason":"…","action":"switch_tab","index":0} | {"reason":"…","action":"go_back"}
{"reason":"…","action":"wait","seconds":2,"for_text":"optional text to wait for"}
{"reason":"control/check the page's main video or audio","action":"media","command":"play|pause|mute|unmute|status"}
{"reason":"…","action":"ask_user","question":"ALL missing essentials in one question","options":["optional shortlist choice", "…"]}
{"action":"done","summary":"what was accomplished, with evidence from the page","evidence_text":["exact short quote(s) from the CURRENT page or text read that prove it"]}
{"action":"fail","summary":"why the task cannot be completed"}"""


def parse_action(data: Any) -> BrowserAction:
    """Validate raw LLM output into a typed action (raises pydantic.ValidationError)."""
    return _ADAPTER.validate_python(data)


class ActionErrorKind(str, Enum):
    ELEMENT_NOT_FOUND = "element_not_found"
    ELEMENT_DISABLED = "element_disabled"
    NAVIGATION_FAILED = "navigation_failed"
    BLOCKED_BY_POLICY = "blocked_by_policy"
    TIMEOUT = "timeout"
    INVALID_TARGET = "invalid_target"
    BROWSER_ERROR = "browser_error"


class ActionError(RuntimeError):
    def __init__(self, kind: ActionErrorKind, message: str) -> None:
        super().__init__(message)
        self.kind = kind


class ActionResult(BaseModel):
    ok: bool = True
    detail: str = ""
    page: Any = None            # page to continue on (tabs may change)
    text: Optional[str] = None  # read output
    artifact: Optional[dict] = None  # document/download metadata for memory

    model_config = {"arbitrary_types_allowed": True}


async def _preflight_redirects(url: str, intended_hosts, max_hops: int = 5) -> None:
    """Opt-in TCP mode only (no egress proxy): walk the redirect chain WITHOUT cookies or
    credentials and refuse if any hop leads to a blocked or unapproved internal address.
    Partial mitigation: a server can answer the later in-browser request differently."""
    import httpx
    from urllib.parse import urljoin
    from app.services.browser.network_policy import NetLevel, classify_url_resolved
    current = url
    async with httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=10.0,
                                 headers={"User-Agent": "DirectAct-preflight"}) as client:
        for _ in range(max_hops + 1):
            net = await classify_url_resolved(current, intended_hosts)
            if net.level != NetLevel.ALLOW:
                raise ActionError(ActionErrorKind.BLOCKED_BY_POLICY,
                                  f"Not fetching: the document leads to {current[:120]} ({net.reason})")
            try:
                resp = await client.head(current)
                if resp.status_code in (405, 501):
                    resp = await client.get(current, headers={"Range": "bytes=0-0"})
            except httpx.HTTPError:
                return            # unreachable from here: Chrome will report the real error
            if resp.status_code not in (301, 302, 303, 307, 308) or "location" not in resp.headers:
                return
            current = urljoin(current, resp.headers["location"])
            if not re.match(r"^https?://", current, re.I):
                raise ActionError(ActionErrorKind.BLOCKED_BY_POLICY, "The document redirects to a non-web address")
    raise ActionError(ActionErrorKind.NAVIGATION_FAILED, "Too many redirects")


async def _load_in_chrome(page: Any, url: str, max_bytes: int,
                          intended_hosts=frozenset()) -> tuple[int, dict, bytes]:
    """Fetch a URL through Chrome itself via CDP and stream it with a hard size cap.

    Default (pipe) mode: Chrome's traffic goes through the egress proxy, which re-checks every
    hop, redirects included, at connection time with DNS pinning. Opt-in TCP mode has no proxy,
    so the redirect chain is pre-checked without cookies first (see _preflight_redirects)."""
    import base64
    from app.services.browser import egress_proxy
    if egress_proxy.proxy_for(page.context) is None:
        await _preflight_redirects(url, intended_hosts)
    cdp = await page.context.new_cdp_session(page)
    try:
        tree = await cdp.send("Page.getFrameTree")
        frame_id = tree["frameTree"]["frame"]["id"]
        res = await cdp.send("Network.loadNetworkResource", {
            "frameId": frame_id, "url": url,
            "options": {"disableCache": False, "includeCredentials": True},
        })
        resource = res.get("resource", {})
        if not resource.get("success"):
            status = int(resource.get("httpStatusCode") or 0)
            hdrs = {str(k).lower(): str(v) for k, v in (resource.get("headers") or {}).items()}
            if status == 403 and hdrs.get("x-direct-act-blocked"):
                raise ActionError(ActionErrorKind.BLOCKED_BY_POLICY,
                                  "Blocked by Direct Act's network policy (private/metadata address or redirect into one)")
            if status >= 400:
                return status, {}, b""
            raise ActionError(ActionErrorKind.NAVIGATION_FAILED,
                              f"Chrome could not load the document ({resource.get('netErrorName') or 'network error'}) "
                              "— blocked by Direct Act's network policy or unreachable")
        headers = {str(k).lower(): str(v) for k, v in (resource.get("headers") or {}).items()}
        if int(headers.get("content-length") or 0) > max_bytes:
            raise ActionError(ActionErrorKind.INVALID_TARGET, "Document is too large to read (over 25 MB)")
        stream = resource.get("stream")
        chunks, total = [], 0
        if stream:
            try:
                while True:
                    part = await cdp.send("IO.read", {"handle": stream, "size": 1 << 20})
                    data = part.get("data") or ""
                    raw = base64.b64decode(data) if part.get("base64Encoded") else data.encode("latin-1", "replace")
                    total += len(raw)
                    if total > max_bytes:
                        raise ActionError(ActionErrorKind.INVALID_TARGET, "Document is too large to read (over 25 MB)")
                    chunks.append(raw)
                    if part.get("eof"):
                        break
            finally:
                try:
                    await cdp.send("IO.close", {"handle": stream})
                except Exception:
                    pass
        return int(resource.get("httpStatusCode") or 200), headers, b"".join(chunks)
    finally:
        try:
            await cdp.detach()
        except Exception:
            pass


def guard_destination(url: str, intended_hosts=()) -> None:
    """Executor-level URL guard (defense in depth; the policy layer decides approvals)."""
    from app.services.browser.network_policy import NetLevel, classify_url
    verdict = security_guard.scan_url(url)
    if not verdict.allowed:
        raise ActionError(ActionErrorKind.BLOCKED_BY_POLICY, verdict.reason)
    net = classify_url(url, intended_hosts)
    if net.level == NetLevel.BLOCK:
        raise ActionError(ActionErrorKind.BLOCKED_BY_POLICY, net.reason)


class _FetchedDownload:
    """A file the browser opened in the tab instead of downloading, fetched with the page's own session.
    Offers the parts of Playwright's Download that the executor uses."""

    def __init__(self, url: str, data: bytes, mime: str, disposition: str = "") -> None:
        from urllib.parse import unquote, urlsplit
        self.url, self._data, self.mime = url, data, mime
        m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)', disposition or "", re.I)
        name = unquote(m.group(1)) if m else unquote(urlsplit(url).path.rsplit("/", 1)[-1])
        if "." not in name:
            ext = {"application/pdf": ".pdf", "text/plain": ".txt", "text/csv": ".csv", "image/png": ".png",
                   "image/jpeg": ".jpg", "application/json": ".json"}.get(mime, "")
            name = (name or "download") + ext
        self.suggested_filename = name

    async def save_as(self, path: str) -> None:
        with open(path, "wb") as fh:
            fh.write(self._data)

    async def cancel(self) -> None:
        return None


class BrowserActionExecutor:
    """Executes typed actions on a Playwright page. Never closes pages or the browser."""

    def __init__(self, timeout_ms: int = 15000, artifact_root: Optional[str] = None) -> None:
        self.timeout_ms = timeout_ms
        self.artifact_root = artifact_root

    def _artifact_dir(self, owner: Optional[tuple]) -> str:
        import os
        from app.core.config import settings
        root = self.artifact_root or os.path.join(os.path.expanduser(settings.browser_data_dir), "artifacts")
        user, task = (owner or ("anonymous", "task"))
        safe = lambda s: re.sub(r"[^A-Za-z0-9_-]", "_", str(s))[:64] or "x"  # noqa: E731
        path = os.path.join(root, safe(user), safe(task))
        os.makedirs(path, mode=0o700, exist_ok=True)
        return path

    def _locator(self, page: Any, ref: str):
        return page.locator(f'[{REF_ATTR}="{ref}"]').first

    async def _require(self, page: Any, ref: str):
        loc = self._locator(page, ref)
        if await loc.count() == 0:
            raise ActionError(ActionErrorKind.ELEMENT_NOT_FOUND, f"Element {ref} is no longer on the page")
        return loc

    async def execute(self, action: Any, page: Any, tabs: Optional[list[Any]] = None,
                      owner: Optional[tuple] = None, intended_hosts=(), local_files=()) -> ActionResult:
        try:
            if action.action == "read_document":
                return await self._read_document(action, page, frozenset(intended_hosts))
            if action.action == "download":
                return await self._download(action, page, owner)
            if action.action == "upload":
                return await self._upload(action, page, owner, frozenset(local_files))
            return await self._execute(action, page, tabs or [])
        except ActionError:
            raise
        except asyncio.TimeoutError as exc:
            raise ActionError(ActionErrorKind.TIMEOUT, f"{action.action} timed out") from exc
        except Exception as exc:  # Playwright errors → typed errors for recovery
            msg = str(exc).splitlines()[0][:300]
            low = msg.lower()
            if "timeout" in low:
                kind = ActionErrorKind.TIMEOUT
            elif "disabled" in low or "not enabled" in low:
                kind = ActionErrorKind.ELEMENT_DISABLED
            elif "net::" in low or "navigation" in low:
                kind = ActionErrorKind.NAVIGATION_FAILED
            else:
                kind = ActionErrorKind.BROWSER_ERROR
            raise ActionError(kind, msg) from exc

    async def _fill_field(self, page: Any, f: Any) -> str:
        """Fill one field according to what the element really is; report the verified value."""
        t = self.timeout_ms
        try:
            loc = await self._require(page, f.ref)
            info = await loc.evaluate("el => ({tag: el.tagName.toLowerCase(), type: (el.type || '').toLowerCase(), "
                                      "role: el.getAttribute('role') || ''})")
            if info["tag"] == "select" or (f.option is not None and f.value is None):
                option = f.option if f.option is not None else (f.value or "")
                try:
                    await loc.select_option(label=option, timeout=t)
                except Exception:
                    await loc.select_option(value=option, timeout=t)
                return f"selected '{option[:60]}'"
            if info["type"] in ("checkbox", "radio") or info["role"] in ("checkbox", "radio", "switch") \
                    or (f.checked is not None and f.value is None):
                want = True if f.checked is None else bool(f.checked)
                if info["type"] in ("checkbox", "radio"):
                    await loc.set_checked(want, timeout=t)
                else:
                    state = (await loc.get_attribute("aria-checked")) == "true"
                    if state != want:
                        await loc.click(timeout=t)
                return "checked" if want else "unchecked"
            if f.value is None:
                return "FAILED: no value given"
            await loc.scroll_into_view_if_needed(timeout=t)
            await _enter_text(loc, f.value, t)
            return await _verify_value(loc, f.value)
        except ActionError as err:
            return f"FAILED: {err}"
        except Exception as exc:
            return "FAILED: " + str(exc).splitlines()[0][:160]

    async def _upload(self, action: Any, page: Any, owner: Optional[tuple], local_files=frozenset()) -> ActionResult:
        import os
        # A local file the agent found for this task in the user's authorized folders (exact path), or a file
        # Direct Act holds for the user (its own downloads).
        path = action.file if action.file in local_files and os.path.isfile(action.file) else \
            resolve_user_file(owner, action.file, self.artifact_root)
        if path is None:
            raise ActionError(ActionErrorKind.INVALID_TARGET,
                              f"'{action.file}' was not found in your authorized folders")
        loc = await self._require(page, action.ref)
        if (await loc.evaluate("el => (el.type || '').toLowerCase()")) == "file":
            await loc.set_input_files(path, timeout=self.timeout_ms)
        else:
            # An "Attach"/"Upload" button: the page opens a file chooser; it is answered here, so no native
            # dialog is left open on the desktop.
            try:
                async with page.expect_file_chooser(timeout=8000) as fc:
                    await loc.click(timeout=self.timeout_ms)
                chooser = await fc.value
            except Exception:
                inputs = page.locator("input[type=file]")
                if await inputs.count() == 0:
                    raise ActionError(ActionErrorKind.INVALID_TARGET,
                                      "clicking this element did not open a file chooser; choose the page's "
                                      "Attach/Upload control (often a paper-clip or '+' button)")
                await inputs.last.set_input_files(path, timeout=self.timeout_ms)
                chooser = None
            if chooser is not None:
                await chooser.set_files(path)
        name = os.path.basename(path)
        stem = os.path.splitext(name)[0]
        seen = False
        for _ in range(20):           # proof: the page shows the file (name or stem) after attaching
            try:
                body = await page.evaluate("() => document.body ? document.body.innerText : ''")
            except Exception:
                body = ""
            if name.lower() in body.lower() or stem.lower() in body.lower():
                seen = True
                break
            await asyncio.sleep(0.5)
        return ActionResult(detail=f"Attached {name}" + ("; the page shows it" if seen else
                                                         " (the page does not show its name yet)"), page=page)

    async def _read_document(self, action: Any, page: Any, intended_hosts=frozenset()) -> ActionResult:
        from app.services.browser.documents import DocumentError, MAX_DOCUMENT_BYTES, extract_document_async
        url = (action.url or page.url or "").strip()
        if not re.match(r"^https?://", url, re.I):
            raise ActionError(ActionErrorKind.INVALID_TARGET, f"Cannot read a document from '{url[:80]}'")
        guard_destination(url, intended_hosts)
        from app.services.browser.network_policy import NetLevel, classify_url_resolved
        net = await classify_url_resolved(url, intended_hosts)
        if net.level != NetLevel.ALLOW:
            raise ActionError(ActionErrorKind.BLOCKED_BY_POLICY,
                              f"Not fetching {net.host or url}: {net.reason}. Ask the user to open it themselves.")
        # Loaded BY CHROME (CDP Network.loadNetworkResource): the request uses Chrome's own network
        # stack and the user's session inside the browser, passes through the egress proxy (every
        # redirect hop is re-validated there with DNS pinning), and no cookie ever leaves Chrome.
        status, headers, body = await _load_in_chrome(page, url, MAX_DOCUMENT_BYTES, intended_hosts)
        if status >= 400:
            raise ActionError(ActionErrorKind.NAVIGATION_FAILED, f"{url} answered HTTP {status}")
        try:
            doc = await extract_document_async(body, headers.get("content-type"), url.split("?")[0])
        except DocumentError as exc:
            raise ActionError(ActionErrorKind.INVALID_TARGET, str(exc)) from exc
        text = doc.passages(action.query, action.pages)
        name = url.split("?")[0].rstrip("/").rsplit("/", 1)[-1] or "document"
        return ActionResult(
            detail=f"Read {doc.kind.upper()} '{doc.title or name}' ({doc.page_count} page(s))", page=page, text=text,
            artifact={"kind": "document", "filename": name, "title": doc.title, "source_url": url,
                      "storage_path": None, "sha256": doc.sha256, "size": doc.size, "mime": doc.kind,
                      "page_count": doc.page_count, "content": doc.tagged_text()})

    async def _download(self, action: Any, page: Any, owner: Optional[tuple]) -> ActionResult:
        import hashlib
        import os
        from app.services.browser.documents import (
            DocumentError, extract_document_async, is_dangerous_filename, safe_filename,
        )
        loc = await self._require(page, action.ref)
        await loc.scroll_into_view_if_needed(timeout=self.timeout_ms)
        download = await self._click_for_download(page, loc)
        name = safe_filename(download.suggested_filename)
        if is_dangerous_filename(name):
            await download.cancel()
            raise ActionError(ActionErrorKind.BLOCKED_BY_POLICY,
                              f"Refused to keep '{name}': executable/installer files are never downloaded by the agent")
        folder = self._artifact_dir(owner)
        target = os.path.join(folder, name)
        base, ext = os.path.splitext(target)
        n = 1
        while os.path.exists(target):
            target = f"{base} ({n}){ext}"
            n += 1
        await download.save_as(target)
        from app.services.browser.documents import MAX_DOWNLOAD_BYTES
        size = os.path.getsize(target)
        if size > MAX_DOWNLOAD_BYTES:
            os.remove(target)
            raise ActionError(ActionErrorKind.BLOCKED_BY_POLICY,
                              f"Refused to keep '{name}': {size // (1024 * 1024)} MB is over the "
                              f"{MAX_DOWNLOAD_BYTES // (1024 * 1024)} MB download limit")
        used = _dir_bytes(os.path.dirname(folder))       # every task folder of this user
        if used > settings_quota_bytes():
            os.remove(target)
            raise ActionError(ActionErrorKind.BLOCKED_BY_POLICY,
                              f"Refused to keep '{name}': your downloaded files would use more than "
                              f"{_fmt_bytes(settings_quota_bytes())}, your storage limit. Delete old history in "
                              "Settings first.")
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
        with open(target, "rb") as fh:
            data = fh.read()
        art = {"kind": "download", "filename": os.path.basename(target), "source_url": download.url,
               "storage_path": target, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data),
               "mime": None, "page_count": None, "content": None, "title": ""}
        text = None
        try:
            doc = await extract_document_async(data, None, name)
            art.update(mime=doc.kind, page_count=doc.page_count, title=doc.title, content=doc.tagged_text())
            text = doc.passages(None, None, max_chars=3000)
        except DocumentError:
            pass  # not a readable document type — kept as a file reference only
        return ActionResult(detail=f"Downloaded {art['filename']} ({len(data)} bytes)", page=page, text=text,
                            artifact=art)

    async def _click_for_download(self, page: Any, loc: Any, limit_s: float = 60.0) -> Any:
        """Click a download link and get the file. Browsers either start a download or OPEN the file in the tab
        (PDFs, images, text): the second case is noticed as soon as the tab shows a non-HTML document and the
        file is fetched with the same session, instead of waiting for a download event that never comes."""
        import asyncio as _a
        waiter = _a.ensure_future(page.wait_for_event("download", timeout=int(limit_s * 1000)))
        start_url = page.url
        try:
            await loc.click(timeout=self.timeout_ms)
        except Exception:
            waiter.cancel()
            raise
        loop = _a.get_running_loop()
        deadline = loop.time() + limit_s
        checked = ""
        html_since = None
        try:
            while True:
                if waiter.done():
                    return waiter.result()
                url = page.url or ""
                if url and url != start_url and url != checked and not url.startswith(("about:", "chrome")):
                    checked = url
                    try:
                        resp = await page.context.request.get(url, timeout=self.timeout_ms)
                        ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
                        if resp.ok and ctype and ctype not in ("text/html", "application/xhtml+xml"):
                            return _FetchedDownload(url, await resp.body(), ctype,
                                                    resp.headers.get("content-disposition", ""))
                        html_since = loop.time()
                    except Exception:
                        html_since = loop.time()
                if html_since is not None and loop.time() - html_since > 4.0:
                    raise ActionError(ActionErrorKind.NAVIGATION_FAILED,
                                      "The link opened a web page, not a file: nothing was downloaded. Look on this "
                                      "page for the actual download link.")
                if loop.time() > deadline:
                    raise ActionError(ActionErrorKind.TIMEOUT, "No download started after clicking the link.")
                await _a.sleep(0.15)
        finally:
            if not waiter.done():
                waiter.cancel()

    async def _execute(self, action: Any, page: Any, tabs: list[Any]) -> ActionResult:
        t = self.timeout_ms
        kind = action.action
        if kind == "navigate":
            guard_destination(action.url)
            resp = await page.goto(action.url, wait_until="domcontentloaded", timeout=30000)
            status = resp.status if resp is not None else 0
            if status >= 400:
                raise ActionError(ActionErrorKind.NAVIGATION_FAILED, f"{action.url} answered HTTP {status}")
            return ActionResult(detail=f"Opened {page.url}", page=page)
        if kind == "click":
            loc = await self._require(page, action.ref)
            await loc.scroll_into_view_if_needed(timeout=t)
            how = ""
            try:
                await loc.click(timeout=min(t, 8000))
            except Exception as exc:
                msg = str(exc)
                # Fallbacks a person's browser would also accept: keyboard activation of the focused control,
                # then the element's own click() (sticky headers, transformed containers and "outside of the
                # viewport" buy boxes defeat pointer clicks but not these). Never used to reach hidden controls.
                if await loc.is_visible():
                    for method in ("keyboard", "dom"):
                        try:
                            if method == "keyboard":
                                await loc.focus(timeout=2000)
                                await page.keyboard.press("Enter")
                            else:
                                await loc.evaluate("el => el.click()")
                            how = f" (pointer click failed; activated via {method})"
                            break
                        except Exception:
                            continue
                if how:
                    await asyncio.sleep(0.5)
                    return ActionResult(detail=f"Clicked {action.ref}{how}", page=page)
                if "intercepts pointer events" in msg:
                    # Diagnose instead of retrying blindly: name what covers the element.
                    cover = re.search(r"<([a-z0-9-]+)[^>]*>.*?intercepts pointer events", msg, re.S | re.I)
                    raise ActionError(ActionErrorKind.ELEMENT_DISABLED,
                                      "the element is covered by another element"
                                      + (f" (<{cover.group(1)}>)" if cover else "")
                                      + " — close the overlay/pop-up or pick the element inside it") from exc
                if "not visible" in msg or "outside of the viewport" in msg:
                    raise ActionError(ActionErrorKind.ELEMENT_NOT_FOUND,
                                      "the element is not visible any more (the page changed) — re-read the page") from exc
                raise
            await asyncio.sleep(0.3)        # let the page react (pop-ups, suggestion lists, client-side routing)
            return ActionResult(detail=f"Clicked {action.ref}", page=page)
        if kind == "type":
            loc = await self._require(page, action.ref)
            how = await _enter_text(loc, action.text, t)
            check = await _verify_value(loc, action.text)
            suggestions = "" if action.submit else await _suggestions_after_typing(page, action.text)
            if action.submit:
                await loc.press("Enter", timeout=t)
            return ActionResult(detail=f"Typed into {action.ref} ({how}; {check}){suggestions}", page=page)
        if kind == "fill_form":
            notes = []
            for f in action.fields:
                notes.append(f"{f.ref}: " + await self._fill_field(page, f))
            problems = [n for n in notes if "MISMATCH" in n or "FAILED" in n]
            detail = f"Filled {len(action.fields) - len(problems)}/{len(action.fields)} field(s): " + "; ".join(notes)
            return ActionResult(detail=detail[:1500], page=page)
        if kind == "select":
            loc = await self._require(page, action.ref)
            try:
                await loc.select_option(label=action.option, timeout=t)
            except Exception:
                await loc.select_option(value=action.option, timeout=t)
            return ActionResult(detail=f"Selected '{action.option}' in {action.ref}", page=page)
        if kind == "check":
            loc = await self._require(page, action.ref)
            await loc.set_checked(action.checked, timeout=t)
            return ActionResult(detail=f"{'Checked' if action.checked else 'Unchecked'} {action.ref}", page=page)
        if kind == "press":
            await page.keyboard.press(action.key)
            return ActionResult(detail=f"Pressed {action.key}", page=page)
        if kind == "scroll":
            script = {"down": "window.scrollBy(0, innerHeight*0.8)", "up": "window.scrollBy(0, -innerHeight*0.8)",
                      "top": "window.scrollTo(0, 0)", "bottom": "window.scrollTo(0, document.body.scrollHeight)"}
            await page.evaluate(script[action.direction])
            return ActionResult(detail=f"Scrolled {action.direction}", page=page)
        if kind == "read":
            if action.ref:
                loc = await self._require(page, action.ref)
                txt = await loc.inner_text(timeout=t)
            else:
                txt = await page.evaluate("document.body ? document.body.innerText : ''")
            txt = " ".join((txt or "").split())[:3000]
            return ActionResult(detail=f"Read {len(txt)} characters", page=page, text=txt)
        if kind == "new_tab":
            new_page = await page.context.new_page()
            try:   # in the user's own Chrome, remember which tabs belong to the agent
                from app.services.browser_session import register_agent_page
                register_agent_page(new_page)
            except Exception:
                pass
            if action.url:
                guard_destination(action.url)
                await new_page.goto(action.url, wait_until="domcontentloaded", timeout=30000)
            return ActionResult(detail="Opened a new tab", page=new_page)
        if kind == "switch_tab":
            if not 0 <= action.index < len(tabs):
                raise ActionError(ActionErrorKind.INVALID_TARGET, f"There is no tab #{action.index}")
            target = tabs[action.index]
            await target.bring_to_front()
            return ActionResult(detail=f"Switched to tab #{action.index}", page=target)
        if kind == "go_back":
            await page.go_back(wait_until="domcontentloaded", timeout=30000)
            return ActionResult(detail="Went back", page=page)
        if kind == "media":
            state = await page.evaluate(_MEDIA_JS, action.command)
            if not state.get("found"):
                raise ActionError(ActionErrorKind.ELEMENT_NOT_FOUND, "There is no video or audio element on this page")
            if action.command in ("play", "status"):
                await asyncio.sleep(1.0)            # observe real progress instead of trusting the call
                later = await page.evaluate(_MEDIA_JS, "status")
                state["advancing"] = bool(later.get("found")) and later.get("time", 0) > state.get("time", 0) \
                    and not later.get("paused")
                state["time"] = later.get("time", state.get("time"))
            return ActionResult(detail=_media_summary(action.command, state), page=page)
        if kind == "wait":
            if action.for_text:
                await page.get_by_text(action.for_text).first.wait_for(timeout=int(action.seconds * 1000))
            else:
                await asyncio.sleep(action.seconds)
            return ActionResult(detail="Waited", page=page)
        raise ActionError(ActionErrorKind.INVALID_TARGET, f"'{kind}' is not an executable action")


_FIELD_KIND_JS = """el => ({
  tag: el.tagName.toLowerCase(), type: (el.type || '').toLowerCase(), role: el.getAttribute('role') || '',
  rich: el.isContentEditable && !['INPUT','TEXTAREA'].includes(el.tagName),
  auto: !!(el.getAttribute('aria-autocomplete') || el.getAttribute('list') || el.getAttribute('aria-haspopup') ||
           el.getAttribute('aria-controls') || el.getAttribute('aria-owns') || el.getAttribute('role') === 'combobox' ||
           (el.getAttribute('autocomplete') || '').toLowerCase() === 'off')
})"""


async def _enter_text(loc: Any, text: str, timeout: int) -> str:
    """Put text into a field the way a person would, so the site's own scripts notice it.

    ``fill()`` only sets the value and fires one ``input`` event. Autocomplete boxes (city pickers, recipient
    boxes, search-as-you-type), React/Vue controlled inputs and key-driven widgets listen for real key events:
    after ``fill()`` they show no suggestions and often reset the field on blur — the agent then saw an empty or
    unchanged field and typed again, forever. Short single-line text is therefore typed key by key (after clearing
    the field); long text and multi-line editors keep the fast ``fill()``. Generic: no site-specific selectors."""
    try:
        info = await loc.evaluate(_FIELD_KIND_JS)
    except Exception:
        info = {"tag": "", "type": "", "role": "", "rich": False, "auto": False}
    native_typed = info.get("type") in ("date", "time", "datetime-local", "month", "week", "number", "range",
                                        "color", "file", "checkbox", "radio", "password")
    single_line = (info.get("tag") == "input" or info.get("role") in ("combobox", "searchbox")) \
        and not info.get("rich") and info.get("tag") != "textarea" and not native_typed
    if single_line and "\n" in text.strip() and info.get("tag") == "input":
        # A one-line box (subject, title, name, search …) cannot hold a multi-line message: the text belongs in
        # the multi-line editor (message body). Refuse instead of silently putting the body in the wrong field.
        raise ActionError(ActionErrorKind.INVALID_TARGET,
                          "this is a single-line field, but the text has several lines; put multi-line text "
                          "(a message body) into the multi-line text area or editor")
    keyed = single_line and len(text) <= 120 and "\n" not in text
    if not keyed:
        await loc.fill(text, timeout=timeout)
        return "filled"
    try:
        await loc.click(timeout=min(timeout, 5000))
    except Exception:
        try:
            await loc.focus(timeout=min(timeout, 3000))
        except Exception:
            pass
    try:
        await loc.fill("", timeout=timeout)
        await loc.press_sequentially(text, delay=45 if info.get("auto") else 20, timeout=max(timeout, 30000))
    except Exception:
        await loc.fill(text, timeout=timeout)       # last resort: still put the value in
        return "filled"
    await asyncio.sleep(0.6 if info.get("auto") else 0.2)   # let suggestion lists render
    return "typed key by key"


_SUGGESTIONS_JS = r"""(typed) => {
  const vis = (el) => { const r = el.getBoundingClientRect(); const st = getComputedStyle(el);
    return r.width > 1 && r.height > 1 && st.visibility !== 'hidden' && st.display !== 'none'; };
  const clean = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const opts = Array.from(document.querySelectorAll('[role=option]')).filter(vis);
  const lists = Array.from(document.querySelectorAll('[role=listbox],datalist')).filter(vis);
  const active = document.activeElement;
  const expanded = active && active.getAttribute && active.getAttribute('aria-expanded') === 'true';
  // Sites without ARIA markup: short, visible, clickable (cursor:pointer) entries that contain the typed text.
  const want = clean(typed).toLowerCase();
  let generic = [];
  if (!opts.length && want.length >= 2) {
    for (const el of document.querySelectorAll('li,a,div,span,p,td,button')) {
      if (generic.length >= 12) break;
      if (el === active || el.contains(active)) continue;
      const t = clean(el.innerText);
      if (!t || t.length > 80 || !t.toLowerCase().includes(want.slice(0, 24))) continue;
      if (getComputedStyle(el).cursor !== 'pointer' || !vis(el)) continue;
      if (el.parentElement && getComputedStyle(el.parentElement).cursor === 'pointer') continue;
      generic.push(t);
    }
  }
  const found = opts.length ? opts.map(o => clean(o.innerText || o.getAttribute('aria-label'))) : generic;
  return { options: found.slice(0, 8).map(o => o.slice(0, 80)), count: found.length, lists: lists.length, expanded };
}"""


async def _suggestions_after_typing(page: Any, typed: str = "") -> str:
    """Tell the planner when typing opened a suggestion list: the value usually only counts once one of the
    suggestions is picked (typing it again does not help)."""
    try:
        s = await page.evaluate(_SUGGESTIONS_JS, typed or "")
    except Exception:
        return ""
    if s.get("count"):
        shown = "; ".join(o for o in s.get("options", []) if o)
        return (f". A suggestion list opened with {s['count']} option(s)" + (f": {shown}" if shown else "")
                + " — select the matching suggestion next (do not type again)")
    if s.get("lists") or s.get("expanded"):
        return ". A suggestion list opened — select the matching entry next (do not type again)"
    return ""


async def _verify_value(loc: Any, intended: str) -> str:
    """Read a field back after filling it (inputs, textareas and rich-text editors)."""
    try:
        actual = await loc.evaluate(
            "el => ('value' in el && ['INPUT','TEXTAREA','SELECT'].includes(el.tagName)) ? el.value : el.innerText")
    except Exception:
        return "value not verifiable"
    norm = lambda s: " ".join(str(s or "").split()).lower()  # noqa: E731
    a, b = norm(actual), norm(intended)
    if a == b or (b and b in a):
        return "value verified"
    if not a:
        return "MISMATCH: the field is empty after typing"
    return f"MISMATCH: the field now shows “{str(actual)[:120]}”"


def user_files_root(owner: Optional[tuple], artifact_root: Optional[str] = None) -> Optional[str]:
    import os
    from app.core.config import settings
    root = artifact_root or os.path.join(os.path.expanduser(settings.browser_data_dir), "artifacts")
    user = (owner or ("anonymous",))[0]
    folder = os.path.join(root, re.sub(r"[^A-Za-z0-9_-]", "_", str(user))[:64] or "x")
    return folder if os.path.isdir(folder) else None


def list_user_files(owner: Optional[tuple], artifact_root: Optional[str] = None, limit: int = 20) -> list[str]:
    """File names Direct Act holds for this user (their own downloads only), newest first."""
    import os
    folder = user_files_root(owner, artifact_root)
    if not folder:
        return []
    found = []
    for root, _dirs, files in os.walk(folder, followlinks=False):
        for f in files:
            p = os.path.join(root, f)
            if os.path.isfile(p) and not os.path.islink(p):
                found.append((os.path.getmtime(p), f))
    return [f for _, f in sorted(found, reverse=True)[:limit]]


def resolve_user_file(owner: Optional[tuple], name: str, artifact_root: Optional[str] = None) -> Optional[str]:
    """Resolve a bare file name inside this user's own artifact folder only (no paths, no links)."""
    import os
    folder = user_files_root(owner, artifact_root)
    base = os.path.basename(name or "")
    if not folder or not base or base != name or base in (".", ".."):
        return None
    best = None
    real_root = os.path.realpath(folder)
    for root, _dirs, files in os.walk(folder, followlinks=False):
        if base in files:
            p = os.path.join(root, base)
            if os.path.isfile(p) and not os.path.islink(p) and os.path.realpath(p).startswith(real_root + os.sep):
                if best is None or os.path.getmtime(p) > os.path.getmtime(best):
                    best = p
    return best


# Fixed media control code (the model only chooses the command). Picks the largest visible media element.
_MEDIA_JS = r"""
async (command) => {
  const els = Array.from(document.querySelectorAll('video,audio'));
  const area = (el) => { const r = el.getBoundingClientRect(); return el.tagName === 'AUDIO' ? 1 : r.width * r.height; };
  const el = els.filter(e => area(e) > 0).sort((a, b) => area(b) - area(a))[0];
  if (!el) return { found: false };
  let error = null;
  try {
    if (command === 'play') {
      try { await el.play(); } catch (e) { el.muted = true; await el.play(); error = 'autoplay with sound was blocked; playing muted'; }
    } else if (command === 'pause') el.pause();
    else if (command === 'mute') el.muted = true;
    else if (command === 'unmute') el.muted = false;
  } catch (e) { error = String(e && e.message || e).slice(0, 160); }
  return { found: true, kind: el.tagName.toLowerCase(), paused: el.paused, ended: el.ended, muted: el.muted,
           time: Math.round(el.currentTime * 10) / 10, duration: isFinite(el.duration) ? Math.round(el.duration) : null,
           error };
}
"""


def _media_summary(command: str, st: dict) -> str:
    bits = [f"{st.get('kind', 'media')} {command}:", "paused" if st.get("paused") else "playing",
            f"at {st.get('time')}s" + (f" of {st.get('duration')}s" if st.get("duration") else "")]
    if "advancing" in st:
        bits.append("playback VERIFIED (time advancing)" if st["advancing"] else "playback NOT advancing")
    if st.get("muted"):
        bits.append("muted")
    if st.get("error"):
        bits.append(f"note: {st['error']}")
    return " ".join(bits)


def settings_quota_bytes() -> int:
    from app.core.config import settings
    return int(settings.max_artifact_bytes_per_user)


def _fmt_bytes(n: int) -> str:
    for unit, size in (("GB", 1024 ** 3), ("MB", 1024 ** 2), ("KB", 1024)):
        if n >= size:
            return f"{n / size:.0f} {unit}"
    return f"{n} bytes"


def _dir_bytes(path: str) -> int:
    """Total size of regular files under path (symlinks not followed)."""
    import os
    total = 0
    for root, _dirs, files in os.walk(path, followlinks=False):
        for f in files:
            try:
                st = os.lstat(os.path.join(root, f))
                total += st.st_size
            except OSError:
                pass
    return total
