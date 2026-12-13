/**
 * Workspace state fed by the real WebSocket + REST API.
 * Tasks, interventions and messages are only created from backend events.
 */
import { create } from 'zustand';
import { applyStepEvent, TERMINAL_STATES } from '../lib/taskModel.js';
import { cleanAssistantText } from '../lib/format.js';

const THEME_KEY = 'directact_theme';
const SESSION_KEY = 'directact_active_session';
const MODE_KEY = 'directact_execution_mode';

/** The two execution environments. The user chooses; the backend enforces it. */
export const EXECUTION_MODES = ['browser', 'desktop'];

const readLocal = (k, d) => { try { return localStorage.getItem(k) ?? d; } catch { return d; } };
const writeLocal = (k, v) => { try { if (v == null) localStorage.removeItem(k); else localStorage.setItem(k, v); } catch { /* ignore */ } };

export function resolveTheme(pref) {
  if (pref === 'light' || pref === 'dark') return pref;
  try { return matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'; } catch { return 'dark'; }
}

export const useApp = create((set) => ({
  // Conversations
  sessions: [],
  sessionsLoaded: false,
  activeSessionId: readLocal(SESSION_KEY, null),
  messages: {},              // sid → Message[]
  streamingIds: {},          // message_id → true while streaming

  // Live
  wsStatus: 'idle',          // idle | connecting | connected | disconnected | error
  llm: { provider: 'unknown', ready: false },
  tasks: {},                 // task_id → { task_id, session_id, instruction, state, reason, steps, started_at, updated_at }
  taskOrder: [],             // most recent first
  interventions: {},         // intervention_id → request (+ received_at, feedback, sending)
  viewport: null,            // { data, label, timestamp, format }
  viewportHistory: [],

  // Preferences / UI
  themePref: readLocal(THEME_KEY, 'system'),
  composerDraft: '',
  executionMode: EXECUTION_MODES.includes(readLocal(MODE_KEY, 'browser')) ? readLocal(MODE_KEY, 'browser') : 'browser',
  livePanelOpen: false,

  // ── conversations ──
  setSessions: (sessions) => set({ sessions, sessionsLoaded: true }),
  upsertSession: (s) => set((st) => ({ sessions: [s, ...st.sessions.filter((x) => x.id !== s.id)] })),
  removeSession: (id) => set((st) => {
    const messages = { ...st.messages };
    delete messages[id];
    const activeSessionId = st.activeSessionId === id ? null : st.activeSessionId;
    if (activeSessionId === null) writeLocal(SESSION_KEY, null);
    return { sessions: st.sessions.filter((x) => x.id !== id), messages, activeSessionId };
  }),
  setActiveSession: (id) => { writeLocal(SESSION_KEY, id); set({ activeSessionId: id }); },

  // ── messages ──
  addLocalMessage: (sid, msg) => set((st) => ({ messages: { ...st.messages, [sid]: [...(st.messages[sid] ?? []), msg] } })),

  /** Merge persisted history without duplicating optimistic or streamed bubbles. */
  setHistory: (sid, history) => set((st) => {
    const existing = st.messages[sid] ?? [];
    if (existing.some((m) => st.streamingIds[m.id])) return {};
    const persistedUser = new Set(history.filter((m) => m.role === 'user').map((m) => m.content.trim()));
    const ids = new Set(history.map((m) => m.id));
    const keep = existing.filter((m) => !ids.has(m.id) && !(m.local && m.role === 'user' && persistedUser.has(m.content.trim())));
    const merged = [...history, ...keep].sort((a, b) => String(a.created_at).localeCompare(String(b.created_at)));
    return { messages: { ...st.messages, [sid]: merged } };
  }),

  appendChunk: (sid, id, chunk) => set((st) => {
    const list = st.messages[sid] ?? [];
    const idx = list.findIndex((m) => m.id === id);
    let next;
    if (idx === -1) {
      next = [...list, { id, session_id: sid, role: 'assistant', content: chunk, created_at: new Date().toISOString() }];
    } else {
      if (!st.streamingIds[id]) return {}; // already complete (e.g. loaded from history)
      next = list.slice();
      next[idx] = { ...next[idx], content: next[idx].content + chunk };
    }
    return { messages: { ...st.messages, [sid]: next }, streamingIds: { ...st.streamingIds, [id]: true } };
  }),

  endStream: (sid, id) => set((st) => {
    const streamingIds = { ...st.streamingIds };
    delete streamingIds[id];
    const list = (st.messages[sid] ?? []).map((m) => (m.id === id ? { ...m, content: cleanAssistantText(m.content) } : m));
    return { streamingIds, messages: { ...st.messages, [sid]: list } };
  }),

  // ── tasks ──
  upsertTask: (taskId, patch) => set((st) => {
    const prev = st.tasks[taskId] ?? { task_id: taskId, steps: [], started_at: new Date().toISOString(), state: 'running' };
    const clean = Object.fromEntries(Object.entries(patch).filter(([, v]) => v !== undefined));
    const task = { ...prev, ...clean, updated_at: new Date().toISOString() };
    const taskOrder = st.taskOrder.includes(taskId) ? st.taskOrder : [taskId, ...st.taskOrder].slice(0, 50);
    const interventions = { ...st.interventions };
    if (TERMINAL_STATES.has(task.state)) {
      for (const [k, v] of Object.entries(interventions)) if (v.task_id === taskId) delete interventions[k];
    }
    return { tasks: { ...st.tasks, [taskId]: task }, taskOrder, interventions };
  }),
  applyStep: (evt) => set((st) => {
    const prev = st.tasks[evt.task_id] ?? { task_id: evt.task_id, session_id: evt.session_id, steps: [], state: 'running', started_at: evt.timestamp };
    const task = { ...prev, steps: applyStepEvent(prev.steps, evt), updated_at: new Date().toISOString() };
    const taskOrder = st.taskOrder.includes(evt.task_id) ? st.taskOrder : [evt.task_id, ...st.taskOrder].slice(0, 50);
    return { tasks: { ...st.tasks, [evt.task_id]: task }, taskOrder };
  }),

  // ── interventions ──
  addIntervention: (evt) => set((st) => {
    const interventions = {
      ...st.interventions,
      [evt.intervention_id]: { ...evt, received_at: st.interventions[evt.intervention_id]?.received_at ?? Date.now() },
    };
    // The task card says exactly what it waits for: an approval, or an answer.
    const t = evt.task_id && st.tasks[evt.task_id];
    const tasks = t ? { ...st.tasks, [evt.task_id]: { ...t, waitingKind: evt.kind, updated_at: new Date().toISOString() } } : st.tasks;
    return { interventions, tasks };
  }),
  closeIntervention: (id) => set((st) => {
    const interventions = { ...st.interventions };
    const closed = interventions[id];
    delete interventions[id];
    const t = closed?.task_id && st.tasks[closed.task_id];
    const tasks = t ? { ...st.tasks, [closed.task_id]: { ...t, waitingKind: null } } : st.tasks;
    return { interventions, tasks };
  }),
  // A planned subtask changed state (task_stage events from the backend; nothing is inferred here).
  setStage: (taskId, stage) => set((st) => {
    const prev = st.tasks[taskId] ?? { task_id: taskId, steps: [], started_at: new Date().toISOString(), state: 'running' };
    const stages = [...(prev.stages || [])];
    stages[stage.index] = { ...(stages[stage.index] || {}), ...stage,
      ...(stage.status === 'running' ? { started_at: stage.timestamp } : { finished_at: stage.timestamp }) };
    return { tasks: { ...st.tasks, [taskId]: { ...prev, stages, stageTotal: stage.total, updated_at: new Date().toISOString() } } };
  }),
  updateIntervention: (id, patch) => set((st) => (
    st.interventions[id] ? { interventions: { ...st.interventions, [id]: { ...st.interventions[id], ...patch } } } : {}
  )),
  setInterventionFeedback: (id, feedback, sending = false) => set((st) => (
    st.interventions[id] ? { interventions: { ...st.interventions, [id]: { ...st.interventions[id], feedback, sending } } } : {}
  )),

  // ── live view ──
  setViewport: (frame) => set((st) => ({ viewport: frame, viewportHistory: [frame, ...st.viewportHistory].slice(0, 12) })),

  // ── misc ──
  setWsStatus: (wsStatus) => set({ wsStatus }),
  setLlm: (provider, ready) => set({ llm: { provider, ready } }),
  setThemePref: (pref) => {
    writeLocal(THEME_KEY, pref);
    document.documentElement.dataset.theme = resolveTheme(pref);
    set({ themePref: pref });
  },
  setComposerDraft: (composerDraft) => set({ composerDraft }),
  setExecutionMode: (mode) => {
    if (!EXECUTION_MODES.includes(mode)) return;
    writeLocal(MODE_KEY, mode);
    set({ executionMode: mode });
  },
  setLivePanelOpen: (livePanelOpen) => set({ livePanelOpen }),
  resetLive: () => set({ tasks: {}, taskOrder: [], interventions: {}, viewport: null, viewportHistory: [] }),
}));
