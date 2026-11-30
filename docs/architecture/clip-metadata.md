# Per-clip SEO, AEO and GEO metadata

Each rendered clip receives a YouTube title and description, TikTok and
Instagram captions, hashtags, search keywords, an AEO summary, GEO context,
entities, and topics. Metadata is preview and edit copy; it never publishes.

## Provider and input

`clip_metadata.py` slices the existing Faster-Whisper transcript to the clip's
`[start, end)` range and sends that text in one structured JSON request. No
video, audio, images, frames, clip title, hook, category, or source file is
sent to either provider. Groq's OpenAI-compatible endpoint is primary, using
`GROQ_API_KEY` and `CLIP_METADATA_GROQ_MODEL` (default
`openai/gpt-oss-20b`). If a Groq request fails and `GEMINI_API_KEY` is set,
Gemini Flash (`CLIP_METADATA_GEMINI_MODEL`, default `gemini-3.8-flash`) is
tried as a text-only fallback. Both keys are backend environment variables;
they are not sourced from frontend fields or request credentials.

The prompt is bounded to 2,500 transcript characters. The local SQLite
limiter enforces configurable per-provider RPM/TPM budgets and Groq's daily
request cap. Transient failures use exponential backoff; a provider quota
error tries the fallback and then leaves the clip pending for later
regeneration. Exact free-tier limits depend on the provider account, so the
local caps can be set to fit that account.

Two Groq behaviours matter operationally, both seen as misleading failures:

- Requests must send a `User-Agent`. Cloudflare in front of `api.groq.com`
  rejects urllib's default `Python-urllib/3.x` signature with HTTP 403 and body
  `error code: 1010` before the API key is checked, which looks like a bad key.
- `gpt-oss-20b` is a reasoning model, and its reasoning tokens are drawn from
  the completion budget. Unconstrained it spent 4,137 tokens reasoning on one
  real clip prompt and returned a truncated record; a 1,200-token cap failed
  every clip. `CLIP_METADATA_MAX_OUTPUT_TOKENS` defaults to 3,000 and
  `CLIP_METADATA_GROQ_REASONING_EFFORT` to `low` (the same clip then needed 6
  reasoning tokens). Set the effort variable to an empty string for a
  non-reasoning model.

## Storage and reliability

`output/<job_id>/clip_copy.json` stores one record per clip. Each successful
record contains `input_hash`, provider, and model. The cache key hashes the
exact transcript prompt and active provider/model configuration, so successful
unchanged responses are reused; changing transcript text or configuration
allows regeneration. Failed and pending records are not treated as cache hits.

Generation runs after video rendering. Provider, quota, validation, or missing
transcript failures never interrupt video processing and do not create guessed
transcript-only copy. The dashboard can retry a failed clip. Edited records
are preserved unless regeneration is explicitly forced. The `clip_copy.json`
name avoids colliding with job recovery's `*_metadata.json` files.

## API and implementation

| Piece | File |
| --- | --- |
| Generation, provider calls, storage, edits | `clip_metadata.py` |
| Post-render generation | `main.py` |
| Backend credential forwarding and endpoints | `app.py` |
| Dashboard panel | `dashboard/src/components/ClipMetadataPanel.jsx` |

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/jobs/<job_id>/clip-metadata` | one record per clip, including placeholders |
| PUT | `/api/jobs/<job_id>/clip-metadata/<clip_index>` | save user edits |
| POST | `/api/jobs/<job_id>/clip-metadata/<clip_index>/regenerate` | regenerate from that clip's transcript; body `{"force": bool}` |

`CLIP_METADATA=0` disables metadata generation. Video processing remains
successful when metadata generation is disabled or fails.

## Tests

`tests/test_clip_metadata.py` covers clip transcript slicing, structured
response validation, transcript-only prompts, per-clip records, cache keys,
retry/backoff, quota handling, edits, deduplication, and failure isolation.
`tests/test_clip_metadata_api.py` covers GET/PUT/POST, ownership failures,
forced regeneration, and missing-provider-key behavior.
