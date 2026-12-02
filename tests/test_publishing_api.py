"""``/api/publishing`` over HTTP: creation, listing, retry, cancel, refusals.

The service under the router is replaced with one backed by a temporary
database and a temporary output directory, so nothing here touches the real
``output/.publishing`` or the network.
"""
import json

import pytest

app_module = pytest.importorskip("app")
from fastapi.testclient import TestClient          # noqa: E402

from publishing import config as publish_config     # noqa: E402
from publishing import router as publishing_router  # noqa: E402
from publishing.db import PublishStore              # noqa: E402
from publishing.media import MediaResolver          # noqa: E402
from publishing.service import PublishingService    # noqa: E402

JOB_ID = "d4e5f6a7-b809-4c1d-8e2f-3a4b5c6d7e8f"
BASE = "HTTP Clip"
URL = "/api/publishing/jobs"


def _write_job(output, *, approved=True, files=True):
    job_dir = output / JOB_ID
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / f"{BASE}_metadata.json").write_text(json.dumps({"shorts": [{
        "render_index": 0,
        "approval_status": "APPROVED" if approved else "PENDING",
        "title": "HTTP title",
        "description": "HTTP description",
        "video_url": f"/videos/{JOB_ID}/{BASE}_clip_1.mp4",
    }]}), encoding="utf-8")
    clip = job_dir / f"{BASE}_clip_1.mp4"
    if files:
        clip.write_bytes(b"clip-bytes")
    elif clip.exists():
        clip.unlink()
    return job_dir


@pytest.fixture
def api(tmp_path):
    output = tmp_path / "output"
    output.mkdir()
    config = publish_config.PublishConfig(
        database_url="sqlite:///" + str(tmp_path / "publish.db").replace("\\", "/"),
        staging_dir=str(tmp_path / "staging"),
        max_attempts=3,
    )
    service = PublishingService(
        PublishStore(config.database_url),
        MediaResolver(str(output), config.staging_dir),
        config,
    )
    service.ensure_ready()
    _write_job(output)
    publishing_router._RUNTIME["service"] = service
    try:
        yield TestClient(app_module.app), service, output
    finally:
        publishing_router._RUNTIME["service"] = None


def _payload(**overrides):
    body = {"job_id": JOB_ID, "clip_index": 0, "platforms": ["tiktok", "youtube"]}
    body.update(overrides)
    return body


def test_create_returns_201_and_the_job(api):
    client, _service, _output = api
    response = client.post(URL, json=_payload())
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["created"] is True
    job = body["job"]
    assert job["status"] == "QUEUED"
    assert {t["platform"] for t in job["targets"]} == {"tiktok", "youtube"}
    assert job["title"] == "HTTP title"


def test_get_lists_and_reads_one(api):
    client, _service, _output = api
    job_id = client.post(URL, json=_payload()).json()["job"]["id"]

    listing = client.get(URL).json()
    assert listing["total"] == 1 and len(listing["jobs"]) == 1
    assert listing["jobs"][0]["id"] == job_id

    one = client.get(f"{URL}/{job_id}")
    assert one.status_code == 200
    assert one.json()["job"]["clip_index"] == 0
    assert client.get(f"{URL}/{job_id}").json()["job"]["id"] == job_id


def test_unknown_job_is_404(api):
    client, _service, _output = api
    assert client.get(f"{URL}/" + "0" * 8 + "-0000-0000-0000-" + "0" * 12).status_code == 404


def test_idempotency_key_replays_instead_of_duplicating(api):
    client, _service, _output = api
    first = client.post(URL, json=_payload(), headers={"Idempotency-Key": "client-key-123"})
    assert first.status_code == 201
    replay = client.post(URL, json=_payload(), headers={"Idempotency-Key": "client-key-123"})
    assert replay.status_code == 200
    assert replay.json()["created"] is False
    assert replay.json()["job"]["id"] == first.json()["job"]["id"]
    assert client.get(URL).json()["total"] == 1


def test_unapproved_clip_is_409(api):
    client, _service, output = api
    _write_job(output, approved=False)
    response = client.post(URL, json=_payload())
    assert response.status_code == 409
    assert "approve" in response.json()["detail"].lower()


def test_missing_media_is_404(api):
    client, _service, output = api
    _write_job(output, files=False)
    response = client.post(URL, json=_payload())
    assert response.status_code == 404


@pytest.mark.parametrize("body", [
    {"platforms": ["myspace"]},
    {"platforms": []},
    {"job_id": "not-a-uuid"},
    {"job_id": "../../etc/passwd"},
    {"clip_index": -1},
    {"scheduled_at": "2020-01-01T00:00:00Z"},
    {"profile": "bad profile"},
    {"title": "x" * 201},
])
def test_invalid_bodies_are_refused(api, body):
    client, _service, _output = api
    response = client.post(URL, json=_payload(**body))
    assert response.status_code in (400, 422), response.text
    assert client.get(URL).json()["total"] == 0


def test_cancel_then_retry_resumes(api):
    client, service, _output = api
    job_id = client.post(URL, json=_payload(platforms=["tiktok"])).json()["job"]["id"]

    cancelled = client.post(f"{URL}/{job_id}/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json()["job"]["status"] == "CANCELLED"

    retried = client.post(f"{URL}/{job_id}/retry")
    assert retried.status_code == 200
    assert retried.json()["job"]["status"] == "QUEUED"
    assert retried.json()["job"]["targets"][0]["status"] == "PENDING"


def test_retry_with_nothing_failed_is_409(api):
    client, _service, _output = api
    response = client.post(URL, json=_payload(platforms=["tiktok"]))
    job_id = response.json()["job"]["id"]
    assert client.post(f"{URL}/{job_id}/retry").status_code == 409


def test_cancel_of_a_completed_job_is_409(api):
    client, service, _output = api
    job_id = client.post(URL, json=_payload(platforms=["tiktok"])).json()["job"]["id"]
    claim = service.store.claim_next_target("w", 60)
    service.store.finish_target(target_id=claim["target"]["id"], worker_id="w", ok=True)

    assert client.post(f"{URL}/{job_id}/cancel").status_code == 409


def test_capabilities_come_from_the_adapter(api, monkeypatch):
    client, _service, _output = api
    # Readiness reads the environment (and ``app`` loads ``.env``), so the test
    # hands the endpoint a bare config instead of depending on this machine.
    monkeypatch.setattr(publishing_router.publish_config, "load",
                        lambda: publish_config.PublishConfig())
    body = client.get("/api/publishing/platforms").json()
    assert {"tiktok", "youtube", "instagram"} <= set(body["platforms"])
    # Upload-Post stays the default; the direct YouTube adapter is the second
    # one, and its readiness is reported separately (no credentials here).
    assert body["adapters"] == ["upload_post", "youtube"]
    assert body["youtube"]["configured"] is False
    assert "YOUTUBE_CLIENT_ID" in body["youtube"]["missing"]
    assert "myspace" not in body["platforms"]


def test_captions_are_stored_per_destination(api):
    client, _service, _output = api
    response = client.post(URL, json=_payload(captions={
        "tiktok": {"title": "TikTok title", "description": "TikTok description"}}))
    assert response.status_code == 201, response.text
    job = response.json()["job"]
    targets = {t["platform"]: t for t in job["targets"]}
    assert targets["tiktok"]["title"] == "TikTok title"
    assert targets["tiktok"]["description"] == "TikTok description"
    assert targets["youtube"]["title"] is None, "no override means the job's caption"

    detail = client.get(f"{URL}/{job['id']}").json()["job"]
    assert all(t["attempts_history"] == [] for t in detail["targets"])


def test_a_caption_for_an_unselected_platform_is_refused(api):
    client, _service, _output = api
    response = client.post(URL, json=_payload(captions={"linkedin": {"title": "x"}}))
    assert response.status_code == 422, response.text
    assert client.get(URL).json()["total"] == 0


def test_publishable_clips_lists_approved_rendered_clips(api):
    client, _service, output = api
    body = client.get("/api/publishing/clips").json()
    assert body["supported"] is True
    assert len(body["clips"]) == 1
    clip = body["clips"][0]
    assert clip["job_id"] == JOB_ID and clip["clip_index"] == 0
    assert clip["video_url"].endswith("_clip_1.mp4")

    _write_job(output, approved=False)
    assert client.get("/api/publishing/clips").json()["clips"] == []


def test_unknown_actions_are_404(api):
    client, _service, _output = api
    missing = "1" * 8 + "-1111-1111-1111-" + "1" * 12
    assert client.post(f"{URL}/{missing}/cancel").status_code == 404
    assert client.post(f"{URL}/{missing}/retry").status_code == 404

