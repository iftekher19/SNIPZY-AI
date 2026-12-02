import { fromDateTimeLocal } from '../components/publishing/format.js';

export const YOUTUBE_PRIVACY_OPTIONS = [
  { value: 'private', label: 'private — only you can see it' },
  { value: 'unlisted', label: 'unlisted — anyone with the link' },
  { value: 'public', label: 'public — listed on the channel' },
];

const VALID_PRIVACY = new Set(['private', 'unlisted', 'public']);
const DEFAULT_PREFERENCES = ['tiktok', 'instagram', 'youtube'];

export function resolvePostingState({
  clip,
  isManaged = false,
  uploadPostKey = '',
  uploadUserId = '',
  connectedPlatforms = null,
  youtubeAccounts = [],
  youtubeConfig = null,
  baseOptions = [],
} = {}) {
  const isApproved = String(clip?.approval_status || 'PENDING').toUpperCase() === 'APPROVED';
  const hasUploadPost = Boolean(isManaged || (uploadPostKey && uploadUserId));
  const accounts = Array.isArray(youtubeAccounts) ? youtubeAccounts : [];
  const connectedYouTubeAccounts = accounts.filter(
    (account) => account && account.status === 'CONNECTED' && account.id,
  );
  const reauthYouTubeAccounts = accounts.filter(
    (account) => account && account.status === 'REAUTH_REQUIRED',
  );
  const hasDirectYouTube = connectedYouTubeAccounts.length > 0;
  const youtubeConfigured = youtubeConfig === null || youtubeConfig === undefined
    ? null
    : Boolean(youtubeConfig.configured);

  const knownUploadPostConnections = Array.isArray(connectedPlatforms);
  const noUploadPostAccountsConnected = hasUploadPost
    && knownUploadPostConnections
    && connectedPlatforms.length === 0;

  const platformOptions = (Array.isArray(baseOptions) ? baseOptions : []).map((option) => {
    if (option.value === 'youtube') {
      if (hasDirectYouTube) {
        return { ...option, disabled: false, hint: undefined };
      }
      if (hasUploadPost && (!knownUploadPostConnections || connectedPlatforms.includes('youtube'))) {
        return { ...option, disabled: false, hint: undefined };
      }
      return {
        ...option,
        disabled: true,
        hint: reauthYouTubeAccounts.length ? 'reconnect needed' : 'not connected',
      };
    }

    if (!hasUploadPost) {
      return { ...option, disabled: true, hint: 'needs upload-post' };
    }
    if (knownUploadPostConnections && !connectedPlatforms.includes(option.value)) {
      return { ...option, disabled: true, hint: 'not connected' };
    }
    return { ...option, disabled: false, hint: undefined };
  });

  const availablePlatforms = platformOptions
    .filter((option) => !option.disabled)
    .map((option) => option.value);
  const hasAnyDestination = availablePlatforms.length > 0;
  const canPost = isApproved && hasAnyDestination;

  return {
    isApproved,
    hasUploadPost,
    connectedYouTubeAccounts,
    reauthYouTubeAccounts,
    hasDirectYouTube,
    youtubeConfigured,
    knownUploadPostConnections,
    noUploadPostAccountsConnected,
    platformOptions,
    availablePlatforms,
    hasAnyDestination,
    canPost,
    showConnectYouTube: !hasDirectYouTube,
  };
}

export function initialSelectedPlatforms({
  availablePlatforms = [],
  savedDefaults = null,
  defaultPlatforms = DEFAULT_PREFERENCES,
} = {}) {
  const available = Array.isArray(availablePlatforms) ? availablePlatforms : [];
  if (!available.length) return [];

  if (Array.isArray(savedDefaults)) {
    const matched = savedDefaults.filter((platform) => available.includes(platform));
    if (matched.length) return matched;
  }

  const preferred = defaultPlatforms.filter((platform) => available.includes(platform));
  return preferred.length ? preferred : [...available];
}

export function partitionPlatformsForSubmission({
  selectedPlatforms = [],
  hasDirectYouTube = false,
} = {}) {
  const selected = Array.isArray(selectedPlatforms) ? selectedPlatforms : [];
  const directYouTube = Boolean(hasDirectYouTube && selected.includes('youtube'));
  const uploadPostPlatforms = selected.filter(
    (platform) => !(platform === 'youtube' && hasDirectYouTube),
  );
  return { directYouTube, uploadPostPlatforms };
}

export function buildDirectYouTubePayload({
  jobId,
  clip,
  index,
  title = '',
  description = '',
  youtubeAccountId = '',
  privacyStatus = 'private',
  madeForKids = false,
  isScheduling = false,
  scheduleDate = '',
  timeZone = 'UTC',
  nowMs = Date.now(),
} = {}) {
  const accountId = String(youtubeAccountId || '').trim();
  if (!accountId) {
    throw new Error('Select a connected YouTube channel first.');
  }

  const rawIndex = clip?.render_index ?? clip?.clip_index ?? index;
  const clipIndex = Number(rawIndex);
  if (!Number.isInteger(clipIndex) || clipIndex < 0) {
    throw new Error('Clip index is invalid for publishing.');
  }

  const privacy = String(privacyStatus || 'private').trim().toLowerCase();
  if (!VALID_PRIVACY.has(privacy)) {
    throw new Error('Select Private, Unlisted, or Public visibility.');
  }

  const payload = {
    job_id: jobId,
    clip_index: clipIndex,
    platforms: ['youtube'],
    timezone: timeZone || 'UTC',
    youtube_account_id: accountId,
    youtube: {
      privacy_status: privacy,
      made_for_kids: Boolean(madeForKids),
    },
  };

  const trimmedTitle = String(title || '').trim();
  const trimmedDescription = String(description || '').trim();
  if (trimmedTitle) payload.title = trimmedTitle;
  if (trimmedDescription) payload.description = trimmedDescription;

  if (isScheduling) {
    const iso = fromDateTimeLocal(scheduleDate);
    if (!iso) {
      throw new Error('Please select a valid date and time.');
    }
    if (new Date(iso).getTime() < nowMs - 60000) {
      throw new Error('That time is in the past. Pick a later one.');
    }
    payload.scheduled_at = iso;
  }

  return payload;
}

export function createIdempotencyKey(prefix = 'pub') {
  const random = typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
    ? crypto.randomUUID()
    : `${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
  return `${prefix}-${random}`;
}
