import { statusMeta, TONE_BADGE } from './statuses';

/**
 * The status pill used by the overview, queue, calendar and job details.
 *
 * `kind` picks the vocabulary: 'job' (QUEUED / COMPLETED / UNCERTAIN …) or
 * 'target' (the same idea per destination). The tone and icon come from one
 * table so a status can never look different in two places.
 */
// The pill wraps instead of painting over the next column: "Outcome unknown"
// is wider than the queue's status track and than a week cell.
export default function StatusBadge({ status, kind = 'target', hint, className = '' }) {
  const meta = statusMeta(kind, status);
  const Icon = meta.Icon;
  return (
    <span
      className={`${TONE_BADGE[meta.tone] || TONE_BADGE.muted} max-w-full whitespace-normal text-left ${className}`}
      title={hint || meta.hint || undefined}
    >
      <Icon size={11} className={meta.spin ? 'animate-spin' : undefined} aria-hidden="true" />
      {meta.label}
    </span>
  );
}
