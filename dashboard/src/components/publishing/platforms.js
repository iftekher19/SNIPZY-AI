import { createElement } from 'react';
import { Share2 } from 'lucide-react';
import { SOCIAL_PLATFORMS } from '../../lib/socialPlatforms';

// Mirrors `UploadPostAdapter.platforms` (publishing/adapters/upload_post.py).
// This is only the first-paint fallback: the dashboard immediately asks
// GET /api/publishing/platforms, which reads the configured adapter, so a
// destination this deployment cannot publish to is never offered.
export const ADAPTER_PLATFORMS = [
  'tiktok', 'instagram', 'youtube', 'facebook', 'linkedin', 'threads', 'bluesky',
];

const BY_VALUE = Object.fromEntries(SOCIAL_PLATFORMS.map((p) => [p.value, p]));

export const destination = (value) => {
  const key = String(value || '').toLowerCase();
  return BY_VALUE[key] || { value: key, label: key || 'Platform', Icon: Share2 };
};

export const destinationLabel = (value) => destination(value).label;

// Ordered by the app's own platform list so the composer never reshuffles
// between renders; an adapter platform the app has no icon for still appears.
export const supportedDestinations = (serverPlatforms) => {
  const offered = (Array.isArray(serverPlatforms) && serverPlatforms.length)
    ? serverPlatforms.map((value) => String(value || '').toLowerCase())
    : ADAPTER_PLATFORMS;
  const known = SOCIAL_PLATFORMS.map((p) => p.value).filter((value) => offered.includes(value));
  const extras = offered.filter((value) => !SOCIAL_PLATFORMS.some((p) => p.value === value));
  return [...known, ...extras];
};

export const destinationOptions = (values, { size = 15 } = {}) =>
  values.map((value) => {
    const meta = destination(value);
    return { value, label: meta.label, icon: createElement(meta.Icon, { size }) };
  });
