"""
Browser Inspection Engine
=========================
Captures the live state of a page for the AI planner without site-specific
assumptions: title, URL, visible text, headings and every visible interactive
element with its role, accessible name and form semantics.

Each interactive element is tagged with a ``data-directact-ref`` attribute
("e1", "e2", …). The planner refers to elements by these refs, and the action
executor resolves them with a single attribute selector — no hardcoded CSS or
XPath. Password and payment-card values are never read back.

It also detects situations that need a human: login forms, one-time codes /
2FA, CAPTCHAs and browser security interstitials.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Optional

REF_ATTR = "data-directact-ref"

_SNAPSHOT_JS = r"""
(maxElements) => {
  const REF = 'data-directact-ref';
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const st = getComputedStyle(el);
    return st.visibility !== 'hidden' && st.display !== 'none' && parseFloat(st.opacity || '1') > 0.05;
  };
  const text = (s, n) => (s || '').replace(/\s+/g, ' ').trim().slice(0, n);
  const labelFor = (el) => {
    if (el.id) { const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l) return l.innerText; }
    const wrap = el.closest('label'); return wrap ? wrap.innerText : '';
  };
  const accName = (el) => text(
    el.getAttribute('aria-label') ||
    (el.getAttribute('aria-labelledby') || '').split(/\s+/).map(id => document.getElementById(id)?.innerText || '').join(' ') ||
    labelFor(el) || el.getAttribute('placeholder') || el.getAttribute('title') || el.getAttribute('alt') ||
    (['INPUT','TEXTAREA','SELECT'].includes(el.tagName) ? '' : el.innerText) || el.value || '', 120);
  const sensitive = (el) => {
    const t = (el.type || '').toLowerCase();
    const ac = (el.getAttribute('autocomplete') || '').toLowerCase();
    const nm = ((el.name || '') + ' ' + (el.id || '')).toLowerCase();
    return t === 'password' || ac.startsWith('cc-') || /card.?num|cvv|cvc|security.?code/.test(nm);
  };
  // Generic advertising markers (attributes/labels used by ad slots and ad networks,
  // the HTML rel="sponsored" convention, and visible "Sponsored"/"Ad" badges).
  const AD_ATTR = /(^|[\s_-])(ad|ads|advert|advertisement|adslot|ad-slot|adunit|ad-unit|adsbygoogle|sponsor|sponsored|promoted|promo-ad|dfp)([\s_-]|$)/i;
  const AD_HREF = /(doubleclick\.net|googleadservices\.com|googlesyndication\.com|\/aclk\?|adclick|adservice|\/pagead\/|ads\.[a-z0-9-]+\.[a-z]+\/|[?&](gclid|adurl)=)/i;
  const AD_BADGE = /^(sponsored|ad|ads|advertisement|promoted|anzeige|publicité|patrocinado)\s*[:·•|-]?$/i;
  const isAd = (el) => {
    if ((el.getAttribute('rel') || '').toLowerCase().includes('sponsored')) return true;
    if (el.tagName === 'A' && AD_HREF.test(el.getAttribute('href') || '')) return true;
    let node = el;
    for (let depth = 0; node && depth < 7; depth++, node = node.parentElement) {
      const attrs = [node.id, typeof node.className === 'string' ? node.className : '', node.getAttribute && node.getAttribute('aria-label'),
                     node.getAttribute && node.getAttribute('data-ad'), node.getAttribute && node.getAttribute('data-testid')].join(' ');
      if (AD_ATTR.test(attrs) || (node.hasAttribute && (node.hasAttribute('data-ad-slot') || node.hasAttribute('data-ad-client')))) return true;
      if (depth > 0 && depth < 4 && node.querySelector) {
        const badge = Array.from(node.children || []).find(c => c !== el && !c.contains(el) && AD_BADGE.test(text(c.innerText, 30)));
        if (badge) return true;
      }
    }
    return false;
  };
  const SKIP_AD = /^(skip( ad| ads)?|skip in \d+|close ad|ad schließen)\b/i;
  const inDialog = (el) => !!el.closest('[role=dialog],[role=alertdialog],[aria-modal=true],dialog[open]');
  const SEL = 'a[href],button,input:not([type=hidden]),select,textarea,summary,[contenteditable=""],[contenteditable=true],[contenteditable=plaintext-only],' +
    '[role=button],[role=link],[role=tab],[role=checkbox],[role=radio],[role=menuitem],[role=menuitemcheckbox],[role=menuitemradio],[role=option],[role=switch],[role=combobox],[role=searchbox],[role=textbox],[role=spinbutton],[role=slider],[role=treeitem],[onclick],[tabindex]:not([tabindex="-1"])';
  const richText = (el) => el.isContentEditable && !['INPUT','TEXTAREA'].includes(el.tagName);
  // A rich-text editor nested inside another editable element is the same field.
  const nestedEditable = (el) => richText(el) && el.parentElement && el.parentElement.isContentEditable;
  // Refs are STABLE across readings: an element keeps its ref while it stays on the page, so a ref the planner
  // saw earlier can never silently point at a different element after the page re-renders.
  const previous = Array.from(document.querySelectorAll(`[${REF}]`));
  // ── 1. Candidates: semantic controls, plus generic "looks clickable" elements (cursor:pointer)
  //       that many sites use for autocomplete suggestions, seat maps, result cards, date cells …
  const vw = innerWidth, vh = innerHeight;
  const inView = (el) => { const r = el.getBoundingClientRect(); return r.bottom > 0 && r.right > 0 && r.top < vh && r.left < vw; };
  const isFile = (el) => el.tagName === 'INPUT' && (el.type || '').toLowerCase() === 'file';
  const semantic = [];
  for (const el of document.querySelectorAll(SEL)) {
    if (semantic.length >= 3000) break;
    if (!isFile(el) && !visible(el)) continue;
    if (nestedEditable(el)) continue;
    semantic.push(el);
  }
  const semanticSet = new Set(semantic);
  const dialogs = Array.from(document.querySelectorAll('[role=dialog],[role=alertdialog],[aria-modal=true],dialog[open]')).filter(visible);
  const topDialog = dialogs.length ? dialogs[dialogs.length - 1] : null;
  const POPUP = '[role=listbox],[role=menu],[role=grid],[role=tree],[role=dialog],[role=alertdialog],[aria-modal=true],dialog[open]';
  const pointer = [];
  let scanned = 0;
  for (const el of document.querySelectorAll('li,div,span,td,th,label,img,svg,p,article,section,i')) {
    if (pointer.length >= 150 || ++scanned > 8000) break;
    if (semanticSet.has(el)) continue;
    if (!(inView(el) || el.closest(POPUP))) continue;
    if (!visible(el)) continue;
    const st = getComputedStyle(el);
    if (st.cursor !== 'pointer') continue;
    const parent = el.parentElement;
    if (parent && getComputedStyle(parent).cursor === 'pointer') continue;      // outermost clickable only
    if (el.closest(SEL)) continue;                                               // inside a semantic control
    if (el.querySelector(SEL)) continue;                                         // wraps real controls
    const label = el.getAttribute('aria-label') || el.getAttribute('title') || el.getAttribute('alt') || '';
    const txt = text(el.innerText, 200);
    if (txt.length > 160 && !label) continue;                                    // a big container, not a control
    pointer.push(el);
  }
  // ── 2. Priority: the open dialog / suggestion list / focused form first, then what is in view.
  //       (A fixed cap in document order used to drop dialogs and pop-ups appended at the end of the page.)
  const focused = document.activeElement && document.activeElement !== document.body ? document.activeElement : null;
  const focusForm = focused ? focused.closest('form') : null;
  const prio = (el) => {
    let p = 0;
    if (topDialog && topDialog.contains(el)) p += 4;
    if (el.closest('[role=listbox],[role=menu],[role=option]') || el.getAttribute('role') === 'option') p += 4;
    if (focused && (el === focused || (focusForm && focusForm.contains(el)))) p += 3;
    if (inView(el)) p += 2;
    if (['INPUT','SELECT','TEXTAREA'].includes(el.tagName) || el.isContentEditable) p += 1;
    return p;
  };
  const all = semantic.concat(pointer).map((el, i) => ({ el, p: prio(el), i, clickable: i >= semantic.length }));
  all.sort((a, b) => (b.p - a.p) || (a.i - b.i));
  const chosen = all.slice(0, maxElements);
  chosen.sort((a, b) => (a.el === b.el) ? 0 : (a.el.compareDocumentPosition(b.el) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1));
  const out = [];
  const keep = new Set(chosen.map(c => c.el));
  previous.forEach(el => { if (!keep.has(el)) el.removeAttribute(REF); });
  const used = new Set();
  let seq = window.__directactRefSeq || 0;
  for (const { el } of chosen) {
    const old = el.getAttribute(REF);
    const m = /^e(\d+)$/.exec(old || '');
    if (m && !used.has(old)) { used.add(old); seq = Math.max(seq, +m[1]); } else if (old) el.removeAttribute(REF);
  }
  for (const { el, p, clickable } of chosen) {
    const fileInput = isFile(el);
    let ref = el.getAttribute(REF);
    if (!ref) { ref = 'e' + (++seq); el.setAttribute(REF, ref); }
    const tag = el.tagName.toLowerCase();
    const role = el.getAttribute('role') || (tag === 'a' ? 'link' : tag === 'button' ? 'button' : tag === 'select' ? 'combobox' :
      tag === 'textarea' ? 'textbox' : tag === 'input' ? (['checkbox','radio'].includes(el.type) ? el.type :
      ['submit','button','reset'].includes(el.type) ? 'button' : el.type === 'file' ? 'file-upload' : 'textbox') :
      richText(el) ? 'textbox' : tag);
    const item = { ref, tag, role, name: richText(el) ? text(el.getAttribute('aria-label') ||
      (el.getAttribute('aria-labelledby') || '').split(/\s+/).map(id => document.getElementById(id)?.innerText || '').join(' ') ||
      el.getAttribute('data-placeholder') || el.getAttribute('placeholder') || el.getAttribute('title') || 'rich-text editor', 120)
      : accName(el) };
    item.prio = p;
    if (clickable) {
      item.role = 'clickable';
      if (!item.name) { const r = el.getBoundingClientRect(); item.name = `(unlabeled ${Math.round(r.width)}x${Math.round(r.height)} at ${Math.round(r.left)},${Math.round(r.top)})`; }
    }
    if (el === focused) item.focused = true;
    if (el.getAttribute('aria-expanded') === 'true') item.expanded = true;
    if (el.getAttribute('aria-selected') === 'true') item.selected = true;
    if (richText(el)) { item.rich_text = true; item.value = text(el.innerText, 300); }
    if (fileInput) { item.accept = text(el.getAttribute('accept'), 80); if (!visible(el)) item.hidden_input = true; }
    if (['input','textarea','select'].includes(tag)) {
      if (el.getAttribute('name')) item.field = text(el.getAttribute('name'), 40);
      if (el.getAttribute('placeholder') && el.getAttribute('placeholder') !== item.name) item.placeholder = text(el.getAttribute('placeholder'), 60);
    }
    if (el.required || el.getAttribute('aria-required') === 'true') item.required = true;
    if (el.getAttribute('aria-invalid') === 'true') item.invalid = true;
    if (el.type) item.type = el.type;
    if (el.getAttribute('autocomplete')) item.autocomplete = el.getAttribute('autocomplete');
    if (tag === 'a') item.href = text(el.getAttribute('href'), 160);
    if (['input','textarea','select'].includes(tag) && !fileInput) item.value = sensitive(el) ? (el.value ? '***' : '') : text(el.value, 300);
    if (fileInput && el.files && el.files.length) item.value = Array.from(el.files).map(f => f.name).join(', ').slice(0, 120);
    if (sensitive(el)) item.sensitive = true;
    if (SKIP_AD.test(item.name)) item.skip_ad = true;
    else if (isAd(el)) item.ad = true;
    if (inDialog(el)) item.in_dialog = true;
    if (el.disabled || el.getAttribute('aria-disabled') === 'true') item.disabled = true;
    if (el.checked !== undefined && ['checkbox','radio'].includes(el.type)) item.checked = !!el.checked;
    if (tag === 'select') {
      item.options = Array.from(el.options).slice(0, 40).map(o => text(o.text, 60));
      if (el.selectedIndex >= 0 && el.options[el.selectedIndex]) item.value = text(el.options[el.selectedIndex].text, 80);
    }
    const form = el.closest('form');
    if (form && ((tag === 'button' && (!el.getAttribute('type') || el.type === 'submit')) ||
                 (tag === 'input' && ['submit', 'image'].includes(el.type)))) {
      // A submit control: how many data fields does the form it sends have? (a lone search box is not a form submission)
      item.submits = Array.from(form.elements).filter(f => ['INPUT','SELECT','TEXTAREA'].includes(f.tagName) &&
        !['hidden','submit','button','reset','image','search'].includes((f.type || '').toLowerCase()) &&
        f.getAttribute('role') !== 'searchbox' && visible(f)).length;
    }
    if (form) item.form = text(form.getAttribute('aria-label') || form.getAttribute('name') || form.getAttribute('action') || form.id, 60);
    out.push(item);
  }
  const bodyText = text(document.body ? document.body.innerText : '', 4000);
  const lower = (bodyText + ' ' + document.title).toLowerCase();
  // What the person actually sees first: the open dialog, then the text in the viewport, then the rest.
  const dialogText = topDialog ? text(topDialog.innerText, 1500) : '';
  let viewText = '';
  if (document.body) {
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    const parts = []; let len = 0; let node;
    while ((node = walker.nextNode()) && len < 2500) {
      const t = (node.nodeValue || '').replace(/\s+/g, ' ').trim();
      if (!t || !node.parentElement) continue;
      const pe = node.parentElement;
      if (['SCRIPT','STYLE','NOSCRIPT'].includes(pe.tagName)) continue;
      const r = pe.getBoundingClientRect();
      if (r.bottom <= 0 || r.top >= vh || r.width < 1 || r.height < 1) continue;
      parts.push(t); len += t.length + 1;
    }
    viewText = text(parts.join(' '), 2500);
  }
  const composed = [dialogText && ('[open dialog] ' + dialogText), viewText && ('[in view] ' + viewText), '[page] ' + bodyText]
    .filter(Boolean).join('\n');
  const headText = (document.title + ' ' + Array.from(document.querySelectorAll('h1,h2')).filter(visible).slice(0, 4).map(h => h.innerText).join(' ')).toLowerCase();
  const errorPage = location.href.startsWith('chrome-error:') ||
    /(\b(404|500|502|503|504)\b|page not found|not found|something went wrong|server error|service unavailable|access denied|too many requests|temporarily unavailable|this site can.?t be reached|unexpected error|an error occurred|oops)/.test(headText);
  const listbox = Array.from(document.querySelectorAll('[role=listbox],[role=option]')).some(visible);
  // The site refuses automated access (bot walls / firewall pages): only the person can resolve it, if at all.
  const accessBlocked = /(you have been blocked|attention required|access denied|request (was )?blocked|unusual traffic|are you a robot|automated (queries|access)|error 1020|bot detection)/.test(headText + ' ' + lower.slice(0, 600));
  // Sign-in: a visible password field, or the first step of a two-step sign-in (an account/e-mail/phone
  // field on a page whose title or main heading says sign in / log in) — Google, Microsoft and many shops
  // show the password field only after the account step.
  const signInHead = /\b(sign ?in|log ?in|login)\b/i.test(document.title + ' ' +
    Array.from(document.querySelectorAll('h1,h2')).filter(visible).slice(0, 3).map(h => h.innerText).join(' '));
  const accountField = Array.from(document.querySelectorAll('input')).some(i => visible(i) &&
    (['email', 'tel'].includes((i.type || '').toLowerCase()) || /^(username|email|tel)$/i.test(i.getAttribute('autocomplete') || '')));
  const pw = Array.from(document.querySelectorAll('input[type=password]')).some(visible) || (signInHead && accountField);
  const otp = Array.from(document.querySelectorAll('input[autocomplete="one-time-code"]')).some(visible) ||
    /(verification code|enter the code|one-time (pass)?code|two-step verification|2-step verification|authenticator app)/.test(lower);
  const captchaFrame = Array.from(document.querySelectorAll('iframe')).some(f => /recaptcha|hcaptcha|turnstile|captcha|arkoselabs|funcaptcha/i.test(f.src || '') && visible(f));
  const captcha = captchaFrame || /(verify you are human|i'?m not a robot|complete the captcha|security check to continue)/.test(lower);
  // Media players: real playback state plus generic advertisement indicators around the player
  // (ad-state class/label markers, "Ad"/"Sponsored"/"Ad 1 of 2"/"Skip in N" badges). No site-specific selectors.
  const AD_STATE = /(^|[\s_-])(ad-showing|ad-playing|ad-interrupting|ad-container|ad-overlay|ad-break|adbreak|preroll|ad-module|ima-ad)([\s_-]|$)/i;
  const AD_TEXT = /(^|\n)\s*(ad|ads|advertisement|sponsored)\s*([·•:|-]|\d|$)|\bad \d+ of \d+\b|video will (play|start) after (the )?ad|skip (ad|ads|in \d+)|\bad ends in\b/i;
  const media = Array.from(document.querySelectorAll('video,audio')).filter(m => m.tagName === 'AUDIO' || visible(m)).slice(0, 4).map(m => {
    let node = m, ad = false;
    for (let d = 0; node && d < 6 && !ad; d++, node = node.parentElement) {
      const attrs = [node.id, typeof node.className === 'string' ? node.className : '', node.getAttribute && node.getAttribute('aria-label')].join(' ');
      if (AD_STATE.test(attrs)) ad = true;
      else if (d >= 1 && d <= 3 && AD_TEXT.test(text(node.innerText, 400))) ad = true;
    }
    return { kind: m.tagName.toLowerCase(), paused: m.paused, ended: m.ended, muted: m.muted,
             time: Math.round(m.currentTime * 10) / 10, duration: isFinite(m.duration) ? Math.round(m.duration) : null,
             ad_indicators: ad };
  });
  const alerts = Array.from(document.querySelectorAll('[role=alert],[aria-live=assertive],[aria-live=polite],.error,.alert'))
    .filter(visible).map(a => text(a.innerText, 160)).filter(Boolean).slice(0, 5);
  const modal = Array.from(document.querySelectorAll('[role=dialog],[role=alertdialog],[aria-modal=true],dialog[open]')).some(visible);
  const consent = /(we use cookies|cookie (settings|preferences|policy|consent)|accept (all )?cookies|manage (cookie|consent)|your privacy choices|consent to (our|the) use)/.test(lower);
  // Certificate / Safe Browsing interstitials only. A plain load failure ("This site can't be reached",
  // DNS/connection errors) is also a chrome-error: page but is a navigation failure the agent recovers from.
  window.__directactRefSeq = seq;
  const secWarn = /(your connection is not private|privacy error|deceptive site ahead|dangerous site|err_cert|err_ssl|security risk ahead|unsafe site)/.test(lower);
  return {
    url: location.href, title: document.title, text: composed,
    headings: Array.from(document.querySelectorAll('h1,h2,h3')).filter(visible).slice(0, 15).map(h => text(h.innerText, 100)),
    alerts, media, elements: out, signals: { login_form: pw, two_factor: otp, captcha, security_warning: secWarn, modal_open: modal, consent_banner: consent, error_page: errorPage, listbox_open: listbox, access_blocked: accessBlocked },
    scroll: { y: Math.round(scrollY), height: Math.round(document.documentElement.scrollHeight), viewport: innerHeight },
  };
}
"""


@dataclass
class PageElement:
    ref: str
    tag: str
    role: str
    name: str
    attrs: dict[str, Any] = field(default_factory=dict)

    def describe(self) -> str:
        bits = [f"[{self.ref}] {self.role}"]
        if self.name:
            bits.append(f'"{self.name}"')
        if self.attrs.get("rich_text"):
            bits.append("rich-text")
        for key in ("type", "field", "placeholder", "href", "value", "checked", "disabled", "form", "autocomplete",
                    "accept"):
            if key in self.attrs and self.attrs[key] not in ("", None):
                bits.append(f"{key}={self.attrs[key]}")
        if self.attrs.get("options"):
            bits.append("options=" + "|".join(self.attrs["options"][:10]))
        if self.attrs.get("required"):
            bits.append("required")
        if self.attrs.get("invalid"):
            bits.append("INVALID")
        if self.attrs.get("hidden_input"):
            bits.append("(hidden file input — use upload)")
        if self.attrs.get("sensitive"):
            bits.append("SENSITIVE")
        if self.attrs.get("ad"):
            bits.append("AD/SPONSORED(never click)")
        if self.attrs.get("skip_ad"):
            bits.append("SKIP-AD(allowed)")
        if self.attrs.get("in_dialog"):
            bits.append("in-dialog")
        if self.attrs.get("focused"):
            bits.append("FOCUSED")
        if self.attrs.get("expanded"):
            bits.append("expanded")
        if self.attrs.get("selected"):
            bits.append("selected")
        return " ".join(str(b) for b in bits)


@dataclass
class PageSnapshot:
    url: str
    title: str
    text: str
    headings: list[str]
    elements: list[PageElement]
    signals: dict[str, bool]
    scroll: dict[str, int]
    alerts: list[str] = field(default_factory=list)
    media: list[dict] = field(default_factory=list)

    def element(self, ref: str) -> Optional[PageElement]:
        return next((e for e in self.elements if e.ref == ref), None)

    @property
    def fingerprint(self) -> str:
        """Changes whenever the visible state changes (used for result verification).

        Loop detection does NOT rely on this (rotating banners make it change on almost every read); it uses
        ``progress_key`` and semantic action keys instead (see progress.py)."""
        values = "|".join(f"{e.role}:{e.name}:{e.attrs.get('value', '')}:{e.attrs.get('checked', '')}:"
                          f"{e.attrs.get('disabled', '')}:{e.attrs.get('expanded', '')}" for e in self.elements)
        sig = ",".join(k for k in ("modal_open", "listbox_open", "error_page") if self.signals.get(k))
        # Text still counts (a confirmation like "Message sent" may be text only), with digits masked so
        # ticking timers and live prices alone do not register as a change.
        text = re.sub(r"\d+", "#", self.text or "")
        raw = "\n".join([self.url, self.title, "|".join(self.headings), "|".join(self.alerts), sig, values, text])
        return hashlib.sha256(raw.encode()).hexdigest()[:16]

    @property
    def progress_key(self) -> str:
        """Coarse task-progress state: where we are (URL without fragment, headings, open dialog) and what the
        form fields hold. Used to tell real progress apart from activity (clicking around on the same state)."""
        fields = sorted(f"{e.role}:{e.name[:40]}={str(e.attrs.get('value', ''))[:60]}:{e.attrs.get('checked', '')}"
                        for e in self.elements
                        if e.role in ("textbox", "combobox", "searchbox", "checkbox", "radio", "spinbutton")
                        or e.tag == "select")
        dialog = [e.name for e in self.elements if e.attrs.get("in_dialog")][:5]
        url = (self.url or "").split("#", 1)[0]
        sig = ",".join(k for k in ("modal_open", "listbox_open", "error_page") if self.signals.get(k))
        raw = "\n".join([url, "|".join(self.headings[:6]), sig, "|".join(dialog), "|".join(fields)])
        return hashlib.sha256(raw.encode()).hexdigest()[:16]

    def prompt_elements(self, max_elements: int) -> list[PageElement]:
        """The most relevant elements (dialog, suggestion list, focused form, in view first), in page order."""
        if len(self.elements) <= max_elements:
            return list(self.elements)
        order = sorted(range(len(self.elements)), key=lambda i: (-int(self.elements[i].attrs.get("prio", 0) or 0), i))
        keep = sorted(order[:max_elements])
        return [self.elements[i] for i in keep]

    def to_prompt(self, max_elements: int = 150, max_text: int = 3000) -> str:
        lines = [f"URL: {self.url}", f"Title: {self.title}"]
        if self.headings:
            lines.append("Headings: " + " | ".join(self.headings))
        lines.append(f"Scroll: {self.scroll.get('y', 0)}/{self.scroll.get('height', 0)}")
        notes = [n for n, on in (("a dialog/overlay is open — deal with it first", self.signals.get("modal_open")),
                                 ("a cookie/consent banner is shown — prefer rejecting non-essential cookies",
                                  self.signals.get("consent_banner")),
                                 ("a suggestion/option list is open — pick the matching option from it (role option or "
                                  "clickable) instead of typing again", self.signals.get("listbox_open")),
                                 ("the site shows an ERROR page/message — diagnose it (reload, go back, try another "
                                  "route) before continuing", self.signals.get("error_page")),
                                 ("the site is BLOCKING automated access (firewall/bot check) — reloading will not help; "
                                  "try another route once, otherwise report it with fail", self.signals.get("access_blocked"))) if on]
        if notes:
            lines.append("Page notes: " + "; ".join(notes))
        if self.alerts:
            lines.append("Alerts/validation messages: " + " | ".join(self.alerts))
        for m in self.media:
            skip = [e for e in self.elements if e.attrs.get("skip_ad")]
            state = ("ended" if m.get("ended") else "paused" if m.get("paused") else "playing")
            line = (f"Media: {m.get('kind')} {state} at {m.get('time')}s"
                    + (f" of {m.get('duration')}s" if m.get("duration") else "") + (" (muted)" if m.get("muted") else ""))
            if m.get("ad_indicators"):
                line += ("; an ADVERTISEMENT appears to be playing; skip control: "
                         + (", ".join(f"[{e.ref}] {'DISABLED (not yet skippable)' if e.attrs.get('disabled') else 'enabled'}"
                                      for e in skip) or "none visible (cannot be skipped now)"))
            lines.append(line)
        lines.append("Interactive elements:")
        shown = self.prompt_elements(max_elements)
        if len(shown) < len(self.elements):
            lines.append(f"(showing the {len(shown)} most relevant of {len(self.elements)} elements; scroll to see more)")
        lines += [e.describe() for e in shown] or ["(none)"]
        lines.append("Visible text (truncated):")
        lines.append(self.text[:max_text] or "(empty)")
        return "\n".join(lines)


async def inspect_page(page: Any, max_elements: int = 220) -> PageSnapshot:
    raw = await page.evaluate(_SNAPSHOT_JS, max_elements)
    elements = []
    for item in raw.get("elements", []):
        attrs = {k: v for k, v in item.items() if k not in ("ref", "tag", "role", "name")}
        elements.append(PageElement(item["ref"], item.get("tag", ""), item.get("role", ""), item.get("name", ""), attrs))
    return PageSnapshot(
        url=raw.get("url", ""), title=raw.get("title", ""), text=raw.get("text", ""),
        headings=raw.get("headings", []), elements=elements,
        signals={k: bool(v) for k, v in (raw.get("signals") or {}).items()},
        scroll=raw.get("scroll") or {}, alerts=[str(a) for a in (raw.get("alerts") or [])][:5],
        media=[m for m in (raw.get("media") or []) if isinstance(m, dict)][:4],
    )
