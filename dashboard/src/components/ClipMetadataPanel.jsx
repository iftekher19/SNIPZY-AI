import React, { useEffect, useMemo, useState } from 'react';
import { Check, Copy, Loader2, Pencil, RefreshCw, Save, Sparkles, X } from 'lucide-react';
import { apiFetch } from '../lib/api';
import { isWaitingStatus, useJobClipMetadata } from '../lib/clipMetadata';

// Per-clip SEO/AEO/GEO copy. PREVIEW ONLY: this panel reads and writes a
// sidecar file through /api/jobs/<id>/clip-metadata. It never posts anything,
// and none of these functions touch /api/social/post.
//
// The fetch and the poll loop live in lib/clipMetadata.js: one request per job,
// shared by every card, polling while any clip is still pending.

const TABS = [
    { id: 'youtube', label: 'YouTube Shorts', field: 'title' },
    { id: 'tiktok', label: 'TikTok', field: 'caption' },
    { id: 'instagram', label: 'Instagram Reels', field: 'caption' },
];

const STATUS_LABEL = {
    pending: 'waiting for metadata',
    processing: 'generating…',
    generating: 'generating…',
    generated: 'AI generated',
    heuristic: 'legacy offline draft',
    failed: 'generation failed',
    edited: 'your edit',
};

function statusTone(status) {
    if (status === 'generated' || status === 'edited') return 'text-ok';
    if (status === 'failed') return 'text-danger';
    if (status === 'processing' || status === 'generating' || status === 'pending') return 'text-brass';
    return 'text-muted';
}

function platformCopy(record, tab) {
    const block = (record?.platforms || {})[tab] || {};
    return {
        title: block.title || '',
        description: block.description || '',
        caption: block.caption || '',
        hashtags: block.hashtags || [],
    };
}

function copyText(record) {
    if (!record) return '';
    const yt = platformCopy(record, 'youtube');
    const lines = [yt.title, '', yt.description, '', yt.hashtags.join(' ')];
    for (const name of ['tiktok', 'instagram']) {
        const block = platformCopy(record, name);
        if (!block.caption) continue;
        lines.push('', name.toUpperCase(), block.caption, block.hashtags.join(' '));
    }
    return lines.join('\n').trim();
}

// A clip's identity everywhere else: its render index. `render_index` arrives as
// a number, a numeric string or nothing at all depending on the job file.
function clipIndexFor(clip, fallback) {
    const raw = clip?.render_index;
    if (raw !== null && raw !== undefined && Number.isFinite(Number(raw))) return Number(raw);
    return Number.isInteger(fallback) ? fallback : Number(fallback) || 0;
}

export default function ClipMetadataPanel({ jobId, clip, index, onRecordChange }) {
    const clipIndex = clipIndexFor(clip, index);
    const { records, loading, error: loadError, refresh, setRecord } = useJobClipMetadata(jobId);

    const [tab, setTab] = useState('youtube');
    const [editing, setEditing] = useState(false);
    const [draft, setDraft] = useState({ title: '', description: '', caption: '', hashtags: '' });
    const [saving, setSaving] = useState(false);
    const [switchingTitle, setSwitchingTitle] = useState('');
    const [regenerating, setRegenerating] = useState(false);
    const [actionError, setActionError] = useState('');
    const [copied, setCopied] = useState(false);

    const record = records.get(clipIndex) || null;

    useEffect(() => {
        onRecordChange?.(record);
    }, [record, onRecordChange]);

    useEffect(() => {
        setEditing(false);
        setActionError('');
    }, [jobId, clipIndex]);

    const active = useMemo(() => platformCopy(record, tab), [record, tab]);
    const draftFields = TABS.find((item) => item.id === tab);

    const status = record?.metadata_status || 'pending';
    const waiting = isWaitingStatus(status) && !record?.error;
    const summary = record?.aeo?.summary || '';
    const keywords = record?.seo?.primary_keywords || [];
    const secondaryKeywords = record?.seo?.secondary_keywords || [];
    const titleOptions = record?.title_options || [];
    const selectedTitle = record?.selected_title || platformCopy(record, 'youtube').title || '';
    const entities = record?.geo?.entities || [];
    const topics = record?.geo?.topics || [];
    const geoContext = record?.geo?.context || '';
    const empty = !active.title && !active.caption && !active.description;
    const failure = record?.error || '';
    const error = actionError || (loadError ? 'Metadata is not available for this clip right now.' : '');

    const startEditing = () => {
        setDraft({
            title: active.title,
            description: active.description,
            caption: active.caption,
            hashtags: active.hashtags.join(' '),
        });
        setEditing(true);
    };

    const save = async () => {
        setSaving(true);
        setActionError('');
        try {
            const block = { hashtags: draft.hashtags.split(/\s+/).filter(Boolean) };
            if (tab === 'youtube') {
                block.title = draft.title;
                block.description = draft.description;
            } else {
                block.caption = draft.caption;
            }
            const res = await apiFetch(
                `/api/jobs/${encodeURIComponent(jobId)}/clip-metadata/${clipIndex}`,
                { method: 'PUT', headers: { 'Content-Type': 'application/json' },
                  body: JSON.stringify({ platforms: { [tab]: block } }) },
            );
            const body = await res.json().catch(() => ({}));
            if (!res.ok) throw new Error(body.detail || `HTTP ${res.status}`);
            setRecord(body.clip);
            setEditing(false);
        } catch (err) {
            setActionError(err.message || 'Could not save this metadata.');
        } finally {
            setSaving(false);
        }
    };

    // Picking one of the generated titles is a save of the YouTube title, so it
    // survives a refresh exactly like a typed edit does.
    const selectTitle = async (option) => {
        if (!option || option === selectedTitle || switchingTitle) return;
        setSwitchingTitle(option);
        setActionError('');
        try {
            const res = await apiFetch(
                `/api/jobs/${encodeURIComponent(jobId)}/clip-metadata/${clipIndex}`,
                { method: 'PUT', headers: { 'Content-Type': 'application/json' },
                  body: JSON.stringify({ selected_title: option }) },
            );
            const body = await res.json().catch(() => ({}));
            if (!res.ok) throw new Error(body.detail || `HTTP ${res.status}`);
            setRecord(body.clip);
        } catch (err) {
            setActionError(err.message || 'Could not switch the title.');
        } finally {
            setSwitchingTitle('');
        }
    };

    const regenerate = async () => {
        if (!['pending', 'failed'].includes(status)) return;
        setRegenerating(true);
        setActionError('');
        try {
            const res = await apiFetch(
                `/api/jobs/${encodeURIComponent(jobId)}/clip-metadata/${clipIndex}/regenerate`,
                { method: 'POST', headers: { 'Content-Type': 'application/json' },
                  body: JSON.stringify({}) },
            );
            const body = await res.json().catch(() => ({}));
            if (!res.ok) throw new Error(body.detail || `HTTP ${res.status}`);
            setRecord(body.clip);
            setEditing(false);
            if (body.warning) {
                const state = body.clip?.metadata_status === 'pending' ? 'pending' : 'failed';
                setActionError(`Metadata is ${state}: ${body.warning}`);
            }
        } catch (err) {
            setActionError(err.message || 'Regenerating failed.');
        } finally {
            setRegenerating(false);
        }
    };

    const copyAll = async () => {
        try {
            await navigator.clipboard.writeText(copyText(record));
            setCopied(true);
            setTimeout(() => setCopied(false), 1500);
        } catch (_) {
            setActionError('Clipboard is blocked in this browser. Select the text instead.');
        }
    };

    return (
        <div className="mb-4 rounded-input border border-rule bg-paper p-3">
            <div className="flex items-center justify-between gap-2 mb-2">
                <span className="eyebrow">SEO / AEO / GEO</span>
                <span className={`readout ${statusTone(status)}`}>{STATUS_LABEL[status] || status}</span>
            </div>

            <div className="flex flex-wrap gap-1 mb-2">
                {TABS.map((item) => (
                    <button
                        key={item.id}
                        onClick={() => { setTab(item.id); setEditing(false); }}
                        className={`readout px-2 py-1 rounded-full border transition-colors ${
                            tab === item.id
                                ? 'border-brass text-brass bg-brass/10'
                                : 'border-rule text-muted hover:text-ink2'
                        }`}
                    >
                        {item.label}
                    </button>
                ))}
            </div>

            {failure && (
                <p className="mb-2 text-[11px] leading-snug text-danger break-words">
                    This clip's metadata failed: {failure}
                </p>
            )}
            {error && (
                <p className="mb-2 text-[11px] leading-snug text-danger">{error}</p>
            )}

            {loading && !record ? (
                <p className="flex items-center gap-2 py-3 text-xs text-muted">
                    <Loader2 size={14} className="animate-spin" /> loading metadata…
                </p>
            ) : editing ? (
                <div className="space-y-2">
                    <label className="block">
                        <span className="eyebrow">{draftFields.field === 'title' ? 'TITLE' : 'CAPTION'}</span>
                        <textarea
                            value={draftFields.field === 'title' ? draft.title : draft.caption}
                            onChange={(event) => setDraft((current) => ({
                                ...current,
                                [draftFields.field === 'title' ? 'title' : 'caption']: event.target.value,
                            }))}
                            rows={2}
                            className="mt-1 w-full rounded-input border border-rule bg-paper2 px-2 py-1.5 text-xs text-ink"
                        />
                    </label>
                    {tab === 'youtube' && (
                        <label className="block">
                            <span className="eyebrow">DESCRIPTION</span>
                            <textarea
                                value={draft.description}
                                onChange={(event) => setDraft((current) => ({
                                    ...current, description: event.target.value,
                                }))}
                                rows={4}
                                className="mt-1 w-full rounded-input border border-rule bg-paper2 px-2 py-1.5 text-xs text-ink"
                            />
                        </label>
                    )}
                    <label className="block">
                        <span className="eyebrow">HASHTAGS</span>
                        <input
                            value={draft.hashtags}
                            onChange={(event) => setDraft((current) => ({
                                ...current, hashtags: event.target.value,
                            }))}
                            className="mt-1 w-full rounded-input border border-rule bg-paper2 px-2 py-1.5 text-xs text-ink"
                        />
                    </label>
                    <div className="flex gap-2">
                        <button
                            onClick={save}
                            disabled={saving}
                            className="btn-primary flex items-center gap-1 px-3 py-1.5 text-[11px]"
                        >
                            {saving ? <Loader2 size={13} className="animate-spin" /> : <Save size={13} />}
                            {saving ? 'saving…' : 'save changes'}
                        </button>
                        <button
                            onClick={() => setEditing(false)}
                            className="btn-quiet flex items-center gap-1 px-3 py-1.5 text-[11px]"
                        >
                            <X size={13} /> cancel
                        </button>
                    </div>
                </div>
            ) : (
                <div className="space-y-2">
                    {empty ? (
                        <div className="flex flex-wrap items-center gap-2 py-2">
                            <p className="text-xs text-muted">
                                {waiting
                                    ? 'Writing the title, caption and hashtags for this clip…'
                                    : status === 'failed'
                                        ? 'No copy for this clip: generation failed. Retry it below.'
                                        : 'No copy written yet for this clip.'}
                            </p>
                            <button
                                onClick={() => refresh()}
                                className="text-[11px] lowercase text-brass hover:underline"
                            >
                                check again
                            </button>
                        </div>
                    ) : (
                        <>
                            <div>
                                <span className="eyebrow">{tab === 'youtube' ? 'TITLE' : 'CAPTION'}</span>
                                <p className="mt-0.5 text-xs leading-snug text-ink break-words">
                                    {tab === 'youtube' ? active.title : active.caption}
                                </p>
                            </div>
                            {tab === 'youtube' && active.description && (
                                <div>
                                    <span className="eyebrow">DESCRIPTION</span>
                                    <p className="mt-0.5 text-[11px] leading-snug text-ink2 break-words">
                                        {active.description}
                                    </p>
                                </div>
                            )}
                            {active.hashtags.length > 0 && (
                                <div>
                                    <span className="eyebrow">HASHTAGS</span>
                                    <p className="mt-0.5 text-[11px] leading-snug text-brass break-words">
                                        {active.hashtags.join(' ')}
                                    </p>
                                </div>
                            )}
                        </>
                    )}

                    {titleOptions.length > 0 && (
                        <div>
                            <span className="eyebrow">TITLE OPTIONS · PICK ONE</span>
                            <div className="mt-1 space-y-1">
                                {titleOptions.map((option) => {
                                    const chosen = option === selectedTitle;
                                    return (
                                        <button
                                            key={option}
                                            onClick={() => selectTitle(option)}
                                            disabled={Boolean(switchingTitle)}
                                            title={chosen ? 'this title is in use' : 'use this title'}
                                            className={`w-full flex items-start gap-1.5 rounded-input border px-2 py-1 text-left text-[11px] leading-snug transition-colors disabled:opacity-60 ${
                                                chosen
                                                    ? 'border-brass text-ink bg-brass/10'
                                                    : 'border-rule text-ink2 hover:border-brass/60 hover:text-ink'
                                            }`}
                                        >
                                            {chosen
                                                ? <Check size={12} className="mt-0.5 shrink-0 text-brass" />
                                                : switchingTitle === option
                                                    ? <Loader2 size={12} className="mt-0.5 shrink-0 animate-spin text-brass" />
                                                    : <span className="mt-0.5 shrink-0 w-3 text-center text-muted">·</span>}
                                            <span className="break-words">{option}</span>
                                        </button>
                                    );
                                })}
                            </div>
                        </div>
                    )}

                    {(summary || keywords.length > 0 || secondaryKeywords.length > 0
                        || entities.length > 0 || topics.length > 0 || geoContext) && (
                        <dl className="space-y-1.5 rounded-input border border-rule bg-paper2 p-2 text-[11px] leading-snug">
                            {keywords.length > 0 && (
                                <div>
                                    <dt className="eyebrow">PRIMARY KEYWORDS</dt>
                                    <dd className="text-ink2">{keywords.join(', ')}</dd>
                                </div>
                            )}
                            {secondaryKeywords.length > 0 && (
                                <div>
                                    <dt className="eyebrow">SECONDARY KEYWORDS</dt>
                                    <dd className="text-ink2">{secondaryKeywords.join(', ')}</dd>
                                </div>
                            )}
                            {summary && (
                                <div>
                                    <dt className="eyebrow">AEO SUMMARY</dt>
                                    <dd className="text-ink2">{summary}</dd>
                                </div>
                            )}
                            {geoContext && (
                                <div>
                                    <dt className="eyebrow">GEO CONTEXT</dt>
                                    <dd className="text-ink2">{geoContext}</dd>
                                </div>
                            )}
                            {entities.length > 0 && (
                                <div>
                                    <dt className="eyebrow">ENTITIES</dt>
                                    <dd className="text-ink2">{entities.join(', ')}</dd>
                                </div>
                            )}
                            {topics.length > 0 && (
                                <div>
                                    <dt className="eyebrow">TOPICS</dt>
                                    <dd className="text-ink2">{topics.join(', ')}</dd>
                                </div>
                            )}
                        </dl>
                    )}

                    <div className="flex flex-wrap gap-2 pt-1">
                        <button
                            onClick={startEditing}
                            disabled={empty}
                            className="btn-quiet flex items-center gap-1 px-2.5 py-1.5 text-[11px] disabled:opacity-45"
                        >
                            <Pencil size={12} /> edit
                        </button>
                        {['pending', 'failed'].includes(status) && (
                            <button
                                onClick={regenerate}
                                disabled={regenerating}
                                className="btn-quiet flex items-center gap-1 px-2.5 py-1.5 text-[11px] disabled:opacity-45"
                            >
                                {regenerating
                                    ? <Loader2 size={12} className="animate-spin" />
                                    : <RefreshCw size={12} />}
                                {regenerating ? 'retrying…' : 'retry metadata'}
                            </button>
                        )}
                        <button
                            onClick={copyAll}
                            disabled={empty}
                            className="btn-quiet flex items-center gap-1 px-2.5 py-1.5 text-[11px] disabled:opacity-45"
                        >
                            {copied ? <Check size={12} className="text-ok" /> : <Copy size={12} />}
                            {copied ? 'copied' : 'copy all'}
                        </button>
                        <span className="ml-auto flex items-center gap-1 text-[10px] lowercase text-muted">
                            <Sparkles size={10} /> preview only, nothing is posted
                        </span>
                    </div>
                </div>
            )}
        </div>
    );
}
