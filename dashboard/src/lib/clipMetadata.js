// One metadata request (and one poll loop) per job, shared by every clip card.
//
// The panel used to fetch this itself: each card loaded /api/jobs/<id>/clip-metadata
// on its own, so a 10-clip job issued ten identical requests per poll. Worse, the
// poll stopped on any status other than processing/generating — and a record is
// `pending` from the moment the job's clip list exists until the rate-limited
// generator reaches it. A card that mounted before generation started therefore
// sat on "waiting for metadata" for good, even after the backend had generated
// every clip.
//
// So: a module-level store per job id, one in-flight request at a time, polling
// that continues while any clip is still waiting and stops the moment every
// record is terminal (generated / edited / failed).
import { useCallback, useEffect, useState } from 'react';
import { apiFetch } from './api';

export const WAITING_STATUSES = ['pending', 'processing', 'generating'];
export const TERMINAL_STATUSES = ['generated', 'edited', 'failed', 'heuristic'];

const POLL_MS = 4000;
// Metadata is generated clip by clip behind a rate limiter, so a big job can
// take minutes. 45 ticks is ~3 minutes of waiting; the focus/visibility
// refresh below picks the rest up without a permanent background loop.
const MAX_POLLS = 45;
// A store loaded this recently is reused as-is, so a page refresh or a second
// card mounting does not trigger another request.
const FRESH_MS = 5000;

export function isWaitingStatus(status) {
    return !status || WAITING_STATUSES.includes(status);
}

// The API answers { clips: [record, ...] }. Map by the record's own index (its
// clip identity everywhere else) and fall back to the array position only when
// a record has none, so one malformed record cannot shift the others.
export function normalizeClips(body) {
    const list = Array.isArray(body?.clips) ? body.clips : (Array.isArray(body) ? body : []);
    const map = new Map();
    list.forEach((item, position) => {
        if (!item || typeof item !== 'object') return;
        const index = Number(item.index);
        map.set(Number.isInteger(index) ? index : position, item);
    });
    return map;
}

export function needsPolling(records) {
    if (!records || records.size === 0) return true;
    for (const record of records.values()) {
        if (isWaitingStatus(record?.metadata_status)) return true;
    }
    return false;
}

const stores = new Map();

function emit(store) {
    const snapshot = { records: store.records, loading: store.loading, error: store.error };
    for (const listener of Array.from(store.listeners)) listener(snapshot);
}

function createStore(jobId) {
    const store = {
        jobId,
        records: new Map(),
        loading: true,
        error: '',
        fetchedAt: 0,
        pending: null,
        listeners: new Set(),
        polls: 0,
        timer: null,
    };
    stores.set(jobId, store);
    return store;
}

function getStore(jobId) {
    return stores.get(jobId) || createStore(jobId);
}

function load(store, { silent = false } = {}) {
    if (store.pending) return store.pending;
    if (!silent) {
        store.loading = true;
        emit(store);
    }
    store.pending = (async () => {
        try {
            const res = await apiFetch(`/api/jobs/${encodeURIComponent(store.jobId)}/clip-metadata`);
            if (!res.ok) throw new Error(`HTTP ${res.status}`);
            const body = await res.json();
            store.records = normalizeClips(body);
            store.error = '';
            store.fetchedAt = Date.now();
        } catch (err) {
            store.error = err?.message || 'metadata request failed';
        } finally {
            store.loading = false;
            store.pending = null;
            emit(store);
        }
    })();
    return store.pending;
}

function schedule(store) {
    if (store.timer || store.listeners.size === 0) return;
    if (store.polls >= MAX_POLLS || !needsPolling(store.records)) return;
    store.timer = setTimeout(async () => {
        store.timer = null;
        if (store.listeners.size === 0) return;
        store.polls += 1;
        await load(store, { silent: true });
        schedule(store);
    }, POLL_MS);
}

// Subscribe to a job's metadata. `setRecord` puts a saved/regenerated record
// into the shared store, so the card above the panel and every other reader
// see it without a refetch.
export function useJobClipMetadata(jobId) {
    const [state, setState] = useState(() => ({ records: new Map(), loading: true, error: '' }));

    useEffect(() => {
        if (!jobId) {
            setState({ records: new Map(), loading: false, error: '' });
            return undefined;
        }
        const store = getStore(jobId);
        const listener = (snapshot) => setState(snapshot);
        store.listeners.add(listener);
        listener({ records: store.records, loading: store.loading, error: store.error });

        const start = async () => {
            if (!store.fetchedAt || Date.now() - store.fetchedAt > FRESH_MS) await load(store);
            schedule(store);
        };
        start();

        // Coming back to a tab is exactly when a long job has moved on.
        const onVisible = () => {
            if (document.visibilityState !== 'visible') return;
            store.polls = 0;
            load(store, { silent: true }).then(() => schedule(store));
        };
        document.addEventListener('visibilitychange', onVisible);
        window.addEventListener('focus', onVisible);

        return () => {
            store.listeners.delete(listener);
            document.removeEventListener('visibilitychange', onVisible);
            window.removeEventListener('focus', onVisible);
            if (store.listeners.size === 0 && store.timer) {
                clearTimeout(store.timer);
                store.timer = null;
            }
        };
    }, [jobId]);

    const refresh = useCallback(() => {
        if (!jobId) return Promise.resolve();
        const store = getStore(jobId);
        store.polls = 0;
        return load(store);
    }, [jobId]);

    const setRecord = useCallback((record) => {
        if (!jobId || !record) return;
        const index = Number(record.index);
        if (!Number.isInteger(index)) return;
        const store = getStore(jobId);
        store.records = new Map(store.records).set(index, record);
        store.error = '';
        emit(store);
    }, [jobId]);

    return { ...state, refresh, setRecord };
}
