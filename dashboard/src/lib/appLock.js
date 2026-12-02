// Self-hosted start gate, browser side (backend: app_lock.py).
// The token is issued by /api/auth/app-login, carries its own expiry and stays
// in localStorage, so a reload does not ask for the password again.
import { getApiUrl } from '../config';

const KEY = 'snipzy_app_lock';

export function readLockToken() {
  try {
    const saved = JSON.parse(localStorage.getItem(KEY) || 'null');
    if (!saved?.token) return '';
    if (saved.exp && saved.exp < Date.now()) { localStorage.removeItem(KEY); return ''; }
    return saved.token;
  } catch (_) {
    return '';
  }
}

export function saveLockToken(token, expiresInDays) {
  const exp = expiresInDays ? Date.now() + expiresInDays * 86400000 : 0;
  try { localStorage.setItem(KEY, JSON.stringify({ token, exp })); } catch (_) { /* ignore */ }
}

export function clearLockToken() {
  try { localStorage.removeItem(KEY); } catch (_) { /* ignore */ }
}

// Asked on every load: the password (and so every token) may have changed on
// the server since this browser stored one.
export async function verifyLockToken(token) {
  if (!token) return false;
  try {
    // Bounded for the same reason as /api/config: this answer is what lets the
    // app past its loading screen, so a stalled request must not hold it there.
    const signal = typeof AbortSignal !== 'undefined' && AbortSignal.timeout
      ? AbortSignal.timeout(15000)
      : undefined;
    const res = await fetch(getApiUrl('/api/auth/app-session'), {
      headers: { Authorization: `Bearer ${token}` },
      signal,
    });
    return res.ok;
  } catch (_) {
    return false;
  }
}

export async function lockIn(username, password) {
  const res = await fetch(getApiUrl('/api/auth/app-login'), {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ username, password }),
  });
  if (res.status === 401) throw new Error('Wrong username or password.');
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error(typeof body?.detail === 'string' ? body.detail : 'Could not sign in.');
  }
  const data = await res.json();
  saveLockToken(data.token, data.expiresInDays);
  return data;
}
