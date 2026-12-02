"""Publishing jobs: persistence, per-platform targets, ownership, idempotency."""
import json

import pytest

from publishing import config as publish_config
from publishing.db import PublishStore
from publishing.errors import NotApprovable, ValidationError
from publishing.media import MediaResolver
from publishing.service import Caller, PublishingService

JOB_ID = "3c7d9f01-8b2e-4a6f-9d10-5e4b3a2c1d0e"
BASE = "Clip"


def _job_dir(output, *, approved=True, clips=None):
    job_dir = output / JOB_ID
    job_dir.mkdir(parents=True)
    clips = clips if clips is not None else [{
        "render_index": 0,
        "approval_status": "APPROVED" if approved else "PENDING",
        "title": "From metadata",
        "description": "From metadata too",
        "video_url": f"/videos/{JOB_ID}/{BASE}_clip_1.mp4",
    }]
    (job_dir / f"{BASE}_metadata.json").write_text(
        json.dumps({"shorts": clips}), encoding="utf-8")
    (job_dir / f"{BASE}_clip_1.mp4").write_bytes(b"clip-bytes")
    return job_dir


@pytest.fixture
def service(tmp_path):
    output = tmp_path / "output"
    output.mkdir()
    config = publish_config.PublishConfig(
        database_url="sqlite:///" + str(tmp_path / "publish.db").replace("\\", "/"),
        staging_dir=str(tmp_path / "staging"),
        max_attempts=3,
    )
    store = PublishStore(config.database_url)
    built = PublishingService(store, MediaResolver(str(output), config.staging_dir), config)
    built.ensure_ready()
    return built, output


def _create(service, **overrides):
    payload = dict(caller=Caller(), job_id=JOB_ID, clip_index=0,
                   platforms=["tiktok"], title=None, description=None,
                   scheduled_at=None, timezone="UTC", profile="snipzy",
                   idempotency_key=None)
    payload.update(overrides)
    return service.create(**payload)


def test_creation_persists_the_job_and_its_targets(service):
    svc, _output = service
    _job_dir(_output)
    job, created = _create(svc, platforms=["tiktok", "youtube"])

    assert created is True
    assert job["status"] == "QUEUED"
    assert {t["platform"] for t in job["targets"]} == {"tiktok", "youtube"}
    assert all(t["status"] == "PENDING" for t in job["targets"])
    assert all(t["attempts"] == 0 for t in job["targets"])
    assert job["title"] == "From metadata"
    assert job["description"] == "From metadata too"
    assert job["owner_id"] == ""

    # A restart must find it: a second store over the same file sees the rows.
    reopened = PublishStore(svc.store.database_url)
    again = reopened.get_job(job["id"])
    assert again is not None and len(again["targets"]) == 2


def test_a_clip_can_go_to_several_platforms_with_independent_state(service):
    svc, _output = service
    _job_dir(_output)
    job, _ = _create(svc, platforms=["tiktok", "instagram", "youtube"])
    targets = {t["platform"]: t for t in job["targets"]}

    first = targets["tiktok"]
    claim = svc.store.claim_next_target("worker-a", 60)
    assert claim["target"]["id"] == first["id"]

    svc.store.finish_target(target_id=first["id"], worker_id="worker-a", ok=True,
                            published_url="https://tiktok.example/v/1")
    refreshed = svc.get(job["id"], Caller())
    by_platform = {t["platform"]: t for t in refreshed["targets"]}
    assert by_platform["tiktok"]["status"] == "PUBLISHED"
    assert by_platform["instagram"]["status"] == "PENDING"
    assert by_platform["youtube"]["status"] == "PENDING"
    assert refreshed["status"] == "QUEUED"


def test_ownership_scopes_every_read(service):
    svc, _output = service
    _job_dir(_output)
    job, _ = _create(svc, caller=Caller(owner_id="alice"))

    from publishing.db import NotFound
    with pytest.raises(NotFound):
        svc.get(job["id"], Caller(owner_id="bob"))
    assert svc.store.get_job(job["id"], "bob") is None
    jobs, total = svc.store.list_jobs("bob")
    assert jobs == [] and total == 0
    assert svc.get(job["id"], Caller(owner_id="alice"))["id"] == job["id"]


def test_retry_and_cancel_are_owner_scoped(service):
    svc, _output = service
    _job_dir(_output)
    job, _ = _create(svc, caller=Caller(owner_id="alice"))
    target = job["targets"][0]
    svc.store.claim_next_target("w", 60)
    svc.store.finish_target(target_id=target["id"], worker_id="w", ok=False,
                            error_class="provider_rejected", error_message="nope",
                            retryable=False)

    from publishing.db import NotFound
    with pytest.raises(NotFound):
        svc.cancel(job["id"], Caller(owner_id="bob"))
    with pytest.raises(NotFound):
        svc.retry(job["id"], Caller(owner_id="bob"))


def test_unapproved_clip_cannot_be_published(service):
    svc, _output = service
    _job_dir(_output, approved=False)
    with pytest.raises(NotApprovable):
        _create(svc)
    jobs, total = svc.store.list_jobs("")
    assert jobs == [] and total == 0


def test_idempotent_replay_returns_the_same_job(service):
    svc, _output = service
    _job_dir(_output)
    first, created = _create(svc, idempotency_key="request-0001-abcd")
    second, created_again = _create(svc, idempotency_key="request-0001-abcd")

    assert created is True and created_again is False
    assert first["id"] == second["id"]
    jobs, total = svc.store.list_jobs("")
    assert total == 1
    # The replay must not stage a second copy either.
    assert len(os_listdir(svc.resolver.staging_dir)) == 1


def os_listdir(path):
    import os
    return [name for name in os.listdir(path) if not name.startswith(".")]


def test_idempotency_is_scoped_per_owner(service):
    svc, _output = service
    _job_dir(_output)
    alice, _ = _create(svc, caller=Caller(owner_id="alice"), idempotency_key="key-00000001")
    bob, created = _create(svc, caller=Caller(owner_id="bob"), idempotency_key="key-00000001")
    assert created is True
    assert alice["id"] != bob["id"]


@pytest.mark.parametrize("overrides", [
    {"platforms": ["myspace"]},
    {"platforms": []},
    {"job_id": "../../etc/passwd"},
    {"job_id": "not-a-uuid"},
    {"clip_index": -1},
    {"scheduled_at": "yesterday"},
    {"scheduled_at": "2026-01-01T00:00:00Z"},          # in the past
    {"profile": "bad profile!"},
    {"idempotency_key": "short"},
    {"title": "x" * 201},
    {"description": "y" * 5001},
])
def test_invalid_requests_are_refused(service, overrides):
    svc, _output = service
    _job_dir(_output)
    with pytest.raises(ValidationError):
        _create(svc, **overrides)
    jobs, total = svc.store.list_jobs("")
    assert total == 0, "a refused request must not leave a job behind"


def test_scheduled_job_is_not_due_before_its_slot(service):
    from datetime import timedelta
    from publishing.models import now_utc, to_iso
    svc, _output = service
    _job_dir(_output)
    when = (now_utc() + timedelta(days=2)).replace(microsecond=0)
    job, _ = _create(svc, scheduled_at=to_iso(when))
    target = job["targets"][0]
    assert target["next_attempt_at"].startswith(to_iso(when)[:19])
    assert svc.store.claim_next_target("w", 60) is None


def test_naive_schedule_is_read_as_utc(service):
    from datetime import timedelta
    from publishing.models import now_utc
    svc, _output = service
    _job_dir(_output)
    naive = (now_utc() + timedelta(days=2)).replace(microsecond=0, tzinfo=None)
    job, _ = _create(svc, scheduled_at=naive.isoformat())
    assert job["targets"][0]["next_attempt_at"].startswith(naive.isoformat()[:19])


def test_job_status_rolls_up_from_the_targets(service):
    svc, _output = service
    _job_dir(_output)
    job, _ = _create(svc, platforms=["tiktok", "youtube"])
    by_platform = {t["platform"]: t["id"] for t in job["targets"]}

    svc.store.claim_next_target("w", 60)
    svc.store.finish_target(target_id=by_platform["tiktok"], worker_id="w", ok=True,
                            published_url="https://t.example/1")
    svc.store.claim_next_target("w", 60)
    svc.store.finish_target(target_id=by_platform["youtube"], worker_id="w", ok=False,
                            error_class="provider_rejected", error_message="no",
                            retryable=False)
    assert svc.get(job["id"], Caller())["status"] == "PARTIALLY_COMPLETED"


def test_completed_job_cannot_be_cancelled(service):
    svc, _output = service
    _job_dir(_output)
    job, _ = _create(svc)
    target = job["targets"][0]
    svc.store.claim_next_target("w", 60)
    svc.store.finish_target(target_id=target["id"], worker_id="w", ok=True)
    assert svc.get(job["id"], Caller())["status"] == "COMPLETED"
    from publishing.db import Conflict
    with pytest.raises(Conflict):
        svc.cancel(job["id"], Caller())


def test_retry_resets_a_failed_target(service):
    svc, _output = service
    _job_dir(_output)
    job, _ = _create(svc)
    target = job["targets"][0]
    svc.store.claim_next_target("w", 60)
    svc.store.finish_target(target_id=target["id"], worker_id="w", ok=False,
                            error_class="provider_unavailable", error_message="503",
                            retryable=False)
    assert svc.get(job["id"], Caller())["status"] == "FAILED"

    retried = svc.retry(job["id"], Caller())
    assert retried["status"] == "QUEUED"
    assert retried["targets"][0]["status"] == "PENDING"
    assert retried["targets"][0]["attempts"] == 0


def test_cancel_stops_pending_targets_and_forgets_them(service):
    svc, _output = service
    _job_dir(_output)
    job, _ = _create(svc, platforms=["tiktok", "youtube"])
    cancelled = svc.cancel(job["id"], Caller())
    assert cancelled["status"] == "CANCELLED"
    assert {t["status"] for t in cancelled["targets"]} == {"CANCELLED"}
    assert svc.store.claim_next_target("w", 60) is None


def test_listing_filters_and_paginates(service):
    svc, _output = service
    _job_dir(_output)
    for _ in range(3):
        _create(svc)
    page = svc.list(Caller(), limit=2, offset=0)
    assert page["total"] == 3 and len(page["jobs"]) == 2
    assert len(svc.list(Caller(), limit=2, offset=2)["jobs"]) == 1
    assert svc.list(Caller(), status="COMPLETED")["total"] == 0
    with pytest.raises(ValidationError):
        svc.list(Caller(), status="NOPE")


def test_staging_is_written_once_per_job(service):
    svc, _output = service
    _job_dir(_output)
    job, _ = _create(svc)
    staged = (svc.resolver.staging_dir, job["job_id"], str(job["render_index"]))
    import os
    directory = os.path.join(*staged)
    assert os.path.isfile(os.path.join(directory, f"{BASE}_clip_1.mp4"))


def test_created_job_hides_its_internal_paths(service):
    svc, _output = service
    _job_dir(_output)
    job, _ = _create(svc)
    assert "staging_dir" not in job and "staging_file" not in job
