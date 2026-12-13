/**
 * Unsent replies to a pending request, kept so a reload, a lost connection or a long pause never loses what the
 * user wrote. Never kept for sign-in / security requests, and never for text that looks like a code or PIN.
 */
const PREFIX = 'directact_reply_draft:';
const MAX_AGE_MS = 24 * 60 * 60 * 1000;
const SENSITIVE_KINDS = new Set(['authentication', 'captcha', 'credentials']);

export function draftAllowed(kind, text) {
  if (SENSITIVE_KINDS.has(kind)) return false;
  return !/^\s*\d{4,8}\s*$/.test(text || '');
}

export function saveDraft(id, kind, text, store = globalThis.localStorage) {
  try {
    if (!id || !store) return;
    if (!text || !draftAllowed(kind, text)) { store.removeItem(PREFIX + id); return; }
    store.setItem(PREFIX + id, JSON.stringify({ text, at: Date.now() }));
  } catch { /* storage full or blocked: the draft simply is not kept */ }
}

export function loadDraft(id, kind, store = globalThis.localStorage, now = Date.now()) {
  try {
    const raw = store?.getItem(PREFIX + id);
    if (!raw) return '';
    const d = JSON.parse(raw);
    if (!d?.text || now - (d.at || 0) > MAX_AGE_MS || !draftAllowed(kind, d.text)) { store.removeItem(PREFIX + id); return ''; }
    return d.text;
  } catch { return ''; }
}

export function clearDraft(id, store = globalThis.localStorage) {
  try { store?.removeItem(PREFIX + id); } catch { /* ignore */ }
}
