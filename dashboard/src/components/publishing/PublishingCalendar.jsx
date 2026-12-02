import { useMemo, useState } from 'react';
import { CalendarDays, ChevronLeft, ChevronRight, Clock3 } from 'lucide-react';
import SegmentedControl from '../ui/SegmentedControl';
import StatusBadge from './StatusBadge';
import { destination } from './platforms';
import {
  addDays, addMonths, formatMonth, formatTime, localDateKey, monthGrid,
  parseDate, sameDay, startOfWeek, WEEKDAY_LABELS, weekDays,
} from './format';

const DOT = {
  COMPLETED: 'bg-ok',
  RUNNING: 'bg-brass',
  QUEUED: 'bg-brass',
  PARTIALLY_COMPLETED: 'bg-warn',
  UNCERTAIN: 'bg-warn',
  FAILED: 'bg-danger',
  CANCELLED: 'bg-muted',
};

const TONE_TEXT = {
  COMPLETED: 'text-ok',
  PARTIALLY_COMPLETED: 'text-warn',
  UNCERTAIN: 'text-warn',
  FAILED: 'text-danger',
  CANCELLED: 'text-muted',
};

// One calendar entry per job: it is the unit a person scheduled. The job's own
// status is the headline; each destination's state is one hover/click away in
// the details panel.
const entriesFor = (jobs) => jobs
  .map((job) => ({ job, when: parseDate(job.scheduled_at || job.created_at) }))
  .filter((entry) => entry.when);

export default function PublishingCalendar({ jobs, onOpenJob, onCompose }) {
  const [view, setView] = useState('month');
  const [anchor, setAnchor] = useState(() => new Date());

  const entries = useMemo(() => entriesFor(jobs), [jobs]);
  const byDay = useMemo(() => {
    const map = new Map();
    for (const entry of entries) {
      const key = localDateKey(entry.when);
      if (!map.has(key)) map.set(key, []);
      map.get(key).push(entry);
    }
    for (const list of map.values()) list.sort((a, b) => a.when - b.when);
    return map;
  }, [entries]);

  const shift = (direction) => {
    setAnchor((current) => (view === 'month'
      ? addMonths(current, direction)
      : addDays(current, direction * 7)));
  };

  const today = new Date();

  return (
    <div className="space-y-4">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div className="flex items-center gap-2">
          <button className="btn-quiet px-2.5 py-2" onClick={() => shift(-1)} aria-label={view === 'month' ? 'Previous month' : 'Previous week'}>
            <ChevronLeft size={15} />
          </button>
          <button className="btn-quiet px-2.5 py-2" onClick={() => shift(1)} aria-label={view === 'month' ? 'Next month' : 'Next week'}>
            <ChevronRight size={15} />
          </button>
          <button className="btn-quiet px-3 py-2 text-xs" onClick={() => setAnchor(new Date())}>today</button>
          <h2 className="ml-1 font-display text-xl text-ink" aria-live="polite">
            {view === 'month'
              ? formatMonth(anchor)
              : `${formatMonth(startOfWeek(anchor))}`}
          </h2>
        </div>
        <div className="w-full sm:w-[16rem]">
          <SegmentedControl
            options={[{ value: 'month', label: 'month' }, { value: 'week', label: 'week' }]}
            value={view}
            onChange={setView}
            columns={2}
            size="sm"
          />
        </div>
      </div>

      {!entries.length && (
        <div className="flex flex-col items-center gap-2 rounded-input border border-dashed border-rule2 px-4 py-8 text-center">
          <CalendarDays size={22} className="text-muted" />
          <p className="text-sm text-ink2">Nothing on the calendar yet</p>
          <p className="max-w-md text-xs text-muted">
            Queued, scheduled and published jobs appear here on the day they were scheduled for.
          </p>
          <button className="btn-quiet mt-2 px-3 py-2 text-xs" onClick={onCompose}>Publish a clip</button>
        </div>
      )}

      {view === 'month' ? (
        <div className="overflow-hidden rounded-card border border-rule">
          <div className="grid grid-cols-7 border-b border-rule bg-paper2">
            {WEEKDAY_LABELS.map((label) => (
              <div key={label} className="px-2 py-2 text-center text-[10.5px] uppercase tracking-wide text-muted">
                {label}
              </div>
            ))}
          </div>
          <div className="grid grid-cols-7">
            {monthGrid(anchor).map(({ date, inMonth }) => {
              const items = byDay.get(localDateKey(date)) || [];
              const isToday = sameDay(date, today);
              return (
                <div
                  key={localDateKey(date)}
                  className={`min-h-[5.5rem] border-b border-r border-rule p-1.5 align-top last:border-r-0 sm:min-h-[6.5rem] ${
                    inMonth ? 'bg-paper/30' : 'bg-paper2/40'
                  }`}
                >
                  <div className="mb-1 flex items-center justify-between">
                    <span className={`text-[11px] ${isToday
                      ? 'flex h-5 w-5 items-center justify-center rounded-full bg-brass text-[10px] font-medium text-brassink'
                      : inMonth ? 'text-ink2' : 'text-muted'}`}>
                      {date.getDate()}
                    </span>
                    {items.length > 1 && <span className="readout">{items.length}</span>}
                  </div>
                  <div className="space-y-1">
                    {items.slice(0, 2).map(({ job, when }) => (
                      <button
                        key={job.id}
                        onClick={() => onOpenJob(job.id)}
                        className="flex w-full items-center gap-1 rounded-[4px] px-1 py-0.5 text-left hover:bg-paper3/70"
                        title={`${job.title || 'Untitled clip'} · ${formatTime(when)}`}
                      >
                        <span className={`h-1.5 w-1.5 shrink-0 rounded-full ${DOT[job.status] || 'bg-muted'}`} aria-hidden="true" />
                        <span className={`hidden truncate text-[10.5px] sm:block ${TONE_TEXT[job.status] || 'text-ink2'}`}>
                          {job.title || 'Untitled clip'}
                        </span>
                      </button>
                    ))}
                    {items.length > 2 && (
                      <button onClick={() => onOpenJob(items[2].job.id)} className="px-1 text-[10px] text-muted hover:text-brass">
                        +{items.length - 2} more
                      </button>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
        </div>
      ) : (
        <div className="grid gap-2 sm:grid-cols-7">
          {weekDays(anchor).map((date) => {
            const items = byDay.get(localDateKey(date)) || [];
            const isToday = sameDay(date, today);
            return (
              <div key={localDateKey(date)} className={`min-w-0 rounded-input border p-2 ${
                isToday ? 'border-brass/40 bg-paper3/30' : 'border-rule bg-paper/30'
              }`}>
                <p className="mb-2 flex items-baseline justify-between">
                  <span className="text-[11px] text-muted">{date.toLocaleDateString(undefined, { weekday: 'short' })}</span>
                  <span className={`text-xs ${isToday ? 'text-brass' : 'text-ink2'}`}>{date.getDate()}</span>
                </p>
                {items.length ? (
                  <div className="space-y-2">
                    {items.map(({ job, when }) => (
                      <button
                        key={job.id}
                        onClick={() => onOpenJob(job.id)}
                        className="w-full rounded-input border border-rule bg-paper p-2 text-left hover:border-rule2"
                      >
                        <p className="flex items-center gap-1 text-[10.5px] text-muted">
                          <Clock3 size={10} /> {formatTime(when)}
                        </p>
                        <p className="mt-0.5 line-clamp-2 text-xs text-ink">{job.title || 'Untitled clip'}</p>
                        <div className="mt-1.5 flex flex-wrap items-center gap-1">
                          {(job.targets || []).slice(0, 4).map((target) => {
                            const meta = destination(target.platform);
                            return (
                              <span key={target.id} title={`${meta.label}: ${target.status}`}
                                className={`flex h-5 w-5 items-center justify-center rounded-[4px] bg-paper3 ${
                                  target.status === 'PUBLISHED' ? 'text-ok'
                                    : target.status === 'FAILED' ? 'text-danger'
                                      : target.status === 'UNCERTAIN' ? 'text-warn' : 'text-muted'}`}>
                                <meta.Icon size={11} />
                              </span>
                            );
                          })}
                          <StatusBadge status={job.status} kind="job" className="ml-auto" />
                        </div>
                      </button>
                    ))}
                  </div>
                ) : (
                  <p className="py-3 text-center text-[10.5px] text-muted">—</p>
                )}
              </div>
            );
          })}
        </div>
      )}

      <div className="flex flex-wrap items-center gap-4 text-[11px] text-muted">
        <span className="flex items-center gap-1.5"><span className="h-1.5 w-1.5 rounded-full bg-ok" /> published</span>
        <span className="flex items-center gap-1.5"><span className="h-1.5 w-1.5 rounded-full bg-brass" /> queued / publishing</span>
        <span className="flex items-center gap-1.5"><span className="h-1.5 w-1.5 rounded-full bg-warn" /> needs checking</span>
        <span className="flex items-center gap-1.5"><span className="h-1.5 w-1.5 rounded-full bg-danger" /> failed</span>
        <span className="flex items-center gap-1.5"><span className="h-1.5 w-1.5 rounded-full bg-muted" /> cancelled</span>
        {/* The calendar buckets by the browser's local day, so say which zone. */}
        <span className="ml-auto">times in {Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC'}</span>
      </div>
    </div>
  );
}
