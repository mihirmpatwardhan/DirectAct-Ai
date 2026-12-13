/**
 * Pure mapping from real backend task events to what the UI shows.
 * Nothing here invents progress: labels come from task_state_changed and
 * task_step_* events only.
 */

export const TERMINAL_STATES = new Set(['completed', 'failed', 'terminated', 'cancelled']);

const STEP_PHASE = {
  navigate: 'Navigating', new_tab: 'Opening a tab', switch_tab: 'Switching tabs', go_back: 'Going back',
  click: 'Acting on the page', type: 'Typing', select: 'Choosing an option', check: 'Setting an option',
  press: 'Pressing a key', scroll: 'Looking through the page', read: 'Reading the page',
  read_document: 'Reading the document', download: 'Downloading a file', wait: 'Waiting for the page',
  fill_form: 'Filling in the form', upload: 'Attaching a file', media: 'Controlling the video',
  // Desktop applications and local files
  discover_apps: 'Discovering applications', launch_app: 'Opening the application', focus_window: 'Switching windows',
  inspect_window: 'Inspecting the window', click_element: 'Operating the application', set_value: 'Typing',
  type_text: 'Typing', press_key: 'Pressing a key', keyboard_shortcut: 'Using a shortcut', select_item: 'Choosing an item',
  toggle: 'Setting an option', expand: 'Opening a menu', attach_file: 'Attaching the file',
  select_file_in_dialog: 'Choosing the file', interact_with_dialog: 'Answering a dialog', read_text: 'Reading the window',
  wait_for: 'Waiting for the application', verify_state: 'Checking the result', capture_screenshot: 'Capturing the window',
  search_files: 'Searching your folders', read_file: 'Reading the file', summarize: 'Summarising',
  open_file: 'Opening the file',
};

const ENV_DEFAULT = { desktop: 'Working in the application' };

export function stepPhase(commandType, environment) {
  return STEP_PHASE[commandType] ?? ENV_DEFAULT[environment] ?? 'Working on the page';
}

/** The two execution modes. Older records (web/file/hybrid) are shown as the mode they were migrated to. */
export const ROUTE_META = {
  browser: { label: 'Browser', hint: 'Works only in your connected browser' },
  desktop: { label: 'Desktop', hint: 'Works with applications on this PC and your authorized folders' },
  query: { label: 'Answer', hint: 'Answered without acting' },
};

export function executionModeOf(value) {
  if (['desktop', 'file', 'files', 'hybrid'].includes(value)) return 'desktop';
  if (value === 'query') return 'query';
  return 'browser';
}

export function routeMeta(route) {
  return ROUTE_META[executionModeOf(route)];
}

/** Headline for a task from its latest real state + steps. */
export function taskPhase(task) {
  if (!task) return { label: 'Idle', tone: 'idle' };
  switch (task.state) {
    case 'needs_user_input':
    case 'waiting_for_user':
      return { label: APPROVAL_KINDS.has(task.waitingKind) ? 'Awaiting your approval' : 'Needs your answer', tone: 'wait' };
    case 'resuming':
      return { label: 'Resuming', tone: 'live' };
    case 'completed':
      return { label: 'Done', tone: 'ok' };
    case 'failed':
      return { label: 'Couldn’t finish', tone: 'bad' };
    case 'terminated':
      return { label: 'Stopped — no reply in time', tone: 'bad' };
    case 'cancelled':
      return { label: 'Cancelled', tone: 'muted' };
    case 'running': {
      const running = [...(task.steps || [])].reverse().find((s) => s && s.status === 'running');
      if (running) return { label: stepPhase(running.command_type, running.environment), tone: 'live' };
      if (!task.steps?.length) return { label: task.route ? 'Choosing how to do it' : 'Understanding your request', tone: 'live' };
      return { label: 'Deciding the next step', tone: 'live' };
    }
    default:
      return { label: 'Starting', tone: 'live' };
  }
}

const APPROVAL_KINDS = new Set(['confirmation', 'permission', 'authentication']);

/**
 * The planned subtasks with their REAL state: only task_stage events mark a stage running/completed/failed;
 * a stage with no event yet is pending. Stages still marked running when the task ended are reported as
 * "stopped", never as done.
 */
export const STAGE_LABEL = { completed: 'Completed', running: 'In progress', failed: 'Failed', blocked: 'Blocked',
  pending: 'Pending', stopped: 'Stopped' };

export function pipeline(task) {
  const planned = task?.routing?.subtasks || [];
  const stages = task?.stages || [];
  const n = Math.max(planned.length, stages.length, task?.stageTotal || 0);
  const ended = TERMINAL_STATES.has(task?.state);
  const out = [];
  for (let i = 0; i < n; i += 1) {
    const st = stages[i];
    let status = st?.status || 'pending';
    if (status === 'running' && ended) status = 'stopped';
    out.push({ index: i, goal: st?.goal || planned[i]?.goal || `Step ${i + 1}`, status, label: STAGE_LABEL[status] || status,
      started_at: st?.started_at, finished_at: st?.finished_at });
  }
  return out;
}

export function isActive(task) {
  return !!task && !TERMINAL_STATES.has(task.state);
}

/** Intervention kind → what the user is being asked for. */
const KIND_META = {
  clarification: { group: 'question', label: 'Needs clarification' },
  missing_information: { group: 'question', label: 'Needs information' },
  confirmation: { group: 'confirm', label: 'Confirm before I act' },
  authentication: { group: 'auth', label: 'Sign-in needed' },
  two_factor: { group: 'auth', label: 'Verification code needed' },
  captcha: { group: 'captcha', label: 'Human check (CAPTCHA)' },
  site_permission: { group: 'permission', label: 'Site permission request' },
  security_warning: { group: 'security', label: 'Browser security warning' },
  element_not_found: { group: 'stuck', label: 'I can’t read this window' },
  browser_unavailable: { group: 'browser', label: 'Chrome needed' },
  profile_unavailable: { group: 'browser', label: 'Chrome profile needed' },
};

export function interventionMeta(kind) {
  return KIND_META[kind] ?? { group: 'stuck', label: 'I need your guidance' };
}

/** Memory task status → honest label. */
export function memoryStatus(task) {
  switch (task?.status) {
    case 'completed':
      return task.verified ? { text: 'Completed · verified', tone: 'ok' } : { text: 'Completed · not verified', tone: 'wait' };
    case 'terminated': return { text: 'Stopped (no reply)', tone: 'bad' };
    case 'failed': return { text: 'Failed', tone: 'bad' };
    case 'cancelled': return { text: 'Cancelled', tone: 'muted' };
    case 'waiting': return { text: 'Waiting for you', tone: 'wait' };
    case 'running': return { text: 'Running', tone: 'live' };
    case 'resumed': return { text: 'Continued later', tone: 'muted' };
    default: return { text: task?.status ?? 'Unknown', tone: 'muted' };
  }
}

export const RESUMABLE = new Set(['terminated', 'failed', 'cancelled', 'waiting', 'running']);

export function canResume(task, liveTaskIds = new Set()) {
  return !!task && RESUMABLE.has(task.status) && !liveTaskIds.has(task.id);
}

export function provenanceLabel(p) {
  return ({ verified: 'Verified result', observed: 'Seen on a page', user_provided: 'You told me',
    agent_summary: 'Agent summary · unverified' })[p] ?? p;
}

export const EVENT_LABELS = {
  requested: 'You asked', executed: 'Did', verified: 'Verified', failed: 'Problem', extracted: 'Found',
  intervention: 'Asked you', user_response: 'You replied', user_decision: 'You decided', checkpoint: 'Checkpoint',
  outcome: 'Outcome', resumed: 'Continued', artifact: 'File', navigation: 'Opened', planned: 'Planned',
};

/** Merge a step event into a task's step list (pure). */
export function applyStepEvent(steps = [], evt) {
  const next = steps.slice();
  const i = evt.step_index;
  const prev = next[i] ?? {};
  if (evt.type === 'task_step_started') {
    next[i] = {
      ...prev, index: i, command_type: evt.command_type, description: evt.description, status: 'running',
      started_at: evt.timestamp, environment: evt.environment ?? prev.environment, app: evt.app || prev.app,
    };
  } else {
    next[i] = {
      ...prev, index: i, command_type: evt.command_type ?? prev.command_type,
      description: prev.description ?? evt.output_summary, status: evt.success ? 'done' : 'failed',
      output: evt.output_summary, error: evt.error, duration_ms: evt.duration_ms, verified: evt.verified,
      environment: evt.environment ?? prev.environment, app: evt.app || prev.app,
      ...(evt.artifact ? { artifact: evt.artifact } : {}),
    };
  }
  return next;
}
