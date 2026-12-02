// The publishing API, as the backend actually implements it:
//   GET    /api/publishing/jobs            { jobs, total, limit, offset }
//   GET    /api/publishing/jobs/{id}       { job }   (targets carry attempts_history)
//   POST   /api/publishing/jobs            { job, created }   201 new / 200 replay
//   POST   /api/publishing/jobs/{id}/retry { job }   409 when nothing is retryable
//   POST   /api/publishing/jobs/{id}/cancel{ job }   409 when already completed
//   GET    /api/publishing/platforms       { platforms, adapters }
//   GET    /api/publishing/clips           { clips, supported }  (self-host picker)
//   GET    /api/publishing/accounts        { accounts, providers }  (no tokens, ever)
//   POST   /api/publishing/accounts/youtube/connect   { authorize_url, missing? }
//   POST   /api/publishing/accounts/{id}/reauthorize  { authorize_url }
//   DELETE /api/publishing/accounts/{id}   { id, revoked }
//
// apiJson attaches the session token and turns a non-2xx body into an
// ApiError carrying the server's own `detail`, which is what the UI shows.
import { apiJson } from '../../lib/api';

const BASE = '/api/publishing';

const query = (params = {}) => {
  const search = new URLSearchParams();
  Object.entries(params).forEach(([key, value]) => {
    if (value !== undefined && value !== null && value !== '') search.set(key, value);
  });
  const text = search.toString();
  return text ? `?${text}` : '';
};

export const listPublishJobs = ({ limit = 100, offset = 0, status } = {}) =>
  apiJson(`${BASE}/jobs${query({ limit, offset, status })}`);

export const getPublishJob = (id) =>
  apiJson(`${BASE}/jobs/${encodeURIComponent(id)}`);

export const listDestinations = () => apiJson(`${BASE}/platforms`);

export const listPublishableClips = (limit = 80) =>
  apiJson(`${BASE}/clips${query({ limit })}`);

// Connected channels (currently YouTube through Google OAuth). The response
// carries a channel id, a title, scopes and a status — never a token.
export const listConnectedAccounts = () => apiJson(`${BASE}/accounts`);

// The API answers the Google consent URL; the browser navigates to it whole, so
// no credential ever passes through React.
export const startYouTubeConnect = () =>
  apiJson(`${BASE}/accounts/youtube/connect`, { method: 'POST' });

export const reauthorizeAccount = (id) =>
  apiJson(`${BASE}/accounts/${encodeURIComponent(id)}/reauthorize`, { method: 'POST' });

export const disconnectAccount = (id) =>
  apiJson(`${BASE}/accounts/${encodeURIComponent(id)}`, { method: 'DELETE' });

export const createPublishJob = (payload, idempotencyKey) =>
  apiJson(`${BASE}/jobs`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      // The header is the API's own idempotency: replaying the same key returns
      // the existing job instead of queueing a second one.
      ...(idempotencyKey ? { 'Idempotency-Key': idempotencyKey } : {}),
    },
    body: JSON.stringify(payload),
  });

export const retryPublishJob = (id) =>
  apiJson(`${BASE}/jobs/${encodeURIComponent(id)}/retry`, { method: 'POST' });

export const cancelPublishJob = (id) =>
  apiJson(`${BASE}/jobs/${encodeURIComponent(id)}/cancel`, { method: 'POST' });

// A message worth showing a person: the server's explanation when it has one,
// a sign-in prompt on 401, and never a bare "500: …" stack fragment.
export const errorMessage = (error, fallback = 'Something went wrong. Try again.') => {
  if (!error) return fallback;
  if (error.status === 401) return 'Your session has expired. Sign in again to continue.';
  if (error.status === 403) return 'This account cannot publish.';
  if (typeof error.detail === 'string' && error.detail.trim()) return error.detail;
  if (error.name === 'QuotaError') return 'This action is out of quota.';
  if (typeof error.message === 'string' && error.message.trim() && !/^\d{3}:/.test(error.message)) {
    return error.message;
  }
  return fallback;
};
