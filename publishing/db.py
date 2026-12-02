"""Durable publishing state: jobs, platform targets, attempts.

Backed by stdlib ``sqlite3`` (no new dependency in the self-host image, which
does not install ``aiosqlite``) in WAL mode, opened one connection per
operation so the API's threadpool and the worker's upload threads never share a
handle. Every write runs inside ``BEGIN IMMEDIATE``: SQLite serialises them, so
the claim below cannot hand one target to two workers.

Why the shape survives a PostgreSQL move:

* the schema is ordinary DDL — TEXT/INTEGER columns, a unique index per
  invariant, no SQLite-only type;
* the claim is one portable ``UPDATE ... WHERE id = (SELECT ...)`` with
  ``RETURNING``, which PostgreSQL accepts too (add ``FOR UPDATE SKIP LOCKED``
  to the inner select there, where concurrent writers are real);
* nothing outside this module knows how the rows are stored. ``PublishStore`` is
  the seam: a ``PostgresStore`` with the same methods is a drop-in, and
  ``PUBLISH_DATABASE_URL`` already carries the scheme that picks it.

Timestamps are fixed-width ISO-8601 UTC text (see ``publishing.models``), which
compares correctly as text and casts with ``::timestamptz`` later.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Optional

from . import errors
from .models import (
    ATTEMPT_ABANDONED,
    ATTEMPT_FAILED,
    ATTEMPT_RUNNING,
    ATTEMPT_SUCCEEDED,
    ATTEMPT_UNCERTAIN,
    DISPATCH_ANSWERED,
    DISPATCH_NOT_SENT,
    DISPATCH_SENDING,
    DISPATCH_UNCERTAIN,
    JOB_CANCELLED,
    JOB_QUEUED,
    JOB_RETRYABLE_STATUSES,
    JOB_RUNNING,
    JOB_PARTIALLY_COMPLETED,
    JOB_COMPLETED,
    JOB_FAILED,
    JOB_UNCERTAIN,
    TARGET_CANCELLED,
    TARGET_CLAIMABLE,
    TARGET_FAILED,
    TARGET_PENDING,
    TARGET_PROCESSING,
    TARGET_PUBLISHED,
    TARGET_RETRY_WAIT,
    TARGET_UNCERTAIN,
    JOB_TERMINAL_STATUSES,
    new_id,
    now_iso,
)

# What a user reads on a destination whose upload may have landed. The wording
# is the whole safety contract: check the platform before retrying.
UNCERTAIN_MESSAGE = (
    "This upload may have reached the platform, but no answer was recorded. "
    "Check the account before retrying: retrying may publish it twice."
)
RECONCILED_NOT_POSTED = "provider_not_posted"

SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS publishing_jobs (
        id              TEXT PRIMARY KEY,
        owner_id        TEXT NOT NULL DEFAULT '',
        idempotency_key TEXT,
        job_id          TEXT NOT NULL,
        clip_index      INTEGER NOT NULL,
        render_index    INTEGER NOT NULL,
        title           TEXT NOT NULL DEFAULT '',
        description     TEXT NOT NULL DEFAULT '',
        profile         TEXT NOT NULL DEFAULT '',
        scheduled_at    TEXT,
        timezone        TEXT NOT NULL DEFAULT 'UTC',
        status          TEXT NOT NULL,
        staging_dir     TEXT,
        staging_file    TEXT,
        media_filename  TEXT,
        media_bytes     INTEGER,
        media_sha256    TEXT,
        media_marked    INTEGER NOT NULL DEFAULT 0,
        cancelled_at    TEXT,
        created_at      TEXT NOT NULL,
        updated_at      TEXT NOT NULL
    )
    """,
    # Scoped to the owner: two tenants may use the same client-chosen key, and
    # the empty string is the self-host "no accounts" owner (NULLs would not
    # collide, so the key must never be stored as NULL to dedupe).
    """
    CREATE UNIQUE INDEX IF NOT EXISTS ux_publishing_jobs_idempotency
        ON publishing_jobs (owner_id, idempotency_key)
        WHERE idempotency_key IS NOT NULL
    """,
    "CREATE INDEX IF NOT EXISTS ix_publishing_jobs_owner_created "
    "ON publishing_jobs (owner_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS ix_publishing_jobs_render ON publishing_jobs (job_id)",
    """
    CREATE TABLE IF NOT EXISTS publishing_targets (
        id                  TEXT PRIMARY KEY,
        publish_job_id      TEXT NOT NULL
                            REFERENCES publishing_jobs(id) ON DELETE CASCADE,
        platform            TEXT NOT NULL,
        status              TEXT NOT NULL,
        attempts            INTEGER NOT NULL DEFAULT 0,
        max_attempts        INTEGER NOT NULL,
        next_attempt_at     TEXT,
        lease_owner         TEXT,
        lease_expires_at    TEXT,
        heartbeat_at        TEXT,
        provider_request_id TEXT,
        published_url       TEXT,
        error_class         TEXT,
        error_message       TEXT,
        dispatch_state      TEXT NOT NULL DEFAULT 'NOT_SENT',
        client_reference    TEXT,
        title               TEXT,
        description         TEXT,
        created_at          TEXT NOT NULL,
        updated_at          TEXT NOT NULL
    )
    """,
    # One row per destination: a clip may go to TikTok and YouTube, and each has
    # its own status, attempts and retry clock.
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_publishing_targets_job_platform "
    "ON publishing_targets (publish_job_id, platform)",
    "CREATE INDEX IF NOT EXISTS ix_publishing_targets_claim "
    "ON publishing_targets (status, next_attempt_at)",
    "CREATE INDEX IF NOT EXISTS ix_publishing_targets_lease "
    "ON publishing_targets (status, lease_expires_at)",
    """
    CREATE TABLE IF NOT EXISTS publishing_attempts (
        id                  TEXT PRIMARY KEY,
        target_id           TEXT NOT NULL
                            REFERENCES publishing_targets(id) ON DELETE CASCADE,
        publish_job_id      TEXT NOT NULL,
        attempt_no          INTEGER NOT NULL,
        worker_id           TEXT,
        status              TEXT NOT NULL,
        error_class         TEXT,
        error_message       TEXT,
        provider_request_id TEXT,
        dispatched_at       TEXT,
        started_at          TEXT NOT NULL,
        finished_at         TEXT,
        duration_ms         INTEGER
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_publishing_attempts_target "
    "ON publishing_attempts (target_id, attempt_no)",
    # --- connected provider accounts (Phase 3A: direct YouTube) -------------
    # Tokens are ciphertext (publishing/youtube/crypto.py); no plaintext token
    # column exists, so a mistake in a read cannot leak one. One row per
    # channel per owner: connecting the same channel again updates this row
    # instead of offering a duplicate destination.
    """
    CREATE TABLE IF NOT EXISTS youtube_accounts (
        id                       TEXT PRIMARY KEY,
        owner_id                 TEXT NOT NULL DEFAULT '',
        platform                 TEXT NOT NULL DEFAULT 'youtube',
        channel_id               TEXT NOT NULL,
        channel_title            TEXT NOT NULL DEFAULT '',
        scopes                   TEXT NOT NULL DEFAULT '',
        status                   TEXT NOT NULL,
        refresh_token_enc        TEXT,
        access_token_enc         TEXT,
        access_token_expires_at  TEXT,
        last_error               TEXT,
        connected_at             TEXT NOT NULL,
        updated_at               TEXT NOT NULL
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_youtube_accounts_owner_channel "
    "ON youtube_accounts (owner_id, channel_id)",
    """
    CREATE TABLE IF NOT EXISTS youtube_oauth_states (
        state        TEXT PRIMARY KEY,
        owner_id     TEXT NOT NULL DEFAULT '',
        purpose      TEXT NOT NULL DEFAULT 'connect',
        account_hint TEXT,
        created_at   TEXT NOT NULL,
        expires_at   TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_youtube_oauth_states_expiry "
    "ON youtube_oauth_states (expires_at)",
)

YOUTUBE_STATUSES = frozenset({"CONNECTED", "REAUTH_REQUIRED"})

# ``CREATE TABLE IF NOT EXISTS`` leaves an existing table alone, so a database
# created by Phase 1 needs the new columns added explicitly. Each entry is
# idempotent: it is only applied when ``PRAGMA table_info`` lacks the column.
MIGRATIONS = (
    ("publishing_targets", "dispatch_state",
     "ALTER TABLE publishing_targets ADD COLUMN dispatch_state TEXT NOT NULL "
     "DEFAULT 'NOT_SENT'"),
    ("publishing_targets", "client_reference",
     "ALTER TABLE publishing_targets ADD COLUMN client_reference TEXT"),
    ("publishing_attempts", "dispatched_at",
     "ALTER TABLE publishing_attempts ADD COLUMN dispatched_at TEXT"),
    # Per-destination caption (Phase 2 composer): NULL means "use the job's".
    ("publishing_targets", "title",
     "ALTER TABLE publishing_targets ADD COLUMN title TEXT"),
    ("publishing_targets", "description",
     "ALTER TABLE publishing_targets ADD COLUMN description TEXT"),
    # Which adapter executes this destination ('youtube' for a channel
    # connected through Google OAuth; NULL keeps the platform's default, which
    # is Upload-Post for every platform the app already posted to).
    ("publishing_targets", "provider",
     "ALTER TABLE publishing_targets ADD COLUMN provider TEXT"),
    # The connected account a destination publishes as. Never sent by a
    # provider to the client; a foreign key would couple the two tables' write
    # order for no benefit, the API validates ownership before storing it.
    ("publishing_targets", "platform_account_id",
     "ALTER TABLE publishing_targets ADD COLUMN platform_account_id TEXT"),
    # Per-destination options as JSON (YouTube privacy, tags, category, …).
    ("publishing_targets", "platform_options",
     "ALTER TABLE publishing_targets ADD COLUMN platform_options TEXT"),
)


class Conflict(Exception):
    """A request the stored state makes impossible (mapped to 409 by the API)."""


class NotFound(Exception):
    """No such publish job for this owner (mapped to 404 by the API)."""


def sqlite_path(database_url: str) -> str:
    """``sqlite:///relative.db`` / ``sqlite:////abs.db`` -> a filesystem path.

    ``sqlite+aiosqlite://`` is accepted so the URL a later ``aiosqlite`` store
    wants parses here too. Anything else is refused loudly: silently opening a
    new SQLite file for a ``postgresql://`` URL would lose every job without an
    error anywhere.
    """
    if not database_url or "://" not in database_url:
        raise ValueError(
            "PUBLISH_DATABASE_URL must look like sqlite:///output/.publishing/publishing.db")
    scheme, _, rest = database_url.partition("://")
    if scheme.split("+")[0] != "sqlite":
        raise ValueError(
            f"PUBLISH_DATABASE_URL uses {scheme!r}; Phase 1 implements sqlite only. "
            "publishing/db.py is the seam: implement PublishStore for your database there.")
    if rest.startswith("//"):
        path = "/" + rest[2:]
    elif rest.startswith("/"):
        path = rest[1:]
    else:
        path = rest
    if not path:
        raise ValueError("PUBLISH_DATABASE_URL has no database path")
    return os.path.abspath(path)


class PublishStore:
    """Every read and write of publishing state goes through here."""

    def __init__(self, database_url, *, busy_timeout: float = 5.0):
        self.database_url = database_url
        self.path = sqlite_path(database_url)
        self.busy_timeout = busy_timeout
        self._schema_lock = threading.Lock()
        self._schema_ready = False

    # --- plumbing ----------------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        directory = os.path.dirname(self.path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=self.busy_timeout,
                               isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        # WAL: a reader (the API listing jobs) never blocks the worker's claim.
        # The mode belongs to the database file, so it is only *set* when it is
        # not already WAL: issuing it on every connection is a write attempt,
        # and under contention that can itself raise "database is locked" for
        # a connection that only wanted to read.
        try:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        except sqlite3.DatabaseError:
            mode = ""
        if str(mode).lower() != "wal":
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(f"PRAGMA busy_timeout={int(self.busy_timeout * 1000)}")
        conn.execute("PRAGMA foreign_keys=ON")
        # NORMAL with WAL survives a process kill (the ``-wal`` file is replayed
        # on the next open). Only an OS crash or power loss can drop the last
        # commits, which costs a retry, never a duplicate post.
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    @staticmethod
    def _is_locked(exc: Exception) -> bool:
        text = str(exc).lower()
        return "locked" in text or "busy" in text

    @classmethod
    def _begin_immediate(cls, conn, attempts: int = 4) -> None:
        """``BEGIN IMMEDIATE``, waiting out a write lock another process holds.

        ``busy_timeout`` covers most contention; this catches the case SQLite
        answers SQLITE_BUSY immediately instead of waiting, and turns it into a
        short bounded retry rather than an exception at the caller.
        """
        delay = 0.01
        for attempt in range(attempts):
            try:
                conn.execute("BEGIN IMMEDIATE")
                return
            except sqlite3.OperationalError as exc:
                if attempt == attempts - 1 or not cls._is_locked(exc):
                    raise
                time.sleep(delay)
                delay *= 2

    @contextmanager
    def _write(self):
        conn = self._connect()
        try:
            self._begin_immediate(conn)
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        finally:
            conn.close()

    @contextmanager
    def _read(self):
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    def init_schema(self) -> None:
        """Create the tables and indexes. Idempotent; safe to race at boot."""
        with self._schema_lock:
            if self._schema_ready:
                return
            conn = self._connect()
            try:
                for statement in SCHEMA:
                    conn.execute(statement)
                for table, column, statement in MIGRATIONS:
                    existing = {row[1] for row in
                                conn.execute(f"PRAGMA table_info({table})").fetchall()}
                    if column not in existing:
                        conn.execute(statement)
            finally:
                conn.close()
            self._schema_ready = True

    # --- jobs --------------------------------------------------------------
    def find_by_idempotency(self, owner_id: str, idempotency_key: str):
        if not idempotency_key:
            return None
        with self._read() as conn:
            row = conn.execute(
                "SELECT * FROM publishing_jobs WHERE owner_id = ? AND idempotency_key = ?",
                (owner_id or "", idempotency_key)).fetchone()
            return self._payload(conn, row) if row else None

    def create_job(self, *, owner_id, job_id, clip_index, render_index, title, description,
                   platforms, profile, scheduled_at, timezone, max_attempts, staging,
                   idempotency_key=None, captions=None, youtube_account_id=None,
                   platform_options=None):
        """Store one publish job and one target per platform.

        Returns ``(job, created)``; ``created`` is False when the idempotency
        key already identified a job, in which case nothing was written.
        """
        self.init_schema()
        now = now_iso()
        owner_id = owner_id or ""
        try:
            with self._write() as conn:
                if idempotency_key:
                    existing = conn.execute(
                        "SELECT id FROM publishing_jobs WHERE owner_id = ? "
                        "AND idempotency_key = ?", (owner_id, idempotency_key)).fetchone()
                    if existing:
                        return self._payload(conn, existing), False
                job_pk = new_id()
                conn.execute(
                    """INSERT INTO publishing_jobs
                       (id, owner_id, idempotency_key, job_id, clip_index, render_index,
                        title, description, profile, scheduled_at, timezone, status,
                        staging_dir, staging_file, media_filename, media_bytes,
                        media_sha256, media_marked, created_at, updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (job_pk, owner_id, idempotency_key or None, job_id, int(clip_index),
                     int(render_index), title, description, profile, scheduled_at,
                     timezone or "UTC", JOB_QUEUED, staging["dir"], staging["file"],
                     staging["filename"], int(staging["bytes"]), staging["sha256"],
                     1 if staging.get("marked") else 0, now, now))
                due = scheduled_at or now
                overrides = captions or {}
                for platform in platforms:
                    # A destination without its own caption publishes the job's,
                    # which is what every Phase 1 job did.
                    override = overrides.get(platform) or {}
                    # Only a YouTube destination with a chosen channel is sent
                    # to the direct adapter; everything else keeps the
                    # deployment's default adapter (Upload-Post).
                    account_id = youtube_account_id if platform == "youtube" else None
                    provider = "youtube" if account_id else None
                    options = (platform_options or {}).get(platform) or {}
                    conn.execute(
                        """INSERT INTO publishing_targets
                           (id, publish_job_id, platform, status, attempts, max_attempts,
                            next_attempt_at, title, description, provider,
                            platform_account_id, platform_options, created_at, updated_at)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (new_id(), job_pk, platform, TARGET_PENDING, 0,
                         int(max_attempts), due, override.get("title") or None,
                         override.get("description") or None, provider, account_id,
                         json.dumps(options) if options else None, now, now))
                self._rollup(conn, job_pk, now)
                row = conn.execute("SELECT * FROM publishing_jobs WHERE id = ?",
                                   (job_pk,)).fetchone()
                return self._payload(conn, row), True
        except sqlite3.IntegrityError:
            # Lost an idempotency race against another request: the winner's row
            # is the answer, exactly as for a sequential replay.
            if idempotency_key:
                existing = self.find_by_idempotency(owner_id, idempotency_key)
                if existing:
                    return existing, False
            raise

    def get_job(self, publish_job_id: str, owner_id: str = ""):
        self.init_schema()
        with self._read() as conn:
            row = conn.execute("SELECT * FROM publishing_jobs WHERE id = ?",
                               (publish_job_id,)).fetchone()
            if row is None or (row["owner_id"] or "") != (owner_id or ""):
                return None
            return self._payload(conn, row, include_attempts=True)

    def list_jobs(self, owner_id: str = "", *, limit: int = 50, offset: int = 0,
                  status=None):
        self.init_schema()
        limit = max(1, min(int(limit or 50), 200))
        offset = max(0, int(offset or 0))
        where = "owner_id = ?"
        params = [owner_id or ""]
        if status:
            where += " AND status = ?"
            params.append(str(status).upper())
        with self._read() as conn:
            total = conn.execute(f"SELECT COUNT(*) FROM publishing_jobs WHERE {where}",
                                 params).fetchone()[0]
            rows = conn.execute(
                f"""SELECT * FROM publishing_jobs WHERE {where}
                    ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?""",
                params + [limit, offset]).fetchall()
            return [self._payload(conn, row) for row in rows], int(total)

    def attempts_for(self, target_id: str):
        """Every attempt of one destination, oldest first (the audit trail)."""
        with self._read() as conn:
            rows = conn.execute(
                "SELECT * FROM publishing_attempts WHERE target_id = ? "
                "ORDER BY attempt_no ASC", (target_id,)).fetchall()
            return [dict(row) for row in rows]

    def job_owner(self, publish_job_id: str):
        with self._read() as conn:
            row = conn.execute("SELECT owner_id FROM publishing_jobs WHERE id = ?",
                               (publish_job_id,)).fetchone()
            return None if row is None else (row["owner_id"] or "")

    def retry_job(self, publish_job_id: str, owner_id: str = "") -> dict:
        """Reset the failed/cancelled destinations of a finished job."""
        self.init_schema()
        now = now_iso()
        with self._write() as conn:
            job = self._owned_job(conn, publish_job_id, owner_id)
            if job["status"] not in JOB_RETRYABLE_STATUSES:
                raise Conflict(f"A {job['status'].lower()} job has nothing to retry")
            rows = conn.execute(
                "SELECT id FROM publishing_targets WHERE publish_job_id = ? "
                "AND status IN (?, ?, ?)",
                (publish_job_id, TARGET_FAILED, TARGET_CANCELLED,
                 TARGET_UNCERTAIN)).fetchall()
            if not rows:
                raise Conflict("No failed destination to retry")
            # An explicit retry of an UNCERTAIN destination accepts that the
            # first upload may have landed: that is the user's call, because no
            # honest automatic answer exists without asking the provider.
            conn.execute(
                """UPDATE publishing_targets
                   SET status = ?, attempts = 0, next_attempt_at = ?, lease_owner = NULL,
                       lease_expires_at = NULL, heartbeat_at = NULL,
                       provider_request_id = NULL, published_url = NULL,
                       dispatch_state = ?, client_reference = NULL,
                       error_class = NULL, error_message = NULL, updated_at = ?
                   WHERE publish_job_id = ? AND status IN (?, ?, ?)""",
                (TARGET_PENDING, now, DISPATCH_NOT_SENT, now, publish_job_id,
                 TARGET_FAILED, TARGET_CANCELLED, TARGET_UNCERTAIN))
            conn.execute(
                "UPDATE publishing_jobs SET status = ?, cancelled_at = NULL, updated_at = ? "
                "WHERE id = ?", (JOB_QUEUED, now, publish_job_id))
            self._rollup(conn, publish_job_id, now)
            row = conn.execute("SELECT * FROM publishing_jobs WHERE id = ?",
                               (publish_job_id,)).fetchone()
            return self._payload(conn, row)

    def cancel_job(self, publish_job_id: str, owner_id: str = "") -> dict:
        """Stop a job: nothing more is claimed, in-flight results still record."""
        self.init_schema()
        now = now_iso()
        with self._write() as conn:
            job = self._owned_job(conn, publish_job_id, owner_id)
            if job["status"] == JOB_COMPLETED:
                raise Conflict("A completed job cannot be cancelled")
            if job["status"] == JOB_CANCELLED:
                return self._payload(conn, job)
            claimed = conn.execute(
                "SELECT id, attempts FROM publishing_targets WHERE publish_job_id = ? "
                "AND status = ?", (publish_job_id, TARGET_PROCESSING)).fetchall()
            conn.execute(
                """UPDATE publishing_targets
                   SET status = ?, lease_owner = NULL, lease_expires_at = NULL,
                       heartbeat_at = NULL, next_attempt_at = NULL, updated_at = ?
                   WHERE publish_job_id = ? AND status IN (?, ?, ?, ?)""",
                (TARGET_CANCELLED, now, publish_job_id, TARGET_PENDING,
                 TARGET_RETRY_WAIT, TARGET_PROCESSING, TARGET_UNCERTAIN))
            for row in claimed:
                self._close_attempt(conn, row["id"], row["attempts"], ATTEMPT_ABANDONED,
                                    now, error_class=errors.CANCELLED_BY_USER,
                                    error_message="Cancelled before the upload finished.")
            conn.execute(
                "UPDATE publishing_jobs SET status = ?, cancelled_at = ?, updated_at = ? "
                "WHERE id = ?", (JOB_CANCELLED, now, now, publish_job_id))
            row = conn.execute("SELECT * FROM publishing_jobs WHERE id = ?",
                               (publish_job_id,)).fetchone()
            return self._payload(conn, row)

    # --- claiming ----------------------------------------------------------
    def claim_next_target(self, worker_id: str, lease_seconds: int, now: str = None):
        """Atomically take one due destination, or None.

        Due means: PENDING/RETRY_WAIT, ``next_attempt_at`` reached (so a job
        scheduled for 18:00 is not claimed at 17:00), its job not cancelled,
        and attempts left. The UPDATE is the lock: whichever connection commits
        it first owns the lease.
        """
        self.init_schema()
        now = now or now_iso()
        expires = _plus_seconds(now, lease_seconds)
        with self._write() as conn:
            row = conn.execute(
                """UPDATE publishing_targets
                   SET status = ?, lease_owner = ?, lease_expires_at = ?, heartbeat_at = ?,
                       attempts = attempts + 1, dispatch_state = ?,
                       client_reference = NULL, updated_at = ?
                   WHERE id = (
                       SELECT t.id FROM publishing_targets t
                       JOIN publishing_jobs j ON j.id = t.publish_job_id
                       WHERE t.status IN (?, ?)
                         AND (t.next_attempt_at IS NULL OR t.next_attempt_at <= ?)
                         AND t.attempts < t.max_attempts
                         AND j.status NOT IN (?, ?)
                       ORDER BY COALESCE(t.next_attempt_at, t.created_at) ASC,
                                t.created_at ASC
                       LIMIT 1
                   )
                   RETURNING *""",
                (TARGET_PROCESSING, worker_id, expires, now, DISPATCH_NOT_SENT, now,
                 TARGET_CLAIMABLE[0], TARGET_CLAIMABLE[1], now,
                 JOB_CANCELLED, JOB_COMPLETED),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                """INSERT INTO publishing_attempts
                   (id, target_id, publish_job_id, attempt_no, worker_id, status, started_at)
                   VALUES (?,?,?,?,?,?,?)""",
                (new_id(), row["id"], row["publish_job_id"], int(row["attempts"]),
                 worker_id, ATTEMPT_RUNNING, now))
            job = conn.execute("SELECT * FROM publishing_jobs WHERE id = ?",
                               (row["publish_job_id"],)).fetchone()
            if job is None:
                raise Conflict("Publish job vanished underneath its target")
            self._rollup(conn, job["id"], now)
            return {"target": dict(row), "job": dict(job), "lease_expires_at": expires}

    def heartbeat(self, target_id: str, worker_id: str, lease_seconds: int) -> bool:
        """Extend this worker's lease. False means it no longer holds it."""
        now = now_iso()
        with self._write() as conn:
            cursor = conn.execute(
                """UPDATE publishing_targets
                   SET heartbeat_at = ?, lease_expires_at = ?, updated_at = ?
                   WHERE id = ? AND status = ? AND lease_owner = ?""",
                (now, _plus_seconds(now, lease_seconds), now, target_id,
                 TARGET_PROCESSING, worker_id))
            return cursor.rowcount == 1

    def reclaim_expired(self, now: str = None) -> int:
        """Recover destinations whose worker went away without finishing.

        There are two kinds, and conflating them is how a durable queue
        publishes the same clip twice:

        * the worker died **before** the upload started (nothing committed a
          dispatch) — the destination is simply handed back, safe to retry;
        * the worker died **after** ``mark_dispatch`` committed — the platform
          may hold the clip. That destination becomes UNCERTAIN: it is never
          claimed again on its own, it is offered to the adapter's reconciliation
          (:meth:`list_uncertain`), and only an explicit user retry can
          re-upload it.
        """
        self.init_schema()
        now = now or now_iso()
        with self._write() as conn:
            rows = conn.execute(
                "SELECT id, publish_job_id, attempts, max_attempts, lease_owner, "
                "dispatch_state, provider_request_id "
                "FROM publishing_targets WHERE status = ? AND lease_expires_at IS NOT NULL "
                "AND lease_expires_at <= ?", (TARGET_PROCESSING, now)).fetchall()
            jobs = set()
            for row in rows:
                jobs.add(row["publish_job_id"])
                if row["dispatch_state"] in (DISPATCH_SENDING, DISPATCH_ANSWERED):
                    conn.execute(
                        """UPDATE publishing_targets
                           SET status = ?, next_attempt_at = NULL, lease_owner = NULL,
                               lease_expires_at = NULL, heartbeat_at = NULL,
                               dispatch_state = ?, error_class = ?, error_message = ?,
                               updated_at = ?
                           WHERE id = ?""",
                        (TARGET_UNCERTAIN, DISPATCH_UNCERTAIN,
                         errors.PROVIDER_OUTCOME_UNKNOWN, UNCERTAIN_MESSAGE,
                         now, row["id"]))
                    self._close_attempt(conn, row["id"], row["attempts"],
                                        ATTEMPT_UNCERTAIN, now,
                                        error_class=errors.PROVIDER_OUTCOME_UNKNOWN,
                                        error_message="Worker lease expired mid-upload.",
                                        provider_request_id=row["provider_request_id"])
                    continue
                exhausted = int(row["attempts"]) >= int(row["max_attempts"])
                conn.execute(
                    """UPDATE publishing_targets
                       SET status = ?, next_attempt_at = ?, lease_owner = NULL,
                           lease_expires_at = NULL, heartbeat_at = NULL,
                           error_class = ?, error_message = ?, updated_at = ?
                       WHERE id = ?""",
                    (TARGET_FAILED if exhausted else TARGET_RETRY_WAIT,
                     None if exhausted else now,
                     errors.LEASE_EXPIRED,
                     "The worker stopped answering before the upload finished.",
                     now, row["id"]))
                self._close_attempt(conn, row["id"], row["attempts"], ATTEMPT_ABANDONED,
                                    now, error_class=errors.LEASE_EXPIRED,
                                    error_message="Worker lease expired.")
            for job_id in jobs:
                self._rollup(conn, job_id, now)
            return len(rows)

    # --- dispatch bookkeeping ----------------------------------------------
    def dispatch_state(self, target_id: str, worker_id: str):
        """Where a claimed target got to, or None when this worker lost it."""
        with self._read() as conn:
            row = conn.execute(
                "SELECT dispatch_state FROM publishing_targets "
                "WHERE id = ? AND status = ? AND lease_owner = ?",
                (target_id, TARGET_PROCESSING, worker_id)).fetchone()
            return None if row is None else (row["dispatch_state"] or DISPATCH_NOT_SENT)

    def mark_dispatch(self, target_id: str, worker_id: str) -> Optional[str]:
        """Commit "this upload is starting" *before* the provider is called.

        Returns the client reference of this attempt, or None when the lease is
        already gone (the worker must not upload at all then). The row is
        committed while the request is still in memory, so a crash at any later
        point leaves SENDING behind and :meth:`reclaim_expired` knows this
        destination may exist on the platform.
        """
        now = now_iso()
        with self._write() as conn:
            row = conn.execute(
                "SELECT attempts FROM publishing_targets "
                "WHERE id = ? AND status = ? AND lease_owner = ?",
                (target_id, TARGET_PROCESSING, worker_id)).fetchone()
            if row is None:
                return None
            attempt_no = int(row["attempts"])
            reference = f"{target_id}:{attempt_no}"
            conn.execute(
                "UPDATE publishing_targets SET dispatch_state = ?, client_reference = ?, "
                "updated_at = ? WHERE id = ?",
                (DISPATCH_SENDING, reference, now, target_id))
            conn.execute(
                "UPDATE publishing_attempts SET dispatched_at = ? "
                "WHERE target_id = ? AND attempt_no = ? AND status = ?",
                (now, target_id, attempt_no, ATTEMPT_RUNNING))
            return reference

    def clear_dispatch(self, target_id: str, worker_id: str) -> bool:
        """Downgrade to NOT_SENT: the adapter proved nothing was transmitted."""
        now = now_iso()
        with self._write() as conn:
            cursor = conn.execute(
                "UPDATE publishing_targets SET dispatch_state = ?, updated_at = ? "
                "WHERE id = ? AND status = ? AND lease_owner = ?",
                (DISPATCH_NOT_SENT, now, target_id, TARGET_PROCESSING, worker_id))
            return cursor.rowcount == 1

    def note_provider_response(self, target_id: str, worker_id: str,
                               provider_request_id: str = None,
                               published_url: str = None) -> bool:
        """Persist the provider's identifiers the moment its answer arrives.

        Deliberately a separate commit from :meth:`finish_target`: if the
        process dies between the answer and the success transaction, the
        request id is already on disk and the reconciliation pass can ask the
        provider what became of it instead of uploading the clip again.
        """
        if not provider_request_id and not published_url:
            return False
        now = now_iso()
        with self._write() as conn:
            cursor = conn.execute(
                """UPDATE publishing_targets
                   SET provider_request_id = COALESCE(?, provider_request_id),
                       published_url = COALESCE(?, published_url),
                       dispatch_state = ?, updated_at = ?
                   WHERE id = ? AND status = ? AND lease_owner = ?""",
                (provider_request_id, published_url, DISPATCH_ANSWERED, now,
                 target_id, TARGET_PROCESSING, worker_id))
            return cursor.rowcount == 1

    def list_uncertain(self, limit: int = 10):
        """Uncertain destinations with the job fields an adapter needs."""
        self.init_schema()
        limit = max(1, min(int(limit or 10), 100))
        with self._read() as conn:
            rows = conn.execute(
                """SELECT t.*, j.job_id AS job_id, j.title AS title,
                          j.profile AS profile, j.render_index AS render_index
                   FROM publishing_targets t
                   JOIN publishing_jobs j ON j.id = t.publish_job_id
                   WHERE t.status = ?
                   ORDER BY t.updated_at ASC LIMIT ?""",
                (TARGET_UNCERTAIN, limit)).fetchall()
            return [dict(row) for row in rows]

    def resolve_uncertain(self, target_id: str, *, published: bool,
                          published_url: str = None,
                          provider_request_id: str = None) -> Optional[dict]:
        """Settle an uncertain destination from the provider's own record.

        ``published`` only ever comes from an adapter that actually asked the
        provider, never from a guess: answering "not published" here authorises
        a fresh upload, and a wrong answer is a duplicate public post.
        """
        self.init_schema()
        now = now_iso()
        with self._write() as conn:
            row = conn.execute(
                "SELECT * FROM publishing_targets WHERE id = ? AND status = ?",
                (target_id, TARGET_UNCERTAIN)).fetchone()
            if row is None:
                return None
            if published:
                conn.execute(
                    """UPDATE publishing_targets
                       SET status = ?, dispatch_state = ?, published_url = COALESCE(?, published_url),
                           provider_request_id = COALESCE(?, provider_request_id),
                           next_attempt_at = NULL, error_class = NULL, error_message = NULL,
                           updated_at = ?
                       WHERE id = ?""",
                    (TARGET_PUBLISHED, DISPATCH_ANSWERED, published_url,
                     provider_request_id, now, target_id))
            else:
                conn.execute(
                    """UPDATE publishing_targets
                       SET status = ?, dispatch_state = ?, next_attempt_at = ?,
                           lease_owner = NULL, lease_expires_at = NULL, heartbeat_at = NULL,
                           error_class = NULL, error_message = NULL, updated_at = ?
                       WHERE id = ?""",
                    (TARGET_PENDING, DISPATCH_NOT_SENT, now, now, target_id))
            self._rollup(conn, row["publish_job_id"], now)
            updated = conn.execute("SELECT * FROM publishing_targets WHERE id = ?",
                                   (target_id,)).fetchone()
            return dict(updated) if updated else None

    def finish_target(self, *, target_id, worker_id, ok, provider_request_id=None,
                      published_url=None, error_class=None, error_message=None,
                      retryable=False, retry_after_seconds=None, uncertain=False,
                      now=None):
        """Record one attempt's outcome and decide the target's next state.

        ``uncertain=True`` stores TARGET_UNCERTAIN: the request may have reached
        the platform but no answer was recorded, so the target is neither
        published nor failed and is never claimed again on its own.

        A success that arrives after the shutdown path already marked the
        target uncertain is still accepted — the provider did answer, and
        discarding that would lose a post that really exists.

        Returns the target row as a dict, or None when this worker no longer
        owns the target (its lease was reclaimed) — nothing is overwritten then.
        """
        self.init_schema()
        now = now or now_iso()
        with self._write() as conn:
            row = conn.execute("SELECT * FROM publishing_targets WHERE id = ?",
                               (target_id,)).fetchone()
            if row is None:
                return None
            owns = row["status"] == TARGET_PROCESSING and row["lease_owner"] == worker_id
            cancelled = row["status"] == TARGET_CANCELLED
            late_success = bool(ok) and row["status"] == TARGET_UNCERTAIN
            if not owns and not cancelled and not late_success:
                # Reclaimed or cancelled underneath us: the current row wins.
                return None

            attempt_no = int(row["attempts"])
            if ok:
                fields = dict(status=TARGET_PUBLISHED, dispatch_state=DISPATCH_ANSWERED,
                              provider_request_id=provider_request_id,
                              published_url=published_url, error_class=None,
                              error_message=None, next_attempt_at=None)
                if not late_success:
                    self._close_attempt(conn, target_id, attempt_no, ATTEMPT_SUCCEEDED, now,
                                        provider_request_id=provider_request_id)
            elif cancelled:
                # Cancelled while the upload ran: keep CANCELLED, but keep the
                # provider's answer too rather than pretending nothing happened.
                fields = dict(status=TARGET_CANCELLED, dispatch_state=DISPATCH_ANSWERED,
                              provider_request_id=provider_request_id,
                              published_url=published_url)
                self._close_attempt(conn, target_id, attempt_no, ATTEMPT_ABANDONED, now,
                                    error_class=errors.CANCELLED_BY_USER,
                                    error_message="Cancelled while the upload ran.")
            elif uncertain:
                # Not a failure: we do not know. No retry is scheduled, and the
                # destination leaves the claimable pool for good.
                fields = dict(status=TARGET_UNCERTAIN, dispatch_state=DISPATCH_UNCERTAIN,
                              next_attempt_at=None,
                              error_class=errors.PROVIDER_OUTCOME_UNKNOWN,
                              error_message=errors.safe_message(error_message)
                              or UNCERTAIN_MESSAGE)
                self._close_attempt(conn, target_id, attempt_no, ATTEMPT_UNCERTAIN, now,
                                    error_class=errors.PROVIDER_OUTCOME_UNKNOWN,
                                    error_message=fields["error_message"],
                                    provider_request_id=provider_request_id)
            else:
                can_retry = bool(retryable) and attempt_no < int(row["max_attempts"])
                if can_retry:
                    delay = retry_after_seconds
                    if delay is None:
                        delay = 60
                    fields = dict(status=TARGET_RETRY_WAIT,
                                  dispatch_state=DISPATCH_ANSWERED,
                                  next_attempt_at=_plus_seconds(now, delay),
                                  error_class=error_class,
                                  error_message=errors.safe_message(error_message))
                else:
                    fields = dict(status=TARGET_FAILED, dispatch_state=DISPATCH_ANSWERED,
                                  next_attempt_at=None,
                                  error_class=error_class or errors.INTERNAL_ERROR,
                                  error_message=errors.safe_message(error_message))
                self._close_attempt(conn, target_id, attempt_no, ATTEMPT_FAILED, now,
                                    error_class=fields.get("error_class"),
                                    error_message=fields.get("error_message"),
                                    provider_request_id=provider_request_id)

            conn.execute(
                """UPDATE publishing_targets
                   SET status = ?, next_attempt_at = ?, provider_request_id = ?,
                       published_url = ?, error_class = ?, error_message = ?,
                       dispatch_state = ?, lease_owner = NULL, lease_expires_at = NULL,
                       heartbeat_at = NULL, updated_at = ?
                   WHERE id = ?""",
                (fields["status"], fields.get("next_attempt_at"),
                 fields.get("provider_request_id", row["provider_request_id"]),
                 fields.get("published_url") or row["published_url"],
                 fields.get("error_class"), fields.get("error_message"),
                 fields["dispatch_state"], now, target_id))
            self._rollup(conn, row["publish_job_id"], now)
            updated = conn.execute("SELECT * FROM publishing_targets WHERE id = ?",
                                   (target_id,)).fetchone()
            return dict(updated) if updated else None

    def release_target(self, target_id: str, worker_id: str,
                       reason: str = "Worker stopped before the upload finished.") -> bool:
        """Give an unfinished target back without spending its attempt.

        This is the graceful-shutdown path: SIGTERM should not burn an attempt
        on an upload that never reached the provider.
        """
        now = now_iso()
        with self._write() as conn:
            row = conn.execute("SELECT * FROM publishing_targets WHERE id = ?",
                               (target_id,)).fetchone()
            if row is None or row["status"] != TARGET_PROCESSING:
                return False
            if row["lease_owner"] != worker_id:
                return False
            conn.execute(
                """UPDATE publishing_targets
                   SET status = ?, attempts = MAX(0, attempts - 1), next_attempt_at = NULL,
                       lease_owner = NULL, lease_expires_at = NULL, heartbeat_at = NULL,
                       updated_at = ?
                   WHERE id = ?""", (TARGET_PENDING, now, target_id))
            self._close_attempt(conn, target_id, int(row["attempts"]), ATTEMPT_ABANDONED,
                                now, error_class=errors.CANCELLED, error_message=reason)
            self._rollup(conn, row["publish_job_id"], now)
            return True

    # --- staging -----------------------------------------------------------
    def expired_staging(self, retention_seconds: int, now: str = None):
        """Terminal jobs whose staged copy is older than the retention window."""
        self.init_schema()
        now = now or now_iso()
        cutoff = _plus_seconds(now, -abs(int(retention_seconds)))
        placeholders = ",".join("?" for _ in JOB_TERMINAL_STATUSES)
        with self._read() as conn:
            rows = conn.execute(
                f"""SELECT id, job_id, staging_dir, updated_at FROM publishing_jobs
                    WHERE staging_dir IS NOT NULL AND updated_at <= ?
                      AND status IN ({placeholders})""",
                (cutoff, *sorted(JOB_TERMINAL_STATUSES))).fetchall()
            return [dict(row) for row in rows]

    def clear_staging(self, publish_job_id: str) -> None:
        now = now_iso()
        with self._write() as conn:
            conn.execute(
                "UPDATE publishing_jobs SET staging_dir = NULL, staging_file = NULL, "
                "updated_at = ? WHERE id = ? AND staging_dir IS NOT NULL",
                (now, publish_job_id))

    # --- connected provider accounts ---------------------------------------
    def create_oauth_state(self, *, owner_id, state, purpose="connect",
                           account_hint="", ttl_seconds=600) -> None:
        """Persist one single-use OAuth state with its expiry.

        Expired rows are swept here: the table only ever holds in-flight
        connections, so it cannot grow without a cron of its own.
        """
        self.init_schema()
        now = now_iso()
        with self._write() as conn:
            conn.execute("DELETE FROM youtube_oauth_states WHERE expires_at <= ?", (now,))
            conn.execute(
                """INSERT INTO youtube_oauth_states
                   (state, owner_id, purpose, account_hint, created_at, expires_at)
                   VALUES (?,?,?,?,?,?)""",
                (str(state), owner_id or "", str(purpose or "connect"),
                 account_hint or None, now, _plus_seconds(now, ttl_seconds)))

    def consume_oauth_state(self, state):
        """The state row, deleted in the same transaction, or None.

        Single use is the point: a replayed callback (a refresh, a shared URL, a
        second tab) finds nothing and is refused.
        """
        self.init_schema()
        text = str(state or "").strip()
        if not text:
            return None
        now = now_iso()
        with self._write() as conn:
            row = conn.execute(
                "SELECT * FROM youtube_oauth_states WHERE state = ?", (text,)).fetchone()
            conn.execute("DELETE FROM youtube_oauth_states WHERE state = ?", (text,))
            if row is None:
                return None
            expires = row["expires_at"] or ""
            if expires <= now:
                return None
            return dict(row)

    def list_youtube_accounts(self, owner_id: str = "") -> list:
        self.init_schema()
        with self._read() as conn:
            rows = conn.execute(
                "SELECT * FROM youtube_accounts WHERE owner_id = ? "
                "ORDER BY connected_at ASC", (owner_id or "",)).fetchall()
            return [dict(row) for row in rows]

    def get_youtube_account(self, account_id: str, owner_id: str = None):
        """One account, optionally scoped to its owner (the API's reads are)."""
        self.init_schema()
        if not account_id:
            return None
        with self._read() as conn:
            row = conn.execute("SELECT * FROM youtube_accounts WHERE id = ?",
                               (str(account_id),)).fetchone()
            if row is None:
                return None
            if owner_id is not None and (row["owner_id"] or "") != (owner_id or ""):
                return None
            return dict(row)

    def get_youtube_account_by_channel(self, owner_id: str, channel_id: str):
        self.init_schema()
        with self._read() as conn:
            row = conn.execute(
                "SELECT * FROM youtube_accounts WHERE owner_id = ? AND channel_id = ?",
                (owner_id or "", str(channel_id or ""))).fetchone()
            return dict(row) if row else None

    def upsert_youtube_account(self, *, owner_id, channel_id, channel_title, scopes,
                               refresh_token_enc, access_token_enc,
                               access_token_expires_at, status, last_error=None,
                               account_id=None) -> dict:
        """Store a (re)connected channel, updating instead of duplicating.

        Matching order: the account named by the OAuth state (a reconnect of a
        known row), then the same channel of the same owner, then a new row.
        A NULL ``refresh_token_enc`` keeps the stored one, because Google omits
        the refresh token when consent was already given.
        """
        self.init_schema()
        now = now_iso()
        owner_id = owner_id or ""
        with self._write() as conn:
            existing = None
            if account_id:
                existing = conn.execute(
                    "SELECT * FROM youtube_accounts WHERE id = ? AND owner_id = ?",
                    (str(account_id), owner_id)).fetchone()
            if existing is None:
                existing = conn.execute(
                    "SELECT * FROM youtube_accounts WHERE owner_id = ? AND channel_id = ?",
                    (owner_id, str(channel_id))).fetchone()
            if existing is not None:
                conn.execute(
                    """UPDATE youtube_accounts
                       SET channel_id = ?, channel_title = ?, scopes = ?, status = ?,
                           refresh_token_enc = COALESCE(?, refresh_token_enc),
                           access_token_enc = ?, access_token_expires_at = ?,
                           last_error = ?, updated_at = ?
                       WHERE id = ?""",
                    (str(channel_id), channel_title or "", scopes or "",
                     status or "CONNECTED", refresh_token_enc, access_token_enc,
                     access_token_expires_at, last_error, now, existing["id"]))
                row_id = existing["id"]
            else:
                row_id = new_id()
                conn.execute(
                    """INSERT INTO youtube_accounts
                       (id, owner_id, platform, channel_id, channel_title, scopes,
                        status, refresh_token_enc, access_token_enc,
                        access_token_expires_at, last_error, connected_at, updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (row_id, owner_id, "youtube", str(channel_id), channel_title or "",
                     scopes or "", status or "CONNECTED", refresh_token_enc,
                     access_token_enc, access_token_expires_at, last_error, now, now))
            row = conn.execute("SELECT * FROM youtube_accounts WHERE id = ?",
                               (row_id,)).fetchone()
            return dict(row) if row else {}

    def update_youtube_account_tokens(self, account_id: str, *, access_token_enc,
                                      access_token_expires_at) -> bool:
        now = now_iso()
        with self._write() as conn:
            cursor = conn.execute(
                """UPDATE youtube_accounts
                   SET access_token_enc = ?, access_token_expires_at = ?,
                       status = 'CONNECTED', last_error = NULL, updated_at = ?
                   WHERE id = ?""",
                (access_token_enc, access_token_expires_at, now, str(account_id)))
            return cursor.rowcount == 1

    def mark_youtube_account_status(self, account_id: str, status: str,
                                    last_error: str = None) -> bool:
        """Record that a channel needs reconnecting (or is fine again)."""
        now = now_iso()
        with self._write() as conn:
            cursor = conn.execute(
                "UPDATE youtube_accounts SET status = ?, last_error = ?, updated_at = ? "
                "WHERE id = ?", (str(status), last_error, now, str(account_id)))
            return cursor.rowcount == 1

    def delete_youtube_account(self, account_id: str, owner_id: str = "") -> bool:
        """Remove the account and its credentials; existing targets then fail.

        Deleting does not touch publish jobs: a queued destination whose account
        is gone fails visibly with ``provider_not_configured`` (nothing sent)
        rather than silently uploading as somebody else.
        """
        self.init_schema()
        with self._write() as conn:
            cursor = conn.execute(
                "DELETE FROM youtube_accounts WHERE id = ? AND owner_id = ?",
                (str(account_id), owner_id or ""))
            return cursor.rowcount == 1

    # --- internals ---------------------------------------------------------
    def _owned_job(self, conn, publish_job_id, owner_id):
        row = conn.execute("SELECT * FROM publishing_jobs WHERE id = ?",
                           (publish_job_id,)).fetchone()
        if row is None or (row["owner_id"] or "") != (owner_id or ""):
            raise NotFound("Publish job not found")
        return row

    def _close_attempt(self, conn, target_id, attempt_no, status, now, *,
                       error_class=None, error_message=None, provider_request_id=None):
        started = conn.execute(
            "SELECT started_at FROM publishing_attempts WHERE target_id = ? "
            "AND attempt_no = ? AND status = ?",
            (target_id, int(attempt_no), ATTEMPT_RUNNING)).fetchone()
        duration = None
        if started and started["started_at"]:
            from .models import parse_iso
            began = parse_iso(started["started_at"])
            ended = parse_iso(now)
            if began and ended:
                duration = int(max(0, (ended - began).total_seconds() * 1000))
        conn.execute(
            """UPDATE publishing_attempts
               SET status = ?, finished_at = ?, duration_ms = ?, error_class = ?,
                   error_message = ?, provider_request_id = ?
               WHERE target_id = ? AND attempt_no = ? AND status = ?""",
            (status, now, duration, error_class,
             errors.safe_message(error_message) if error_message else None,
             provider_request_id, target_id, int(attempt_no), ATTEMPT_RUNNING))

    def _rollup(self, conn, publish_job_id: str, now: str) -> None:
        """Derive the job's status from its destinations."""
        rows = conn.execute(
            "SELECT status FROM publishing_targets WHERE publish_job_id = ?",
            (publish_job_id,)).fetchall()
        statuses = [row["status"] for row in rows]
        if not statuses:
            return
        published = statuses.count(TARGET_PUBLISHED)
        failed = statuses.count(TARGET_FAILED)
        cancelled = statuses.count(TARGET_CANCELLED)
        uncertain = statuses.count(TARGET_UNCERTAIN)
        active = len(statuses) - published - failed - cancelled - uncertain
        if active:
            status = JOB_RUNNING if TARGET_PROCESSING in statuses else JOB_QUEUED
        elif uncertain:
            # Never reported as completed or failed: something may be public
            # and nobody has confirmed it.
            status = JOB_UNCERTAIN
        elif published == len(statuses):
            status = JOB_COMPLETED
        elif published:
            status = JOB_PARTIALLY_COMPLETED
        elif cancelled == len(statuses):
            status = JOB_CANCELLED
        else:
            status = JOB_FAILED
        conn.execute("UPDATE publishing_jobs SET status = ?, updated_at = ? WHERE id = ?",
                     (status, now, publish_job_id))

    def _payload(self, conn, job_row, *, include_attempts: bool = False) -> dict:
        job = dict(job_row)
        targets = conn.execute(
            "SELECT * FROM publishing_targets WHERE publish_job_id = ? "
            "ORDER BY created_at ASC, platform ASC", (job["id"],)).fetchall()
        job["targets"] = [dict(row) for row in targets]
        if include_attempts and job["targets"]:
            # The audit trail of every destination, in one read. Only the detail
            # view asks for it: a listing of 100 jobs does not need 100 of these.
            rows = conn.execute(
                "SELECT * FROM publishing_attempts WHERE publish_job_id = ? "
                "ORDER BY attempt_no ASC", (job["id"],)).fetchall()
            history = {}
            for row in rows:
                history.setdefault(row["target_id"], []).append(dict(row))
            for target in job["targets"]:
                target["attempts_history"] = history.get(target["id"], [])[-20:]
        # Never hand a path to a caller: staging_dir/staging_file are internal.
        job.pop("staging_dir", None)
        job.pop("staging_file", None)
        return job


def _plus_seconds(iso_text: str, seconds: float) -> str:
    """``iso_text`` shifted by ``seconds`` (negative allowed), ISO UTC."""
    from .models import parse_iso, to_iso, now_utc
    from datetime import timedelta
    base = parse_iso(iso_text) if iso_text else None
    if base is None:
        base = now_utc()
    return to_iso(base + timedelta(seconds=float(seconds)))
