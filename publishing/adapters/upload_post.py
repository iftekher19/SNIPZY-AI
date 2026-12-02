"""Upload-Post: the only posting integration the app already has.

Same endpoint and the same per-network form fields as ``/api/social/post``
(``social_platforms.upload_fields``), one platform per request so that each
destination has its own result — the existing endpoint sends one multipart body
to every chosen network and gets a single ``request_id`` back, which cannot
express "TikTok published, Instagram rejected the caption".

Differences from the existing endpoint, all deliberate:

* ``async_upload=false``: the worker wants the provider's answer in this call so
  it can record a published URL or a retryable failure. An async upload is
  accepted and then fails out of sight;
* the file is streamed from disk instead of being read whole into memory
  (``app._post_video_blocking`` loads the entire clip);
* the response body is never returned to a client or logged. Only a classified
  error class and a token-stripped sentence are kept.
"""
from __future__ import annotations

import os
from typing import Optional

from ..errors import (
    PERMANENT,
    PROVIDER_NOT_CONFIGURED,
    PROVIDER_REJECTED,
    safe_message,
    classify_exception,
    classify_status,
)
from .base import (RECONCILE_NOT_PUBLISHED, RECONCILE_PUBLISHED, RECONCILE_UNKNOWN,
                   PublishRequest, PublishResult)

UPLOAD_PATH = "/upload"
STATUS_PATH = "/uploadposts/status"
# Transport failures raised before a connection existed: nothing was written to
# the provider, so a retry cannot duplicate anything.
_NOT_SENT_EXCEPTIONS = ("ConnectError", "ConnectTimeout")
# Matches the existing endpoint's multipart field names.
VIDEO_FIELD = "video"


def _result_url(payload) -> Optional[str]:
    """The published URL, wherever this provider version puts it."""
    if not isinstance(payload, dict):
        return None
    for key in ("url", "post_url", "published_url", "permalink"):
        value = payload.get(key)
        if isinstance(value, str) and value.startswith("http"):
            return value[:500]
    for key in ("results", "platforms", "data"):
        nested = payload.get(key)
        items = nested if isinstance(nested, list) else [nested]
        for item in items:
            found = _result_url(item)
            if found:
                return found
    return None


class UploadPostAdapter:
    """Publishes one platform through ``api.upload-post.com``."""

    name = "upload_post"
    platforms = ("tiktok", "instagram", "youtube", "facebook", "linkedin",
                 "threads", "bluesky")

    def __init__(self, config, *, http_client_factory=None):
        self.config = config
        # Injectable so a test can feed responses without a network call.
        self._client_factory = http_client_factory or self._httpx_client

    # --- PlatformAdapter ---------------------------------------------------
    def supports(self, platform: str) -> bool:
        return str(platform or "").strip().lower() in self.platforms

    def publish(self, request: PublishRequest) -> PublishResult:
        api_key = (self.config.upload_post_api_key or "").strip()
        if not api_key:
            # A permanent, visible failure: retrying cannot conjure a key, and
            # uploading with an empty one would be a request to nobody.
            return PublishResult.failure(
                error_class=PROVIDER_NOT_CONFIGURED,
                error_message="No Upload-Post API key is configured for the publisher.",
                retryable=False, not_sent=True)
        if not request.profile:
            return PublishResult.failure(
                error_class=PROVIDER_NOT_CONFIGURED,
                error_message="No Upload-Post profile is configured for this job.",
                retryable=False, not_sent=True)
        if not os.path.isfile(request.video_path):
            from ..errors import MEDIA_MISSING
            return PublishResult.failure(
                error_class=MEDIA_MISSING,
                error_message="The staged clip is no longer on disk.",
                retryable=False, not_sent=True)

        import social_platforms

        platform = request.platform.lower()
        title = request.title or ""
        description = request.description or title
        data = {
            "user": request.profile,
            "title": title,
            "platform[]": platform,
            # Synchronous: see the module docstring.
            "async_upload": "false",
        }
        data.update(social_platforms.upload_fields(
            [platform], title=title, description=description, yt_title=title))
        if request.scheduled_at:
            # Only informative here: the worker already waited for the slot.
            data.setdefault("scheduled_date", request.scheduled_at)
            data.setdefault("timezone", request.timezone or "UTC")

        headers = {"Authorization": f"Apikey {api_key}"}
        url = f"{self.config.upload_post_base_url}{UPLOAD_PATH}"
        try:
            with open(request.video_path, "rb") as handle:
                files = {VIDEO_FIELD: (request.filename or "clip.mp4", handle, "video/mp4")}
                with self._client_factory(self.config.provider_timeout_seconds) as client:
                    response = client.post(url, headers=headers, data=data, files=files)
            status = int(getattr(response, "status_code", 0) or 0)
            payload = None
            try:
                payload = response.json()
            except Exception:
                payload = None
        except Exception as exc:          # network, TLS, a truncated read
            error_class, message, retryable = classify_exception(exc)
            # A refused connection or a connect timeout never delivered the
            # body. Anything else (a read timeout, a reset mid-body) may have
            # been fully received, so it stays "possibly sent" and the worker
            # will not retry it blindly.
            return PublishResult.failure(
                error_class=error_class, error_message=message, retryable=retryable,
                not_sent=type(exc).__name__ in _NOT_SENT_EXCEPTIONS)

        if status in (200, 201, 202):
            request_id = None
            if isinstance(payload, dict):
                raw = payload.get("request_id") or payload.get("id")
                if raw:
                    request_id = safe_message(str(raw), 120)
            return PublishResult.success(provider_request_id=request_id,
                                         published_url=_result_url(payload))

        error_class, retryable = classify_status(status)
        # Never the body: it can echo request details, and the existing
        # endpoint's habit of returning it is one of the audit's findings.
        detail = ""
        if isinstance(payload, dict):
            detail = payload.get("message") or payload.get("error") or ""
        if not detail:
            detail = f"Upload-Post answered HTTP {status} for {platform}."
        if error_class == PROVIDER_REJECTED:
            retryable = False
        return PublishResult.failure(error_class=error_class,
                                     error_message=safe_message(detail),
                                     retryable=retryable and error_class != PERMANENT)

    # --- reconciliation ----------------------------------------------------
    def reconcile(self, target: dict):
        """Ask Upload-Post what became of an upload whose answer we lost.

        Only answerable when the request id was recorded — that is, the crash
        happened after the response arrived but before the success transaction
        committed (``note_provider_response`` exists to shrink that window).
        Without an id there is nothing unambiguous to look the post up by:
        matching the profile's history on timestamp and caption would be a
        guess, and a guess that says "not published" publishes the clip twice.
        So: UNKNOWN, and a human decides.

        Returns ``(verdict, published_url, provider_request_id)``.
        """
        request_id = str((target or {}).get("provider_request_id") or "").strip()
        api_key = (self.config.upload_post_api_key or "").strip()
        if not request_id or not api_key:
            return RECONCILE_UNKNOWN, None, None
        platform = str((target or {}).get("platform") or "").strip().lower()
        url = f"{self.config.upload_post_base_url}{STATUS_PATH}"
        try:
            timeout = min(20.0, float(self.config.provider_timeout_seconds))
            with self._client_factory(timeout) as client:
                response = client.get(url, headers={"Authorization": f"Apikey {api_key}"},
                                      params={"request_id": request_id})
            if int(getattr(response, "status_code", 0) or 0) != 200:
                return RECONCILE_UNKNOWN, None, None
            payload = response.json()
        except Exception:
            # Never log the exception body: a provider error can echo headers.
            return RECONCILE_UNKNOWN, None, None
        if not isinstance(payload, dict):
            return RECONCILE_UNKNOWN, None, None

        results = [row for row in (payload.get("results") or []) if isinstance(row, dict)]
        mine = [row for row in results
                if str(row.get("platform") or "").strip().lower() == platform]
        rows = mine or results
        if rows and all(row.get("success") is True for row in rows):
            return (RECONCILE_PUBLISHED,
                    _result_url(payload) or _result_url({"results": rows}), request_id)
        if rows and all(row.get("success") is False for row in rows):
            return RECONCILE_NOT_PUBLISHED, None, request_id
        status = str(payload.get("status") or "").strip().lower()
        if status in ("success", "succeeded", "completed", "published"):
            return RECONCILE_PUBLISHED, _result_url(payload), request_id
        if status in ("failed", "error", "rejected"):
            return RECONCILE_NOT_PUBLISHED, None, request_id
        return RECONCILE_UNKNOWN, None, None

    # --- transport ---------------------------------------------------------
    @staticmethod
    def _httpx_client(timeout: float):
        import httpx
        return httpx.Client(
            timeout=httpx.Timeout(timeout, connect=10.0),
            transport=httpx.HTTPTransport(retries=1),
            follow_redirects=False,
        )
