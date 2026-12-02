// Clip filenames are built from the source video's title, so they can legally
// contain characters a URL cannot carry raw. Job 5640472f (1-dec-2026) rendered
// "…_V2_#2-1_clip_1.mp4": in a <video src> the browser reads "#" as the start
// of a fragment, requests only "…_V2_", gets a 404 from /videos and shows a
// blank frame with a 0:00 duration. The file on disk was a healthy 30 s H.264.
//
// Encode the path on the way out instead of renaming files (or the database /
// metadata rows that point at them), and do it every time a URL is built, so
// clips rendered before this fix play again without regenerating anything.

const MEDIA_PREFIXES = ['/videos/', '/thumbnails/'];

export const isMediaPath = (path) => MEDIA_PREFIXES.some((prefix) => path.startsWith(prefix));

// Idempotent: an already-encoded name ("%23") is decoded once and re-encoded to
// the same bytes, so callers that hand us a signed URL are not double-encoded.
const encodeSegment = (segment) => {
  try {
    return encodeURIComponent(decodeURIComponent(segment));
  } catch (_) {
    // A lone "%" is legal in a filename but not a valid escape sequence.
    return encodeURIComponent(segment);
  }
};

// A query string only starts where a "key=" follows the "?"; anything else is
// part of the filename ("title?_clip_1.mp4"). Media URLs get their token
// (?mt=, ?exp=&sig=) appended after this runs.
const QUERY_START = /\?[^/?]*=/;

export const encodeMediaPath = (path) => {
  if (!path) return path;
  const match = QUERY_START.exec(path);
  const pathPart = match ? path.slice(0, match.index) : path;
  const query = match ? path.slice(match.index) : '';
  return pathPart.split('/').map(encodeSegment).join('/') + query;
};
