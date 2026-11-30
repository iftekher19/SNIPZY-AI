"""The operations view: what each job is doing, where its source is, its ETA,
and the cancel / remove controls.

The view exists because the answers were all on disk and in the worker's head:
which job is holding a slot, how long the rest will take, and where a URL job's
download actually landed (output/{job_id}/, not the upload folder).
"""
import json

import pytest

import job_state

app = pytest.importorskip("app")
from fastapi.testclient import TestClient

JOB_ID = "11111111-2222-4333-8444-555555555555"
YOUTUBE = "https://www.youtube.com/watch?v=XYD0JaOny7M"


@pytest.fixture
def env(tmp_path, monkeypatch):
    out = tmp_path / "output"
    uploads = tmp_path / "uploads"
    out.mkdir()
    uploads.mkdir()
    monkeypatch.setattr(app, "OUTPUT_DIR", str(out))
    monkeypatch.setattr(app, "UPLOAD_DIR", str(uploads))
    app.jobs.pop(JOB_ID, None)
    yield out, uploads
    app.jobs.pop(JOB_ID, None)


def _rendering_job(out, planned=3):
    """A job mid-render: two clips left, one 120 s clip already measured."""
    job_dir = out / JOB_ID
    job_dir.mkdir()
    (job_dir / "youtube_video.mp4").write_bytes(b"x" * 2048)
    (job_dir / "youtube_video_metadata.json").write_text(
        json.dumps({"source_video": "youtube_video.mp4", "shorts": []}), encoding="utf-8")
    job_state.initialize(str(job_dir), JOB_ID)
    job_state.stage_event(str(job_dir), {"stage": "youtube_download",
                                         "at": "2026-01-01T00:00:00Z"})
    job_state.stage_event(str(job_dir), {"stage": "clip_render_1",
                                         "at": "2026-01-01T00:01:00Z"})
    job_state.clip_ready(str(job_dir), 0, "clip_1.mp4")
    job_state.stage_event(str(job_dir), {"stage": "clip_render_1",
                                         "at": "2026-01-01T00:03:00Z", "duration_s": 120})
    app.jobs[JOB_ID] = {
        "status": "processing",
        "logs": [f"🔥 Found {planned} clips!"],
        "output_dir": str(job_dir),
        "pipeline_state": job_state.read(str(job_dir)),
        "cmd": ["python", "-u", "main.py", "-u", YOUTUBE, "--keep-original"],
    }
    return job_dir


def _row(client):
    response = client.get("/api/admin/jobs")
    assert response.status_code == 200
    body = response.json()
    return body, next(row for row in body["jobs"] if row["job_id"] == JOB_ID)


def test_a_url_job_says_where_its_download_is_and_how_long_it_has_left(env):
    out, _ = env
    _rendering_job(out)

    body, row = _row(TestClient(app.app))

    assert row["status"] == "processing"
    assert row["source"]["kind"] == "url"
    assert row["source"]["url"] == YOUTUBE
    assert row["source"]["path"].endswith("youtube_video.mp4")
    assert row["source"]["exists"] is True
    assert row["source"]["bytes"] == 2048
    assert row["clips_ready"] == 1
    assert row["clips_planned"] == 3
    # One finished clip measured at 120 s, two renders to go.
    assert 230 <= row["eta_seconds"] <= 250
    assert row["eta_is_estimate"] is True
    assert body["summary"]["running"] == 1


def test_remove_refuses_a_job_that_is_still_running(env):
    out, _ = env
    job_dir = _rendering_job(out)
    client = TestClient(app.app)

    refused = client.delete(f"/api/admin/jobs/{JOB_ID}")

    assert refused.status_code == 409
    assert job_dir.exists()


def test_remove_deletes_a_finished_job_and_its_files(env):
    out, _ = env
    job_dir = _rendering_job(out)
    app.jobs[JOB_ID]["status"] = "completed"
    client = TestClient(app.app)

    response = client.delete(f"/api/admin/jobs/{JOB_ID}")

    assert response.status_code == 200
    assert response.json()["deleted"] is True
    assert response.json()["freed_bytes"] >= 2048
    assert not job_dir.exists()
    assert JOB_ID not in app.jobs


def test_a_cancelled_job_left_on_disk_is_listed_and_removable(env):
    """No metadata, no manifest: the dir a cancel leaves behind is the one an
    operator most wants to clean up, and it used to be invisible."""
    out, _ = env
    job_dir = out / JOB_ID
    job_dir.mkdir()
    job_state.initialize(str(job_dir), JOB_ID)
    job_state.set_state(str(job_dir), "CANCELLED")
    client = TestClient(app.app)

    _, row = _row(client)
    assert row["status"] == "cancelled"
    assert row["eta_seconds"] is None

    assert client.delete(f"/api/admin/jobs/{JOB_ID}").status_code == 200
    assert not job_dir.exists()


def test_an_upload_job_points_at_the_uploaded_file(env):
    out, uploads = env
    job_dir = out / JOB_ID
    job_dir.mkdir()
    uploaded = uploads / f"{JOB_ID}_myvideo.mp4"
    uploaded.write_bytes(b"y" * 512)
    app.jobs[JOB_ID] = {"status": "processing", "logs": [], "output_dir": str(job_dir),
                        "cmd": ["python", "-u", "main.py", "-i", str(uploaded)]}

    _, row = _row(TestClient(app.app))

    assert row["source"]["kind"] == "upload"
    assert row["source"]["path"] == str(uploaded)
    assert row["source"]["bytes"] == 512


def test_a_job_without_its_source_yet_says_so(env):
    out, _ = env
    job_dir = out / JOB_ID
    job_dir.mkdir()
    app.jobs[JOB_ID] = {"status": "queued", "logs": [], "output_dir": str(job_dir),
                        "cmd": ["python", "-u", "main.py", "-u", YOUTUBE]}

    _, row = _row(TestClient(app.app))

    assert row["source"]["exists"] is False
    assert row["source"]["rel"] is None
    # Not in this worker's heap in the test, so no position: the ETA is still
    # there, from the typical job duration.
    assert row["starts_in_seconds"] is None
    assert row["eta_seconds"] is not None


def test_the_unknown_job_is_404():
    client = TestClient(app.app)
    assert client.delete("/api/admin/jobs/not-a-uuid").status_code == 404
    assert client.delete(
        "/api/admin/jobs/99999999-2222-4333-8444-555555555555").status_code == 404
