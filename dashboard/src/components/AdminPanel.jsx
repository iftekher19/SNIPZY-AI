import React, { useCallback, useEffect, useRef, useState } from 'react';
import {
  AlertCircle, Ban, CheckCircle2, Clock3, Copy, HardDrive, Loader2, RefreshCw,
  Trash2,
} from 'lucide-react';
import { apiJson } from '../lib/api';

// The operations view: every job this install knows about, where its downloaded
// source lives, how long it has left, and the two controls an operator needs
// (cancel a queued job, delete a finished one). Backed by /api/admin/jobs.

const STATUS = {
  queued: { label: 'Queued', className: 'badge-brass' },
  processing: { label: 'Rendering', className: 'badge-brass' },
  completed: { label: 'Done', className: 'badge-ok' },
  failed: { label: 'Failed', className: 'badge-danger' },
  cancelled: { label: 'Cancelled', className: 'badge-warn' },
  unknown: { label: 'Unknown', className: 'badge-brass' },
};

const fmtSeconds = (seconds) => {
  const value = Math.max(0, Math.round(Number(seconds) || 0));
  if (value < 60) return `${value}s`;
  if (value < 3600) return `${Math.floor(value / 60)}m ${String(value % 60).padStart(2, '0')}s`;
  return `${Math.floor(value / 3600)}h ${String(Math.floor((value % 3600) / 60)).padStart(2, '0')}m`;
};

const fmtBytes = (bytes) => {
  const value = Number(bytes);
  if (!Number.isFinite(value) || value <= 0) return '—';
  if (value >= 1e9) return `${(value / 1e9).toFixed(2)} GB`;
  if (value >= 1e6) return `${(value / 1e6).toFixed(1)} MB`;
  return `${Math.max(1, Math.round(value / 1e3))} KB`;
};

const fmtClock = (value) => {
  const date = value ? new Date(value) : null;
  return date && !Number.isNaN(date.getTime())
    ? date.toLocaleString(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })
    : '—';
};

function etaText(job) {
  if (job.status === 'queued') {
    const ready = job.eta_seconds == null ? '' : ` · ready ~${fmtSeconds(job.eta_seconds)}`;
    if (job.starts_in_seconds == null) return `waiting for a slot${ready}`;
    return `starts in ${job.eta_is_minimum ? '≥ ' : ''}${fmtSeconds(job.starts_in_seconds)}${ready}`;
  }
  if (job.status === 'processing') {
    return job.eta_seconds == null ? 'estimating…' : `~${fmtSeconds(job.eta_seconds)} left`;
  }
  if (job.status === 'completed') return job.elapsed_seconds ? `took ${fmtSeconds(job.elapsed_seconds)}` : 'done';
  if (job.elapsed_seconds) return `after ${fmtSeconds(job.elapsed_seconds)}`;
  return '—';
}

function Stat({ label, value, detail, icon: Icon, tone = 'text-brass' }) {
  return (
    <div className="card p-4">
      <div className="mb-2 flex items-center justify-between gap-3">
        <p className="text-xs text-muted">{label}</p>
        <Icon size={15} className={tone} />
      </div>
      <p className="font-display text-2xl leading-none text-ink">{value}</p>
      {detail && <p className="mt-1.5 text-[11px] text-muted">{detail}</p>}
    </div>
  );
}

function CopyPath({ value, hint }) {
  const [copied, setCopied] = useState(false);
  if (!value) return <span className="text-xs text-muted">not saved</span>;
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(value);
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch (_) { /* clipboard blocked: the path is still on screen */ }
  };
  return (
    <span className="flex min-w-0 items-center gap-1.5">
      <code className="truncate rounded bg-paper3 px-1.5 py-0.5 text-[11px] text-ink2" title={value}>{value}</code>
      <button type="button" onClick={copy} className="shrink-0 text-muted hover:text-brass" title="Copy path">
        {copied ? <CheckCircle2 size={13} className="text-ok" /> : <Copy size={13} />}
      </button>
      {hint && <span className="shrink-0 text-[11px] text-muted">{hint}</span>}
    </span>
  );
}

export default function AdminPanel() {
  const [data, setData] = useState(null);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [busy, setBusy] = useState(null);
  const [auto, setAuto] = useState(true);
  const alive = useRef(true);

  const load = useCallback(async () => {
    try {
      const payload = await apiJson('/api/admin/jobs');
      if (!alive.current) return;
      setData(payload);
      setError('');
    } catch (err) {
      if (alive.current) setError(err?.detail || err?.message || 'Could not load the job list.');
    }
  }, []);

  useEffect(() => {
    alive.current = true;
    load();
    const timer = setInterval(() => { if (auto) load(); }, 3000);
    return () => { alive.current = false; clearInterval(timer); };
  }, [auto, load]);

  const act = async (job, action) => {
    if (busy) return;
    if (action === 'delete' && !window.confirm(
      `Delete this job and its files?\n\nThe clips and the downloaded source in ${job.output_rel} are removed.`)) return;
    setBusy(job.job_id);
    setNotice('');
    setError('');
    try {
      if (action === 'cancel') {
        await apiJson(`/api/jobs/${encodeURIComponent(job.job_id)}/cancel`, { method: 'POST' });
        setNotice(`Job ${job.short_id} cancelled.`);
      } else {
        const result = await apiJson(`/api/admin/jobs/${encodeURIComponent(job.job_id)}`, { method: 'DELETE' });
        setNotice(`Job ${job.short_id} removed (${fmtBytes(result.freed_bytes)} freed).`);
      }
      await load();
    } catch (err) {
      setError(err?.detail || err?.message || 'The action failed.');
    } finally {
      setBusy(null);
    }
  };

  const jobs = data?.jobs || [];
  const summary = data?.summary || {};
  const storage = data?.storage || {};

  return (
    <div className="h-full overflow-y-auto custom-scrollbar">
      <div className="mx-auto max-w-7xl space-y-5 p-4 sm:p-6 lg:p-8">
        <header className="flex flex-col justify-between gap-4 sm:flex-row sm:items-end">
          <div>
            <p className="eyebrow mb-2">OPERATIONS</p>
            <h1 className="font-display text-3xl text-ink sm:text-4xl">Jobs &amp; queue</h1>
            <p className="mt-2 max-w-2xl text-sm text-muted">
              Every render this server knows about: what it is doing, where its video was saved, how long it has left,
              and the cancel / remove controls.
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <label className="flex items-center gap-2 text-xs text-muted">
              <input type="checkbox" checked={auto} onChange={(event) => setAuto(event.target.checked)} />
              auto-refresh
            </label>
            <button className="btn-quiet px-4 py-2" onClick={load} disabled={busy !== null}>
              <RefreshCw size={15} /> Refresh
            </button>
          </div>
        </header>

        {notice && <p role="status" className="text-sm text-ok">{notice}</p>}
        {error && <p role="alert" className="text-sm text-danger">{error}</p>}

        <div className="grid grid-cols-2 gap-3 xl:grid-cols-4">
          <Stat label="Rendering now" value={`${summary.slots_busy ?? 0} / ${summary.slots ?? 0}`} detail="Worker slots busy" icon={Loader2} />
          <Stat label="Queued" value={summary.queued ?? 0} detail="Waiting for a slot" icon={Clock3} />
          <Stat label="Finished" value={summary.completed ?? 0} detail="Clips ready on disk" icon={CheckCircle2} tone="text-ok" />
          <Stat label="Failed / cancelled" value={summary.failed ?? 0} detail="Kept until removed" icon={AlertCircle} tone="text-danger" />
        </div>

        <section className="card p-4 sm:p-5">
          <div className="mb-3 flex items-center gap-2">
            <HardDrive size={16} className="text-brass" />
            <h2 className="font-medium text-ink">Where the videos are saved</h2>
            <span className="ml-auto text-xs text-muted">{fmtBytes(storage.jobs_bytes)} in job folders</span>
          </div>
          <dl className="grid gap-2 text-xs sm:grid-cols-[9rem_minmax(0,1fr)] sm:items-center">
            <dt className="text-muted">Job folders</dt>
            <dd className="min-w-0"><CopyPath value={storage.output_dir} hint="clips + downloaded source" /></dd>
            <dt className="text-muted">Uploads</dt>
            <dd className="min-w-0"><CopyPath value={storage.uploads_dir} hint="files you sent to the server" /></dd>
            <dt className="text-muted">Download cache</dt>
            <dd className="min-w-0">
              {storage.source_cache_dir
                ? <CopyPath value={storage.source_cache_dir} hint="shared, ages out on its own" />
                : <span className="text-muted">off (SOURCE_CACHE_DIR unset)</span>}
            </dd>
          </dl>
          <p className="mt-3 text-[11px] leading-relaxed text-muted">
            These are the paths inside the app container. With the compose file, <code>./output</code> in the project
            folder is the same directory.
          </p>
        </section>

        {data === null ? (
          <div className="flex justify-center py-16"><Loader2 size={22} className="animate-spin text-brass" /></div>
        ) : jobs.length === 0 ? (
          <div className="rounded-input border border-dashed border-rule2 px-4 py-10 text-center">
            <Ban size={22} className="mx-auto mb-2 text-muted" />
            <p className="text-sm text-ink2">No jobs on this server</p>
            <p className="mt-1 text-xs text-muted">Create a clip and it appears here while it renders.</p>
          </div>
        ) : (
          <div className="overflow-hidden rounded-card border border-rule">
            <div className="hidden grid-cols-[minmax(0,1.35fr)_minmax(96px,0.7fr)_minmax(0,1.5fr)_minmax(120px,0.9fr)_auto] gap-4 border-b border-rule bg-paper2 px-4 py-3 text-[11px] uppercase tracking-wide text-muted lg:grid">
              <span>Job</span><span>State</span><span>Saved at</span><span>Time</span><span className="text-right">Actions</span>
            </div>
            <div className="divide-y divide-rule">
              {jobs.map((job) => {
                const status = STATUS[job.status] || STATUS.unknown;
                const active = job.status === 'queued' || job.status === 'processing';
                const clipLabel = job.clips_planned
                  ? `${job.clips_ready}/${job.clips_planned} clips`
                  : job.clips_ready ? `${job.clips_ready} clips` : 'no clips';
                return (
                  <article key={job.job_id} className="grid gap-3 bg-paper/40 px-4 py-4 lg:grid-cols-[minmax(0,1.35fr)_minmax(96px,0.7fr)_minmax(0,1.5fr)_minmax(120px,0.9fr)_auto] lg:items-center">
                    <div className="min-w-0">
                      <p className="truncate text-sm font-medium text-ink">{job.title || `Job ${job.short_id}`}</p>
                      <p className="mt-0.5 truncate font-mono text-[11px] text-muted" title={job.job_id}>{job.job_id}</p>
                      <p className="mt-0.5 text-[11px] text-muted">{fmtClock(job.created_at)}{job.stage ? ` · ${job.stage}` : ''}</p>
                    </div>
                    <div className="min-w-0">
                      <span className={status.className}>{status.label}</span>
                      <p className="mt-1 text-[11px] text-muted">{clipLabel}</p>
                    </div>
                    <div className="min-w-0 space-y-1">
                      {job.source?.rel
                        ? <CopyPath value={job.source.rel} hint={fmtBytes(job.source.bytes)} />
                        : <span className="text-xs text-muted">
                            {job.status === 'queued' ? 'downloads when the job starts' : 'source already cleared by retention'}
                          </span>}
                      {job.source?.cached_rel && job.source.cached_rel !== job.source.rel && (
                        <p className="truncate text-[11px] text-muted" title={job.source.cached_path}>
                          cache: {job.source.cached_rel}
                        </p>
                      )}
                      {job.output_bytes > 0 && (
                        <p className="truncate text-[11px] text-muted" title={job.output_dir}>
                          {job.output_rel} · {fmtBytes(job.output_bytes)}
                        </p>
                      )}
                    </div>
                    <div className="min-w-0">
                      <p className="text-xs text-ink2">{etaText(job)}</p>
                      <p className="mt-0.5 text-[11px] text-muted">
                        {job.finished_at ? `finished ${fmtClock(job.finished_at)}` : job.started_at ? `started ${fmtClock(job.started_at)}` : 'not started'}
                      </p>
                      {job.error && <p className="mt-0.5 truncate text-[11px] text-danger" title={job.error}>{job.error}</p>}
                    </div>
                    <div className="flex items-center gap-2 lg:justify-end">
                      <button
                        type="button"
                        className="btn-quiet px-3 py-1.5 text-xs"
                        onClick={() => act(job, 'cancel')}
                        disabled={!active || busy === job.job_id}
                        title={active ? 'Cancel this job' : 'Only queued or running jobs can be cancelled'}
                      >
                        {busy === job.job_id ? <Loader2 size={13} className="animate-spin" /> : <Ban size={13} />} Cancel
                      </button>
                      <button
                        type="button"
                        className="btn-danger px-3 py-1.5 text-xs"
                        onClick={() => act(job, 'delete')}
                        disabled={active || busy === job.job_id}
                        title={active ? 'Cancel it before removing' : 'Delete this job and its files'}
                      >
                        {busy === job.job_id ? <Loader2 size={13} className="animate-spin" /> : <Trash2 size={13} />} Remove
                      </button>
                    </div>
                  </article>
                );
              })}
            </div>
          </div>
        )}

        <p className="text-[11px] leading-relaxed text-muted">
          The estimate is measured, not invented: a queued job waits for a worker slot, and a rendering job is
          extrapolated from its own finished clips. Remove deletes the clips and this job's downloaded copy; the shared
          download cache stays for other jobs and expires by itself.
        </p>
      </div>
    </div>
  );
}
