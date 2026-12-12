import { useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { LogOut, Monitor, Moon, Sun, Settings, Trash2, Volume2, Mic, Database, Globe2, ChevronRight } from 'lucide-react';
import { PageHeader } from '../../components/ui/PageHeader.jsx';
import { Button } from '../../components/ui/Button.jsx';
import { confirmAction } from '../../components/ui/Confirm.jsx';
import { toast } from '../../components/ui/Toast.jsx';
import { useAuth } from '../../store/auth.js';
import { useApp } from '../../store/app.js';
import { memoryApi, errorMessage, http } from '../../lib/api.js';
import { isSpeechRecognitionSupported } from '../../lib/voice.js';
import { useSpeech, setVoicePrefs } from '../../lib/speech.js';
import { SpeakerButton } from '../workspace/SpeakerButton.jsx';
import { DesktopSettings } from './DesktopSettings.jsx';
import { cx, initials, toDate } from '../../lib/format.js';

function Section({ icon: Icon, title, children, desc }) {
  return (
    <section className="rounded-[18px] border border-line bg-surface p-5 sm:p-6">
      <div className="flex items-center gap-2.5">
        <Icon size={18} className="text-ember" />
        <h2 className="font-sans text-[15px] font-semibold">{title}</h2>
      </div>
      {desc && <p className="mt-1.5 text-[13.5px] text-muted">{desc}</p>}
      <div className="mt-4">{children}</div>
    </section>
  );
}

function Toggle({ checked, onChange, label, id }) {
  return (
    <button id={id} role="switch" aria-checked={checked} aria-label={label} onClick={() => onChange(!checked)}
      className={cx('relative h-7 w-12 shrink-0 rounded-full transition-colors', checked ? 'bg-ember' : 'bg-line-strong')}>
      <span className={cx('absolute left-0 top-1 size-5 rounded-full bg-white shadow transition-transform', checked ? 'translate-x-6' : 'translate-x-1')} />
    </button>
  );
}

export default function SettingsPage() {
  const navigate = useNavigate();
  const { user, logout } = useAuth();
  const { themePref, setThemePref, resetLive } = useApp();
  const [days, setDays] = useState(90);
  const [busy, setBusy] = useState(false);
  useEffect(() => { document.title = 'Settings — Direct Act'; }, []);

  const applyRetention = async () => {
    const ok = await confirmAction({ title: `Delete tasks older than ${days} days?`, danger: true, confirmLabel: 'Delete older tasks',
      body: 'Their timelines, remembered page text and downloaded files are removed. Newer tasks are kept.' });
    if (!ok) return;
    setBusy(true);
    try { const n = await memoryApi.retention(days); toast(n ? `Deleted ${n} older task${n === 1 ? '' : 's'}` : 'Nothing was older than that'); }
    catch (e) { toast(errorMessage(e), 'bad'); } finally { setBusy(false); }
  };
  const deleteAll = async () => {
    const ok = await confirmAction({ title: 'Delete your entire history?', danger: true, confirmLabel: 'Delete everything',
      body: 'All remembered tasks, page text, documents and downloaded files are permanently deleted. Conversations stay. This can’t be undone.' });
    if (!ok) return;
    setBusy(true);
    try { const n = await memoryApi.deleteAll(); toast(`History cleared (${n} task${n === 1 ? '' : 's'})`); }
    catch (e) { toast(errorMessage(e), 'bad'); } finally { setBusy(false); }
  };
  const signOut = async () => { resetLive(); await logout({ server: true }); navigate('/', { replace: true }); };
  const signOutEverywhere = async () => {
    const ok = await confirmAction({ title: 'Sign out on every device?', confirmLabel: 'Sign out everywhere',
      body: 'Every browser signed in to this account, including this one, is signed out. Running tasks on other devices lose their connection.' });
    if (!ok) return;
    resetLive(); await logout({ server: true, everywhere: true }); navigate('/', { replace: true });
  };

  const themes = [['light', 'Light', Sun], ['dark', 'Dark', Moon], ['system', 'System', Monitor]];
  const joined = toDate(user?.created_at);

  return (
    <div className="mx-auto w-full max-w-[860px] px-4 pb-10 sm:px-8">
      <PageHeader icon={Settings} title="Settings" />
      <div className="space-y-4">
        <Section icon={LogOut} title="Account">
          <div className="flex flex-wrap items-center gap-4">
            <span className="grid size-12 place-items-center rounded-full bg-ember-soft font-display font-semibold text-ember">{initials(user?.name)}</span>
            <div className="min-w-0 flex-1">
              <p className="truncate font-medium">{user?.name}</p>
              <p className="truncate text-sm text-muted">{user?.email}</p>
              {joined && <p className="text-[12px] text-faint">Member since {joined.toLocaleDateString(undefined, { month: 'long', year: 'numeric' })}</p>}
            </div>
            <div className="flex flex-wrap gap-2">
              <Button variant="secondary" onClick={signOut}><LogOut size={16} /> Sign out</Button>
              <Button variant="ghost" onClick={signOutEverywhere}>Sign out everywhere</Button>
            </div>
          </div>
        </Section>

        <Section icon={Sun} title="Appearance">
          <div role="radiogroup" aria-label="Theme" className="grid grid-cols-3 gap-2">
            {themes.map(([id, label, Icon]) => (
              <button key={id} role="radio" aria-checked={themePref === id} onClick={() => setThemePref(id)}
                className={cx('flex h-12 items-center justify-center gap-2 rounded-ctl border text-sm font-medium',
                  themePref === id ? 'border-ember bg-ember-soft text-ember' : 'border-line text-muted hover:text-text')}>
                <Icon size={16} /> {label}
              </button>
            ))}
          </div>
        </Section>

        <DesktopSettings Section={Section} Toggle={Toggle} />

        <VoiceSettings />

        <Section icon={Database} title="Memory & privacy" desc="Direct Act remembers only the tasks you ask it to do, privately for your account. Passwords, card numbers and codes are never stored.">
          <div className="flex flex-wrap items-end gap-3">
            <div>
              <label htmlFor="retention" className="mb-1.5 block text-sm font-medium">Delete tasks older than</label>
              <select id="retention" value={days} onChange={(e) => setDays(Number(e.target.value))}
                className="h-11 rounded-ctl border border-line bg-bg px-3 text-sm outline-none focus:border-ember">
                {[7, 30, 90, 180, 365].map((d) => <option key={d} value={d}>{d} days</option>)}
              </select>
            </div>
            <Button onClick={applyRetention} loading={busy}>Apply now</Button>
          </div>
          <div className="mt-5 flex flex-wrap items-center gap-3 border-t border-line pt-4">
            <p className="min-w-0 flex-1 text-[13px] text-muted">Remove every remembered task, document and downloaded file.</p>
            <Button variant="danger" onClick={deleteAll} disabled={busy}><Trash2 size={16} /> Delete all history</Button>
          </div>
        </Section>

        <button onClick={() => navigate('/app/browser')} className="flex w-full items-center gap-3 rounded-[18px] border border-line bg-surface p-5 text-left hover:border-line-strong sm:p-6">
          <Globe2 size={18} className="text-ember" />
          <span className="flex-1"><span className="block font-semibold">Browser & Chrome profiles</span><span className="text-[13.5px] text-muted">Choose, authorize or revoke the Chrome profile Direct Act uses.</span></span>
          <ChevronRight size={18} className="text-faint" />
        </button>
      </div>
    </div>
  );
}

const SAMPLES = {
  'en-IN': 'Hello. I am Direct Act. Your email is ready. Please review it once before I send it.',
  'mr-IN': 'नमस्कार. मी डायरेक्ट ॲक्ट. तुमचा ईमेल तयार आहे. पाठवण्यापूर्वी कृपया एकदा तपासा.',
  'hi-IN': 'नमस्ते. मैं डायरेक्ट ऐक्ट हूँ. आपका ईमेल तैयार है. भेजने से पहले कृपया एक बार जाँच लें.',
};

function VoiceSettings() {
  const prefs = useSpeech((s) => s.prefs);
  const [opts, setOpts] = useState(null);
  const [sample, setSample] = useState('en-IN');
  useEffect(() => { http.get('/voice/options').then((r) => setOpts(r.data)).catch(() => setOpts(false)); }, []);
  const row = 'flex items-center gap-4 border-t border-line pt-4 mt-4 first:mt-0 first:border-0 first:pt-0';
  const field = 'h-11 w-full rounded-ctl border border-line bg-bg px-3 text-sm outline-none focus:border-ember';
  return (
    <Section icon={Volume2} title="Voice"
      desc="Direct Act speaks with an AI voice made on the Direct Act server. Every spoken message is also shown as text.">
      <div className={row}>
        <div className="min-w-0 flex-1">
          <label htmlFor="voice-on" className="font-medium">Voice output</label>
          <p className="text-[13px] text-muted">Speaker buttons on replies and requests. Turn off to mute Direct Act completely.</p>
        </div>
        <Toggle id="voice-on" label="Voice output" checked={prefs.enabled} onChange={(v) => setVoicePrefs({ enabled: v })} />
      </div>
      <div className={row}>
        <div className="min-w-0 flex-1">
          <label htmlFor="voice-announce" className="font-medium">Announce requests</label>
          <p className="text-[13px] text-muted">When a task needs you (a question, sign-in, verification or a confirmation), Direct Act says it aloud.</p>
        </div>
        <Toggle id="voice-announce" label="Announce requests" checked={prefs.enabled && prefs.auto_announce}
          onChange={(v) => setVoicePrefs({ auto_announce: v, ...(v ? { enabled: true } : {}) })} />
      </div>
      <div className="mt-4 grid gap-3 border-t border-line pt-4 sm:grid-cols-2">
        <div>
          <label htmlFor="voice-name" className="mb-1.5 block text-sm font-medium">Voice</label>
          <select id="voice-name" className={field} value={prefs.voice ?? ''} onChange={(e) => setVoicePrefs({ voice: e.target.value || null })}>
            <option value="">Direct Act default{opts?.default_voice ? ` (${opts.default_voice})` : ''}</option>
            {(opts?.voices ?? []).map((v) => <option key={v.id} value={v.id}>{v.id} — {v.label}</option>)}
          </select>
        </div>
        <div>
          <label htmlFor="voice-lang" className="mb-1.5 block text-sm font-medium">Language</label>
          <select id="voice-lang" className={field} value={prefs.language} onChange={(e) => setVoicePrefs({ language: e.target.value })}>
            {(opts?.languages ?? [{ id: 'auto', label: 'Match the message' }]).map((l) => <option key={l.id} value={l.id}>{l.label}</option>)}
          </select>
        </div>
        <div>
          <label htmlFor="voice-rate" className="mb-1.5 flex justify-between text-sm font-medium"><span>Speed</span><span className="text-muted">{prefs.rate.toFixed(2)}×</span></label>
          <input id="voice-rate" type="range" min="0.75" max="1.5" step="0.05" value={prefs.rate}
            onChange={(e) => setVoicePrefs({ rate: Number(e.target.value) }, { persist: false })}
            onPointerUp={() => setVoicePrefs({})} onKeyUp={() => setVoicePrefs({})} className="w-full accent-[var(--ember)]" />
        </div>
        <div>
          <label htmlFor="voice-vol" className="mb-1.5 flex justify-between text-sm font-medium"><span>Volume</span><span className="text-muted">{Math.round(prefs.volume * 100)}%</span></label>
          <input id="voice-vol" type="range" min="0" max="1" step="0.05" value={prefs.volume}
            onChange={(e) => setVoicePrefs({ volume: Number(e.target.value) }, { persist: false })}
            onPointerUp={() => setVoicePrefs({})} onKeyUp={() => setVoicePrefs({})} className="w-full accent-[var(--ember)]" />
        </div>
      </div>
      <div className="mt-4 flex flex-wrap items-center gap-2 border-t border-line pt-4">
        <span className="text-sm font-medium">Try it:</span>
        {Object.keys(SAMPLES).map((l) => (
          <button key={l} onClick={() => setSample(l)} aria-pressed={sample === l}
            className={cx('h-9 rounded-full border px-3 text-[13px]', sample === l ? 'border-ember bg-ember-soft text-ember' : 'border-line text-muted hover:text-text')}>
            {{ 'en-IN': 'English', 'mr-IN': 'मराठी', 'hi-IN': 'हिन्दी' }[l]}
          </button>
        ))}
        <SpeakerButton speakKey={`sample:${sample}`} source="text" text={SAMPLES[sample]} label="Play sample" className="rounded-full border border-line" />
      </div>
      <div className={row}>
        <div className="min-w-0 flex-1">
          <label htmlFor="voice-fallback" className="font-medium">Use the browser’s voice if the AI voice is unavailable</label>
          <p className="text-[13px] text-muted">Clearly labelled “Browser voice”. Click the speaker again later to retry the AI voice.</p>
        </div>
        <Toggle id="voice-fallback" label="Browser voice fallback" checked={prefs.browser_fallback} onChange={(v) => setVoicePrefs({ browser_fallback: v })} />
      </div>
      <div className="mt-4 flex flex-wrap items-center gap-3 border-t border-line pt-4">
        <Mic size={16} className="text-muted" />
        <p className="min-w-0 flex-1 text-[13px] text-muted">
          Voice input: {isSpeechRecognitionSupported() ? 'available — use the microphone in the composer or on a request.' : 'not supported in this browser (Chrome and Edge support it).'}
        </p>
      </div>
      <p className="mt-4 text-[12.5px] text-faint">
        {opts === false && 'Voice settings could not be loaded from the server. '}
        {opts && !opts.ai_voice_available && 'The AI voice is not configured on this server; the browser voice is used when allowed. '}
        {opts?.privacy ?? 'When you play a message, its text is sent from the Direct Act server to Google’s Gemini API to create the audio. The audio is not saved.'}
      </p>
    </Section>
  );
}
