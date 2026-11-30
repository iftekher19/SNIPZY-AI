const START = /^PIPELINE_STAGE_START (\{.*\})$/;
const END = /^PIPELINE_STAGE_END (\{.*\})$/;

const LABELS = {
  youtube_download: 'Downloading the source video',
  audio_prefetch: 'Preparing audio while the video downloads',
  analysis_bundle_prepare: 'Preparing audio and a scene proxy',
  audio_activity_analysis: 'Analyzing speech activity',
  sampled_scene_analysis: 'Analyzing sampled scenes',
  audio_extraction: 'Extracting audio',
  transcription_total: 'Transcribing audio',
  faster_whisper_cuda_transcription: 'Running Faster-Whisper on the GPU',
  faster_whisper_cpu_transcription: 'Running Faster-Whisper on the CPU',
  faster_whisper_cpu_fallback: 'Transcribing on the CPU fallback',
  highlight_detection: 'Detecting highlight moments',
  gemini_highlight_rerank: 'Reranking highlights with Gemini',
  local_visual_highlights: 'Scoring sampled visual activity',
  gemini_layout_detection: 'Choosing the video layout',
  gemini_subtitle_detection: 'Checking for subtitles already in the video',
  clip_generation: 'Generating clips',
  first_clip_render: 'Rendering the first playable clip',
  clip_render_whole: 'Rendering the full video',
};

const labelFor = (name) => {
  if (LABELS[name]) return LABELS[name];
  const clip = /^clip_render_(\d+)$/.exec(name);
  if (clip) return `Rendering clip ${clip[1]}`;
  return name.replaceAll('_', ' ');
};

export function pipelineProgress(logs, now = Date.now(), durableState = null) {
  const active = new Map();
  for (const line of logs || []) {
    const text = String(line);
    const start = START.exec(text);
    const end = END.exec(text);
    try {
      if (start) {
        const event = JSON.parse(start[1]);
        if (event.stage && event.at) active.set(event.stage, event.at);
      } else if (end) {
        const event = JSON.parse(end[1]);
        active.delete(event.stage);
      }
    } catch (_) { /* Ignore a malformed progress marker; job status still polls. */ }
  }
  const current = [...active.entries()].at(-1);
  const stage = current?.[0] || durableState?.stage;
  const startedAt = current?.[1] || durableState?.stage_started_at;
  if (!stage || stage === 'queued' || stage === 'between_stages') return null;
  const startedMs = Date.parse(startedAt);
  // The backend's own percentage for this stage (the source download), never
  // one left over from a stage that has already ended.
  const percent = durableState?.progress?.stage === stage
    && Number.isFinite(durableState.progress.percent)
    ? Math.round(durableState.progress.percent) : null;
  return {
    stage,
    label: labelFor(stage),
    percent,
    elapsedSeconds: Number.isFinite(startedMs)
      ? Math.max(0, Math.floor((now - startedMs) / 1000)) : null,
  };
}

export function formatElapsed(seconds) {
  if (!Number.isFinite(seconds)) return '';
  const minutes = Math.floor(seconds / 60);
  const remainder = seconds % 60;
  return minutes ? `${minutes}m ${String(remainder).padStart(2, '0')}s` : `${remainder}s`;
}
