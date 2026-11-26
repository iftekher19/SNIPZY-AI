import React, { useEffect, useState } from 'react';
import { HardDrive, Settings2, Subtitles, Video } from 'lucide-react';
import { SOCIAL_PLATFORMS } from '../lib/socialPlatforms';
import { CAPTION_PRESETS } from '../lib/captionPresets';

const DEFAULT_PLATFORMS = SOCIAL_PLATFORMS.filter((p) => p.byDefault).map((p) => p.value);

function readValue(key, fallback) {
  try { const value = localStorage.getItem(key); return value ?? fallback; } catch { return fallback; }
}

function readPlatforms() {
  try {
    const value = JSON.parse(localStorage.getItem('snipzy_default_publish_platforms') || 'null');
    return Array.isArray(value) ? value.filter((item) => typeof item === 'string') : DEFAULT_PLATFORMS;
  } catch { return DEFAULT_PLATFORMS; }
}

function SettingField({ label, help, children }) {
  return <label className="block"><span className="block text-sm text-ink2">{label}</span>{children}{help && <span className="mt-1 block text-xs leading-relaxed text-muted">{help}</span>}</label>;
}

export default function DashboardPreferences({ localLlm }) {
  const [target, setTarget] = useState(() => readValue('snipzy_default_target_clips', ''));
  const [minimum, setMinimum] = useState(() => readValue('snipzy_default_clip_min_seconds', '30'));
  const [maximum, setMaximum] = useState(() => readValue('snipzy_default_clip_max_seconds', '60'));
  const [caption, setCaption] = useState(() => readValue('snipzy_caption_preset', 'default'));
  const [platforms, setPlatforms] = useState(readPlatforms);
  const [saved, setSaved] = useState(false);
  const targetNumber = target.trim() === '' ? null : Number(target);
  const minimumNumber = Number(minimum);
  const maximumNumber = Number(maximum);
  const validationError = targetNumber !== null && (!Number.isInteger(targetNumber) || targetNumber < 1 || targetNumber > 15)
    ? 'Target clips must be a whole number from 1 to 15.'
    : !Number.isInteger(minimumNumber) || minimumNumber < 5 || minimumNumber > 175
      ? 'Minimum duration must be a whole number from 5 to 175 seconds.'
      : !Number.isInteger(maximumNumber) || maximumNumber < 10 || maximumNumber > 180
        ? 'Maximum duration must be a whole number from 10 to 180 seconds.'
        : maximumNumber < minimumNumber + 5
          ? 'Maximum duration must be at least 5 seconds longer than the minimum.'
          : '';

  useEffect(() => {
    if (validationError) { setSaved(false); return undefined; }
    try {
      localStorage.setItem('snipzy_default_target_clips', target);
      localStorage.setItem('snipzy_default_clip_min_seconds', minimum);
      localStorage.setItem('snipzy_default_clip_max_seconds', maximum);
      localStorage.setItem('snipzy_caption_preset', caption);
      localStorage.setItem('snipzy_default_publish_platforms', JSON.stringify(platforms));
      setSaved(true);
      const timer = setTimeout(() => setSaved(false), 1200);
      return () => clearTimeout(timer);
    } catch { setSaved(false); return undefined; }
  }, [target, minimum, maximum, caption, platforms, validationError]);

  const togglePlatform = (value) => setPlatforms((current) => (
    current.includes(value) ? current.filter((item) => item !== value) : [...current, value]
  ));

  return (
    <div className="card mb-8 p-4 sm:p-6">
      <div className="mb-5 flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-3"><span className="flex h-9 w-9 items-center justify-center rounded-input bg-paper3 text-brass"><Settings2 size={17} /></span><div><h2 className="font-display text-lg text-ink">Workspace defaults</h2><p className="text-xs text-muted">Saved in this browser and reused by the existing clip workflow.</p></div></div>
        <span role="status" className="text-xs text-muted">{saved ? 'Saved' : 'Changes save automatically'}</span>
      </div>

      <div className="grid gap-6 lg:grid-cols-2">
        <section className="space-y-4">
          <h3 className="flex items-center gap-2 text-sm font-medium text-ink"><Video size={15} className="text-brass" /> AI and clip generation</h3>
          <div className="rounded-input border border-rule bg-paper/50 p-3 text-xs leading-relaxed text-muted">{localLlm ? 'A local OpenAI-compatible AI provider is configured on the server. Gemini can still be used for visual analysis when configured.' : 'Gemini can improve highlight selection when configured. Without a Gemini key, SNIPZY uses local transcript, speech, and scene signals; no key is required to generate clips.'}</div>
          <SettingField label="Target number of clips" help="Leave blank to let the AI choose. The server may return fewer clips when the source has fewer usable moments."><input type="number" min="1" max="15" step="1" value={target} onChange={(e) => setTarget(e.target.value)} placeholder="AI decides" className="input-field mt-2" /></SettingField>
          <div className="grid grid-cols-2 gap-3">
            <SettingField label="Minimum duration (seconds)"><input type="number" min="5" max="175" step="1" value={minimum} onChange={(e) => setMinimum(e.target.value)} className="input-field mt-2" /></SettingField>
            <SettingField label="Maximum duration (seconds)"><input type="number" min="10" max="180" step="1" value={maximum} onChange={(e) => setMaximum(e.target.value)} className="input-field mt-2" /></SettingField>
          </div>
          {validationError && <p role="alert" className="text-xs text-danger">{validationError} Invalid changes are not saved or sent to clip generation.</p>}
        </section>

        <section className="space-y-4">
          <h3 className="flex items-center gap-2 text-sm font-medium text-ink"><Subtitles size={15} className="text-brass" /> Subtitle preferences</h3>
          <SettingField label="Default caption style" help="Used when opening the subtitle editor for a clip. You can still change the style per clip."><select value={caption} onChange={(e) => setCaption(e.target.value)} className="input-field mt-2">{CAPTION_PRESETS.map(({ id, label }) => <option key={id} value={id}>{label}</option>)}</select></SettingField>
          <div>
            <p className="mb-2 text-sm text-ink2">Default publishing platforms</p>
            <div className="flex flex-wrap gap-2">{SOCIAL_PLATFORMS.map(({ value, label }) => <button type="button" key={value} aria-pressed={platforms.includes(value)} onClick={() => togglePlatform(value)} className={`rounded-full border px-3 py-1.5 text-xs transition-colors ${platforms.includes(value) ? 'border-brass/60 bg-brass/10 text-ink' : 'border-rule2 text-muted hover:text-ink2'}`}>{label}</button>)}</div>
            <p className="mt-2 text-xs text-muted">Selection applies as the initial choice in the existing publish dialog. Disconnected platforms remain unavailable.</p>
          </div>
        </section>

        <section className="space-y-3 lg:col-span-2">
          <h3 className="flex items-center gap-2 text-sm font-medium text-ink"><HardDrive size={15} className="text-brass" /> Storage</h3>
          <div className="grid gap-3 sm:grid-cols-2"><div className="rounded-input border border-rule bg-paper/50 p-3"><p className="text-sm text-ink2">Original videos and generated clips</p><p className="mt-1 text-xs leading-relaxed text-muted">Stored by the backend under its configured local upload/output directories. S3-compatible storage is optional and configured on the server.</p></div><div className="rounded-input border border-rule bg-paper/50 p-3"><p className="text-sm text-ink2">Server storage configuration</p><p className="mt-1 text-xs leading-relaxed text-muted">Read-only here. Change storage credentials and retention in the backend environment; those secrets are never sent to the browser.</p></div></div>
        </section>
      </div>
    </div>
  );
}

