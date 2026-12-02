import { createElement, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertCircle, CalendarClock, Check, Clock3, Film, Link2, Loader2, RefreshCw,
  Send, ShieldCheck, Youtube,
} from 'lucide-react';
import { apiJson } from '../../lib/api';
import { getApiUrl } from '../../config';
import SegmentedControl from '../ui/SegmentedControl';
import { createPublishJob, errorMessage, listPublishableClips } from './publishingApi';
import { destination, destinationOptions } from './platforms';
import { formatBytes, fromDateTimeLocal, toDateTimeLocal } from './format';

const clipKey = (clip) => `${clip.job_id}:${clip.clip_index}`;

const normaliseClip = (clip, index, jobId) => {
  const raw = clip || {};
  const renderIndex = raw.render_index ?? raw.clip_index ?? index;
  const clipIndex = Number(renderIndex);
  return {
    job_id: raw.job_id || jobId || '',
    clip_index: Number.isFinite(clipIndex) ? clipIndex : index,
    title: raw.title || raw.video_title_for_youtube_short || '',
    description: raw.description || raw.video_description_for_instagram || '',
    video_url: raw.video_url || '',
    thumbnail_url: raw.thumbnail_url || '',
    approval_status: String(raw.approval_status || 'PENDING').toUpperCase(),
    bytes: Number(raw.bytes) || 0,
    filename: raw.filename || '',
  };
};

const approvedOnly = (clips) => clips.filter(
  (clip) => clip.video_url && clip.approval_status === 'APPROVED',
);

function EmptyState({ icon: Icon = Film, title, detail, action }) {
  return (
    <div className="rounded-input border border-dashed border-rule2 px-4 py-8 text-center">
      {createElement(Icon, { size: 22, className: 'mx-auto mb-2 text-muted' })}
      <p className="text-sm text-ink2">{title}</p>
      {detail && <p className="mx-auto mt-1 max-w-md text-xs leading-relaxed text-muted">{detail}</p>}
      {action && <div className="mt-4">{action}</div>}
    </div>
  );
}

export default function PublishingComposer({
  destinations, libraryAvailable, onNeedSignIn, onQueued, sessionJobId, sessionResults,
  youtubeAccounts = [], youtubeConfig = null, onNeedAccounts = null,
}) {
  const [clips, setClips] = useState(null);
  const [projects, setProjects] = useState(null);
  const [projectId, setProjectId] = useState('');
  const [clipsError, setClipsError] = useState('');
  const [authMissing, setAuthMissing] = useState(false);
  const [selectedKey, setSelectedKey] = useState('');
  const [reloadToken, setReloadToken] = useState(0);

  const [platforms, setPlatforms] = useState([]);
  const [captionMode, setCaptionMode] = useState('shared');
  const [sharedTitle, setSharedTitle] = useState('');
  const [sharedDescription, setSharedDescription] = useState('');
  const [perPlatform, setPerPlatform] = useState({});
  const [when, setWhen] = useState('direct');
  const [scheduledLocal, setScheduledLocal] = useState(() => toDateTimeLocal());
  // Direct YouTube: the channel to publish as, and the two settings that
  // decide what the uploaded video is. Private unless the user says otherwise.
  const [youtubeAccountId, setYoutubeAccountId] = useState('');
  const [privacy, setPrivacy] = useState('private');
  const [madeForKids, setMadeForKids] = useState(false);

  const [submitting, setSubmitting] = useState(false);
  const [notice, setNotice] = useState(null);
  const [fieldError, setFieldError] = useState('');
  // One idempotency key per composed intent: a double-submit or a retry after a
  // network error reuses it, and the API answers with the job it already made.
  const attempt = useRef({ key: '', body: '' });
  // The browser's own zone: the date/time field is local, and the payload says
  // which zone that local time belongs to.
  const timeZone = useMemo(
    () => Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC', [],
  );

  // The clip the user just generated is the one they most likely want to
  // publish, so the current session is offered without a round trip.
  const sessionClips = useMemo(() => {
    const rows = sessionResults?.clips;
    if (!Array.isArray(rows) || !sessionJobId) return [];
    return approvedOnly(rows.map((clip, index) => normaliseClip(clip, index, sessionJobId)));
  }, [sessionJobId, sessionResults]);

  useEffect(() => {
    let live = true;
    setClips(null);
    setClipsError('');
    setAuthMissing(false);
    const run = async () => {
      try {
        if (libraryAvailable) {
          const data = await apiJson('/api/projects');
          if (!live) return;
          const list = Array.isArray(data?.projects) ? data.projects : [];
          setProjects(list);
          if (!list.length) { setClips([]); return; }
          const chosen = projectId || list[0].job_id;
          if (!projectId) setProjectId(chosen);
          const detail = await apiJson(`/api/clips/${encodeURIComponent(chosen)}`);
          if (!live) return;
          const rows = Array.isArray(detail?.clips) ? detail.clips : [];
          setClips(approvedOnly(rows.map((clip, index) => normaliseClip(clip, index, chosen))));
          return;
        }
        const data = await listPublishableClips(80);
        if (!live) return;
        if (data?.supported === false) { setClips([]); return; }
        // This endpoint resolves through the approval gate, so every row it
        // returns is already approved — the payload just omits the field.
        setClips((Array.isArray(data?.clips) ? data.clips : [])
          .map((clip, index) => normaliseClip(clip, index))
          .filter((clip) => clip.video_url));
      } catch (err) {
        if (!live) return;
        setAuthMissing(err?.status === 401);
        setClipsError(errorMessage(err, 'Could not load your clips.'));
        setClips([]);
      }
    };
    run();
    return () => { live = false; };
  }, [libraryAvailable, projectId, reloadToken]);

  const available = useMemo(() => {
    const seen = new Set();
    const merged = [];
    for (const clip of [...sessionClips, ...(clips || [])]) {
      const key = clipKey(clip);
      if (!clip.job_id || seen.has(key)) continue;
      seen.add(key);
      merged.push(clip);
    }
    return merged;
  }, [sessionClips, clips]);

  const selected = useMemo(
    () => available.find((clip) => clipKey(clip) === selectedKey) || null,
    [available, selectedKey],
  );

  // First approved clip is selected automatically; changing clip pre-fills the
  // caption from it, exactly like the existing social composer does.
  useEffect(() => {
    if (selected || !available.length) return;
    setSelectedKey(clipKey(available[0]));
  }, [available, selected]);

  useEffect(() => {
    if (!selected) return;
    setSharedTitle(selected.title || '');
    setSharedDescription(selected.description || '');
    setPerPlatform({});
  }, [selected]);

  const connectedChannels = useMemo(
    () => (Array.isArray(youtubeAccounts) ? youtubeAccounts : [])
      .filter((account) => account && account.status === 'CONNECTED' && account.id),
    [youtubeAccounts],
  );
  // Direct YouTube is offered when the server is configured for it. Once it is,
  // a channel must be connected and chosen: the adapter class existing is not
  // the same as this deployment being able to upload.
  const youtubeDirect = Boolean(youtubeConfig?.configured);
  const youtubeReady = !youtubeDirect || connectedChannels.length > 0;

  useEffect(() => {
    if (!connectedChannels.length) {
      setYoutubeAccountId('');
      return;
    }
    setYoutubeAccountId((current) => (
      connectedChannels.some((account) => account.id === current)
        ? current
        : connectedChannels[0].id
    ));
  }, [connectedChannels]);

  const togglePlatform = (next) => {
    setPlatforms(next);
    setPerPlatform((current) => {
      const seeded = {};
      next.forEach((value) => {
        seeded[value] = current[value] || {
          title: sharedTitle,
          description: sharedDescription,
        };
      });
      return seeded;
    });
  };

  const switchCaptionMode = (mode) => {
    setCaptionMode(mode);
    if (mode === 'per-platform') {
      setPerPlatform((current) => {
        const seeded = { ...current };
        platforms.forEach((value) => {
          if (!seeded[value]) seeded[value] = { title: sharedTitle, description: sharedDescription };
        });
        return seeded;
      });
    }
  };

  const buildPayload = useCallback(() => {
    if (!selected) throw new Error('Choose a clip to publish.');
    if (!platforms.length) throw new Error('Choose at least one destination.');
    if (platforms.includes('youtube') && youtubeDirect) {
      if (!youtubeAccountId) {
        throw new Error('Connect a YouTube channel in Connected accounts before choosing YouTube.');
      }
      if (!connectedChannels.some((account) => account.id === youtubeAccountId)) {
        throw new Error('That YouTube channel is no longer connected. Reconnect it and try again.');
      }
    }
    const payload = {
      job_id: selected.job_id,
      clip_index: selected.clip_index,
      platforms,
      timezone: timeZone,
    };
    if (platforms.includes('youtube')) {
      if (youtubeDirect && youtubeAccountId) payload.youtube_account_id = youtubeAccountId;
      payload.youtube = { privacy_status: privacy, made_for_kids: madeForKids };
    }
    if (when === 'review') {
      const iso = fromDateTimeLocal(scheduledLocal);
      if (!iso) throw new Error('Pick a valid date and time to hold this publish.');
      if (new Date(iso).getTime() < Date.now() - 60000) {
        throw new Error('That time is in the past. Pick a later one.');
      }
      payload.scheduled_at = iso;
    }
    if (captionMode === 'shared') {
      if (sharedTitle.trim()) payload.title = sharedTitle.trim();
      if (sharedDescription.trim()) payload.description = sharedDescription.trim();
    } else {
      const captions = {};
      platforms.forEach((value) => {
        const entry = perPlatform[value] || {};
        const title = String(entry.title || '').trim();
        const description = String(entry.description || '').trim();
        if (title || description) captions[value] = { title, description };
      });
      if (Object.keys(captions).length) payload.captions = captions;
    }
    return payload;
  }, [captionMode, connectedChannels, madeForKids, perPlatform, platforms, privacy,
      scheduledLocal, selected, sharedDescription, sharedTitle, timeZone, when,
      youtubeAccountId, youtubeDirect]);

  const submit = async () => {
    setFieldError('');
    setNotice(null);
    let payload;
    try {
      payload = buildPayload();
    } catch (err) {
      setFieldError(err.message);
      return;
    }

    const fingerprint = JSON.stringify(payload);
    if (attempt.current.body !== fingerprint) {
      const random = typeof crypto !== 'undefined' && crypto.randomUUID
        ? crypto.randomUUID()
        : `${Date.now()}-${Math.random().toString(36).slice(2)}`;
      attempt.current = { key: `pub-${random}`, body: fingerprint };
    }

    setSubmitting(true);
    try {
      const result = await createPublishJob(payload, attempt.current.key);
      attempt.current = { key: '', body: '' };
      setNotice({
        tone: 'ok',
        text: result?.created === false
          ? 'That publish was already queued — this is the same job, not a second one.'
          : (when === 'review'
            ? `Held for review. It publishes on ${new Date(scheduledLocal).toLocaleString()}.`
            : 'Queued. The publisher will pick it up shortly.'),
        job: result?.job || null,
      });
      onQueued?.(result?.job || null);
    } catch (err) {
      setNotice({ tone: 'error', text: errorMessage(err, 'Could not queue this publish.') });
    } finally {
      setSubmitting(false);
    }
  };

  // YouTube is offered only when a channel can actually publish: with direct
  // OAuth configured but no channel connected, the chip would only produce a
  // failure after the fact.
  const offeredDestinations = useMemo(
    () => destinations.filter((value) => value !== 'youtube' || youtubeReady),
    [destinations, youtubeReady],
  );
  const platformChoices = destinationOptions(offeredDestinations);
  // "No adapter configured" is a deployment fact; a YouTube chip hidden for a
  // missing channel is a connection fact and gets its own notice below.
  const noDestinations = !destinations.length;
  const chosenChannel = connectedChannels.find((account) => account.id === youtubeAccountId) || null;

  return (
    <div className="grid gap-5 xl:grid-cols-[minmax(0,1.15fr)_minmax(0,1fr)]">
      {/* --- clip picker ------------------------------------------------- */}
      <section className="card min-w-0 self-start p-4 sm:p-5">
        <div className="mb-4 flex items-center justify-between gap-3">
          <h2 className="flex items-center gap-2 font-medium text-ink"><Film size={16} className="text-brass" /> Clip</h2>
          {projects?.length > 1 && (
            <select
              className="input-field max-w-[14rem] py-1.5 text-xs"
              value={projectId}
              onChange={(event) => setProjectId(event.target.value)}
              aria-label="Project"
            >
              {projects.map((project) => (
                <option key={project.job_id} value={project.job_id}>
                  {project.title || project.job_id.slice(0, 8)}
                </option>
              ))}
            </select>
          )}
        </div>

        {clips === null && !available.length ? (
          <div className="flex justify-center py-12" role="status" aria-live="polite">
            <Loader2 size={20} className="animate-spin text-brass" />
          </div>
        ) : clipsError ? (
          <EmptyState
            icon={AlertCircle}
            title="Could not load your clips"
            detail={clipsError}
            action={<button className="btn-quiet px-3 py-2 text-xs" onClick={() => setReloadToken((value) => value + 1)}><RefreshCw size={13} /> Try again</button>}
          />
        ) : !available.length ? (
          <EmptyState
            icon={Film}
            title="No approved clips yet"
            detail={authMissing
              ? 'Sign in to load your saved clips — publishing state belongs to your account.'
              : 'Only approved clips can be published. Generate clips, approve one, and it appears here.'}
            action={authMissing && onNeedSignIn
              ? <button className="btn-quiet px-3 py-2 text-xs" onClick={onNeedSignIn}>Sign in</button>
              : null}
          />
        ) : (
          <div className="grid gap-4 sm:grid-cols-[minmax(0,1fr)_minmax(0,13rem)]">
            <div className="max-h-[22rem] space-y-2 overflow-y-auto custom-scrollbar pr-1" role="radiogroup" aria-label="Approved clips">
              {available.map((clip) => {
                const key = clipKey(clip);
                const active = key === selectedKey;
                return (
                  <button
                    key={key}
                    type="button"
                    role="radio"
                    aria-checked={active}
                    onClick={() => setSelectedKey(key)}
                    className={`flex w-full items-center gap-3 rounded-input border p-2.5 text-left transition-colors ${
                      active ? 'border-brass bg-paper3' : 'border-rule bg-paper/40 hover:border-rule2'
                    }`}
                  >
                    <span className="relative block h-12 w-9 shrink-0 overflow-hidden rounded-[6px] bg-black">
                      {clip.thumbnail_url ? (
                        <img src={getApiUrl(clip.thumbnail_url)} alt="" className="h-full w-full object-cover" />
                      ) : (
                        <span className="flex h-full w-full items-center justify-center text-muted"><Film size={14} /></span>
                      )}
                    </span>
                    <span className="min-w-0 flex-1">
                      <span className="block truncate text-sm text-ink">{clip.title || `Clip ${clip.clip_index + 1}`}</span>
                      <span className="readout mt-0.5 block truncate">
                        {clip.job_id.slice(0, 8)} · clip {clip.clip_index + 1}
                        {clip.bytes ? ` · ${formatBytes(clip.bytes)}` : ''}
                      </span>
                    </span>
                    {active && <Check size={15} className="shrink-0 text-brass" aria-hidden="true" />}
                  </button>
                );
              })}
            </div>

            <div className="min-w-0">
              <div className="aspect-[9/16] overflow-hidden rounded-input border border-rule bg-black">
                {selected?.video_url ? (
                  <video
                    key={selected.video_url}
                    src={getApiUrl(selected.video_url)}
                    controls
                    playsInline
                    preload="metadata"
                    className="h-full w-full object-contain"
                  />
                ) : (
                  <div className="flex h-full items-center justify-center text-muted"><Film size={20} /></div>
                )}
              </div>
              <p className="mt-2 flex items-center gap-1.5 text-[11px] text-ok">
                <ShieldCheck size={12} /> Approved for publishing
              </p>
            </div>
          </div>
        )}
      </section>

      {/* --- destinations, captions, timing ------------------------------ */}
      <section className="card min-w-0 space-y-6 p-4 sm:p-5">
        <div>
          <h2 className="mb-3 flex items-center gap-2 font-medium text-ink"><Send size={16} className="text-brass" /> Destinations</h2>
          {noDestinations ? (
            <p className="rounded-input border border-rule bg-paper/60 p-3 text-xs text-warn">
              No publishing adapter is configured on this deployment, so nothing can be queued yet.
            </p>
          ) : (
            <SegmentedControl
              multi
              options={platformChoices}
              value={platforms}
              onChange={togglePlatform}
              columns={3}
              size="sm"
            />
          )}
          <p className="mt-2 text-[11px] leading-relaxed text-muted">
            Each destination gets its own job target, its own attempts and its own result. Only adapters this
            backend actually implements are listed.
          </p>

          {youtubeDirect && !youtubeReady && (
            <div className="mt-3 rounded-input border border-warn/30 bg-warn/10 p-3 text-xs leading-relaxed text-warn">
              <p className="flex items-center gap-1.5 font-medium">
                <AlertCircle size={13} /> YouTube needs a connected channel
              </p>
              <p className="mt-1 text-warn/90">
                Direct YouTube publishing is configured, but no channel is connected. Connect one to
                upload with the official API; every other destination keeps working.
              </p>
              {onNeedAccounts && (
                <button className="btn-quiet mt-2 px-3 py-1.5 text-xs" onClick={onNeedAccounts}>
                  <Youtube size={12} /> Connected accounts
                </button>
              )}
            </div>
          )}

          {youtubeDirect && youtubeReady && platforms.includes('youtube') && (
            <div className="mt-3 space-y-3 rounded-input border border-rule bg-paper/40 p-3">
              <label className="block text-[11px] text-muted">
                YouTube channel
                <select
                  className="input-field mt-1 py-2 text-xs"
                  value={youtubeAccountId}
                  onChange={(event) => setYoutubeAccountId(event.target.value)}
                >
                  {connectedChannels.map((account) => (
                    <option key={account.id} value={account.id}>
                      {account.channel_title || account.channel_id}
                    </option>
                  ))}
                </select>
                <span className="readout mt-1 block truncate">
                  {chosenChannel?.channel_id || ''}
                </span>
              </label>
              <label className="block text-[11px] text-muted">
                Privacy
                <select
                  className="input-field mt-1 py-2 text-xs"
                  value={privacy}
                  onChange={(event) => setPrivacy(event.target.value)}
                >
                  <option value="private">private — only you can see it</option>
                  <option value="unlisted">unlisted — anyone with the link</option>
                  <option value="public">public — listed on the channel</option>
                </select>
              </label>
              <label className="flex items-start gap-2 text-[11px] leading-relaxed text-muted">
                <input
                  type="checkbox"
                  className="mt-0.5"
                  checked={madeForKids}
                  onChange={(event) => setMadeForKids(event.target.checked)}
                />
                Made for kids (YouTube requires this to be declared)
              </label>
            </div>
          )}
        </div>

        <div>
          <div className="mb-3 flex items-center justify-between gap-3">
            <h2 className="flex items-center gap-2 font-medium text-ink"><Link2 size={16} className="text-brass" /> Caption</h2>
            <div className="w-[15rem]">
              <SegmentedControl
                options={[{ value: 'shared', label: 'one caption' }, { value: 'per-platform', label: 'per platform' }]}
                value={captionMode}
                onChange={switchCaptionMode}
                columns={2}
                size="sm"
              />
            </div>
          </div>

          {captionMode === 'shared' ? (
            <div className="space-y-3">
              <label className="block text-xs text-muted">
                Title
                <input
                  className="input-field mt-1.5"
                  value={sharedTitle}
                  onChange={(event) => setSharedTitle(event.target.value)}
                  placeholder={selected?.title || 'Clip title'}
                  maxLength={200}
                />
              </label>
              <label className="block text-xs text-muted">
                Caption
                <textarea
                  className="input-field mt-1.5 min-h-[5.5rem] resize-y"
                  value={sharedDescription}
                  onChange={(event) => setSharedDescription(event.target.value)}
                  placeholder={selected?.description || 'What should the post say?'}
                  maxLength={5000}
                />
              </label>
            </div>
          ) : platforms.length ? (
            <div className="space-y-4">
              {platforms.map((value) => {
                const meta = destination(value);
                const entry = perPlatform[value] || { title: '', description: '' };
                return (
                  <div key={value} className="rounded-input border border-rule bg-paper/40 p-3">
                    <p className="mb-2 flex items-center gap-2 text-xs text-ink">
                      <meta.Icon size={13} /> {meta.label}
                    </p>
                    <label className="mb-2 block text-[11px] text-muted">
                      Title
                      <input
                        className="input-field mt-1 py-2 text-xs"
                        value={entry.title}
                        onChange={(event) => setPerPlatform((current) => ({
                          ...current, [value]: { ...entry, title: event.target.value },
                        }))}
                        placeholder="Title"
                        aria-label={`${meta.label} title`}
                        maxLength={200}
                      />
                    </label>
                    <label className="block text-[11px] text-muted">
                      Caption
                      <textarea
                        className="input-field mt-1 min-h-[3.5rem] resize-y py-2 text-xs"
                        value={entry.description}
                        onChange={(event) => setPerPlatform((current) => ({
                          ...current, [value]: { ...entry, description: event.target.value },
                        }))}
                        placeholder={`${meta.label} caption`}
                        aria-label={`${meta.label} caption`}
                        maxLength={5000}
                      />
                    </label>
                  </div>
                );
              })}
            </div>
          ) : (
            <p className="text-xs text-muted">Choose a destination to write its caption.</p>
          )}
        </div>

        <div>
          <h2 className="mb-3 flex items-center gap-2 font-medium text-ink"><Clock3 size={16} className="text-brass" /> Approval and timing</h2>
          <SegmentedControl
            options={[
              { value: 'direct', label: 'publish now', hint: 'queued immediately' },
              { value: 'review', label: 'hold for review', hint: 'waits for the time' },
            ]}
            value={when}
            onChange={setWhen}
            columns={2}
            size="sm"
          />
          {when === 'review' && (
            <label className="mt-3 block text-xs text-muted">
              <span className="flex items-center gap-1.5"><CalendarClock size={12} /> Publish at</span>
              <input
                type="datetime-local"
                className="input-field mt-1.5"
                value={scheduledLocal}
                onChange={(event) => setScheduledLocal(event.target.value)}
              />
              <span className="mt-1.5 block text-[11px] leading-relaxed text-muted">
                Times are in {timeZone}. Nothing leaves until that moment, and the job can be
                cancelled from the queue before then.
              </span>
            </label>
          )}
          <p className="mt-2 text-[11px] leading-relaxed text-muted">
            The clip approval itself is enforced by the backend: an unapproved clip is refused with a clear error.
          </p>
        </div>

        {fieldError && <p role="alert" className="text-xs text-danger">{fieldError}</p>}
        {notice && (
          <div
            role="status"
            className={`rounded-input border p-3 text-xs ${notice.tone === 'ok'
              ? 'border-ok/30 bg-ok/10 text-ok'
              : 'border-danger/30 bg-danger/10 text-danger'}`}
          >
            {notice.text}
          </div>
        )}

        <div className="flex flex-wrap items-center gap-3">
          <button
            type="button"
            className="btn-primary px-5 py-2.5 text-sm"
            onClick={submit}
            disabled={submitting || !selected || !platforms.length || noDestinations}
          >
            {submitting ? <Loader2 size={15} className="animate-spin" /> : <Send size={15} />}
            {when === 'review' ? 'Hold for review' : 'Publish now'}
          </button>
          <span className="text-[11px] text-muted">
            {platforms.length
              ? `${platforms.length} destination${platforms.length === 1 ? '' : 's'}`
              : 'No destination chosen'}
          </span>
        </div>
      </section>
    </div>
  );
}
