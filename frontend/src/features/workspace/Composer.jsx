import { useEffect, useRef, useState } from 'react';
import { AppWindow, ArrowUp, Globe2, Mic, Square } from 'lucide-react';
import { IconButton } from '../../components/ui/Button.jsx';
import { createRecognizer, isSpeechRecognitionSupported } from '../../lib/voice.js';
import { cx } from '../../lib/format.js';
import { useApp } from '../../store/app.js';

// Exactly two environments, chosen by the user. Direct Act never switches between them on its own: a task that
// needs the other one is explained and the user is asked to switch.
const MODES = [
  { id: 'browser', label: 'Browser', icon: Globe2, hint: 'Works only in your connected browser. Never opens desktop applications.' },
  { id: 'desktop', label: 'Desktop', icon: AppWindow, hint: 'Works with applications on this PC and the folders you authorized. Never opens a browser.' },
];

/**
 * The primary input. Text or voice dictation → one instruction.
 * Enter sends, Shift+Enter adds a line. Disabled while a task runs (the server allows one at a time).
 */
export function Composer({ onSend, busyReason, activeTaskId, onStop, autoFocus }) {
  const draft = useApp((s) => s.composerDraft);
  const setDraft = useApp((s) => s.setComposerDraft);
  const mode = useApp((s) => s.executionMode);
  const setMode = useApp((s) => s.setExecutionMode);
  const [listening, setListening] = useState(false);
  const [note, setNote] = useState(null);
  const ref = useRef(null);
  const rec = useRef(null);

  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    el.style.height = 'auto';
    el.style.height = `${Math.min(el.scrollHeight, 220)}px`;
  }, [draft]);

  useEffect(() => { if (autoFocus && window.matchMedia('(pointer: fine)').matches) ref.current?.focus(); }, [autoFocus]);
  useEffect(() => () => rec.current?.stop(), []);

  const submit = () => {
    const text = draft.trim();
    if (!text || busyReason) return;
    onSend(text, mode);
    setDraft('');
    setNote(null);
  };

  const toggleVoice = () => {
    if (listening) { rec.current?.stop(); return; }
    setNote(null);
    const r = createRecognizer(
      (t) => { setDraft((useApp.getState().composerDraft ? useApp.getState().composerDraft + ' ' : '') + t); setNote('Heard you — review and press send.'); ref.current?.focus(); },
      (m) => setNote(m),
      () => setListening(false),
    );
    if (!r) { setNote('Voice input isn’t supported in this browser. Chrome and Edge support it.'); return; }
    rec.current = r;
    setListening(true);
    r.start();
  };

  const voiceOk = isSpeechRecognitionSupported();
  return (
    <div className="mx-auto w-full max-w-[780px]">
      <div className={cx('rounded-[22px] border bg-surface shadow-float transition-colors',
        listening ? 'border-ember' : 'border-line focus-within:border-line-strong')}>
        <label htmlFor="composer" className="sr-only">Tell Direct Act what to do</label>
        <textarea
          id="composer"
          ref={ref}
          rows={1}
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) { e.preventDefault(); submit(); }
          }}
          placeholder={listening ? 'Listening…' : 'Tell Direct Act what to do — e.g. “email my latest report PDF to my professor”'}
          maxLength={8000}
          enterKeyHint="send"
          className="block max-h-[220px] min-h-[56px] w-full resize-none bg-transparent px-5 pb-1 pt-4 text-[16px] leading-relaxed outline-none placeholder:text-faint"
        />
        <div className="flex items-center gap-1.5 px-2.5 pb-2.5">
          <div role="radiogroup" aria-label="Execution mode" className="flex rounded-full bg-raised p-0.5">
            {MODES.map((m) => {
              const Icon = m.icon;
              const on = mode === m.id;
              return (
                <button key={m.id} role="radio" aria-checked={on} aria-label={`${m.label} mode`} title={m.hint} onClick={() => setMode(m.id)}
                  disabled={!!activeTaskId}
                  className={cx('flex h-8 items-center gap-1.5 rounded-full px-3 text-[12.5px] font-medium transition-colors',
                    on ? 'bg-surface text-text shadow-sm' : 'text-muted hover:text-text', activeTaskId && !on && 'opacity-50')}>
                  <Icon size={14} className={on ? 'text-ember' : ''} />
                  <span className="uppercase tracking-[0.04em]">{m.label}</span>
                </button>
              );
            })}
          </div>
          <div className="flex-1" />
          <IconButton label={!voiceOk ? 'Voice input not supported in this browser' : listening ? 'Stop listening' : 'Speak your instruction'}
            onClick={toggleVoice} active={listening} size="sm" className={cx('size-10 rounded-full', !voiceOk && 'opacity-50')}>
            <Mic size={18} />
          </IconButton>
          {activeTaskId ? (
            <button onClick={() => onStop(activeTaskId)} aria-label="Stop the running task"
              title="Stop the running task (your apps and Chrome stay open)"
              className="grid size-10 place-items-center rounded-full border border-danger/40 bg-danger-soft text-danger">
              <Square size={14} fill="currentColor" />
            </button>
          ) : (
            <button onClick={submit} disabled={!draft.trim() || !!busyReason} aria-label="Send"
              className="grid size-10 place-items-center rounded-full bg-ember text-on-ember transition-[transform,opacity] active:scale-95 disabled:opacity-35">
              <ArrowUp size={19} strokeWidth={2.5} />
            </button>
          )}
        </div>
      </div>
      <p className="mt-2 min-h-[1.1rem] px-3 text-center text-[11.5px] text-faint" aria-live="polite">
        {note || busyReason || (mode === 'desktop'
          ? 'Desktop mode: applications and authorized folders only. Direct Act asks before sending, saving over or deleting anything.'
          : 'Browser mode: your connected browser only. Direct Act asks before sending, buying, posting or deleting anything.')}
      </p>
    </div>
  );
}
