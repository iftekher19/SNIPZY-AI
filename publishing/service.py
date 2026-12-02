"""Publishing rules shared by the API and the tests.

The router is a thin HTTP shell around this class: validation, defaulting the
caption from the clip's own metadata, resolving and staging the media, and the
idempotency replay all live here so a test can exercise them without a client.

Two things are never taken from the request body:

* the **owner**. It comes from the authenticated caller (``Caller.owner_id``),
  and every read and write is scoped to it — the self-host deployment has one
  owner (``""``), which is what makes "your job" and "my job" mean something
  once cloud accounts are in play;
* the **file**. The request names a job and a clip index; the bytes come from
  the job directory via ``publishing.media``, which validates the id, re-checks
  the approval and picks the marked/clean twin. There is no path parameter to
  trust.

Where the approval is checked, precisely: once, here, when the job is created —
the bytes are copied to staging only after the clip is APPROVED, and the staged
copy is what the worker uploads. A clip rejected *after* a job was created is
therefore still staged; rejecting it does not retract a post that may already
be live. The upload-time check that does happen is the durable staged file:
if it is gone the destination fails instead of uploading something else.

Idempotency boundary (see ``publishing.router`` for the long version): the key
dedupes *this API request* per owner. It says nothing about the provider, which
may legitimately hold the clip already; that is what TARGET_UNCERTAIN and the
adapter's ``reconcile`` are for.
"""
from __future__ import annotations

from dataclasses import dataclass

from . import config as publish_config
from . import errors
from .db import Conflict, NotFound, PublishStore
from .media import MediaResolver
from .models import (
    DESCRIPTION_MAX,
    IDEMPOTENCY_RE,
    MAX_SCHEDULE_AHEAD,
    MAX_TARGETS_PER_JOB,
    PROFILE_RE,
    TITLE_MAX,
    normalise_platforms,
    now_utc,
    parse_iso,
    to_iso,
    valid_job_id,
)


@dataclass(frozen=True)
class Caller:
    """Who is asking, as resolved from the request's own credentials.

    ``profile_locked`` is set in cloud mode: the Upload-Post profile then comes
    from the account and a body-supplied one is ignored, the same fail-closed
    rule ``app.resolve_post_profile`` follows.
    """

    owner_id: str = ""
    entitled: bool = True
    profile: str = ""
    profile_locked: bool = False


def _int(value):
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class PublishingService:
    """Create, read, retry and cancel publish jobs."""

    def __init__(self, store: PublishStore, resolver: MediaResolver,
                 config: publish_config.PublishConfig):
        self.store = store
        self.resolver = resolver
        self.config = config

    def ensure_ready(self) -> None:
        self.store.init_schema()
        self.resolver.ensure_staging_root()

    # --- create ------------------------------------------------------------
    def create(self, *, caller: Caller, job_id, clip_index, platforms,
               title=None, description=None, scheduled_at=None, timezone="UTC",
               profile=None, idempotency_key=None, captions=None,
               youtube_account_id=None, youtube_options=None):
        """Validate, stage and store one publish job. Returns ``(job, created)``.

        ``youtube_account_id`` selects the connected channel a YouTube
        destination publishes as. When it is given, that destination is executed
        by the direct YouTube adapter; when it is not, YouTube keeps publishing
        through the deployment's default adapter (Upload-Post).
        """
        self.ensure_ready()
        owner_id = caller.owner_id or ""

        if not valid_job_id(job_id):
            raise errors.ValidationError("job_id must be the UUID of a rendered project")

        chosen = self._platforms(platforms)
        index = _int(clip_index)
        if index is None or index < 0:
            raise errors.ValidationError("clip_index must be a non-negative integer")
        when = self._schedule(scheduled_at)
        key = self._idempotency_key(idempotency_key)
        account_profile = self._profile(caller, profile)

        # A replay must not stage a second copy, so this runs before the media
        # work (and before the account lookup: a replayed request answers with
        # the job it already made, whatever happened to that channel since).
        # Two racing replays are caught by the unique index in the store.
        if key:
            existing = self.store.find_by_idempotency(owner_id, key)
            if existing is not None:
                return existing, False

        account_id, options = self._youtube(owner_id, chosen, youtube_account_id,
                                            youtube_options)

        # Resolve (approval + watermark, no copy), validate the caption, and
        # only then copy: a refused request must not leave a staged file.
        resolved = self.resolver.resolve(job_id, index, caller.entitled)
        render_index = resolved.render_index
        final_title = self._title(title, resolved.clip, render_index)
        final_description = self._description(description, resolved.clip, final_title)
        per_platform = self._captions(captions, chosen)
        staged = self.resolver.stage(resolved)

        job, created = self.store.create_job(
            owner_id=owner_id,
            job_id=job_id,
            clip_index=index,
            render_index=render_index,
            title=final_title,
            description=final_description,
            platforms=chosen,
            profile=account_profile,
            scheduled_at=when,
            timezone=(timezone or "UTC"),
            max_attempts=self.config.max_attempts,
            staging=staged.as_store_fields(),
            idempotency_key=key,
            captions=per_platform,
            youtube_account_id=account_id,
            platform_options=options,
        )
        return job, created

    # --- reads and transitions --------------------------------------------
    def get(self, publish_job_id: str, caller: Caller) -> dict:
        self.ensure_ready()
        job = self.store.get_job(publish_job_id, caller.owner_id or "")
        if job is None:
            raise NotFound("Publish job not found")
        return job

    def list(self, caller: Caller, *, limit=50, offset=0, status=None):
        from .models import JOB_STATUSES
        self.ensure_ready()
        if status and str(status).upper() not in JOB_STATUSES:
            raise errors.ValidationError(f"Unknown status: {status}")
        jobs, total = self.store.list_jobs(caller.owner_id or "", limit=limit,
                                          offset=offset, status=status)
        return {"jobs": jobs, "total": total,
                "limit": max(1, min(int(limit or 50), 200)),
                "offset": max(0, int(offset or 0))}

    def retry(self, publish_job_id: str, caller: Caller) -> dict:
        self.ensure_ready()
        return self.store.retry_job(publish_job_id, caller.owner_id or "")

    def cancel(self, publish_job_id: str, caller: Caller) -> dict:
        self.ensure_ready()
        return self.store.cancel_job(publish_job_id, caller.owner_id or "")

    # --- validation --------------------------------------------------------
    @staticmethod
    def _platforms(platforms):
        import social_platforms
        requested = list(platforms or [])
        if not requested:
            raise errors.ValidationError(
                "Choose at least one platform: " + ", ".join(social_platforms.PLATFORMS))
        bad = social_platforms.unknown(requested)
        if bad:
            raise errors.ValidationError(
                f"Unsupported platform: {', '.join(map(str, bad))}. Choose from "
                + ", ".join(social_platforms.PLATFORMS))
        chosen = normalise_platforms(requested)
        if not chosen:
            raise errors.ValidationError("Choose at least one supported platform")
        if len(chosen) > MAX_TARGETS_PER_JOB:
            raise errors.ValidationError(f"At most {MAX_TARGETS_PER_JOB} platforms per job")
        return chosen

    @staticmethod
    def _schedule(scheduled_at):
        if scheduled_at in (None, ""):
            return None
        when = parse_iso(scheduled_at)
        if when is None:
            raise errors.ValidationError(
                "scheduled_at must be an ISO-8601 timestamp, e.g. 2026-12-01T18:00:00Z")
        delta = when - now_utc()
        # A minute of slack: the browser and the container clocks disagree, and
        # "schedule for now" is a normal request.
        if delta.total_seconds() < -60:
            raise errors.ValidationError("scheduled_at is in the past")
        if delta > MAX_SCHEDULE_AHEAD:
            raise errors.ValidationError("scheduled_at is more than a year away")
        return to_iso(when)

    @staticmethod
    def _idempotency_key(value):
        if value in (None, ""):
            return None
        text = str(value).strip()
        if not IDEMPOTENCY_RE.match(text):
            raise errors.ValidationError(
                "idempotency_key must be 8-128 characters of letters, digits and _.:-")
        return text

    @staticmethod
    def _profile(caller: Caller, requested) -> str:
        if caller.profile_locked:
            # Cloud: the account's own profile or nothing. Never the body's.
            return caller.profile or ""
        profile = (requested or "").strip() or caller.profile or ""
        if not profile:
            return ""
        if not PROFILE_RE.match(profile):
            raise errors.ValidationError(
                "profile must be 1-64 characters of letters, digits, dot, dash or underscore")
        return profile

    def _youtube(self, owner_id, platforms, account_id, options):
        """``(account_id, {platform: options})`` for a validated request.

        Rules, all refused rather than guessed:

        * an account id is only meaningful when YouTube is one of the selected
          platforms, and must be a channel of *this* owner that is currently
          connected — a job is never redirected to another account;
        * the options object is only accepted when YouTube is selected, and the
          privacy/limits are clamped to what the YouTube API accepts.
        """
        account_id = str(account_id or "").strip()
        options = options or None
        if account_id and "youtube" not in platforms:
            raise errors.ValidationError(
                "youtube_account_id was given, but youtube is not one of the selected platforms")
        if options and "youtube" not in platforms:
            raise errors.ValidationError(
                "youtube options were given, but youtube is not one of the selected platforms")
        if not account_id and not options:
            return None, None

        cleaned = {}
        if account_id:
            from .youtube.accounts import CONNECTED
            account = self.store.get_youtube_account(account_id, owner_id or "")
            if account is None:
                raise errors.ValidationError("That connected YouTube channel was not found")
            if str(account.get("status") or "") != CONNECTED:
                raise errors.ValidationError(
                    "That YouTube channel needs to be reconnected before it can publish")
        if options:
            cleaned["youtube"] = self._youtube_options(options)
        return account_id or None, cleaned or None

    @staticmethod
    def _youtube_options(options) -> dict:
        """The YouTube destination options, bounded to the API's own limits."""
        if not isinstance(options, dict):
            try:
                options = options.model_dump()
            except AttributeError:
                raise errors.ValidationError("youtube options must be an object")
        privacy = str(options.get("privacy_status") or "private").strip().lower()
        if privacy not in ("private", "unlisted", "public"):
            raise errors.ValidationError(
                "youtube.privacy_status must be private, unlisted or public")
        category = str(options.get("category_id") or "").strip()
        if category and (not category.isdigit() or len(category) > 3):
            raise errors.ValidationError("youtube.category_id must be a YouTube category id")
        raw_tags = options.get("tags") or []
        if not isinstance(raw_tags, (list, tuple)):
            raise errors.ValidationError("youtube.tags must be a list of strings")
        tags = []
        for value in raw_tags:
            text = " ".join(str(value or "").split())
            if text and text not in tags:
                tags.append(text[:100])
        if len(tags) > 30:
            raise errors.ValidationError("youtube.tags must contain at most 30 tags")
        if sum(len(tag) for tag in tags) > 500:
            raise errors.ValidationError("youtube.tags must be at most 500 characters in total")
        return {
            "privacy_status": privacy,
            "category_id": category or "22",
            "tags": tags,
            "made_for_kids": bool(options.get("made_for_kids")),
        }

    @staticmethod
    def _captions(captions, platforms) -> dict:
        """Validated per-destination captions. Missing means "use the job's".

        The request names platforms that were already normalised, so a caption
        for a destination that is not being published to is a client bug worth
        refusing rather than silently dropping.
        """
        if not captions:
            return {}
        if not isinstance(captions, dict):
            raise errors.ValidationError("captions must be an object keyed by platform")
        cleaned = {}
        for platform, value in captions.items():
            key = str(platform or "").strip().lower()
            if key not in platforms:
                raise errors.ValidationError(
                    f"captions names {key}, which is not one of the selected platforms")
            if not isinstance(value, dict):
                raise errors.ValidationError(f"captions.{key} must be an object")
            title = str(value.get("title") or "").strip()
            description = str(value.get("description") or "").strip()
            if len(title) > TITLE_MAX:
                raise errors.ValidationError(
                    f"captions.{key}.title must be at most {TITLE_MAX} characters")
            if len(description) > DESCRIPTION_MAX:
                raise errors.ValidationError(
                    f"captions.{key}.description must be at most {DESCRIPTION_MAX} characters")
            if title or description:
                cleaned[key] = {"title": title, "description": description}
        return cleaned

    @staticmethod
    def _title(title, clip, render_index) -> str:
        text = str(title or "").strip() or str(
            clip.get("title") or clip.get("video_title_for_youtube_short")
            or clip.get("video_title") or "").strip()
        if not text:
            text = f"Clip {int(render_index) + 1}"
        if len(text) > TITLE_MAX:
            raise errors.ValidationError(f"title must be at most {TITLE_MAX} characters")
        return text

    @staticmethod
    def _description(description, clip, title) -> str:
        text = str(description or "").strip() or str(
            clip.get("description") or clip.get("video_description_for_instagram")
            or clip.get("video_description_for_tiktok")
            or clip.get("video_description_for_youtube") or "").strip()
        if not text:
            text = title
        if len(text) > DESCRIPTION_MAX:
            raise errors.ValidationError(
                f"description must be at most {DESCRIPTION_MAX} characters")
        return text


__all__ = ["Caller", "PublishingService", "Conflict", "NotFound"]
