import { useEffect, useRef, useState } from 'react';
import { motion } from 'motion/react';
import {
  AlertTriangle, AppWindow, HelpCircle, KeyRound, Mic, MicOff, Paperclip, Send, ShieldAlert, ShieldCheck, Square, Bot,
} from 'lucide-react';
import { secondsRemaining, formatClock } from '../../lib/countdown.js';
import { interventionMeta } from '../../lib/taskModel.js';
import { createRecognizer, isSpeechRecognitionSupported } from '../../lib/voice.js';
import { play as playVoice, stop as stopVoice, useSpeech, isCurrent } from '../../lib/speech.js';
import { SpeakerButton } from './SpeakerButton.jsx';
import { sendReply, sendCancelTask, sendActivity } from '../../lib/socket.js';
import { clearDraft, loadDraft, saveDraft } from '../../lib/drafts.js';
import { cx } from '../../lib/format.js';

const GROUP_ICON = {
  question: HelpCircle, confirm: ShieldCheck, auth: KeyRound, captcha: Bot,
  permission: ShieldAlert, security: AlertTriangle, browser: AppWindow, stuck: HelpCircle,
};

/**
 * One Human-in-the-loop request from the backend: exact message, what is needed,
 * quick replies, text + voice reply, spoken prompt. The server's 2-minute window is an INACTIVITY window: typing,
 * pasting or dictating restarts it, and when it passes the request stays open ("waiting for you") — it is never
 * treated as an approval or a rejection. The unsent reply is kept as a draft (never for sign-in or codes).
 */
export function InterventionCard({ item }) {
  const announce = useSpeech((s) => s.prefs.enabled && s.prefs.auto_announce);
  const [text, setTextState] = useState(() => loadDraft(item.intervention_id, item.kind));
  const setText = (v) => { setTextState(v); saveDraft(item.intervention_id, item.kind, v); };
  const active = (kind) => sendActivity(item.intervention_id, kind);
  const [listening, setListening] = useState(false);
  const [note, setNote] = useState(null);
  const [left, setLeft] = useState(() => secondsRemaining(item.created_at, item.deadline_at));
  const rec = useRef(null);
  const spokenFor = useRef(null);
  const meta = interventionMeta(item.kind);
  const Icon = GROUP_ICON[meta.group] ?? HelpCircle;

  const speakKey = `iv:${item.intervention_id}`;
  const spoken = item.speak_text || item.message;

  // Automatic announcement (Settings → Voice → "Announce requests"): the same words as the card, in AI voice.
  // If the browser refuses to start audio without a click, the speaker shows "Play voice" instead.
  useEffect(() => {
    if (!announce || spokenFor.current === item.intervention_id) return;
    spokenFor.current = item.intervention_id;
    playVoice({ key: speakKey, source: 'intervention', id: item.intervention_id, text: spoken });
  }, [item.intervention_id, announce]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    const id = setInterval(() => setLeft(secondsRemaining(item.created_at, item.deadline_at)), 500);
    return () => clearInterval(id);
  }, [item.created_at, item.deadline_at]);

  useEffect(() => () => { rec.current?.stop(); if (isCurrent(speakKey)) stopVoice(); }, [speakKey]);

  const send = (value, channel) => {
    const reply = value.trim();
    if (!reply || item.sending) return;
    if (isCurrent(speakKey)) stopVoice();
    sendReply(item.intervention_id, item.task_id, reply, channel);
    setTextState('');
    clearDraft(item.intervention_id);
  };

  const listen = () => {
    if (listening) { rec.current?.stop(); return; }
    setNote(null);
    if (isCurrent(speakKey)) stopVoice();
    const r = createRecognizer(
      (t) => {
        const option = item.options.find((o) => o.toLowerCase() === t.toLowerCase());
        if (option) { send(option, 'voice'); return; }
        if (item.allow_free_text) { setText(t); active('voice'); setNote(`Heard “${t}”. Press send, or edit it first.`); }
        else setNote(`Heard “${t}” — please choose: ${item.options.join(', ')}.`);
      },
      (m) => setNote(m),
      () => setListening(false),
    );
    if (!r) { setNote('Voice replies aren’t supported in this browser. Type instead.'); return; }
    rec.current = r;
    active('voice');
    setListening(true);
    r.start();
  };

  // No race against the clock: when the window passes the request just waits (the server keeps it open).
  const idle = item.hitl_state === 'idle' || left <= 0;
  const urgent = false;
  const pct = idle ? 100 : Math.max(0, Math.min(100, (left / (item.timeout_seconds || 120)) * 100));
  const quick = item.options.filter((o) => o !== 'Cancel');
  const primary = (o) => ['Approve', 'Continue', 'Done', 'Accept', 'Retry', 'Allow once'].includes(o);

  return (
    <motion.section
      layout
      initial={{ opacity: 0, y: 10, scale: 0.99 }} animate={{ opacity: 1, y: 0, scale: 1 }} exit={{ opacity: 0, y: 6 }}
      transition={{ duration: 0.22 }}
      role="alertdialog" aria-labelledby={`iv-${item.intervention_id}`} aria-describedby={`ivm-${item.intervention_id}`}
      className={cx('intervention-card overflow-hidden rounded-[20px] border bg-surface shadow-float',
        urgent ? 'border-danger/50' : 'border-amber/45')}
    >
      <div className="h-1 bg-raised" aria-hidden="true">
        <div className={cx('h-full transition-[width] duration-500 ease-linear', urgent ? 'bg-danger' : 'bg-amber')} style={{ width: `${pct}%` }} />
      </div>
      <div className="p-4 sm:p-5">
        <div className="flex items-start gap-3">
          <span className={cx('grid size-10 shrink-0 place-items-center rounded-[12px]', urgent ? 'bg-danger-soft text-danger' : 'bg-amber-soft text-amber')}>
            <Icon size={20} />
          </span>
          <div className="min-w-0 flex-1">
            <p className="text-[11px] font-semibold uppercase tracking-[0.08em] text-amber">{meta.label} · task paused</p>
            <h3 id={`iv-${item.intervention_id}`} className="mt-0.5 font-sans text-[16px] font-semibold leading-snug">{item.title}</h3>
          </div>
          <div className="flex shrink-0 items-center gap-1">
            {idle ? (
              <span className="intervention-timer rounded-full bg-amber-soft px-2.5 py-1 text-[12px] font-medium text-amber"
                title="Take your time — this request stays open and nothing happens without you">
                Waiting for you
              </span>
            ) : (
              <span className="intervention-timer rounded-full bg-amber-soft px-2.5 py-1 font-mono text-sm tabular-nums text-amber"
                title="Typing keeps this open; when it reaches zero the request simply waits for you"
                aria-label={`${left} seconds until this is marked as waiting`}>
                {item.hitl_state === 'user_active' ? 'typing · ' : ''}{formatClock(left)}
              </span>
            )}
          </div>
        </div>

        <p id={`ivm-${item.intervention_id}`} className="intervention-message mt-3 whitespace-pre-line text-[15px] leading-relaxed text-text/90">{item.message}</p>
        <div className="mt-1.5 -ml-2"><SpeakerButton speakKey={speakKey} source="intervention" id={item.intervention_id} text={spoken} /></div>
        {item.details && Object.keys(item.details).length > 0 && <ReviewDetails details={item.details} />}

        {quick.length > 0 && (
          <div className="mt-4 flex flex-wrap gap-2">
            {quick.map((o) => (
              <button key={o} disabled={item.sending} onClick={() => send(o, 'text')}
                className={cx('intervention-option h-11 min-w-[6rem] rounded-ctl px-4 text-sm font-semibold transition-colors disabled:opacity-50',
                  primary(o) ? 'bg-ember text-on-ember' : 'border border-line bg-raised text-text hover:border-line-strong')}>
                {o}
              </button>
            ))}
          </div>
        )}

        {item.allow_free_text && (
          <form className="mt-3 flex gap-2" onSubmit={(e) => { e.preventDefault(); send(text, 'text'); }}>
            <label htmlFor={`ivr-${item.intervention_id}`} className="sr-only">Your reply</label>
            <textarea id={`ivr-${item.intervention_id}`} value={text} rows={text.length > 80 || text.includes('\n') ? 4 : 1}
              onChange={(e) => { setText(e.target.value); active('typing'); }}
              onPaste={() => active('paste')} onCompositionUpdate={() => active('composition')}
              onKeyDown={(e) => { if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) { e.preventDefault(); send(text, 'text'); } }}
              maxLength={4000} placeholder="Type your answer… (Shift+Enter for a new line)" autoComplete="off"
              className="min-h-11 min-w-0 flex-1 resize-y rounded-ctl border border-line bg-bg px-3.5 py-2.5 text-[15px] leading-snug outline-none focus:border-ember" />
            <button type="submit" disabled={!text.trim() || item.sending} aria-label="Send reply"
              className="grid size-11 shrink-0 place-items-center rounded-ctl bg-ember text-on-ember disabled:opacity-40"><Send size={17} /></button>
          </form>
        )}

        <div className="mt-3 flex flex-wrap items-center gap-2">
          <button onClick={listen} disabled={!isSpeechRecognitionSupported()}
            className={cx('flex h-10 items-center gap-2 rounded-full border px-3.5 text-[13px] font-medium disabled:opacity-40',
              listening ? 'border-ember bg-ember-soft text-ember' : 'border-line text-muted hover:text-text')}
            title={isSpeechRecognitionSupported() ? 'Answer by voice' : 'Voice replies aren’t supported in this browser'}>
            {listening ? <MicOff size={15} /> : <Mic size={15} />} {listening ? 'Listening… tap to stop' : 'Answer by voice'}
          </button>
          <div className="flex-1" />
          <button onClick={() => sendCancelTask(item.task_id)}
            className="flex h-10 items-center gap-2 rounded-full px-3.5 text-[13px] text-muted hover:bg-danger-soft hover:text-danger"
            title="Stop this task — your apps and Chrome stay open">
            <Square size={12} fill="currentColor" /> Stop task
          </button>
        </div>
        {idle && !item.feedback && (
          <p className="mt-2 text-[13px] text-muted" aria-live="polite">
            {item.notice || 'No rush — this request stays open. Nothing happens without your answer.'}
          </p>
        )}
        {(item.feedback || note) && (
          <p className="intervention-feedback mt-2 text-[13px] text-muted" aria-live="polite">{item.feedback || note}</p>
        )}
      </div>
    </motion.section>
  );
}

/**
 * What exactly will happen, read from the application window itself (not from the AI model's plan):
 * the email draft for a send approval, the application for an app permission, the file for a file action.
 */
function ReviewDetails({ details }) {
  const d = details;
  const rows = [];
  if (d.application) rows.push(['Application', d.application]);
  if (d.recipient !== undefined && d.type === 'email_send') rows.push(['To', d.recipient || '(empty)']);
  if (d.subject) rows.push(['Subject', d.subject]);
  if (d.destination) rows.push(['Sent to', d.destination]);
  if (d.expected_result) rows.push(['Result', d.expected_result]);
  const files = d.attachments || d.files || [];
  if (!rows.length && !files.length && !d.body_preview && !d.apps) return null;
  return (
    <div className="review-details mt-3 rounded-ctl border border-line bg-bg px-3.5 py-3 text-[13.5px]">
      {d.type === 'email_send' && (
        <p className="mb-2 text-[11px] font-semibold uppercase tracking-[0.06em] text-faint">Draft in the application — check before approving</p>
      )}
      <dl className="grid grid-cols-[auto,1fr] gap-x-3 gap-y-1">
        {rows.map(([k, v]) => (
          <div key={k} className="contents">
            <dt className="text-faint">{k}</dt>
            <dd className="min-w-0 break-words">{v}</dd>
          </div>
        ))}
      </dl>
      {d.body_preview && (
        <p className="mt-2 max-h-40 overflow-y-auto whitespace-pre-wrap break-words rounded bg-raised px-2.5 py-2 text-muted">{d.body_preview}</p>
      )}
      {files.length > 0 && (
        <ul className="mt-2 space-y-1">
          {files.map((f) => (
            <li key={f.path || f.name} className="flex items-center gap-2">
              <Paperclip size={13} className="shrink-0 text-ember" />
              <span className="min-w-0 flex-1 truncate" title={f.path || f.name}>{f.name}</span>
              {f.size_label && <span className="text-[12px] text-faint">{f.size_label}</span>}
              {f.verified !== undefined && (
                <span className={cx('text-[12px]', f.verified ? 'text-signal' : 'text-amber')}>
                  {f.verified ? 'visible in the draft' : 'not confirmed in the window'}
                </span>
              )}
              {f.folder && <span className="text-[12px] text-faint">{f.folder}</span>}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
