"""YouTube channel detection: scopes, the channels.list request, error reasons.

The reported bug was an account with a working personal channel being told it
had none. The cause is the scope set: with an upload-only token, Google answers
``channels.list(mine=true)`` with HTTP 200 and an empty ``items`` array, which
is indistinguishable from an account without a channel. These tests pin the
request shape (``part=snippet,id&mine=true``), both scopes in the consent URL,
and the rule that only a successful lookup with no items may be reported as
"no channel". No test contacts Google.
"""
import logging

import httpx
import pytest

from publishing import config as publish_config
from publishing.db import PublishStore
from publishing.youtube.accounts import YouTubeAccounts
from publishing.youtube.client import (CHANNELS_PATH, YOUTUBE_API,
                                       YOUTUBE_READONLY_SCOPE, YOUTUBE_SCOPES,
                                       YOUTUBE_UPLOAD_SCOPE, ApiAnswer, GoogleClient)
from publishing.youtube.crypto import TokenCipher

KEY = TokenCipher.generate_key()
REDIRECT = "http://localhost:8000/api/publishing/accounts/youtube/callback"


# --- transport stand-ins ---------------------------------------------------

class FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.headers = {}

    def json(self):
        return self._payload


class FakeTransport:
    """Records the one request a client method makes and answers it."""

    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.calls = []

    def __call__(self, timeout):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def get(self, url, params=None, headers=None):
        self.calls.append({"url": url, "params": dict(params or {}),
                           "headers": dict(headers or {})})
        if self.error is not None:
            raise self.error
        return self.response


def _client(transport):
    return GoogleClient(publish_config.PublishConfig(), http_client_factory=transport)


def _google_error(status, reason, message="Request failed."):
    return FakeResponse(status, {
        "error": {"code": status, "message": message,
                  "errors": [{"reason": reason, "message": message}]},
    })


# --- the request itself ----------------------------------------------------

def test_channel_lookup_asks_for_mine_with_snippet_and_id():
    transport = FakeTransport(FakeResponse(200, {"items": [
        {"id": "UC_personal_channel", "snippet": {"title": "Snipzy"}}]}))
    answer = _client(transport).channel_identity("fresh-access-token")

    assert answer.ok is True
    assert answer.data == {"id": "UC_personal_channel", "title": "Snipzy"}
    call = transport.calls[0]
    # GET https://www.googleapis.com/youtube/v3/channels?part=snippet,id&mine=true
    assert call["url"] == f"{YOUTUBE_API}{CHANNELS_PATH}"
    assert call["params"] == {"part": "snippet,id", "mine": "true"}
    assert call["headers"]["Authorization"] == "Bearer fresh-access-token"


def test_the_consent_url_asks_for_upload_and_read():
    from urllib.parse import parse_qs, urlsplit
    from publishing.youtube.oauth import authorize_url

    config = publish_config.PublishConfig(youtube_client_id="cid",
                                          youtube_redirect_uri=REDIRECT)
    query = parse_qs(urlsplit(authorize_url(config, state="st")).query)
    assert query["scope"][0].split() == [YOUTUBE_UPLOAD_SCOPE, YOUTUBE_READONLY_SCOPE]
    assert query["access_type"] == ["offline"]
    assert query["prompt"] == ["consent"]


# --- "no channel" is only one of the answers -------------------------------

def test_empty_items_on_a_successful_lookup_is_no_channel():
    transport = FakeTransport(FakeResponse(200, {"items": []}))
    answer = _client(transport).channel_identity("token")
    assert answer.ok is False
    assert answer.reason == "no_channel" and answer.code == "no_channel"
    assert "no youtube channel" in answer.message.lower()


def test_a_malformed_item_is_not_treated_as_a_channel():
    transport = FakeTransport(FakeResponse(200, {"items": [{"snippet": {"title": "x"}}]}))
    answer = _client(transport).channel_identity("token")
    assert answer.ok is False and answer.reason == "no_channel"


def test_insufficient_permissions_is_not_reported_as_a_missing_channel():
    # Exactly what a token without youtube.readonly gets back.
    transport = FakeTransport(_google_error(
        403, "insufficientPermissions",
        "Request had insufficient authentication scopes."))
    answer = _client(transport).channel_identity("token")

    assert answer.ok is False
    assert answer.reason == "insufficient_permissions"
    assert answer.error_class == "provider_auth"
    assert answer.retryable is False
    assert "no youtube channel" not in answer.message.lower()


@pytest.mark.parametrize("status,reason_code,expected_reason,expected_class", [
    (403, "accessNotConfigured", "api_disabled", "provider_not_configured"),
    (403, "SERVICE_DISABLED", "api_disabled", "provider_not_configured"),
    (403, "quotaExceeded", "quota_exceeded", "provider_rate_limited"),
    (429, "rateLimitExceeded", "quota_exceeded", "provider_rate_limited"),
    (401, "authError", "invalid_credentials", "provider_auth"),
    (500, "backendError", "provider_error", "provider_unavailable"),
    (503, "backendError", "provider_error", "provider_unavailable"),
])
def test_google_api_errors_keep_their_own_reason(status, reason_code,
                                                 expected_reason, expected_class):
    answer = _client(FakeTransport(_google_error(status, reason_code))).channel_identity("t")
    assert answer.ok is False
    assert answer.reason == expected_reason
    assert answer.error_class == expected_class
    assert "no youtube channel" not in answer.message.lower()


def test_quota_is_retryable_and_a_dead_token_is_not():
    quota = _client(FakeTransport(_google_error(403, "quotaExceeded"))).channel_identity("t")
    assert quota.retryable is True
    token = _client(FakeTransport(_google_error(401, "authError"))).channel_identity("t")
    assert token.retryable is False


def test_a_dead_network_is_network_not_no_channel():
    transport = FakeTransport(error=httpx.ConnectError("name resolution failed"))
    answer = _client(transport).channel_identity("token")
    assert answer.ok is False
    assert answer.reason == "network"
    assert "no youtube channel" not in answer.message.lower()


def test_failures_are_logged_with_the_google_code_but_never_a_token(caplog):
    payload = {"error": {"code": 403,
                         "message": "Insufficient scopes. token=ya29.super-secret-value",
                         "errors": [{"reason": "insufficientPermissions"}]}}
    with caplog.at_level(logging.WARNING, logger="publishing.youtube.client"):
        _client(FakeTransport(FakeResponse(403, payload))).channel_identity(
            "ya29.super-secret-value")
    text = "\n".join(record.getMessage() for record in caplog.records)
    assert "insufficientPermissions" in text
    assert "HTTP 403" in text
    assert "ya29" not in text and "super-secret" not in text


# --- the accounts flow over the reported case ------------------------------

class StubGoogle:
    """The two calls ``YouTubeAccounts.complete`` makes, without HTTP."""

    def __init__(self, channel_answer):
        self.channel_answer = channel_answer
        self.exchange = ApiAnswer.success({
            "access_token": "access-1", "refresh_token": "refresh-1",
            "expires_in": 3600, "scope": " ".join(YOUTUBE_SCOPES)})
        self.refresh = ApiAnswer.success({"access_token": "access-2", "expires_in": 3600})
        self.refresh_calls = []

    def token_exchange(self, *, code, redirect_uri):
        return self.exchange

    def token_refresh(self, refresh_token):
        self.refresh_calls.append(refresh_token)
        return self.refresh

    def channel_identity(self, access_token):
        return self.channel_answer


def _accounts(tmp_path, google):
    config = publish_config.PublishConfig(
        database_url="sqlite:///" + str(tmp_path / "publish.db").replace("\\", "/"),
        staging_dir=str(tmp_path / "staging"),
        youtube_client_id="client-id",
        youtube_client_secret="client-secret",
        youtube_redirect_uri=REDIRECT,
        youtube_token_encryption_key=KEY,
        youtube_connect_return_url="http://localhost:5175/#app?tab=connected-accounts",
    )
    store = PublishStore(config.database_url)
    store.init_schema()
    return YouTubeAccounts(config, store, client=google,
                           cipher=TokenCipher(config.youtube_token_encryption_key)), store


def _connect(accounts, store):
    accounts.start("")
    with store._read() as conn:
        state = conn.execute(
            "SELECT state FROM youtube_oauth_states ORDER BY created_at DESC LIMIT 1"
        ).fetchone()["state"]
    return accounts.complete(state=state, code="auth-code")


def test_a_personal_channel_connects_and_is_stored_encrypted(tmp_path):
    google = StubGoogle(ApiAnswer.success({"id": "UC_snipzy", "title": "Snipzy"}))
    accounts, store = _accounts(tmp_path, google)

    result = _connect(accounts, store)
    assert result["outcome"] == "connected", result
    assert result["account"]["channel_id"] == "UC_snipzy"
    assert result["account"]["channel_title"] == "Snipzy"
    assert result["account"]["scopes"] == [YOUTUBE_UPLOAD_SCOPE, YOUTUBE_READONLY_SCOPE]

    row = store.list_youtube_accounts("")[0]
    assert row["refresh_token_enc"].startswith("fernet:v1:")
    assert "refresh-1" not in row["refresh_token_enc"]
    assert TokenCipher(KEY).decrypt(row["refresh_token_enc"]) == "refresh-1"
    # The freshly obtained token is what the lookup used.
    assert accounts.access_token(result["account"]["id"]) == "access-1"


def test_a_blocked_lookup_says_why_instead_of_no_channel(tmp_path):
    google = StubGoogle(ApiAnswer(ok=False, status=403, error_class="provider_auth",
                                  code="insufficientPermissions",
                                  reason="insufficient_permissions",
                                  message="missing read scope"))
    accounts, store = _accounts(tmp_path, google)

    result = _connect(accounts, store)
    assert result["outcome"] == "error"
    assert result["reason"] == "insufficient_permissions"
    assert result["error_code"] == "insufficientPermissions"
    assert store.list_youtube_accounts("") == []


def test_an_empty_listing_reports_no_channel(tmp_path):
    google = StubGoogle(ApiAnswer(ok=False, status=200, error_class="provider_rejected",
                                  code="no_channel", reason="no_channel",
                                  message="no items"))
    accounts, store = _accounts(tmp_path, google)

    result = _connect(accounts, store)
    assert result["reason"] == "no_channel"
    assert store.list_youtube_accounts("") == []


def test_an_expired_access_token_is_refreshed_and_persisted_encrypted(tmp_path):
    google = StubGoogle(ApiAnswer.success({"id": "UC_snipzy", "title": "Snipzy"}))
    accounts, store = _accounts(tmp_path, google)
    account_id = _connect(accounts, store)["account"]["id"]

    row = store.get_youtube_account(account_id)
    # Force the cached token past its expiry (the row keeps its ciphertext).
    store.update_youtube_account_tokens(
        account_id, access_token_enc=row["access_token_enc"],
        access_token_expires_at="2000-01-01T00:00:00.000Z")

    assert accounts.access_token(account_id) == "access-2"
    assert google.refresh_calls == ["refresh-1"]
    refreshed = store.get_youtube_account(account_id)
    assert "access-2" not in (refreshed["access_token_enc"] or "")
    assert TokenCipher(KEY).decrypt(refreshed["access_token_enc"]) == "access-2"
