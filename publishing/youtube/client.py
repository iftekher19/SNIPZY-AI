"""Thin YouTube Data API v3 / Google OAuth transport.

Everything that speaks HTTP to Google lives here so the adapter holds only
upload policy and the OAuth flow holds only protocol rules. Three properties
matter more than completeness:

* **no credential in a message.** Responses are classified into the existing
  ``publishing.errors`` vocabulary and only a short, token-stripped sentence is
  kept. The raw body never leaves this module and is never logged;
* **the resumable protocol, not a guess.** A chunk upload answers ``308`` with a
  ``Range`` header while the file is incomplete, ``200/201`` with the video
  resource when it is done. Those are the only two outcomes read as progress;
* **exact request shapes.** The session start sends the metadata with
  ``uploadType=resumable`` and the upload ``Location`` is then used *without* an
  Authorization header (the session URI authorises itself).
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field

from ..errors import (
    MEDIA_MISSING, PERMANENT, PROVIDER_AUTH, PROVIDER_NOT_CONFIGURED,
    PROVIDER_OUTCOME_UNKNOWN, PROVIDER_RATE_LIMITED, PROVIDER_REJECTED,
    PROVIDER_TIMEOUT, PROVIDER_UNAVAILABLE, NETWORK_ERROR, classify_exception,
    classify_status, safe_message,
)

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_REVOKE_URL = "https://oauth2.googleapis.com/revoke"
YOUTUBE_API = "https://www.googleapis.com/youtube/v3"
YOUTUBE_UPLOAD_API = "https://www.googleapis.com/upload/youtube/v3"
CHANNELS_PATH = "/channels"
VIDEOS_PATH = "/videos"
UPLOAD_PATH = "/videos"
YOUTUBE_UPLOAD_SCOPE = "https://www.googleapis.com/auth/youtube.upload"
# ``channels.list(mine=true)`` answers 200 with an empty ``items`` array when the
# token carries no read scope: Google documents that call as needing this scope,
# and a connection that requests upload only has no way to ask "which channel is
# this?". Both are requested together so the connect flow can name the channel.
YOUTUBE_READONLY_SCOPE = "https://www.googleapis.com/auth/youtube.readonly"
YOUTUBE_SCOPES = (YOUTUBE_UPLOAD_SCOPE, YOUTUBE_READONLY_SCOPE)
WATCH_URL = "https://www.youtube.com/watch?v={video_id}"
# A resumable chunk must be a multiple of 256 KiB (the last one may be smaller).
CHUNK_ALIGN = 256 * 1024
_MIN_CHUNK = CHUNK_ALIGN
_MAX_CHUNK = 32 * 1024 * 1024
# Transport failures that prove no byte of the request reached the server.
_NOT_SENT_EXCEPTIONS = ("ConnectError", "ConnectTimeout")


@dataclass(frozen=True)
class ApiAnswer:
    """One provider exchange, already classified.

    ``data`` is the parsed body (or ``{}``). It stays inside the adapter: the
    publishing store keeps only an id, a URL and a sentence.
    """

    ok: bool
    status: int = 0
    data: dict = field(default_factory=dict)
    error_class: str = ""
    message: str = ""
    retryable: bool = False
    # Proof that nothing was sent (a refused connection). An ambiguous failure
    # is *not* not_sent, whatever the error class says.
    not_sent: bool = False
    # The provider's own short error code (``invalid_grant``, ``quotaExceeded``).
    code: str = ""
    # A stable outcome for callers that must show different copy per failure
    # (``no_channel`` vs ``insufficient_permissions``). Empty when success.
    reason: str = ""

    @classmethod
    def success(cls, data=None, status: int = 200) -> "ApiAnswer":
        return cls(ok=True, status=status, data=dict(data or {}))


def _json(response):
    try:
        payload = response.json()
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def _provider_detail(payload: dict) -> tuple:
    """``(code, message)`` from a Google error body, token-stripped."""
    error = payload.get("error")
    if isinstance(error, dict):
        code = ""
        errors = error.get("errors")
        if isinstance(errors, list) and errors and isinstance(errors[0], dict):
            code = str(errors[0].get("reason") or "")
        code = code or str(error.get("status") or "")
        message = str(error.get("message") or "")
        if not message and code:
            message = f"YouTube/Google error {code}"
        return code, safe_message(message)
    code = str(payload.get("error") or "")
    message = payload.get("error_description") or code
    return code, safe_message(str(message))


def _auth_codes(code: str) -> bool:
    # Both sides are lowered: the tuple used to hold mixed-case Google reasons
    # while the input was lowercased, so ``insufficientPermissions`` never
    # matched and a 403 scope error was classified as a plain rejection.
    return str(code or "").strip().lower() in {
        "invalid_grant", "unauthorized", "unauthenticated", "autherror",
        "insufficientpermissions", "forbidden", "permission_denied",
    }


# Google's reason codes, grouped by the outcome the dashboard has copy for.
_PERMISSION_CODES = {"insufficientpermissions", "permission_denied", "forbidden",
                    "insufficient_scope", "insufficientscope"}
_DISABLED_CODES = {"accessnotconfigured", "service_disabled", "servicedisabled",
                   "apinotactivated", "access_not_configured"}
_QUOTA_CODES = {"quotaexceeded", "dailylimitexceeded", "ratelimitexceeded",
                "userratelimitexceeded"}
_CREDENTIAL_CODES = {"autherror", "invalid_grant", "unauthorized", "expired_token"}

log = logging.getLogger(__name__)


def _channel_failure(status: int, code: str, error_class: str, message: str) -> tuple:
    """``(reason, error_class, message)`` for a failed channel lookup.

    The point of this function is that only a *successful* answer with no items
    may be reported as "no channel". Everything else keeps its own reason, so a
    disabled API, an exhausted quota, an unscoped token or a dead network never
    turn into the misleading "this account has no YouTube channel".
    """
    lowered = str(code or "").strip().lower()
    if lowered in _DISABLED_CODES:
        return ("api_disabled", PROVIDER_NOT_CONFIGURED,
                "The YouTube Data API v3 is not enabled for this Google Cloud "
                "project, so the channel cannot be read. Enable it in Google "
                "Cloud Console, then connect again.")
    if lowered in _QUOTA_CODES or error_class == PROVIDER_RATE_LIMITED:
        return ("quota_exceeded", PROVIDER_RATE_LIMITED,
                "The YouTube Data API quota for this project is exhausted; the "
                "channel could not be read. Try again after the quota resets.")
    if lowered in _PERMISSION_CODES or (status == 403 and error_class == PROVIDER_AUTH):
        return ("insufficient_permissions", PROVIDER_AUTH,
                "Google would not let this connection read the channel: the "
                "youtube.readonly permission is missing. Reconnect the channel "
                "and allow access to YouTube.")
    if lowered in _CREDENTIAL_CODES or status == 401 or error_class == PROVIDER_AUTH:
        return ("invalid_credentials", PROVIDER_AUTH,
                "Google rejected the access token while reading the channel. "
                "Reconnect the channel.")
    if error_class in (PROVIDER_TIMEOUT, NETWORK_ERROR):
        return ("network", error_class,
                "Could not reach Google to read the channel. Try again.")
    return ("provider_error", error_class or PROVIDER_UNAVAILABLE,
            message or f"Google answered HTTP {status} while reading the channel.")


class GoogleClient:
    """OAuth token calls, channel identity, resumable uploads, revocation."""

    def __init__(self, config, *, http_client_factory=None):
        self.config = config
        self._factory = http_client_factory or self._httpx_client

    # --- transport ---------------------------------------------------------
    @staticmethod
    def _httpx_client(timeout: float):
        import httpx
        return httpx.Client(
            timeout=httpx.Timeout(timeout, connect=15.0),
            transport=httpx.HTTPTransport(retries=0),
            follow_redirects=False,
        )

    def _timeout(self) -> float:
        return max(5.0, float(getattr(self.config, "provider_timeout_seconds", 120.0)))

    def _upload_timeout(self) -> float:
        return max(30.0, float(getattr(self.config, "youtube_upload_timeout_seconds", 600.0)))

    def _transport_failure(self, exc) -> ApiAnswer:
        error_class, message, retryable = classify_exception(exc)
        return ApiAnswer(ok=False, error_class=error_class, message=message,
                         retryable=retryable,
                         not_sent=type(exc).__name__ in _NOT_SENT_EXCEPTIONS)

    @staticmethod
    def _classify(response) -> tuple:
        """``(error_class, retryable, code, message)`` for a non-2xx answer."""
        status = int(getattr(response, "status_code", 0) or 0)
        payload = _json(response)
        code, detail = _provider_detail(payload)
        error_class, retryable = classify_status(status)
        if error_class == PROVIDER_AUTH and not _auth_codes(code):
            # A 401/403 with a non-credential reason (a permission on the
            # channel, an upload limit) is still not retryable, but the class
            # must not suggest "reconnect" when reconnecting cannot help.
            error_class = PROVIDER_AUTH if status == 401 else PROVIDER_REJECTED
        if code.lower() == "quotaexceeded":
            error_class, retryable = PROVIDER_RATE_LIMITED, True
        if code.lower() in ("uploadlimitexceeded",):
            error_class, retryable = PROVIDER_REJECTED, False
        return error_class, retryable and error_class != PERMANENT, code, (
            detail or f"Google answered HTTP {status}.")

    # --- OAuth -------------------------------------------------------------
    def token_exchange(self, *, code: str, redirect_uri: str) -> ApiAnswer:
        """Trade an authorization code for tokens (server-side only)."""
        if not (self.config.youtube_client_id and self.config.youtube_client_secret):
            return ApiAnswer(ok=False, error_class=PROVIDER_NOT_CONFIGURED,
                             message="YouTube OAuth is not configured on this deployment.",
                             not_sent=True)
        form = {
            "code": code,
            "client_id": self.config.youtube_client_id,
            "client_secret": self.config.youtube_client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        }
        return self._post_form(GOOGLE_TOKEN_URL, form)

    def token_refresh(self, refresh_token: str) -> ApiAnswer:
        form = {
            "refresh_token": refresh_token,
            "client_id": self.config.youtube_client_id,
            "client_secret": self.config.youtube_client_secret,
            "grant_type": "refresh_token",
        }
        return self._post_form(GOOGLE_TOKEN_URL, form)

    def _post_form(self, url: str, form: dict) -> ApiAnswer:
        try:
            with self._factory(self._timeout()) as client:
                response = client.post(url, data=form,
                                       headers={"Accept": "application/json"})
        except Exception as exc:
            return self._transport_failure(exc)
        status = int(getattr(response, "status_code", 0) or 0)
        payload = _json(response)
        if 200 <= status < 300:
            return ApiAnswer.success(payload, status)
        error_class, retryable, code, message = self._classify(response)
        if code == "invalid_grant":
            error_class, retryable = PROVIDER_AUTH, False
        return ApiAnswer(ok=False, status=status, error_class=error_class,
                         message=message, retryable=retryable, code=code,
                         not_sent=False)

    def channel_identity(self, access_token: str) -> ApiAnswer:
        """The authorized channel (``{"id", "title"}``) or a classified failure.

        ``GET {YOUTUBE_API}/channels?part=snippet,id&mine=true`` with the fresh
        access token. A 2xx with an empty ``items`` list is the only answer read
        as "this account has no channel"; every other outcome is classified.
        """
        url = f"{YOUTUBE_API}{CHANNELS_PATH}"
        try:
            with self._factory(self._timeout()) as client:
                response = client.get(
                    url, params={"part": "snippet,id", "mine": "true"},
                    headers={"Authorization": f"Bearer {access_token}",
                             "Accept": "application/json"})
        except Exception as exc:
            answer = self._transport_failure(exc)
            log.warning("YouTube channel lookup failed before an answer: %s",
                        answer.message)
            return ApiAnswer(ok=False, error_class=answer.error_class,
                             message=answer.message, retryable=answer.retryable,
                             not_sent=answer.not_sent, reason="network")
        status = int(getattr(response, "status_code", 0) or 0)
        payload = _json(response)
        if 200 <= status < 300:
            items = payload.get("items")
            item = items[0] if isinstance(items, list) and items else None
            if not isinstance(item, dict) or not item.get("id"):
                log.warning("YouTube channel lookup succeeded but returned no items")
                return ApiAnswer(ok=False, status=status, error_class=PROVIDER_REJECTED,
                                 code="no_channel", reason="no_channel",
                                 message="This Google account has no YouTube channel "
                                         "(channels.list returned no items).")
            snippet = item.get("snippet") if isinstance(item.get("snippet"), dict) else {}
            return ApiAnswer.success({"id": str(item["id"]),
                                      "title": str(snippet.get("title") or "")}, status)
        error_class, retryable, code, message = self._classify(response)
        reason, error_class, message = _channel_failure(status, code, error_class, message)
        # Sanitised: the short Google reason and its message, never a header or
        # a token (``_classify`` and ``_channel_failure`` both go through
        # ``safe_message``).
        log.warning("YouTube channel lookup failed: HTTP %s, code=%s, message=%s",
                    status, code or "-", message)
        return ApiAnswer(ok=False, status=status, error_class=error_class,
                         message=message, retryable=retryable, code=code,
                         reason=reason)

    def revoke(self, token: str) -> bool:
        """Best-effort revocation at Google. Never raises, never logs."""
        if not token:
            return False
        try:
            with self._factory(self._timeout()) as client:
                response = client.post(f"{GOOGLE_REVOKE_URL}?token={quote(token)}",
                                       headers={"Content-Length": "0"})
            return 200 <= int(getattr(response, "status_code", 0) or 0) < 300
        except Exception:
            return False

    # --- uploads -----------------------------------------------------------
    def start_upload(self, access_token: str, *, body: dict, size: int,
                     mime_type: str = "video/mp4") -> ApiAnswer:
        """Open a resumable session and return its ``Location`` URI."""
        url = f"{YOUTUBE_UPLOAD_API}{UPLOAD_PATH}"
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Length": str(int(size)),
            "X-Upload-Content-Type": mime_type,
            "Accept": "application/json",
        }
        try:
            with self._factory(self._upload_timeout()) as client:
                response = client.post(url, params={"uploadType": "resumable",
                                                    "part": "snippet,status"},
                                       json=body, headers=headers)
        except Exception as exc:
            return self._transport_failure(exc)
        status = int(getattr(response, "status_code", 0) or 0)
        if 200 <= status < 300:
            session = ""
            try:
                session = str(response.headers.get("Location")
                              or response.headers.get("location") or "")
            except Exception:
                session = ""
            if not session.startswith("https://"):
                return ApiAnswer(ok=False, status=status,
                                 error_class=PROVIDER_REJECTED,
                                 message="YouTube did not return a resumable upload session.")
            return ApiAnswer.success({"session": session}, status)
        # A session that was refused never uploaded anything: the provider
        # answered, so a retry cannot duplicate a video.
        error_class, retryable, code, message = self._classify(response)
        return ApiAnswer(ok=False, status=status, error_class=error_class,
                         message=message, retryable=retryable, code=code,
                         not_sent=True)

    @staticmethod
    def chunk_bytes(path: str, *, offset: int, chunk_size: int) -> bytes:
        with open(path, "rb") as handle:
            handle.seek(int(offset))
            return handle.read(int(chunk_size))

    def upload_chunk(self, session_uri: str, *, path: str, offset: int, total: int,
                     chunk_size: int) -> ApiAnswer:
        """PUT one chunk. 308 = more to send, 2xx = video created."""
        offset = max(0, int(offset))
        total = max(0, int(total))
        length = min(int(chunk_size), max(0, total - offset))
        if length <= 0:
            return ApiAnswer(ok=False, error_class=PROVIDER_OUTCOME_UNKNOWN,
                             message="The staged clip ended before its upload completed.")
        end = offset + length - 1
        chunk = self.chunk_bytes(path, offset=offset, chunk_size=length)
        headers = {
            "Content-Length": str(len(chunk)),
            "Content-Range": f"bytes {offset}-{end}/{total}",
            "Content-Type": "video/mp4",
        }
        try:
            with self._factory(self._upload_timeout()) as client:
                response = client.put(session_uri, content=chunk, headers=headers)
        except Exception as exc:
            return self._transport_failure(exc)
        return self._read_upload_response(response, offset=offset, length=len(chunk))

    def upload_progress(self, session_uri: str, *, total: int) -> ApiAnswer:
        """Ask a session how much it holds (``Content-Range: bytes */total``)."""
        headers = {"Content-Range": f"bytes */{int(total)}", "Content-Length": "0"}
        try:
            with self._factory(self._upload_timeout()) as client:
                response = client.put(session_uri, headers=headers, content=b"")
        except Exception as exc:
            return self._transport_failure(exc)
        return self._read_upload_response(response, offset=0, length=0)

    def _read_upload_response(self, response, *, offset: int, length: int) -> ApiAnswer:
        status = int(getattr(response, "status_code", 0) or 0)
        if status in (200, 201):
            payload = _json(response)
            video_id = str(payload.get("id") or "").strip()
            if not video_id:
                return ApiAnswer(ok=False, status=status,
                                 error_class=PROVIDER_OUTCOME_UNKNOWN,
                                 message="YouTube accepted the upload without returning a video id.")
            return ApiAnswer.success({"video_id": video_id}, status)
        if status == 308:
            # Resume-Incomplete: ``Range: bytes=0-<last accepted>``. Without the
            # header nothing of this chunk was stored, so the offset stays put.
            received = 0
            try:
                header = str(response.headers.get("Range")
                             or response.headers.get("range") or "")
            except Exception:
                header = ""
            if header.startswith("bytes=") and "-" in header:
                try:
                    received = int(header.split("=", 1)[1].split("-", 1)[1]) + 1
                except (TypeError, ValueError):
                    received = 0
            return ApiAnswer.success({"offset": received, "pending": True}, status)
        error_class, retryable, code, message = self._classify(response)
        ambiguous = error_class in (PROVIDER_TIMEOUT, NETWORK_ERROR)
        return ApiAnswer(ok=False, status=status, error_class=error_class,
                         message=message, retryable=retryable, code=code,
                         not_sent=not ambiguous)

    def video(self, access_token: str, video_id: str) -> ApiAnswer:
        url = f"{YOUTUBE_API}{VIDEOS_PATH}"
        try:
            with self._factory(self._timeout()) as client:
                response = client.get(
                    url, params={"part": "status,snippet", "id": video_id},
                    headers={"Authorization": f"Bearer {access_token}",
                             "Accept": "application/json"})
        except Exception as exc:
            return self._transport_failure(exc)
        status = int(getattr(response, "status_code", 0) or 0)
        payload = _json(response)
        if 200 <= status < 300:
            items = payload.get("items")
            item = items[0] if isinstance(items, list) and items else None
            return ApiAnswer.success({"video": item if isinstance(item, dict) else None}, status)
        error_class, retryable, code, message = self._classify(response)
        return ApiAnswer(ok=False, status=status, error_class=error_class,
                         message=message, retryable=retryable, code=code)


def quote(value: str) -> str:
    """URL-quote a token for the revocation query string."""
    from urllib.parse import quote as _quote
    return _quote(str(value), safe="")


def chunk_size(config) -> int:
    """The configured chunk, aligned to 256 KiB and bounded."""
    try:
        wanted = int(getattr(config, "youtube_upload_chunk_bytes", 8 * 1024 * 1024))
    except (TypeError, ValueError):
        wanted = 8 * 1024 * 1024
    wanted = max(_MIN_CHUNK, min(_MAX_CHUNK, wanted))
    return wanted // CHUNK_ALIGN * CHUNK_ALIGN


def file_size(path: str) -> int:
    """Size of the staged clip, or 0 when it is gone/unreadable."""
    try:
        if not path or not os.path.isfile(path):
            return 0
        return max(0, os.path.getsize(path))
    except OSError:
        return 0


__all__ = ["ApiAnswer", "CHUNK_ALIGN", "GOOGLE_AUTH_URL", "GOOGLE_TOKEN_URL",
           "GoogleClient", "MEDIA_MISSING", "WATCH_URL", "YOUTUBE_READONLY_SCOPE",
           "YOUTUBE_SCOPES", "YOUTUBE_UPLOAD_SCOPE", "chunk_size", "file_size"]
