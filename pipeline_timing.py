"""Small UTC-stamped wall-clock timers for the video processing pipeline."""
from __future__ import annotations

import json
import time
from contextlib import contextmanager
from datetime import datetime, timezone


def _utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z")


def skipped(name, reason):
    """Record an intentionally omitted stage without exposing user data."""
    print("PIPELINE_STAGE_SKIP " + json.dumps({
        "stage": str(name), "at": _utc_now(), "reason": str(reason),
    }, separators=(",", ":")), flush=True)


@contextmanager
def stage(name):
    """Log one non-sensitive stage's UTC boundaries and elapsed wall time."""
    started_at = _utc_now()
    started = time.perf_counter()
    print("PIPELINE_STAGE_START " + json.dumps({
        "stage": str(name), "at": started_at,
    }, separators=(",", ":")), flush=True)
    try:
        yield
    except BaseException as exc:
        elapsed = time.perf_counter() - started
        print("PIPELINE_STAGE_END " + json.dumps({
            "stage": str(name), "at": _utc_now(),
            "duration_s": round(elapsed, 3), "status": "error",
            "error": type(exc).__name__,
        }, separators=(",", ":")), flush=True)
        raise
    else:
        elapsed = time.perf_counter() - started
        print("PIPELINE_STAGE_END " + json.dumps({
            "stage": str(name), "at": _utc_now(),
            "duration_s": round(elapsed, 3), "status": "ok",
        }, separators=(",", ":")), flush=True)
