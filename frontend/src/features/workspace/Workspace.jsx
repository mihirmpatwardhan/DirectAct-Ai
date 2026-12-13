import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { NavLink, useNavigate, useParams } from 'react-router-dom';
import { AnimatePresence } from 'motion/react';
import {
  Activity, ArrowDown, AppWindow, OctagonX, FileSearch, FolderOpen, Globe2, History as HistoryIcon, Mail, MessagesSquare, Search, Volume2, VolumeX, WifiOff,
} from 'lucide-react';
import { useApp } from '../../store/app.js';
import { useBrowser } from '../../store/browser.js';
import { sessionsApi, desktopApi, errorMessage } from '../../lib/api.js';
import { sendChat, sendCancelTask, sendEmergencyStop } from '../../lib/socket.js';
import { executionModeOf, isActive, taskPhase } from '../../lib/taskModel.js';
import { cx, relativeTime } from '../../lib/format.js';
import { useSpeech, setVoicePrefs, stop as stopVoice } from '../../lib/speech.js';
import { Message, ThinkingRow } from './Message.jsx';
import { Composer } from './Composer.jsx';
import { InterventionCard } from './InterventionCard.jsx';
import { TaskTracker } from './TaskTracker.jsx';
import { LiveView } from './LiveView.jsx';
import { ModePanel } from './ModePanel.jsx';
import { Sheet } from '../../components/ui/Sheet.jsx';
import { Pill } from '../../components/ui/Pill.jsx';
import { IconButton } from '../../components/ui/Button.jsx';
import { LogoMark } from '../../components/brand/Logo.jsx';
import { toast } from '../../components/ui/Toast.jsx';
import { Spinner } from '../../components/ui/Spinner.jsx';

const SUGGESTIONS = [
  { mode: 'desktop', icon: Mail, text: 'Find my test report PDF, open the practice email application, prepare an email, attach the report and ask me before sending' },
  { mode: 'desktop', icon: FolderOpen, text: 'Open the latest invoice in my Documents folder' },
  { mode: 'desktop', icon: FileSearch, text: 'Summarise my latest meeting notes file' },
  { mode: 'desktop', icon: AppWindow, text: 'Open Notepad and write a shopping list for the week' },
  { mode: 'browser', icon: Search, text: 'Search the web for the best-reviewed noise-cancelling headphones under $200' },
  { mode: 'browser', icon: Globe2, text: 'Go to wikipedia.org and summarize today’s featured article' },
  { mode: 'browser', icon: HistoryIcon, text: 'What did I work on earlier?' },
];

const EMPTY = [];

export default function Workspace() {
  const { sessionId: routeSid } = useParams();
  const navigate = useNavigate();
  const activeSessionId = useApp((s) => s.activeSessionId);
  const setActiveSession = useApp((s) => s.setActiveSession);
  const sessions = useApp((s) => s.sessions);
  const sessionsLoaded = useApp((s) => s.sessionsLoaded);
  const messages = useApp((s) => (activeSessionId ? s.messages[activeSessionId] : null) ?? EMPTY);
  const streamingIds = useApp((s) => s.streamingIds);
  const interventionsMap = useApp((s) => s.interventions);
  const tasksMap = useApp((s) => s.tasks);
  const taskOrder = useApp((s) => s.taskOrder);
  const wsStatus = useApp((s) => s.wsStatus);
  const announce = useSpeech((s) => s.prefs.enabled && s.prefs.auto_announce);
  const livePanelOpen = useApp((s) => s.livePanelOpen);
  const setLivePanelOpen = useApp((s) => s.setLivePanelOpen);
  const browserStatus = useBrowser((s) => s.status);
  const hasProfile = useBrowser((s) => s.profiles.some((p) => p.active));
  const [loadingHistory, setLoadingHistory] = useState(false);
  const [convOpen, setConvOpen] = useState(false);

  // Route ↔ active conversation
  useEffect(() => {
    if (routeSid && routeSid !== activeSessionId) setActiveSession(routeSid);
    if (!routeSid && activeSessionId) navigate(`/app/c/${activeSessionId}`, { replace: true });
  }, [routeSid]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (sessionsLoaded && routeSid && !sessions.some((s) => s.id === routeSid)) {
      setActiveSession(null);
      navigate('/app', { replace: true });
    }
  }, [sessionsLoaded, sessions, routeSid, setActiveSession, navigate]);

  useEffect(() => {
    if (!activeSessionId) return;
    let alive = true;
    setLoadingHistory(true);
    sessionsApi.messages(activeSessionId)
      .then((h) => { if (alive) useApp.getState().setHistory(activeSessionId, h); })
      .catch((e) => { if (alive && e?.response?.status !== 404) toast(errorMessage(e), 'bad'); })
      .finally(() => alive && setLoadingHistory(false));
    return () => { alive = false; };
  }, [activeSessionId]);

  const session = sessions.find((s) => s.id === activeSessionId);
  const pending = useMemo(() => Object.values(interventionsMap)
    .filter((i) => i.session_id === activeSessionId).sort((a, b) => a.received_at - b.received_at), [interventionsMap, activeSessionId]);
  const sessionTasks = useMemo(() => taskOrder.map((id) => tasksMap[id]).filter((t) => t && t.session_id === activeSessionId), [taskOrder, tasksMap, activeSessionId]);
  const currentTask = sessionTasks[0];
  const activeTask = sessionTasks.find(isActive);
  const streaming = messages.some((m) => streamingIds[m.id]);
  const last = messages[messages.length - 1];
  // Sent, no words back yet and no task card to show: say that Direct Act is working on it.
  const thinking = !!last && last.role === 'user' && !streaming && !activeTask && pending.length === 0 && wsStatus === 'connected';

  const onSend = useCallback(async (text, mode) => {
    let sid = useApp.getState().activeSessionId;
    try {
      if (!sid) {
        const s = await sessionsApi.create(text.replace(/\s+/g, ' ').slice(0, 60));
        useApp.getState().upsertSession(s);
        setActiveSession(s.id);
        navigate(`/app/c/${s.id}`, { replace: true });
        sid = s.id;
      }
    } catch (e) {
      toast(errorMessage(e, 'Could not start a conversation.'), 'bad');
      useApp.getState().setComposerDraft(text);
      return;
    }
    useApp.getState().addLocalMessage(sid, {
      id: `local-${Date.now()}`, session_id: sid, role: 'user', content: text, local: true, created_at: new Date().toISOString(),
    });
    sendChat(sid, text, { executionMode: mode || useApp.getState().executionMode });
  }, [navigate, setActiveSession]);

  // Auto-scroll when the user is near the bottom
  const scroller = useRef(null);
  const [atBottom, setAtBottom] = useState(true);
  useEffect(() => {
    const el = scroller.current;
    if (el && atBottom) el.scrollTo({ top: el.scrollHeight });
  }, [messages, pending.length, currentTask?.steps?.length, atBottom]);

  const busyReason = activeTask ? 'A task is running — answer its request, wait, or stop it.'
    : streaming ? 'Direct Act is replying…' : null;
  const empty = messages.length === 0 && !loadingHistory;
  const phase = currentTask ? taskPhase(currentTask) : null;

  return (
    <div className="flex h-[calc(100dvh-3.5rem-4.25rem-env(safe-area-inset-bottom)-env(safe-area-inset-top))] min-h-0 md:h-dvh">
      {/* Thread column */}
      <section className="flex min-w-0 flex-1 flex-col" aria-label="Conversation">
        <header className="flex h-14 shrink-0 items-center gap-2 border-b border-line px-3 sm:px-5 md:h-16">
          <IconButton label="Conversations" className="lg:hidden" onClick={() => setConvOpen(true)}><MessagesSquare size={19} /></IconButton>
          <div className="min-w-0 flex-1">
            <h1 className="truncate font-sans text-[15px] font-semibold">{session?.name ?? 'New task'}</h1>
            <p className="flex items-center gap-1.5 text-[11.5px] text-faint">
              {wsStatus === 'connected' && <><span className="size-1.5 rounded-full bg-signal" /> Live</>}
              {(wsStatus === 'connecting' || wsStatus === 'disconnected') && activeSessionId && <><Spinner size={10} /> Reconnecting…</>}
              {wsStatus === 'error' && <><WifiOff size={12} className="text-danger" /> Connection refused — sign in again</>}
              {!activeSessionId && 'Start by describing what you need'}
            </p>
          </div>
          <NavLink to="/app/browser" className="hidden items-center gap-1.5 rounded-full border border-line px-2.5 py-1 text-[11.5px] text-muted hover:text-text sm:inline-flex"
            title={browserStatus?.connected ? 'Chrome is connected' : 'Chrome is not connected yet'}>
            <span className={cx('size-1.5 rounded-full', browserStatus?.connected ? 'bg-signal' : hasProfile ? 'bg-amber' : 'bg-faint')} />
            {browserStatus?.connected ? 'Chrome connected' : hasProfile ? 'Chrome ready' : 'No Chrome profile'}
          </NavLink>
          {activeTask && (
            <button onClick={() => { sendCancelTask(activeTask.task_id); if (executionModeOf(activeTask.executionMode || activeTask.route) === 'desktop') sendEmergencyStop(); }}
              title="Stop now: cancel the running task and refuse any further actions"
              aria-label="Stop the running task now"
              className="flex h-9 items-center gap-1.5 rounded-full border border-danger bg-danger px-3.5 text-[12.5px] font-semibold text-white shadow-sm">
              <OctagonX size={15} /> Stop
            </button>
          )}
          {phase && (
            <button onClick={() => setLivePanelOpen(true)} className="xl:hidden" aria-label="Show live task progress">
              <Pill tone={phase.tone} dot={isActive(currentTask)}>{phase.label}</Pill>
            </button>
          )}
          {!phase && (
            <IconButton label="Live view" className="xl:hidden" onClick={() => setLivePanelOpen(true)}><Activity size={19} /></IconButton>
          )}
          <IconButton label={announce ? 'Spoken announcements on — mute' : 'Spoken announcements off — turn on'}
            onClick={() => { if (announce) { stopVoice(); setVoicePrefs({ auto_announce: false }); } else setVoicePrefs({ auto_announce: true, enabled: true }); }}>
            {announce ? <Volume2 size={19} /> : <VolumeX size={19} />}
          </IconButton>
        </header>

        <div ref={scroller} onScroll={(e) => {
          const el = e.currentTarget;
          setAtBottom(el.scrollHeight - el.scrollTop - el.clientHeight < 120);
        }} className="thread-backdrop relative min-h-0 flex-1 overflow-y-auto overscroll-contain">
          <div className="mx-auto flex min-h-full w-full max-w-[780px] flex-col gap-5 px-4 py-6 sm:px-6">
            {loadingHistory && messages.length === 0 && (
              <div className="grid flex-1 place-items-center"><Spinner size={22} className="text-ember" /></div>
            )}
            {empty && <Welcome hasProfile={hasProfile} connected={!!browserStatus?.connected} />}
            {messages.map((m, i) => (
              <Message key={m.id} msg={m} streaming={!!streamingIds[m.id]}
                onRetry={m.role === 'assistant' && !activeTask ? () => {
                  const prev = messages.slice(0, i).reverse().find((x) => x.role === 'user');
                  if (prev) onSend(prev.content, useApp.getState().executionMode);
                } : undefined} />
            ))}
            {thinking && <ThinkingRow />}
            {currentTask && isActive(currentTask) && (
              <div className="xl:hidden"><TaskTracker task={currentTask} compact /></div>
            )}
            <AnimatePresence>
              {pending.map((p) => <InterventionCard key={p.intervention_id} item={p} />)}
            </AnimatePresence>
          </div>
          {!atBottom && (
            <button onClick={() => scroller.current?.scrollTo({ top: scroller.current.scrollHeight, behavior: 'smooth' })}
              className="sticky bottom-3 left-1/2 z-10 mx-auto grid size-10 -translate-x-1/2 place-items-center rounded-full border border-line bg-overlay text-muted shadow-float"
              aria-label="Scroll to latest">
              <ArrowDown size={18} />
            </button>
          )}
        </div>

        <div className="shrink-0 px-3 pb-3 pt-1 sm:px-6 md:pb-5">
          <Composer onSend={onSend} busyReason={busyReason} activeTaskId={activeTask?.task_id} onStop={sendCancelTask} autoFocus={empty} />
        </div>
      </section>

      {/* Live panel (xl+) */}
      <aside className="hidden w-[380px] shrink-0 flex-col gap-4 overflow-y-auto border-l border-line bg-surface/40 p-5 xl:flex 2xl:w-[440px]" aria-label="Live task">
        <LivePanel tasks={sessionTasks} />
      </aside>

      <Sheet open={livePanelOpen} onClose={() => setLivePanelOpen(false)} title="Live task">
        <div className="flex flex-col gap-4"><LivePanel tasks={sessionTasks} /></div>
      </Sheet>

      <Sheet open={convOpen} onClose={() => setConvOpen(false)} title="Conversations" side="left">
        <ConversationList onPick={() => setConvOpen(false)} />
      </Sheet>
    </div>
  );
}

function LivePanel({ tasks }) {
  const current = tasks[0];
  const earlier = tasks.slice(1, 6);
  return (
    <>
      <div>
        <h2 className="mb-2.5 font-sans text-[12px] font-semibold uppercase tracking-[0.08em] text-faint">Live view</h2>
        <ModePanel task={current} />
        <LiveView className="mt-3" />
      </div>
      <div>
        <h2 className="mb-2.5 font-sans text-[12px] font-semibold uppercase tracking-[0.08em] text-faint">Current task</h2>
        {current ? <TaskTracker task={current} /> : (
          <p className="rounded-[16px] border border-dashed border-line p-4 text-sm text-muted">
            No task in this conversation yet. Steps appear here in real time as Direct Act works.
          </p>
        )}
      </div>
      {earlier.length > 0 && (
        <div>
          <h2 className="mb-2.5 font-sans text-[12px] font-semibold uppercase tracking-[0.08em] text-faint">Earlier in this conversation</h2>
          <ul className="space-y-2">
            {earlier.map((t) => {
              const ph = taskPhase(t);
              return (
                <li key={t.task_id} className="rounded-ctl border border-line bg-surface px-3 py-2.5">
                  <Pill tone={ph.tone}>{ph.label}</Pill>
                  <p className="mt-1.5 line-clamp-2 text-[13px]">{t.instruction}</p>
                </li>
              );
            })}
          </ul>
        </div>
      )}
    </>
  );
}

function ConversationList({ onPick }) {
  const sessions = useApp((s) => s.sessions);
  const activeSessionId = useApp((s) => s.activeSessionId);
  const setActiveSession = useApp((s) => s.setActiveSession);
  const navigate = useNavigate();
  return (
    <div className="space-y-1">
      <button onClick={() => { setActiveSession(null); navigate('/app'); onPick(); }}
        className="mb-2 flex h-11 w-full items-center justify-center rounded-ctl bg-ember font-semibold text-on-ember">New task</button>
      {sessions.length === 0 && <p className="px-2 py-4 text-sm text-muted">No conversations yet.</p>}
      {sessions.map((s) => (
        <NavLink key={s.id} to={`/app/c/${s.id}`} onClick={onPick}
          className={cx('block rounded-ctl px-3 py-2.5', s.id === activeSessionId ? 'bg-raised' : 'hover:bg-raised/60')}>
          <span className="block truncate text-sm">{s.name}</span>
          <span className="text-[11px] text-faint">{relativeTime(s.updated_at)}</span>
        </NavLink>
      ))}
    </div>
  );
}

function Welcome({ hasProfile, connected }) {
  const setDraft = useApp((s) => s.setComposerDraft);
  const mode = useApp((s) => s.executionMode);
  const [desktopOn, setDesktopOn] = useState(true);
  useEffect(() => {
    let alive = true;
    desktopApi.status().then((d) => { if (alive) setDesktopOn(!!d.enabled); }).catch(() => {});
    return () => { alive = false; };
  }, []);
  return (
    <div className="my-auto py-6">
      <LogoMark size={52} animated />
      <h2 className="mt-5 text-fluid-h1 font-semibold">What should we get done?</h2>
      <p className="mt-2 max-w-lg text-muted">Choose <strong className="font-semibold text-text">Browser</strong> or <strong className="font-semibold text-text">Desktop</strong> below, then describe the task like you would to a person. Direct Act stays in the mode you chose, asks before anything consequential, and shows every step here.</p>
      {mode === 'browser' && !hasProfile && (
        <NavLink to="/app/browser" className="mt-5 flex items-center gap-3 rounded-[16px] border border-amber/40 bg-amber-soft p-4 text-sm">
          <AppWindow size={20} className="shrink-0 text-amber" />
          <span className="flex-1"><strong className="font-semibold">Choose a Chrome profile for browser tasks.</strong> Browser tasks need one profile you authorize.</span>
        </NavLink>
      )}
      {mode === 'desktop' && !desktopOn && (
        <NavLink to="/app/settings#desktop" className="mt-3 flex items-center gap-3 rounded-[16px] border border-line bg-surface p-4 text-sm">
          <FolderOpen size={20} className="shrink-0 text-ember" />
          <span className="flex-1"><strong className="font-semibold">Desktop mode is off.</strong> Turn it on and choose the folders Direct Act may use in Settings → Desktop &amp; files.</span>
        </NavLink>
      )}
      {mode === 'browser' && hasProfile && !connected && (
        <p className="mt-5 text-[13px] text-faint">Chrome isn’t connected yet — it opens automatically with your first browser task.</p>
      )}
      <div className="mt-6 grid gap-2 sm:grid-cols-2">
        {SUGGESTIONS.filter((x) => x.mode === mode).map(({ icon: Icon, text }) => (
          <button key={text} onClick={() => { setDraft(text); document.getElementById('composer')?.focus(); }}
            className="flex items-start gap-3 rounded-[14px] border border-line bg-surface px-4 py-3 text-left text-[13.5px] text-muted transition-colors hover:border-line-strong hover:text-text">
            <Icon size={17} className="mt-0.5 shrink-0 text-ember" />
            <span>{text.trim()}</span>
          </button>
        ))}
      </div>
    </div>
  );
}
