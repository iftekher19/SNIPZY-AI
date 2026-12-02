import { useState } from 'react';
import {
  BarChart3, CalendarDays, LayoutList, ListChecks, Loader2, Plus, RefreshCw,
  Send, ShieldAlert,
} from 'lucide-react';
import SegmentedControl from '../ui/SegmentedControl';
import { formatDateTime } from './format';
import usePublishing from './usePublishing';
import PublishingOverview from './PublishingOverview';
import PublishingComposer from './PublishingComposer';
import PublishingCalendar from './PublishingCalendar';
import PublishingQueue from './PublishingQueue';
import JobDetailsModal from './JobDetailsModal';

const TABS = [
  { value: 'overview', label: 'overview', icon: <BarChart3 size={15} /> },
  { value: 'compose', label: 'new publish', icon: <Plus size={15} /> },
  { value: 'calendar', label: 'calendar', icon: <CalendarDays size={15} /> },
  { value: 'queue', label: 'queue', icon: <ListChecks size={15} /> },
];

/**
 * The publishing feature, mounted as one tab of the app shell.
 *
 * It owns the job list (one poll for every sub-view), the job detail modal and
 * the notices; each sub-view is a pure render over the same data, so the
 * overview, calendar and queue can never disagree about a destination.
 */
export default function PublishingDashboard({
  libraryAvailable = false, onNeedSignIn, sessionJobId, sessionResults, onNavigate,
}) {
  const [tab, setTab] = useState('overview');
  const [openJobId, setOpenJobId] = useState(null);
  const [notice, setNotice] = useState('');
  const pub = usePublishing();

  const handleQueued = (job) => {
    pub.reload();
    if (!job) return;
    const count = (job.targets || []).length;
    const destinations = `${count} destination${count === 1 ? '' : 's'}`;
    const held = job.scheduled_at && new Date(job.scheduled_at).getTime() > Date.now();
    // A future date is a held job, not a queued one — say which it is.
    setNotice(held
      ? `Held for ${formatDateTime(job.scheduled_at)} · ${destinations}. Nothing is sent before then.`
      : `Queued “${job.title || `clip ${Number(job.clip_index) + 1}`}” for ${destinations}.`);
    setTab('queue');
  };

  const openQueue = () => setTab('queue');

  return (
    <div className="h-full overflow-y-auto custom-scrollbar">
      <div className="mx-auto max-w-7xl space-y-6 p-4 sm:p-6 lg:p-8">
        <header className="flex flex-col justify-between gap-4 sm:flex-row sm:items-end">
          <div>
            <p className="eyebrow mb-2">PUBLISHING</p>
            <h1 className="font-display text-3xl text-ink sm:text-4xl">Publishing</h1>
            <p className="mt-2 max-w-2xl text-sm text-muted">
              Durable publish jobs, one destination at a time: queued, scheduled, published, failed or needing a
              check. Retries are explicit — an upload whose outcome is unknown is never retried automatically.
            </p>
          </div>
          <div className="flex flex-wrap gap-2">
            <button className="btn-quiet px-3 py-2.5" onClick={() => pub.reload()} aria-label="Refresh publishing jobs">
              <RefreshCw size={16} className={pub.status === 'refreshing' ? 'animate-spin' : undefined} />
            </button>
            <button className="btn-primary px-4 py-2.5" onClick={() => setTab('compose')}>
              <Plus size={15} /> New publish
            </button>
          </div>
        </header>

        <div className="max-w-2xl">
          <SegmentedControl options={TABS} value={tab} onChange={setTab} columns={4} size="sm" />
        </div>

        {notice && (
          <div role="status" className="flex flex-wrap items-center justify-between gap-3 rounded-input border border-ok/30 bg-ok/10 p-3 text-xs text-ok">
            <span>{notice}</span>
            <button className="text-ok/80 underline hover:text-ok" onClick={() => setNotice('')}>dismiss</button>
          </div>
        )}

        {pub.authRequired ? (
          <div className="rounded-input border border-dashed border-rule2 px-4 py-12 text-center">
            <ShieldAlert size={22} className="mx-auto mb-2 text-warn" />
            <p className="text-sm text-ink2">Sign in to see your publishing jobs</p>
            <p className="mx-auto mt-1 max-w-md text-xs text-muted">
              Publishing state belongs to your account. Everything here loads as soon as you sign in.
            </p>
            {onNeedSignIn && (
              <button className="btn-primary mt-4 px-4 py-2" onClick={onNeedSignIn}>Sign in</button>
            )}
          </div>
        ) : pub.status === 'loading' && !pub.jobs.length ? (
          <div className="flex justify-center py-20" role="status" aria-live="polite">
            <Loader2 size={22} className="animate-spin text-brass" />
          </div>
        ) : (
          <>
            {pub.error && pub.jobs.length > 0 && (
              <p role="alert" className="rounded-input border border-danger/30 bg-danger/10 p-3 text-xs text-danger">
                {pub.error} Showing the last data loaded.
              </p>
            )}

            {tab === 'overview' && (
              <PublishingOverview
                jobs={pub.jobs}
                loading={pub.loading}
                error={pub.error}
                authRequired={pub.authRequired}
                onOpenJob={setOpenJobId}
                onCompose={() => setTab('compose')}
                onOpenQueue={openQueue}
              />
            )}

            {tab === 'compose' && (
              <PublishingComposer
                destinations={pub.destinations}
                youtubeAccounts={pub.youtubeAccounts}
                youtubeConfig={pub.youtubeConfig}
                onNeedAccounts={onNavigate ? () => onNavigate('connected-accounts') : null}
                libraryAvailable={libraryAvailable}
                onNeedSignIn={onNeedSignIn}
                onQueued={handleQueued}
                sessionJobId={sessionJobId}
                sessionResults={sessionResults}
              />
            )}

            {tab === 'calendar' && (
              <PublishingCalendar
                jobs={pub.jobs}
                onOpenJob={setOpenJobId}
                onCompose={() => setTab('compose')}
              />
            )}

            {tab === 'queue' && (
              <PublishingQueue
                jobs={pub.jobs}
                loading={pub.loading}
                error={pub.error}
                onOpenJob={setOpenJobId}
                onCompose={() => setTab('compose')}
                destinations={pub.destinations}
                onReload={() => pub.reload()}
              />
            )}
          </>
        )}

        <div className="flex flex-wrap items-center justify-between gap-3 border-t border-rule pt-4 text-[11px] text-muted">
          <span className="flex items-center gap-1.5">
            <Send size={12} /> Published through the configured publishing adapter. Connections are managed in
            Connected Accounts.
          </span>
          {onNavigate && (
            <button className="inline-flex items-center gap-1.5 text-brass hover:text-ink" onClick={() => onNavigate('publishing-queue')}>
              <LayoutList size={12} /> Upload-Post schedule
            </button>
          )}
        </div>
      </div>

      <JobDetailsModal
        jobId={openJobId}
        onClose={() => setOpenJobId(null)}
        onChanged={() => pub.reload()}
      />
    </div>
  );
}
