import { useCallback, useEffect, useMemo, useState } from 'react';
import { AppWindow, FolderOpen, OctagonX, RefreshCw, Trash2, Plus, ShieldCheck } from 'lucide-react';
import { Button } from '../../components/ui/Button.jsx';
import { confirmAction } from '../../components/ui/Confirm.jsx';
import { toast } from '../../components/ui/Toast.jsx';
import { desktopApi, errorMessage } from '../../lib/api.js';
import { sendEmergencyStop } from '../../lib/socket.js';
import { cx } from '../../lib/format.js';

const PERMS = [
  ['read', 'Read', 'Find, open and read files'],
  ['write', 'Write', 'Save and copy files into this folder'],
  ['delete', 'Delete', 'Move files to the Recycle Bin (always asks first)'],
  ['share', 'Share', 'Attach or upload files from this folder (sending still asks first)'],
];

const TAG_LABEL = {
  email: 'Email', text_editing: 'Text', documents: 'Documents', spreadsheets: 'Spreadsheets', pdf_viewer: 'PDF',
  browser: 'Browser', file_manager: 'Files', images: 'Images', calculator: 'Calculator', messaging: 'Messaging',
  practice: 'Practice (offline)',
};

/**
 * Settings → Desktop & files. Everything shown here comes from the backend: a permission is only
 * displayed as on when the server reports it, and desktop automation can only be switched on when
 * the platform adapter actually works on this computer.
 */
export function DesktopSettings({ Section, Toggle }) {
  const [status, setStatus] = useState(null);
  const [folders, setFolders] = useState([]);
  const [standard, setStandard] = useState([]);
  const [apps, setApps] = useState(null);
  const [granted, setGranted] = useState([]);
  const [path, setPath] = useState('');
  const [busy, setBusy] = useState(false);
  const [appsBusy, setAppsBusy] = useState(false);
  const [filter, setFilter] = useState('');

  const load = useCallback(async () => {
    try {
      const [s, f, g] = await Promise.all([desktopApi.status(), desktopApi.folders(), desktopApi.authorizedApps()]);
      setStatus(s); setFolders(f); setGranted(g);
      desktopApi.standardFolders().then(setStandard).catch(() => setStandard([]));
    } catch (e) { setStatus({ error: errorMessage(e) }); }
  }, []);
  useEffect(() => { load(); }, [load]);

  const loadApps = async (refresh = false) => {
    setAppsBusy(true);
    try { setApps(await desktopApi.apps(refresh)); } catch (e) { toast(errorMessage(e), 'bad'); } finally { setAppsBusy(false); }
  };

  const setEnabled = async (v) => {
    try { const p = await desktopApi.update({ enabled: v }); setStatus((s) => ({ ...s, ...p })); if (v && !apps) loadApps(); }
    catch (e) { toast(errorMessage(e), 'bad'); }
  };
  const setDocAi = async (v) => {
    try { const p = await desktopApi.update({ allow_document_ai: v }); setStatus((s) => ({ ...s, ...p })); }
    catch (e) { toast(errorMessage(e), 'bad'); }
  };
  const setStandardFolders = async (v) => {
    try {
      const p = await desktopApi.update({ standard_folders: v }); setStatus((s) => ({ ...s, ...p }));
      setStandard(await desktopApi.standardFolders());
    } catch (e) { toast(errorMessage(e), 'bad'); }
  };
  const addFolder = async (e) => {
    e.preventDefault();
    if (!path.trim()) return;
    setBusy(true);
    try {
      const f = await desktopApi.addFolder({ path: path.trim(), read: true });
      setFolders((list) => [...list.filter((x) => x.id !== f.id), f]);
      setPath('');
      toast(`Authorized ${f.label} (read only)`);
    } catch (err) { toast(errorMessage(err), 'bad'); } finally { setBusy(false); }
  };
  const setPerm = async (f, key, value) => {
    try { const u = await desktopApi.updateFolder(f.id, { [key]: value }); setFolders((list) => list.map((x) => (x.id === f.id ? u : x))); }
    catch (e) { toast(errorMessage(e), 'bad'); }
  };
  const removeFolder = async (f) => {
    const ok = await confirmAction({ title: `Stop using ${f.label}?`, confirmLabel: 'Remove access',
      body: 'Direct Act will no longer read or change files in this folder. The files themselves are not touched.' });
    if (!ok) return;
    try { await desktopApi.removeFolder(f.id); setFolders((list) => list.filter((x) => x.id !== f.id)); }
    catch (e) { toast(errorMessage(e), 'bad'); }
  };
  const revoke = async (a) => {
    try { await desktopApi.revokeApp(a.app_id); setGranted((g) => g.filter((x) => x.app_id !== a.app_id)); }
    catch (e) { toast(errorMessage(e), 'bad'); }
  };
  const emergencyStop = async () => {
    sendEmergencyStop();
    try { const r = await desktopApi.emergencyStop(); toast(r.stopped.length ? `Stopped ${r.stopped.length} task(s)` : 'No task was running'); load(); }
    catch (e) { toast(errorMessage(e), 'bad'); }
  };

  const shownApps = useMemo(() => {
    const list = (apps?.apps ?? []).filter((a) => !a.capabilities.includes('restricted'));
    const q = filter.trim().toLowerCase();
    return (q ? list.filter((a) => a.name.toLowerCase().includes(q)) : list.filter((a) => a.capabilities.some((c) => TAG_LABEL[c]) || a.running)).slice(0, 60);
  }, [apps, filter]);

  const available = !!status?.available;
  const enabled = !!status?.enabled;
  const row = 'flex items-center gap-4 border-t border-line pt-4 mt-4 first:mt-0 first:border-0 first:pt-0';

  return (
    <Section icon={AppWindow} title="Desktop & files"
      desc="Let Direct Act operate applications on this PC through Windows accessibility and work with files in folders you choose. It never reads passwords, browser profiles or credential stores, and always asks before sending, deleting, purchasing or sharing.">
      <div id="desktop" className={row}>
        <div className="min-w-0 flex-1">
          <label htmlFor="desktop-on" className="font-medium">Desktop automation</label>
          <p className="text-[13px] text-muted">
            {status == null ? 'Checking this computer…'
              : status.error ? status.error
              : available ? `${status.detail}` : `Not available here: ${status.detail}`}
          </p>
        </div>
        <Toggle id="desktop-on" label="Desktop automation" checked={enabled && available}
          onChange={(v) => (available ? setEnabled(v) : toast('Desktop automation is not available on this computer.', 'bad'))} />
      </div>

      <div className={row}>
        <div className="min-w-0 flex-1">
          <label htmlFor="doc-ai" className="font-medium">Send document text to the AI model when needed</label>
          <p className="text-[13px] text-muted">For summaries of local files. When off, Direct Act asks each time before any file content leaves this PC.</p>
        </div>
        <Toggle id="doc-ai" label="Document AI consent" checked={!!status?.allow_document_ai} onChange={setDocAi} />
      </div>

      <div className={row}>
        <div className="min-w-0 flex-1">
          <label htmlFor="std-folders" className="font-medium">Use my standard folders</label>
          <p className="text-[13px] text-muted">
            Desktop, Documents, Downloads, Pictures, Music and Videos, as Windows reports them (OneDrive folders included): Direct Act can find, open, create and copy files there. Deleting still needs a per-folder permission.
            {standard.length > 0 && <> Found: {standard.map((f) => f.label).join(', ')}.</>}
          </p>
        </div>
        <Toggle id="std-folders" label="Standard folders" checked={status?.standard_folders !== false} onChange={setStandardFolders} />
      </div>

      <div className="mt-4 rounded-ctl bg-raised px-3.5 py-3 text-[13px] text-muted">
        <ShieldCheck size={14} className="mr-1.5 inline text-signal" />
        Screen-coordinate clicking is <strong className="font-semibold">not used</strong>: Direct Act only operates controls an application exposes to accessibility, and asks you to do a step yourself when it can’t.
        {status?.supported_platforms && <> Supported: Windows (UI Automation). macOS and Linux: not implemented yet.</>}
      </div>

      {/* Folders */}
      <div className="mt-5 border-t border-line pt-4">
        <h3 className="flex items-center gap-2 font-medium"><FolderOpen size={16} className="text-ember" /> Authorized folders</h3>
        <p className="mt-1 text-[13px] text-muted">Only these folders are searched. Whole drives, your entire user folder, system folders and secret stores can’t be added.</p>
        {folders.length === 0 && <p className="mt-3 text-[13px] text-faint">No folders yet.</p>}
        <ul className="mt-3 space-y-2">
          {folders.map((f) => (
            <li key={f.id} className="rounded-ctl border border-line px-3.5 py-3">
              <div className="flex items-center gap-2">
                <div className="min-w-0 flex-1">
                  <p className="truncate font-medium">{f.label}</p>
                  <p className="truncate text-[12px] text-faint" title={f.path}>{f.path}{f.exists ? '' : ' — folder not found'}</p>
                </div>
                <button onClick={() => removeFolder(f)} aria-label={`Remove ${f.label}`} className="grid size-9 place-items-center rounded-full text-muted hover:bg-danger-soft hover:text-danger"><Trash2 size={15} /></button>
              </div>
              <div className="mt-2 flex flex-wrap gap-1.5" role="group" aria-label={`Permissions for ${f.label}`}>
                {PERMS.map(([k, label, hint]) => (
                  <button key={k} title={hint} aria-pressed={!!f[k]} onClick={() => setPerm(f, k, !f[k])}
                    className={cx('h-8 rounded-full border px-3 text-[12.5px]', f[k] ? 'border-ember bg-ember-soft text-ember' : 'border-line text-muted hover:text-text')}>
                    {label}
                  </button>
                ))}
              </div>
            </li>
          ))}
        </ul>
        <form onSubmit={addFolder} className="mt-3 flex gap-2">
          <label htmlFor="folder-path" className="sr-only">Folder path</label>
          <input id="folder-path" value={path} onChange={(e) => setPath(e.target.value)} placeholder="Folder path, e.g. C:\Users\you\Documents"
            className="h-11 min-w-0 flex-1 rounded-ctl border border-line bg-bg px-3 text-sm outline-none focus:border-ember" />
          <Button type="submit" loading={busy} disabled={!path.trim()}><Plus size={16} /> Add</Button>
        </form>
      </div>

      {/* Applications */}
      <div className="mt-5 border-t border-line pt-4">
        <div className="flex items-center gap-2">
          <h3 className="flex flex-1 items-center gap-2 font-medium"><AppWindow size={16} className="text-ember" /> Applications</h3>
          <Button variant="ghost" onClick={() => loadApps(!!apps)} loading={appsBusy} disabled={!available}>
            <RefreshCw size={15} /> {apps ? 'Rescan' : 'Discover apps'}
          </Button>
        </div>
        <p className="mt-1 text-[13px] text-muted">Found on this PC at run time (Start menu, file associations, open windows). Shells, terminals and admin tools are never used.</p>
        {granted.length > 0 && (
          <div className="mt-3">
            <p className="text-[12px] font-semibold uppercase tracking-[0.06em] text-faint">Always allowed</p>
            <ul className="mt-1.5 flex flex-wrap gap-1.5">
              {granted.map((a) => (
                <li key={a.app_id} className="flex items-center gap-1 rounded-full border border-line py-1 pl-3 pr-1 text-[12.5px]">
                  {a.name}
                  <button onClick={() => revoke(a)} aria-label={`Revoke ${a.name}`} className="grid size-6 place-items-center rounded-full text-faint hover:text-danger">×</button>
                </li>
              ))}
            </ul>
          </div>
        )}
        {apps && (
          <>
            <input value={filter} onChange={(e) => setFilter(e.target.value)} placeholder="Filter applications" aria-label="Filter applications"
              className="mt-3 h-10 w-full rounded-ctl border border-line bg-bg px-3 text-sm outline-none focus:border-ember" />
            <ul className="mt-2 max-h-72 space-y-1 overflow-y-auto pr-1">
              {shownApps.map((a) => (
                <li key={a.app_id} className="flex items-center gap-2 rounded-ctl px-2 py-1.5 text-[13px] hover:bg-raised">
                  <span className={cx('size-1.5 shrink-0 rounded-full', a.running ? 'bg-signal' : 'bg-line-strong')} title={a.running ? 'Running' : 'Not running'} />
                  <span className="min-w-0 flex-1 truncate">{a.name}</span>
                  <span className="hidden shrink-0 gap-1 sm:flex">
                    {a.capabilities.filter((c) => TAG_LABEL[c]).slice(0, 3).map((c) => (
                      <span key={c} className="rounded bg-raised px-1.5 text-[11px] text-muted">{TAG_LABEL[c]}</span>
                    ))}
                  </span>
                  {a.authorized && <span className="shrink-0 text-[11px] text-signal">allowed</span>}
                </li>
              ))}
            </ul>
            <p className="mt-1 text-[12px] text-faint">{apps.apps?.length ?? 0} applications discovered. Others are asked about the first time a task needs them.</p>
          </>
        )}
      </div>

      {/* Active tasks + emergency stop */}
      <div className="mt-5 flex flex-wrap items-center gap-3 border-t border-line pt-4">
        <div className="min-w-0 flex-1">
          <p className="font-medium">Running desktop tasks: {status?.active_tasks?.length ?? 0}</p>
          <p className="text-[13px] text-muted">Emergency stop cancels every running task immediately and refuses further actions. Applications and drafts are left as they are.</p>
        </div>
        <Button variant="danger" onClick={emergencyStop}><OctagonX size={16} /> Emergency stop</Button>
      </div>
    </Section>
  );
}
