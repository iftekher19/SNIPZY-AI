"""Google OAuth for YouTube publishing: state, tokens, refresh, ownership.

Google is never called: every test injects a stand-in client, so no code, token
or network request leaves the machine.
"""
import pytest

from publishing import config as publish_config
from publishing.db import NotFound, PublishStore
from publishing.youtube.accounts import (AccountError, CONNECTED, REAUTH_REQUIRED,
                                         YouTubeAccounts)
from publishing.youtube.client import (YOUTUBE_READONLY_SCOPE, YOUTUBE_SCOPES,
                                       YOUTUBE_UPLOAD_SCOPE, ApiAnswer)
from publishing.youtube.crypto import TokenCipher, TokenCryptoError
from publishing.youtube.oauth import authorize_url, new_state, return_url

KEY = TokenCipher.generate_key()
REDIRECT = "http://localhost:8000/api/publishing/accounts/youtube/callback"


def _config(tmp_path, **overrides):
    values = dict(
        database_url="sqlite:///" + str(tmp_path / "publish.db").replace("\\", "/"),
        staging_dir=str(tmp_path / "staging"),
        youtube_client_id="client-id.apps.googleusercontent.com",
        youtube_client_secret="client-secret",
        youtube_redirect_uri=REDIRECT,
        youtube_token_encryption_key=KEY,
        youtube_connect_return_url="http://localhost:5175/#app?tab=connected-accounts",
        youtube_oauth_state_ttl_seconds=600,
    )
    values.update(overrides)
    return publish_config.PublishConfig(**values)


class FakeGoogle:
    """Stands in for ``GoogleClient``; records what it was asked."""

    def __init__(self):
        self.exchange_calls = []
        self.refresh_calls = []
        self.revoked = []
        self.exchange = ApiAnswer.success({
            "access_token": "access-1", "refresh_token": "refresh-1",
            "expires_in": 3600, "scope": " ".join(YOUTUBE_SCOPES)})
        self.refresh = ApiAnswer.success({"access_token": "access-2",
                                          "expires_in": 3600})
        self.channel = ApiAnswer.success({"id": "UC_channel_1", "title": "My Channel"})
        self.revoke_ok = True

    def token_exchange(self, *, code, redirect_uri):
        self.exchange_calls.append((code, redirect_uri))
        return self.exchange

    def token_refresh(self, refresh_token):
        self.refresh_calls.append(refresh_token)
        return self.refresh

    def channel_identity(self, access_token):
        return self.channel

    def revoke(self, token):
        self.revoked.append(token)
        return self.revoke_ok


@pytest.fixture
def harness(tmp_path):
    config = _config(tmp_path)
    store = PublishStore(config.database_url)
    store.init_schema()
    google = FakeGoogle()
    accounts = YouTubeAccounts(config, store, client=google,
                               cipher=TokenCipher(config.youtube_token_encryption_key))
    return accounts, store, google, config


# --- state -----------------------------------------------------------------

def test_state_is_random_and_url_requests_offline_upload_and_read(harness):
    accounts, store, _google, config = harness
    assert new_state() != new_state()
    assert len(new_state()) >= 32

    result = accounts.start("")
    url = result["authorize_url"]
    assert url.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    assert "access_type=offline" in url
    assert "prompt=consent" in url
    assert "response_type=code" in url
    assert "state=" in url
    # Both scopes, and nothing else: upload publishes, readonly is what makes
    # channels.list(mine=true) answer at all.
    from urllib.parse import parse_qs, urlsplit
    scopes = parse_qs(urlsplit(url).query)["scope"][0].split()
    assert scopes == [YOUTUBE_UPLOAD_SCOPE, YOUTUBE_READONLY_SCOPE]
    assert "include_granted_scopes=true" in url

    with store._read() as conn:
        rows = conn.execute("SELECT * FROM youtube_oauth_states").fetchall()
    assert len(rows) == 1 and rows[0]["owner_id"] == ""


def test_state_is_single_use_and_expires(harness):
    accounts, store, _google, _config = harness
    state = "state-one"
    store.create_oauth_state(owner_id="", state=state, ttl_seconds=600)
    assert store.consume_oauth_state(state)["state"] == state
    # A replayed callback (refresh, second tab, shared URL) finds nothing.
    assert store.consume_oauth_state(state) is None

    store.create_oauth_state(owner_id="", state="state-old", ttl_seconds=-5)
    assert store.consume_oauth_state("state-old") is None


def test_invalid_and_missing_state_are_refused(harness):
    accounts, _store, google, _config = harness
    assert accounts.complete(state="not-a-state", code="c")["reason"] == "invalid_state"
    assert accounts.complete(state="", code="c")["reason"] == "invalid_state"
    assert google.exchange_calls == []


def test_user_cancellation_is_reported_and_consumes_the_state(harness):
    accounts, store, google, _config = harness
    store.create_oauth_state(owner_id="", state="cancel-state", ttl_seconds=600)
    result = accounts.complete(state="cancel-state", error="access_denied")
    assert result["outcome"] == "cancelled"
    assert result["reason"] == "access_denied"
    assert store.consume_oauth_state("cancel-state") is None
    assert google.exchange_calls == []


def test_oauth_errors_are_classified_not_echoed(harness):
    accounts, store, _google, _config = harness
    store.create_oauth_state(owner_id="", state="err-state", ttl_seconds=600)
    result = accounts.complete(state="err-state", error="server_error",
                               error_description="<html>secret=abc</html>")
    assert result["outcome"] == "error"
    assert result["reason"] == "oauth_error"
    assert "secret" not in str(result)


# --- tokens ----------------------------------------------------------------

def test_token_encryption_round_trip_is_not_plaintext(harness):
    accounts, store, google, _config = harness
    accounts.start("")
    result = accounts.complete(state=_last_state(store), code="auth-code")
    assert result["outcome"] == "connected", result
    row = store.list_youtube_accounts("")[0]
    assert row["refresh_token_enc"].startswith("fernet:v1:")
    assert "refresh-1" not in row["refresh_token_enc"]
    assert row["access_token_enc"] and "access-1" not in row["access_token_enc"]
    # The token really round-trips (the adapter needs it to refresh).
    cipher = TokenCipher(KEY)
    assert cipher.decrypt(row["refresh_token_enc"]) == "refresh-1"


def test_a_wrong_key_fails_loudly_instead_of_returning_garbage():
    cipher = TokenCipher(KEY)
    stored = cipher.encrypt("refresh-token")
    with pytest.raises(TokenCryptoError):
        TokenCipher(TokenCipher.generate_key()).decrypt(stored)
    with pytest.raises(TokenCryptoError):
        TokenCipher("").encrypt("refresh-token")


def test_public_account_shape_never_includes_a_token(harness):
    accounts, store, _google, _config = harness
    accounts.start("")
    accounts.complete(state=_last_state(store), code="auth-code")
    public = accounts.list("")[0]
    assert public["channel_id"] == "UC_channel_1"
    assert public["channel_title"] == "My Channel"
    assert public["status"] == CONNECTED and public["can_upload"] is True
    assert public["scopes"] == [YOUTUBE_UPLOAD_SCOPE, YOUTUBE_READONLY_SCOPE]
    flat = str(public).lower()
    assert "token" not in flat and "secret" not in flat and "access-1" not in flat


# --- connection outcomes ---------------------------------------------------

def test_duplicate_connection_updates_the_same_row(harness):
    accounts, store, _google, _config = harness
    accounts.start("")
    first = accounts.complete(state=_last_state(store), code="code-1")
    accounts.start("")
    second = accounts.complete(state=_last_state(store), code="code-2")
    assert first["account"]["id"] == second["account"]["id"]
    assert second["duplicate"] is True
    assert len(store.list_youtube_accounts("")) == 1


@pytest.mark.parametrize("granted", [
    YOUTUBE_UPLOAD_SCOPE,                 # no read scope: channels.list is blind
    YOUTUBE_READONLY_SCOPE,               # no upload scope: publishing impossible
    "",                                   # nothing granted at all
])
def test_a_denied_scope_is_refused(harness, granted):
    accounts, store, google, _config = harness
    google.exchange = ApiAnswer.success({
        "access_token": "a", "refresh_token": "r", "expires_in": 3600,
        "scope": granted})
    accounts.start("")
    result = accounts.complete(state=_last_state(store), code="code")
    assert result["reason"] == "missing_scope"
    assert result["missing_scopes"]
    assert store.list_youtube_accounts("") == []


def test_missing_refresh_token_is_refused_on_a_first_connection(harness):
    accounts, store, google, _config = harness
    google.exchange = ApiAnswer.success({
        "access_token": "a", "expires_in": 3600, "scope": " ".join(YOUTUBE_SCOPES)})
    accounts.start("")
    result = accounts.complete(state=_last_state(store), code="code")
    assert result["reason"] == "no_refresh_token"
    assert store.list_youtube_accounts("") == []


def test_expired_code_is_reported_without_storing_anything(harness):
    accounts, store, google, _config = harness
    google.exchange = ApiAnswer(ok=False, status=400, error_class="provider_auth",
                                message="invalid_grant", code="invalid_grant")
    accounts.start("")
    result = accounts.complete(state=_last_state(store), code="stale-code")
    assert result["outcome"] == "error" and result["reason"] == "token_exchange"
    assert store.list_youtube_accounts("") == []


def test_missing_configuration_is_named_not_guessed(tmp_path):
    config = _config(tmp_path, youtube_client_id="", youtube_redirect_uri="")
    accounts = YouTubeAccounts(config, client=FakeGoogle())
    assert accounts.missing() == ["YOUTUBE_CLIENT_ID", "YOUTUBE_REDIRECT_URI"]
    with pytest.raises(AccountError) as raised:
        accounts.start("")
    assert "YOUTUBE_CLIENT_ID" in raised.value.message


# --- refresh, revocation, ownership ---------------------------------------

def test_access_token_is_cached_then_refreshed_when_expired(harness):
    accounts, store, google, _config = harness
    accounts.start("")
    accounts.complete(state=_last_state(store), code="code")
    account_id = store.list_youtube_accounts("")[0]["id"]

    assert accounts.access_token(account_id) == "access-1"
    assert google.refresh_calls == []          # still valid: no round trip

    account = store.get_youtube_account(account_id)
    store.update_youtube_account_tokens(account_id, access_token_enc=account["access_token_enc"],
                                        access_token_expires_at="2000-01-01T00:00:00.000Z")
    assert accounts.access_token(account_id) == "access-2"
    assert google.refresh_calls == ["refresh-1"]
    # The refreshed token is persisted, encrypted, so the next call reuses it.
    row = store.get_youtube_account(account_id)
    assert "access-2" not in (row["access_token_enc"] or "")


def test_revoked_credentials_mark_the_account_for_reconnection(harness):
    accounts, store, google, _config = harness
    accounts.start("")
    accounts.complete(state=_last_state(store), code="code")
    account_id = store.list_youtube_accounts("")[0]["id"]
    account = store.get_youtube_account(account_id)
    store.update_youtube_account_tokens(account_id, access_token_enc=account["access_token_enc"],
                                        access_token_expires_at="2000-01-01T00:00:00.000Z")
    google.refresh = ApiAnswer(ok=False, status=400, error_class="provider_auth",
                               message="Token has been expired or revoked.",
                               code="invalid_grant")

    with pytest.raises(AccountError) as raised:
        accounts.access_token(account_id)
    assert raised.value.error_class == "provider_auth"
    row = store.get_youtube_account(account_id)
    assert row["status"] == REAUTH_REQUIRED
    assert "Reconnect" in row["last_error"]
    assert accounts.list("")[0]["can_upload"] is False


def test_accounts_are_scoped_to_their_owner(harness):
    accounts, store, _google, _config = harness
    accounts.start("owner-a")
    accounts.complete(state=_last_state(store), code="code")
    account_id = store.list_youtube_accounts("owner-a")[0]["id"]

    assert accounts.list("owner-b") == []
    with pytest.raises(NotFound):
        accounts.start("owner-b", account_id=account_id)
    with pytest.raises(NotFound):
        accounts.disconnect(account_id, "owner-b")
    # The owner's own row is untouched by the refused attempt.
    assert store.get_youtube_account(account_id, "owner-a") is not None


def test_disconnect_revokes_and_removes_the_credentials(harness):
    accounts, store, google, _config = harness
    accounts.start("")
    accounts.complete(state=_last_state(store), code="code")
    account_id = store.list_youtube_accounts("")[0]["id"]

    result = accounts.disconnect(account_id, "")
    assert result == {"id": account_id, "revoked": True}
    assert google.revoked == ["refresh-1"]
    assert store.get_youtube_account(account_id) is None
    with pytest.raises(AccountError) as raised:
        accounts.access_token(account_id)
    assert raised.value.error_class == "provider_not_configured"


def test_reauthorize_reuses_the_same_row(harness):
    accounts, store, _google, _config = harness
    accounts.start("")
    accounts.complete(state=_last_state(store), code="code")
    account_id = store.list_youtube_accounts("")[0]["id"]

    url = accounts.start("", account_id=account_id)["authorize_url"]
    assert "state=" in url
    # The hint travels with the state, so the callback updates this row.
    with store._read() as conn:
        row = conn.execute("SELECT account_hint FROM youtube_oauth_states").fetchone()
    assert row["account_hint"] == account_id
    result = accounts.complete(state=_last_state(store), code="code-2")
    assert result["account"]["id"] == account_id
    assert len(store.list_youtube_accounts("")) == 1


# --- helpers ---------------------------------------------------------------

def _last_state(store) -> str:
    with store._read() as conn:
        row = conn.execute(
            "SELECT state FROM youtube_oauth_states ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
    return row["state"] if row else ""


def test_return_url_keeps_the_dashboard_hash_route():
    config = publish_config.PublishConfig(
        youtube_connect_return_url="http://localhost:5175/#app?tab=connected-accounts")
    assert return_url(config, "connected") == \
        "http://localhost:5175/#app?tab=connected-accounts&youtube=connected"
    assert return_url(config, "error", "invalid_state").endswith(
        "youtube=error&reason=invalid_state")
    default = publish_config.PublishConfig()
    assert "youtube=connected" in return_url(default, "connected")


def test_authorize_url_uses_the_configured_redirect_exactly():
    config = publish_config.PublishConfig(
        youtube_client_id="cid", youtube_redirect_uri=REDIRECT)
    url = authorize_url(config, state="st")
    assert "redirect_uri=" + REDIRECT.replace(":", "%3A").replace("/", "%2F") in url
