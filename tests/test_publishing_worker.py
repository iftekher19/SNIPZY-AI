"""The publisher worker: claiming, leases, retries, isolation, shutdown.

External providers never run here: every test injects an adapter whose
``publish`` returns a canned result (or raises), so nothing leaves the machine.
"""
import json
import os
from dataclasses import replace
from types import SimpleNamespace

import pytest

from publishing import config as publish_config
from publishing.adapters.base import PublishRequest, PublishResult
from publishing.adapters.upload_post import UploadPostAdapter
from publishing.db import PublishStore
from publishing.media import MediaResolver
from publishing.retry import retry_delay
from publishing.service import Caller, PublishingService
from publishing.worker import Publisher

JOB_ID = "b1c2d3e4-f506-4a7b-8c9d-0e1f2a3b4c5d"
BASE = "Worker Clip"


def _harness(tmp_path, **overrides):
    output = tmp_path / "output"
    output.mkdir(exist_ok=True)
    job_dir = output / JOB_ID
    job_dir.mkdir(exist_ok=True)
    (job_dir / f"{BASE}_metadata.json").write_text(json.dumps({"shorts": [{
        "render_index": 0,
        "approval_status": "APPROVED",
        "title": "A title",
        "description": "A description",
        "video_url": f"/videos/{JOB_ID}/{BASE}_clip_1.mp4",
    }]}), encoding="utf-8")
    (job_dir / f"{BASE}_clip_1.mp4").write_bytes(b"clip-bytes")

    settings = dict(
        database_url="sqlite:///" + str(tmp_path / "publish.db").replace("\\", "/"),
        staging_dir=str(tmp_path / "staging"),
        concurrency=2,
        lease_seconds=60,
        max_attempts=3,
        retry_base_seconds=5.0,
        retry_max_seconds=60.0,
        retry_jitter=0.0,
        poll_seconds=0.05,
        shutdown_grace_seconds=0.2,
        staging_retention_seconds=0,
    )
    settings.update(overrides)
    config = publish_config.PublishConfig(**settings)
    store = PublishStore(config.database_url)
    resolver = MediaResolver(str(output), config.staging_dir)
    service = PublishingService(store, resolver, config)
    service.ensure_ready()
    return SimpleNamespace(config=config, store=store, resolver=resolver,
                           service=service, output=output, job_dir=job_dir)


@pytest.fixture
def harness(tmp_path):
    return _harness(tmp_path)


def _job(harness, platforms=("tiktok",), **overrides):
    payload = dict(caller=Caller(), job_id=JOB_ID, clip_index=0,
                   platforms=list(platforms), title=None, description=None,
                   scheduled_at=None, timezone="UTC", profile="snipzy",
                   idempotency_key=None)
    payload.update(overrides)
    job, _created = harness.service.create(**payload)
    return job


def _publisher(harness, adapters, **overrides):
    config = replace(harness.config, **overrides)
    return Publisher(config, harness.store, harness.resolver, adapters,
                     worker_id="worker-1", log=lambda message: None)


class _SlowToMatchAdapter:
    """Claims the target, then stalls before the dispatch marker exists."""

    name = "slow"

    def __init__(self, gate):
        self.gate = gate
        self.requests = []

    def supports(self, platform):
        self.gate.wait(10)
        return True

    def publish(self, request):
        self.requests.append(request)
        return PublishResult.success()


class RecordingAdapter:
    """Canned outcomes per platform; records the requests it was given."""

    name = "recording"

    def __init__(self, outcomes=None, *, block=None):
        self.outcomes = dict(outcomes or {})
        self.block = block
        self.requests = []

    def supports(self, platform):
        return True

    def publish(self, request: PublishRequest) -> PublishResult:
        self.requests.append(request)
        if self.block is not None:
            self.block.wait(10)
        outcome = self.outcomes.get(request.platform)
        if isinstance(outcome, Exception):
            raise outcome
        if outcome is not None:
            return outcome
        return PublishResult.success(provider_request_id=f"req-{request.platform}",
                                     published_url="https://upload.example/post/1")


def _target(job_id, platform, store):
    job = store.get_job(job_id)
    return next(t for t in job["targets"] if t["platform"] == platform)


def test_tick_claims_and_publishes(harness):
    job = _job(harness)
    adapter = RecordingAdapter()
    publisher = _publisher(harness, [adapter])
    try:
        assert publisher.tick() == 1
        publisher.join(10)
    finally:
        publisher.shutdown()

    target = _target(job["id"], "tiktok", harness.store)
    assert target["status"] == "PUBLISHED"
    assert target["attempts"] == 1
    assert target["provider_request_id"] == "req-tiktok"
    assert target["published_url"] == "https://upload.example/post/1"
    assert target["error_class"] is None
    assert harness.store.get_job(job["id"])["status"] == "COMPLETED"

    attempts = harness.store.attempts_for(target["id"])
    assert [a["status"] for a in attempts] == ["SUCCEEDED"]
    assert attempts[0]["finished_at"]
    # The adapter got the staged copy, not the job directory listing.
    assert adapter.requests[0].video_path.startswith(harness.resolver.staging_dir)
    assert adapter.requests[0].profile == "snipzy"


def test_one_platform_failure_does_not_stop_another(harness):
    job = _job(harness, platforms=["tiktok", "instagram"])
    adapter = RecordingAdapter({
        "tiktok": PublishResult.success(published_url="https://t.example/1"),
        "instagram": PublishResult.failure(
            error_class="provider_rejected",
            error_message="caption too long", retryable=False),
    })
    publisher = _publisher(harness, [adapter])
    try:
        assert publisher.tick() == 2
        publisher.join(10)
    finally:
        publisher.shutdown()

    assert _target(job["id"], "tiktok", harness.store)["status"] == "PUBLISHED"
    broken = _target(job["id"], "instagram", harness.store)
    assert broken["status"] == "FAILED"
    assert broken["error_class"] == "provider_rejected"
    assert harness.store.get_job(job["id"])["status"] == "PARTIALLY_COMPLETED"


def test_transient_failure_schedules_a_retry(harness):
    job = _job(harness)
    adapter = RecordingAdapter({
        "tiktok": PublishResult.failure(error_class="provider_unavailable",
                                        error_message="HTTP 503", retryable=True),
    })
    publisher = _publisher(harness, [adapter])
    try:
        publisher.tick()
        publisher.join(10)
    finally:
        publisher.shutdown()

    target = _target(job["id"], "tiktok", harness.store)
    assert target["status"] == "RETRY_WAIT"
    assert target["attempts"] == 1
    assert target["next_attempt_at"] > target["created_at"]
    assert harness.store.get_job(job["id"])["status"] == "QUEUED"
    # Not due yet: a second tick must not publish early.
    assert harness.store.claim_next_target("worker-2", 60) is None
    assert [a["status"] for a in harness.store.attempts_for(target["id"])] == ["FAILED"]


def test_a_permanent_failure_is_not_retried(harness):
    job = _job(harness)
    adapter = RecordingAdapter({
        "tiktok": PublishResult.failure(error_class="provider_auth",
                                        error_message="401", retryable=False),
    })
    publisher = _publisher(harness, [adapter])
    try:
        publisher.tick()
        publisher.join(10)
    finally:
        publisher.shutdown()

    target = _target(job["id"], "tiktok", harness.store)
    assert target["status"] == "FAILED"
    assert target["next_attempt_at"] is None
    assert harness.store.get_job(job["id"])["status"] == "FAILED"


def test_attempts_are_capped_at_max_attempts(tmp_path):
    harness = _harness(tmp_path, max_attempts=2)
    job = _job(harness)
    target_id = _target(job["id"], "tiktok", harness.store)["id"]

    for expected in (1, 2):
        claim = harness.store.claim_next_target("worker-1", 60)
        assert claim["target"]["id"] == target_id
        assert claim["target"]["attempts"] == expected
        harness.store.finish_target(target_id=target_id, worker_id="worker-1", ok=False,
                                    error_class="provider_unavailable",
                                    error_message="503", retryable=True,
                                    retry_after_seconds=0)

    target = _target(job["id"], "tiktok", harness.store)
    assert target["attempts"] == 2
    assert target["status"] == "FAILED", "a retryable failure past the cap must fail"
    assert harness.store.claim_next_target("worker-1", 60) is None
    assert [a["status"] for a in harness.store.attempts_for(target_id)] == ["FAILED", "FAILED"]


def test_claim_is_exclusive(harness):
    _job(harness)
    assert harness.store.claim_next_target("worker-a", 60) is not None
    assert harness.store.claim_next_target("worker-b", 60) is None


def test_lease_expiry_hands_an_abandoned_target_back(harness):
    job = _job(harness)
    claim = harness.store.claim_next_target("dead-worker", 0)   # expires immediately
    assert claim is not None
    target_id = claim["target"]["id"]

    assert harness.store.reclaim_expired() == 1
    target = _target(job["id"], "tiktok", harness.store)
    assert target["status"] == "RETRY_WAIT"
    assert target["lease_owner"] is None
    assert target["error_class"] == "lease_expired"
    assert [a["status"] for a in harness.store.attempts_for(target_id)] == ["ABANDONED"]

    # And the retry is claimable again by another worker.
    again = harness.store.claim_next_target("worker-b", 60)
    assert again["target"]["id"] == target_id
    assert again["target"]["attempts"] == 2


def test_expired_lease_with_no_attempts_left_fails(tmp_path):
    harness = _harness(tmp_path, max_attempts=1)
    job = _job(harness)
    harness.store.claim_next_target("dead-worker", 0)
    harness.store.reclaim_expired()
    target = _target(job["id"], "tiktok", harness.store)
    assert target["status"] == "FAILED"
    assert target["error_class"] == "lease_expired"


def test_heartbeat_is_owner_only(harness):
    job = _job(harness)
    claim = harness.store.claim_next_target("worker-1", 60)
    target_id = claim["target"]["id"]
    assert harness.store.heartbeat(target_id, "worker-2", 60) is False
    assert harness.store.heartbeat(target_id, "worker-1", 60) is True
    # A result from a worker that no longer holds the lease is discarded.
    assert harness.store.finish_target(target_id=target_id, worker_id="worker-2",
                                       ok=True) is None
    assert _target(job["id"], "tiktok", harness.store)["status"] == "PROCESSING"


def test_graceful_shutdown_returns_the_upload_without_spending_an_attempt(harness):
    import threading

    job = _job(harness)
    block = threading.Event()
    # Blocked *before* the dispatch is committed, so nothing has been sent: the
    # destination goes straight back to the queue. Once an upload has started, a
    # shutdown leaves it UNCERTAIN instead
    # (tests/test_publishing_reliability.py::test_shutdown_during_the_upload_...).
    publisher = _publisher(harness, [_SlowToMatchAdapter(block)])
    publisher.tick()
    # Let the thread reach the blocking publish.
    for _ in range(100):
        if publisher.active_count():
            break
        import time
        time.sleep(0.01)

    publisher.request_stop()
    publisher.shutdown()

    target = _target(job["id"], "tiktok", harness.store)
    assert target["status"] == "PENDING"
    assert target["attempts"] == 0, "a stopped worker must not burn an attempt"
    assert target["lease_owner"] is None

    block.set()          # let the abandoned thread unwind
    publisher.join(5)


def test_missing_staged_media_fails_the_destination(harness):
    job = _job(harness)
    staged = harness.resolver.resolve_and_stage(JOB_ID, 0)
    os.remove(staged.path)

    adapter = RecordingAdapter()
    publisher = _publisher(harness, [adapter])
    try:
        publisher.tick()
        publisher.join(10)
    finally:
        publisher.shutdown()

    target = _target(job["id"], "tiktok", harness.store)
    assert target["status"] == "FAILED"
    assert target["error_class"] == "media_missing"
    assert adapter.requests == [], "nothing may be uploaded without the file"


def test_a_platform_with_no_adapter_fails_only_that_target(harness):
    job = _job(harness)
    publisher = _publisher(harness, [])
    try:
        publisher.tick()
        publisher.join(10)
    finally:
        publisher.shutdown()
    target = _target(job["id"], "tiktok", harness.store)
    assert target["status"] == "FAILED"
    assert target["error_class"] == "provider_not_configured"


def test_adapter_exception_is_classified_not_swallowed(harness):
    job = _job(harness)
    publisher = _publisher(harness, [RecordingAdapter({"tiktok": OSError("socket closed")})])
    try:
        publisher.tick()
        publisher.join(10)
    finally:
        publisher.shutdown()
    target = _target(job["id"], "tiktok", harness.store)
    # The request had already been handed to the adapter, so a bare OSError is
    # "did it arrive?" — it is recorded as uncertain, never retried blindly.
    assert target["status"] == "UNCERTAIN"
    assert target["error_class"] == "provider_outcome_unknown"
    assert target["attempts"] == 1


def test_staging_sweep_removes_finished_jobs(harness):
    job = _job(harness)
    staged = harness.resolver.resolve_and_stage(JOB_ID, 0)
    publisher = _publisher(harness, [RecordingAdapter()])
    try:
        publisher.tick()
        publisher.join(10)
    finally:
        publisher.shutdown()
    assert harness.store.get_job(job["id"])["status"] == "COMPLETED"

    assert publisher.prune_staging() == 1
    assert not os.path.exists(staged.directory)
    assert harness.store.expired_staging(0) == []


def test_the_upload_post_adapter_refuses_without_a_key(tmp_path):
    harness = _harness(tmp_path, upload_post_api_key="")
    staged = harness.resolver.resolve_and_stage(JOB_ID, 0)
    adapter = UploadPostAdapter(harness.config)
    result = adapter.publish(PublishRequest(
        platform="tiktok", video_path=staged.path, filename=staged.filename,
        title="t", description="d", profile="snipzy"))
    assert result.ok is False
    assert result.error_class == "provider_not_configured"
    assert result.retryable is False


def test_the_upload_post_adapter_never_leaks_the_body(tmp_path):
    harness = _harness(tmp_path, upload_post_api_key="secret-key-value")
    staged = harness.resolver.resolve_and_stage(JOB_ID, 0)

    class FakeResponse:
        status_code = 400

        def json(self):
            return {"message": "bad request; Authorization: Apikey secret-key-value"}

    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, data=None, files=None):
            assert headers["Authorization"].startswith("Apikey ")
            return FakeResponse()

    adapter = UploadPostAdapter(harness.config, http_client_factory=lambda _t: FakeClient())
    result = adapter.publish(PublishRequest(
        platform="tiktok", video_path=staged.path, filename=staged.filename,
        title="t", description="d", profile="snipzy"))
    assert result.ok is False
    assert result.error_class == "provider_rejected"
    assert "secret-key-value" not in (result.error_message or "")
    assert result.retryable is False


def test_retry_delay_grows_then_caps():
    first = retry_delay(1, base=60, max_seconds=3600, jitter=0)
    second = retry_delay(2, base=60, max_seconds=3600, jitter=0)
    third = retry_delay(3, base=60, max_seconds=3600, jitter=0)
    assert (first, second, third) == (60.0, 120.0, 240.0)
    assert retry_delay(9, base=60, max_seconds=3600, jitter=0) == 3600.0
    assert retry_delay(0, base=60, max_seconds=3600, jitter=0) == 60.0


def test_retry_delay_jitter_stays_positive_and_bounded():
    for _ in range(50):
        delay = retry_delay(1, base=60, max_seconds=3600, jitter=0.2)
        assert 48.0 <= delay <= 72.0
