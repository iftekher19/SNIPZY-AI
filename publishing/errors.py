"""Safe error classification for a failed publish attempt.

Three outcomes, because they have three different lifetimes:

* ``retryable`` — the provider or the network was momentarily unavailable
  (timeout, connect error, 429, 5xx, or a 408). The target keeps its attempt
  budget and comes back after a backoff.
* ``permanent`` — the request itself is wrong (400/401/403/404/422), the media
  is gone, or no credential is configured. Retrying would only burn attempts.
* ``cancelled`` — the user or the shutdown asked for it; not a failure.

Anything stored in ``error_message`` goes through :func:`safe_message`: the
existing ``/api/social/post`` echoed ``f"Vendor API Error: {response.text}"``
straight back to the client, and a vendor body can carry request identifiers or
echoed authorization headers. Here the body never leaves this module except as
a short, token-stripped sentence.
"""
from __future__ import annotations

import re

RETRYABLE = "retryable"
PERMANENT = "permanent"
CANCELLED = "cancelled"

# Error classes are a closed vocabulary so the dashboard can render them and a
# later adapter keeps the same names.
MEDIA_MISSING = "media_missing"
MEDIA_UNAPPROVED = "media_unapproved"
# The request left this process but no answer came back: the provider may hold
# the clip. Deliberately not retryable on its own — see AMBIGUOUS below.
PROVIDER_OUTCOME_UNKNOWN = "provider_outcome_unknown"
PROVIDER_NOT_CONFIGURED = "provider_not_configured"
PROVIDER_REJECTED = "provider_rejected"          # a permanent 4xx
PROVIDER_AUTH = "provider_auth"                  # 401/403: a credential problem
PROVIDER_RATE_LIMITED = "provider_rate_limited"  # 429
PROVIDER_UNAVAILABLE = "provider_unavailable"    # 5xx
PROVIDER_TIMEOUT = "provider_timeout"
NETWORK_ERROR = "network_error"
LEASE_EXPIRED = "lease_expired"
CANCELLED_BY_USER = "cancelled"
INTERNAL_ERROR = "internal_error"

# Order matters. A credential *scheme* is followed by its value with a space
# (``Apikey abc``, ``Bearer eyJ…``) and must be consumed whole, or the value
# survives the redaction: the first version of this module turned
# "Authorization: Apikey secret-value" into "Authorization [redacted]" and left
# the key in the message.
_SECRET_PATTERNS = (
    re.compile(r"(?i)\b(?:apikey|api[_-]?key|bearer)\b\s*[:=]?\s*\S+"),
    re.compile(r"(?i)\b(?:authorization|token|secret|password|access[_-]?key|"
               r"client[_-]?secret)\b\s*[:=]\s*\S+"),
    re.compile(r"(?i)\bsk-[A-Za-z0-9_\-]{6,}"),
    re.compile(r"(?i)\bosk_[A-Za-z0-9_\-]{6,}"),
    re.compile(r"(?i)\b[A-Za-z0-9_\-]{32,}\b"),   # a bare long blob (a key/JWT part)
)
# Outcomes that mean "we do not know whether the platform accepted it". A
# timeout or a dropped connection can happen after the last byte of the body
# was written, in which case the post exists. Everything else here is answered
# by the provider itself (a 4xx/5xx/429 means no post was created), so it is
# safe to retry. This distinction is the difference between a retry and a
# duplicate public post, so it lives next to the classes it describes.
AMBIGUOUS_ERROR_CLASSES = frozenset({
    NETWORK_ERROR,
    PROVIDER_TIMEOUT,
    INTERNAL_ERROR,
    PROVIDER_OUTCOME_UNKNOWN,
})


def is_ambiguous(error_class) -> bool:
    """True when the outcome of an upload is unknown and must not be retried."""
    return str(error_class or "") in AMBIGUOUS_ERROR_CLASSES


_MESSAGE_MAX = 400


def safe_message(text, limit: int = _MESSAGE_MAX) -> str:
    """A short, single-line, token-free description of a failure."""
    if text is None:
        return ""
    if not isinstance(text, str):
        text = str(text)
    cleaned = " ".join(text.replace("\x00", " ").split())
    for pattern in _SECRET_PATTERNS:
        cleaned = pattern.sub("[redacted]", cleaned)
    if len(cleaned) > limit:
        cleaned = cleaned[:limit - 1].rstrip() + "…"
    return cleaned


class PublishError(Exception):
    """Base for a failure this subsystem raises deliberately."""

    error_class = INTERNAL_ERROR
    retryable = False

    def __init__(self, message: str = "", *, error_class=None, retryable=None):
        super().__init__(message or self.error_class)
        self.message = safe_message(message or self.error_class)
        if error_class is not None:
            self.error_class = error_class
        if retryable is not None:
            self.retryable = retryable


class MediaUnavailable(PublishError):
    """The approved clip is not (or no longer) on disk / approvable."""

    error_class = MEDIA_MISSING
    retryable = False


class NotApprovable(PublishError):
    error_class = MEDIA_UNAPPROVED
    retryable = False


class ValidationError(PublishError):
    """A request the API refuses before anything is stored (a 400/422)."""

    error_class = "validation_error"
    retryable = False


def classify_status(status: int) -> tuple:
    """``(error_class, retryable)`` for an HTTP status from a provider."""
    try:
        code = int(status)
    except (TypeError, ValueError):
        return INTERNAL_ERROR, True
    if code in (401, 403):
        return PROVIDER_AUTH, False
    if code == 429:
        return PROVIDER_RATE_LIMITED, True
    if code == 408:
        return PROVIDER_TIMEOUT, True
    if 500 <= code <= 599:
        return PROVIDER_UNAVAILABLE, True
    if 400 <= code <= 499:
        return PROVIDER_REJECTED, False
    return INTERNAL_ERROR, True


def classify_exception(exc) -> tuple:
    """``(error_class, message, retryable)`` for an exception from an adapter.

    Matched by type *name* rather than by ``isinstance`` so this module never
    imports httpx (the worker chooses the adapter; the API does not need it).
    """
    if isinstance(exc, PublishError):
        return exc.error_class, exc.message, exc.retryable
    name = type(exc).__name__
    if name in ("TimeoutException", "ReadTimeout", "ConnectTimeout", "WriteTimeout",
                "PoolTimeout", "Timeout", "TimeoutError"):
        return PROVIDER_TIMEOUT, safe_message(str(exc) or name), True
    if name in ("ConnectError", "ReadError", "WriteError", "RemoteProtocolError",
                "NetworkError", "ConnectionError", "ConnectionResetError",
                "ConnectionAbortedError", "OSError"):
        return NETWORK_ERROR, safe_message(f"{name}: {exc}"), True
    return INTERNAL_ERROR, safe_message(f"{name}: {exc}"), True
