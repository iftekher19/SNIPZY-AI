import React, { useState, useEffect, useRef } from 'react';
import { Download, Share2, AlertCircle, Loader2, Copy, Check, Wand2, Type, Calendar, Languages, FileText, Link2, Scissors, Crosshair, Sparkles, Youtube } from 'lucide-react';
import { getApiUrl } from '../config';
import { apiFetch, QuotaError, openQuotaWall } from '../lib/api';
import { platformOptions as buildPlatformOptions, defaultPlatformFlags, flagsFromList } from '../lib/socialPlatforms';
import {
    buildDirectYouTubePayload,
    createIdempotencyKey,
    initialSelectedPlatforms,
    partitionPlatformsForSubmission,
    resolvePostingState,
    YOUTUBE_PRIVACY_OPTIONS,
} from '../lib/clipPosting';
import {
    createPublishJob,
    errorMessage as publishingErrorMessage,
    listConnectedAccounts,
    reauthorizeAccount,
    startYouTubeConnect,
} from './publishing/publishingApi';
import { track } from '../lib/analytics';
import SubtitleModal from './SubtitleModal';
import HookModal from './HookModal';
import ClipMetadataPanel from './ClipMetadataPanel';
import TranslateModal from './TranslateModal';
import Modal from './ui/Modal';
import SegmentedControl from './ui/SegmentedControl';
import WatermarkModal, { watermarkNoticeDismissed } from './WatermarkModal';
import TikTokDraftNotice from './TikTokDraftNotice';
import { useAuth } from '../contexts/AuthContext';
import { renderInBrowser } from '../lib/renderInBrowser';

const QUIET_BTN = 'group flex flex-col items-center justify-center gap-1 py-2.5 sm:py-2 px-1 rounded-input border border-rule hover:bg-paper3 text-[11px] lowercase text-ink2 whitespace-nowrap transition-colors disabled:opacity-45 disabled:cursor-not-allowed';

// Follow an async post (request_id from /api/social/post) for about a minute.
// Returns {done, failed}: done once every platform finished, failed lists
// "platform: reason" for the ones that did not. Unknown or slow = neither.
const POST_TERMINAL = new Set(['completed', 'failed', 'not_found']);
async function followPost(requestId, tries = 12, everyMs = 5000) {
    for (let i = 0; i < tries; i++) {
        await new Promise((r) => setTimeout(r, everyMs));
        let d;
        try {
            const r = await apiFetch(`/api/social/post-status/${encodeURIComponent(requestId)}`);
            if (!r.ok) continue;
            d = await r.json();
        } catch {
            continue;
        }
        if (d.status === 'unknown') return { done: false, failed: [] };
        if (!POST_TERMINAL.has(d.status)) continue;
        const failed = (d.results || [])
            .filter((x) => x.success === false)
            .map((x) => `${x.platform}${x.message ? `: ${x.message}` : ''}`);
        if (d.status !== 'completed' && !failed.length) failed.push('every platform');
        return { done: d.status === 'completed', failed };
    }
    return { done: false, failed: [] };
}

const PLATFORM_OPTIONS = buildPlatformOptions({ lower: true });

function clipDurationSeconds(clip) {
    // A recut clip's start/end are the covering source range (segments may be
    // non-contiguous or reordered); its real duration is the segment sum.
    const segments = clip.recipe?.segments;
    if (segments?.length) {
        return segments.reduce((acc, s) => acc + (s.end - s.start), 0);
    }
    return clip.end && clip.start ? clip.end - clip.start : NaN;
}

function formatDuration(clip) {
    const secs = Math.floor(clipDurationSeconds(clip));
    if (!Number.isFinite(secs) || secs < 0) return null;
    return `${String(Math.floor(secs / 60)).padStart(2, '0')}:${String(secs % 60).padStart(2, '0')}`;
}

export default function ResultCard({ clip, index, jobId, durable, uploadPostKey, uploadUserId, geminiApiKey, elevenLabsKey, isManaged, onPlay, onPause, onBulkSubtitle, clipCount = 1, bulkProgress, initialState = null, onStateChange, connectedPlatforms = null, onConnectSocials, youtubeAccounts: propYoutubeAccounts = null, youtubeConfig: propYoutubeConfig = null, onOpenConnectedAccounts = null, onOpenPublishing = null, onEditClip = null, onReframeClip = null, onModeChanged = null, onUpgrade = null }) {
    const qualityScore = Number.isFinite(clip.quality_score)
        ? clip.quality_score
        : (Number.isFinite(clip.predicted_score) ? clip.predicted_score : undefined);
    const selectionLabel = clip.selection_label || (
        clip.selection_method === 'local' ? 'Locally detected'
            : clip.selection_method === 'ai' ? 'AI-selected' : null
    );
    const [showModal, setShowModal] = useState(false);
    const [clipMetadata, setClipMetadata] = useState(null);
    const metadataGenerated = ['generated', 'edited'].includes(clipMetadata?.metadata_status);
    const metadataYoutube = metadataGenerated ? clipMetadata?.platforms?.youtube : null;
    const displayTitle = metadataYoutube?.title
        || clip.title || clip.video_title_for_youtube_short || "Viral Clip Generated";
    const metadataYoutubeDescription = metadataYoutube?.description || '';
    // The job's own clip payload carries no TikTok/Instagram copy on a job whose
    // copy came from the metadata pass (it is empty there), so the generated
    // captions have to win over those fields — not sit behind them.
    const metadataTiktok = metadataGenerated ? clipMetadata?.platforms?.tiktok : null;
    const metadataInstagram = metadataGenerated ? clipMetadata?.platforms?.instagram : null;
    const socialCaption = metadataTiktok?.caption || metadataInstagram?.caption
        || clip.video_description_for_tiktok || clip.video_description_for_instagram || '';
    useEffect(() => {
        setClipMetadata(null);
    }, [jobId, index]);
    // The "why" line is clamped to two lines so cards in a row stay level;
    // when it overflows, a hover (desktop) or tap (touch) shows the whole
    // sentence in a popover that floats over the card instead of growing it.
    const whyRef = useRef(null);
    const [whyOpen, setWhyOpen] = useState(false);
    const [whyClamped, setWhyClamped] = useState(false);
    useEffect(() => {
        const el = whyRef.current;
        if (!el) return;
        const check = () => setWhyClamped(el.scrollHeight > el.clientHeight + 1);
        check();
        window.addEventListener('resize', check);
        return () => window.removeEventListener('resize', check);
    }, [clip.why]);
    const [showDescModal, setShowDescModal] = useState(false);
    const [showSubtitleModal, setShowSubtitleModal] = useState(false);
    const [showWatermarkModal, setShowWatermarkModal] = useState(false);
    const { plan } = useAuth();
    const videoRef = React.useRef(null);
    // Pristine base clip (no burned subtitles/hook), stable regardless of how
    // clip.video_url mutates after server edits. Used as the compositing base
    // for the Remotion preview so it never stacks subtitles over an already-
    // subtitled file (double-subtitle bug).
    const stripBurns = (filename) => {
        let f = filename || '', prev;
        do { prev = f; f = f.replace(/^subtitled_\d+_/, '').replace(/^hooked_\d+_/, '').replace(/^hook_/, ''); } while (f !== prev);
        return f;
    };
    const originalVideoUrl = getApiUrl((clip.video_url || '').replace(/[^/]+$/, stripBurns((clip.video_url || '').split('/').pop())));
    const [currentVideoUrl, setCurrentVideoUrl] = useState(getApiUrl(clip.video_url));
    // Where the <video> element pulls its bytes from. The clips are archived to
    // R2 anyway, and R2 egress is free and edge-served, while /videos is served
    // by the same single-worker API process that is running the renders. So play
    // from R2 when possible.
    //
    // ONLY when R2 holds exactly the file the server considers current for this
    // clip (durable.filename === serverVideoFile). Every server-side edit sends
    // input_filename: serverVideoFile and rewrites clip.video_url, but the R2
    // re-archive behind it is fire-and-forget, so for a few seconds the durable
    // copy is the PRE-edit clip. Preferring it blindly would silently show the
    // clip without the subtitles/hook the user just burned.
    //
    // This is display-only: currentVideoUrl remains the source of truth for the
    // download button and for every server operation, so no edit can be routed
    // to the wrong file by this.
    const [durableSrc, setDurableSrc] = useState(null);
    const [durableFailed, setDurableFailed] = useState(false);
    // Switching src reloads the element and restarts playback, so the durable copy
    // is only ever adopted before the user has touched this player. After an edit
    // the chase in App.jsx can land while they are watching the result, and losing
    // their position to save a few seconds of buffering is a bad trade.
    const [hasPlayed, setHasPlayed] = useState(false);

    // A delivered clip is tens of MB, and on a slow link the old silent
    // fetch-then-save took minutes with nothing on screen, which reads as a dead
    // button. Stream it instead and report progress.
    const [downloadPct, setDownloadPct] = useState(null);

    // Where a download pulls its bytes from: the archived copy when storage
    // holds exactly this file (the API is one busy process, and a clip through
    // it was slow), else the API as before. A preview rendered in this tab
    // (blob:) and anything the server does not vouch for stay as they were.
    const downloadSource = async () => {
        const local = String(currentVideoUrl || '');
        const match = /\/videos\/[^/]+\/([^/?#]+)/.exec(local);
        if (!isManaged || !jobId || local.startsWith('blob:') || !match) return null;
        try {
            const res = await apiFetch(
                `/api/media-url?job_id=${encodeURIComponent(jobId)}&filename=${encodeURIComponent(decodeURIComponent(match[1]))}`);
            if (!res.ok) return null;
            return (await res.json()).url || null;
        } catch {
            return null;
        }
    };

    const downloadClip = async () => {
        try {
            setDownloadPct(0);
            let response = null;
            const archived = await downloadSource();
            if (archived) {
                try {
                    response = await fetch(archived);
                    if (!response.ok) response = null;
                } catch {
                    response = null;
                }
            }
            if (!response) response = await fetch(currentVideoUrl);
            if (!response.ok) throw new Error('Download failed');
            const total = Number(response.headers.get('content-length')) || 0;
            let blob;
            // No body reader (old browser) or no length to measure against: fall
            // back to the plain path rather than lose the download.
            if (!response.body || !total) {
                blob = await response.blob();
            } else {
                const reader = response.body.getReader();
                const chunks = [];
                let received = 0;
                for (;;) {
                    const { done, value } = await reader.read();
                    if (done) break;
                    chunks.push(value);
                    received += value.length;
                    setDownloadPct(Math.min(99, Math.round((received / total) * 100)));
                }
                blob = new Blob(chunks, { type: 'video/mp4' });
            }
            const url = window.URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.style.display = 'none';
            a.href = url;
            a.download = `clip-${index + 1}.mp4`;
            document.body.appendChild(a);
            a.click();
            window.URL.revokeObjectURL(url);
            document.body.removeChild(a);
            track('ClipDownloaded', { props: {
                surface: 'results', clip_index: index, clips: clipCount,
                score: Number.isFinite(clip.predicted_score) ? clip.predicted_score : undefined } });
        } catch (err) {
            console.error('Download error:', err);
            window.open(currentVideoUrl, '_blank');
        } finally {
            setDownloadPct(null);
        }
    };
    // Latest file that exists ON THE SERVER (blob: previews don't count).
    // All server-side operations must chain from this, so burned-in edits
    // (subtitles, hooks, effects) never get silently dropped.
    // A reopened project seeds it from the persisted project state.
    const [serverVideoFile, setServerVideoFile] = useState(initialState?.server_file || (clip.video_url || '').split('/').pop());
    const [videoErrored, setVideoErrored] = useState(false);
    const [resolution, setResolution] = useState(null);

    // Adopt the durable copy only while it matches the current server file, and
    // pin the first signed URL seen for that file: /api/history mints a fresh
    // signature on every call, and swapping src mid-playback restarts the video.
    useEffect(() => {
        if (durable?.url && durable.filename && durable.filename === serverVideoFile && !hasPlayed) {
            setDurableSrc((prev) => prev || durable.url);
        } else {
            setDurableSrc(null);
        }
    }, [durable?.url, durable?.filename, serverVideoFile, hasPlayed]);

    // If the local video failed and a durable R2 URL is (now) available, use it.
    // Handles the race where the video errors before the durable URL has loaded.
    // Deliberately NOT version-gated: reaching here means the local file is gone
    // (retention sweep after a reload), so an older durable copy still beats a
    // broken player.
    useEffect(() => {
        if (videoErrored && durable?.url && currentVideoUrl !== durable.url) {
            setCurrentVideoUrl(durable.url);
            setVideoErrored(false);
        }
    }, [videoErrored, durable, currentVideoUrl]);

    // When an external refresh changes this clip's server file (e.g. bulk
    // subtitles applied from another card), adopt it so the card shows the
    // freshly subtitled video instead of a stale one.
    useEffect(() => {
        const serverUrl = getApiUrl(clip.video_url);
        const serverName = (clip.video_url || '').split('/').pop();
        if (serverName && serverName !== serverVideoFile) {
            setServerVideoFile(serverName);
            setCurrentVideoUrl(serverUrl);
            setDurableFailed(false);
            setHasPlayed(false);
            if (videoRef.current) videoRef.current.load();
        }
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [clip.video_url]);

    const [platforms, setPlatforms] = useState(defaultPlatformFlags);
    const [postTitle, setPostTitle] = useState("");
    const [postDescription, setPostDescription] = useState("");
    const [isScheduling, setIsScheduling] = useState(false);
    const [scheduleDate, setScheduleDate] = useState("");

    const [ytAccounts, setYtAccounts] = useState(() => (Array.isArray(propYoutubeAccounts) ? propYoutubeAccounts : []));
    const [ytConfig, setYtConfig] = useState(() => propYoutubeConfig ?? null);
    const [ytLoading, setYtLoading] = useState(false);
    const [ytConnecting, setYtConnecting] = useState(false);
    const [youtubeAccountId, setYoutubeAccountId] = useState("");
    const [ytPrivacy, setYtPrivacy] = useState("private");
    const [ytMadeForKids, setYtMadeForKids] = useState(false);
    const ytAttemptRef = useRef({ key: '', body: '' });
    const userTouchedPlatformsRef = useRef(false);

    const [posting, setPosting] = useState(false);
    const [postResult, setPostResult] = useState(null);
    const [copied, setCopied] = useState(null);

    const handleCopy = async (field, text) => {
        try {
            await navigator.clipboard.writeText(text || '');
            setCopied(field);
            setTimeout(() => setCopied(null), 2000);
        } catch {
            // clipboard unavailable — silent
        }
    };

    const [isEditing, setIsEditing] = useState(false);
    const [isSubtitling, setIsSubtitling] = useState(false);
    const [isHooking, setIsHooking] = useState(false);
    const [isTranslating, setIsTranslating] = useState(false);
    const [showHookModal, setShowHookModal] = useState(false);
    const [showTranslateModal, setShowTranslateModal] = useState(false);
    const [editError, setEditError] = useState(null);

    // Pro mode: the talking-head re-edit (tighter frame on the face, dead air
    // cut, graded picture). The server renders a new file both ways, so the
    // card remounts from it exactly like after a recut.
    const isPro = clip.mode === 'pro';
    const [isSwitchingMode, setIsSwitchingMode] = useState(false);
    // Pro mode frames a face in a vertical clip: on a horizontal or square
    // one the server refuses, so the switch is not offered there. Unknown
    // until the video's metadata loads, and offered meanwhile.
    const [isUpright, setIsUpright] = useState(true);
    const canSwitchMode = Boolean(onModeChanged) && (isUpright || isPro);
    const handleMode = async () => {
        setIsSwitchingMode(true);
        setEditError(null);
        try {
            const res = await apiFetch('/api/clip/mode', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    job_id: jobId,
                    clip_index: index,
                    mode: isPro ? 'normal' : 'pro',
                    input_filename: serverVideoFile,
                }),
            });
            if (!res.ok) {
                let detail = '';
                try { detail = (await res.json()).detail; } catch { /* not JSON */ }
                throw new Error(typeof detail === 'string' && detail ? detail : 'Could not switch the clip mode.');
            }
            const data = await res.json();
            track('ClipModeSwitched', { props: { mode: data.mode } });
            if (onModeChanged && data.new_video_url) onModeChanged(index, data);
        } catch (e) {
            setEditError(e.message);
            setTimeout(() => setEditError(null), 6000);
        } finally {
            setIsSwitchingMode(false);
        }
    };

    const [clipDuration, setClipDuration] = useState(() => {
        const secs = clipDurationSeconds(clip);
        return Number.isFinite(secs) ? secs : 30;
    });

    // Accumulate Remotion layers across operations. A reopened project restores
    // the layers persisted in its project state, so the next edit composes over
    // them instead of silently dropping previous browser-side work.
    const [activeLayers, setActiveLayers] = useState(initialState?.active_layers || { subtitles: null, hook: null, effects: null });

    // Report edit state upward (debounced sync to the project record). Skip the
    // mount run: only user-driven changes are worth persisting.
    const stateReported = React.useRef(false);
    useEffect(() => {
        if (!stateReported.current) { stateReported.current = true; return; }
        onStateChange?.(index, { activeLayers, serverVideoFile });
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [activeLayers, serverVideoFile]);

    // True when the current server file already carries burned-in content.
    // Browser (Remotion) renders compose over the ORIGINAL clip, so using them
    // here would silently drop those burns — chain via server FFmpeg instead.
    const hasServerBurns = /(^|_)(subtitled|hook|hooked)_/.test(serverVideoFile || '');

    // The hook currently burned into the server file (auto-hook or a manual
    // one). /api/hook REPLACES it; tracked locally so the modal stays honest
    // after edits without refetching the job.
    const [burnedHook, setBurnedHook] = useState(clip.auto_hook?.text || null);

    // Fetch clip duration from transcript endpoint
    useEffect(() => {
        if (!jobId || index === undefined) return;
        apiFetch(`/api/clip/${jobId}/${index}/transcript`)
            .then(res => res.ok ? res.json() : null)
            .then(data => {
                if (data && data.durationSec) setClipDuration(data.durationSec);
            })
            .catch(() => {});
    }, [jobId, index]);

    useEffect(() => {
        if (Array.isArray(propYoutubeAccounts)) setYtAccounts(propYoutubeAccounts);
    }, [propYoutubeAccounts]);

    useEffect(() => {
        if (propYoutubeConfig !== null && propYoutubeConfig !== undefined) setYtConfig(propYoutubeConfig);
    }, [propYoutubeConfig]);

    useEffect(() => {
        if (!showModal) return undefined;
        let active = true;
        setYtLoading(true);
        listConnectedAccounts()
            .then((data) => {
                if (!active) return;
                if (Array.isArray(data?.accounts)) setYtAccounts(data.accounts);
                if (data?.providers?.youtube) setYtConfig(data.providers.youtube);
            })
            .catch(() => { /* keep prop-supplied or last-known YouTube account state */ })
            .finally(() => { if (active) setYtLoading(false); });
        return () => { active = false; };
    }, [showModal]);

    const postingState = resolvePostingState({
        clip,
        isManaged,
        uploadPostKey,
        uploadUserId,
        connectedPlatforms,
        youtubeAccounts: ytAccounts,
        youtubeConfig: ytConfig,
        baseOptions: PLATFORM_OPTIONS,
    });
    const {
        isApproved,
        hasUploadPost,
        connectedYouTubeAccounts,
        reauthYouTubeAccounts,
        hasDirectYouTube,
        youtubeConfigured,
        noUploadPostAccountsConnected,
        platformOptions,
        availablePlatforms,
        hasAnyDestination,
        canPost,
        showConnectYouTube,
    } = postingState;

    const noAccountsConnected = !hasDirectYouTube && noUploadPostAccountsConnected;

    useEffect(() => {
        if (!connectedYouTubeAccounts.length) {
            setYoutubeAccountId('');
            return;
        }
        setYoutubeAccountId((current) => (
            connectedYouTubeAccounts.some((account) => account.id === current)
                ? current
                : connectedYouTubeAccounts[0].id
        ));
    }, [connectedYouTubeAccounts]);

    const handleConnectAccounts = () => {
        setShowModal(false);
        if (onConnectSocials) onConnectSocials();
        else window.open('https://app.upload-post.com', '_blank', 'noopener');
    };

    const handleConnectYouTube = async () => {
        if (youtubeConfigured === false) {
            setShowModal(false);
            if (onOpenConnectedAccounts) onOpenConnectedAccounts();
            return;
        }
        setYtConnecting(true);
        setPostResult(null);
        try {
            const request = reauthYouTubeAccounts.length
                ? () => reauthorizeAccount(reauthYouTubeAccounts[0].id)
                : startYouTubeConnect;
            const data = await request();
            if (!data?.authorize_url) {
                throw new Error('The server did not return a YouTube authorization URL.');
            }
            window.location.assign(data.authorize_url);
        } catch (e) {
            if (onOpenConnectedAccounts && (e?.status === 503 || youtubeConfigured === false)) {
                setShowModal(false);
                onOpenConnectedAccounts();
                return;
            }
            setPostResult({
                success: false,
                msg: publishingErrorMessage(e, 'Could not start YouTube connection.'),
            });
        } finally {
            setYtConnecting(false);
        }
    };

    // Initialize/Reset form when modal opens
    useEffect(() => {
        if (showModal) {
            userTouchedPlatformsRef.current = false;
            ytAttemptRef.current = { key: '', body: '' };
            setPostTitle(displayTitle || "Viral Short");
            setPostDescription(metadataYoutubeDescription || clip.description || clip.video_description_for_youtube || clip.video_description_for_instagram || clip.video_description_for_tiktok || "");
            setYtPrivacy("private");
            setYtMadeForKids(false);
            setIsScheduling(false);
            setScheduleDate("");
            setPostResult(null);
            let savedDefaults = null;
            try {
                const storedDefaults = JSON.parse(localStorage.getItem('snipzy_default_publish_platforms') || 'null');
                if (Array.isArray(storedDefaults)) savedDefaults = storedDefaults;
            } catch { /* keep the built-in defaults */ }
            setPlatforms(flagsFromList(initialSelectedPlatforms({ availablePlatforms, savedDefaults })));
        }
        // Reset only when the modal opens for a clip; connection changes while
        // it is open must not wipe the user's selection.
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [showModal, clip]);

    // If YouTube accounts finish loading after the modal opens and the user has
    // not manually changed platforms yet, preselect newly available ones.
    const availableKey = availablePlatforms.join(',');
    useEffect(() => {
        if (!showModal || userTouchedPlatformsRef.current) return;
        let savedDefaults = null;
        try {
            const storedDefaults = JSON.parse(localStorage.getItem('snipzy_default_publish_platforms') || 'null');
            if (Array.isArray(storedDefaults)) savedDefaults = storedDefaults;
        } catch { /* keep defaults */ }
        setPlatforms(flagsFromList(initialSelectedPlatforms({ availablePlatforms, savedDefaults })));
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [availableKey, showModal]);

    const handleAutoEdit = async () => {
        setIsEditing(true);
        setEditError(null);
        try {
            const apiKey = geminiApiKey || localStorage.getItem('gemini_key');

            // Managed (paid) users get the Gemini key resolved server-side;
            // only BYOK/self-host needs a local key.
            if (!apiKey && !isManaged) {
                throw new Error("AI-generated effects need Gemini. Preview, manual editing, and downloads still work without it.");
            }
            const geminiHeaders = apiKey ? { 'X-Gemini-Key': apiKey } : {};

            // Try Remotion effects endpoint first
            const effectsRes = hasServerBurns ? null : await apiFetch('/api/effects/generate', {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    ...geminiHeaders
                },
                body: JSON.stringify({
                    job_id: jobId,
                    clip_index: index,
                    input_filename: serverVideoFile
                })
            });

            if (effectsRes && effectsRes.ok) {
                const data = await effectsRes.json();
                if (data.effects && data.effects.segments) {
                    const newLayers = { ...activeLayers, effects: data.effects };
                    setActiveLayers(newLayers);
                    const blobUrl = await renderInBrowser({
                        videoUrl: originalVideoUrl,
                        durationInSeconds: clipDuration,
                        subtitles: newLayers.subtitles,
                        hook: newLayers.hook,
                        effects: newLayers.effects,
                    });
                    setCurrentVideoUrl(blobUrl);
                    if (videoRef.current) videoRef.current.load();
                    return;
                }
            }

            // Fallback: legacy FFmpeg edit endpoint
            const res = await apiFetch('/api/edit', {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    ...geminiHeaders
                },
                body: JSON.stringify({
                    job_id: jobId,
                    clip_index: index,
                    input_filename: serverVideoFile
                })
            });

            if (!res.ok) {
                const errText = await res.text();
                try {
                    const jsonErr = JSON.parse(errText);
                    throw new Error(jsonErr.detail || errText);
                } catch (e) {
                    throw new Error(errText);
                }
            }

            const data = await res.json();
            if (data.new_video_url) {
                setCurrentVideoUrl(getApiUrl(data.new_video_url));
                setServerVideoFile(data.new_video_url.split('/').pop());
                if (videoRef.current) {
                    videoRef.current.load();
                }
            }

        } catch (e) {
            setEditError(e.message);
            setTimeout(() => setEditError(null), 5000);
        } finally {
            setIsEditing(false);
        }
    };

    // Clips are captioned by default, so "no captions" has to be reachable.
    // Nothing is re-encoded: the server still holds the clean file next to the
    // captioned one and just points this clip back at it.
    const handleRemoveSubtitles = async () => {
        setIsSubtitling(true);
        setEditError(null);
        try {
            const res = await apiFetch('/api/subtitle/remove', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    job_id: jobId, clip_index: index, input_filename: serverVideoFile,
                }),
            });
            if (!res.ok) throw new Error(await res.text());
            const data = await res.json();
            if (data.new_video_url) {
                const serverUrl = getApiUrl(data.new_video_url);
                setServerVideoFile(data.new_video_url.split('/').pop());
                const remaining = { ...activeLayers, subtitles: null };
                setActiveLayers(remaining);
                if (remaining.hook || remaining.effects) {
                    setCurrentVideoUrl(await renderInBrowser({
                        videoUrl: serverUrl,
                        durationInSeconds: clipDuration,
                        subtitles: null,
                        hook: remaining.hook,
                        effects: remaining.effects,
                    }));
                } else {
                    setCurrentVideoUrl(serverUrl);
                }
                if (videoRef.current) videoRef.current.load();
                setShowSubtitleModal(false);
            }
        } catch (e) {
            setEditError(e.message);
            setTimeout(() => setEditError(null), 5000);
        } finally {
            setIsSubtitling(false);
        }
    };

    const handleSubtitle = async (options) => {
        setIsSubtitling(true);
        setEditError(null);
        try {
            // Karaoke styles are burned server-side (ASS word-highlight render);
            // the in-browser Remotion path only handles classic styles, and only
            // when the server file has no burned-in content to preserve.
            if (options.remotion && options.style !== 'karaoke' && !hasServerBurns) {
                // Accumulate layer and render all layers together
                const newLayers = { ...activeLayers, subtitles: options.remotion };
                setActiveLayers(newLayers);
                const blobUrl = await renderInBrowser({
                    videoUrl: originalVideoUrl,
                    durationInSeconds: clipDuration,
                    subtitles: newLayers.subtitles,
                    hook: newLayers.hook,
                    effects: newLayers.effects,
                });
                setCurrentVideoUrl(blobUrl);
                if (videoRef.current) videoRef.current.load();
                setShowSubtitleModal(false);
                return;
            }

            // Fallback: legacy FFmpeg
            const res = await apiFetch('/api/subtitle', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    job_id: jobId,
                    clip_index: index,
                    position: options.position,
                    font_size: options.fontSize,
                    font_name: options.fontName,
                    font_color: options.fontColor,
                    border_color: options.borderColor,
                    border_width: options.borderWidth,
                    bg_color: options.bgColor,
                    bg_opacity: options.bgOpacity,
                    style: options.style || 'classic',
                    highlight_color: options.highlightColor || '#FFD700',
                    effect: options.effect || 'none',
                    base_opacity: options.baseOpacity ?? 1.0,
                    uppercase: options.uppercase || false,
                    reveal: options.reveal || false,
                    shadow: options.shadow || 0,
                    max_chars: options.maxChars ?? null,
                    max_duration: options.maxDuration ?? null,
                    input_filename: serverVideoFile,
                    // Edited caption text (clip-relative ms); null = server
                    // regenerates from the transcript as before.
                    words: options.captions || null
                })
            });

            if (!res.ok) throw new Error(await res.text());
            const data = await res.json();
            if (data.new_video_url) {
                const serverUrl = getApiUrl(data.new_video_url);
                setServerVideoFile(data.new_video_url.split('/').pop());
                // Subtitles are burned into the server file now — drop the
                // browser subtitle layer and re-compose any remaining browser
                // layers (hook/effects) over the new file so they aren't lost.
                const remaining = { ...activeLayers, subtitles: null };
                setActiveLayers(remaining);
                if (remaining.hook || remaining.effects) {
                    const blobUrl = await renderInBrowser({
                        videoUrl: serverUrl,
                        durationInSeconds: clipDuration,
                        subtitles: null,
                        hook: remaining.hook,
                        effects: remaining.effects,
                    });
                    setCurrentVideoUrl(blobUrl);
                } else {
                    setCurrentVideoUrl(serverUrl);
                }
                if (videoRef.current) videoRef.current.load();
                setShowSubtitleModal(false);
            }
        } catch (e) {
            setEditError(e.message);
            setTimeout(() => setEditError(null), 5000);
        } finally {
            setIsSubtitling(false);
        }
    };

    const handleHook = async (hookData) => {
        setIsHooking(true);
        setEditError(null);
        try {
            if (hookData.remotion && !hasServerBurns) {
                // Accumulate layer and render all layers together
                const newLayers = { ...activeLayers, hook: hookData.remotion };
                setActiveLayers(newLayers);
                const blobUrl = await renderInBrowser({
                    videoUrl: originalVideoUrl,
                    durationInSeconds: clipDuration,
                    subtitles: newLayers.subtitles,
                    hook: newLayers.hook,
                    effects: newLayers.effects,
                });
                setCurrentVideoUrl(blobUrl);
                if (videoRef.current) videoRef.current.load();
                setShowHookModal(false);
                return;
            }

            // Fallback: legacy FFmpeg
            const payload = typeof hookData === 'string'
                ? { text: hookData, position: 'top', size: 'M' }
                : hookData;

            const res = await apiFetch('/api/hook', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    job_id: jobId,
                    clip_index: index,
                    text: payload.text,
                    position: payload.position,
                    size: payload.size,
                    style: payload.style || 'pill',
                    font: payload.font || null,
                    duration_seconds: payload.remotion?.displayDurationSec ?? null,
                    input_filename: serverVideoFile
                })
            });

            if (!res.ok) throw new Error(await res.text());
            const data = await res.json();
            if (data.new_video_url) {
                setCurrentVideoUrl(getApiUrl(data.new_video_url));
                setServerVideoFile(data.new_video_url.split('/').pop());
                setBurnedHook(data.burned_hook?.text ?? payload.text ?? null);
                if (videoRef.current) videoRef.current.load();
                setShowHookModal(false);
            }
        } catch (e) {
            setEditError(e.message);
            setTimeout(() => setEditError(null), 5000);
        } finally {
            setIsHooking(false);
        }
    };

    // Strip the burned hook (auto-hook or manual) off the server file.
    const handleRemoveHook = async () => {
        setIsHooking(true);
        setEditError(null);
        try {
            const res = await apiFetch('/api/hook', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    job_id: jobId,
                    clip_index: index,
                    remove: true,
                    input_filename: serverVideoFile,
                }),
            });
            if (!res.ok) throw new Error(await res.text());
            const data = await res.json();
            if (data.new_video_url) {
                setCurrentVideoUrl(getApiUrl(data.new_video_url));
                setServerVideoFile(data.new_video_url.split('/').pop());
                setBurnedHook(null);
                if (videoRef.current) videoRef.current.load();
                setShowHookModal(false);
            }
        } catch (e) {
            setEditError(e.message);
            setTimeout(() => setEditError(null), 5000);
        } finally {
            setIsHooking(false);
        }
    };

    const handleTranslate = async (options) => {
        console.log('[Translate] Starting translation with options:', options);
        setIsTranslating(true);
        setEditError(null);
        try {
            const apiKey = elevenLabsKey;
            console.log('[Translate] API Key available:', !!apiKey);

            if (!apiKey) {
                throw new Error("ElevenLabs API Key is missing. Please set it in Settings.");
            }

            const requestBody = {
                job_id: jobId,
                clip_index: index,
                target_language: options.targetLanguage,
                input_filename: serverVideoFile
            };
            console.log('[Translate] Request body:', requestBody);
            console.log('[Translate] Sending request to /api/translate');

            const res = await apiFetch('/api/translate', {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-ElevenLabs-Key': apiKey
                },
                body: JSON.stringify(requestBody)
            });

            console.log('[Translate] Response status:', res.status);

            if (!res.ok) {
                const errText = await res.text();
                console.error('[Translate] Error response:', errText);
                try {
                    const jsonErr = JSON.parse(errText);
                    throw new Error(jsonErr.detail || errText);
                } catch (e) {
                    if (e.message !== errText) throw e;
                    throw new Error(errText);
                }
            }

            const data = await res.json();
            console.log('[Translate] Success response:', data);
            if (data.new_video_url) {
                setCurrentVideoUrl(getApiUrl(data.new_video_url));
                setServerVideoFile(data.new_video_url.split('/').pop());
                if (videoRef.current) {
                    videoRef.current.load();
                }
                setShowTranslateModal(false);
            }

        } catch (e) {
            console.error('[Translate] Exception:', e);
            setEditError(e.message);
            setTimeout(() => setEditError(null), 5000);
        } finally {
            setIsTranslating(false);
        }
    };

    const handlePost = async () => {
        if (!isApproved) {
            setPostResult({ success: false, msg: 'Approve this clip before selecting it for publishing.' });
            return;
        }
        if (!hasAnyDestination) {
            setPostResult({
                success: false,
                msg: showConnectYouTube
                    ? 'Connect a YouTube channel before publishing.'
                    : 'Connect a social account first.',
            });
            return;
        }

        const selectedPlatforms = Object.keys(platforms).filter((k) => platforms[k]);
        if (selectedPlatforms.length === 0) {
            setPostResult({ success: false, msg: "Select at least one platform." });
            return;
        }

        if (isScheduling && !scheduleDate) {
            setPostResult({ success: false, msg: "Please select a date and time." });
            return;
        }

        const { directYouTube, uploadPostPlatforms } = partitionPlatformsForSubmission({
            selectedPlatforms,
            hasDirectYouTube,
        });

        if (uploadPostPlatforms.length > 0 && !hasUploadPost) {
            setPostResult({
                success: false,
                msg: "Configure Upload-Post API key and user ID in Settings to publish to other platforms.",
            });
            return;
        }

        let directPayload = null;
        if (directYouTube) {
            try {
                directPayload = buildDirectYouTubePayload({
                    jobId,
                    clip,
                    index,
                    title: postTitle,
                    description: postDescription,
                    youtubeAccountId,
                    privacyStatus: ytPrivacy,
                    madeForKids: ytMadeForKids,
                    isScheduling,
                    scheduleDate,
                    timeZone: Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC',
                });
            } catch (e) {
                setPostResult({ success: false, msg: e.message });
                return;
            }
        }

        setPosting(true);
        setPostResult(null);

        try {
            const messages = [];
            let usedDirect = false;

            if (directPayload) {
                const fingerprint = JSON.stringify(directPayload);
                if (ytAttemptRef.current.body !== fingerprint) {
                    ytAttemptRef.current = { key: createIdempotencyKey('pub'), body: fingerprint };
                }
                try {
                    const queued = await createPublishJob(directPayload, ytAttemptRef.current.key);
                    ytAttemptRef.current = { key: '', body: '' };
                    usedDirect = true;
                    if (queued?.created === false) {
                        messages.push("YouTube publish was already queued.");
                    } else {
                        messages.push(isScheduling
                            ? "YouTube publish scheduled! Track it in Publishing."
                            : "Queued for YouTube! Track it in Publishing.");
                    }
                } catch (err) {
                    if (err instanceof QuotaError) {
                        setShowModal(false);
                        openQuotaWall(err, 'social_post');
                        return;
                    }
                    throw new Error(publishingErrorMessage(err, 'Could not queue YouTube publish.'));
                }
            }

            if (uploadPostPlatforms.length > 0) {
                const payload = {
                    job_id: jobId,
                    clip_index: index,
                    api_key: uploadPostKey,
                    user_id: uploadUserId,
                    platforms: uploadPostPlatforms,
                    title: postTitle,
                    description: postDescription
                };

                if (isScheduling && scheduleDate) {
                    // Convert to ISO-8601
                    payload.scheduled_date = new Date(scheduleDate).toISOString();
                    // Optional: pass timezone if needed, backend defaults to UTC or we can send user's timezone
                    payload.timezone = Intl.DateTimeFormat().resolvedOptions().timeZone;
                }

                const res = await apiFetch('/api/social/post', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload)
                });

                if (!res.ok) {
                    const errText = await res.text();
                    let detail = errText;
                    try { detail = JSON.parse(errText).detail || errText; } catch { /* not JSON */ }
                    throw new Error(detail);
                }

                const sent = await res.json().catch(() => ({}));
                // Free plan: posting is a paid feature it can try a few times.
                const freeLeft = typeof sent?.free_posts_left === 'number'
                    ? ` ${sent.free_posts_left} free post${sent.free_posts_left === 1 ? '' : 's'} left; posting is part of the paid plans.`
                    : '';
                if (isScheduling || !sent?.request_id) {
                    messages.push((isScheduling ? "Scheduled successfully!" : "Sent for publishing.") + freeLeft);
                } else {
                    // A 200 only means Upload-Post took the file: follow the post to
                    // its real end, so a platform that fails says so here.
                    setPostResult({
                        success: true,
                        msg: messages.length ? `${messages.join(' ')} Publishing remaining platforms…` : "Publishing…",
                        directQueued: usedDirect,
                    });
                    const outcome = await followPost(sent.request_id);
                    if (outcome.failed.length) {
                        const prefix = messages.length ? `${messages.join(' ')} ` : '';
                        setPostResult({
                            success: false,
                            msg: `${prefix}Failed on ${outcome.failed.join('; ')}`,
                            directQueued: usedDirect,
                        });
                        track('SocialPostFailed', { props: { platforms: uploadPostPlatforms.join(',') } });
                        return;
                    }
                    messages.push((outcome.done ? "Posted successfully!" : "Still publishing: check your accounts in a few minutes.") + freeLeft);
                }
            }

            setPostResult({ success: true, msg: messages.join(' '), directQueued: usedDirect });
            if (!usedDirect) {
                setTimeout(() => {
                    setShowModal(false);
                    setPostResult(null);
                }, 3000);
            }

        } catch (e) {
            if (e instanceof QuotaError) {
                setShowModal(false);
                openQuotaWall(e, 'social_post');
                return;
            }
            setPostResult({ success: false, msg: `Failed: ${e.message}` });
        } finally {
            setPosting(false);
        }
    };

    // Browser-rendered previews (Remotion) live in a blob: URL that exists only
    // in this tab, so they always win over the durable copy.
    const playbackUrl = (durableSrc && !durableFailed && !String(currentVideoUrl || '').startsWith('blob:'))
        ? durableSrc
        : currentVideoUrl;

    const durationReadout = formatDuration(clip);

    return (
        <div className="card overflow-hidden flex flex-col md:flex-row group hover:border-rule2 transition-colors animate-fade md:min-h-[420px]" style={{ animationDelay: `${index * 0.1}s` }}>
            {/* Left: Video Preview — 9:16 column matching the fixed card height */}
            {/* A full-width 9:16 preview on a phone is ~640px tall on its own,
                which pushed the title, captions and every action off-screen.
                Capping the height and centring keeps the whole card scannable
                without letterboxing the clip. */}
            <div className="w-full max-w-[calc(64vh*0.5625)] md:max-w-none mx-auto md:mx-0 md:w-[236px] bg-black relative shrink-0 aspect-[9/16] md:aspect-auto group/video">
                <video
                    ref={videoRef}
                    src={playbackUrl}
                    poster={clip.thumbnail_url ? getApiUrl(clip.thumbnail_url) : undefined}
                    controls
                    className="w-full h-full object-contain"
                    playsInline
                    onLoadedMetadata={(e) => {
                        if (e.target.videoWidth) {
                            setResolution(`${e.target.videoWidth}×${e.target.videoHeight}`);
                            setIsUpright(e.target.videoHeight > e.target.videoWidth);
                        }
                    }}
                    onError={() => {
                        // The durable copy is unreachable (signature expired after an
                        // hour on an idle tab, object purged) → serve from the API for
                        // the rest of this card's life.
                        if (playbackUrl === durableSrc) {
                            setDurableFailed(true);
                            return;
                        }
                        // Local /videos/ file gone (e.g. cleaned up after a reload) →
                        // fall back to the durable R2 copy for managed users. If the
                        // durable URL hasn't loaded yet, the effect above retries.
                        if (durable?.url && currentVideoUrl !== durable.url) setCurrentVideoUrl(durable.url);
                        else setVideoErrored(true);
                    }}
                    onPlay={() => {
                        if (!hasPlayed) track('ClipPlayed', { props: { clip_index: index, clips: clipCount } });
                        setHasPlayed(true);
                        const currentTime = videoRef.current ? videoRef.current.currentTime : 0;
                        onPlay && onPlay(clip.start + currentTime);
                    }}
                    onPause={() => onPause && onPause()}
                    onEnded={() => {
                        if (videoRef.current) {
                            videoRef.current.currentTime = 0;
                            videoRef.current.play();
                        }
                    }}
                />
                <div className="absolute top-3 left-3 flex gap-2">
                    {/* Stays the clip's own number, not its rank: the cards are
                        ordered by score, but this is what the downloaded file
                        is called (clip-N.mp4) and what every api call indexes. */}
                    <span className="bg-black/70 text-ink font-mono text-micro uppercase px-2 py-1 rounded-full">
                        Clip {index + 1}
                    </span>
                    {clip.is_provisional && (
                        <span className="bg-brass/90 text-black font-mono text-micro uppercase px-2 py-1 rounded-full">
                            Provisional
                        </span>
                    )}
                    {/* A bare number on a thumbnail reads as a duration, a
                        position, anything — it has to name itself and carry
                        its scale, or it is decoration. */}
                    {Number.isFinite(qualityScore) && (
                        <span
                            className="bg-black/70 font-mono text-micro uppercase px-2 py-1 rounded-full flex items-center gap-1"
                            title="Editorial quality estimate based on context, clarity, and payoff; it does not predict reach."
                        >
                            <Sparkles size={11} className="shrink-0 text-muted" />
                            <span className="text-muted">quality</span>
                            <b className={
                                qualityScore >= 80 ? 'text-ok'
                                    : qualityScore >= 65 ? 'text-brass'
                                        : 'text-ink2'
                            }>
                                {qualityScore}
                            </b>
                            <span className="text-muted">/100</span>
                        </span>
                    )}
                </div>

                {/* Auto Edit Overlay if Processing */}
                {isEditing && (
                    <div className="absolute inset-0 bg-black/70 flex flex-col items-center justify-center z-10 p-4 text-center">
                        <Loader2 size={28} className="text-brass animate-spin mb-3" />
                        <span className="text-xs text-ink lowercase">ai magic in progress…</span>
                        <span className="readout mt-1.5">APPLYING VIRAL EDITS · ZOOMS</span>
                    </div>
                )}
            </div>

            {/* Right: Content & Details */}
            <div className="flex-1 p-4 md:p-5 flex flex-col overflow-hidden min-w-0">
                <div className="mb-4">
                    <h3 className="text-base font-medium text-ink leading-tight line-clamp-2 mb-2 break-words" title={displayTitle}>
                        {displayTitle}
                    </h3>
                    {/* The score alone says how much, not why. One line from
                        the selection pass on what this moment has going for it. */}
                    {clip.why && (
                        <div
                            className="relative mb-2"
                            onMouseEnter={() => setWhyOpen(true)}
                            onMouseLeave={() => setWhyOpen(false)}
                        >
                            <p
                                ref={whyRef}
                                className={`text-xs text-muted leading-snug line-clamp-2 break-words ${whyClamped ? 'cursor-pointer' : ''}`}
                                onClick={() => whyClamped && setWhyOpen(v => !v)}
                                aria-label="why openshorts picked this moment"
                            >
                                {clip.why}
                            </p>
                            {whyClamped && whyOpen && (
                                <div
                                    role="tooltip"
                                    className="absolute left-0 right-0 top-full mt-1 z-20 bg-paper border border-rule rounded-input px-3 py-2 text-xs text-ink leading-snug shadow-lg"
                                >
                                    {clip.why}
                                </div>
                            )}
                        </div>
                    )}
                    <div className="flex flex-wrap gap-1.5">
                        {selectionLabel && (
                            <span className={`readout px-2 py-0.5 rounded-full shrink-0 ${
                                clip.selection_method === 'local' ? 'text-muted' : 'text-brass'
                            }`}>
                                {selectionLabel}
                            </span>
                        )}
                        {durationReadout && <span className="readout bg-paper3 px-2 py-0.5 rounded-full shrink-0">{durationReadout}</span>}
                        {resolution && <span className="readout bg-paper3 px-2 py-0.5 rounded-full shrink-0">{resolution}</span>}
                        {isPro && <span className="readout bg-paper3 px-2 py-0.5 rounded-full shrink-0 text-brass">pro mode</span>}
                        {!isPro && clip.pro_suggested && <span className="readout bg-paper3 px-2 py-0.5 rounded-full shrink-0 text-brass">pro recommended</span>}
                        <span className="readout bg-paper3 px-2 py-0.5 rounded-full shrink-0">#shorts</span>
                        <span className="readout bg-paper3 px-2 py-0.5 rounded-full shrink-0">#viral</span>
                    </div>
                </div>

                {/* Descriptions (compact) — full text lives in the modal */}
                <div className="flex-1 min-h-0 space-y-2 mb-4">
                    <div className="bg-paper rounded-input px-3 py-2 border border-rule flex items-center gap-2 min-w-0 overflow-hidden">
                        <span className="eyebrow shrink-0">YOUTUBE</span>
                        <p className="text-xs text-ink2 truncate flex-1 min-w-0">
                            {displayTitle}
                        </p>
                        <button
                            onClick={() => handleCopy('youtube', displayTitle)}
                            aria-label="copy youtube title"
                            className="p-1 rounded-full text-muted hover:text-brass transition-colors shrink-0"
                        >
                            {copied === 'youtube' ? <Check size={14} className="text-ok" /> : <Copy size={14} />}
                        </button>
                    </div>

                    <div className="bg-paper rounded-input px-3 py-2 border border-rule flex items-center gap-2 min-w-0 overflow-hidden">
                        <span className="eyebrow shrink-0">TIKTOK · IG</span>
                        <p className="text-xs text-ink2 truncate flex-1 min-w-0">
                            {socialCaption}
                        </p>
                        <button
                            onClick={() => handleCopy('caption', socialCaption)}
                            aria-label="copy caption"
                            className="p-1 rounded-full text-muted hover:text-brass transition-colors shrink-0"
                        >
                            {copied === 'caption' ? <Check size={14} className="text-ok" /> : <Copy size={14} />}
                        </button>
                    </div>

                    <button
                        onClick={() => setShowDescModal(true)}
                        className="w-full flex items-center justify-center gap-2 py-2 rounded-input border border-dashed border-rule text-xs lowercase text-muted hover:text-brass hover:border-rule2 transition-colors"
                    >
                        <FileText size={14} /> view descriptions
                    </button>
                </div>

                {/* Per-clip SEO/AEO/GEO copy: preview and edit only. Nothing
                    here posts; the user copies what they want. */}
                <ClipMetadataPanel jobId={jobId} clip={clip} index={index}
                    onRecordChange={setClipMetadata} />

                {/* Error Message */}
                {editError && (
                    <div className="mb-3 px-3 py-2 rounded-input text-xs text-danger bg-[color-mix(in_oklab,var(--color-danger)_10%,transparent)] flex items-center gap-2">
                        <AlertCircle size={14} className="shrink-0" />
                        {editError}
                    </div>
                )}

                {canSwitchMode && !isPro && clip.pro_suggested && (
                    <button
                        onClick={handleMode}
                        disabled={isSwitchingMode}
                        className="mb-3 w-full flex items-center gap-3 px-3 py-2.5 rounded-input border border-brass bg-brass/10 hover:bg-brass/20 text-left transition-colors disabled:opacity-70"
                    >
                        {isSwitchingMode
                            ? <Loader2 size={20} className="animate-spin text-brass shrink-0" />
                            : <Sparkles size={20} className="text-brass shrink-0" />}
                        <span className="min-w-0">
                            <span className="block text-sm font-semibold text-ink">
                                {isSwitchingMode ? 'Rendering pro mode…' : 'Try pro mode on this clip'}
                            </span>
                            <span className="block text-[11px] leading-snug text-ink2">
                                One person talking: tighter frame on the face, pauses cut, cinematic look. One click back to normal.
                            </span>
                        </span>
                    </button>
                )}
                {canSwitchMode && (isPro || !clip.pro_suggested) && (
                    <p className="mb-2 text-[11px] leading-snug text-muted">
                        {isPro
                            ? 'Pro mode is on: tighter frame on the face, pauses cut, cinematic look. You can switch back to normal any time.'
                            : 'Pro mode is recommended only for podcasts and talking-head clips, where the picture is one person speaking.'}
                    </p>
                )}

                {/* Actions Footer */}
                <div className="grid grid-cols-[repeat(auto-fill,minmax(104px,1fr))] gap-2 mt-auto pt-4 border-t border-rule">
                    {onEditClip && (
                        <button
                            onClick={() => onEditClip(index)}
                            className={QUIET_BTN}
                        >
                            <Scissors size={16} className="text-muted group-hover:text-brass transition-colors shrink-0" />
                            edit clip
                        </button>
                    )}

                    {onReframeClip && (
                        <button
                            onClick={() => onReframeClip(index)}
                            className={QUIET_BTN}
                        >
                            <Crosshair size={16} className="text-muted group-hover:text-brass transition-colors shrink-0" />
                            reframing
                        </button>
                    )}

                    {canSwitchMode && (
                        <button
                            onClick={handleMode}
                            disabled={isSwitchingMode}
                            title="Pro mode: tighter frame on the face, pauses cut, cinematic look. Recommended for podcasts and talking-head clips."
                            className={!isPro && clip.pro_suggested
                                ? 'btn-primary flex-col gap-1 py-2.5 sm:py-2 px-1 text-[11px] leading-none rounded-input whitespace-nowrap'
                                : QUIET_BTN}
                        >
                            {isSwitchingMode
                                ? <Loader2 size={16} className={`animate-spin shrink-0 ${!isPro && clip.pro_suggested ? '' : 'text-brass'}`} />
                                : <Sparkles size={16} className={!isPro && clip.pro_suggested ? 'shrink-0' : `${isPro ? 'text-brass' : 'text-muted'} group-hover:text-brass transition-colors shrink-0`} />}
                            {isSwitchingMode ? 'rendering…' : isPro ? 'normal mode' : 'pro mode'}
                        </button>
                    )}

                    <button
                        onClick={handleAutoEdit}
                        disabled={isEditing}
                        className={QUIET_BTN}
                    >
                        {isEditing ? <Loader2 size={16} className="animate-spin text-brass shrink-0" /> : <Wand2 size={16} className="text-muted group-hover:text-brass transition-colors shrink-0" />}
                        {isEditing ? 'editing…' : 'auto edit'}
                    </button>

                    <button
                        onClick={() => setShowSubtitleModal(true)}
                        disabled={isSubtitling}
                        className={QUIET_BTN}
                    >
                        {isSubtitling ? <Loader2 size={16} className="animate-spin text-brass shrink-0" /> : <Type size={16} className="text-muted group-hover:text-brass transition-colors shrink-0" />}
                        {isSubtitling ? 'adding…' : 'subtitles'}
                    </button>

                    <button
                        onClick={() => setShowHookModal(true)}
                        disabled={isHooking}
                        className={QUIET_BTN}
                    >
                        {isHooking ? <Loader2 size={16} className="animate-spin text-brass shrink-0" /> : <Wand2 size={16} className="text-muted group-hover:text-brass transition-colors shrink-0" />}
                        {isHooking ? 'saving…' : 'edit hook'}
                    </button>

                    <button
                        onClick={() => setShowTranslateModal(true)}
                        disabled={isTranslating}
                        className={QUIET_BTN}
                    >
                        {isTranslating ? <Loader2 size={16} className="animate-spin text-brass shrink-0" /> : <Languages size={16} className="text-muted group-hover:text-brass transition-colors shrink-0" />}
                        {isTranslating ? 'translating…' : 'dub voice'}
                    </button>

                    <button
                        onClick={() => setShowModal(true)}
                        className="btn-primary flex-col gap-1 py-2.5 sm:py-2 px-1 text-[11px] leading-none rounded-input whitespace-nowrap"
                    >
                        <Share2 size={16} className="shrink-0" /> post
                    </button>
                    <button
                        onClick={(e) => {
                            e.preventDefault();
                            // Free clips are watermarked — surface the upsell once
                            // before the first download, then get out of the way.
                            if (plan === 'free' && !watermarkNoticeDismissed(jobId)) {
                                setShowWatermarkModal(true);
                                return;
                            }
                            downloadClip();
                        }}
                        className={`${QUIET_BTN}${onEditClip ? ' col-span-2' : ''}`}
                    >
                        <Download size={16} className="text-muted group-hover:text-brass transition-colors shrink-0" />
                        {downloadPct === null ? 'download' : `downloading ${downloadPct}%`}
                    </button>
                </div>
            </div>

            {/* Descriptions Modal */}
            <Modal
                isOpen={showDescModal}
                onClose={() => setShowDescModal(false)}
                eyebrow="GENERATED COPY"
                title="descriptions"
                size="md"
            >
                <div className="space-y-4">
                    <div>
                        <div className="flex items-center justify-between gap-2 mb-1.5">
                            <label className="eyebrow">YOUTUBE TITLE</label>
                            <button
                                onClick={() => handleCopy('youtube', displayTitle)}
                                aria-label="copy youtube title"
                                className="p-1 rounded-full text-muted hover:text-brass transition-colors shrink-0"
                            >
                                {copied === 'youtube' ? <Check size={14} className="text-ok" /> : <Copy size={14} />}
                            </button>
                        </div>
                        <p className="text-sm text-ink2 select-all break-words bg-paper rounded-input p-3 border border-rule">
                            {displayTitle}
                        </p>
                    </div>

                    {metadataYoutubeDescription && (
                        <div>
                            <label className="eyebrow">YOUTUBE DESCRIPTION</label>
                            <p className="mt-1 text-sm text-ink2 select-all break-words bg-paper rounded-input p-3 border border-rule whitespace-pre-wrap">
                                {metadataYoutubeDescription}
                            </p>
                        </div>
                    )}

                    <div>
                        <div className="flex items-center justify-between gap-2 mb-1.5">
                            <label className="eyebrow">TIKTOK CAPTION</label>
                            <button
                                onClick={() => handleCopy('caption', metadataTiktok?.caption || clip.video_description_for_tiktok || clip.video_description_for_instagram)}
                                aria-label="copy caption"
                                className="p-1 rounded-full text-muted hover:text-brass transition-colors shrink-0"
                            >
                                {copied === 'caption' ? <Check size={14} className="text-ok" /> : <Copy size={14} />}
                            </button>
                        </div>
                        <p className="text-sm text-ink2 select-all break-words bg-paper rounded-input p-3 border border-rule whitespace-pre-wrap">
                            {metadataTiktok?.caption || clip.video_description_for_tiktok || clip.video_description_for_instagram}
                        </p>
                        {metadataTiktok?.hashtags?.length > 0 && (
                            <p className="mt-1 text-xs text-brass break-words">{metadataTiktok.hashtags.join(' ')}</p>
                        )}
                    </div>

                    {metadataInstagram?.caption && (
                        <div>
                            <div className="flex items-center justify-between gap-2 mb-1.5">
                                <label className="eyebrow">INSTAGRAM CAPTION</label>
                                <button
                                    onClick={() => handleCopy('instagram', metadataInstagram.caption)}
                                    aria-label="copy instagram caption"
                                    className="p-1 rounded-full text-muted hover:text-brass transition-colors shrink-0"
                                >
                                    {copied === 'instagram' ? <Check size={14} className="text-ok" /> : <Copy size={14} />}
                                </button>
                            </div>
                            <p className="text-sm text-ink2 select-all break-words bg-paper rounded-input p-3 border border-rule whitespace-pre-wrap">
                                {metadataInstagram.caption}
                            </p>
                            {metadataInstagram.hashtags?.length > 0 && (
                                <p className="mt-1 text-xs text-brass break-words">{metadataInstagram.hashtags.join(' ')}</p>
                            )}
                        </div>
                    )}
                </div>
            </Modal>

            {/* Post Modal */}
            <Modal
                isOpen={showModal}
                onClose={() => setShowModal(false)}
                eyebrow="PUBLISH"
                title="post clip"
                size="md"
                footer={
                    !hasAnyDestination && showConnectYouTube && !ytLoading ? (
                        <div className="flex flex-col sm:flex-row gap-2 w-full">
                            <button
                                type="button"
                                onClick={handleConnectYouTube}
                                disabled={ytConnecting}
                                className="btn-primary w-full"
                            >
                                {ytConnecting ? <Loader2 size={16} className="animate-spin" /> : <Youtube size={16} />}
                                {reauthYouTubeAccounts.length
                                    ? 'reconnect youtube'
                                    : (youtubeConfigured === false ? 'open connected accounts' : 'connect youtube')}
                            </button>
                            {noAccountsConnected && (
                                <button type="button" onClick={handleConnectAccounts} className="btn-quiet w-full sm:w-auto shrink-0">
                                    <Link2 size={16} /> connect accounts
                                </button>
                            )}
                        </div>
                    ) : noAccountsConnected ? (
                        <button type="button" onClick={handleConnectAccounts} className="btn-primary w-full">
                            <Link2 size={16} /> connect accounts
                        </button>
                    ) : (
                        <button
                            type="button"
                            onClick={handlePost}
                            disabled={posting || !canPost || Object.keys(platforms).every((k) => !platforms[k])}
                            className="btn-primary w-full"
                        >
                            {posting ? <><Loader2 size={16} className="animate-spin" /> {isScheduling ? 'scheduling…' : 'publishing…'}</> : <><Share2 size={16} /> {isScheduling ? 'schedule post' : 'publish now'}</>}
                        </button>
                    )
                }
            >
                {!isApproved && (
                    <div className="mb-4 px-3 py-2 rounded-input text-xs text-warn bg-[color-mix(in_oklab,var(--color-warn)_10%,transparent)] flex items-start gap-2">
                        <AlertCircle size={14} className="mt-0.5 shrink-0" />
                        <div className="lowercase">approve this clip before selecting it for publishing.</div>
                    </div>
                )}

                {ytLoading && !hasAnyDestination && (
                    <div className="mb-4 px-3 py-2 rounded-input text-xs text-muted bg-paper border border-rule flex items-center gap-2">
                        <Loader2 size={14} className="animate-spin text-brass shrink-0" />
                        <span className="lowercase">checking connected youtube channels…</span>
                    </div>
                )}

                {!ytLoading && showConnectYouTube && (
                    <div className="mb-4 px-3 py-2.5 rounded-input text-xs border border-rule bg-paper flex flex-wrap items-center justify-between gap-2">
                        <div className="flex items-start gap-2 min-w-0 flex-1 text-ink2">
                            <Youtube size={14} className="mt-0.5 shrink-0 text-brass" />
                            <div className="lowercase">
                                {reauthYouTubeAccounts.length
                                    ? 'your youtube channel needs to be reconnected before direct publishing.'
                                    : youtubeConfigured === false
                                        ? 'direct youtube oauth is not configured on this server yet.'
                                        : 'no youtube channel connected yet — connect your youtube channel to publish directly.'}
                            </div>
                        </div>
                        <button
                            type="button"
                            onClick={handleConnectYouTube}
                            disabled={ytConnecting}
                            className="btn-quiet px-3 py-1.5 text-xs shrink-0"
                        >
                            {ytConnecting ? <Loader2 size={12} className="animate-spin" /> : <Youtube size={12} />}
                            {reauthYouTubeAccounts.length
                                ? 'reconnect youtube'
                                : (youtubeConfigured === false ? 'connected accounts' : 'connect youtube')}
                        </button>
                    </div>
                )}

                {noAccountsConnected && (
                    <div className="mb-4 px-3 py-2 rounded-input text-xs text-warn bg-[color-mix(in_oklab,var(--color-warn)_10%,transparent)] flex items-start gap-2">
                        <AlertCircle size={14} className="mt-0.5 shrink-0" />
                        <div className="lowercase">no upload-post social accounts connected yet — link tiktok, instagram, facebook, linkedin, threads or bluesky to publish there.</div>
                    </div>
                )}

                {/* Both the title/description fields below and the schedule
                    button are downstream of this: on a tiktok draft neither
                    travels. See TikTokDraftNotice. */}
                {platforms.tiktok && <TikTokDraftNotice />}

                <div className="space-y-4">
                    {/* Title & Description */}
                    <div>
                        <label className="eyebrow block mb-1.5">TITLE</label>
                        <input
                            type="text"
                            value={postTitle}
                            onChange={(e) => setPostTitle(e.target.value)}
                            className="input-field"
                            placeholder="enter a catchy title…"
                            maxLength={200}
                        />
                    </div>

                    <div>
                        <label className="eyebrow block mb-1.5">CAPTION</label>
                        <textarea
                            value={postDescription}
                            onChange={(e) => setPostDescription(e.target.value)}
                            rows={4}
                            className="input-field resize-none"
                            placeholder="write a caption for your post…"
                            maxLength={5000}
                        />
                    </div>

                    {/* Scheduling */}
                    <div className="p-3 bg-paper rounded-input border border-rule">
                        <label className="flex items-center justify-between cursor-pointer">
                            <span className="flex items-center gap-2 text-sm text-ink2 lowercase">
                                <Calendar size={16} className={isScheduling ? 'text-brass' : 'text-muted'} /> schedule post
                            </span>
                            <input
                                type="checkbox"
                                checked={isScheduling}
                                onChange={(e) => setIsScheduling(e.target.checked)}
                                className="w-4 h-4 accent-brass cursor-pointer"
                            />
                        </label>

                        {isScheduling && (
                            <div className="mt-3 animate-fade">
                                <label className="eyebrow block mb-1.5">DATE · TIME</label>
                                <input
                                    type="datetime-local"
                                    value={scheduleDate}
                                    onChange={(e) => setScheduleDate(e.target.value)}
                                    className="input-field [color-scheme:dark]"
                                />
                            </div>
                        )}
                    </div>

                    {/* Platforms */}
                    <div>
                        <label className="eyebrow block mb-2">PLATFORMS</label>
                        <SegmentedControl
                            multi
                            columns={4}
                            options={platformOptions}
                            value={Object.keys(platforms).filter(k => platforms[k])}
                            onChange={(arr) => {
                                userTouchedPlatformsRef.current = true;
                                setPlatforms(flagsFromList(arr));
                            }}
                        />
                    </div>

                    {/* Direct YouTube options */}
                    {platforms.youtube && hasDirectYouTube && (
                        <div className="p-3 bg-paper rounded-input border border-rule space-y-3">
                            <div>
                                <label className="eyebrow block mb-1.5">YOUTUBE CHANNEL</label>
                                <select
                                    value={youtubeAccountId}
                                    onChange={(e) => setYoutubeAccountId(e.target.value)}
                                    className="input-field py-2 text-xs"
                                    aria-label="YouTube channel"
                                >
                                    {connectedYouTubeAccounts.map((account) => (
                                        <option key={account.id} value={account.id}>
                                            {account.channel_title || account.channel_id}
                                        </option>
                                    ))}
                                </select>
                                {connectedYouTubeAccounts.find((a) => a.id === youtubeAccountId)?.channel_id && (
                                    <span className="readout mt-1 block truncate">
                                        {connectedYouTubeAccounts.find((a) => a.id === youtubeAccountId).channel_id}
                                    </span>
                                )}
                            </div>

                            <div>
                                <label className="eyebrow block mb-1.5">PRIVACY</label>
                                <select
                                    value={ytPrivacy}
                                    onChange={(e) => setYtPrivacy(e.target.value)}
                                    className="input-field py-2 text-xs"
                                    aria-label="YouTube privacy"
                                >
                                    {YOUTUBE_PRIVACY_OPTIONS.map((opt) => (
                                        <option key={opt.value} value={opt.value}>
                                            {opt.label}
                                        </option>
                                    ))}
                                </select>
                            </div>

                            <label className="flex items-start gap-2 text-xs text-ink2 lowercase cursor-pointer">
                                <input
                                    type="checkbox"
                                    checked={ytMadeForKids}
                                    onChange={(e) => setYtMadeForKids(e.target.checked)}
                                    className="mt-0.5 w-4 h-4 accent-brass cursor-pointer"
                                />
                                <span>made for kids (youtube requires this to be declared)</span>
                            </label>
                        </div>
                    )}

                    {postResult && (
                        <div className="flex flex-wrap items-center justify-between gap-2">
                            <div className={postResult.success ? 'badge-ok' : 'badge-danger'}>
                                {postResult.success ? <Check size={12} className="shrink-0" /> : <AlertCircle size={12} className="shrink-0" />}
                                {postResult.msg}
                            </div>
                            {postResult.directQueued && onOpenPublishing && (
                                <button
                                    type="button"
                                    onClick={() => {
                                        setShowModal(false);
                                        onOpenPublishing();
                                    }}
                                    className="text-xs text-brass hover:text-ink underline lowercase"
                                >
                                    open publishing →
                                </button>
                            )}
                        </div>
                    )}
                </div>
            </Modal>

            <SubtitleModal
                isOpen={showSubtitleModal}
                onClose={() => setShowSubtitleModal(false)}
                onGenerate={handleSubtitle}
                onApplyAll={onBulkSubtitle ? async (options) => {
                    await onBulkSubtitle(options);
                    setShowSubtitleModal(false);
                } : undefined}
                onRemove={handleRemoveSubtitles}
                bulkCount={clipCount}
                bulkProgress={bulkProgress}
                isProcessing={isSubtitling || (bulkProgress?.running ?? false)}
                videoUrl={originalVideoUrl}
                jobId={jobId}
                clipIndex={index}
                existingHook={activeLayers.hook}
            />

            <HookModal
                isOpen={showHookModal}
                onClose={() => setShowHookModal(false)}
                onGenerate={handleHook}
                isProcessing={isHooking}
                videoUrl={originalVideoUrl}
                initialText={clip.viral_hook_text}
                durationInSeconds={clip.end && clip.start ? clip.end - clip.start : 30}
                existingSubtitles={activeLayers.subtitles}
                hasCaptions={!!activeLayers.subtitles || /(^|_)subtitled_/.test(serverVideoFile || '')}
                serverRender={hasServerBurns}
                burnedHook={burnedHook}
                onRemove={burnedHook ? handleRemoveHook : null}
            />

            <TranslateModal
                isOpen={showTranslateModal}
                onClose={() => setShowTranslateModal(false)}
                onTranslate={handleTranslate}
                isProcessing={isTranslating}
                videoUrl={currentVideoUrl}
                hasApiKey={!!elevenLabsKey}
            />

            {showWatermarkModal && (
                <WatermarkModal
                    source="download"
                    jobId={jobId}
                    onUpgrade={onUpgrade}
                    onClose={() => setShowWatermarkModal(false)}
                    onContinue={downloadClip}
                />
            )}

        </div>
    );
}
