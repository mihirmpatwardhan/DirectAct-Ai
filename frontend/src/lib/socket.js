/**
 * One live WebSocket per active conversation (/ws/{session_id}).
 * The browser sends the HttpOnly session cookie on the upgrade; no token is ever in the URL or in JS.
 * Every task, step, intervention and screenshot in the UI arrives here.
 * Messages typed while (re)connecting are queued, never dropped.
 */
import { useEffect } from 'react';
import { useApp } from '../store/app.js';

const BASE_RECONNECT_MS = 2000;
const MAX_RECONNECT_MS = 30000;

const WS_SUBPROTOCOL = 'directact.v1';

function wsUrl(sessionId) {
  const proto = location.protocol === 'https:' ? 'wss' : 'ws';
  return `${proto}://${location.host}/ws/${encodeURIComponent(sessionId)}`;
}

function wsProtocols() {
  return [WS_SUBPROTOCOL];
}

export function handleEvent(evt, sid, store = useApp.getState()) {
  switch (evt.type) {
    case 'text_chunk':
    case 'stream_chunk':
      if (evt.message_id) store.appendChunk(sid, evt.message_id, evt.content ?? evt.chunk ?? '');
      break;
    case 'stream_end':
      if (evt.message_id) store.endStream(sid, evt.message_id);
      break;
    case 'task_started':
      store.upsertTask(evt.task_id, { session_id: sid, instruction: evt.original_intent, state: 'running' });
      break;
    case 'task_state_changed':
      store.upsertTask(evt.task_id, {
        session_id: sid, state: evt.state, reason: evt.reason ?? null,
        ...(evt.instruction ? { instruction: evt.instruction } : {}),
      });
      break;
    case 'task_plan':
      // What the agent understood and prepared before acting (goal, steps, content it wrote).
      store.upsertTask(evt.task_id, {
        session_id: sid,
        plan: {
          goal: evt.goal ?? '', outcome: evt.final_outcome ?? '', steps: Array.isArray(evt.steps) ? evt.steps : [],
          prepared: evt.prepared_content && typeof evt.prepared_content === 'object' ? evt.prepared_content : {},
          approvals: Array.isArray(evt.needs_approval) ? evt.needs_approval : [],
        },
      });
      break;
    case 'task_route':
      // How the request will be done: chosen environment, the alternatives considered and why.
      store.upsertTask(evt.task_id, {
        session_id: sid, route: evt.route, executionMode: evt.execution_mode || undefined,
        routing: {
          route: evt.route, reason: evt.reason ?? '', blocked: !!evt.blocked, limitation: evt.limitation ?? '',
          candidates: Array.isArray(evt.candidates) ? evt.candidates : [],
          subtasks: Array.isArray(evt.subtasks) ? evt.subtasks : [], understoodBy: evt.understood_by ?? '',
        },
      });
      break;
    case 'task_progress':
      if (evt.task_id && evt.environment === 'desktop') {
        store.upsertTask(evt.task_id, {
          executionMode: 'desktop',
          app: evt.app || undefined, window: evt.window || undefined,
          accessibility: evt.accessibility || undefined,
          attachments: Array.isArray(evt.attachments) ? evt.attachments : undefined,
          desktop: {
            phase: evt.phase || undefined, action: evt.current_action || undefined, result: evt.action_result || undefined,
            controls: typeof evt.controls === 'number' ? evt.controls : undefined,
            dialogs: Array.isArray(evt.dialogs) ? evt.dialogs : undefined,
            step: evt.step, budget: evt.budget, error: evt.error || null,
            lastOk: evt.last_successful_action || undefined,
          },
        });
      }
      break;
    case 'emergency_stop_result':
      store.addLocalMessage(sid, {
        id: `stop-${Date.now()}`, session_id: sid, role: 'assistant', local: true, created_at: new Date().toISOString(),
        content: `⏹️ Emergency stop: ${evt.stopped?.length ? `${evt.stopped.length} task(s) stopped` : 'no task was running'}. `
          + 'No further actions will be taken; your applications and browser were left as they are.',
      });
      break;
    case 'task_stage':
      if (evt.task_id && Number.isInteger(evt.index)) {
        store.setStage(evt.task_id, {
          index: evt.index, total: evt.total, goal: evt.goal ?? '', operation: evt.operation ?? '',
          status: evt.status, timestamp: evt.timestamp ?? new Date().toISOString(),
        });
      }
      break;
    case 'task_step_started':
    case 'task_step_completed':
      store.applyStep({ ...evt, session_id: sid });
      break;
    case 'task_completed':
      store.upsertTask(evt.task_id, { state: 'completed' });
      break;
    case 'task_failed':
      store.upsertTask(evt.task_id, { state: 'failed', reason: evt.reason ?? null });
      break;
    case 'intervention_requested':
      store.addIntervention({ ...evt, session_id: evt.session_id ?? sid });
      break;
    case 'intervention_updated':
      // The server moved the request's window (the user is typing) or marked it as waiting (no input for a while).
      store.updateIntervention(evt.intervention_id, {
        ...(evt.deadline_at ? { deadline_at: evt.deadline_at } : {}),
        hitl_state: evt.hitl_state, notice: evt.message || null,
      });
      break;
    case 'intervention_resolved':
      store.closeIntervention(evt.intervention_id);
      if (evt.outcome === 'timed_out') {
        store.addLocalMessage(sid, {
          id: `notice-${evt.intervention_id}`, session_id: sid, role: 'assistant', local: true,
          content: `⏸️ ${evt.message} Your browser and applications were left open.`, created_at: new Date().toISOString(),
        });
      }
      break;
    case 'intervention_response_result':
      if (evt.accepted) store.setInterventionFeedback(evt.intervention_id, 'Got it — continuing…', true);
      else if (['expired', 'already_resolved', 'not_found'].includes(evt.status)) store.closeIntervention(evt.intervention_id);
      else store.setInterventionFeedback(evt.intervention_id, evt.message, false);
      break;
    case 'viewport_screenshot':
      if (evt.data) {
        store.setViewport({
          data: evt.data, label: evt.label, timestamp: evt.timestamp, format: evt.format || 'jpeg',
          environment: evt.environment || 'browser',
        });
      }
      break;
    case 'system_status':
    case 'status': {
      const d = evt.details ?? evt.data ?? {};
      if (d.llm_provider) store.setLlm(d.llm_provider, !!d.llm_ready);
      break;
    }
    default:
      break;
  }
}

class SessionSocket {
  constructor() {
    this.ws = null;
    this.sid = null;
    this.outbox = [];
    this.timer = null;
    this.heartbeat = null;
    this.attempt = 0;
  }

  open(sid) {
    if (this.sid === sid && this.ws && this.ws.readyState <= 1) return;
    this.close();
    this.sid = sid;
    this.attempt = 0;
    this.connect();
    this.heartbeat = setInterval(() => {
      if (this.ws?.readyState === 1) this.ws.send(JSON.stringify({ type: 'ping' }));
    }, 25000);
  }

  connect() {
    const sid = this.sid;
    if (!sid) return;
    const store = useApp.getState();
    store.setWsStatus('connecting');
    const ws = new WebSocket(wsUrl(sid), wsProtocols());
    this.ws = ws;
    ws.onopen = () => {
      if (this.ws !== ws) return;
      this.attempt = 0;
      const mine = this.outbox.filter((m) => m.sid === sid);
      this.outbox = this.outbox.filter((m) => m.sid !== sid);
      mine.forEach((m) => ws.send(m.data));
      useApp.getState().setWsStatus('connected');
    };
    ws.onmessage = (ev) => {
      if (this.ws !== ws) return;
      try { handleEvent(JSON.parse(ev.data), sid); } catch { /* malformed frame */ }
    };
    ws.onerror = () => { if (this.ws === ws) useApp.getState().setWsStatus('error'); };
    ws.onclose = (e) => {
      if (this.ws !== ws) return;
      this.ws = null;
      if (e.code === 4001) {
        // Session ended (signed out here or on another device, or expired): re-check sign-in.
        useApp.getState().setWsStatus('error');
        import('../store/auth.js').then((m) => m.useAuth.getState().check()).catch(() => {});
        return;
      }
      if ([4003, 4004].includes(e.code)) { useApp.getState().setWsStatus('error'); return; }
      useApp.getState().setWsStatus('disconnected');
      const delay = Math.min(BASE_RECONNECT_MS * 1.6 ** this.attempt, MAX_RECONNECT_MS);
      this.attempt += 1;
      this.timer = setTimeout(() => this.connect(), delay);
    };
  }

  close() {
    clearTimeout(this.timer);
    clearInterval(this.heartbeat);
    const ws = this.ws;
    this.ws = null;
    this.sid = null;
    if (ws) { ws.onclose = null; ws.close(); }
    useApp.getState().setWsStatus('idle');
  }

  send(payload, sid = this.sid) {
    const data = JSON.stringify(payload);
    if (this.ws?.readyState === 1 && sid === this.sid) this.ws.send(data);
    else this.outbox.push({ sid, data });
  }
}

export const socket = new SessionSocket();

/** Send a task. executionMode is 'browser' or 'desktop' — the backend runs it only in that environment. */
export const sendChat = (sid, content, { executionMode, resumeTaskId } = {}) =>
  socket.send({ type: 'chat_message', content, execution_mode: executionMode, ...(resumeTaskId ? { resume_task_id: resumeTaskId } : {}) }, sid);

export const sendReply = (interventionId, taskId, text, channel) => {
  useApp.getState().setInterventionFeedback(interventionId, 'Sending…', true);
  socket.send({ type: 'intervention_response', intervention_id: interventionId, task_id: taskId, text, channel });
};

/**
 * The user is typing, pasting or dictating a reply: the server restarts the request's inactivity window.
 * Sent only while connected (an offline signal is meaningless) and at most every 3 s per request.
 */
const lastActivity = new Map();
export const sendActivity = (interventionId, kind = 'typing', now = Date.now()) => {
  if (!interventionId || now - (lastActivity.get(interventionId) || 0) < 3000) return false;
  if (socket.ws?.readyState !== 1) return false;
  lastActivity.set(interventionId, now);
  socket.ws.send(JSON.stringify({ type: 'intervention_activity', intervention_id: interventionId, kind }));
  return true;
};

export const sendCancelTask = (taskId) => socket.send({ type: 'cancel_task', task_id: taskId });

/** Emergency stop: cancels every running task of this user and refuses further desktop actions. */
export const sendEmergencyStop = () => socket.send({ type: 'emergency_stop' });

/** Keep the socket bound to the active conversation for the whole signed-in app. */
export function useSessionSocket(sessionId) {
  useEffect(() => {
    if (!sessionId) { socket.close(); return undefined; }
    socket.open(sessionId);
    return undefined;
  }, [sessionId]);
  useEffect(() => () => socket.close(), []);
}
