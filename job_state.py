"""Atomic, bounded job state snapshots for status polling and restart recovery."""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone

from jsonfile import write_json_atomic

STATE_FILE = ".job_state.json"
_LOCK = threading.RLock()
_MAX_EVENTS = 200


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z")


def _lock():
    return _LOCK


def read(directory):
    path = os.path.join(directory, STATE_FILE)
    try:
        with open(path, encoding="utf-8") as source:
            payload = json.load(source)
        return payload if isinstance(payload, dict) and payload.get("schema") == 1 else None
    except (OSError, ValueError):
        return None


def _update(directory, mutate):
    path = os.path.join(directory, STATE_FILE)
    with _lock():
        current = read(directory) or {
            "schema": 1, "state": "QUEUED", "stage": "queued",
            "created_at": _now(), "events": [], "ready_files": {},
        }
        mutate(current)
        current["updated_at"] = _now()
        current["events"] = (current.get("events") or [])[-_MAX_EVENTS:]
        write_json_atomic(path, current, ensure_ascii=False)
        return current


def initialize(directory, job_id):
    def apply(state):
        if state.get("job_id") == job_id and state.get("state") not in ("FAILED", "CANCELLED"):
            return
        now = _now()
        state.update({
            "schema": 1, "job_id": str(job_id),
            "state": "QUEUED", "stage": "queued", "created_at": now,
            "updated_at": now, "ready_files": {}, "completed_clips": 0,
            "events": [{"type": "state", "state": "QUEUED", "at": now}],
            "error": None,
        })
    return _update(directory, apply)


def set_state(directory, state_name, *, error=None):
    state_name = str(state_name).upper()
    if state_name not in {"QUEUED", "PROCESSING", "PARTIALLY_COMPLETED",
                          "COMPLETED", "FAILED", "CANCELLED"}:
        raise ValueError("unknown job state")

    def apply(state):
        state["state"] = state_name
        state["error"] = error
        if state_name in ("COMPLETED", "FAILED", "CANCELLED"):
            state["stage"] = state_name.lower()
            state["stage_started_at"] = None
            state["active_stages"] = []
            state["finished_at"] = _now()
        state.setdefault("events", []).append({"type": "state", "state": state_name,
                                               "at": _now()})
    return _update(directory, apply)


def retry(directory):
    """Start a fresh attempt after the previous attempt's temp outputs were cleaned."""
    def apply(state):
        state.update({"state": "QUEUED", "stage": "queued",
                      "stage_started_at": None, "active_stages": [],
                      "error": None, "ready_files": {}, "completed_clips": 0})
        state.setdefault("events", []).append({"type": "state", "state": "QUEUED",
                                               "at": _now(), "reason": "retry"})
    return _update(directory, apply)


def stage_event(directory, event):
    if not isinstance(event, dict) or event.get("stage") is None:
        return read(directory)
    normalized = {key: event[key] for key in ("stage", "at", "duration_s", "status", "error")
                  if key in event}
    event_type = "stage_end" if "duration_s" in normalized else "stage_start"

    def apply(state):
        active = state.setdefault("active_stages", [])
        if event_type == "stage_start":
            state["stage"] = str(normalized["stage"])
            started_at = normalized.get("at") or _now()
            active.append({"stage": str(normalized["stage"]), "at": started_at})
            state["stage_started_at"] = started_at
            if state.get("state") not in ("PARTIALLY_COMPLETED", "COMPLETED", "FAILED", "CANCELLED"):
                state["state"] = "PROCESSING"
        else:
            stage_name = str(normalized["stage"])
            for index in range(len(active) - 1, -1, -1):
                item_stage = active[index].get("stage") if isinstance(active[index], dict) else active[index]
                if item_stage == stage_name:
                    del active[index]
                    break
            last = active[-1] if active else None
            state["stage"] = (last.get("stage") if isinstance(last, dict) else last) or "between_stages"
            state["stage_started_at"] = (last.get("at") if isinstance(last, dict) else None)
        state.setdefault("events", []).append({"type": event_type, **normalized})
    return _update(directory, apply)


def progress(directory, stage, percent):
    """How far the active stage is, for the status poll.

    Only the percentage is stored, not per-byte history: the snapshot is
    rewritten on every poll and read whole by the dashboard.
    """
    def apply(state):
        try:
            value = max(0, min(100, int(percent)))
        except (TypeError, ValueError):
            return
        state["progress"] = {"stage": str(stage), "percent": value, "at": _now()}
    return _update(directory, apply)


def clip_ready(directory, index, filename):
    def apply(state):
        ready = state.setdefault("ready_files", {})
        key = str(int(index))
        if ready.get(key) == filename:
            return
        ready[key] = os.path.basename(filename)
        state["completed_clips"] = len(ready)
        if state.get("state") not in ("COMPLETED", "FAILED", "CANCELLED"):
            state["state"] = "PARTIALLY_COMPLETED"
        state.setdefault("events", []).append({
            "type": "clip_ready", "index": int(index),
            "filename": os.path.basename(filename), "at": _now(),
        })
    return _update(directory, apply)

