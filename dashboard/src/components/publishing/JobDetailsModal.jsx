import { useCallback, useEffect, useState } from 'react';
import {
  AlertTriangle, Check, Clock3, Copy, ExternalLink, History, Loader2, RefreshCw,
  RotateCcw, ShieldAlert, XCircle,
} from 'lucide-react';
import Modal from '../ui/Modal';
import StatusBadge from './StatusBadge';
import { destination } from './platforms';
import { formatBytes, formatDateTime, formatTime, relativeTime } from './format';
import { cancelPublishJob, errorMessage, getPublishJob, retryPublishJob } from './publishingApi';
import { JOB_CANCELLABLE, JOB_RETRYABLE, isUncertainTarget } from './statuses';

const Readout = ({ label, value, mono = false }) => (
  <div className="min-w-0">
    <p className="text-[10px] uppercase tracking-wide text-muted">{label}</p>
    <p className={`mt-0.5 break-words text-xs text-ink2 ${mono ? 'font-mono text-[11px]' : ''}`}>
      {value || '—'}
    </p>
  </div>
);

const attemptTone = (status) => ({
  SUCCEEDED: 'text-ok',
  FAILED: 'text-danger',
  ABANDONED: 'text-muted',
  UNCERTAIN: 'text-warn',
  RUNNING: 'text-brass',
}[status] || 'text-ink2');

export default function JobDetailsModal({ jobId, onClose, onChanged }) {
  const [job, setJob] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState('');
  const [notice, setNotice] = useState('');
  const [copied, setCopied] = useState('');

  const load = useCallback(async () => {
    if (!jobId) return;
    setLoading(true);
    setError('');
    try {
      const data = await getPublishJob(jobId);
      setJob(data?.job || null);
    } catch (err) {
      setError(errorMessage(err, 'Could not load this publishing job.'));
    } finally {
      setLoading(false);
    }
  }, [jobId]);

  useEffect(() => {
    setJob(null);
    setNotice('');
    setCopied('');
    load();
  }, [load]);

  const act = async (kind) => {
    setBusy(kind);
    setNotice('');
    try {
      const data = kind === 'retry'
        ? await retryPublishJob(jobId)
        : await cancelPublishJob(jobId);
      if (data?.job) setJob(data.job);
      setNotice(kind === 'retry' ? 'Retry queued for the failed destinations.' : 'Job cancelled. Nothing else will be published.');
      onChanged?.();
    } catch (err) {
      setNotice(errorMessage(err, 'That action could not be applied.'));
    } finally {
      setBusy('');
    }
  };

  // Retrying an UNCERTAIN destination can duplicate a post that already exists,
  // so it is only ever an explicit, confirmed click — never automatic.
  const retry = () => {
    const uncertain = (job?.targets || []).some(isUncertainTarget);
    if (uncertain && !window.confirm(
      'One of these uploads may already be on the platform.\n\n'
      + 'Publishing it again can create a duplicate post. Check the account first.\n\n'
      + 'Publish again anyway?',
    )) return;
    act('retry');
  };

  const cancel = () => {
    if (!window.confirm('Cancel this job? Destinations that have not published will not be sent.')) return;
    act('cancel');
  };

  const copy = async (value, key) => {
    try {
      await navigator.clipboard.writeText(value);
      setCopied(key);
      setTimeout(() => setCopied(''), 1500);
    } catch (_) {
      // Clipboard denied: the value is on screen and selectable anyway.
    }
  };

  const canRetry = job && JOB_RETRYABLE.has(job.status);
  const canCancel = job && JOB_CANCELLABLE.has(job.status);
  const targets = job?.targets || [];

  return (
    <Modal
      isOpen={Boolean(jobId)}
      onClose={onClose}
      eyebrow="PUBLISHING JOB"
      title={job?.title || 'Publishing job'}
      size="xl"
      footer={(
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap gap-2">
            <button className="btn-quiet px-3 py-2 text-xs" onClick={load} disabled={loading}>
              <RefreshCw size={13} className={loading ? 'animate-spin' : undefined} /> Refresh
            </button>
            {canRetry && (
              <button className="btn-quiet px-3 py-2 text-xs" onClick={retry} disabled={Boolean(busy)}>
                {busy === 'retry' ? <Loader2 size={13} className="animate-spin" /> : <RotateCcw size={13} />}
                Retry
              </button>
            )}
            {canCancel && (
              <button className="btn-danger px-3 py-2 text-xs" onClick={cancel} disabled={Boolean(busy)}>
                {busy === 'cancel' ? <Loader2 size={13} className="animate-spin" /> : <XCircle size={13} />}
                Cancel
              </button>
            )}
          </div>
          <button className="btn-primary px-4 py-2 text-xs" onClick={onClose}>Close</button>
        </div>
      )}
    >
      {loading && !job ? (
        <div className="flex justify-center py-12"><Loader2 size={20} className="animate-spin text-brass" /></div>
      ) : error ? (
        <div className="rounded-input border border-danger/30 bg-danger/10 p-4 text-sm text-danger" role="alert">
          {error}
        </div>
      ) : job ? (
        <div className="space-y-6">
          <div className="flex flex-wrap items-center gap-2">
            <StatusBadge status={job.status} kind="job" />
            <span className="readout">clip {Number(job.clip_index) + 1}</span>
            <span className="readout">{job.media_filename || 'clip file'}</span>
            {job.media_bytes ? <span className="readout">{formatBytes(job.media_bytes)}</span> : null}
          </div>

          <div className="grid grid-cols-2 gap-4 rounded-input border border-rule bg-paper/50 p-4 sm:grid-cols-4">
            <Readout label="Scheduled" value={job.scheduled_at ? formatDateTime(job.scheduled_at) : 'Immediately'} />
            <Readout label="Created" value={formatDateTime(job.created_at)} />
            <Readout label="Timezone" value={job.timezone} />
            <Readout label="Profile" value={job.profile || 'Not set'} />
          </div>

          {notice && (
            <p role="status" className="rounded-input border border-rule bg-paper3/60 p-3 text-xs text-ink2">{notice}</p>
          )}

          {job.description && (
            <div>
              <p className="eyebrow mb-1.5">Caption</p>
              <p className="whitespace-pre-wrap rounded-input border border-rule bg-paper/40 p-3 text-xs leading-relaxed text-ink2">
                {job.description}
              </p>
            </div>
          )}

          <div className="space-y-3">
            <p className="eyebrow">Destinations</p>
            {targets.map((target) => {
              const meta = destination(target.platform);
              return (
                <article key={target.id} className="rounded-input border border-rule bg-paper/40 p-3 sm:p-4">
                  <div className="mb-3 flex flex-wrap items-center gap-2">
                    <span className="flex h-8 w-8 items-center justify-center rounded-input bg-paper3 text-brass">
                      <meta.Icon size={15} />
                    </span>
                    <p className="text-sm text-ink">{meta.label}</p>
                    <StatusBadge status={target.status} />
                    <span className="readout ml-auto">
                      attempt {Number(target.attempts) || 0}/{Number(target.max_attempts) || 0}
                    </span>
                  </div>

                  <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
                    <Readout label="Next attempt"
                      value={target.next_attempt_at
                        ? `${formatTime(target.next_attempt_at)} · ${relativeTime(target.next_attempt_at)}`
                        : '—'} />
                    <Readout label="Provider request" value={target.provider_request_id} mono />
                    <Readout label="Client reference" value={target.client_reference} mono />
                    <Readout label="Dispatch" value={target.dispatch_state} mono />
                  </div>

                  {target.error_message && (
                    <p className={`mt-3 rounded-input border border-rule bg-paper p-2.5 text-xs ${
                      target.status === 'FAILED' ? 'text-danger' : 'text-warn'}`}>
                      <span className="font-mono text-[10px] uppercase tracking-wide text-muted">
                        {target.error_class || 'error'}
                      </span>
                      <br />
                      {target.error_message}
                    </p>
                  )}

                  {target.published_url && (
                    <a
                      href={target.published_url}
                      target="_blank"
                      rel="noreferrer"
                      className="mt-3 inline-flex items-center gap-1 break-all text-xs text-brass hover:text-ink"
                    >
                      <ExternalLink size={12} className="shrink-0" /> {target.published_url}
                    </a>
                  )}

                  {isUncertainTarget(target) && (
                    <div className="mt-3 rounded-input border border-warn/30 bg-warn/10 p-3 text-xs leading-relaxed text-warn">
                      <p className="mb-1 flex items-center gap-1.5 font-medium">
                        <ShieldAlert size={13} /> Check {meta.label} before retrying
                      </p>
                      <p>
                        This upload may already be on the platform, but no answer was recorded. SNIPZY will not
                        retry it on its own. Open {meta.label}, look for the post:
                        if it is there, cancel this job; if it is not, use Retry — retrying can create a duplicate.
                      </p>
                    </div>
                  )}

                  {(target.attempts_history || []).length > 0 && (
                    <details className="mt-3">
                      <summary className="flex cursor-pointer items-center gap-1.5 text-xs text-muted hover:text-ink2">
                        <History size={12} /> Attempt history ({target.attempts_history.length})
                      </summary>
                      <div className="mt-2 overflow-x-auto">
                        <table className="w-full min-w-[28rem] text-left text-[11px]">
                          <thead className="text-muted">
                            <tr>
                              <th className="py-1 pr-3 font-normal">#</th>
                              <th className="py-1 pr-3 font-normal">Outcome</th>
                              <th className="py-1 pr-3 font-normal">Started</th>
                              <th className="py-1 pr-3 font-normal">Took</th>
                              <th className="py-1 font-normal">Detail</th>
                            </tr>
                          </thead>
                          <tbody className="text-ink2">
                            {target.attempts_history.map((attempt) => (
                              <tr key={attempt.id || attempt.attempt_no} className="border-t border-rule align-top">
                                <td className="py-1.5 pr-3 font-mono">{attempt.attempt_no}</td>
                                <td className={`py-1.5 pr-3 font-mono ${attemptTone(attempt.status)}`}>{attempt.status}</td>
                                <td className="py-1.5 pr-3">{formatDateTime(attempt.started_at)}</td>
                                <td className="py-1.5 pr-3">{attempt.duration_ms ? `${Math.round(attempt.duration_ms / 1000)}s` : '—'}</td>
                                <td className="py-1.5">
                                  {attempt.error_class || attempt.provider_request_id || '—'}
                                  {attempt.error_message ? ` — ${attempt.error_message}` : ''}
                                </td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    </details>
                  )}
                </article>
              );
            })}
          </div>

          <div className="flex flex-wrap items-center gap-3 text-[11px] text-muted">
            <Clock3 size={12} /> Updated {formatDateTime(job.updated_at)}
          </div>

          <button
            type="button"
            className="inline-flex items-center gap-2 rounded-input border border-rule bg-paper/40 px-2.5 py-1.5 font-mono text-[11px] text-muted hover:text-ink2"
            onClick={() => copy(job.id, 'job')}
            title="Copy the job id"
          >
            {copied === 'job' ? <Check size={12} className="text-ok" /> : <Copy size={12} />} {job.id}
          </button>

          {targets.some((target) => target.status === 'FAILED') && (
            <p className="flex items-start gap-2 rounded-input border border-rule bg-paper/40 p-3 text-xs text-muted">
              <AlertTriangle size={13} className="mt-0.5 shrink-0 text-warn" />
              Failures here are the provider's own answer (a rejected caption, a missing credential, a removed
              clip). Fix the cause, then retry — a retry only restarts the destinations that are not published.
            </p>
          )}
        </div>
      ) : null}
    </Modal>
  );
}
