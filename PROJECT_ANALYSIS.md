# SNIPZY AI: Repository Analysis

Analysis date: 2026-11-20  
Repository: `mutonby/openshorts` (checkout at `G:\snipzy\openshorts`, commit `c7d01e7`)

## Summary

This repository is an existing, self-hostable AI video clipping product, not a blank starter. The core is a Python 3.11 / FastAPI service and a Python media pipeline, with a React/Vite dashboard and a separate Node/Remotion rendering service. It already covers video ingestion, AI-selected clips, transcription, vertical reframing, captions, editing, job queues, and social publishing through Upload-Post. The existing implementation is extensive and should be adapted in place.

The principal mismatch with the requested personal SNIPZY AI product is publishing: current self-hosted social posting uses Upload-Post, while the requested direct YouTube Data API and TikTok Content Posting API integrations are not present. The requested personal publishing queue/history and overview are also not the current dashboard's main organization. Cloud-only account, billing, and autopilot code exists, but it is optional and is not required by the self-hosted path.

## Repository structure and architecture

| Area | Technologies and responsibilities | Important files |
|---|---|---|
| API and orchestration | FastAPI/ASGI, Pydantic, Uvicorn. A large API module validates uploads and processing requests, manages local jobs, exposes status/edit/media/social endpoints, and starts background queue tasks. `serve.py` can run a stateful engine plus stateless front processes. | `app.py`, `serve.py`, `front.py`, `front_proxy.py`, `api_role.py` |
| AI/video pipeline | Python, FFmpeg, OpenCV, PySceneDetect, YOLO/MediaPipe, faster-whisper, Gemini. Downloads or accepts source video; transcribes, samples scenes/frames, selects and scores moments, reframes, renders, captions, adds hooks, and writes metadata. Long jobs run as subprocesses from the API queue or on an optional remote worker. | `main.py`, `worker.py`, `remote_worker.py`, `clip_selection.py`, `transcribe_backends.py`, `gemini_worker.py`, `llm_backend.py`, `reframe_v2.py`, `subtitles.py`, `hooks.py`, `ffmpeg_utils.py` |
| Dashboard | React 18, Vite, Tailwind CSS, Lucide. The current application combines the clip workflow/editor, gallery, history, autopilot, account/billing, thumbnail studio, and AI UGC creation. The API is proxied by Vite during development. | `dashboard/src/App.jsx`, `dashboard/src/components/`, `dashboard/src/lib/api.js`, `dashboard/vite.config.js`, `dashboard/package.json` |
| Rendering | FFmpeg is the primary server-side media renderer. Optional GPU acceleration includes NVENC/NVDEC and the Rust/CUDA `osrender` binary. A separate Node/Express service uses Remotion to bundle and render browser-defined compositions; its client-side Remotion components also power previews. | `ffmpeg_utils.py`, `gpu_render.py`, `osrender/`, `remotion/`, `render-service/`, `dashboard/src/remotion/` |
| Local data and storage | Self-hosted jobs and media are file-backed under `output/` and `uploads/`, with atomic JSON job/manifest/status files, locks, recovery, cleanup, and configurable size/age caps. S3-compatible storage is optional for backups/gallery. Cloud mode adds PostgreSQL via SQLAlchemy and Alembic. | `app.py`, `jsonfile.py`, `source_cache.py`, `s3_uploader.py`, `cloud/database.py`, `cloud/models.py`, `alembic/` |
| Publishing and account connections | Self-hosted publishing calls the Upload-Post API and consumes its account/post/schedule status flows. TikTok supports a configured draft-upload mode; the integration and UI warn that a draft still needs finalization in TikTok. Cloud Google OAuth is for application sign-in; it is separate from direct YouTube channel upload authorization. | `app.py` (`/api/social/*`), `social_platforms.py`, `dashboard/src/components/TikTokDraftNotice.jsx`, `cloud/oauth.py`, `cloud/social_profiles.py` |
| Deployment | Docker Compose starts the Python API, Vite dashboard, and Remotion renderer. Additional Compose files describe remote workers, E2E, and optional cloud/PostgreSQL mode. The Dockerfile pins Python 3.11, installs FFmpeg and media dependencies, and supports CPU/GPU builds. | `Dockerfile`, `docker-compose.yml`, `docker-compose.worker.yml`, `docker-compose.cloud.yml`, `docker-compose.e2e.local.yml`, `render-service/Dockerfile` |
| Tests and operational documentation | Extensive pytest coverage for backend helpers, API behavior, security, recovery, clipping, and publishing; Node's built-in test runner covers render-service composition metadata. There are architecture notes for queues, clip selection, rendering, publishing/autopilot, and deployments. | `tests/`, `render-service/src/composition-metadata.test.ts`, `docs/architecture/`, `ops/` |

## Existing features to preserve and build on

- Upload and YouTube URL ingestion, validation, resumable/chunked upload handling, and size limits.
- A local asynchronous job queue, retry and recovery behavior, optional remote workers, job status, and disk retention/cleanup.
- Faster-Whisper or Parakeet transcription; Gemini moment selection or a configurable OpenAI-compatible LLM endpoint (`LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY`).
- Multi-clip selection with transcript/scene context, 15–60 second clip bounds, captions, hooks, automatic 9:16 reframing and layout choices, clip metadata, and downloadable outputs.
- Clip editing, recutting, reframe controls, rerendering, subtitle styling, hook editing, translation, thumbnails, and YouTube title/description tools.
- Upload-Post publishing and scheduling for multiple platforms, post status, analytics, account connections, and TikTok draft notice.
- Local self-hosted BYOK mode does not require the optional billing/account/Postgres stack. Optional S3, GPU acceleration, cloud services, and remote workers remain opt-in.

## Gaps against SNIPZY AI's target

- There is no dedicated SNIPZY personal dashboard or requested seven-item navigation/overview in the current React app.
- Current self-hosted publishing is through Upload-Post. The requested first-party YouTube OAuth/upload/refresh flow and direct TikTok Content Posting OAuth/API flow need separate implementations and provider-specific approval/configuration handling.
- Existing scheduling and post tracking belong to the Upload-Post integration (and some autopilot behavior is cloud-oriented); there is no unified local per-clip/per-platform publishing-job model with explicit idempotency keys and durable retries for direct integrations.
- TikTok draft delivery is already represented, but the requested permissions-aware direct publishing states and TikTok API audit/approval gating are not an equivalent feature.
- Existing metadata is generated for clips, but the requested platform-aware editable publishing records, hashtags, and thumbnail text should be checked against current clip metadata and expanded without duplicating its editor.
- Personal usage should not depend on cloud account/billing flows. The self-hosted BYOK path is the intended base; avoid turning this into a SaaS conversion.

## Environment and API surface

The root `.env.example` documents provider/model, GPU/transcription, storage, OAuth-for-cloud, retention, proxy, and security settings. Processing can use `GEMINI_API_KEY` or an OpenAI-compatible local endpoint; `UPLOAD_POST_API_KEY` enables the existing self-hosted social integration. No direct YouTube/TikTok publishing credentials are configured today. Never put server secrets in `VITE_*` variables or browser storage.

The principal API routes include `/api/uploads`, `/api/process/estimate`, `/api/process`, `/api/status/{job_id}`, clip edit/rerender/reframe/subtitle/hook routes, `/api/config`, `/api/health` (health route is `/health`), `/api/social/post`, `/api/social/post-status/{request_id}`, `/api/social/user`, and social scheduling/analytics endpoints. There are also thumbnail studio, AI Shorts/UGC, MCP, auth, billing, and internal worker endpoints. Exact route definitions and guards remain in `app.py` and the included routers.

The default local data model is files and JSON manifests, not SQLite. PostgreSQL is only part of optional `BILLING_ENABLED` cloud mode. Media is stored locally by default in `uploads/` and `output/`; `s3_uploader.py` provides optional S3-compatible operations.

## Docker and local startup observations

`docker-compose.yml` is the intended local entry point: backend on port 8000, dashboard on host port 5175, renderer on port 3100. It builds from source and mounts the checkout/output into development containers. It does not require a database. The cloud override adds PostgreSQL and credentials and is not appropriate as a prerequisite for the personal single-user app.

The checked-out host currently has Python 3.14 and Node 24, but no Python virtual environment or dashboard/Remotion/render-service `node_modules` directories. The Docker image pins Python 3.11; the host Python version therefore is not the supported local environment. Docker CLI is present. Startup still needs to be verified from a successful dependency install/build or a Compose run; a Docker command-line presence alone does not demonstrate that the application starts.

## Compatibility and licensing

- The repository remote is the requested `mutonby/openshorts` project. The checked-out upstream version is actively developed and already contains later/current product features, so branding and personal-use changes should be scoped to the local deployment and retain upstream functionality where possible.
- Root `LICENSE` is MIT for the core application. `NOTICE` explicitly excludes `cloud/`, which has its own OpenShorts Commercial License. The core product can be adapted under MIT subject to retaining its notice; changes that use or modify `cloud/` require respecting its separate terms. For a personal self-hosted app, prefer the existing core/BYOK path and avoid depending on cloud modules unless necessary.
- Python and JavaScript packages, model weights, fonts, and external APIs have their own licenses/terms; inspect them before redistribution. In particular, direct social APIs require platform app registration/permissions and their current approval/audit rules; a Google sign-in OAuth grant is not a YouTube upload grant.
- The Docker deployment depends on network access to build images and download large AI/model dependencies. CPU-only operation is available; performance and model downloads depend on hardware and first-run access.

## Incremental implementation plan

1. **Phase 1 — Analysis and startup:** architecture analysis and frontend startup checks are complete. The full Compose startup/health check remains blocked on the local Docker daemon; the exact environment limits are recorded below before feature work.
2. **Phase 2 — Branding and dashboard:** complete. The existing dark design tokens and responsive app shell were reused, the SNIPZY AI app chrome and requested workspace navigation were added, and the original clip editor and specialist tools remain reachable.
3. **Phase 3 — Clipping pipeline:** map existing defaults and clip metadata to requested duration configuration and multiple complete-thought clips; fill only real gaps in transcript-boundary handling, vertical render, subtitles, persistence, and previews.
4. **Phase 4 — Metadata:** reuse the current LLM pipeline and editor; add any absent title/description/hashtag/thumbnail-text fields and persist manual changes.
5. **Phase 5 — Direct platform integrations:** implement YouTube Data API OAuth/upload and TikTok Content Posting OAuth/upload in server-side code. Keep tokens server-side, implement refresh/error states, and visibly gate TikTok publishing on approved scopes/features. Continue to disclose that existing Upload-Post support is a separate provider path.
6. **Phase 6 — Personal publishing queue:** create persistent per-platform publishing jobs, scheduling, retries, idempotency, status/history, and manual approval as the default; expose auto-publish as an explicit opt-in.
7. **Phase 7 — Verification and deployment:** exercise relevant backend/frontend/render tests, Compose startup, upload-to-clip path, and publishing against approved test accounts; document credentials, redirect URIs, platform access prerequisites, and deployment.

Each phase should be reviewed against the existing feature set before adding code. API credentials and account authorization are external prerequisites for real publishing, but are not required for repository analysis, branding, or local pipeline work.

## Verification performed

- `docker compose config --quiet` parsed the local Compose configuration. Docker printed a warning that its per-user config could not be read, but the configuration command returned successfully.
- `docker compose up --build -d` could not start services because the Docker engine named pipe `//./pipe/docker_engine` is absent (Docker Desktop/daemon is not running in this environment).
- `npm ci` installed the dashboard's locked dependencies. npm reported 15 dependency audit findings (1 low, 3 moderate, 11 high); no automatic dependency upgrades were applied.
- `npm run build` succeeds for the existing dashboard, including after the Phase 2 shell branding changes. It reports existing warnings about unset optional OpenPanel build variables, stale Browserslist data, and large generated chunks.
- The Vite dev server started on `http://127.0.0.1:5173`; `curl.exe` returned HTTP 200 for `/`. This only verifies the frontend development server, not API-backed features.
- A host-side backend import check fails because FastAPI is not installed (`ModuleNotFoundError`). The host uses Python 3.14, whereas the project Dockerfile pins Python 3.11; the complete backend and video-processing pipeline were not started or tested here.
- Dashboard lint currently fails on 10 existing issues in `public/op1.js`, `src/Legal.jsx`, `src/components/PricingPage.jsx`, and `src/lib/consent.js`. None are in files changed for SNIPZY branding.

## Phase 2 implementation notes

- The app shell now has the seven requested workspace destinations and retains Autopilot, AI Shorts, AI Agent, UGC Gallery, and YouTube Studio under Tools. Mobile retains the compact bottom bar and drawer; desktop uses the existing collapsible-width rail.
- Overview loads projects and saved clips from the existing authenticated library endpoints, and scheduled/published social data from the existing Upload-Post endpoints. It shows a dash or a stated empty/unavailable state where the current self-hosted API cannot provide durable project history or publishing data.
- My Videos reuses the existing `HistoryTab` in account mode. In local mode it displays clips from the current session and explicitly states that older local jobs cannot be listed because no such API exists.
- Publishing Queue lists and cancels actual Upload-Post scheduled jobs. Schedule editing is visibly disabled because the current API has no edit endpoint. Publishing History and Connected Accounts reflect the data returned by Upload-Post, without displaying credentials or suggesting direct platform OAuth is implemented.
- Create Clips still uses the original `MediaInput` and `handleProcess` workflow. Its existing target count and duration controls now load the settings page's saved local defaults. Subtitle preset and default platform preferences are also saved locally and applied to the existing subtitle and publish dialogs. Storage settings are documented as server-side and read-only in the browser.

## Phase 2 integration audit (2026-11-24)

- The seven workspace views are internal React state destinations in `dashboard/src/App.jsx`; this repository does not use React Router. The existing hash query supports deep links for each workspace view. Desktop navigation clicks and mobile drawer navigation were exercised in headless Edge.
- The mobile drawer exposes all seven workspace destinations. At a 390 px viewport, the dashboard document and body remained 390 px wide; the two-column statistic cards measured 170 px each. The existing responsive bottom bar and drawer remain active.
- The upload screen still renders its `video/*` file selector and processing form. `MediaInput` submits the selected file through the existing `handleProcess` multipart `POST /api/process` path. The Phase 2 changes only read the saved generation defaults in `MediaInput`; they do not replace its upload implementation. A real upload and processing completion could not be exercised because the Docker engine is unavailable.
- Integration data comes from existing endpoints: cloud account library uses authenticated `GET /api/projects` and `GET /api/history`; profile status uses `GET /api/social/user`; scheduled jobs use `GET /api/social/scheduled` and cancellation uses `DELETE /api/social/scheduled/{job_id}`; publishing history and counts use `GET /api/social/analytics/posts`. No frontend mock API or fabricated records were added. Current-session activity is derived from the app's active job/results, and unserved/local history is explicitly labeled unavailable.
- Local persistent project history is available only through the cloud account endpoints; self-hosted mode has no project-list API, so My Videos can only show the current in-memory session. Publishing Queue can list and cancel Upload-Post schedules, but the backend has no schedule-edit endpoint. Schedule creation remains in the existing clip publish workflow. Publishing History is limited to the Upload-Post analytics cache; there is no unified durable self-hosted publishing history model. Direct YouTube OAuth/upload and TikTok Content Posting OAuth/API integrations remain absent.
- Connected Accounts reflects Upload-Post profile data and does not display credentials. It does not imply that a direct platform OAuth grant exists. Empty, unavailable, and load-error states are used instead of mock records. Generic labels such as “Scheduled clip” only stand in for a missing title on a real returned schedule row.
- Settings preferences are browser-local (`snipzy_default_target_clips`, `snipzy_default_clip_min_seconds`, `snipzy_default_clip_max_seconds`, `snipzy_caption_preset`, `snipzy_default_publish_platforms`). An interaction check changed target/min/max/caption to 5/45/75/`cine`, confirmed localStorage, then navigated to Create Clips and confirmed those generation controls loaded. The caption selector now shares the existing subtitle editor preset catalog through `dashboard/src/lib/captionPresets.js`. Invalid values are not saved; duration bounds follow the backend's five-second minimum gap. These settings do not sync across browsers or accounts.
- AI provider selection and storage credentials remain server-side configuration. The Settings page reflects the configured local-LLM state and reuses existing key inputs; it cannot change backend environment settings. Storage details are informational and read-only in the browser.
- Browser checks observed no React runtime exceptions or React warnings. The console did report HTTP 500 responses from API requests proxied while the backend was offline, plus browser password-manager notices for existing password inputs outside a form. These are environment/existing-settings diagnostics, not mock responses. The Vite preview itself served the built frontend.
- Audit fixes corrected signed-out cloud library prompts, distinguished profile-fetch failures from a successful empty Upload-Post profile list, validated clip duration preferences against the backend's five-second gap, shared the full existing caption preset catalog, and guarded API response parsing against non-array payloads. Queue cancellation now requires the backend-supported `job_id`, and schedule-load failures no longer also claim the queue is empty.
- `npm run build` passes. Existing build warnings remain for unset optional OpenPanel variables, stale Browserslist data, and large bundles. Targeted ESLint on every Phase 2 source file passes. Full `npm run lint` still fails on 10 pre-existing findings in `public/op1.js`, `src/Legal.jsx`, `src/components/PricingPage.jsx`, and `src/lib/consent.js`; no Phase 2 files are reported by the full lint run.
- Remaining verification blockers before Phase 3: run an actual upload-to-clips round-trip with the Docker backend available, and exercise Upload-Post calls with a configured profile. The current product gaps above require backend work if Phase 3 needs local durable history, editable schedules, or direct-platform publishing.
