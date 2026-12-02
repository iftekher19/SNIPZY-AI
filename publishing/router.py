"""``/api/publishing`` — durable publishing jobs over the render pipeline.

Included by ``app.py`` next to the existing routers (three lines there, no
change to any handler). Everything it needs is built lazily on first use, so
importing the app costs nothing and a database problem surfaces on these routes
instead of at boot.

The existing ``POST /api/social/post`` is untouched: it posts immediately through
the in-memory job record and stays the interactive path. These routes create a
recorded job that survives a restart, retries per destination, and is executed by
``publishing.worker`` in its own process.

Two different idempotency guarantees meet here, and they are not the same one:

* **this API** dedupes a replayed *request*. ``Idempotency-Key`` (header or
  body) plus the caller's owner id identifies one job; replaying it returns that
  job (HTTP 200, ``created: false``) and writes nothing. It is scoped per owner
  and per key only, so reusing a key for a different clip returns the first job
  rather than creating a second one — deliberate, and the reason to generate a
  fresh key per intent;
* **the provider** has no idempotency key here, so it cannot dedupe an *upload*.
  Two genuinely different requests (or an explicit retry of an UNCERTAIN
  destination) reach it twice and may create two posts. The publishing layer's
  job is to never send the same target twice on its own: a claim is exclusive,
  a possibly-delivered upload is marked UNCERTAIN and never auto-retried.
"""
from __future__ import annotations

import asyncio
import os
import threading
from typing import Dict, List, Optional

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from . import config as publish_config
from .db import Conflict, NotFound, PublishStore
from .errors import (
    MEDIA_MISSING,
    MediaUnavailable,
    NotApprovable,
    ValidationError,
)
from .media import MediaResolver
from .models import JOB_ID_RE
from .service import Caller, PublishingService
from .youtube.accounts import AccountError

router = APIRouter(prefix="/api/publishing", tags=["publishing"])

_RUNTIME_LOCK = threading.Lock()
_RUNTIME = {"service": None}


def _billing_enabled() -> bool:
    return os.environ.get("BILLING_ENABLED", "").lower() in ("1", "true", "yes")


def _output_dir() -> str:
    return os.path.abspath(os.environ.get("OUTPUT_DIR", "output"))


def service() -> PublishingService:
    """The one service instance this process uses (schema created on first call)."""
    if _RUNTIME["service"] is None:
        with _RUNTIME_LOCK:
            if _RUNTIME["service"] is None:
                config = publish_config.load()
                store = PublishStore(config.database_url,
                                     busy_timeout=config.busy_timeout_seconds)
                resolver = MediaResolver(_output_dir(), config.staging_dir)
                built = PublishingService(store, resolver, config)
                built.ensure_ready()
                _RUNTIME["service"] = built
    return _RUNTIME["service"]


async def caller_from_request(request: Request) -> Caller:
    """Who is calling, from credentials only.

    Self-host (``BILLING_ENABLED`` unset) is a single-tenant deployment behind
    ``app_lock``: one owner (``""``), and no watermark, exactly like
    ``/api/social/post``.
    """
    if not _billing_enabled():
        return Caller(owner_id="", entitled=True)
    from cloud.auth import get_current_user_required
    user = await get_current_user_required(request)
    plan = getattr(user, "plan", None)
    entitled = plan != "free" or bool(getattr(user, "entitled", False))
    return Caller(owner_id=str(user.id), entitled=entitled,
                  profile=getattr(user, "upload_post_profile", "") or "",
                  profile_locked=True)


class PlatformCaption(BaseModel):
    """One destination's own caption. Omitted fields fall back to the job's."""

    title: Optional[str] = None
    description: Optional[str] = None


class YouTubeTargetOptions(BaseModel):
    """Options for the YouTube destination of one job.

    Defaults are the safe ones: private, not made for kids, category 22. A user
    who wants a public Short has to say so.
    """

    privacy_status: Optional[str] = None
    category_id: Optional[str] = None
    tags: Optional[List[str]] = None
    made_for_kids: Optional[bool] = None


class PublishJobCreate(BaseModel):
    job_id: str
    clip_index: int
    platforms: List[str] = Field(min_length=1, max_length=7)
    title: Optional[str] = None
    description: Optional[str] = None
    # A channel connected through Google OAuth. When present (and youtube is
    # selected) that destination is uploaded by the direct YouTube adapter;
    # without it YouTube keeps publishing through Upload-Post.
    youtube_account_id: Optional[str] = None
    youtube: Optional[YouTubeTargetOptions] = None
    # {"tiktok": {"title": "…", "description": "…"}} — only for the platforms
    # being published to; anything else is a 422 rather than a silent drop.
    captions: Optional[Dict[str, PlatformCaption]] = None
    scheduled_at: Optional[str] = None
    timezone: Optional[str] = "UTC"
    # Ignored in cloud mode (the account's own profile is used).
    profile: Optional[str] = None
    idempotency_key: Optional[str] = None


def _translate(exc: Exception) -> HTTPException:
    """A validation/media conflict as the status the dashboard already knows."""
    if isinstance(exc, NotApprovable):
        return HTTPException(status_code=409, detail=exc.message)
    if isinstance(exc, MediaUnavailable):
        status = 404 if exc.error_class == MEDIA_MISSING else 409
        return HTTPException(status_code=status, detail=exc.message)
    if isinstance(exc, ValidationError):
        return HTTPException(status_code=422, detail=exc.message)
    if isinstance(exc, AccountError):
        status = 503 if exc.error_class == "provider_not_configured" else 409
        return HTTPException(status_code=status, detail=exc.message)
    if isinstance(exc, NotFound):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, Conflict):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, ValueError):
        return HTTPException(status_code=400, detail=str(exc))
    raise exc


async def _run(func, **kwargs):
    """Run one store/service call off the event loop (sqlite3 is blocking)."""
    try:
        return await asyncio.to_thread(func, **kwargs)
    except HTTPException:
        raise
    except (NotApprovable, MediaUnavailable, ValidationError, NotFound,
            Conflict, AccountError, ValueError) as exc:
        raise _translate(exc) from exc


# --- capabilities ----------------------------------------------------------

def _recent_job_dirs(output_dir: str, limit: int) -> list:
    """Newest render-job directories of this deployment (dot entries skipped)."""
    try:
        entries = []
        for name in os.listdir(output_dir):
            if name.startswith(".") or not JOB_ID_RE.match(name):
                continue
            path = os.path.join(output_dir, name)
            if os.path.isdir(path):
                try:
                    entries.append((os.path.getmtime(path), name))
                except OSError:
                    continue
    except OSError:
        return []
    entries.sort(reverse=True)
    return [name for _, name in entries[:limit]]


@router.get("/platforms")
async def publishing_platforms():
    """The destinations the configured adapter can really publish to.

    Read from the adapter rather than from a list in the dashboard, so a
    deployment whose adapter changes never offers a destination that would
    only fail at upload time.
    """
    from .adapters import build_adapters
    try:
        adapters = build_adapters(publish_config.load())
    except Exception as exc:
        raise HTTPException(status_code=503,
                            detail="Publishing adapters are unavailable") from exc
    platforms = []
    for adapter in adapters:
        for platform in getattr(adapter, "platforms", ()) or ():
            name = str(platform).strip().lower()
            if name and name not in platforms:
                platforms.append(name)
    youtube = {"configured": False, "missing": [], "direct": False}
    try:
        from .youtube.accounts import YouTubeAccounts
        status = YouTubeAccounts(publish_config.load()).configuration()
        youtube = {"configured": bool(status.get("configured")),
                   "missing": list(status.get("missing") or []),
                   "direct": bool(status.get("configured"))}
    except Exception:
        pass          # a broken YouTube setting must not hide the other adapters
    return {"platforms": platforms,
            "adapters": [adapter.name for adapter in adapters],
            "youtube": youtube}


@router.get("/clips")
async def list_publishable_clips(request: Request, limit: int = 60):
    """Approved, rendered clips on this deployment — the composer's picker.

    Self-host only. In cloud mode the job directories are shared by every
    tenant, so the picker must come from the account library
    (``/api/projects`` + ``/api/clips/{job_id}``); answering ``supported:
    false`` there is honest, unlike an empty list that looks like "you have no
    approved clips".
    """
    if _billing_enabled():
        return {"clips": [], "supported": False}
    caller = await caller_from_request(request)
    resolver = service().resolver
    output_dir = resolver.output_dir
    wanted = max(1, min(int(limit or 60), 200))

    def collect():
        found = []
        for job_id in _recent_job_dirs(output_dir, 40):
            try:
                found.extend(resolver.list_approved(job_id, caller.entitled))
            except MediaUnavailable:
                continue          # swept, half-written, unreadable: not a clip
            except Exception:
                continue
            if len(found) >= wanted:
                break
        return found

    return {"clips": (await asyncio.to_thread(collect))[:wanted], "supported": True}


# --- routes ----------------------------------------------------------------

@router.post("/jobs", status_code=201)
async def create_publish_job(payload: PublishJobCreate, request: Request,
                             response: Response):
    """Record one publishing job with a target per platform.

    A replay of the same ``Idempotency-Key`` (header or body) answers 200 with
    the job that already exists and writes nothing.
    """
    caller = await caller_from_request(request)
    idempotency_key = payload.idempotency_key or request.headers.get("Idempotency-Key")
    svc = service()
    job, created = await _run(
        svc.create,
        caller=caller,
        job_id=payload.job_id,
        clip_index=payload.clip_index,
        platforms=payload.platforms,
        title=payload.title,
        description=payload.description,
        scheduled_at=payload.scheduled_at,
        timezone=payload.timezone or "UTC",
        profile=payload.profile,
        idempotency_key=idempotency_key,
        captions={name: value.model_dump()
                  for name, value in (payload.captions or {}).items()} or None,
        youtube_account_id=payload.youtube_account_id,
        youtube_options=payload.youtube.model_dump() if payload.youtube else None,
    )
    if not created:
        response.status_code = 200
    return {"job": job, "created": created}


@router.get("/jobs")
async def list_publish_jobs(request: Request, limit: int = 50, offset: int = 0,
                            status: Optional[str] = None):
    caller = await caller_from_request(request)
    return await _run(service().list, caller=caller, limit=limit, offset=offset,
                      status=status)


@router.get("/jobs/{publish_job_id}")
async def get_publish_job(publish_job_id: str, request: Request):
    caller = await caller_from_request(request)
    return {"job": await _run(service().get, publish_job_id=publish_job_id,
                              caller=caller)}


@router.post("/jobs/{publish_job_id}/retry")
async def retry_publish_job(publish_job_id: str, request: Request):
    """Restart the failed or cancelled destinations of a finished job."""
    caller = await caller_from_request(request)
    return {"job": await _run(service().retry, publish_job_id=publish_job_id,
                              caller=caller)}


@router.post("/jobs/{publish_job_id}/cancel")
async def cancel_publish_job(publish_job_id: str, request: Request):
    """Stop a job; a completed one is refused."""
    caller = await caller_from_request(request)
    return {"job": await _run(service().cancel, publish_job_id=publish_job_id,
                              caller=caller)}


# --- connected accounts -----------------------------------------------------
# No handler here ever returns a token, a token fragment or an authorization
# code: :meth:`publishing.youtube.accounts.YouTubeAccounts.list` is the only
# account shape that leaves the module.

def accounts_service():
    """A YouTube account service over the publishing database.

    Built per request: it opens no connection until it is used, and re-reading
    the environment each time means a rotated key or client id takes effect
    without a restart.
    """
    from .youtube.accounts import YouTubeAccounts
    return YouTubeAccounts(publish_config.load())


@router.get("/accounts")
async def list_connected_accounts(request: Request):
    """Connected accounts of this caller, plus what YouTube still needs."""
    caller = await caller_from_request(request)
    svc = accounts_service()
    try:
        accounts = await asyncio.to_thread(svc.list, caller.owner_id)
    except (NotApprovable, MediaUnavailable, ValidationError, NotFound,
            Conflict, AccountError, ValueError) as exc:
        raise _translate(exc) from exc
    return {"accounts": accounts, "providers": {"youtube": svc.configuration()}}


@router.post("/accounts/youtube/connect", status_code=201)
async def start_youtube_connection(request: Request):
    """Start the Google consent flow and answer its URL for a redirect."""
    caller = await caller_from_request(request)
    return await _run(accounts_service().start, owner_id=caller.owner_id)


@router.post("/accounts/{account_id}/reauthorize", status_code=201)
async def reauthorize_connected_account(account_id: str, request: Request):
    """A fresh consent for an existing channel (expired or revoked token)."""
    caller = await caller_from_request(request)
    return await _run(accounts_service().start, owner_id=caller.owner_id,
                      account_id=account_id)


@router.delete("/accounts/{account_id}")
async def disconnect_connected_account(account_id: str, request: Request):
    """Revoke at Google where possible, then delete the stored credentials."""
    caller = await caller_from_request(request)
    return await _run(accounts_service().disconnect, account_id=account_id,
                      owner_id=caller.owner_id)


@router.get("/accounts/youtube/callback")
async def youtube_oauth_callback(code: Optional[str] = None, state: Optional[str] = None,
                                 error: Optional[str] = None,
                                 error_description: Optional[str] = None):
    """Google's redirect target. Always answers with a redirect, never a body.

    Not authenticated on purpose: this is a top-level browser navigation, which
    carries no bearer token. The single-use, expiring ``state`` row names the
    owner the flow was started by, and it is consumed here whether the user
    consented or cancelled.
    """
    from .youtube.oauth import return_url

    config = publish_config.load()
    result = {"outcome": "error", "reason": "internal"}
    try:
        result = await asyncio.to_thread(
            accounts_service().complete, state=state, code=code, error=error,
            error_description=error_description)
    except Exception:
        # Never a stack trace in a redirect, and never the OAuth error text: it
        # can echo the request. The reason code is enough for the dashboard.
        result = {"outcome": "error", "reason": "internal"}
    outcome = str(result.get("outcome") or "error")
    reason = "" if outcome == "connected" else str(result.get("reason") or "error")
    return RedirectResponse(return_url(config, outcome, reason), status_code=303)


__all__ = ["router", "service", "accounts_service", "caller_from_request"]
