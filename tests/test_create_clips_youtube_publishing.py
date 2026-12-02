"""End-to-end tests for Create Clips -> direct YouTube publishing (no real uploads).

Verifies the exact integration path between the Create Clips Post modal payload,
``/api/publishing/jobs``, ``PublishingService``, ``PublishStore``, ``Publisher``
worker, ``YouTubeAdapter``, and ``UploadPostAdapter``.
"""
import json

import pytest

app_module = pytest.importorskip("app")
from fastapi.testclient import TestClient  # noqa: E402

from publishing import config as publish_config  # noqa: E402
from publishing import router as publishing_router  # noqa: E402
from publishing.adapters import build_adapters  # noqa: E402
from publishing.db import PublishStore  # noqa: E402
from publishing.media import MediaResolver  # noqa: E402
from publishing.service import PublishingService  # noqa: E402
from publishing.worker import Publisher  # noqa: E402
from publishing.youtube.accounts import YouTubeAccounts  # noqa: E402
from publishing.youtube.client import YOUTUBE_SCOPES, ApiAnswer  # noqa: E402
from publishing.youtube.crypto import TokenCipher  # noqa: E402

JOB_ID = "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
BASE = "Create Clips Test"
KEY = TokenCipher.generate_key()


class FakeGoogleClient:
    """In-memory Google OAuth + YouTube resumable upload client (never hits network)."""

    def __init__(self):
        self.uploads = []
        self.chunks = []

    def token_exchange(self, *, code, redirect_uri):
        return ApiAnswer.success({
            "access_token": "ya29.fake-access",
            "refresh_token": "1//fake-refresh",
            "expires_in": 3600,
            "scope": " ".join(YOUTUBE_SCOPES),
        })

    def token_refresh(self, refresh_token):
        return ApiAnswer.success({"access_token": "ya29.refreshed", "expires_in": 3600})

    def channel_identity(self, access_token):
        return ApiAnswer.success({"id": "UC_personal", "title": "Personal Channel"})

    def start_upload(self, access_token, *, body, size, mime_type="video/mp4"):
        self.uploads.append({"access_token": access_token, "body": body, "size": size})
        return ApiAnswer.success({"session": "https://upload.example.invalid/session/1"})

    def upload_chunk(self, session_url, *, path, offset, total, chunk_size):
        self.chunks.append({"session_url": session_url, "offset": offset, "total": total})
        return ApiAnswer.success({"video_id": "dQw4w9WgXcQ"})


class FakeUploadPostResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload or {"request_id": "up-req-1", "url": "https://tiktok.example.invalid/1"}

    def json(self):
        return self._payload


class FakeUploadPostHttpClient:
    def __init__(self, recorder):
        self._recorder = recorder

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def post(self, url, headers=None, data=None, files=None):
        self._recorder.append({"url": url, "data": dict(data or {})})
        return FakeUploadPostResponse()


def _write_clip(output, *, approved=True, render_index=0):
    job_dir = output / JOB_ID
    job_dir.mkdir(parents=True, exist_ok=True)
    clip_num = render_index + 1
    (job_dir / f"{BASE}_metadata.json").write_text(json.dumps({
        "shorts": [{
            "render_index": render_index,
            "approval_status": "APPROVED" if approved else "PENDING",
            "title": "Clip Default Title",
            "description": "Clip Default Description",
            "video_url": f"/videos/{JOB_ID}/{BASE}_clip_{clip_num}.mp4",
        }],
    }), encoding="utf-8")
    (job_dir / f"{BASE}_clip_{clip_num}.mp4").write_bytes(b"fake-mp4-content")


@pytest.fixture
def env(tmp_path, monkeypatch):
    output = tmp_path / "output"
    output.mkdir()
    monkeypatch.delenv("UPLOAD_POST_API_KEY", raising=False)
    config = publish_config.PublishConfig(
        database_url="sqlite:///" + str(tmp_path / "publish.db").replace("\\", "/"),
        staging_dir=str(tmp_path / "staging"),
        max_attempts=3,
        upload_post_api_key="",
        upload_post_profile="",
        youtube_client_id="client-id",
        youtube_client_secret="client-secret",
        youtube_redirect_uri="http://localhost:8000/api/publishing/accounts/youtube/callback",
        youtube_token_encryption_key=KEY,
        youtube_connect_return_url="http://localhost:5175/#app?tab=connected-accounts",
    )
    store = PublishStore(config.database_url)
    resolver = MediaResolver(str(output), config.staging_dir)
    service = PublishingService(store, resolver, config)
    service.ensure_ready()
    _write_clip(output, approved=True, render_index=0)

    google = FakeGoogleClient()
    accounts = YouTubeAccounts(config, store, client=google,
                               cipher=TokenCipher(config.youtube_token_encryption_key))
    publishing_router._RUNTIME["service"] = service
    monkeypatch.setattr(publishing_router, "accounts_service", lambda: accounts)

    try:
        yield {
            "client": TestClient(app_module.app),
            "config": config,
            "store": store,
            "resolver": resolver,
            "service": service,
            "google": google,
            "accounts": accounts,
            "output": output,
        }
    finally:
        publishing_router._RUNTIME["service"] = None


def _connect_channel(env):
    started = env["client"].post("/api/publishing/accounts/youtube/connect")
    assert started.status_code == 201
    state = started.json()["authorize_url"].split("state=")[1].split("&")[0]
    cb = env["client"].get(
        f"/api/publishing/accounts/youtube/callback?state={state}&code=code-1",
        follow_redirects=False,
    )
    assert cb.status_code == 303
    return env["client"].get("/api/publishing/accounts").json()["accounts"][0]


def test_direct_youtube_publish_without_upload_post_key_reaches_adapter(env):
    account = _connect_channel(env)

    response = env["client"].post("/api/publishing/jobs", json={
        "job_id": JOB_ID,
        "clip_index": 0,
        "platforms": ["youtube"],
        "title": "Direct Short Title",
        "description": "Direct Short Description",
        "youtube_account_id": account["id"],
        "youtube": {"privacy_status": "private", "made_for_kids": True},
        "timezone": "UTC",
    })
    assert response.status_code == 201, response.text
    job = response.json()["job"]
    target = job["targets"][0]
    assert target["provider"] == "youtube"
    assert target["platform_account_id"] == account["id"]

    upload_post_calls = []
    adapters = build_adapters(
        env["config"],
        http_client_factory=lambda _timeout: FakeUploadPostHttpClient(upload_post_calls),
    )
    # Replace YouTubeAdapter's client + accounts with our fake Google client.
    yt_adapter = next(a for a in adapters if a.name == "youtube")
    yt_adapter.client = env["google"]
    yt_adapter.accounts = env["accounts"]

    worker = Publisher(env["config"], env["store"], env["resolver"], adapters, log=lambda _m: None)
    assert worker.tick() == 1
    worker.join(5.0)

    # Upload-Post was never called, and YouTubeAdapter received exact metadata/options.
    assert upload_post_calls == []
    assert len(env["google"].uploads) == 1
    body = env["google"].uploads[0]["body"]
    assert body["snippet"]["title"] == "Direct Short Title"
    assert body["snippet"]["description"] == "Direct Short Description"
    assert body["status"]["privacyStatus"] == "private"
    assert body["status"]["selfDeclaredMadeForKids"] is True

    updated = env["client"].get(f"/api/publishing/jobs/{job['id']}").json()["job"]
    assert updated["status"] == "COMPLETED"
    assert updated["targets"][0]["published_url"] == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


def test_multi_platform_job_keeps_youtube_on_youtube_and_tiktok_on_upload_post(env):
    account = _connect_channel(env)
    upload_post_calls = []
    up_config = publish_config.PublishConfig(
        database_url=env["config"].database_url,
        staging_dir=env["config"].staging_dir,
        upload_post_api_key="up-secret",
        upload_post_profile="creator-profile",
        youtube_client_id=env["config"].youtube_client_id,
        youtube_client_secret=env["config"].youtube_client_secret,
        youtube_redirect_uri=env["config"].youtube_redirect_uri,
        youtube_token_encryption_key=env["config"].youtube_token_encryption_key,
    )

    response = env["client"].post("/api/publishing/jobs", json={
        "job_id": JOB_ID,
        "clip_index": 0,
        "platforms": ["tiktok", "youtube"],
        "profile": "creator-profile",
        "title": "Cross Post Title",
        "description": "Cross Post Caption",
        "youtube_account_id": account["id"],
        "youtube": {"privacy_status": "unlisted", "made_for_kids": False},
    })
    assert response.status_code == 201, response.text
    targets = {t["platform"]: t for t in response.json()["job"]["targets"]}
    assert targets["youtube"]["provider"] == "youtube"
    assert targets["youtube"]["platform_account_id"] == account["id"]
    assert targets["tiktok"]["provider"] is None
    assert targets["tiktok"]["platform_account_id"] is None

    adapters = build_adapters(
        up_config,
        http_client_factory=lambda _timeout: FakeUploadPostHttpClient(upload_post_calls),
    )
    yt_adapter = next(a for a in adapters if a.name == "youtube")
    yt_adapter.client = env["google"]
    yt_adapter.accounts = env["accounts"]

    worker = Publisher(up_config, env["store"], env["resolver"], adapters, log=lambda _m: None)
    assert worker.tick() == 2
    worker.join(5.0)

    assert len(env["google"].uploads) == 1
    assert env["google"].uploads[0]["body"]["status"]["privacyStatus"] == "unlisted"
    assert len(upload_post_calls) == 1
    assert upload_post_calls[0]["data"]["platform[]"] == "tiktok"


def test_unapproved_clip_is_rejected_even_with_connected_youtube_channel(env):
    account = _connect_channel(env)
    _write_clip(env["output"], approved=False, render_index=0)

    response = env["client"].post("/api/publishing/jobs", json={
        "job_id": JOB_ID,
        "clip_index": 0,
        "platforms": ["youtube"],
        "youtube_account_id": account["id"],
        "youtube": {"privacy_status": "private", "made_for_kids": False},
    })
    assert response.status_code == 409
    assert "approve" in response.json()["detail"].lower()
    assert env["client"].get("/api/publishing/jobs").json()["total"] == 0
