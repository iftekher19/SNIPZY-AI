# Direct YouTube publishing (Phase 3A)

Official YouTube integration for the durable publisher: Google OAuth 2.0 (Web
Server flow), YouTube Data API v3 `videos.insert` over a resumable session, and
encrypted refresh tokens. Upload-Post is untouched and remains the default
provider for every destination that does not name a connected channel.

## What changed, and what deliberately did not

`publishing/adapters/youtube.py` is a second implementation of the existing
`PlatformAdapter` protocol. The worker's claim loop, leases, dispatch markers,
attempt accounting and the UNCERTAIN rule are unchanged.

A publish job may select one connected channel for its YouTube destination. When
it does, the API stores on that target:

| column | value |
| --- | --- |
| `provider` | `youtube` (NULL = the deployment's default adapter, Upload-Post) |
| `platform_account_id` | the `youtube_accounts.id` of the channel |
| `platform_options` | JSON: `privacy_status`, `category_id`, `tags`, `made_for_kids` |

`Publisher._adapter_for` resolves a target with a provider by adapter **name**,
and falls back to the old platform lookup otherwise. That is the only change to
the worker: an existing job, or any YouTube target created without a channel,
still publishes through Upload-Post.

The approval gate is untouched. `PublishingService.create` still resolves the
clip through `publishing/media.py`, so an unapproved clip is refused before a
target exists and before anything is staged.

## OAuth flow

```
dashboard                     API                                  Google
   |  POST /api/publishing/accounts/youtube/connect                 |
   |-------------------------->|  state = token_urlsafe(32)          |
   |                           |  INSERT youtube_oauth_states        |
   |  { authorize_url }        |  (owner, expiry, optional account)  |
   |<--------------------------|                                     |
   |  window.location.assign(authorize_url) ----------------------->|
   |                           |  consent: youtube.upload +         |
   |                           |           youtube.readonly         |
   |                           |  access_type=offline, prompt=consent
   |  GET /accounts/youtube/callback?code&state ------------------->|
   |                           |  consume state (single use, expiry) |
   |                           |  exchange code server-side -------->|
   |                           |  channels?part=snippet,id&mine=true|
   |                           |  encrypt + upsert account           |
   |  303 -> /#app?tab=connected-accounts&youtube=connected         |
   |<----------------------------------------------------------------|
```

* the redirect URI is the configured `YOUTUBE_REDIRECT_URI`, matched exactly —
  the same string must be registered on the OAuth client;
* the callback is a top-level browser navigation, so it carries no bearer
  token. Its authorisation is the persisted state row (random, expiring, single
  use), whose `owner_id` is the owner the flow was started by;
* outcomes are returned as reason codes (`invalid_state`, `access_denied`,
  `token_exchange`, `missing_scope`, `no_refresh_token`, `no_channel`,
  `insufficient_permissions`, `api_disabled`, `quota_exceeded`,
  `invalid_credentials`, `network`, `provider_error`, `not_configured`,
  `encryption_unavailable`). The provider's own message is never put in the
  URL;
* **only a successful lookup may say "no channel".** The channel lookup is
  `GET /youtube/v3/channels?part=snippet,id&mine=true` with the fresh access
  token. A 2xx whose `items` array is empty is `no_channel`. A 403
  `insufficientPermissions` is `insufficient_permissions` (the token has no
  read scope), `accessNotConfigured`/`SERVICE_DISABLED` is `api_disabled`,
  `quotaExceeded` is `quota_exceeded`, a 401/`authError` is
  `invalid_credentials`, and a transport failure is `network`. Google's short
  reason and message are logged (sanitised), never a token or a header;
* connecting the same channel twice updates the same row (unique on
  `owner_id, channel_id`); a reconnection keeps the existing refresh token
  when Google omits it.

## Token storage

`publishing/youtube/crypto.py` encrypts every token with Fernet
(`cryptography` is already in the image's lock files) under
`YOUTUBE_TOKEN_ENCRYPTION_KEY`. Stored values carry `fernet:v1:`. A value that
cannot be decrypted (wrong key, another deployment) raises; it is never treated
as "no token". No API response, log line or error message contains a token: the
only account shape the API serialises is `YouTubeAccounts.list`'s `_public()`.

## Upload and ambiguity

1. the worker resolves the staged clip and commits the dispatch marker;
2. the adapter loads the account (`status = CONNECTED`), decrypts the refresh
   token, and refreshes the access token only when the cached one is within
   120 s of expiry;
3. `POST /upload/youtube/v3/videos?uploadType=resumable&part=snippet,status`
   returns the session URI (private, never logged, never sent to the client);
4. chunks are `PUT` with `Content-Range`; `308` means "more to send" and the
   `Range` header is the resume point, `200/201` returns the video id;
5. a transient chunk failure asks the session how far it got (`bytes */total`)
   and continues **only** from the byte count the server reports. A timeout is
   never read as "nothing happened";
6. if that progress cannot be established, the result is
   `provider_outcome_unknown` with `not_sent=False`, which the worker records as
   TARGET_UNCERTAIN. It is never claimed again automatically.

A session is **not** resumed across attempts. A retry opens a new session, so
the old one cannot complete behind our back — that is what keeps a retry from
producing two videos. Access tokens are refreshed mid-upload on `401` and the
same session is resumed.

Reconciliation only confirms a known video id (`videos.list?id=`). With no id
there is no way to ask YouTube "did this upload create a video?", and a `404`
is not proof of absence (a removed video answers the same), so the destination
stays UNCERTAIN for a person. Exactly-once publishing is not claimed.

## Database

Idempotent additions to the publishing SQLite schema (`publishing/db.py`):

* new tables `youtube_accounts` (unique `owner_id, channel_id`) and
  `youtube_oauth_states` (primary key `state`, indexed `expires_at`);
* new columns on `publishing_targets`: `provider`, `platform_account_id`,
  `platform_options`. `CREATE TABLE IF NOT EXISTS` leaves old tables alone, so
  these arrive through the existing `MIGRATIONS` list (checked with
  `PRAGMA table_info`).

Deleting an account removes its credentials and (best effort) revokes the grant
at Google. Queued targets that referenced it then fail with
`provider_not_configured` and `not_sent`, rather than uploading as anyone else.

## Configuration

| variable | purpose |
| --- | --- |
| `YOUTUBE_CLIENT_ID` | OAuth client id (Web application) |
| `YOUTUBE_CLIENT_SECRET` | OAuth client secret — server-side only |
| `YOUTUBE_REDIRECT_URI` | exact registered callback, default path `/api/publishing/accounts/youtube/callback` |
| `YOUTUBE_TOKEN_ENCRYPTION_KEY` | Fernet key (or passphrase) for stored tokens |
| `YOUTUBE_CONNECT_RETURN_URL` | dashboard URL the callback returns to |
| `YOUTUBE_UPLOAD_CHUNK_BYTES` | resumable chunk, 256 KiB multiple |
| `YOUTUBE_UPLOAD_TIMEOUT_SECONDS` | per-chunk request timeout |
| `YOUTUBE_UPLOAD_RESUME_ATTEMPTS` | in-attempt chunk retries |
| `YOUTUBE_OAUTH_STATE_TTL_SECONDS` | consent-link lifetime |

The publisher does not read `.env`; `docker-compose.yml` passes these variables
to both `backend` and `publisher`, and the encryption key must be identical in
both.

## Google Cloud setup

1. Create/choose a Google Cloud project and enable **YouTube Data API v3**.
2. Configure the OAuth consent screen. While unverified, add the Google account
   that owns the channel as a test user. Two scopes are requested:
   `https://www.googleapis.com/auth/youtube.upload` (publish) and
   `https://www.googleapis.com/auth/youtube.readonly` (read the authorized
   channel so the connection can name it). An upload-only consent is not
   enough: Google answers an upload-only token for `channels.list(mine=true)`
   with an empty `items` list.
3. Create an OAuth client of type **Web application** and add the redirect URI
   you set in `YOUTUBE_REDIRECT_URI`, character for character, e.g.
   `http://localhost:8000/api/publishing/accounts/youtube/callback` for a local
   stack or `https://<your-host>/api/publishing/accounts/youtube/callback`
   behind a proxy.
4. Put the client id/secret and a generated Fernet key in `.env` (never in git).
5. Restart the API and the publisher (`docker compose up -d backend publisher`,
   or `docker restart openshorts-backend openshorts-publisher` in the existing
   stack), then connect the channel from **Connected accounts**.

`YOUTUBE_CONNECT_RETURN_URL` must be reachable from the browser: the default
`http://localhost:5175/#app?tab=connected-accounts` is the compose dashboard.

## Local testing

```bash
# backend + publisher tests (no network, no real uploads)
docker exec openshorts-backend sh -lc 'cd /app && PYTHONPATH=/tmp/pydeps /opt/venv/bin/python -m pytest \
  tests/test_publishing_youtube_oauth.py tests/test_publishing_youtube_adapter.py \
  tests/test_publishing_youtube_api.py -q'

# the whole publishing subsystem
docker exec openshorts-backend sh -lc 'cd /app && PYTHONPATH=/tmp/pydeps /opt/venv/bin/python -m pytest \
  tests/test_publishing_api.py tests/test_publishing_media.py tests/test_publishing_service.py \
  tests/test_publishing_reliability.py tests/test_publishing_worker.py -q'

# dashboard
docker exec openshorts-frontend sh -lc 'cd /app && npm run lint && npx vite build --outDir /tmp/build-check --emptyOutDir'
```

Every provider call in these tests goes through `httpx.MockTransport` or a
stand-in client. A real upload is a manual, controlled test: connect a channel,
approve one clip, publish it with privacy **private**, and check the channel
before scheduling anything else.

## Limitations

* exactly-once publishing is not claimed; an ambiguous upload stays UNCERTAIN
  until a person resolves it;
* a resumable session is not persisted, so a crash mid-upload is UNCERTAIN even
  though the session URI still existed in the dead process;
* `youtube.upload` and `youtube.readonly` only — no analytics, comments or
  playlists; the read scope exists solely for the `channels.list(mine=true)`
  identity lookup that names the account;
* one destination per platform per job, so one job cannot target two channels;
* tags, category and made-for-kids are accepted by the API and adapter; the
  dashboard exposes privacy and the made-for-kids flag, not a tags editor;
* cloud mode stores accounts per owner (`owner_id`), but the direct integration
  is only exercised on the self-host deployment;
* uploading a video for a channel whose Google account requires phone
  verification fails at the provider with a classified `provider_not_configured`
  / `provider_rejected` error; that verification cannot be done from SNIPZY.
