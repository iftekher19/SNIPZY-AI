import React, { useState, useEffect, useRef } from 'react';
import { Link2, Upload, FileVideo, X, Info, Loader2, ChevronDown, Crop } from 'lucide-react';
import { track } from '../lib/analytics';
import { getApiUrl } from '../config';
import { apiFetch } from '../lib/api';
import SourceCost from './SourceCost';
import { useAuth } from '../contexts/AuthContext';
import { FREE_CLIPS_PER_VIDEO, FREE_CLIPS_QUIET, MAX_CLIPS_PER_VIDEO } from '../lib/clipProgress';

const SUPPORTED_PLATFORMS = [
    'YouTube', 'Vimeo', 'TikTok', 'X / Twitter', 'Twitch', 'Kick',
    'Facebook', 'Instagram', 'Dailymotion', 'Reddit', 'Streamable',
];

// Mirrors the server's MIN_SOURCE_SECONDS: shorter sources are rejected with a
// 400 after the whole file was uploaded. Checking the duration in the browser
// says so the moment the file is picked (a 27 s upload used to end in a bare
// "That run failed").
const MIN_SOURCE_SECONDS = 45;

// Duration of a local video file in seconds, or null when the browser cannot
// read it (unsupported codec): then the server stays the judge.
const readVideoDuration = (file) => new Promise((resolve) => {
    try {
        const url = URL.createObjectURL(file);
        const v = document.createElement('video');
        v.preload = 'metadata';
        const done = (d) => { URL.revokeObjectURL(url); resolve(d); };
        v.onloadedmetadata = () => done(Number.isFinite(v.duration) ? v.duration : null);
        v.onerror = () => done(null);
        setTimeout(() => done(null), 8000);
        v.src = url;
    } catch { resolve(null); }
});

const formatDuration = (seconds) => {
    if (!Number.isFinite(seconds) || seconds < 0) return 'Duration unavailable';
    const total = Math.floor(seconds);
    return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, '0')}`;
};

export default function MediaInput({ onProcess, isProcessing }) {
    const { plan } = useAuth();
    const [youtubeUrlEnabled, setYoutubeUrlEnabled] = useState(true);
    // File upload is the primary path; the link is secondary.
    const [mode, setMode] = useState('file'); // 'file' | 'url'
    const [url, setUrl] = useState('');
    const [sourceInfo, setSourceInfo] = useState(null);
    const [inspectedUrl, setInspectedUrl] = useState('');
    const [inspectingSource, setInspectingSource] = useState(false);
    const [sourceError, setSourceError] = useState('');
    const [file, setFile] = useState(null);
    const [fileSeconds, setFileSeconds] = useState(null);
    const fileTooShort = fileSeconds != null && fileSeconds < MIN_SOURCE_SECONDS;
    const [acknowledged, setAcknowledged] = useState(false);
    // {start, end} in seconds when the user picked a stretch under the cost line.
    const [range, setRange] = useState(null);
    const [outputFormat, setOutputFormat] = useState('vertical'); // vertical | horizontal | square
    const [showInfo, setShowInfo] = useState(false);
    // Advanced generation controls — empty string means "let the AI decide",
    // which keeps the default pipeline behavior untouched.
    const [showAdvanced, setShowAdvanced] = useState(false);
    const [targetClips, setTargetClips] = useState(() => {
        try { return localStorage.getItem('snipzy_default_target_clips') || ''; } catch { return ''; }
    });
    const [clipMinSeconds, setClipMinSeconds] = useState(() => {
        try { return localStorage.getItem('snipzy_default_clip_min_seconds') || '30'; } catch { return '30'; }
    });
    const [clipMaxSeconds, setClipMaxSeconds] = useState(() => {
        try { return localStorage.getItem('snipzy_default_clip_max_seconds') || '60'; } catch { return '60'; }
    });
    // Auto-hook: burn the AI hook text into every clip. On by default; the
    // choice persists so turning it off sticks across sessions.
    const [autoHook, setAutoHook] = useState(() => {
        try { return localStorage.getItem('os_auto_hook') !== '0'; } catch { return true; }
    });
    const [autoHookStyle, setAutoHookStyle] = useState(() => {
        // v2 key: the default became 'pill'; an old saved 'classic' was just the old default.
        try { return localStorage.getItem('os_auto_hook_style_v2') || 'pill'; } catch { return 'pill'; }
    });
    // Streamer layout mode: OFF by default and never remembered — the feature
    // is opt-in per submission, and an ordinary video must never get the
    // facecam/gameplay treatment by accident.
    const [streamerMode, setStreamerMode] = useState(false);
    const [streamerComposition, setStreamerComposition] = useState('auto');
    const [streamerRatio, setStreamerRatio] = useState(0.33);
    const [manualFacecam, setManualFacecam] = useState({ x: 0, y: 0, width: 0.3, height: 0.3 });
    const [manualContent, setManualContent] = useState({ x: 0.3, y: 0, width: 0.7, height: 1 });
    const [streamerPreview, setStreamerPreview] = useState(null);
    const [streamerBusy, setStreamerBusy] = useState(false);
    const [streamerError, setStreamerError] = useState('');
    // Layout: 'auto' lets the AI pick per video (server default); the others
    // force one on so a podcast host who knows what they uploaded doesn't
    // depend on the detector, and 'none' keeps the plain single crop.
    const [layout, setLayout] = useState(() => {
        try { return localStorage.getItem('os_layout') || 'auto'; } catch { return 'auto'; }
    });
    const infoRef = useRef(null);

    const inspectSource = async () => {
        const submittedUrl = url.trim();
        if (!submittedUrl || inspectingSource) return;
        setInspectingSource(true);
        setSourceInfo(null);
        setInspectedUrl('');
        setSourceError('');
        try {
            const response = await apiFetch('/api/source/inspect', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ url: submittedUrl }),
            });
            const data = await response.json().catch(() => ({}));
            if (!response.ok) {
                throw new Error(typeof data.detail === 'string' ? data.detail : 'Could not inspect this link.');
            }
            setSourceInfo(data);
            setInspectedUrl(submittedUrl);
            if (data.processing_eligible === false) {
                setSourceError(`This source is shorter than the ${data.minimum_duration_seconds}s minimum.`);
            }
        } catch (error) {
            setSourceError(error instanceof Error ? error.message : 'Could not inspect this link.');
        } finally {
            setInspectingSource(false);
        }
    };

    // Close the compatibility popover on any outside click.
    useEffect(() => {
        if (!showInfo) return;
        const onClick = (e) => {
            if (infoRef.current && !infoRef.current.contains(e.target)) setShowInfo(false);
        };
        document.addEventListener('mousedown', onClick);
        return () => document.removeEventListener('mousedown', onClick);
    }, [showInfo]);

    useEffect(() => {
        let cancelled = false;
        setFileSeconds(null);
        if (!file) return undefined;
        readVideoDuration(file).then((d) => {
            if (cancelled) return;
            setFileSeconds(d);
            if (d != null && d < MIN_SOURCE_SECONDS) {
                track('SourceTooShort', { props: { seconds: String(Math.round(d)) } });
            }
        });
        return () => { cancelled = true; };
    }, [file]);

    useEffect(() => {
        fetch(getApiUrl('/api/config'))
            .then((r) => r.ok ? r.json() : null)
            .then((cfg) => {
                if (cfg && cfg.youtubeUrlEnabled === false) {
                    setYoutubeUrlEnabled(false);
                    setMode('file');
                }
            })
            .catch(() => {});
    }, []);

    // A link pasted in the landing hero: preload it here so the user picks up
    // where they left off. Not auto-submitted — the rights attestation below
    // has to be ticked by the user.
    useEffect(() => {
        let pending = null;
        try {
            pending = localStorage.getItem('os_pending_url');
            if (pending) localStorage.removeItem('os_pending_url');
        } catch { /* ignore */ }
        if (pending) {
            setMode('url');
            setUrl(pending);
        }
    }, []);

    // Keep the proposed webcam rectangle editable. Face coordinates alone are
    // only a starting estimate; the user confirms both source regions before
    // an uncertain detector result can drive the render.
    const manualRegions = () => {
        return { facecam: manualFacecam, content: manualContent };
    };

    const previewUrl = (() => {
        if (!streamerPreview?.session_id) return null;
        const params = new URLSearchParams({
            mode: streamerComposition === 'manual' ? 'manual' : streamerComposition,
            cam_ratio: String(streamerRatio),
        });
        if (streamerComposition === 'manual') {
            const regions = manualRegions();
            params.set('facecam', JSON.stringify(regions.facecam));
            params.set('content', JSON.stringify(regions.content));
        }
        return getApiUrl(`/api/streamer/preview/${streamerPreview.session_id}?${params.toString()}`);
    })();

    const detectStreamerLayout = async () => {
        if (!file || streamerBusy) return;
        setStreamerBusy(true);
        setStreamerError('');
        try {
            const body = new FormData();
            body.append('file', file);
            const res = await apiFetch('/api/streamer/detect', { method: 'POST', body });
            const data = await res.json().catch(() => ({}));
            if (!res.ok) {
                throw new Error(typeof data.detail === 'string' ? data.detail : 'Could not analyse this video.');
            }
            setStreamerPreview(data);
            if (data.detection?.facecam) {
                setManualFacecam(data.detection.facecam);
                if (data.detection.main_content) setManualContent(data.detection.main_content);
            }
            if (data.detection && Number.isFinite(Number(data.detection?.facecam?.height))) {
                setStreamerRatio(Math.min(0.45, Math.max(0.2, Number(data.detection.facecam.height))));
            }
        } catch (error) {
            setStreamerError(error instanceof Error ? error.message : 'Could not analyse this video.');
        } finally {
            setStreamerBusy(false);
        }
    };

    const handleSubmit = (e) => {
        e.preventDefault();
        if (!acknowledged) return;
        if (mode === 'url' && (!sourceInfo || inspectedUrl !== url.trim()
            || sourceInfo.processing_eligible === false)) {
            setSourceError(sourceInfo?.processing_eligible === false
                ? `This source is shorter than the ${sourceInfo.minimum_duration_seconds}s minimum.`
                : 'Validate this video link before starting processing.');
            return;
        }
        const advanced = {
            targetClips: targetClips || null,
            clipMinSeconds: clipMinSeconds || null,
            clipMaxSeconds: clipMaxSeconds || null,
            autoHook,
            autoHookStyle,
            layout,
            sourceStart: range ? Math.round(range.start) : null,
            sourceEnd: range ? Math.round(range.end) : null,
            // Sent only while the mode is on, so an ordinary submission keeps
            // the exact request it made before this feature existed.
            ...(streamerMode ? {
                streamerLayoutMode: true,
                streamerComposition,
                streamerCamRatio: streamerComposition === 'manual' ? null : streamerRatio,
                ...(streamerComposition === 'manual' ? manualRegions() : {}),
            } : {}),
        };
        try {
            localStorage.setItem('os_auto_hook', autoHook ? '1' : '0');
            localStorage.setItem('os_auto_hook_style_v2', autoHookStyle);
            localStorage.setItem('os_layout', layout);
        } catch { /* ignore */ }
        if (mode === 'url' && url) {
            onProcess({ type: 'url', payload: url.trim(), acknowledged: true, outputFormat, ...advanced });
        } else if (mode === 'file' && file && !fileTooShort) {
            onProcess({ type: 'file', payload: file, acknowledged: true, outputFormat, ...advanced });
        }
    };

    const handleDrop = (e) => {
        e.preventDefault();
        if (e.dataTransfer.files && e.dataTransfer.files[0]) {
            setFile(e.dataTransfer.files[0]);
            setMode('file');
        }
    };

    return (
        <div className="card p-4 sm:p-6 animate-fade">
            <div className="flex gap-4 sm:gap-6 mb-6 border-b border-rule" data-tutorial="source-tabs">
                <button
                    onClick={() => setMode('file')}
                    className={`flex items-center gap-2 pb-3 px-1 -mb-px border-b-2 text-sm lowercase whitespace-nowrap transition-colors ${mode === 'file'
                        ? 'text-ink border-brass'
                        : 'text-muted border-transparent hover:text-ink2'
                        }`}
                >
                    <Upload size={16} className={`hidden sm:block ${mode === 'file' ? 'text-brass' : ''}`} />
                    Upload File
                </button>
                {youtubeUrlEnabled && (
                    <button
                        onClick={() => setMode('url')}
                        className={`flex items-center gap-2 pb-3 px-1 -mb-px border-b-2 text-sm lowercase whitespace-nowrap transition-colors ${mode === 'url'
                            ? 'text-ink border-brass'
                            : 'text-muted border-transparent hover:text-ink2'
                            }`}
                    >
                        <Link2 size={16} className={`hidden sm:block ${mode === 'url' ? 'text-brass' : ''}`} />
                        Video URL
                    </button>
                )}
            </div>

            <form onSubmit={handleSubmit}>
                {mode === 'url' ? (
                    <div className="space-y-4" data-tutorial="drop-zone">
                        <div className="relative">
                            <input
                                type="url"
                                value={url}
                                onChange={(e) => {
                                    setUrl(e.target.value);
                                    setSourceInfo(null);
                                    setInspectedUrl('');
                                    setSourceError('');
                                }}
                                placeholder="https://... paste a video link"
                                className="input-field pr-11"
                                required
                            />
                            <div className="absolute inset-y-0 right-2 flex items-center" ref={infoRef}>
                                <button
                                    type="button"
                                    onClick={() => setShowInfo((v) => !v)}
                                    aria-label="Supported platforms"
                                    className="p-1.5 text-muted hover:text-brass transition-colors"
                                >
                                    <Info size={16} />
                                </button>
                                {showInfo && (
                                    <div className="absolute right-0 top-full mt-2 w-64 z-20 card p-4 text-left animate-fade">
                                        <p className="eyebrow mb-2">Paste a link from</p>
                                        <div className="flex flex-wrap gap-1.5">
                                            {SUPPORTED_PLATFORMS.map((p) => (
                                                <span key={p} className="text-xs px-2 py-0.5 rounded-full bg-paper3 text-ink2">
                                                    {p}
                                                </span>
                                            ))}
                                        </div>
                                        <p className="text-xs text-muted mt-2.5 leading-relaxed">
                                            …and 1,000+ more sites. If a link has a public video, we can usually fetch it.
                                        </p>
                                    </div>
                                )}
                            </div>
                        </div>
                        <div className="flex flex-wrap items-center gap-3">
                            <button
                                type="button"
                                className="btn-secondary text-sm"
                                onClick={inspectSource}
                                disabled={!url.trim() || inspectingSource || isProcessing}
                            >
                                {inspectingSource ? <Loader2 size={15} className="animate-spin" /> : <Link2 size={15} />}
                                {inspectingSource ? 'Checking link…' : 'Validate link'}
                            </button>
                            {inspectedUrl === url.trim() && sourceInfo && sourceInfo.processing_eligible !== false && (
                                <span className="text-xs text-ok" role="status">Video link validated</span>
                            )}
                        </div>
                        {sourceError && (
                            <p className="text-xs text-danger" role="alert">{sourceError}</p>
                        )}
                        {inspectedUrl === url.trim() && sourceInfo && (
                            <div className="flex gap-4 rounded-card border border-rule bg-paper2 p-3 sm:p-4" aria-label="Source information preview">
                                {sourceInfo.thumbnail && (
                                    <img
                                        src={sourceInfo.thumbnail}
                                        alt=""
                                        referrerPolicy="no-referrer"
                                        className="w-28 sm:w-36 aspect-video shrink-0 rounded-input object-cover bg-paper3"
                                    />
                                )}
                                <div className="min-w-0 self-center">
                                    <p className="eyebrow mb-1">Source preview</p>
                                    <p className="text-sm font-medium text-ink break-words">{sourceInfo.title}</p>
                                    <p className="mt-1 text-xs text-muted">
                                        {sourceInfo.platform} · {formatDuration(sourceInfo.duration_seconds)}
                                    </p>
                                </div>
                            </div>
                        )}
                    </div>
                ) : (
                    <div
                        data-tutorial="drop-zone"
                        className={`border-2 border-dashed rounded-card p-6 sm:p-8 text-center transition-colors ${file ? 'border-brass' : 'border-rule2 hover:border-brass'
                            }`}
                        onDragOver={(e) => e.preventDefault()}
                        onDrop={handleDrop}
                    >
                        {file ? (
                            <div className="flex items-center justify-center gap-3 text-ok min-w-0">
                                <FileVideo size={18} className="shrink-0" />
                                <span className="font-medium truncate">{file.name}</span>
                                <button
                                    type="button"
                                    onClick={() => setFile(null)}
                                    className="p-1 text-muted hover:text-ink hover:bg-paper3 rounded-full transition-colors"
                                >
                                    <X size={16} />
                                </button>
                            </div>
                        ) : null}
                        {file && fileTooShort ? (
                            <p className="text-danger text-sm mt-3" role="alert">
                                This video is {Math.round(fileSeconds)}s long. Clip generation needs at least {MIN_SOURCE_SECONDS}s
                                of footage to cut from: it already is a short. Pick a longer video.
                            </p>
                        ) : null}
                        {!file && (
                            <label className="cursor-pointer block">
                                <input
                                    type="file"
                                    accept="video/*"
                                    onChange={(e) => setFile(e.target.files?.[0] || null)}
                                    className="hidden"
                                />
                                <Upload className="mx-auto mb-3 text-muted" size={18} />
                                <p className="text-ink2 lowercase">Click to upload or drag and drop</p>
                                <p className="readout mt-2">MP4, MOV up to 500MB · at least {MIN_SOURCE_SECONDS}s long</p>
                            </label>
                        )}
                    </div>
                )}

                <SourceCost
                    mode={mode}
                    url={url}
                    fileSeconds={fileSeconds}
                    range={range}
                    onRangeChange={setRange}
                />

                {/* Output format selector */}
                <div className="mt-5" data-tutorial="output-format">
                    <p className="eyebrow mb-2">Output format</p>
                    <div className="grid grid-cols-3 gap-2">
                        {[
                            { value: 'vertical', label: '9:16', hint: 'Shorts · Reels · TikTok', w: 18, h: 32 },
                            { value: 'square', label: '1:1', hint: 'Feed posts', w: 28, h: 28 },
                            { value: 'horizontal', label: '16:9', hint: 'Keep landscape · YouTube', w: 36, h: 20 },
                        ].map((f) => {
                            const active = outputFormat === f.value;
                            return (
                                <button
                                    key={f.value}
                                    type="button"
                                    onClick={() => setOutputFormat(f.value)}
                                    className={`py-3 px-2 rounded-input border flex flex-col items-center gap-2 transition-colors
                                        ${active ? 'border-[color:var(--color-accent)] text-ink' : 'border-rule2 text-muted hover:border-[color:var(--color-accent)]'}`}
                                >
                                    {/* Aspect-ratio glyph */}
                                    <span
                                        className="rounded-[3px] border-2 transition-colors"
                                        style={{
                                            width: `${f.w}px`,
                                            height: `${f.h}px`,
                                            borderColor: active ? 'var(--color-accent)' : 'var(--color-rule-2)',
                                            backgroundColor: active ? 'color-mix(in srgb, var(--color-accent) 22%, transparent)' : 'transparent',
                                        }}
                                    />
                                    <span className="block font-mono text-sm leading-none">{f.label}</span>
                                    <span className="block text-[11px] sm:text-[10px] leading-tight text-center text-muted">{f.hint}</span>
                                </button>
                            );
                        })}
                    </div>
                </div>

                {/* Streamer layout mode: opt-in, off by default. Only a
                    deliberate tick shows the composition controls. */}
                <div className="mt-5 rounded-card border border-rule2 p-4" data-tutorial="streamer-layout">
                    <label className="flex items-start gap-3 cursor-pointer select-none">
                        <input
                            type="checkbox"
                            checked={streamerMode}
                            onChange={(e) => {
                                setStreamerMode(e.target.checked);
                                setStreamerError('');
                            }}
                            className="mt-0.5 w-4 h-4 shrink-0 accent-[var(--color-accent)] cursor-pointer"
                        />
                        <span className="min-w-0">
                            <span className="flex items-center gap-1.5 text-sm text-ink">
                                <Crop size={15} className="text-brass" />
                                Streamer layout mode
                            </span>
                            <span className="mt-1 block text-[11px] leading-relaxed text-muted">
                                Automatically detect the streamer&apos;s facecam and the main gameplay/content area and
                                arrange them into a vertical 9:16 composition. Leave it off for normal clipping.
                            </span>
                        </span>
                    </label>

                    {streamerMode && (
                        <div className="mt-4 space-y-4 animate-fade">
                            <div>
                                <p className="eyebrow mb-1.5">composition</p>
                                <select
                                    value={streamerComposition}
                                    onChange={(e) => setStreamerComposition(e.target.value)}
                                    className="input-field text-sm"
                                    aria-label="streamer composition"
                                >
                                    <option value="auto">Auto detect</option>
                                    <option value="facecam_above">Facecam above gameplay</option>
                                    <option value="facecam_overlay">Corner facecam in source</option>
                                    <option value="side_by_side">Side-by-side</option>
                                    <option value="manual">Manual crop</option>
                                </select>
                            </div>

                            {streamerComposition === 'manual' ? (
                                <div className="space-y-3">
                                    {[['Facecam', manualFacecam, setManualFacecam], ['Gameplay', manualContent, setManualContent]].map(([label, region, setter]) => (
                                        <div key={label}>
                                            <p className="eyebrow mb-1.5">{label} source rectangle (%)</p>
                                            <div className="grid grid-cols-4 gap-2">
                                                {['x', 'y', 'width', 'height'].map((key) => (
                                                    <label key={key} className="text-[10px] text-muted">
                                                        {key}
                                                        <input type="number" min="0" max="100" step="1"
                                                            value={Math.round((Number(region?.[key]) || 0) * 100)}
                                                            onChange={(e) => setter((old) => ({ ...old, [key]: Math.max(0, Math.min(100, Number(e.target.value) || 0)) / 100 }))}
                                                            className="input-field mt-1" aria-label={`${label} ${key} percent`} />
                                                    </label>
                                                ))}
                                            </div>
                                        </div>
                                    ))}
                                    <p className="text-[11px] leading-relaxed text-muted">
                                        Detector coordinates are proposals. Confirm or adjust both rectangles; each panel is extracted independently.
                                    </p>
                                </div>
                            ) : (
                                <div>
                                    <div className="flex items-center justify-between gap-3">
                                        <p className="eyebrow">facecam size</p>
                                        <span className="readout text-xs text-ink2">{Math.round(streamerRatio * 100)}%</span>
                                    </div>
                                    <input
                                        type="range" min="20" max="45" step="1"
                                        value={Math.round(streamerRatio * 100)}
                                        onChange={(e) => setStreamerRatio((Number(e.target.value) || 33) / 100)}
                                        className="w-full mt-1 accent-[var(--color-accent)]"
                                        aria-label="facecam size"
                                    />
                                    <p className="text-[11px] text-muted">
                                        Share of the vertical frame the facecam takes; the gameplay fills the rest.
                                    </p>
                                </div>
                            )}

                            {mode === 'file' && file && (
                                <div className="flex flex-wrap items-center gap-3">
                                    <button
                                        type="button"
                                        className="btn-secondary text-sm"
                                        onClick={detectStreamerLayout}
                                        disabled={streamerBusy || isProcessing}
                                    >
                                        {streamerBusy ? <Loader2 size={15} className="animate-spin" /> : <Crop size={15} />}
                                        {streamerBusy ? 'Analysing…' : 'Detect layout & preview'}
                                    </button>
                                    {streamerPreview?.detection && (
                                        <span className="text-xs text-ink2">
                                            {streamerPreview.detection.hint}
                                            {Number.isFinite(Number(streamerPreview.detection.confidence))
                                                && ` · ${Math.round(Number(streamerPreview.detection.confidence) * 100)}% confidence`}
                                        </span>
                                    )}
                                </div>
                            )}
                            {mode === 'url' && (
                                <p className="text-[11px] leading-relaxed text-muted">
                                    The layout is detected when the job starts, after the video is fetched.
                                </p>
                            )}
                            {streamerError && (
                                <p className="text-xs text-danger" role="alert">{streamerError}</p>
                            )}
                            {streamerPreview?.detection?.layout === 'unknown' && (
                                <p className="text-xs text-muted" role="status">
                                    No clear facecam was found. Pick a composition above, or use Manual crop
                                    to place the facecam band yourself.
                                </p>
                            )}
                            {streamerPreview?.detection?.requires_manual_review && (
                                <p className="text-xs text-brass" role="status">
                                    Webcam boundaries are uncertain. Review the proposed rectangle in Manual crop before submitting.
                                </p>
                            )}
                            {previewUrl && (
                                <div className="rounded-input overflow-hidden border border-rule2 bg-paper3 w-40">
                                    <img
                                        src={previewUrl}
                                        alt="Preview of the vertical streamer composition"
                                        className="w-full h-auto block"
                                    />
                                </div>
                            )}
                        </div>
                    )}
                </div>

                {/* Advanced generation controls — collapsed by default; blank = AI decides */}
                <div className="mt-4">
                    <button
                        type="button"
                        onClick={() => setShowAdvanced((v) => !v)}
                        className="flex items-center gap-1.5 text-xs text-muted hover:text-ink2 lowercase transition-colors"
                    >
                        <ChevronDown size={14} className={`transition-transform ${showAdvanced ? 'rotate-180' : ''}`} />
                        advanced options
                        {(targetClips || clipMinSeconds || clipMaxSeconds || !autoHook) && (
                            <span className="text-brass">·</span>
                        )}
                    </button>
                    {showAdvanced && (
                        /* Stacked on a phone: three number fields side by side leaves
                           ~100px each, which crushes both label and value. */
                        <div className="mt-3 grid grid-cols-1 sm:grid-cols-3 gap-3 sm:gap-2 animate-fade">
                            <div>
                                <p className="eyebrow mb-1.5">clips to aim for</p>
                                <input
                                    type="number" min="1" max="15" step="1"
                                    value={targetClips}
                                    onChange={(e) => setTargetClips(e.target.value)}
                                    placeholder="auto"
                                    className="input-field"
                                />
                            </div>
                            <div>
                                <p className="eyebrow mb-1.5">min length (s)</p>
                                <input
                                    type="number" min="5" max="175" step="1"
                                    value={clipMinSeconds}
                                    onChange={(e) => setClipMinSeconds(e.target.value)}
                                    placeholder="15"
                                    className="input-field"
                                />
                            </div>
                            <div>
                                <p className="eyebrow mb-1.5">max length (s)</p>
                                <input
                                    type="number" min="10" max="180" step="1"
                                    value={clipMaxSeconds}
                                    onChange={(e) => setClipMaxSeconds(e.target.value)}
                                    placeholder="60"
                                    className="input-field"
                                />
                            </div>
                            <p className="col-span-1 sm:col-span-3 text-[11px] leading-relaxed text-muted">
                                Targets, not guarantees: the AI returns fewer clips when the
                                material doesn't hold them. Leave blank to let it decide.
                                {plan === 'free' && ` The free plan makes the ${FREE_CLIPS_PER_VIDEO} to ${FREE_CLIPS_QUIET} best clips of each video, fewer while its queue is busy; plans get every clip, up to ${MAX_CLIPS_PER_VIDEO}.`}
                            </p>
                            <div className="col-span-1 sm:col-span-3 flex flex-wrap items-center justify-between gap-3 pt-3 sm:pt-1 border-t border-rule">
                                <span className="text-xs text-ink2">vertical layout</span>
                                <select
                                    value={layout}
                                    onChange={(e) => setLayout(e.target.value)}
                                    className="input-field !w-auto text-xs py-1.5"
                                    aria-label="vertical layout"
                                >
                                    <option value="auto">Auto (AI picks per video)</option>
                                    <option value="split">Two speakers stacked</option>
                                    <option value="screencast">Screen over presenter</option>
                                    <option value="none">Single crop only</option>
                                </select>
                            </div>
                            <div className="col-span-1 sm:col-span-3 flex flex-wrap items-center justify-between gap-3 pt-3 sm:pt-1 border-t border-rule">
                                <label className="flex items-center gap-2 text-xs text-ink2 cursor-pointer select-none">
                                    <input
                                        type="checkbox"
                                        checked={autoHook}
                                        onChange={(e) => setAutoHook(e.target.checked)}
                                        className="w-4 h-4 shrink-0 accent-[var(--color-accent)] cursor-pointer"
                                    />
                                    auto hook titles on clips
                                </label>
                                {autoHook && (
                                    <select
                                        value={autoHookStyle}
                                        onChange={(e) => setAutoHookStyle(e.target.value)}
                                        className="input-field !w-auto text-xs py-1.5"
                                    >
                                        <option value="pill">Pills</option>
                                        <option value="classic">Classic</option>
                                        <option value="dark">Dark</option>
                                        <option value="yellow">Yellow</option>
                                        <option value="red">Red</option>
                                        <option value="outline">Outline</option>
                                        <option value="outline_yellow">Outline+</option>
                                    </select>
                                )}
                                {autoHook && (
                                    <p className="w-full text-[11px] leading-relaxed text-muted">
                                        You can change each clip&apos;s hook text, style, position and size
                                        afterwards with its hook button.
                                    </p>
                                )}
                            </div>
                        </div>
                    )}
                </div>

                <label className="flex items-start gap-2.5 mt-5 text-left text-[13px] sm:text-xs leading-relaxed text-muted cursor-pointer select-none">
                    <input
                        type="checkbox"
                        checked={acknowledged}
                        onChange={(e) => setAcknowledged(e.target.checked)}
                        className="mt-0.5 w-4 h-4 shrink-0 accent-[var(--color-accent)] cursor-pointer"
                    />
                    <span>
                        I confirm I own this content or have the rights to process it. I am responsible for any content I submit. See our <a href="/terms" target="_blank" rel="noopener noreferrer" className="text-ink2 underline underline-offset-2 hover:text-brass transition-colors" onClick={(e) => e.stopPropagation()}>Terms</a> and <a href="/privacy" target="_blank" rel="noopener noreferrer" className="text-ink2 underline underline-offset-2 hover:text-brass transition-colors" onClick={(e) => e.stopPropagation()}>Privacy Policy</a>.
                    </span>
                </label>

                <button
                    type="submit"
                    data-tutorial="generate"
                    disabled={isProcessing || !acknowledged
                        || (mode === 'url' && (!url.trim() || inspectedUrl !== url.trim()
                            || !sourceInfo || sourceInfo.processing_eligible === false))
                        || (mode === 'file' && (!file || fileTooShort))}
                    className="w-full btn-primary mt-4"
                >
                    {isProcessing ? (
                        <>
                            <Loader2 size={16} className="animate-spin" />
                            Processing Video...
                        </>
                    ) : (
                        <>
                            Generate Clips
                        </>
                    )}
                </button>
            </form>
        </div>
    );
}
