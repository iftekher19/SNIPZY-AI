"""Connected YouTube accounts: connect, reauthorize, list, disconnect, tokens.

The account row is the only place a channel's credentials live. It holds
ciphertext, never a token, and :meth:`YouTubeAccounts.list` is the only shape
the API ever serialises — no column that could carry a credential is in it.

Ownership follows the publishing store: ``owner_id`` is ``""`` on a self-host
deployment (one owner, behind ``app_lock``) and the account id in cloud mode.
The OAuth *callback* has no bearer token (it is a browser redirect), so the
owner of the flow comes from the persisted, single-use state row — a state that
was created by an authenticated caller. That is the whole authorisation of the
callback.
"""
from __future__ import annotations

from ..db import NotFound, PublishStore
from ..errors import (
    PERMANENT,
    PROVIDER_AUTH,
    PROVIDER_NOT_CONFIGURED,
    PROVIDER_OUTCOME_UNKNOWN,
    PROVIDER_REJECTED,
    PROVIDER_UNAVAILABLE,
    PublishError,
)
from ..models import now_utc, parse_iso, to_iso
from .client import GoogleClient, YOUTUBE_SCOPES
from .crypto import TokenCipher, TokenCryptoError
from .oauth import authorize_url, new_state, state_ttl

CONNECTED = "CONNECTED"
REAUTH_REQUIRED = "REAUTH_REQUIRED"
PLATFORM = "youtube"
# An access token is reused until this close to its expiry, so a burst of
# uploads is not a token request each and a slow upload does not start with an
# already-expired token.
EXPIRY_SKEW_SECONDS = 120


class AccountError(PublishError):
    """A connected account cannot be used; the message says what to do."""

    error_class = PROVIDER_AUTH
    retryable = False


def _public(row) -> dict:
    """The only account shape that leaves this module (no credentials)."""
    if row is None:
        return {}
    scopes = [scope for scope in str(row.get("scopes") or "").split() if scope]
    status = str(row.get("status") or REAUTH_REQUIRED)
    return {
        "id": row.get("id"),
        "platform": row.get("platform") or PLATFORM,
        "channel_id": row.get("channel_id") or "",
        "channel_title": row.get("channel_title") or "",
        "status": status,
        "can_upload": status == CONNECTED,
        "scopes": scopes,
        "connected_at": row.get("connected_at"),
        "updated_at": row.get("updated_at"),
        "last_error": row.get("last_error") or "",
    }


class YouTubeAccounts:
    """Account lifecycle over ``PublishStore`` and Google's OAuth endpoints."""

    def __init__(self, config, store: PublishStore = None, *, client: GoogleClient = None,
                 cipher: TokenCipher = None):
        self.config = config
        self.store = store or PublishStore(config.database_url,
                                           busy_timeout=config.busy_timeout_seconds)
        self.client = client or GoogleClient(config)
        self.cipher = cipher or TokenCipher(config.youtube_token_encryption_key)

    # --- configuration -----------------------------------------------------
    def missing(self) -> list:
        """The settings a direct YouTube connection still needs, by name."""
        missing = []
        if not (self.config.youtube_client_id or "").strip():
            missing.append("YOUTUBE_CLIENT_ID")
        if not (self.config.youtube_client_secret or "").strip():
            missing.append("YOUTUBE_CLIENT_SECRET")
        if not (self.config.youtube_redirect_uri or "").strip():
            missing.append("YOUTUBE_REDIRECT_URI")
        if not self.cipher.configured:
            missing.append("YOUTUBE_TOKEN_ENCRYPTION_KEY")
        return missing

    def configuration(self) -> dict:
        missing = self.missing()
        return {
            "configured": not missing,
            "missing": missing,
            "redirect_uri": (self.config.youtube_redirect_uri or "").strip() or None,
            "callback_path": "/api/publishing/accounts/youtube/callback",
            "scope": " ".join(YOUTUBE_SCOPES),
            "scopes": list(YOUTUBE_SCOPES),
        }

    def _require_configured(self) -> None:
        missing = self.missing()
        if missing:
            raise AccountError(
                "Direct YouTube publishing is not configured on this deployment: missing "
                + ", ".join(missing) + ".",
                error_class=PROVIDER_NOT_CONFIGURED)

    # --- account lifecycle -------------------------------------------------
    def list(self, owner_id: str = "") -> list:
        # Listing needs no OAuth client: an account stored before a setting was
        # removed must still be visible (and disconnectable) instead of
        # vanishing behind a configuration error.
        return [_public(row) for row in self.store.list_youtube_accounts(owner_id or "")]

    def start(self, owner_id: str = "", *, account_id: str = None) -> dict:
        """Begin a connection (or a reconnection of ``account_id``)."""
        self._require_configured()
        if account_id:
            account = self.store.get_youtube_account(account_id, owner_id or "")
            if account is None:
                raise NotFound("YouTube account not found")
        state = new_state()
        self.store.create_oauth_state(
            owner_id=owner_id or "", state=state, purpose="connect",
            account_hint=account_id or "", ttl_seconds=state_ttl(self.config))
        return {"authorize_url": authorize_url(self.config, state=state)}

    def complete(self, *, state, code=None, error=None, error_description=None) -> dict:
        """Finish a connection. Returns ``{outcome, reason, account}``.

        ``outcome`` is ``connected``, ``cancelled`` (the user said no on
        Google's screen) or ``error``. It never raises for a provider or user
        outcome: the callback must be able to redirect with a clear message.
        """
        if not state:
            return {"outcome": "error", "reason": "invalid_state"}
        row = self.store.consume_oauth_state(state)
        if row is None:
            return {"outcome": "error", "reason": "invalid_state"}
        owner_id = row.get("owner_id") or ""
        hint = row.get("account_hint") or ""

        if error:
            reason = "access_denied" if str(error) in ("access_denied", "consent_required") \
                else "oauth_error"
            return {"outcome": "cancelled" if reason == "access_denied" else "error",
                    "reason": reason, "owner_id": owner_id}
        if not code:
            return {"outcome": "error", "reason": "missing_code", "owner_id": owner_id}
        if self.missing():
            return {"outcome": "error", "reason": "not_configured", "owner_id": owner_id}

        answer = self.client.token_exchange(code=code,
                                            redirect_uri=self.config.youtube_redirect_uri)
        if not answer.ok:
            return {"outcome": "error", "reason": "token_exchange",
                    "error_code": answer.code, "owner_id": owner_id}
        data = answer.data if isinstance(answer.data, dict) else {}
        access_token = str(data.get("access_token") or "")
        refresh_token = str(data.get("refresh_token") or "")
        granted = [scope for scope in str(data.get("scope") or "").split() if scope]
        if not access_token:
            return {"outcome": "error", "reason": "token_exchange", "owner_id": owner_id}
        missing_scopes = [scope for scope in YOUTUBE_SCOPES if scope not in granted]
        if missing_scopes:
            # A denied scope comes back as a successful exchange without the
            # scope, so this check is the one that catches "not granted". The
            # read scope is required too: without it the channel lookup below
            # cannot see the channel.
            return {"outcome": "error", "reason": "missing_scope",
                    "missing_scopes": missing_scopes, "owner_id": owner_id}

        identity = self.client.channel_identity(access_token)
        if not identity.ok:
            # The client classifies the failure (no channel, missing read
            # permission, disabled API, quota, credentials, network) and the
            # dashboard has copy for each. "No channel" is only ever produced
            # by a successful lookup that returned no items.
            return {"outcome": "error", "reason": identity.reason or "provider_error",
                    "error_code": identity.code, "owner_id": owner_id}
        channel_id = str((identity.data or {}).get("id") or "")
        channel_title = str((identity.data or {}).get("title") or "")
        if not channel_id:
            return {"outcome": "error", "reason": "no_channel", "owner_id": owner_id}

        existing = self.store.get_youtube_account_by_channel(owner_id, channel_id)
        if not refresh_token and not (existing and existing.get("refresh_token_enc")):
            # Without a refresh token the account would stop working within the
            # hour; storing it would look connected and fail later.
            return {"outcome": "error", "reason": "no_refresh_token", "owner_id": owner_id}

        try:
            refresh_enc = self.cipher.encrypt(refresh_token) if refresh_token else None
            access_enc = self.cipher.encrypt(access_token)
        except TokenCryptoError:
            return {"outcome": "error", "reason": "encryption_unavailable",
                    "owner_id": owner_id}

        try:
            expires_in = max(0, int(data.get("expires_in") or 0))
        except (TypeError, ValueError):
            expires_in = 0
        from datetime import timedelta
        expires_at = to_iso(now_utc() + timedelta(seconds=expires_in))

        row = self.store.upsert_youtube_account(
            owner_id=owner_id, channel_id=channel_id, channel_title=channel_title,
            scopes=" ".join(granted), refresh_token_enc=refresh_enc,
            access_token_enc=access_enc, access_token_expires_at=expires_at,
            status=CONNECTED, last_error=None, account_id=hint or None)
        return {"outcome": "connected", "reason": "connected",
                "account": _public(row), "duplicate": existing is not None,
                "owner_id": owner_id}

    def disconnect(self, account_id: str, owner_id: str = "") -> dict:
        """Revoke at Google (best effort) and delete the stored credentials."""
        account = self.store.get_youtube_account(account_id, owner_id or "")
        if account is None:
            raise NotFound("YouTube account not found")
        token = ""
        for column in ("refresh_token_enc", "access_token_enc"):
            stored = account.get(column)
            if not stored:
                continue
            try:
                token = self.cipher.decrypt(stored)
            except TokenCryptoError:
                token = ""
            if token:
                break
        revoked = self.client.revoke(token) if token else False
        self.store.delete_youtube_account(account_id, owner_id or "")
        return {"id": account_id, "revoked": bool(revoked)}

    # --- credentials -------------------------------------------------------
    def access_token(self, account_id: str, *, force_refresh: bool = False) -> str:
        """A usable access token for the account, refreshing it when needed.

        Every failure is an ``AccountError`` carrying an ``error_class`` the
        worker already understands: an authentication problem is never handed
        back as a transient network error, because the two need different
        operator action.
        """
        if not account_id:
            raise AccountError(
                "No YouTube channel is selected for this destination.",
                error_class=PROVIDER_NOT_CONFIGURED)
        account = self.store.get_youtube_account(account_id)
        if account is None:
            raise AccountError(
                "This YouTube channel is no longer connected. Connect it again in "
                "Connected Accounts.", error_class=PROVIDER_NOT_CONFIGURED)
        if str(account.get("status") or "") != CONNECTED:
            raise AccountError(
                "This YouTube channel needs to be reconnected before it can publish.",
                error_class=PROVIDER_AUTH)
        if self.missing():
            raise AccountError(
                "Direct YouTube publishing is not configured on this deployment: missing "
                + ", ".join(self.missing()) + ".",
                error_class=PROVIDER_NOT_CONFIGURED)

        if not force_refresh:
            cached = self._cached_access_token(account)
            if cached:
                return cached

        try:
            refresh_token = self.cipher.decrypt(account.get("refresh_token_enc") or "")
        except TokenCryptoError as exc:
            self._mark(account_id, exc.message)
            raise AccountError(exc.message)
        answer = self.client.token_refresh(refresh_token)
        if not answer.ok:
            if answer.code == "invalid_grant" or answer.error_class == PROVIDER_AUTH:
                self._mark(account_id,
                           "YouTube declined the stored authorization (invalid_grant). "
                           "Reconnect the channel.")
                raise AccountError(
                    "YouTube declined the stored authorization. Reconnect the channel "
                    "in Connected Accounts.", error_class=PROVIDER_AUTH)
            error_class = answer.error_class or PROVIDER_UNAVAILABLE
            if error_class == PERMANENT:
                error_class = PROVIDER_UNAVAILABLE
            raise AccountError(answer.message or "Could not refresh the YouTube access token.",
                               error_class=error_class,
                               retryable=bool(answer.retryable))

        data = answer.data if isinstance(answer.data, dict) else {}
        access_token = str(data.get("access_token") or "")
        if not access_token:
            raise AccountError("Google did not return an access token.",
                               error_class=PROVIDER_OUTCOME_UNKNOWN, retryable=True)
        try:
            expires_in = max(0, int(data.get("expires_in") or 0))
        except (TypeError, ValueError):
            expires_in = 0
        expires_at = ""
        if expires_in:
            from datetime import timedelta
            expires_at = to_iso(now_utc() + timedelta(seconds=expires_in))
        try:
            access_enc = self.cipher.encrypt(access_token)
        except TokenCryptoError:
            # The token is still usable for this attempt; only caching fails.
            return access_token
        self.store.update_youtube_account_tokens(
            account_id, access_token_enc=access_enc, access_token_expires_at=expires_at)
        return access_token

    def _cached_access_token(self, account) -> str:
        stored = account.get("access_token_enc")
        if not stored:
            return ""
        expires = parse_iso(account.get("access_token_expires_at") or "")
        if expires is not None:
            remaining = (expires - now_utc()).total_seconds()
            if remaining <= EXPIRY_SKEW_SECONDS:
                return ""
        try:
            return self.cipher.decrypt(stored)
        except TokenCryptoError:
            return ""

    def _mark(self, account_id: str, message: str) -> None:
        try:
            self.store.mark_youtube_account_status(
                account_id, REAUTH_REQUIRED, last_error=message[:400])
        except Exception:
            # Marking is bookkeeping: the upload failure itself is already
            # reported to the worker and the queue.
            pass


__all__ = ["AccountError", "CONNECTED", "PLATFORM", "REAUTH_REQUIRED", "YouTubeAccounts"]
