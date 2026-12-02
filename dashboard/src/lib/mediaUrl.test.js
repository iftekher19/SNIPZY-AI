// Regression suite for the blank-preview bug: a "#" in a clip filename used to
// end the URL at the fragment, so /videos answered 404 and the player showed
// 0:00. Run with: node --test src/lib/mediaUrl.test.js
import test from 'node:test';
import assert from 'node:assert/strict';

import { encodeMediaPath, isMediaPath } from './mediaUrl.js';

const JOB = '5640472f-5b63-451d-bad9-ce7a8245a710';
const HASH_CLIP = `${JOB}_V2_#2-1_clip_1.mp4`;

test('a "#" in a clip filename is percent-encoded, not left as a fragment', () => {
  const src = encodeMediaPath(`/videos/${JOB}/${HASH_CLIP}`);
  assert.equal(src, `/videos/${JOB}/${JOB}_V2_%232-1_clip_1.mp4`);
  assert.ok(!src.includes('#'));
});

test('a "?" inside a filename stays in the path', () => {
  assert.equal(
    encodeMediaPath(`/videos/${JOB}/ep?2_clip_1.mp4`),
    `/videos/${JOB}/ep%3F2_clip_1.mp4`,
  );
});

test('a media token query is preserved and follows the encoded path', () => {
  assert.equal(
    encodeMediaPath(`/videos/${JOB}/${HASH_CLIP}?mt=abc.def`),
    `/videos/${JOB}/${JOB}_V2_%232-1_clip_1.mp4?mt=abc.def`,
  );
});

test('already-encoded names are not double-encoded', () => {
  const once = encodeMediaPath(`/videos/${JOB}/${HASH_CLIP}`);
  assert.equal(encodeMediaPath(once), once);
});

test('spaces, "%" and unicode in a filename survive a round trip', () => {
  const media = '/videos/j/My clip 100% ✓_clip_1.mp4';
  const encoded = encodeMediaPath(media);
  assert.equal(decodeURIComponent(encoded), media);
});

test('ordinary names and non-media paths are left byte-identical', () => {
  assert.equal(encodeMediaPath(`/videos/${JOB}/${JOB}_clip_1.mp4`),
    `/videos/${JOB}/${JOB}_clip_1.mp4`);
  assert.equal(encodeMediaPath('/api/gallery/clips?limit=12&offset=0'),
    '/api/gallery/clips?limit=12&offset=0');
});

test('only /videos and /thumbnails count as media paths', () => {
  assert.equal(isMediaPath('/videos/j/c.mp4'), true);
  assert.equal(isMediaPath('/thumbnails/s/t.jpg'), true);
  assert.equal(isMediaPath('/api/videos'), false);
  assert.equal(isMediaPath('/apivideos/j/c.mp4'), false);
});
