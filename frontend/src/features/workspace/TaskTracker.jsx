import { memo } from 'react';
import { AnimatePresence, motion } from 'motion/react';
import { AppWindow, Check, FileText, Hand, Paperclip, Square, X } from 'lucide-react';
import { Pill } from '../../components/ui/Pill.jsx';
import { isActive, pipeline, routeMeta, stepPhase, taskPhase } from '../../lib/taskModel.js';
import { sendCancelTask } from '../../lib/socket.js';
import { cx, relativeTime } from '../../lib/format.js';

/** Live execution trace for one task — built only from task_state_changed and task_step_* events. */
export const TaskTracker = memo(function TaskTracker({ task, compact = false }) {
  if (!task) return null;
  const phase = taskPhase(task);
  const steps = (task.steps || []).filter(Boolean);
  const active = isActive(task);
  const shown = compact ? steps.slice(-4) : steps;
  return (
    <div className="rounded-[18px] border border-line bg-surface p-4">
      <div className="flex items-start gap-3">
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-1.5">
            <Pill tone={phase.tone} dot={active}>{phase.label}</Pill>
            {task.route && (
              <span className="rounded-full border border-line px-2 py-0.5 text-[11px] text-muted" title={routeMeta(task.route).hint}>
                {routeMeta(task.route).label}
              </span>
            )}
          </div>
          <p className="mt-2 line-clamp-3 text-[14px] font-medium leading-snug">{task.instruction || 'Task'}</p>
          {task.app && (
            <p className="mt-1 flex items-center gap-1.5 text-[12px] text-muted">
              <AppWindow size={13} className="shrink-0 text-ember" />
              <span className="truncate">{task.app}{task.window ? ` — ${task.window}` : ''}</span>
              {task.accessibility && task.accessibility !== 'good' && (
                <span className="shrink-0 text-amber">· limited accessibility</span>
              )}
            </p>
          )}
          <p className="mt-1 text-[11.5px] text-faint">
            Started {relativeTime(task.started_at)}{steps.length ? ` · ${steps.length} step${steps.length === 1 ? '' : 's'}` : ''}
          </p>
        </div>
        {active && (
          <button onClick={() => sendCancelTask(task.task_id)} title="Stop this task — your apps and Chrome stay open" aria-label="Stop this task"
            className="grid size-9 shrink-0 place-items-center rounded-full border border-line text-muted hover:border-danger/40 hover:text-danger">
            <Square size={12} fill="currentColor" />
          </button>
        )}
      </div>

      {(task.state === 'waiting_for_user' || task.state === 'needs_user_input') && (
        <p className="mt-3 flex items-center gap-2 rounded-ctl bg-amber-soft px-3 py-2 text-[13px] text-amber">
          <Hand size={15} /> Paused — answer the request in the conversation.
        </p>
      )}
      {task.reason && !active && task.state !== 'completed' && (
        <p className="mt-3 rounded-ctl bg-raised px-3 py-2 text-[13px] text-muted">{task.reason}</p>
      )}

      {task.stages?.length > 0 && <Pipeline task={task} compact={compact} />}
      {task.routing && !compact && <RouteDecision routing={task.routing} />}
      {task.plan && !compact && <TaskPlan plan={task.plan} />}
      {task.attachments?.length > 0 && <Attachments items={task.attachments} />}

      {shown.length > 0 && (
        <ol className="trace mt-4 space-y-3" aria-label="Steps">
          {compact && steps.length > shown.length && (
            <li className="pl-9 text-[12px] text-faint">{steps.length - shown.length} earlier step{steps.length - shown.length === 1 ? '' : 's'}</li>
          )}
          <AnimatePresence initial={false}>
            {shown.map((s) => (
              <motion.li key={s.index} initial={{ opacity: 0, x: -4 }} animate={{ opacity: 1, x: 0 }} className="relative pl-9">
                <span className={cx('absolute left-0 top-0.5 grid size-6 place-items-center rounded-full border-2 bg-surface',
                  s.status === 'done' && 'border-signal text-signal',
                  s.status === 'failed' && 'border-danger text-danger',
                  s.status === 'running' && 'border-ember text-ember')}>
                  {s.status === 'done' && <Check size={12} strokeWidth={3} />}
                  {s.status === 'failed' && <X size={12} strokeWidth={3} />}
                  {s.status === 'running' && <span className="size-2 animate-breathe rounded-full bg-ember" />}
                </span>
                <p className="text-[11px] font-semibold uppercase tracking-[0.06em] text-faint">
                  {stepPhase(s.command_type, s.environment)}{s.app ? ` · ${s.app}` : ''}
                </p>
                <p className="break-words text-[13.5px] leading-snug">{s.description || s.output}</p>
                {s.status === 'done' && s.output && s.description && s.output !== s.description && !compact && (
                  <p className="mt-0.5 break-words text-[12px] text-muted">{s.output}</p>
                )}
                {s.artifact && <FileChip file={s.artifact} />}
                {s.status === 'failed' && s.error && <p className="mt-0.5 text-[12px] text-danger">{s.error}</p>}
                {s.status === 'done' && s.verified === false && (
                  <p className="mt-0.5 text-[12px] text-faint">{s.environment === 'desktop' ? 'No visible change in the window' : 'No visible change on the page'}</p>
                )}
              </motion.li>
            ))}
          </AnimatePresence>
        </ol>
      )}
    </div>
  );
});

/** The planned subtasks and where each one really is (Completed / In progress / Pending / Failed / Blocked). */
function Pipeline({ task, compact }) {
  const rows = pipeline(task);
  const done = rows.filter((r) => r.status === 'completed').length;
  return (
    <div className="mt-3 rounded-ctl bg-raised px-3 py-2" aria-label="Execution pipeline">
      <p className="text-[11px] font-semibold uppercase tracking-[0.06em] text-faint">
        Pipeline · {done} of {rows.length} done
      </p>
      <ol className="mt-1.5 space-y-1">
        {rows.map((r) => (
          <li key={r.index} className="flex items-start gap-2 text-[13px]">
            <span className={cx('mt-0.5 shrink-0 rounded px-1.5 text-[10.5px] font-semibold uppercase',
              r.status === 'completed' && 'bg-signal/15 text-signal',
              r.status === 'running' && 'bg-ember/15 text-ember',
              (r.status === 'failed' || r.status === 'blocked') && 'bg-danger/15 text-danger',
              (r.status === 'pending' || r.status === 'stopped') && 'bg-surface text-faint')}>
              {r.label}
            </span>
            <span className={cx('min-w-0 flex-1 break-words', r.status === 'pending' && 'text-muted')}>{r.goal}</span>
            {!compact && (r.finished_at || r.started_at) && (
              <span className="shrink-0 text-[11px] text-faint">{relativeTime(r.finished_at || r.started_at)}</span>
            )}
          </li>
        ))}
      </ol>
    </div>
  );
}

/** The mode the task runs in (chosen by the user) and the steps planned inside it. */
function RouteDecision({ routing }) {
  return (
    <details className="mt-3 rounded-ctl bg-raised px-3 py-2 text-[13px]" open={routing.blocked}>
      <summary className="cursor-pointer select-none font-medium">
        Mode: {routeMeta(routing.route).label}{routing.blocked ? ' — can’t run yet' : ''}
      </summary>
      <p className="mt-2 text-muted">{routing.blocked ? routing.limitation : routing.reason}</p>
      {routing.subtasks?.length > 0 && (
        <ol className="mt-2 list-decimal space-y-0.5 pl-5 text-muted">
          {routing.subtasks.map((s, i) => <li key={i}>{s.goal}</li>)}
        </ol>
      )}
      {routing.candidates?.length > 1 && (
        <ul className="mt-2 space-y-0.5 text-[12px] text-faint">
          {routing.candidates.map((c, i) => (
            <li key={i}>{routeMeta(c.route).label} {c.available ? '' : '(unavailable)'} — {c.why}</li>
          ))}
        </ul>
      )}
      {routing.understoodBy === 'rules' && (
        <p className="mt-2 text-[12px] text-faint">Understood without the AI model (rule-based fallback).</p>
      )}
    </details>
  );
}

function Attachments({ items }) {
  return (
    <div className="mt-3 rounded-ctl bg-raised px-3 py-2">
      <p className="text-[11px] font-semibold uppercase tracking-[0.06em] text-faint">Attached in the application</p>
      <ul className="mt-1 space-y-1">
        {items.map((a) => (
          <li key={a.name} className="flex items-center gap-2 text-[13px]">
            <Paperclip size={13} className="shrink-0 text-ember" />
            <span className="min-w-0 flex-1 truncate">{a.name}</span>
            {a.size_label && <span className="text-[12px] text-faint">{a.size_label}</span>}
            <span className={cx('text-[12px]', a.verified ? 'text-signal' : 'text-amber')}>
              {a.verified ? 'confirmed in the window' : 'not confirmed'}
            </span>
          </li>
        ))}
      </ul>
    </div>
  );
}

/** A local file the task found or attached: name, extension, size and whether it was verified. */
export function FileChip({ file }) {
  const ext = (file.name || '').split('.').pop()?.toUpperCase();
  return (
    <div className="mt-1.5 flex items-center gap-2 rounded-ctl border border-line bg-surface px-2.5 py-1.5 text-[12.5px]">
      <FileText size={14} className="shrink-0 text-ember" />
      <span className="min-w-0 flex-1 truncate" title={file.path || file.name}>{file.name}</span>
      {ext && <span className="rounded bg-raised px-1.5 text-[10.5px] font-semibold text-muted">{ext}</span>}
      {file.size_label && <span className="text-faint">{file.size_label}</span>}
      {file.kind === 'attachment' && (
        <span className={file.verified ? 'text-signal' : 'text-amber'}>{file.verified ? 'attached ✓' : 'not confirmed'}</span>
      )}
    </div>
  );
}

/** The agent's own understanding of the request: goal, plan and any content it wrote (shown as plain text). */
function TaskPlan({ plan }) {
  const prepared = Object.entries(plan.prepared || {}).filter(([, v]) => typeof v === 'string' && v.trim());
  const steps = (plan.steps || []).filter((s) => typeof s === 'string' && s.trim());
  if (!plan.goal && !steps.length && !prepared.length) return null;
  return (
    <details className="mt-3 rounded-ctl bg-raised px-3 py-2 text-[13px]">
      <summary className="cursor-pointer select-none font-medium">Plan{plan.goal ? `: ${plan.goal}` : ''}</summary>
      {plan.outcome && <p className="mt-2 text-muted">Finished when: {plan.outcome}</p>}
      {steps.length > 0 && (
        <ol className="mt-2 list-decimal space-y-0.5 pl-5 text-muted">
          {steps.map((s, i) => <li key={i} className="break-words">{s}</li>)}
        </ol>
      )}
      {prepared.length > 0 && (
        <div className="mt-2 space-y-2">
          <p className="text-[11px] font-semibold uppercase tracking-[0.06em] text-faint">Content I prepared</p>
          {prepared.map(([k, v]) => (
            <div key={k}>
              <p className="text-[12px] font-medium">{k}</p>
              <p className="whitespace-pre-wrap break-words text-muted">{v}</p>
            </div>
          ))}
        </div>
      )}
    </details>
  );
}
