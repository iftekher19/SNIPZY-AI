"""Durable state snapshots stay small and preserve progressive clip events."""
import json

import job_state


def test_pipeline_state_records_stages_and_partial_clips(tmp_path):
    state = job_state.initialize(str(tmp_path), "job-1")
    assert state["state"] == "QUEUED"

    state = job_state.stage_event(str(tmp_path), {
        "stage": "transcription_total", "at": "2026-01-01T00:00:00Z"})
    assert state["state"] == "PROCESSING"
    assert state["stage"] == "transcription_total"

    state = job_state.clip_ready(str(tmp_path), 0, "clip_1.mp4")
    assert state["state"] == "PARTIALLY_COMPLETED"
    assert state["completed_clips"] == 1

    # Replaying a ready marker is idempotent.
    state = job_state.clip_ready(str(tmp_path), 0, "clip_1.mp4")
    assert state["completed_clips"] == 1
    assert len([event for event in state["events"] if event["type"] == "clip_ready"]) == 1

    state = job_state.set_state(str(tmp_path), "FAILED", error="later stage failed")
    loaded = json.loads((tmp_path / job_state.STATE_FILE).read_text(encoding="utf-8"))
    assert loaded["state"] == "FAILED"
    assert loaded["ready_files"] == {"0": "clip_1.mp4"}
    assert loaded == state


def test_pipeline_state_bounds_event_history(tmp_path):
    job_state.initialize(str(tmp_path), "job-2")
    for index in range(job_state._MAX_EVENTS + 20):
        job_state.stage_event(str(tmp_path), {
            "stage": f"stage_{index}", "at": "2026-01-01T00:00:00Z"})
    assert len(job_state.read(str(tmp_path))["events"]) == job_state._MAX_EVENTS


def test_cancelled_state_preserves_ready_clips_and_closes_active_stage(tmp_path):
    job_state.initialize(str(tmp_path), "job-3")
    job_state.stage_event(str(tmp_path), {
        "stage": "clip_render_1", "at": "2026-01-01T00:00:00Z"})
    job_state.clip_ready(str(tmp_path), 0, "clip_1.mp4")

    state = job_state.set_state(str(tmp_path), "CANCELLED")

    assert state["state"] == "CANCELLED"
    assert state["ready_files"] == {"0": "clip_1.mp4"}
    assert state["active_stages"] == []
    assert state["stage"] == "cancelled"
