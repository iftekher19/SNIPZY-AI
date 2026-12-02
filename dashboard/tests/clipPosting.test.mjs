import test from 'node:test';
import assert from 'node:assert/strict';

import {
  buildDirectYouTubePayload,
  initialSelectedPlatforms,
  partitionPlatformsForSubmission,
  resolvePostingState,
} from '../src/lib/clipPosting.js';

const BASE_OPTIONS = [
  { value: 'tiktok', label: 'tiktok' },
  { value: 'instagram', label: 'instagram' },
  { value: 'youtube', label: 'youtube' },
  { value: 'facebook', label: 'facebook' },
  { value: 'linkedin', label: 'linkedin' },
  { value: 'threads', label: 'threads' },
  { value: 'bluesky', label: 'bluesky' },
];

const APPROVED_CLIP = {
  render_index: 2,
  approval_status: 'APPROVED',
  title: 'Approved Clip',
  description: 'Clip description',
};

const CONNECTED_YT = [
  {
    id: 'yt-acc-1',
    platform: 'youtube',
    channel_id: 'UC_personal_123',
    channel_title: 'Personal Channel',
    status: 'CONNECTED',
  },
  {
    id: 'yt-acc-2',
    platform: 'youtube',
    channel_id: 'UC_second_456',
    channel_title: 'Second Channel',
    status: 'CONNECTED',
  },
];

test('connected YouTube account enables YouTube destination without Upload-Post API key', () => {
  const state = resolvePostingState({
    clip: APPROVED_CLIP,
    isManaged: false,
    uploadPostKey: '',
    uploadUserId: '',
    connectedPlatforms: null,
    youtubeAccounts: CONNECTED_YT,
    youtubeConfig: { configured: true },
    baseOptions: BASE_OPTIONS,
  });

  assert.equal(state.isApproved, true);
  assert.equal(state.hasUploadPost, false);
  assert.equal(state.hasDirectYouTube, true);
  assert.equal(state.canPost, true);
  assert.equal(state.showConnectYouTube, false);
  assert.deepEqual(state.availablePlatforms, ['youtube']);
  assert.equal(state.connectedYouTubeAccounts.length, 2);
  assert.equal(state.connectedYouTubeAccounts[0].channel_title, 'Personal Channel');

  const ytOption = state.platformOptions.find((o) => o.value === 'youtube');
  const tiktokOption = state.platformOptions.find((o) => o.value === 'tiktok');
  assert.equal(ytOption.disabled, false);
  assert.equal(tiktokOption.disabled, true);
});

test('preselects connected YouTube when Upload-Post is not configured even if saved defaults lack YouTube', () => {
  const selected = initialSelectedPlatforms({
    availablePlatforms: ['youtube'],
    savedDefaults: ['tiktok', 'instagram'],
  });
  assert.deepEqual(selected, ['youtube']);
});

test('missing YouTube connection sets showConnectYouTube without requiring Upload-Post key', () => {
  const state = resolvePostingState({
    clip: APPROVED_CLIP,
    isManaged: false,
    uploadPostKey: '',
    uploadUserId: '',
    connectedPlatforms: null,
    youtubeAccounts: [],
    youtubeConfig: { configured: true },
    baseOptions: BASE_OPTIONS,
  });

  assert.equal(state.hasDirectYouTube, false);
  assert.equal(state.hasAnyDestination, false);
  assert.equal(state.canPost, false);
  assert.equal(state.showConnectYouTube, true);
  assert.equal(state.youtubeConfigured, true);
});

test('unapproved clip keeps canPost false even with connected YouTube account', () => {
  const pendingState = resolvePostingState({
    clip: { ...APPROVED_CLIP, approval_status: 'PENDING' },
    youtubeAccounts: CONNECTED_YT,
    youtubeConfig: { configured: true },
    baseOptions: BASE_OPTIONS,
  });
  assert.equal(pendingState.isApproved, false);
  assert.equal(pendingState.canPost, false);

  const rejectedState = resolvePostingState({
    clip: { ...APPROVED_CLIP, approval_status: 'REJECTED' },
    youtubeAccounts: CONNECTED_YT,
    youtubeConfig: { configured: true },
    baseOptions: BASE_OPTIONS,
  });
  assert.equal(rejectedState.isApproved, false);
  assert.equal(rejectedState.canPost, false);
});

test('platform partitioning routes direct YouTube separately from Upload-Post platforms', () => {
  const ytOnly = partitionPlatformsForSubmission({
    selectedPlatforms: ['youtube'],
    hasDirectYouTube: true,
  });
  assert.deepEqual(ytOnly, { directYouTube: true, uploadPostPlatforms: [] });

  const mixed = partitionPlatformsForSubmission({
    selectedPlatforms: ['tiktok', 'youtube', 'instagram'],
    hasDirectYouTube: true,
  });
  assert.deepEqual(mixed, {
    directYouTube: true,
    uploadPostPlatforms: ['tiktok', 'instagram'],
  });

  const uploadPostFallback = partitionPlatformsForSubmission({
    selectedPlatforms: ['tiktok', 'youtube'],
    hasDirectYouTube: false,
  });
  assert.deepEqual(uploadPostFallback, {
    directYouTube: false,
    uploadPostPlatforms: ['tiktok', 'youtube'],
  });
});

test('Upload-Post continues working independently when no direct YouTube account is connected', () => {
  const state = resolvePostingState({
    clip: APPROVED_CLIP,
    isManaged: false,
    uploadPostKey: 'up-key',
    uploadUserId: 'up-user',
    connectedPlatforms: ['tiktok', 'instagram'],
    youtubeAccounts: [],
    youtubeConfig: { configured: true },
    baseOptions: BASE_OPTIONS,
  });

  assert.equal(state.hasUploadPost, true);
  assert.equal(state.hasDirectYouTube, false);
  assert.equal(state.canPost, true);
  assert.deepEqual(state.availablePlatforms, ['tiktok', 'instagram']);
  assert.equal(state.showConnectYouTube, true);
});

test('buildDirectYouTubePayload forwards render_index, account ID, options, and optional schedule', () => {
  const payload = buildDirectYouTubePayload({
    jobId: 'e5f6a7b8-c901-4d2e-8f3a-4b5c6d7e8f90',
    clip: APPROVED_CLIP,
    index: 0,
    title: 'My Short Title',
    description: 'My Short Description',
    youtubeAccountId: 'yt-acc-2',
    privacyStatus: 'unlisted',
    madeForKids: true,
    isScheduling: true,
    scheduleDate: '2026-12-10T15:30',
    timeZone: 'America/New_York',
    nowMs: Date.parse('2026-12-02T12:00:00Z'),
  });

  assert.deepEqual(payload, {
    job_id: 'e5f6a7b8-c901-4d2e-8f3a-4b5c6d7e8f90',
    clip_index: 2,
    platforms: ['youtube'],
    timezone: 'America/New_York',
    youtube_account_id: 'yt-acc-2',
    youtube: {
      privacy_status: 'unlisted',
      made_for_kids: true,
    },
    title: 'My Short Title',
    description: 'My Short Description',
    scheduled_at: new Date('2026-12-10T15:30').toISOString(),
  });
});

test('buildDirectYouTubePayload rejects past schedule times and missing channel', () => {
  assert.throws(() => buildDirectYouTubePayload({
    jobId: 'e5f6a7b8-c901-4d2e-8f3a-4b5c6d7e8f90',
    clip: APPROVED_CLIP,
    index: 0,
    youtubeAccountId: '',
  }), /channel/i);

  assert.throws(() => buildDirectYouTubePayload({
    jobId: 'e5f6a7b8-c901-4d2e-8f3a-4b5c6d7e8f90',
    clip: APPROVED_CLIP,
    index: 0,
    youtubeAccountId: 'yt-acc-1',
    isScheduling: true,
    scheduleDate: '2026-12-01T10:00',
    nowMs: Date.parse('2026-12-02T12:00:00Z'),
  }), /past/i);
});
