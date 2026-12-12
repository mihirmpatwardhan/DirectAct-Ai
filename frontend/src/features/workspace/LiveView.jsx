import { useState } from 'react';
import { MonitorPlay } from 'lucide-react';
import { useApp } from '../../store/app.js';
import { relativeTime } from '../../lib/format.js';
import { cx } from '../../lib/format.js';

/** Latest real screenshots streamed by the agent while it works in Chrome or in a desktop application. */
export function LiveView({ className = '' }) {
  const frame = useApp((s) => s.viewport);
  const history = useApp((s) => s.viewportHistory);
  const [idx, setIdx] = useState(0);
  const shown = idx === 0 ? frame : history[idx];

  if (!frame) {
    return (
      <div className={cx('grid aspect-[16/10] place-items-center rounded-[16px] border border-dashed border-line bg-surface/60 p-6 text-center', className)}>
        <div>
          <MonitorPlay size={22} className="mx-auto text-faint" />
          <p className="mt-2 text-sm text-muted">The live view appears while a task works in Chrome or in an application on this PC.</p>
        </div>
      </div>
    );
  }
  return (
    <figure className={cx('overflow-hidden rounded-[16px] border border-line bg-surface', className)}>
      <img
        src={`data:image/${shown.format || 'jpeg'};base64,${shown.data}`}
        alt={`${shown.environment === 'desktop' ? 'Application window' : 'Browser view'}: ${shown.label}`}
        className="block aspect-[16/10] w-full bg-raised object-cover object-top"
        decoding="async"
      />
      <figcaption className="flex items-center gap-2 border-t border-line px-3 py-2 text-[12px]">
        <span className={cx('size-2 shrink-0 rounded-full', idx === 0 ? 'bg-signal' : 'bg-faint')} />
        <span className="shrink-0 rounded bg-raised px-1.5 text-[10.5px] font-semibold uppercase text-faint">{shown.environment === 'desktop' ? 'App' : 'Chrome'}</span>
        <span className="min-w-0 flex-1 truncate text-muted">{shown.label}</span>
        <span className="shrink-0 text-faint">{relativeTime(shown.timestamp)}</span>
      </figcaption>
      {history.length > 1 && (
        <div className="flex gap-1.5 overflow-x-auto px-3 pb-3 no-scrollbar" role="tablist" aria-label="Recent views">
          {history.map((f, i) => (
            <button key={f.timestamp + i} role="tab" aria-selected={i === idx} onClick={() => setIdx(i)} title={f.label}
              className={cx('h-9 w-14 shrink-0 overflow-hidden rounded-md border', i === idx ? 'border-ember' : 'border-line opacity-70 hover:opacity-100')}>
              <img src={`data:image/${f.format || 'jpeg'};base64,${f.data}`} alt="" className="size-full object-cover object-top" loading="lazy" />
            </button>
          ))}
        </div>
      )}
    </figure>
  );
}
