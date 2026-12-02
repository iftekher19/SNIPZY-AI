"""Identifiers, statuses and time helpers shared by the store, API and worker.

Timestamps are stored as fixed-width ISO-8601 UTC text
(``2026-11-30T09:41:02.123Z``). Two reasons: the column sorts correctly with a
plain text comparison, which is what the claim query needs, and PostgreSQL can
cast it with ``::timestamptz`` during a later migration. Never store a naive
local time here — "scheduled for 09:00" in a container on another TZ is a
different instant than the user meant.
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone

# --- identifiers -----------------------------------------------------------

# A render job id is the name of a directory under OUTPUT_DIR, so it is only
# ever an exact canonical UUID (same rule as app._JOB_ID_RE and worker.py's
# valid_job_id). Anything else is a traversal attempt, not a job.
JOB_ID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
PLATFORM_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
# An Upload-Post profile name is used by the vendor, not by our filesystem, but
# it still ends up in a URL/form field: keep it to a conservative charset.
PROFILE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
IDEMPOTENCY_RE = re.compile(r"^[A-Za-z0-9_.:-]{8,128}$")

# --- job status ------------------------------------------------------------
# Derived from the targets after every transition (PublishStore._rollup): a job
# is COMPLETED only when every destination published.
JOB_QUEUED = "QUEUED"
JOB_RUNNING = "RUNNING"
JOB_PARTIALLY_COMPLETED = "PARTIALLY_COMPLETED"
JOB_COMPLETED = "COMPLETED"
JOB_FAILED = "FAILED"
JOB_CANCELLED = "CANCELLED"
# A destination may already have reached the platform but the publisher never
# learned the answer (crash or network death between sending and the answer).
# The job says so instead of reporting a failure it cannot prove.
JOB_UNCERTAIN = "UNCERTAIN"

JOB_STATUSES = frozenset({
    JOB_QUEUED, JOB_RUNNING, JOB_PARTIALLY_COMPLETED,
    JOB_COMPLETED, JOB_FAILED, JOB_CANCELLED, JOB_UNCERTAIN,
})
JOB_TERMINAL_STATUSES = frozenset({JOB_COMPLETED, JOB_FAILED, JOB_CANCELLED})
# What a retry may restart: anything that finished with work outstanding, plus
# an uncertain destination the user has decided to publish again (which can
# duplicate a post that did land, hence the explicit call).
JOB_RETRYABLE_STATUSES = frozenset({JOB_FAILED, JOB_PARTIALLY_COMPLETED,
                                    JOB_CANCELLED, JOB_UNCERTAIN})

# --- target status ---------------------------------------------------------
TARGET_PENDING = "PENDING"          # never attempted (or scheduled for later)
TARGET_PROCESSING = "PROCESSING"    # claimed by a worker, lease held
TARGET_RETRY_WAIT = "RETRY_WAIT"    # failed transiently, next_attempt_at set
TARGET_PUBLISHED = "PUBLISHED"
TARGET_FAILED = "FAILED"            # permanent, or attempts exhausted
TARGET_CANCELLED = "CANCELLED"
# The upload may or may not have reached the platform. Never claimed again
# automatically: retrying could publish the same clip twice. It is resolved by
# reconciling with the provider, by the user's explicit retry, or by cancelling.
TARGET_UNCERTAIN = "UNCERTAIN"

TARGET_STATUSES = frozenset({
    TARGET_PENDING, TARGET_PROCESSING, TARGET_RETRY_WAIT,
    TARGET_PUBLISHED, TARGET_FAILED, TARGET_CANCELLED, TARGET_UNCERTAIN,
})
TARGET_CLAIMABLE = (TARGET_PENDING, TARGET_RETRY_WAIT)
TARGET_TERMINAL = frozenset({TARGET_PUBLISHED, TARGET_FAILED, TARGET_CANCELLED})

# --- dispatch state --------------------------------------------------------
# Where a destination got to before its worker died. Written and committed
# *before* the provider call, so a crash mid-upload leaves SENDING behind and
# the reclaim can tell "never sent" (safe to retry) from "may have been sent"
# (must not be retried blindly).
DISPATCH_NOT_SENT = "NOT_SENT"      # nothing left this process
DISPATCH_SENDING = "SENDING"        # request started; outcome unknown if we die
DISPATCH_ANSWERED = "ANSWERED"      # the provider answered (success or failure)
DISPATCH_UNCERTAIN = "UNCERTAIN"    # ambiguous by decision, not by crash

# --- attempt status --------------------------------------------------------
ATTEMPT_RUNNING = "RUNNING"
ATTEMPT_SUCCEEDED = "SUCCEEDED"
ATTEMPT_FAILED = "FAILED"
ATTEMPT_ABANDONED = "ABANDONED"     # lease lost / worker stopped / cancelled
ATTEMPT_UNCERTAIN = "UNCERTAIN"     # sent, but no answer was ever recorded

# --- validation limits -----------------------------------------------------
# Same numbers as the clip review editor (app.ClipReviewEdit), so a caption
# that can be saved can also be published.
TITLE_MAX = 200
DESCRIPTION_MAX = 5000
MAX_TARGETS_PER_JOB = 7           # social_platforms.PLATFORMS
MAX_SCHEDULE_AHEAD = timedelta(days=365)

_TS_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,6}))?"
                    r"(Z|[+-]\d{2}:?\d{2})?$")


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def to_iso(value: datetime) -> str:
    """Fixed-width UTC text, the storage format for every timestamp here."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def now_iso() -> str:
    return to_iso(now_utc())


def parse_iso(value):
    """ISO-8601 (with or without ``Z``/offset) to an aware UTC datetime, or None."""
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or not _TS_RE.match(text):
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00").replace(" ", "T"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def new_id() -> str:
    return str(uuid.uuid4())


def valid_job_id(job_id) -> bool:
    return isinstance(job_id, str) and bool(JOB_ID_RE.match(job_id))


def normalise_platforms(values):
    """Known platform names, lower-cased and de-duplicated, in the app's order.

    Imported lazily so this module stays importable without the pipeline; the
    order and the list itself come from ``social_platforms``, the one place the
    app keeps them.
    """
    import social_platforms
    return social_platforms.clean(values)
