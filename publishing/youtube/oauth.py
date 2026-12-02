"""The authorization URL, the state record and the frontend return URL.

Only the pieces that are pure string/protocol rules live here; the flow itself
(consume state, exchange, read the channel, store tokens) is
:class:`publishing.youtube.accounts.YouTubeAccounts`, because it needs the store
and the cipher.

Deliberate protocol choices:

* ``access_type=offline`` and ``prompt=consent``: the publisher refreshes the
  access token in the background, which needs a refresh token, and Google only
  returns one on a consent screen. Without ``prompt=consent`` a second
  connection attempt for the same account comes back with an access token
  only, which cannot publish anything after an hour; * two scopes, ``youtube.upload`` and ``youtube.readonly``. The first is what
  publishing needs; the second is what makes ``channels.list(mine=true)``
  answer at all — with an upload-only token Google returns an empty ``items``
  list, which looks exactly like an account without a channel. Nothing reads
  the channel's videos, comments or analytics; no broader scope is requested;
* ``state`` is a random 256-bit value persisted with an expiry and deleted on
  first use. The callback's account owner comes from that row, never from the
  request, which is what lets the callback work as a plain browser redirect
  (no bearer token is sent on a top-level navigation).
"""
from __future__ import annotations

import secrets
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .client import GOOGLE_AUTH_URL, YOUTUBE_SCOPES

DEFAULT_RETURN_URL = "http://localhost:5175/#app?tab=connected-accounts"
STATE_TTL_SECONDS = 600


def new_state() -> str:
    """A cryptographically random, single-use OAuth state."""
    return secrets.token_urlsafe(32)


def state_ttl(config) -> int:
    try:
        return max(60, int(getattr(config, "youtube_oauth_state_ttl_seconds",
                                   STATE_TTL_SECONDS)))
    except (TypeError, ValueError):
        return STATE_TTL_SECONDS


def authorize_url(config, *, state: str, redirect_uri: str | None = None) -> str:
    """Google's consent URL for the upload and read scopes, with offline access.

    ``include_granted_scopes=true`` makes this an incremental authorization: an
    already-connected channel that only has ``youtube.upload`` is asked for the
    missing read scope instead of starting over. ``prompt=consent`` is kept so
    the user sees the updated permissions and a refresh token is issued again.
    """
    params = {
        "client_id": config.youtube_client_id,
        "redirect_uri": redirect_uri or config.youtube_redirect_uri,
        "response_type": "code",
        "scope": " ".join(YOUTUBE_SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": state,
    }
    return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"


def return_url(config, outcome: str, reason: str = "") -> str:
    """Where the browser lands after the callback, carrying the result.

    ``YOUTUBE_CONNECT_RETURN_URL`` is a dashboard URL such as
    ``http://localhost:5175/#app?tab=connected-accounts``. The parameters go
    into the *hash* query (the app reads ``#app?tab=…``) so the API never has to
    know how the dashboard routes; an existing query or fragment is merged, not
    replaced.
    """
    base = (getattr(config, "youtube_connect_return_url", "") or "").strip() \
        or DEFAULT_RETURN_URL
    parts = urlsplit(base)
    fragment = parts.fragment or "app"
    path, _, query = fragment.partition("?")
    params = dict(parse_qsl(query, keep_blank_values=True))
    params["youtube"] = outcome
    if reason:
        params["reason"] = reason
    else:
        params.pop("reason", None)
    merged = f"{path}?{urlencode(params)}"
    return urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, merged))


def callback_path() -> str:
    return "/api/publishing/accounts/youtube/callback"


__all__ = ["DEFAULT_RETURN_URL", "STATE_TTL_SECONDS", "authorize_url", "callback_path",
           "new_state", "return_url", "state_ttl"]
