import { useCallback, useEffect, useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { History, Play, Search, X } from 'lucide-react';
import { PageHeader } from '../../components/ui/PageHeader.jsx';
import { Pill } from '../../components/ui/Pill.jsx';
import { Spinner } from '../../components/ui/Spinner.jsx';
import { EmptyState } from '../../components/ui/EmptyState.jsx';
import { Button, IconButton } from '../../components/ui/Button.jsx';
import { confirmAction } from '../../components/ui/Confirm.jsx';
import { toast } from '../../components/ui/Toast.jsx';
import { memoryApi, errorMessage } from '../../lib/api.js';
import { canResume, executionModeOf, isActive, memoryStatus, provenanceLabel, routeMeta } from '../../lib/taskModel.js';
import { cx, relativeTime, toDate } from '../../lib/format.js';
import { useApp } from '../../store/app.js';
import { TaskDetail } from './TaskDetail.jsx';
import { resumeTask } from './resume.js';

const FILTERS = [
  ['all', 'All'],
  ['open', 'Unfinished'],
  ['done', 'Completed'],
  ['stopped', 'Failed / stopped'],
  ['browser', 'Browser'],
  ['desktop', 'Desktop'],
];

function inFilter(t, f) {
  if (f === 'open') return ['terminated', 'failed', 'cancelled', 'waiting', 'running'].includes(t.status);
  if (f === 'done') return t.status === 'completed';
  if (f === 'stopped') return ['failed', 'terminated', 'cancelled'].includes(t.status);
  if (f === 'browser') return executionModeOf(t.execution_mode || t.environment) === 'browser';
  if (f === 'desktop') return executionModeOf(t.execution_mode || t.environment) === 'desktop';
  return true;
}

function dayLabel(d) {
  const date = toDate(d);
  if (!date) return 'Earlier';
  const today = new Date(); today.setHours(0, 0, 0, 0);
  const diff = Math.round((today - new Date(date).setHours(0, 0, 0, 0)) / 86400000);
  if (diff <= 0) return 'Today';
  if (diff === 1) return 'Yesterday';
  if (diff < 7) return 'This week';
  return date.toLocaleDateString(undefined, { month: 'long', year: 'numeric' });
}

export default function HistoryPage() {
  const navigate = useNavigate();
  const tasksMap = useApp((s) => s.tasks);
  const liveIds = useMemo(() => new Set(Object.values(tasksMap).filter(isActive).map((t) => t.task_id)), [tasksMap]);
  const [tasks, setTasks] = useState(null);
  const [error, setError] = useState(null);
  const [filter, setFilter] = useState('all');
  const [query, setQuery] = useState('');
  const [hits, setHits] = useState(null);
  const [searching, setSearching] = useState(false);
  const [openId, setOpenId] = useState(null);

  useEffect(() => { document.title = 'History — Direct Act'; }, []);
  const load = useCallback(() => {
    setError(null);
    memoryApi.tasks().then(setTasks).catch((e) => setError(errorMessage(e)));
  }, []);
  useEffect(load, [load]);

  const search = async (e) => {
    e?.preventDefault();
    const q = query.trim();
    if (!q) { setHits(null); return; }
    setSearching(true);
    try { setHits(await memoryApi.search(q)); } catch (err) { toast(errorMessage(err), 'bad'); } finally { setSearching(false); }
  };

  const remove = async (t) => {
    const ok = await confirmAction({ title: 'Delete this task from history?', danger: true, confirmLabel: 'Delete',
      body: `“${t.instruction.slice(0, 160)}”\n\nIts timeline, remembered page content and any downloaded files are deleted. This can’t be undone.` });
    if (!ok) return;
    try { await memoryApi.deleteTask(t.id); setOpenId(null); setHits(null); load(); toast('Deleted from history'); }
    catch (err) { toast(errorMessage(err), 'bad'); }
  };

  const resume = async (t) => {
    try { setOpenId(null); await resumeTask(t, navigate); } catch (err) { toast(errorMessage(err), 'bad'); }
  };

  const visible = (tasks ?? []).filter((t) => inFilter(t, filter));
  const groups = [];
  for (const t of visible) {
    const label = dayLabel(t.created_at);
    if (!groups.length || groups[groups.length - 1].label !== label) groups.push({ label, items: [] });
    groups[groups.length - 1].items.push(t);
  }

  return (
    <div className="mx-auto w-full max-w-[1120px] px-4 pb-10 sm:px-8">
      <PageHeader icon={History} title="History" subtitle="Every task you asked Direct Act to do — private to your account. Search it, continue unfinished work, or delete it." />

      <form onSubmit={search} className="relative" role="search">
        <Search size={18} className="pointer-events-none absolute left-4 top-1/2 -translate-y-1/2 text-faint" />
        <label htmlFor="history-search" className="sr-only">Search history</label>
        <input id="history-search" value={query} onChange={(e) => { setQuery(e.target.value); if (!e.target.value) setHits(null); }}
          placeholder="Search tasks, pages and documents — e.g. invoice, flight, contract page 2"
          className="h-12 w-full rounded-[14px] border border-line bg-surface pl-11 pr-24 text-[15px] outline-none placeholder:text-faint focus:border-ember" />
        <div className="absolute right-1.5 top-1/2 flex -translate-y-1/2 items-center gap-1">
          {query && <IconButton size="sm" label="Clear search" onClick={() => { setQuery(''); setHits(null); }}><X size={16} /></IconButton>}
          <Button type="submit" size="sm" variant="secondary" loading={searching}>Search</Button>
        </div>
      </form>

      {hits !== null ? (
        <section className="mt-6" aria-label="Search results">
          <p className="mb-3 text-sm text-muted">{hits.length ? `${hits.length} result${hits.length === 1 ? '' : 's'} for “${query}”` : `Nothing in your history matches “${query}”.`}</p>
          <ul className="space-y-2">
            {hits.map((h) => (
              <li key={`${h.kind}-${h.id}`}>
                <button onClick={() => h.task_id && setOpenId(h.task_id)} disabled={!h.task_id}
                  className="w-full rounded-[14px] border border-line bg-surface p-4 text-left transition-colors hover:border-line-strong">
                  <p className="font-medium">{h.title}</p>
                  {h.snippet && <p className="mt-1 line-clamp-3 text-sm text-muted">{h.snippet}</p>}
                  <div className="mt-2 flex flex-wrap items-center gap-2 text-[12px] text-faint">
                    <Pill tone={h.provenance === 'verified' ? 'ok' : 'muted'}>{provenanceLabel(h.provenance)}</Pill>
                    <span>{relativeTime(h.created_at)}</span>
                    {h.source_url && <span className="truncate">{h.source_url}</span>}
                  </div>
                </button>
              </li>
            ))}
          </ul>
        </section>
      ) : (
        <>
          <div className="mt-5 flex gap-2 overflow-x-auto pb-1 no-scrollbar" role="tablist" aria-label="Filter tasks">
            {FILTERS.map(([id, label]) => (
              <button key={id} role="tab" aria-selected={filter === id} onClick={() => setFilter(id)}
                className={cx('h-9 shrink-0 rounded-full border px-4 text-[13px] font-medium transition-colors',
                  filter === id ? 'border-ember bg-ember-soft text-ember' : 'border-line text-muted hover:text-text')}>
                {label}
              </button>
            ))}
          </div>
          {error && <p className="mt-6 rounded-ctl bg-danger-soft px-4 py-3 text-sm text-danger">{error} <button className="underline" onClick={load}>Retry</button></p>}
          {!tasks && !error && <div className="grid h-48 place-items-center"><Spinner size={22} className="text-ember" /></div>}
          {tasks && visible.length === 0 && (
            <EmptyState icon={History} title={tasks.length ? 'No tasks match this filter' : 'No tasks yet'}
              action={!tasks.length && <Button variant="primary" onClick={() => navigate('/app')}>Give your first instruction</Button>}>
              {tasks.length ? 'Try another filter.' : 'Everything you ask Direct Act to do — in the browser, in desktop apps or with your files — is remembered here, only for you.'}
            </EmptyState>
          )}
          {groups.map((g) => (
            <section key={g.label} className="mt-6">
              <h2 className="mb-2 font-sans text-[12px] font-semibold uppercase tracking-[0.08em] text-faint">{g.label}</h2>
              <ul className="divide-y divide-line overflow-hidden rounded-[16px] border border-line bg-surface">
                {g.items.map((t) => {
                  const st = memoryStatus(t);
                  return (
                    <li key={t.id} className="flex items-center gap-2 pr-2">
                      <button onClick={() => setOpenId(t.id)} className="min-w-0 flex-1 px-4 py-3.5 text-left hover:bg-raised/50">
                        <p className="truncate font-medium">{t.instruction}</p>
                        <div className="mt-1.5 flex flex-wrap items-center gap-2 text-[12px] text-faint">
                          <Pill tone={st.tone}>{st.text}</Pill>
                          <span>{relativeTime(t.created_at)}</span>
                          <span className="rounded-full border border-line px-2 py-0.5">{routeMeta(t.execution_mode || t.environment).label}</span>
                          {(t.apps || []).slice(0, 2).map((a) => <span key={a} className="hidden truncate sm:inline">{a}</span>)}
                          {t.sites.slice(0, 2).map((s) => <span key={s} className="hidden truncate sm:inline">{s}</span>)}
                        </div>
                      </button>
                      {canResume(t, liveIds) && (
                        <IconButton label={`Continue: ${t.instruction.slice(0, 60)}`} onClick={() => resume(t)} className="text-ember"><Play size={18} /></IconButton>
                      )}
                    </li>
                  );
                })}
              </ul>
            </section>
          ))}
        </>
      )}

      <TaskDetail taskId={openId} liveIds={liveIds} onClose={() => setOpenId(null)} onResume={resume} onDelete={remove} />
    </div>
  );
}
