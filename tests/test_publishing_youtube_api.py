"""``/api/publishing/accounts`` and the YouTube destination of a publish job.

Self-host has no accounts (one owner behind ``app_lock``), so the API's owner
scoping is exercised through the same store the cloud caller would use. Google
is replaced by a stand-in client: no test contacts it, and no response here may
ever carry a token.
"""
import json

import pytest
from fastapi import HTTPException

app_module = pytest.importorskip("app")
from fastapi.testclient import TestClient          # noqa: E402

from publishing import config as publish_config     # noqa: E402
from publishing import router as publishing_router  # noqa: E402
from publishing.db import PublishStore              # noqa: E402
from publishing.media import MediaResolver          # noqa: E402
from publishing.service import PublishingService    # noqa: E402
from publishing.youtube.accounts import YouTubeAccounts  # noqa: E402
from publishing.youtube.client import (YOUTUBE_READONLY_SCOPE,  # noqa: E402
                                       YOUTUBE_SCOPES, YOUTUBE_UPLOAD_SCOPE,
                                       ApiAnswer)
from publishing.youtube.crypto import TokenCipher   # noqa: E402

JOB_ID = "e5f6a7b8-c901-4d2e-8f3a-4b5c6d7e8f90"
BASE = "API Clip"
URL = "/api/publishing/jobs"
RETURN_URL = "http://localhost:5175/#app?tab=connected-accounts"
KEY = TokenCipher.generate_key()


class FakeGoogle:
    def __init__(self):
        self.exchange = ApiAnswer.success({
            "access_token": "access", "refresh_token": "refresh",
            "expires_in": 3600, "scope": " ".join(YOUTUBE_SCOPES)})
        self.refresh = ApiAnswer.success({"access_token": "access", "expires_in": 3600})
        self.channel = ApiAnswer.success({"id": "UC_api", "title": "API Channel"})
        self.revoked = []

    def token_exchange(self, *, code, redirect_uri):
        return self.exchange

    def token_refresh(self, refresh_token):
        return self.refresh

    def channel_identity(self, access_token):
        return self.channel

    def revoke(self, token):
        self.revoked.append(token)
        return True


def _write_job(output, *, approved=True):
    job_dir = output / JOB_ID
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / f"{BASE}_metadata.json").write_text(json.dumps({"shorts": [{
        "render_index": 0,
        "approval_status": "APPROVED" if approved else "PENDING",
        "title": "API title",
        "description": "API description",
        "video_url": f"/videos/{JOB_ID}/{BASE}_clip_1.mp4",
    }]}), encoding="utf-8")
    (job_dir / f"{BASE}_clip_1.mp4").write_bytes(b"clip-bytes")
    return job_dir


@pytest.fixture
def api(tmp_path, monkeypatch):
    output = tmp_path / "output"
    output.mkdir()
    config = publish_config.PublishConfig(
        database_url="sqlite:///" + str(tmp_path / "publish.db").replace("\\", "/"),
        staging_dir=str(tmp_path / "staging"),
        max_attempts=3,
        youtube_client_id="client-id",
        youtube_client_secret="client-secret",
        youtube_redirect_uri="http://localhost:8000/api/publishing/accounts/youtube/callback",
        youtube_token_encryption_key=KEY,
        youtube_connect_return_url=RETURN_URL,
    )
    store = PublishStore(config.database_url)
    service = PublishingService(store, MediaResolver(str(output), config.staging_dir),
                                config)
    service.ensure_ready()
    _write_job(output)
    google = FakeGoogle()
    accounts = YouTubeAccounts(config, store, client=google,
                               cipher=TokenCipher(config.youtube_token_encryption_key))
    publishing_router._RUNTIME["service"] = service
    monkeypatch.setattr(publishing_router, "accounts_service", lambda: accounts)
    monkeypatch.setenv("YOUTUBE_CONNECT_RETURN_URL", RETURN_URL)
    try:
        yield {"client": TestClient(app_module.app), "service": service, "store": store,
               "accounts": accounts, "google": google, "config": config, "output": output}
    finally:
        publishing_router._RUNTIME["service"] = None


def _connect(api, code="auth-code"):
    """Run the connect + callback pair through HTTP."""
    started = api["client"].post("/api/publishing/accounts/youtube/connect")
    assert started.status_code == 201, started.text
    url = started.json()["authorize_url"]
    state = url.split("state=")[1].split("&")[0]
    response = api["client"].get(
        f"/api/publishing/accounts/youtube/callback?state={state}&code={code}",
        follow_redirects=False)
    return started, response


def _payload(**overrides):
    body = {"job_id": JOB_ID, "clip_index": 0, "platforms": ["youtube"]}
    body.update(overrides)
    return body


# --- listing and configuration --------------------------------------------

def test_listing_reports_missing_configuration_without_leaking_it(api, monkeypatch):
    bare = publish_config.PublishConfig()
    monkeypatch.setattr(publishing_router, "accounts_service", lambda: YouTubeAccounts(
        bare, api["store"], client=FakeGoogle()))
    response = api["client"].get("/api/publishing/accounts")
    assert response.status_code == 200
    body = response.json()
    assert body["accounts"] == []
    youtube = body["providers"]["youtube"]
    assert youtube["configured"] is False
    assert "YOUTUBE_CLIENT_SECRET" in youtube["missing"]
    assert "client-secret" not in response.text


def test_connect_and_list_a_channel(api):
    started, callback = _connect(api)
    assert started.json()["authorize_url"].startswith("https://accounts.google.com/")
    assert callback.status_code == 303
    assert "youtube=connected" in callback.headers["location"]

    listing = api["client"].get("/api/publishing/accounts").json()
    assert listing["providers"]["youtube"]["configured"] is True
    account = listing["accounts"][0]
    assert account["channel_title"] == "API Channel"
    assert account["channel_id"] == "UC_api"
    assert account["status"] == "CONNECTED"
    assert account["scopes"] == [YOUTUBE_UPLOAD_SCOPE, YOUTUBE_READONLY_SCOPE]
    # No token, code or secret anywhere in the listing.
    text = json.dumps(listing).lower()
    for forbidden in ("access", "refresh", "auth-code", "client-secret", "fernet"):
        assert forbidden not in text


def test_connect_without_configuration_is_503_with_the_missing_names(api, monkeypatch):
    bare = publish_config.PublishConfig()
    monkeypatch.setattr(publishing_router, "accounts_service", lambda: YouTubeAccounts(
        bare, api["store"], client=FakeGoogle()))
    response = api["client"].post("/api/publishing/accounts/youtube/connect")
    assert response.status_code == 503
    assert "YOUTUBE_CLIENT_ID" in response.json()["detail"]


def test_invalid_state_redirects_with_a_reason_not_a_stack(api):
    response = api["client"].get(
        "/api/publishing/accounts/youtube/callback?state=bogus&code=x",
        follow_redirects=False)
    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith(RETURN_URL)
    assert "youtube=error" in location and "reason=invalid_state" in location


def test_cancellation_redirects_as_cancelled(api):
    started = api["client"].post("/api/publishing/accounts/youtube/connect").json()
    state = started["authorize_url"].split("state=")[1].split("&")[0]
    response = api["client"].get(
        f"/api/publishing/accounts/youtube/callback?state={state}&error=access_denied",
        follow_redirects=False)
    assert "youtube=cancelled" in response.headers["location"]
    assert api["client"].get("/api/publishing/accounts").json()["accounts"] == []


def test_disconnect_removes_the_account(api):
    _connect(api)
    account = api["client"].get("/api/publishing/accounts").json()["accounts"][0]
    response = api["client"].delete(f"/api/publishing/accounts/{account['id']}")
    assert response.status_code == 200, response.text
    assert response.json()["revoked"] is True
    assert api["google"].revoked == ["refresh"]
    assert api["client"].get("/api/publishing/accounts").json()["accounts"] == []
    # A second disconnect is a 404, not a silent success.
    assert api["client"].delete(
        f"/api/publishing/accounts/{account['id']}").status_code == 404


def test_reauthorize_returns_a_consent_url_for_that_account(api):
    _connect(api)
    account = api["client"].get("/api/publishing/accounts").json()["accounts"][0]
    response = api["client"].post(
        f"/api/publishing/accounts/{account['id']}/reauthorize")
    assert response.status_code == 201
    assert "accounts.google.com" in response.json()["authorize_url"]


def _connect_with_channel_answer(api, answer):
    """Run connect + callback with a stand-in channel lookup answer."""
    api["google"].channel = answer
    started = api["client"].post("/api/publishing/accounts/youtube/connect").json()
    state = started["authorize_url"].split("state=")[1].split("&")[0]
    return api["client"].get(
        f"/api/publishing/accounts/youtube/callback?state={state}&code=auth-code",
        follow_redirects=False)


def test_a_channel_permission_failure_does_not_claim_there_is_no_channel(api):
    response = _connect_with_channel_answer(api, ApiAnswer(
        ok=False, status=403, error_class="provider_auth", code="insufficientPermissions",
        reason="insufficient_permissions", message="scope missing"))
    location = response.headers["location"]
    assert "youtube=error" in location
    assert "reason=insufficient_permissions" in location
    assert api["client"].get("/api/publishing/accounts").json()["accounts"] == []


def test_an_empty_lookup_is_the_only_no_channel_redirect(api):
    response = _connect_with_channel_answer(api, ApiAnswer(
        ok=False, status=200, error_class="provider_rejected", code="no_channel",
        reason="no_channel", message="no items"))
    assert "reason=no_channel" in response.headers["location"]


def test_a_network_failure_redirects_as_network_not_no_channel(api):
    response = _connect_with_channel_answer(api, ApiAnswer(
        ok=False, error_class="network_error", reason="network",
        message="Could not reach Google."))
    assert "reason=network" in response.headers["location"]


def test_unauthenticated_requests_are_refused(api, monkeypatch):
    async def refuse(_request):
        raise HTTPException(status_code=401, detail="Authentication required")

    monkeypatch.setattr(publishing_router, "caller_from_request", refuse)
    assert api["client"].get("/api/publishing/accounts").status_code == 401
    assert api["client"].post(
        "/api/publishing/accounts/youtube/connect").status_code == 401


# --- account selection on a publish job -----------------------------------

def test_a_job_can_target_the_connected_channel(api):
    _connect(api)
    account = api["client"].get("/api/publishing/accounts").json()["accounts"][0]
    response = api["client"].post(URL, json=_payload(
        youtube_account_id=account["id"],
        youtube={"privacy_status": "unlisted", "tags": ["ai"], "made_for_kids": False}))
    assert response.status_code == 201, response.text
    target = response.json()["job"]["targets"][0]
    assert target["provider"] == "youtube"
    assert target["platform_account_id"] == account["id"]
    assert json.loads(target["platform_options"]) == {
        "privacy_status": "unlisted", "category_id": "22",
        "tags": ["ai"], "made_for_kids": False}


def test_without_an_account_youtube_keeps_the_default_provider(api):
    response = api["client"].post(URL, json=_payload())
    assert response.status_code == 201
    target = response.json()["job"]["targets"][0]
    # NULL provider: the worker falls back to the deployment's default adapter
    # (Upload-Post), exactly as before Phase 3A.
    assert target["provider"] is None
    assert target["platform_account_id"] is None


def test_privacy_defaults_to_private(api):
    _connect(api)
    account = api["client"].get("/api/publishing/accounts").json()["accounts"][0]
    response = api["client"].post(URL, json=_payload(
        youtube_account_id=account["id"], youtube={}))
    assert response.status_code == 201, response.text
    options = json.loads(response.json()["job"]["targets"][0]["platform_options"])
    assert options["privacy_status"] == "private"


def test_an_unknown_account_is_refused(api):
    response = api["client"].post(URL, json=_payload(youtube_account_id="nope"))
    assert response.status_code == 422
    assert "not found" in response.json()["detail"].lower()


def test_an_account_needing_reconnection_is_refused_at_creation(api):
    _connect(api)
    account = api["client"].get("/api/publishing/accounts").json()["accounts"][0]
    api["store"].mark_youtube_account_status(account["id"], "REAUTH_REQUIRED")
    response = api["client"].post(URL, json=_payload(youtube_account_id=account["id"]))
    assert response.status_code == 422
    assert "reconnect" in response.json()["detail"].lower()


def test_an_account_id_without_the_youtube_platform_is_refused(api):
    _connect(api)
    account = api["client"].get("/api/publishing/accounts").json()["accounts"][0]
    response = api["client"].post(URL, json=_payload(
        platforms=["tiktok"], youtube_account_id=account["id"]))
    assert response.status_code == 422


@pytest.mark.parametrize("options", [
    {"privacy_status": "everyone"},
    {"category_id": "abc"},
    {"tags": "not-a-list"},
    {"tags": [f"tag-{index}" for index in range(31)]},
])
def test_invalid_youtube_options_are_refused(api, options):
    _connect(api)
    account = api["client"].get("/api/publishing/accounts").json()["accounts"][0]
    response = api["client"].post(URL, json=_payload(
        youtube_account_id=account["id"], youtube=options))
    assert response.status_code == 422, response.text


def test_a_deleted_channel_cannot_be_selected(api):
    _connect(api)
    account = api["client"].get("/api/publishing/accounts").json()["accounts"][0]
    api["client"].delete(f"/api/publishing/accounts/{account['id']}")
    response = api["client"].post(URL, json=_payload(youtube_account_id=account["id"]))
    assert response.status_code == 422
