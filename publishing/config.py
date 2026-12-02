"""Configuration for the publishing subsystem.

Read from the environment only, with defaults that are safe for the self-hosted
deployment (``BILLING_ENABLED`` unset). No credential has a default: an unset
``UPLOAD_POST_API_KEY`` makes the Upload-Post adapter answer
``provider_not_configured`` instead of uploading somewhere, and no value here is
ever logged.

The database and the staging directory default *inside* ``output/`` on purpose:

* ``output/`` is already the one volume both the API and the publisher
  container mount, so the two see the same files with no extra volume,
* the retention sweeper skips dot entries of ``output/``
  (``app._not_a_job_dir``), which is the same contract ``.source_cache``
  relies on,
* a job directory (``output/<uuid>/``) is never a valid database or staging
  path, so the publishing state cannot be confused with a render.
"""
from __future__ import annotations

import os
from dataclasses import dataclass

DEFAULT_DATABASE_URL = "sqlite:///./output/.publishing/publishing.db"
DEFAULT_STAGING_DIR = "./output/.publishing/staging"
DEFAULT_UPLOAD_POST_BASE_URL = "https://api.upload-post.com/api"


def _int(env, name: str, default: int, minimum: int = 0) -> int:
    raw = env.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return max(minimum, int(str(raw).strip()))
    except (TypeError, ValueError):
        return default


def _float(env, name: str, default: float, minimum: float = 0.0) -> float:
    raw = env.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return max(minimum, float(str(raw).strip()))
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class PublishConfig:
    """Everything the API and the worker read, resolved once at start."""

    database_url: str = DEFAULT_DATABASE_URL
    staging_dir: str = DEFAULT_STAGING_DIR
    # How many targets this process uploads at once. One worker handles several
    # destinations independently; keep this small, an upload is bandwidth-bound.
    concurrency: int = 2
    # A claim expires after this long without a heartbeat, and the target goes
    # back to the queue. Must stay comfortably above one provider timeout so a
    # slow-but-alive upload is not reclaimed underneath itself.
    lease_seconds: int = 180
    # Attempts per platform target. 4 keeps a transient provider outage
    # survivable (60 s, 2 min, 8 min apart by default) without an endless loop.
    max_attempts: int = 4
    retry_base_seconds: float = 60.0
    retry_max_seconds: float = 3600.0
    # ±20 %: several targets that failed together must not retry in lockstep.
    retry_jitter: float = 0.2
    # Idle poll. A claim is one indexed UPDATE; 5 s is cheap and responsive.
    poll_seconds: float = 5.0
    # How long a writer waits for SQLite's write lock before giving up. Several
    # API threads enqueueing at once and two workers claiming must queue here,
    # not raise "database is locked" at the caller.
    busy_timeout_seconds: float = 5.0
    # Staged copies are the only durable copy of a publishable clip (the job
    # directory is swept after JOB_RETENTION_SECONDS). A week is enough to
    # inspect or re-run a finished job; the original job dir is gone by then.
    staging_retention_seconds: int = 7 * 24 * 3600
    # Longest wait for in-flight uploads on SIGTERM before they are handed back
    # to the queue. Docker's stop_grace_period for the service is set above it.
    shutdown_grace_seconds: float = 30.0
    provider_timeout_seconds: float = 120.0
    upload_post_base_url: str = DEFAULT_UPLOAD_POST_BASE_URL
    upload_post_api_key: str = ""
    # Optional default Upload-Post profile for self-host (`user` field of the
    # upload API). Never logged; a job may name its own profile instead.
    upload_post_profile: str = ""

    # --- direct YouTube (Phase 3A) --------------------------------------
    # Google OAuth Web Server flow credentials. All four must be set for the
    # integration to be offered; without them YouTube stays Upload-Post's.
    youtube_client_id: str = ""
    youtube_client_secret: str = ""
    # Must match a redirect URI registered on the OAuth client *exactly*.
    youtube_redirect_uri: str = ""
    # Encrypts the stored refresh/access tokens (publishing/youtube/crypto.py).
    # A Fernet key is preferred; any other value is stretched to one.
    youtube_token_encryption_key: str = ""
    # Where the OAuth callback sends the browser back to. The dashboard URL,
    # e.g. http://localhost:5175/#app?tab=connected-accounts.
    youtube_connect_return_url: str = ""
    # Resumable upload chunk: a multiple of 256 KiB, clamped to 256 KiB-32 MiB.
    youtube_upload_chunk_bytes: int = 8 * 1024 * 1024
    # One chunk on a slow uplink is still one HTTP request: this is per request,
    # not per upload.
    youtube_upload_timeout_seconds: float = 600.0
    # In-attempt chunk retries (the session is asked how far it got). Never
    # carried across attempts: a new attempt starts a new session.
    youtube_upload_resume_attempts: int = 3
    # A pending consent link is valid this long, single use, then deleted.
    youtube_oauth_state_ttl_seconds: int = 600

    @property
    def staging_root(self) -> str:
        return os.path.abspath(self.staging_dir)

    def fingerprint(self) -> str:
        """The parts that identify one deployment, for log lines."""
        return (f"db={self.database_url} staging={self.staging_dir} "
                f"concurrency={self.concurrency} lease={self.lease_seconds}s "
                f"max_attempts={self.max_attempts}")


def load(env=None) -> PublishConfig:
    """Build the config from ``env`` (defaults to ``os.environ``)."""
    env = os.environ if env is None else env
    config = PublishConfig(
        database_url=(env.get("PUBLISH_DATABASE_URL") or DEFAULT_DATABASE_URL).strip(),
        staging_dir=(env.get("PUBLISH_STAGING_DIR") or DEFAULT_STAGING_DIR).strip(),
        concurrency=_int(env, "PUBLISH_CONCURRENCY", 2, minimum=1),
        lease_seconds=_int(env, "PUBLISH_LEASE_SECONDS", 180, minimum=15),
        max_attempts=_int(env, "PUBLISH_MAX_ATTEMPTS", 4, minimum=1),
        retry_base_seconds=_float(env, "PUBLISH_RETRY_BASE_SECONDS", 60.0, minimum=1.0),
        retry_max_seconds=_float(env, "PUBLISH_RETRY_MAX_SECONDS", 3600.0, minimum=1.0),
        retry_jitter=_float(env, "PUBLISH_RETRY_JITTER", 0.2, minimum=0.0),
        poll_seconds=_float(env, "PUBLISH_POLL_SECONDS", 5.0, minimum=0.2),
        busy_timeout_seconds=_float(env, "PUBLISH_SQLITE_BUSY_TIMEOUT_SECONDS", 5.0,
                                    minimum=0.1),
        staging_retention_seconds=_int(env, "PUBLISH_STAGING_RETENTION_SECONDS",
                                       7 * 24 * 3600, minimum=0),
        shutdown_grace_seconds=_float(env, "PUBLISH_SHUTDOWN_GRACE_SECONDS", 30.0, minimum=1.0),
        provider_timeout_seconds=_float(env, "PUBLISH_PROVIDER_TIMEOUT_SECONDS", 120.0, minimum=5.0),
        upload_post_base_url=(env.get("UPLOAD_POST_BASE_URL")
                              or DEFAULT_UPLOAD_POST_BASE_URL).rstrip("/"),
        upload_post_api_key=(env.get("UPLOAD_POST_API_KEY") or "").strip(),
        upload_post_profile=(env.get("UPLOAD_POST_PROFILE") or "").strip(),
        youtube_client_id=(env.get("YOUTUBE_CLIENT_ID") or "").strip(),
        youtube_client_secret=(env.get("YOUTUBE_CLIENT_SECRET") or "").strip(),
        youtube_redirect_uri=(env.get("YOUTUBE_REDIRECT_URI") or "").strip(),
        youtube_token_encryption_key=(env.get("YOUTUBE_TOKEN_ENCRYPTION_KEY") or "").strip(),
        youtube_connect_return_url=(env.get("YOUTUBE_CONNECT_RETURN_URL") or "").strip(),
        youtube_upload_chunk_bytes=_int(env, "YOUTUBE_UPLOAD_CHUNK_BYTES",
                                        8 * 1024 * 1024, minimum=256 * 1024),
        youtube_upload_timeout_seconds=_float(env, "YOUTUBE_UPLOAD_TIMEOUT_SECONDS",
                                              600.0, minimum=30.0),
        youtube_upload_resume_attempts=_int(env, "YOUTUBE_UPLOAD_RESUME_ATTEMPTS", 3),
        youtube_oauth_state_ttl_seconds=_int(env, "YOUTUBE_OAUTH_STATE_TTL_SECONDS",
                                             600, minimum=60),
    )
    if config.retry_max_seconds < config.retry_base_seconds:
        config = PublishConfig(**{**config.__dict__, "retry_max_seconds": config.retry_base_seconds})
    # A lease shorter than a provider timeout reclaims a healthy upload.
    if config.lease_seconds < config.provider_timeout_seconds:
        config = PublishConfig(**{**config.__dict__,
                                  "lease_seconds": int(config.provider_timeout_seconds) + 15})
    return config
