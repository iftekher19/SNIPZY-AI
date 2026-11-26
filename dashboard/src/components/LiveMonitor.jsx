import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Activity, Download, Loader2, Radio, Square, Video } from 'lucide-react';
import { apiFetch } from '../lib/api';

const SESSION_KEY = 'snipzy_live_session_id';
const ACTIVE = new Set(['connecting', 'monitoring', 'reconnecting', 'stopping']);

const formatTime = (seconds = 0) => {
  const value = Math.max(0, Math.floor(Number(seconds) || 0));
  return `${Math.floor(value / 60)}:${String(value % 60).padStart(2, '0')}`;
};

async function jsonRequest(path, options) {
  const response = await apiFetch(path, options);
  if (!response.ok) {
    let detail = '';
    try {
      const body = await response.json();
      detail = typeof body.detail === 'string' ? body.detail : body.detail?.message || '';
    } catch { /* use the HTTP status below */ }
    throw new Error(detail || `Request failed (${response.status}).`);
  }
  return response.json();
}

export default function LiveMonitor() {
  const [url, setUrl] = useState('');
  const [session, setSession] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [mediaUrls, setMediaUrls] = useState({});
  const loadedClips = useRef(new Set());
  const mediaUrlsRef = useRef({});
  const sessionId = session?.session_id || '';
  const settled = sessionId && !ACTIVE.has(session?.status)
    && Number(session?.clip_counts?.rendering || 0) === 0;
  const readyClips = useMemo(
    () => (session?.clips || []).filter((clip) => clip.status === 'ready' && clip.url),
    [session?.clips],
  );
  const readyClipsRef = useRef(readyClips);
  readyClipsRef.current = readyClips;
  const readyIds = readyClips.map((clip) => clip.clip_id).join(',');

  const refresh = useCallback(async (id, signal) => {
    if (!id) return;
    const response = await apiFetch(`/api/live-sessions/${id}`, { signal });
    if (!response.ok) {
      if (response.status === 404) {
        localStorage.removeItem(SESSION_KEY);
        setSession(null);
        return;
      }
      throw new Error(`Live session status failed (${response.status}).`);
    }
    const next = await response.json();
    setSession(next);
    localStorage.setItem(SESSION_KEY, next.session_id);
  }, []);

  useEffect(() => {
    const saved = localStorage.getItem(SESSION_KEY);
    if (!saved) return undefined;
    const controller = new AbortController();
    refresh(saved, controller.signal).catch((restoreError) => {
      if (restoreError.name !== 'AbortError') setError(restoreError.message);
    });
    return () => controller.abort();
  }, [refresh]);

  useEffect(() => {
    if (!sessionId || settled) return undefined;
    let stopped = false;
    let timer;
    const controller = new AbortController();
    const poll = async () => {
      try { await refresh(sessionId, controller.signal); }
      catch (pollError) {
        if (!stopped && pollError.name !== 'AbortError') setError(pollError.message);
      }
      if (!stopped) timer = window.setTimeout(poll, 5000);
    };
    timer = window.setTimeout(poll, 5000);
    return () => {
      stopped = true;
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [refresh, sessionId, settled]);

  useEffect(() => {
    if (!readyIds) return undefined;
    let cancelled = false;
    const load = async () => {
      await Promise.all(readyClipsRef.current.map(async (clip) => {
        if (loadedClips.current.has(clip.clip_id)) return;
        loadedClips.current.add(clip.clip_id);
        try {
          const response = await apiFetch(clip.url);
          if (!response.ok) throw new Error(`Clip download failed (${response.status}).`);
          const mediaUrl = URL.createObjectURL(await response.blob());
          if (cancelled) URL.revokeObjectURL(mediaUrl);
          else setMediaUrls((current) => ({ ...current, [clip.clip_id]: mediaUrl }));
        } catch (fetchError) {
          loadedClips.current.delete(clip.clip_id);
          if (!cancelled) setError(fetchError.message);
        }
      }));
    };
    load();
    return () => { cancelled = true; };
  }, [readyIds]);

  useEffect(() => { mediaUrlsRef.current = mediaUrls; }, [mediaUrls]);
  useEffect(() => () => {
    Object.values(mediaUrlsRef.current).forEach((mediaUrl) => URL.revokeObjectURL(mediaUrl));
  }, []);

  const start = async (event) => {
    event.preventDefault();
    if (!url.trim() || busy) return;
    setBusy(true);
    setError('');
    try {
      const next = await jsonRequest('/api/live-sessions', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ url: url.trim() }),
      });
      setSession(next);
      localStorage.setItem(SESSION_KEY, next.session_id);
      setUrl('');
      await refresh(next.session_id);
    } catch (startError) {
      setError(startError.name === 'QuotaError'
        ? `Live monitoring needs ${startError.minutesRequired || 1} processing minute(s); ${startError.minutesRemaining ?? 0} remain.`
        : startError.message);
    } finally { setBusy(false); }
  };

  const stop = async () => {
    if (!sessionId || busy) return;
    setBusy(true);
    setError('');
    try {
      const next = await jsonRequest(`/api/live-sessions/${sessionId}`, { method: 'DELETE' });
      setSession(next);
    } catch (stopError) { setError(stopError.message); }
    finally { setBusy(false); }
  };

  const monitoring = ACTIVE.has(session?.status);

  return (
    <details className="card w-full text-left">
      <summary className="flex cursor-pointer list-none items-center justify-between gap-3 p-4 sm:p-5">
        <span className="flex items-center gap-3 min-w-0">
          <span className={`grid h-9 w-9 shrink-0 place-items-center rounded-xl ${monitoring ? 'bg-red-500/10 text-red-400' : 'bg-brass/10 text-brass'}`}>
            {monitoring ? <Radio size={17} className="animate-pulse" /> : <Activity size={17} />}
          </span>
          <span className="min-w-0">
            <span className="block text-sm font-medium text-ink">Monitor a live stream</span>
            <span className="block truncate text-xs text-muted">Public YouTube Live, clear HLS, or compatible DASH · clips appear while monitoring</span>
          </span>
        </span>
        {monitoring && <span className="badge-brass shrink-0">{session.status}</span>}
      </summary>

      <div className="border-t border-line px-4 pb-4 pt-4 sm:px-5 sm:pb-5">
        {!monitoring && (
          <form onSubmit={start} className="flex flex-col gap-2 sm:flex-row">
            <input
              type="url" value={url} onChange={(event) => setUrl(event.target.value)}
              placeholder="YouTube Live URL, .m3u8, or .mpd URL"
              aria-label="Public YouTube Live, HLS, or compatible DASH URL"
              className="min-w-0 flex-1 rounded-xl border border-line bg-surface px-3 py-2.5 text-sm text-ink placeholder:text-muted focus:border-brass focus:outline-none"
            />
            <button type="submit" disabled={busy || !url.trim()} className="btn-primary shrink-0">
              {busy ? <Loader2 size={15} className="animate-spin" /> : <Radio size={15} />}
              Start monitoring
            </button>
          </form>
        )}

        {session && (
          <div className="space-y-4">
            <div className="flex flex-wrap items-center gap-x-5 gap-y-2 text-xs text-muted">
              <span className="capitalize text-ink">{session.status.replaceAll('_', ' ')}</span>
              <span>Stage: {session.stage.replaceAll('_', ' ')}</span>
              <span>Elapsed {formatTime(session.duration_seconds)}</span>
              <span>Buffered {formatTime(session.buffered_seconds)}</span>
              <span>Reconnects {session.reconnect_count}</span>
              <span>{session.clip_counts?.ready || 0} ready · {session.clip_counts?.rendering || 0} rendering</span>
              {session.last_analysis_at && <span>Analyzed {new Date(session.last_analysis_at).toLocaleTimeString()}</span>}
              {monitoring && (
                <button type="button" onClick={stop} disabled={busy} className="ml-auto btn-secondary !px-3 !py-1.5">
                  {busy ? <Loader2 size={14} className="animate-spin" /> : <Square size={12} />}
                  Stop monitoring
                </button>
              )}
            </div>

            {session.analysis_error && <p role="status" className="text-xs text-warn">{session.analysis_error}</p>}
            {session.last_error && !session.analysis_error && <p role="status" className="text-xs text-warn">Last issue: {session.last_error}</p>}

            <div className="grid gap-4 lg:grid-cols-2">
              <section className="min-w-0">
                <h3 className="mb-2 flex items-center gap-2 text-xs font-medium uppercase tracking-wide text-muted">
                  <Activity size={14} /> Detected events ({session.events?.length || 0})
                </h3>
                <div className="max-h-52 space-y-2 overflow-y-auto">
                  {(session.events || []).map((event) => (
                    <div key={event.event_id} className="flex items-center justify-between gap-3 rounded-xl bg-surface px-3 py-2 text-xs">
                      <span className="min-w-0 truncate text-ink">Local signals · {Math.round((event.confidence || 0) * 100)}% confidence</span>
                      <span className="shrink-0 capitalize text-muted">{event.status}</span>
                    </div>
                  ))}
                  {!session.events?.length && <p className="rounded-xl bg-surface px-3 py-3 text-xs text-muted">Waiting for a moment supported by multiple audio or visual signals.</p>}
                </div>
              </section>

              <section className="min-w-0">
                <h3 className="mb-2 flex items-center gap-2 text-xs font-medium uppercase tracking-wide text-muted">
                  <Video size={14} /> Live clips ({session.clip_counts?.ready || 0} ready)
                </h3>
                <div className="max-h-72 space-y-3 overflow-y-auto">
                  {(session.clips || []).map((clip) => (
                    <article key={clip.clip_id} className="rounded-xl bg-surface p-3">
                      {clip.status === 'ready' && mediaUrls[clip.clip_id] ? (
                        <>
                          <video src={mediaUrls[clip.clip_id]} controls playsInline preload="metadata" className="mb-2 max-h-72 w-auto max-w-full rounded-lg bg-black" />
                          <a href={mediaUrls[clip.clip_id]} download={`snipzy-live-${clip.clip_id}.mp4`} className="btn-secondary !px-3 !py-1.5">
                            <Download size={14} /> Download clip
                          </a>
                        </>
                      ) : (
                        <p className={`text-xs ${clip.status === 'failed' ? 'text-warn' : 'text-muted'}`}>
                          {clip.status === 'failed' ? clip.error || 'Clip rendering failed.' : 'Rendering a detected moment…'}
                        </p>
                      )}
                    </article>
                  ))}
                  {!session.clips?.length && <p className="rounded-xl bg-surface px-3 py-3 text-xs text-muted">Completed clips will appear here while the stream is monitored.</p>}
                </div>
              </section>
            </div>
          </div>
        )}

        {error && <p role="alert" className="mt-3 rounded-lg bg-red-500/10 px-3 py-2 text-xs text-red-300">{error}</p>}
        <p className="mt-3 text-[11px] leading-relaxed text-muted">
          Supports public YouTube Live through yt-dlp and unencrypted HTTP(S) HLS or compatible DASH. YouTube must expose a clear muxed HLS audio/video rendition; DASH must provide one clear muxed audio/video representation. Upcoming, recorded, private, DRM-protected streams, and separate DASH audio/video tracks are not supported. No API key or account cookies are used.
        </p>
      </div>
    </details>
  );
}
