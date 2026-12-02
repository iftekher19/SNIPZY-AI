import { useCallback, useEffect, useRef, useState } from 'react';
import { errorMessage, listConnectedAccounts, listDestinations, listPublishJobs } from './publishingApi';
import { supportedDestinations } from './platforms';

// The publisher works in another process, so the page polls while it is
// visible. 20 s is the same cadence the rest of the app uses for job status,
// and a hidden tab polls nothing at all.
export const POLL_INTERVAL_MS = 20000;

export default function usePublishing({ enabled = true, pollMs = POLL_INTERVAL_MS } = {}) {
  const [jobs, setJobs] = useState([]);
  const [total, setTotal] = useState(0);
  const [destinations, setDestinations] = useState(() => supportedDestinations(null));
  // Connected channels and whether direct YouTube is configured at all. A
  // failing call must not block the queue, so it is silent and keeps []/null.
  const [youtubeAccounts, setYoutubeAccounts] = useState([]);
  const [youtubeConfig, setYoutubeConfig] = useState(null);
  const [status, setStatus] = useState(enabled ? 'loading' : 'idle');
  const [error, setError] = useState('');
  const [authRequired, setAuthRequired] = useState(false);
  const alive = useRef(true);

  const loadAccounts = useCallback(async () => {
    if (!enabled) return;
    try {
      const data = await listConnectedAccounts();
      if (!alive.current) return;
      setYoutubeAccounts(Array.isArray(data?.accounts) ? data.accounts : []);
      setYoutubeConfig(data?.providers?.youtube || null);
    } catch { /* publishing state (the queue) matters more than this list */ }
  }, [enabled]);

  const load = useCallback(async ({ silent = false } = {}) => {
    if (!enabled) return;
    loadAccounts();
    if (silent && typeof document !== 'undefined' && document.hidden) return;
    if (!silent) setStatus((previous) => (previous === 'ready' ? 'refreshing' : 'loading'));
    try {
      const data = await listPublishJobs({ limit: 100 });
      if (!alive.current) return;
      setJobs(Array.isArray(data?.jobs) ? data.jobs : []);
      setTotal(Number(data?.total) || 0);
      setError('');
      setAuthRequired(false);
      setStatus('ready');
    } catch (err) {
      if (!alive.current) return;
      // A 401 is not "publishing is broken": it means this tab is signed out.
      setAuthRequired(err?.status === 401);
      setError(errorMessage(err, 'Could not load publishing jobs.'));
      setStatus('error');
    }
  }, [enabled, loadAccounts]);

  useEffect(() => {
    alive.current = true;
    load();
    loadAccounts();
    return () => { alive.current = false; };
  }, [load, loadAccounts]);

  // What this deployment can publish to comes from the adapter, not from the
  // app. A failing capability call must not block the queue, so it is silent
  // and keeps the compiled fallback list.
  useEffect(() => {
    if (!enabled) return undefined;
    let live = true;
    listDestinations()
      .then((data) => {
        if (live && Array.isArray(data?.platforms) && data.platforms.length) {
          setDestinations(supportedDestinations(data.platforms));
        }
      })
      .catch(() => {});
    return () => { live = false; };
  }, [enabled]);

  useEffect(() => {
    if (!enabled) return undefined;
    const timer = setInterval(() => load({ silent: true }), pollMs);
    return () => clearInterval(timer);
  }, [enabled, load, pollMs]);

  return {
    jobs,
    total,
    destinations,
    youtubeAccounts,
    youtubeConfig,
    reloadAccounts: loadAccounts,
    status,
    loading: status === 'loading',
    error,
    authRequired,
    reload: load,
  };
}
