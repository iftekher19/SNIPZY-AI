"""YouTube Data API v3 as a publishing provider.

One more ``PlatformAdapter``: the worker still resolves the staged clip, still
commits the dispatch marker before the call, still records the outcome and
still leaves an ambiguous upload UNCERTAIN. What the adapter adds is the
resumable ``videos.insert`` protocol and the account credential.

Resumable semantics actually used here:

* the session is opened with the metadata; the returned session URI is the
  upload's identity and carries its own authorisation;
* each chunk answers ``308`` (with the last byte accepted) or ``200/201`` with
  the video resource. A chunk is retried *inside this attempt* after asking the
  session how far it got, which the protocol explicitly supports;
* a session is **never** resumed across attempts. A destination that failed
  after bytes were sent comes back UNCERTAIN, and the worker will not claim it
  again on its own; a fresh attempt would open a new session, so resuming an
  old one could produce two videos. That is why only in-attempt retries are
  implemented;
* a timeout or dropped connection during a chunk is ambiguous — YouTube may
  have completed the upload and lost only the answer — so it is reported as
  ``provider_outcome_unknown`` with ``not_sent=False``, the class the worker
  turns into UNCERTAIN.

Reconciliation: once a video id is known, ``videos.list`` can confirm it. With
no id there is no reliable way to ask YouTube "did this upload create a video?",
so the destination stays UNCERTAIN for a person. A ``404`` is not treated as
proof of absence (a removed video answers the same), so it also stays UNKNOWN.
"""
from __future__ import annotations

import os

from ..errors import (
    MEDIA_MISSING,
    PERMANENT,
    PROVIDER_AUTH,
    PROVIDER_NOT_CONFIGURED,
    PROVIDER_OUTCOME_UNKNOWN,
    PROVIDER_RATE_LIMITED,
    PROVIDER_REJECTED,
    PROVIDER_UNAVAILABLE,
    PublishError,
    safe_message,
)
from .base import (RECONCILE_PUBLISHED, RECONCILE_UNKNOWN, PublishRequest,
                   PublishResult)
from ..youtube.accounts import AccountError, YouTubeAccounts
from ..youtube.client import WATCH_URL, GoogleClient, chunk_size, file_size

PLATFORM = "youtube"
DEFAULT_CATEGORY_ID = "22"            # People & Blogs
PRIVACY_VALUES = ("private", "unlisted", "public")
DEFAULT_PRIVACY = "private"
TITLE_MAX = 100
DESCRIPTION_MAX = 5000
TAG_MAX = 30
_VIDEO_ID_CHARS = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")


def valid_video_id(value) -> bool:
    text = str(value or "").strip()
    return len(text) == 11 and all(char in _VIDEO_ID_CHARS for char in text)


def privacy_status(options) -> str:
    value = str((options or {}).get("privacy_status") or DEFAULT_PRIVACY).strip().lower()
    return value if value in PRIVACY_VALUES else DEFAULT_PRIVACY


def build_metadata(request: PublishRequest) -> dict:
    """The ``videos.insert`` body for one destination.

    Built from the target's own caption (the worker already chose it) and the
    per-destination options the API validated. Private by default: nothing is
    published publicly unless the user asked for it.
    """
    import social_platforms

    options = dict(request.options or {})
    title = social_platforms.youtube_title(request.title or request.filename or "Clip")
    if not title:
        title = "Clip"
    description = (request.description or title).strip()[:DESCRIPTION_MAX]
    category = str(options.get("category_id") or DEFAULT_CATEGORY_ID).strip() or DEFAULT_CATEGORY_ID
    tags = []
    for raw in (options.get("tags") or []):
        text = " ".join(str(raw or "").split())
        if text and text not in tags:
            tags.append(text[:100])
    snippet = {
        "title": title[:TITLE_MAX],
        "description": description,
        "categoryId": category,
    }
    if tags:
        snippet["tags"] = tags[:TAG_MAX]
    status = {
        "privacyStatus": privacy_status(options),
        "selfDeclaredMadeForKids": bool(options.get("made_for_kids")),
    }
    return {"snippet": snippet, "status": status}


class YouTubeAdapter:
    """Publishes one YouTube destination with the channel's own credentials."""

    name = "youtube"
    platforms = (PLATFORM,)

    def __init__(self, config, *, http_client_factory=None, accounts=None,
                 client=None):
        self.config = config
        self.client = client or GoogleClient(config, http_client_factory=http_client_factory)
        self.accounts = accounts or YouTubeAccounts(config, client=self.client)

    # --- PlatformAdapter ---------------------------------------------------
    def supports(self, platform: str) -> bool:
        return str(platform or "").strip().lower() == PLATFORM

    def publish(self, request: PublishRequest) -> PublishResult:
        size = file_size(request.video_path)
        if not size:
            return PublishResult.failure(
                error_class=MEDIA_MISSING,
                error_message="The staged clip is no longer on disk.",
                retryable=False, not_sent=True)
        if not request.account_id:
            return PublishResult.failure(
                error_class=PROVIDER_NOT_CONFIGURED,
                error_message="No YouTube channel is connected for this destination.",
                retryable=False, not_sent=True)
        try:
            access_token = self.accounts.access_token(request.account_id)
        except AccountError as exc:
            # Nothing has been uploaded yet: a credential problem is a clean,
            # retry-free failure, never an UNCERTAIN one.
            return PublishResult.failure(error_class=exc.error_class,
                                         error_message=exc.message,
                                         retryable=False, not_sent=True)

        body = build_metadata(request)
        started = self.client.start_upload(
            access_token, body=body, size=size,
            mime_type=_mime_type(request.filename or request.video_path))
        if not started.ok:
            return self._failure(started, default="YouTube refused the upload session.")

        session = str((started.data or {}).get("session") or "")
        if not session:
            return PublishResult.failure(
                error_class=PROVIDER_OUTCOME_UNKNOWN,
                error_message="YouTube did not return an upload session.")

        return self._upload(session, request, access_token=access_token, size=size)

    # --- resumable upload --------------------------------------------------
    def _upload(self, session: str, request: PublishRequest, *, access_token: str,
                size: int) -> PublishResult:
        size_chunk = chunk_size(self.config)
        attempts = max(0, int(getattr(self.config, "youtube_upload_resume_attempts", 3)))
        offset = 0
        retries = 0
        refreshed = False

        while offset < size:
            answer = self.client.upload_chunk(session, path=request.video_path,
                                             offset=offset, total=size,
                                             chunk_size=size_chunk)
            if answer.ok:
                video_id = str((answer.data or {}).get("video_id") or "")
                if video_id:
                    return PublishResult.success(
                        provider_request_id=video_id,
                        published_url=WATCH_URL.format(video_id=video_id))
                # 308: resume from the last byte the session actually holds.
                received = int((answer.data or {}).get("offset") or 0)
                if received <= offset:
                    # No progress reported: resending the same chunk is safe
                    # (Content-Range identifies it) but pointless forever.
                    retries += 1
                    if retries > attempts:
                        return PublishResult.failure(
                            error_class=PROVIDER_OUTCOME_UNKNOWN,
                            error_message="YouTube stopped accepting the upload.",
                            retryable=False)
                    continue
                offset = received
                retries = 0
                continue

            # A 401 means the access token aged out mid-upload; refreshing it and
            # resuming the same session is exactly what the protocol allows. The
            # refresh is forced: the cached token is the one that was refused.
            if answer.status == 401 and not refreshed:
                refreshed = True
                try:
                    access_token = self.accounts.access_token(request.account_id,
                                                              force_refresh=True)
                except AccountError as exc:
                    return PublishResult.failure(error_class=exc.error_class,
                                                 error_message=exc.message,
                                                 retryable=False,
                                                 not_sent=True)
                if not access_token:
                    return PublishResult.failure(
                        error_class=PROVIDER_AUTH,
                        error_message="The YouTube access token could not be refreshed.",
                        retryable=False, not_sent=True)
                continue

            if answer.status == 401:
                # Refused even after a fresh token: a credential problem, and
                # no video can exist yet (the session is still open).
                return PublishResult.failure(
                    error_class=PROVIDER_AUTH,
                    error_message=safe_message(answer.message
                                               or "YouTube refused the access token."),
                    retryable=False, not_sent=True)

            if answer.retryable and retries < attempts:
                # Never assume a timeout meant "nothing happened": ask the
                # session how many bytes it actually holds. That answer is the
                # protocol's own resume point, and only it authorises going on.
                retries += 1
                progress = self.client.upload_progress(session, total=size)
                if progress.ok and progress.status == 308:
                    received = int((progress.data or {}).get("offset") or 0)
                    if received > offset:
                        offset = received
                        retries = 0
                    continue
                if progress.ok:                   # the upload completed unasked
                    video_id = str((progress.data or {}).get("video_id") or "")
                    if video_id:
                        return PublishResult.success(
                            provider_request_id=video_id,
                            published_url=WATCH_URL.format(video_id=video_id))
                    return PublishResult.failure(
                        error_class=PROVIDER_OUTCOME_UNKNOWN,
                        error_message="YouTube could not say how much of the clip it holds.")
                if progress.not_sent:
                    # The query itself never reached Google; resending the same
                    # Content-Range is idempotent, so the attempt continues.
                    continue
                return PublishResult.failure(
                    error_class=PROVIDER_OUTCOME_UNKNOWN,
                    error_message=safe_message(
                        answer.message or "The upload stopped before YouTube confirmed it."),
                    retryable=False)

            if answer.error_class in (PROVIDER_OUTCOME_UNKNOWN, PROVIDER_RATE_LIMITED) \
                    or not answer.not_sent:
                # Sent but not answered (or sent and refused mid-file): the
                # video may exist. Never claim a failure the provider did not
                # state; the worker records UNCERTAIN and a person decides.
                return PublishResult.failure(
                    error_class=PROVIDER_OUTCOME_UNKNOWN,
                    error_message=safe_message(
                        answer.message or "The upload stopped before YouTube confirmed it."),
                    retryable=False)
            return self._failure(answer, default="YouTube rejected the upload.")

        # Every byte was sent and no video resource came back: the answer was
        # lost, not the upload. Ambiguous by definition.
        return PublishResult.failure(
            error_class=PROVIDER_OUTCOME_UNKNOWN,
            error_message="YouTube has the whole clip but never confirmed a video id.")

    @staticmethod
    def _failure(answer, *, default: str) -> PublishResult:
        error_class = answer.error_class or PROVIDER_UNAVAILABLE
        if error_class == PERMANENT:
            error_class = PROVIDER_REJECTED
        retryable = bool(answer.retryable) and error_class != PROVIDER_AUTH
        return PublishResult.failure(error_class=error_class,
                                     error_message=answer.message or default,
                                     retryable=retryable,
                                     not_sent=bool(answer.not_sent))

    # --- reconciliation ----------------------------------------------------
    def reconcile(self, target: dict):
        """Confirm a known video id, or stay UNKNOWN.

        Only ``videos.list`` on an id recorded from a real answer is evidence.
        With no id, matching "a video uploaded around then with this title"
        would be a guess, and a wrong "not published" publishes the clip twice.
        """
        video_id = str((target or {}).get("provider_request_id") or "").strip()
        account_id = str((target or {}).get("platform_account_id") or "").strip()
        if not valid_video_id(video_id) or not account_id:
            return RECONCILE_UNKNOWN, None, None
        try:
            access_token = self.accounts.access_token(account_id)
        except PublishError:
            return RECONCILE_UNKNOWN, None, None
        answer = self.client.video(access_token, video_id)
        if not answer.ok:
            # 404 can also mean "removed by YouTube", which must not authorise
            # another upload.
            return RECONCILE_UNKNOWN, None, None
        video = (answer.data or {}).get("video")
        if not isinstance(video, dict) or not video.get("id"):
            return RECONCILE_UNKNOWN, None, None
        return (RECONCILE_PUBLISHED,
                WATCH_URL.format(video_id=video_id), video_id)


def _mime_type(filename: str) -> str:
    name = os.path.basename(str(filename or "")).lower()
    if name.endswith(".mov"):
        return "video/quicktime"
    if name.endswith(".webm"):
        return "video/webm"
    return "video/mp4"


__all__ = ["DEFAULT_PRIVACY", "PLATFORM", "PRIVACY_VALUES", "YouTubeAdapter",
           "build_metadata", "privacy_status", "valid_video_id"]
