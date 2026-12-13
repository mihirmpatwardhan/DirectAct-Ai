import { AppWindow, Globe2, ShieldCheck, TriangleAlert } from 'lucide-react';
import { useApp } from '../../store/app.js';
import { useBrowser } from '../../store/browser.js';
import { executionModeOf, isActive } from '../../lib/taskModel.js';
import { cx } from '../../lib/format.js';

const PHASE_LABEL = {
  launching: 'Opening the application', deciding: 'Reading the window and deciding', executing: 'Acting',
  recovering: 'Recovering from an error', waiting_for_approval: 'Waiting for your approval',
  verifying: 'Verifying the result', finished: 'Finished',
};

function Row({ label, children }) {
  return (
    <div className="flex items-baseline justify-between gap-3 py-1">
      <dt className="shrink-0 text-[12px] text-faint">{label}</dt>
      <dd className="min-w-0 truncate text-right text-[12.5px]">{children}</dd>
    </div>
  );
}

/**
 * Live state of the selected execution mode. Everything shown comes from backend events
 * (browser status, task_route, task_progress); nothing is simulated.
 */
export function ModePanel({ task }) {
  const chosen = useApp((s) => s.executionMode);
  const mode = task ? executionModeOf(task.executionMode || task.route || chosen) : chosen;
  return mode === 'desktop' ? <DesktopPanel task={task} /> : <BrowserPanel task={task} />;
}

function BrowserPanel({ task }) {
  const status = useBrowser((s) => s.status);
  const profiles = useBrowser((s) => s.profiles);
  const profile = profiles.find((p) => p.active);
  const shot = useApp((s) => s.viewport);
  const page = shot && shot.environment !== 'desktop' ? shot.label : null;
  return (
    <section aria-label="Browser mode" className="rounded-[16px] border border-line bg-surface p-3.5">
      <header className="mb-1.5 flex items-center gap-2">
        <Globe2 size={16} className="text-ember" />
        <h3 className="flex-1 text-[13px] font-semibold uppercase tracking-[0.06em]">Browser mode</h3>
        <span className={cx('size-2 rounded-full', status?.connected ? 'bg-signal' : 'bg-faint')} />
        <span className="text-[12px] text-muted">{status?.connected ? 'Connected' : 'Not connected'}</span>
      </header>
      <dl className="divide-y divide-line/60">
        <Row label="Browser">{`Chrome${status?.browser_version ? ` ${status.browser_version.split('.')[0]}` : ''}`}</Row>
        <Row label="Profile">{profile?.display_name || 'None selected'}</Row>
        <Row label="Session">{status?.connected ? `${status.tabs ?? 0} Direct Act tab${status.tabs === 1 ? '' : 's'}` : 'Opens with your first task'}</Row>
        <Row label="Current page">{page || '—'}</Row>
        {task && <Row label="Task">{isActive(task) ? 'Running' : task.state || '—'}</Row>}
      </dl>
    </section>
  );
}

function DesktopPanel({ task }) {
  const d = task?.desktop ?? {};
  const running = task && isActive(task);
  const phase = d.phase ? (PHASE_LABEL[d.phase] || d.phase) : running ? 'Starting' : null;
  return (
    <section aria-label="Desktop mode" className="rounded-[16px] border border-line bg-surface p-3.5">
      <header className="mb-1.5 flex items-center gap-2">
        <AppWindow size={16} className="text-ember" />
        <h3 className="flex-1 text-[13px] font-semibold uppercase tracking-[0.06em]">Desktop mode</h3>
        <span className={cx('size-2 rounded-full', running ? 'bg-signal' : 'bg-faint')} />
        <span className="text-[12px] text-muted">{running ? 'Working' : 'Ready'}</span>
      </header>
      <dl className="divide-y divide-line/60">
        <Row label="Application">{task?.app || '—'}</Row>
        <Row label="Active window">{task?.window || '—'}</Row>
        <Row label="Controls read">
          {typeof d.controls === 'number' ? `${d.controls}${task?.accessibility ? ` · accessibility ${task.accessibility}` : ''}` : '—'}
        </Row>
        {d.dialogs?.length > 0 && <Row label="Dialog">{d.dialogs.join(', ')}</Row>}
        <Row label="Status">{phase || '—'}</Row>
        <Row label="Current action">{d.action || '—'}</Row>
        {typeof d.step === 'number' && <Row label="Progress">{`Step ${d.step}${d.budget ? ` of at most ${d.budget}` : ''}`}</Row>}
        {d.result && <Row label="Last result">{d.result}</Row>}
      </dl>
      {task?.attachments?.length > 0 && (
        <p className="mt-2 flex items-center gap-1.5 text-[12px] text-muted">
          <ShieldCheck size={13} className="text-signal" />
          Attached: {task.attachments.map((a) => `${a.name}${a.verified ? ' (verified)' : ''}`).join(', ')}
        </p>
      )}
      {d.error && (
        <p role="alert" className="mt-2 flex items-start gap-1.5 rounded-ctl bg-danger-soft px-2.5 py-2 text-[12px] text-danger">
          <TriangleAlert size={13} className="mt-0.5 shrink-0" /> {d.error}
        </p>
      )}
    </section>
  );
}
