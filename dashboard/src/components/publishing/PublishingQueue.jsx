import { useMemo, useState } from 'react';
import { AlertCircle, ArrowRight, Film, Link2, Loader2, RefreshCw, Search } from 'lucide-react';
import StatusBadge from './StatusBadge';
import { destination, destinationLabel } from './platforms';
import { formatDateTime } from './format';

const GROUPS = [
  { value: 'all', label: 'All' },
  { value: 'queue', label: 'Queue' },
  { value: 'scheduled', label: 'Scheduled' },
  { value: 'published', label: 'Published' },
  { value: 'failed', label: 'Failed' },
  { value: 'uncertain', label: 'Uncertain' },
];

const inGroup = (row, group) => {
  const status = row.target.status;
  if (group === 'all') return true;
  if (group === 'published') return status === 'PUBLISHED';
  if (group === 'failed') return status === 'FAILED';
  if (group === 'uncertain') return status === 'UNCERTAIN';
  if (group === 'scheduled') {
    return status === 'PENDING' && row.target.next_attempt_at
      && new Date(row.target.next_attempt_at).getTime() > Date.now();
  }
  // queue: everything the publisher still owes us
  return ['PENDING', 'RETRY_WAIT', 'PROCESSING'].includes(status)
    && !(status === 'PENDING' && row.target.next_attempt_at
      && new Date(row.target.next_attempt_at).getTime() > Date.now());
};

function Meta({ label, children, className = '' }) {
  return (
    <div className={`min-w-0 ${className}`}>
      <p className="mb-0.5 text-[10px] uppercase tracking-wide text-muted sm:hidden">{label}</p>
      {children}
    </div>
  );
}

export default function PublishingQueue({
  jobs, loading, error, onOpenJob, onCompose, destinations, onReload,
}) {
  const [group, setGroup] = useState('all');
  const [platform, setPlatform] = useState('all');
  const [search, setSearch] = useState('');

  const rows = useMemo(
    () => jobs.flatMap((job) => (job.targets || []).map((target) => ({ job, target }))),
    [jobs],
  );

  const visible = useMemo(() => {
    const needle = search.trim().toLowerCase();
    return rows
      .filter((row) => inGroup(row, group))
      .filter((row) => platform === 'all' || row.target.platform === platform)
      .filter((row) => {
        if (!needle) return true;
        const caption = row.target.description || row.job.description || '';
        return `${row.job.title || ''} ${caption} ${row.target.platform}`.toLowerCase().includes(needle);
      })
      .sort((a, b) => new Date(b.job.updated_at || b.job.created_at)
        - new Date(a.job.updated_at || a.job.created_at));
  }, [group, platform, rows, search]);

  const platformsPresent = useMemo(
    () => [...new Set(rows.map((row) => row.target.platform))],
    [rows],
  );

  if (error && !rows.length) {
    return (
      <div className="rounded-input border border-dashed border-rule2 px-4 py-10 text-center">
        <AlertCircle size={22} className="mx-auto mb-2 text-danger" />
        <p className="text-sm text-ink2">Could not load the queue</p>
        <p className="mt-1 text-xs text-muted">{error}</p>
        {onReload && (
          <button className="btn-quiet mt-4 px-3 py-2 text-xs" onClick={() => onReload()}>
            <RefreshCw size={13} /> Try again
          </button>
        )}
      </div>
    );
  }

  if (loading && !rows.length) {
    return <div className="flex justify-center py-20"><Loader2 size={22} className="animate-spin text-brass" /></div>;
  }

  if (!rows.length) {
    return (
      <div className="rounded-input border border-dashed border-rule2 px-4 py-10 text-center">
        <Film size={22} className="mx-auto mb-2 text-muted" />
        <p className="text-sm text-ink2">The queue is empty</p>
        <p className="mx-auto mt-1 max-w-md text-xs text-muted">
          Every destination of every publish job is listed here, one row each, with its own status and attempts.
        </p>
        <button className="btn-primary mt-4 px-4 py-2" onClick={onCompose}>Publish a clip</button>
      </div>
    );
  }

  return (
    <div className="space-y-4">
      <div className="flex flex-col gap-3 lg:flex-row lg:items-center lg:justify-between">
        <div className="flex flex-wrap gap-1.5" role="group" aria-label="Filter by status">
          {GROUPS.map((item) => (
            <button
              key={item.value}
              onClick={() => setGroup(item.value)}
              aria-pressed={group === item.value}
              className={group === item.value
                ? 'btn-primary px-3 py-1.5 text-xs'
                : 'btn-quiet px-3 py-1.5 text-xs'}
            >
              {item.label}
            </button>
          ))}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <label className="relative min-w-0 flex-1 sm:flex-none">
            <Search size={13} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-muted" />
            <input
              className="input-field py-2 pl-8 text-xs sm:w-56"
              placeholder="Search clip or caption"
              value={search}
              onChange={(event) => setSearch(event.target.value)}
              aria-label="Search the queue"
            />
          </label>
          <select
            className="input-field w-auto py-2 text-xs"
            value={platform}
            onChange={(event) => setPlatform(event.target.value)}
            aria-label="Filter by destination"
          >
            <option value="all">All destinations</option>
            {platformsPresent.map((value) => (
              <option key={value} value={value}>{destinationLabel(value)}</option>
            ))}
          </select>
        </div>
      </div>

      <p className="readout">
        {visible.length} destination{visible.length === 1 ? '' : 's'}
        {visible.length !== rows.length ? ` of ${rows.length}` : ''}
        {destinations.length ? ` · ${destinations.length} supported` : ''}
      </p>

      <div className="overflow-hidden rounded-card border border-rule">
        <div className="hidden grid-cols-[minmax(0,1.5fr)_minmax(90px,0.65fr)_minmax(0,1.1fr)_minmax(120px,0.75fr)_minmax(152px,0.8fr)_62px_minmax(0,1fr)_auto] gap-3 border-b border-rule bg-paper2 px-4 py-3 text-[10.5px] uppercase tracking-wide text-muted lg:grid">
          <span>Clip</span><span>Platform</span><span>Caption</span><span>Scheduled</span>
          <span>Status</span><span>Attempts</span><span>Result</span><span />
        </div>
        <div className="divide-y divide-rule">
          {visible.map(({ job, target }) => {
            const meta = destination(target.platform);
            const caption = target.description || job.description || job.title || '';
            const when = job.scheduled_at || target.next_attempt_at || job.created_at;
            return (
              <article
                key={target.id}
                className="grid gap-2 bg-paper/40 px-4 py-3 lg:grid-cols-[minmax(0,1.5fr)_minmax(90px,0.65fr)_minmax(0,1.1fr)_minmax(120px,0.75fr)_minmax(152px,0.8fr)_62px_minmax(0,1fr)_auto] lg:items-center lg:gap-3"
              >
                <Meta label="Clip">
                  <div className="flex min-w-0 items-center gap-2">
                    <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-input bg-paper3 text-brass">
                      <meta.Icon size={15} />
                    </span>
                    <div className="min-w-0">
                      <p className="truncate text-sm text-ink">{job.title || 'Untitled clip'}</p>
                      <p className="readout truncate">clip {Number(job.clip_index) + 1} · {String(job.id).slice(0, 8)}</p>
                    </div>
                  </div>
                </Meta>

                <Meta label="Platform">
                  <p className="text-xs text-ink2">{meta.label}</p>
                </Meta>

                <Meta label="Caption">
                  <p className="line-clamp-2 text-xs text-ink2" title={caption}>{caption || '—'}</p>
                </Meta>

                <Meta label="Scheduled">
                  <p className="text-xs text-ink2">{formatDateTime(when)}</p>
                </Meta>

                <Meta label="Status">
                  <StatusBadge status={target.status} />
                </Meta>

                <Meta label="Attempts">
                  <p className="readout">{Number(target.attempts) || 0}/{Number(target.max_attempts) || 0}</p>
                </Meta>

                <Meta label="Result">
                  {target.status === 'PUBLISHED' && target.published_url ? (
                    <a
                      href={target.published_url}
                      target="_blank"
                      rel="noreferrer"
                      className="inline-flex items-center gap-1 truncate text-xs text-brass hover:text-ink"
                    >
                      <Link2 size={12} className="shrink-0" /> Open post
                    </a>
                  ) : target.error_message ? (
                    <p className="line-clamp-2 text-xs text-warn" title={target.error_message}>
                      {target.error_message}
                    </p>
                  ) : (
                    <p className="text-xs text-muted">—</p>
                  )}
                </Meta>

                <div className="flex justify-end">
                  <button className="btn-quiet px-2.5 py-1.5 text-xs" onClick={() => onOpenJob(job.id)}>
                    Details <ArrowRight size={12} />
                  </button>
                </div>
              </article>
            );
          })}
        </div>
      </div>

      {!visible.length && (
        <p className="rounded-input border border-dashed border-rule2 px-4 py-8 text-center text-xs text-muted">
          No destination matches these filters.
        </p>
      )}
    </div>
  );
}
