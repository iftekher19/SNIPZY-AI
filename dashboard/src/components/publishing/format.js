// Local-time formatting for the publishing views. The API stores fixed-width
// UTC text ("…Z"), which `new Date()` parses correctly; everything shown here
// is the viewer's own timezone, and the timezone sent back with a job is the
// browser's too.

export const parseDate = (value) => {
  if (!value) return null;
  const date = value instanceof Date ? value : new Date(value);
  return Number.isNaN(date.getTime()) ? null : date;
};

export const formatDateTime = (value) => {
  const date = parseDate(value);
  if (!date) return '—';
  return date.toLocaleString(undefined, {
    month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit',
  });
};

export const formatDate = (value) => {
  const date = parseDate(value);
  if (!date) return '—';
  return date.toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' });
};

export const formatTime = (value) => {
  const date = parseDate(value);
  if (!date) return '';
  return date.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' });
};

export const formatMonth = (date) =>
  date.toLocaleDateString(undefined, { month: 'long', year: 'numeric' });

export const formatBytes = (bytes) => {
  const size = Number(bytes) || 0;
  if (size <= 0) return '—';
  if (size < 1024 * 1024) return `${Math.round(size / 1024)} KB`;
  return `${(size / (1024 * 1024)).toFixed(1)} MB`;
};

// "in 3 hours" / "2 days ago" / "just now", via the platform's own wording.
export const relativeTime = (value) => {
  const date = parseDate(value);
  if (!date) return '';
  const seconds = (date.getTime() - Date.now()) / 1000;
  const magnitude = Math.abs(seconds);
  if (magnitude < 60) return 'just now';
  const unit = magnitude >= 86400 ? 'day' : magnitude >= 3600 ? 'hour' : 'minute';
  const size = unit === 'day' ? 86400 : unit === 'hour' ? 3600 : 60;
  return new Intl.RelativeTimeFormat(undefined, { numeric: 'auto' })
    .format(Math.round(seconds / size), unit);
};

const pad = (value) => String(value).padStart(2, '0');

// <input type="datetime-local"> wants a local, second-less string.
export const toDateTimeLocal = (value) => {
  const date = parseDate(value) || new Date(Date.now() + 60 * 60 * 1000);
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`
    + `T${pad(date.getHours())}:${pad(date.getMinutes())}`;
};

// …and the API wants an absolute instant, so convert through the Date object
// rather than pasting the local string into the payload.
export const fromDateTimeLocal = (value) => {
  const date = parseDate(value);
  return date ? date.toISOString() : null;
};

export const localDateKey = (value) => {
  const date = parseDate(value);
  if (!date) return '';
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
};

export const startOfDay = (date) => new Date(date.getFullYear(), date.getMonth(), date.getDate());

export const addDays = (date, days) =>
  new Date(date.getFullYear(), date.getMonth(), date.getDate() + days);

// Monday-first, the way the app's own schedule view reads.
export const startOfWeek = (date) => {
  const day = (date.getDay() + 6) % 7;
  return addDays(startOfDay(date), -day);
};

export const addMonths = (date, months) =>
  new Date(date.getFullYear(), date.getMonth() + months, 1);

export const sameDay = (a, b) => Boolean(a && b) && localDateKey(a) === localDateKey(b);

export const monthGrid = (anchor) => {
  const first = new Date(anchor.getFullYear(), anchor.getMonth(), 1);
  const start = startOfWeek(first);
  const cells = [];
  for (let index = 0; index < 42; index += 1) {
    const date = addDays(start, index);
    cells.push({ date, inMonth: date.getMonth() === anchor.getMonth() });
  }
  return cells;
};

export const weekDays = (anchor) => {
  const start = startOfWeek(anchor);
  return Array.from({ length: 7 }, (_, index) => addDays(start, index));
};

export const WEEKDAY_LABELS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
