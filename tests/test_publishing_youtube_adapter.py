"""YouTubeAdapter against a mocked YouTube Data API.

Every request is answered by ``httpx.MockTransport``: no test opens a socket,
uploads a byte or contacts Google. The worker tests use the real
``Publisher``, so the dispatch marker, the lease and the UNCERTAIN rule are the
production ones.
"""
import json
import os

import httpx
import pytest

from publishing import config as publish_config
from publishing.adapters.base import PublishRequest, RECONCILE_UNKNOWN
from publishing.adapters.youtube import YouTubeAdapter, build_metadata
from publishing.db import PublishStore
from publishing.media import MediaResolver
from publishing.service import Caller, PublishingService
from publishing.worker import Publisher
from publishing.youtube.accounts import CONNECTED, YouTubeAccounts
from publishing.youtube.client import YOUTUBE_UPLOAD_SCOPE, ApiAnswer, GoogleClient
from publishing.youtube.crypto import TokenCipher

KEY = TokenCipher.generate_key()
VIDEO_ID = "abc123XYZ_-"
SESSION = "https://upload.example/session/1"
JOB_ID = "c3d4e5f6-a708-4b1c-9d2e-3f4a5b6c7d8e"
BASE = "YouTube Clip"


def _config(tmp_path, **overrides):
    values = dict(
        database_url="sqlite:///" + str(tmp_path / "publish.db").replace("\\", "/"),
        staging_dir=str(tmp_path / "staging"),
        youtube_client_id="client-id",
        youtube_client_secret="client-secret",
        youtube_redirect_uri="http://localhost:8000/api/publishing/accounts/youtube/callback",
        youtube_token_encryption_key=KEY,
        youtube_upload_chunk_bytes=256 * 1024,
        youtube_upload_timeout_seconds=30.0,
        youtube_upload_resume_attempts=2,
        provider_timeout_seconds=30.0,
        concurrency=1,
        lease_seconds=60,
        max_attempts=3,
        retry_base_seconds=1.0,
        retry_max_seconds=5.0,
        retry_jitter=0.0,
        poll_seconds=0.01,
        shutdown_grace_seconds=0.2,
        staging_retention_seconds=0,
    )
    values.update(overrides)
    return publish_config.PublishConfig(**values)


def _factory(handler):
    def build(timeout):
        return httpx.Client(transport=httpx.MockTransport(handler),
                            timeout=httpx.Timeout(30.0))
    return build


class Recorder:
    """A scripted YouTube API; records method/host/path/headers."""

    def __init__(self, *, chunks=(200,), session=SESSION, start_status=200,
                 skip_session=False, dead_session=False):
        self.calls = []
        self.chunks = list(chunks)
        self.session = session
        self.start_status = start_status
        self.skip_session = skip_session
        # Every request to the session raises: nothing can be verified.
        self.dead_session = dead_session

    def __call__(self, request: httpx.Request):
        self.calls.append(request)
        host = request.url.host
        path = request.url.path
        if host == "oauth2.googleapis.com" and path == "/token":
            return httpx.Response(200, json={"access_token": "fresh-token",
                                             "expires_in": 3600})
        if host == "www.googleapis.com" and path == "/youtube/v3/channels":
            return httpx.Response(200, json={"items": [
                {"id": "UC_chan", "snippet": {"title": "Channel"}}]})
        if host == "www.googleapis.com" and path == "/youtube/v3/videos":
            if request.url.params.get("id") == VIDEO_ID:
                return httpx.Response(200, json={"items": [{"id": VIDEO_ID}]})
            return httpx.Response(200, json={"items": []})
        if host == "www.googleapis.com" and path == "/upload/youtube/v3/videos":
            if self.start_status == 429:
                return httpx.Response(429, json={
                    "error": {"errors": [{"reason": "quotaExceeded"}],
                              "message": "Quota exceeded"}})
            if self.start_status != 200:
                return httpx.Response(self.start_status, json={
                    "error": {"errors": [{"reason": "backendError"}],
                              "message": "Backend error"}})
            headers = {} if self.skip_session else {"Location": self.session}
            return httpx.Response(200, headers=headers, json={})
        if request.url.host == "upload.example":
            if self.dead_session:
                raise httpx.ReadTimeout("read timed out", request=request)
            header = request.headers.get("content-range", "")
            if header.startswith("bytes */"):
                return httpx.Response(308, headers={"Range": "bytes=0-262143"})
            outcome = self.chunks.pop(0) if self.chunks else 200
            if outcome == "timeout":
                raise httpx.ReadTimeout("read timed out", request=request)
            if outcome == 401:
                return httpx.Response(401, json={"error": {"message": "expired"}})
            if outcome == 503:
                return httpx.Response(503, json={"error": {"message": "backend error"}})
            if outcome == 308:
                return httpx.Response(308, headers={"Range": "bytes=0-262143"})
            return httpx.Response(200, json={"id": VIDEO_ID})
        return httpx.Response(404, json={})


@pytest.fixture
def env(tmp_path):
    config = _config(tmp_path)
    store = PublishStore(config.database_url)
    store.init_schema()
    cipher = TokenCipher(KEY)
    account = store.upsert_youtube_account(
        owner_id="", channel_id="UC_chan", channel_title="Channel",
        scopes=YOUTUBE_UPLOAD_SCOPE,
        refresh_token_enc=cipher.encrypt("refresh-token"),
        access_token_enc=cipher.encrypt("access-token"),
        access_token_expires_at="2099-01-01T00:00:00.000Z",
        status=CONNECTED)
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"x" * (300 * 1024))          # two chunks
    return {"config": config, "store": store, "account": account, "clip": str(clip)}


def _adapter(env, recorder):
    return YouTubeAdapter(env["config"], http_client_factory=_factory(recorder))


def _request(env, **overrides):
    values = dict(platform="youtube", video_path=env["clip"], filename="clip.mp4",
                  title="A clip", description="The description",
                  account_id=env["account"]["id"])
    values.update(overrides)
    return PublishRequest(**values)


# --- metadata --------------------------------------------------------------

def test_metadata_defaults_to_private_and_capped_title():
    body = build_metadata(PublishRequest(platform="youtube", video_path="/x",
                                         filename="clip.mp4", title="T" * 180,
                                         description="Desc"))
    assert body["snippet"]["title"] == "T" * 100
    assert body["status"]["privacyStatus"] == "private"
    assert body["status"]["selfDeclaredMadeForKids"] is False
    assert body["snippet"]["categoryId"] == "22"
    assert "tags" not in body["snippet"]


def test_metadata_uses_per_destination_options():
    body = build_metadata(PublishRequest(
        platform="youtube", video_path="/x", filename="clip.mp4", title="Clip",
        description="Desc",
        options={"privacy_status": "unlisted", "tags": ["ai", " ai ", "shorts"],
                 "category_id": "28", "made_for_kids": True}))
    assert body["status"] == {"privacyStatus": "unlisted",
                              "selfDeclaredMadeForKids": True}
    assert body["snippet"]["tags"] == ["ai", "shorts"]
    assert body["snippet"]["categoryId"] == "28"


def test_an_unknown_privacy_value_falls_back_to_private():
    body = build_metadata(PublishRequest(platform="youtube", video_path="/x",
                                         filename="clip.mp4", title="Clip",
                                         description="Desc",
                                         options={"privacy_status": "everyone"}))
    assert body["status"]["privacyStatus"] == "private"


# --- refusals before anything is sent --------------------------------------

def test_missing_media_is_a_clean_failure(env):
    adapter = _adapter(env, Recorder())
    result = adapter.publish(_request(env, video_path="/nope/clip.mp4"))
    assert result.ok is False and result.error_class == "media_missing"
    assert result.not_sent is True


def test_no_account_is_provider_not_configured(env):
    adapter = _adapter(env, Recorder())
    result = adapter.publish(_request(env, account_id=""))
    assert result.error_class == "provider_not_configured" and result.not_sent


def test_a_deleted_account_prevents_upload(env):
    env["store"].delete_youtube_account(env["account"]["id"], "")
    adapter = _adapter(env, Recorder())
    result = adapter.publish(_request(env))
    assert result.error_class == "provider_not_configured" and result.not_sent


def test_an_account_needing_reconnection_is_an_auth_failure(env):
    env["store"].mark_youtube_account_status(env["account"]["id"], "REAUTH_REQUIRED")
    adapter = _adapter(env, Recorder())
    result = adapter.publish(_request(env))
    assert result.error_class == "provider_auth" and result.not_sent


def test_unapproved_media_never_reaches_the_adapter(env, tmp_path):
    """The approval gate stays where it was: job creation, before staging."""
    output = tmp_path / "output"
    job_dir = output / JOB_ID
    job_dir.mkdir(parents=True)
    (job_dir / f"{BASE}_metadata.json").write_text(json.dumps({"shorts": [{
        "render_index": 0, "approval_status": "PENDING", "title": "T",
        "video_url": f"/videos/{JOB_ID}/{BASE}_clip_1.mp4"}]}), encoding="utf-8")
    (job_dir / f"{BASE}_clip_1.mp4").write_bytes(b"clip")
    service = PublishingService(env["store"],
                                MediaResolver(str(output), env["config"].staging_dir),
                                env["config"])
    with pytest.raises(Exception) as raised:
        service.create(caller=Caller(), job_id=JOB_ID, clip_index=0,
                       platforms=["youtube"],
                       youtube_account_id=env["account"]["id"])
    assert "Approve" in str(raised.value)


# --- upload ----------------------------------------------------------------

def test_successful_upload_returns_video_id_and_url(env):
    recorder = Recorder(chunks=[308, 200])
    adapter = _adapter(env, recorder)
    result = adapter.publish(_request(env))
    assert result.ok and result.provider_request_id == VIDEO_ID
    assert result.published_url == f"https://www.youtube.com/watch?v={VIDEO_ID}"

    start = recorder.calls[0]
    assert start.url.path == "/upload/youtube/v3/videos"
    assert start.url.params["uploadType"] == "resumable"
    assert start.url.params["part"] == "snippet,status"
    assert start.headers["x-upload-content-length"] == str(300 * 1024)
    body = json.loads(start.content)
    assert body["status"]["privacyStatus"] == "private"

    first_chunk = recorder.calls[1]
    assert first_chunk.headers["content-range"] == "bytes 0-262143/307200"
    # Chunks carry no Authorization header: the session URI authorises itself.
    assert "authorization" not in first_chunk.headers


def test_a_resumable_session_is_continued_where_it_stopped(env):
    recorder = Recorder(chunks=[308, 308, 200])
    adapter = _adapter(env, recorder)
    result = adapter.publish(_request(env))
    assert result.ok
    ranges = [call.headers.get("content-range") for call in recorder.calls[1:]]
    assert ranges[0] == "bytes 0-262143/307200"
    assert ranges[1] == "bytes 262144-307199/307200"


def test_a_transient_chunk_error_is_retried_inside_the_attempt(env):
    recorder = Recorder(chunks=[503, 308, 200])
    adapter = _adapter(env, recorder)
    result = adapter.publish(_request(env))
    assert result.ok
    # The retry asked the session how far it got before resending.
    assert any(call.headers.get("content-range", "").startswith("bytes */")
               for call in recorder.calls)


def test_an_expired_access_token_is_refreshed_mid_upload(env):
    # The stored access token is stale, and the session answers 401 once (an
    # upload that outlives its token): the adapter refreshes and resumes the
    # same session rather than starting a new one.
    account = env["store"].get_youtube_account(env["account"]["id"])
    env["store"].update_youtube_account_tokens(
        env["account"]["id"], access_token_enc=account["access_token_enc"],
        access_token_expires_at="2000-01-01T00:00:00.000Z")
    recorder = Recorder(chunks=[401, 200])
    adapter = _adapter(env, recorder)
    result = adapter.publish(_request(env))
    assert result.ok
    token_calls = [call for call in recorder.calls
                   if call.url.host == "oauth2.googleapis.com"]
    assert len(token_calls) == 2          # before the upload, and forced by the 401
    sessions = {str(call.url) for call in recorder.calls if call.url.host == "upload.example"}
    assert sessions == {SESSION}          # never a second session


def test_rate_limit_is_retryable_and_nothing_was_created(env):
    recorder = Recorder(start_status=429)
    adapter = _adapter(env, recorder)
    result = adapter.publish(_request(env))
    assert result.error_class == "provider_rate_limited"
    assert result.retryable is True and result.not_sent is True


def test_a_provider_server_error_is_retryable(env):
    recorder = Recorder(start_status=500)
    adapter = _adapter(env, recorder)
    result = adapter.publish(_request(env))
    assert result.error_class == "provider_unavailable"
    assert result.retryable is True and result.not_sent is True


def test_a_chunk_timeout_is_resumed_from_the_servers_own_progress(env):
    # The session says it holds the first chunk, so the upload continues there.
    recorder = Recorder(chunks=["timeout", 200])
    adapter = _adapter(env, recorder)
    result = adapter.publish(_request(env))
    assert result.ok and result.provider_request_id == VIDEO_ID
    sessions = {str(call.url) for call in recorder.calls if call.url.host == "upload.example"}
    assert sessions == {SESSION}


def test_a_timeout_that_cannot_be_verified_is_never_a_retryable_failure(env):
    recorder = Recorder(dead_session=True)
    adapter = _adapter(env, recorder)
    result = adapter.publish(_request(env))
    assert result.ok is False
    assert result.error_class == "provider_outcome_unknown"
    assert result.retryable is False and result.not_sent is False


def test_a_session_without_a_location_is_ambiguous(env):
    recorder = Recorder(skip_session=True)
    adapter = _adapter(env, recorder)
    result = adapter.publish(_request(env))
    assert result.error_class in ("provider_rejected", "provider_outcome_unknown")


# --- reconciliation --------------------------------------------------------

def test_reconcile_confirms_a_known_video(env):
    adapter = _adapter(env, Recorder())
    verdict, url, request_id = adapter.reconcile({
        "provider_request_id": VIDEO_ID,
        "platform_account_id": env["account"]["id"]})
    assert verdict == "PUBLISHED"
    assert url.endswith(VIDEO_ID) and request_id == VIDEO_ID


def test_reconcile_without_a_video_id_stays_unknown(env):
    adapter = _adapter(env, Recorder())
    assert adapter.reconcile({"provider_request_id": "", "platform_account_id":
                              env["account"]["id"]})[0] == RECONCILE_UNKNOWN


def test_reconcile_of_a_missing_video_is_not_a_licence_to_reupload(env):
    adapter = _adapter(env, Recorder())
    verdict, _url, _id = adapter.reconcile({
        "provider_request_id": "zzzzzzzzzzz",
        "platform_account_id": env["account"]["id"]})
    # videos.list answered with no item: that is not proof it was never made.
    assert verdict == RECONCILE_UNKNOWN


# --- the worker's UNCERTAIN rule ------------------------------------------

def _worker_harness(tmp_path):
    config = _config(tmp_path)
    output = tmp_path / "output"
    job_dir = output / JOB_ID
    job_dir.mkdir(parents=True)
    (job_dir / f"{BASE}_metadata.json").write_text(json.dumps({"shorts": [{
        "render_index": 0, "approval_status": "APPROVED", "title": "A title",
        "description": "A description",
        "video_url": f"/videos/{JOB_ID}/{BASE}_clip_1.mp4"}]}), encoding="utf-8")
    (job_dir / f"{BASE}_clip_1.mp4").write_bytes(b"x" * (300 * 1024))
    store = PublishStore(config.database_url)
    resolver = MediaResolver(str(output), config.staging_dir)
    service = PublishingService(store, resolver, config)
    service.ensure_ready()
    cipher = TokenCipher(KEY)
    account = store.upsert_youtube_account(
        owner_id="", channel_id="UC_chan", channel_title="Channel",
        scopes=YOUTUBE_UPLOAD_SCOPE, refresh_token_enc=cipher.encrypt("refresh"),
        access_token_enc=cipher.encrypt("access"),
        access_token_expires_at="2099-01-01T00:00:00.000Z", status=CONNECTED)
    job, _ = service.create(caller=Caller(), job_id=JOB_ID, clip_index=0,
                            platforms=["youtube"], youtube_account_id=account["id"])
    return config, store, resolver, job


def test_a_timeout_leaves_the_target_uncertain_and_unclaimed(tmp_path):
    config, store, resolver, job = _worker_harness(tmp_path)
    target = job["targets"][0]
    assert target["provider"] == "youtube"
    assert target["platform_account_id"]

    recorder = Recorder(dead_session=True)
    adapter = YouTubeAdapter(config, http_client_factory=_factory(recorder))
    publisher = Publisher(config, store, resolver, [adapter],
                          worker_id="w", log=lambda message: None)
    publisher.tick()
    publisher.join(10)

    row = [t for t in store.get_job(job["id"], "")["targets"] if t["id"] == target["id"]][0]
    assert row["status"] == "UNCERTAIN"
    assert row["attempts"] == 1
    # Not claimed again on its own, even though attempts remain: retrying could
    # publish the same clip twice.
    assert store.claim_next_target("w", 60) is None
    uncertain = store.list_uncertain(10)
    assert uncertain and uncertain[0]["id"] == target["id"]
    # Nothing to reconcile by: only a person can resolve this one.
    assert adapter.reconcile(uncertain[0])[0] == RECONCILE_UNKNOWN


def test_a_refused_upload_is_retried_by_the_worker_with_a_clean_marker(tmp_path):
    config, store, resolver, job = _worker_harness(tmp_path)
    recorder = Recorder(start_status=503)
    adapter = YouTubeAdapter(config, http_client_factory=_factory(recorder))
    publisher = Publisher(config, store, resolver, [adapter],
                          worker_id="w", log=lambda message: None)
    publisher.tick()
    publisher.join(10)

    row = store.get_job(job["id"], "")["targets"][0]
    assert row["status"] == "RETRY_WAIT"
    assert row["error_class"] == "provider_unavailable"
    # Nothing was left half-sent: the worker may claim it again after the backoff.
    assert row["dispatch_state"] != "SENDING"
    assert row["next_attempt_at"]
