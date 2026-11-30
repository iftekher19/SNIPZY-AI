# Video Intelligence Overhaul Roadmap

This checklist tracks the phased SNIPZY architecture request. It is additive:
the existing backend, jobs, media, database, and Docker volumes remain in place.

## Audit assessment

- The React dashboard calls a FastAPI application. `/api/process` validates a
  source, creates a filesystem job directory, queues work, and launches
  `main.py`; logs, resume manifests, and `CLIP_READY` markers carry progress.
- Self-hosted job state is primarily in memory plus filesystem manifests and
  output metadata. Cloud mode additionally stores completed projects and clips
  in PostgreSQL and object storage; it has no durable row for each live job
  transition.
- Normal input is URL or upload. Uploads can be sent in chunks, URL inspection
  and download paths have SSRF protections, and remote CPU workers use a closed
  job protocol. The standard pipeline includes Faster-Whisper, local/Gemini
  selection, scene analysis, FFmpeg/reframe, review, edit, and publish paths.
- The live path now accepts public YouTube Live via the existing yt-dlp
  dependency when YouTube exposes a clear muxed HLS rendition, public clear
  HLS, and compatible single-period DASH (muxed audio/video only). It
  maintains a bounded disk buffer,
  locally scores audio/speech/motion/scene signals, renders detected vertical
  clips in the background, and exposes authenticated session and clip APIs.
  Upcoming, recorded, private, DRM-protected streams, and separate DASH
  audio/video tracks remain unsupported. No YouTube cookies or credentials are
  used by live monitoring.
- The Generate button depends on valid source input and rights acknowledgement,
  not a Gemini key. Transcript and silent-video selection have local fallback.
  Publishing credentials are used by publishing actions. Optional AI effects,
  thumbnail, and other model-only tools remain separate Gemini features.
- The normal-video pipeline has queue recovery, output checks, GPU/NVENC
  guards, and a large test suite. Its job status vocabulary is smaller than the
  requested state machine, and the dashboard receives log/clip events through
  polling and markers rather than a shared event schema.
- Upload size and job concurrency are currently configured in `app.py` and
  environment variables; storage retention and job cleanup already exist.
  A separate system-wide temporary-storage quota does not exist; live capture
  has a byte cap, active-session limits, and terminal-buffer retention.

## Phases

- [x] Phase 1: repository and architecture audit.
- [x] Phase 2: remove credential gates for ordinary clip generation and make
  optional model credentials accurately described throughout UI, workers, and
  docs. The remote worker Compose key requirement is removed; persistent key
  nags are removed. A later audit also corrected stale self-hosting/pricing
  FAQs and settings text that called Gemini required. Selection fallback and
  key-free worker configuration pass host-available checks; pytest integration
  is not installed on this host.
- [x] Phase 3: atomic per-job state snapshots record active stages and ready
  clips; status polling and restart recovery expose them. Authenticated cancel
  stops the local child or revokes a remote claim and retains ready clips.
- [~] Phase 4: upload size is configurable with `MAX_FILE_SIZE_MB`; existing
  chunked/streamed upload and upload/output age and size retention caps remain
  in force. The default is 10240 MB (10 GB). Local worker attempts now direct
  Python/library temp files to unique private directories under each job and
  remove only that attempt directory after the child exits. Scratch use is
  checked after audio/proxy preparation, transcription, scene analysis, and
  each quality clip render;
  `PROCESSING_TEMP_MAX_GB` defaults to 8 (0 disables the stage-boundary cap).
  This is not an OS-enforced or cross-container aggregate quota, and a single
  stage can temporarily exceed the configured ceiling before its check.
- [~] Phase 5A: public YouTube Live metadata resolution (yt-dlp, no cookies),
  HLS, and compatible DASH parsing now sequence-number media segments,
  selects a bandwidth-bounded master variant, recognizes stream termination,
  rejects encrypted and byte-range content, validates public HTTP(S) sources,
  and captures clear fMP4 initialization segments without persisting signed
  URLs. YouTube live resolution is metadata-only, capped, short-lived in
  memory, and requires a clear muxed HLS rendition. DASH currently supports a
  single-period muxed representation with bounded SegmentTemplate
  timelines/durations or explicit SegmentList media; full DASH
  interoperability and live-source playback remain unverified.
- [x] Phase 5B: disk-backed ring buffer is bounded by duration and bytes,
  de-duplicates segment identities, pins segments in active renders, and
  recovers its index after restart, keeps out-of-order arrivals in sequence
  order, and does not persist signed segment URLs.
- [~] Phase 5C: an internal session manager captures finalized public YouTube
  HLS, compatible HLS, or compatible DASH segments, tracks reconnects and
  end-of-stream, persists resumable session state, and keeps signed media URLs
  out of status/log data. Authenticated
  create/status/stop APIs proxy through the split API to the engine, enforce
  ownership, and reserve/settle managed minutes. Restart recovery and account
  erasure are wired. Capture buffers have aggregate storage admission and
  retention that preserves rendered clip artifacts. Mocked ingestion,
  restart/buffer, and billing tests pass.
- [~] Phase 5D: local multi-signal event detection waits for post-roll, pins
  matching segments, and renders vertical clips in a bounded worker with
  NVENC-to-x264 fallback and output validation. Session status includes events
  and clip counts; ownership-checked clip URLs are available. A dashboard panel
  can start/stop monitoring, poll status, and preview/download clips. Tests use
  mocked analyzers and renderers; real HLS playback, A/V sync, NVENC, and
  concurrent-stream behavior remain unverified.
- [~] Phase 6: the normal pipeline starts a provisional local render before
  full transcription using one direct source read and a CPU-only FFmpeg
  center-crop. It no longer queues behind `GPU_PIPELINE_LOCK` or runs a
  separate intermediate cut. Optional Gemini layout selection also runs
  asynchronously and is applied only when ready for quality renders.
  Transcript/Gemini selection and subject-aware rendering remain the quality
  path. Target-hardware timing and CPU contention remain unmeasured.
- [~] Phase 7: transcript candidates now require speech activity; visual-only
  fallback ranks sampled proxy motion and cuts and emits one midpoint result
  for static footage. Faster-Whisper quality and speed tuning still need media
  benchmarks.
- [~] Phase 8: render validation and CPU/NVENC fallback paths exist in the
  normal pipeline, but actual playable output, A/V sync, and encoder selection
  are not verified on this host.
- [~] Phase 9: dashboard status polling consumes durable pipeline state and
  cancellation is integrated. Live-session UI/API are connected; generated
  shared request/response schemas and browser end-to-end tests remain.
- [ ] Phase 10: security review, automated tests, and isolated media benchmarks.
- [ ] Phase 11: deployment and rollback instructions. No production activation
  is authorized by this plan.

## Verification boundaries

No speed, GPU, or end-to-end claim is considered verified until the same
speech-containing media is run through both baselines and the isolated updated
pipeline. Docker operations were blocked by the environment approval/usage
limit in the prior test attempt; the active backend was not touched. Continue
with code-level and host-available tests until Docker execution is available.

## Current verification record

- Built-in Python compilation passed for `app.py`, `live_streams.py`,
  `live_clipper.py`, `live_highlights.py`, and the focused live tests. It
  reported two pre-existing `return`-in-`finally`
  warnings in `app.py`. Importing the full API and exercising its HTTP routes
  was unavailable because FastAPI, Pydantic, and HTTPX are not installed in
  this host Python.
- Focused ESLint passed for `LiveMonitor.jsx`. Whole-dashboard lint remains red
  on unrelated existing files (`public/op1.js`, `Legal.jsx`, `PricingPage.jsx`,
  and `lib/consent.js`). A Vite production build passed into isolated
  `.build-live-monitor`; the default `dist` build hit Windows `EPERM` while
  Vite tried to clear an existing output file.
- `python -m pytest ...` could not start because pytest is not installed in the
  Windows host Python; 22 live-stream, event, and renderer checks were instead
  run using a small in-memory pytest-compatible harness. Docker was not
  retried. No media, GPU, RAM, VRAM, TTFPC, or full-job benchmark has been run,
  so no speed improvement is claimed.
- The live-stream parser, ring-buffer, session, and billing test functions were executed directly
  with a minimal local test harness: playlist sequencing, bounded variant
  selection, encryption/byte-range/private-address refusal, end-of-stream
  detection, buffer de-duplication/caps/pinning, and manifest recovery passed.
- A mocked live-session integration smoke verified one segment is fetched once
  across a repeated media sequence, session duration/buffer counts update,
  signed-token rotation does not duplicate it, final `ENDLIST` segments are
  ingested before shutdown, fMP4 init data is stored once without its URL, and
  managed usage reserves/commits one used minute. Another mocked session used
  the local signal scorer and render callback, published a ready clip, and
  recovered that clip after manager restart. The renderer fallback, output
  validation, no-video rejection, and session storage cap are also covered.
  No public stream was fetched or real media encoded.
- Seven direct DASH parser checks passed for dynamic timeline expansion and
  recent window bounds, fixed-duration timelines, static termination,
  SegmentList timing, DRM rejection, separate-track rejection, and unsafe media
  URLs. Generic mocked HLS/DASH fetching and manager wiring also passed. The
  normal pytest runner is not installed in the host Python, so the newly added
  pytest cases have not yet run under pytest. YouTube source selection,
  metadata-only caching, extractor-error redaction, and watch-URL dispatch have
  focused mocked cases, but no real YouTube live URL was tested.
- The former provisional render acquired `GPU_PIPELINE_LOCK` while the full ASR
  call held that lock, so its background thread could not finish until
  transcription did. The provisional path now uses a single-pass CPU FFmpeg
  render from the source with atomic publication and ffprobe validation. Its
  pure and mocked checks are added; real FFmpeg, A/V-sync, and TTFPC benchmarks
  are still unavailable on this host.
- The optional Gemini layout picker previously ran synchronously before local
  candidate detection. It now returns its decision asynchronously and only
  applies before the later quality render pool if ready; a late pick is
  discarded for that job, so it cannot delay the first or subsequent local
  clips.
- The no-key local transcript selector and mocked Gemini HTTP 503 fallback
  were rerun directly on the host Python after the copy audit; both produced
  four local candidates. The targeted React/Vite production build passed in a
  new isolated output directory. ESLint passed for the changed landing and
  workspace-preference components; `PricingPage.jsx` still reports its
  pre-existing unused `Icon` argument at line 231.
- Local jobs now set `TMPDIR`, `TMP`, and `TEMP` to an attempt-scoped scratch
  directory under the job output and clean only that path after child exit.
  Focused tests cover artifact preservation, cleanup path boundaries, and
  configured limit failures. Scratch quota enforcement is at processing-stage
  boundaries; it is not a filesystem hard quota and does not aggregate across
  containers.
- The host reports an NVIDIA GTX 1050 Ti with 4096 MiB VRAM, but `ffmpeg` and
  `ffprobe` executables are not on PATH. CPU-only FFmpeg rendering therefore
  has mock-level verification only; the GPU was idle during inspection and no
  encoding or transcription benchmark was run.
- Real HLS ingest/render, fast/quality-path stress tests, shared API schema
  generation, and the acceptance benchmark remain outstanding. Normal video already has
  fast local candidates and a background transcript/Gemini path in `main.py`,
  but its TTFPC is still unmeasured on the target GTX 1050 Ti.

## Safe rollback

No production activation has been performed. Keep the current working backend
and its image running. For a later isolated rollout, use a uniquely tagged test
image and a separate Compose project name, port, and data directory; inspect
the selected container and mounts before starting it. Roll back by stopping
only that test container and switching the test project back to its prior
image tag. Do not use `docker compose down -v`, prune commands, factory reset,
or remove any existing image, volume, upload, job, or database. Production
activation requires a separate explicit approval after the isolated benchmark
matrix passes.
