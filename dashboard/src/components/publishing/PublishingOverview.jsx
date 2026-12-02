import { createElement, useMemo } from 'react';
import {
  AlertCircle, ArrowRight, CalendarClock, CheckCircle2, Clock3, Film,
  ListChecks, Loader2, ShieldAlert, XCircle,
} from 'lucide-react';
import StatusBadge from './StatusBadge';
import { destination } from './platforms';
import { formatDateTime, relativeTime } from './format';

function StatCard({ label, value, detail, icon: Icon, tone = 'text-brass' }) {
  return (
    <div className="card min-w-0 p-4">
      <div className="mb-3 flex items-center justify-between gap-2">
        <p className="truncate text-xs text-muted">{label}</p>
        <span className={`flex h-8 w-8 shrink-0 items-center justify-center rounded-input bg-paper3 ${tone}`}>
          {createElement(Icon, { size: 15 })}
        </span>
      </div>
      <p className="font-display text-3xl leading-none text-ink">{value}</p>
      <p className="mt-2 text-[11px] leading-snug text-muted">{detail}</p>
    </div>
  );
}

function EmptyPanel({ icon: Icon = Film, title, detail, action }) {
  return (
    <div className="rounded-input border border-dashed border-rule2 px-4 py-8 text-center">
      {createElement(Icon, { size: 22, className: 'mx-auto mb-2 text-muted' })}
      <p className="text-sm text-ink2">{title}</p>
      {detail && <p className="mx-auto mt-1 max-w-md text-xs leading-relaxed text-muted">{detail}</p>}
      {action && <div className="mt-4">{action}</div>}
    </div>
  );
}

export default function PublishingOverview({
  jobs, loading, error, authRequired, onOpenJob, onCompose, onOpenQueue,
}) {
  const rows = useMemo(
    () => jobs.flatMap((job) => (job.targets || []).map((target) => ({ job, target }))),
    [jobs],
  );

  const counts = useMemo(() => {
    const now = Date.now();
    const scheduled = [];
    let published = 0;
    let queued = 0;
    let failed = 0;
    let uncertain = 0;
    for (const row of rows) {
      const status = row.target.status;
      if (status === 'PUBLISHED') { published += 1; continue; }
      if (status === 'FAILED') { failed += 1; continue; }
      if (status === 'UNCERTAIN') { uncertain += 1; continue; }
      if (status === 'CANCELLED') continue;
      // PENDING with a future slot is scheduled, anything else is in the queue.
      if (status === 'PENDING' && row.target.next_attempt_at
          && new Date(row.target.next_attempt_at).getTime() > now) {
        scheduled.push(row);
      } else {
        queued += 1;
      }
    }
    scheduled.sort((a, b) => new Date(a.target.next_attempt_at) - new Date(b.target.next_attempt_at));
    return { published, queued, failed, uncertain, scheduled };
  }, [rows]);

  const attention = useMemo(
    () => rows
      .filter((row) => row.target.status === 'UNCERTAIN' || row.target.status === 'FAILED')
      .sort((a, b) => (a.target.status === 'UNCERTAIN' ? -1 : 1) - (b.target.status === 'UNCERTAIN' ? -1 : 1))
      .slice(0, 5),
    [rows],
  );

  if (authRequired) {
    return (
      <EmptyPanel
        icon={AlertCircle}
        title="Sign in to see publishing"
        detail="Publishing jobs belong to your account. Sign in and this page will load them."
      />
    );
  }

  if (loading && !jobs.length) {
    return (
      <div className="flex justify-center py-20" role="status" aria-live="polite">
        <Loader2 size={22} className="animate-spin text-brass" />
      </div>
    );
  }

  if (error && !jobs.length) {
    return <EmptyPanel icon={AlertCircle} title="Publishing is unavailable" detail={error} />;
  }

  if (!rows.length) {
    return (
      <EmptyPanel
        icon={Film}
        title="Nothing published yet"
        detail="Pick an approved clip, choose where it should go, and it will be queued here — durable across restarts, retried per destination."
        action={<button className="btn-primary px-4 py-2" onClick={onCompose}>Publish a clip</button>}
      />
    );
  }

  return (
    <div className="space-y-5">
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-5">
        <StatCard label="Published" value={counts.published} detail="Destinations live on a platform" icon={CheckCircle2} tone="text-ok" />
        <StatCard label="Scheduled" value={counts.scheduled.length} detail="Waiting for their publish time" icon={CalendarClock} />
        <StatCard label="In queue" value={counts.queued} detail="Due now or publishing" icon={Clock3} />
        <StatCard label="Failed" value={counts.failed} detail="Retry from the job details" icon={XCircle} tone="text-danger" />
        <StatCard label="Uncertain" value={counts.uncertain} detail="Check the platform before retrying" icon={ShieldAlert} tone="text-warn" />
      </div>

      <div className="grid gap-5 xl:grid-cols-2">
        <section className="card min-w-0 p-4 sm:p-5">
          <div className="mb-4 flex items-center justify-between gap-3">
            <h2 className="flex min-w-0 items-center gap-2 font-medium text-ink">
              <AlertCircle size={16} className="shrink-0 text-warn" />
              <span className="truncate">Needs attention</span>
            </h2>
            <button className="text-xs text-brass hover:text-ink" onClick={onOpenQueue}>
              Queue <ArrowRight size={13} className="ml-1 inline" />
            </button>
          </div>
          {attention.length ? (
            <div className="divide-y divide-rule">
              {attention.map(({ job, target }) => {
                const meta = destination(target.platform);
                return (
                  <button
                    key={target.id}
                    onClick={() => onOpenJob(job.id)}
                    className="flex w-full items-start gap-3 py-3 text-left"
                  >
                    <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-input bg-paper3 text-ink2">
                      <meta.Icon size={15} />
                    </span>
                    <span className="min-w-0 flex-1">
                      <span className="block truncate text-sm text-ink">{job.title || 'Untitled clip'}</span>
                      <span className="mt-0.5 block truncate text-xs text-muted">
                        {meta.label} · {target.error_message || target.error_class || 'No detail'}
                      </span>
                    </span>
                    <StatusBadge status={target.status} />
                  </button>
                );
              })}
            </div>
          ) : (
            <p className="rounded-input border border-dashed border-rule2 px-4 py-6 text-center text-xs text-muted">
              Every destination is either published or still queued.
            </p>
          )}
        </section>

        <section className="card min-w-0 p-4 sm:p-5">
          <div className="mb-4 flex items-center justify-between gap-3">
            <h2 className="flex min-w-0 items-center gap-2 font-medium text-ink">
              <ListChecks size={16} className="shrink-0 text-brass" />
              <span className="truncate">Next up</span>
            </h2>
            <button className="text-xs text-brass hover:text-ink" onClick={onCompose}>
              New publish <ArrowRight size={13} className="ml-1 inline" />
            </button>
          </div>
          {counts.scheduled.length ? (
            <div className="divide-y divide-rule">
              {counts.scheduled.slice(0, 5).map(({ job, target }) => {
                const meta = destination(target.platform);
                return (
                  <button
                    key={target.id}
                    onClick={() => onOpenJob(job.id)}
                    className="flex w-full items-center gap-3 py-3 text-left"
                  >
                    <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-input bg-paper3 text-ink2">
                      <meta.Icon size={15} />
                    </span>
                    <span className="min-w-0 flex-1">
                      <span className="block truncate text-sm text-ink">{job.title || 'Untitled clip'}</span>
                      <span className="mt-0.5 block truncate text-xs text-muted">
                        {meta.label} · {formatDateTime(target.next_attempt_at)} · {relativeTime(target.next_attempt_at)}
                      </span>
                    </span>
                    <StatusBadge status={target.status} />
                  </button>
                );
              })}
            </div>
          ) : (
            <p className="rounded-input border border-dashed border-rule2 px-4 py-6 text-center text-xs text-muted">
              Nothing scheduled. A publish without a date goes out as soon as the publisher picks it up.
            </p>
          )}
        </section>
      </div>
    </div>
  );
}
