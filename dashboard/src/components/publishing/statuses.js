import {
  AlertTriangle, Ban, CheckCircle2, Clock3, HelpCircle, Loader2, RotateCcw,
  ShieldAlert, XCircle,
} from 'lucide-react';

// These are the backend's own statuses (publishing/models.py). Keep the labels
// plain: a status a person cannot act on is noise.
const JOB = {
  QUEUED: { label: 'Queued', tone: 'brass', Icon: Clock3, hint: 'Waiting for the publisher' },
  RUNNING: { label: 'Publishing', tone: 'brass', Icon: Loader2, spin: true },
  PARTIALLY_COMPLETED: { label: 'Partly published', tone: 'warn', Icon: AlertTriangle },
  COMPLETED: { label: 'Published', tone: 'ok', Icon: CheckCircle2 },
  FAILED: { label: 'Failed', tone: 'danger', Icon: XCircle },
  CANCELLED: { label: 'Cancelled', tone: 'muted', Icon: Ban },
  UNCERTAIN: {
    label: 'Needs checking',
    tone: 'warn',
    Icon: ShieldAlert,
    hint: 'An upload may have reached the platform — check it before retrying',
  },
};

const TARGET = {
  PENDING: { label: 'Queued', tone: 'brass', Icon: Clock3 },
  PROCESSING: { label: 'Publishing', tone: 'brass', Icon: Loader2, spin: true },
  RETRY_WAIT: { label: 'Retry scheduled', tone: 'warn', Icon: RotateCcw },
  PUBLISHED: { label: 'Published', tone: 'ok', Icon: CheckCircle2 },
  FAILED: { label: 'Failed', tone: 'danger', Icon: XCircle },
  CANCELLED: { label: 'Cancelled', tone: 'muted', Icon: Ban },
  UNCERTAIN: {
    label: 'Outcome unknown',
    tone: 'warn',
    Icon: ShieldAlert,
    hint: 'The provider may have accepted this upload. It is never retried automatically.',
  },
};

export const JOB_STATUS_META = JOB;
export const TARGET_STATUS_META = TARGET;

export const statusMeta = (kind, status) => {
  const table = kind === 'job' ? JOB : TARGET;
  const key = String(status || '').toUpperCase();
  return table[key] || { label: status || 'Unknown', tone: 'muted', Icon: HelpCircle };
};

export const TONE_BADGE = {
  ok: 'badge-ok',
  warn: 'badge-warn',
  danger: 'badge-danger',
  brass: 'badge-brass',
  muted: 'badge-muted',
};

// A destination is "live" once a person could see it on the platform.
export const isPublishedTarget = (target) => target?.status === 'PUBLISHED';
export const isUncertainTarget = (target) => target?.status === 'UNCERTAIN';
export const isOpenTarget = (target) =>
  ['PENDING', 'RETRY_WAIT', 'PROCESSING'].includes(target?.status);

export const JOB_RETRYABLE = new Set(['FAILED', 'PARTIALLY_COMPLETED', 'CANCELLED', 'UNCERTAIN']);
export const JOB_CANCELLABLE = new Set(['QUEUED', 'RUNNING', 'PARTIALLY_COMPLETED', 'FAILED', 'UNCERTAIN']);
