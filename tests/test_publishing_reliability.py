"""Phase 1.1 reliability audit: ambiguous uploads, shutdown, SQLite, security.

Nothing here talks to a provider. Every upload is a fake adapter (or a local
socket that deliberately never answers), so a test can stop a publisher at an
exact moment — after the dispatch was committed but before any answer — and
check that the destination is never retried blindly.
"""
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

import media_auth
from publishing import config as publish_config
from publishing.adapters.base import PublishRequest, PublishResult
from publishing.adapters.upload_post import UploadPostAdapter
from publishing.db import PublishStore
from publishing.errors import is_ambiguous
from publishing.media import MediaResolver
from publishing.models import now_utc, to_iso
from publishing.service import Caller, PublishingService
from publishing.worker import Publisher

JOB_ID = "0f9d2c31-6b1e-4d0c-9a2b-3c4d5e6f7a8b"
BASE = "rel"
PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _config(**overrides):
    config = replace(
        publish_config.load(env={}),
        database_url="sqlite:///" + str(overrides.pop("db_path")),
        staging_dir=str(overrides.pop("staging")),
        concurrency=2,
        lease_seconds=30,
        max_attempts=3,
        retry_base_seconds=1.0,
        retry_max_seconds=5.0,
        retry_jitter=0.0,
        poll_seconds=0.05,
        shutdown_grace_seconds=0.2,
        staging_retention_seconds=0,
    )
    return replace(config, **overrides)


def _harness(tmp_path, **overrides):
    output = tmp_path / "output"
    output.mkdir(exist_ok=True)
    job_dir = output / JOB_ID
    job_dir.mkdir(exist_ok=True)
    clips = []
    for index in (0, 1):
        clips.append({
            "render_index": index,
            "approval_status": "APPROVED",
            "title": f"Title {index}",
            "description": f"Description {index}",
            "video_url": f"/videos/{JOB_ID}/{BASE}_clip_{index + 1}.mp4",
        })
        (job_dir / f"{BASE}_clip_{index + 1}.mp4").write_bytes(f"bytes-{index}".encode())
    (job_dir / f"{BASE}_metadata.json").write_text(
        json.dumps({"shorts": clips}), encoding="utf-8")

    db_path = str(tmp_path / "publish.db").replace("\\", "/")
    # The production layout: both live inside output/ as a dot entry, which is
    # what keeps the media mount and the job sweeps away from them.
    config = _config(db_path=db_path,
                     staging=str(output / ".publishing" / "staging"), **overrides)
    store = PublishStore(config.database_url, busy_timeout=config.busy_timeout_seconds)
    resolver = MediaResolver(str(output), config.staging_dir)
    service = PublishingService(store, resolver, config)
    service.ensure_ready()
    return {"config": config, "store": store, "resolver": resolver,
            "service": service, "output": output, "job_dir": job_dir,
            "db_path": str(tmp_path / "publish.db"), "staging": tmp_path / "staging"}


def _job(h, platforms=("tiktok",), clip_index=0, **overrides):
    payload = dict(caller=Caller(), job_id=JOB_ID, clip_index=clip_index,
                   platforms=list(platforms), title=None, description=None,
                   scheduled_at=None, timezone="UTC", profile="snipzy",
                   idempotency_key=None)
    payload.update(overrides)
    job, _created = h["service"].create(**payload)
    return job


def _publisher(h, adapters, **overrides):
    config = replace(h["config"], **overrides)
    publisher = Publisher(config, h["store"], h["resolver"], adapters,
                          worker_id="worker-1", log=lambda message: None)
    h["publisher"] = publisher
    return publisher


def _target(h, job, platform="tiktok"):
    return next(t for t in h["store"].get_job(job["id"])["targets"]
                if t["platform"] == platform)


def _future(hours=1):
    return to_iso(now_utc() + timedelta(hours=hours))


class FakeAdapter:
    """Canned outcome; optionally blocks entering ``supports`` or ``publish``."""

    name = "fake"

    def __init__(self, outcome=None, *, block_on_publish=None, block_on_supports=None,
                 reconcile=None):
        self.outcome = outcome
        self.block_on_publish = block_on_publish
        self.block_on_supports = block_on_supports
        self._reconcile = reconcile
        self.requests = []

    def supports(self, platform):
        if self.block_on_supports is not None:
            self.block_on_supports.wait(10)
        return True

    def publish(self, request):
        self.requests.append(request)
        if self.block_on_publish is not None:
            self.block_on_publish.wait(10)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome or PublishResult.success(
            provider_request_id="req-1", published_url="https://example.test/p/1")

    def reconcile(self, target):
        return self._reconcile(target) if self._reconcile else "UNKNOWN"


def _publish_once(h, adapter):
    publisher = _publisher(h, [adapter])
    try:
        publisher.tick()
        publisher.join(10)
    finally:
        publisher.shutdown()
    return publisher


# --- 1. external upload ambiguity -----------------------------------------

def test_a_timeout_after_sending_is_uncertain_and_never_retried(tmp_path):
    """The provider may have the clip: retrying here is a duplicate post."""
    h = _harness(tmp_path)
    job = _job(h)
    adapter = FakeAdapter(PublishResult.failure(
        error_class="provider_timeout", error_message="read timed out", retryable=True))
    _publish_once(h, adapter)

    target = _target(h, job)
    assert target["status"] == "UNCERTAIN"
    assert target["error_class"] == "provider_outcome_unknown"
    assert target["next_attempt_at"] is None
    assert target["dispatch_state"] == "UNCERTAIN"
    assert [a["status"] for a in h["store"].attempts_for(target["id"])] == ["UNCERTAIN"]
    assert h["store"].get_job(job["id"])["status"] == "UNCERTAIN"
    assert h["store"].claim_next_target("worker-2", 60) is None


def test_a_network_error_is_ambiguous_but_a_connect_failure_is_not():
    assert is_ambiguous("network_error")
    assert is_ambiguous("provider_timeout")
    assert is_ambiguous("internal_error")
    # The provider itself answered: no post was created, so a retry is safe.
    assert not is_ambiguous("provider_unavailable")
    assert not is_ambiguous("provider_rate_limited")
    assert not is_ambiguous("provider_rejected")
    assert not is_ambiguous("media_missing")


def test_a_failure_proven_unsent_is_retried(tmp_path):
    h = _harness(tmp_path)
    job = _job(h)
    adapter = FakeAdapter(PublishResult.failure(
        error_class="network_error", error_message="connection refused",
        retryable=True, not_sent=True))
    _publish_once(h, adapter)

    target = _target(h, job)
    assert target["status"] == "RETRY_WAIT"
    assert target["error_class"] == "network_error"


def test_a_provider_5xx_is_retried_not_called_uncertain(tmp_path):
    h = _harness(tmp_path)
    job = _job(h)
    adapter = FakeAdapter(PublishResult.failure(
        error_class="provider_unavailable", error_message="HTTP 503", retryable=True))
    _publish_once(h, adapter)

    target = _target(h, job)
    assert target["status"] == "RETRY_WAIT"
    assert h["store"].get_job(job["id"])["status"] == "QUEUED"


def test_a_crash_between_provider_acceptance_and_commit_keeps_the_request_id(tmp_path):
    """Scenario 1: accepted, then the process dies before the success commit.

    The identifier is committed separately the moment the answer arrives, so
    the reclaim can reconcile instead of uploading again.
    """
    h = _harness(tmp_path)
    job = _job(h)
    target = _target(h, job)
    adapter = FakeAdapter(PublishResult.success(
        provider_request_id="up-42", published_url="https://example.test/p/42"))

    def crash(*args, **kwargs):
        raise RuntimeError("process died before the success transaction")

    h["store"].finish_target = crash        # simulated crash at commit time
    publisher = _publisher(h, [adapter])
    try:
        publisher.tick()
        publisher.join(10)
    finally:
        publisher._stop.set()

    still_claimed = _target(h, job)
    assert still_claimed["status"] == "PROCESSING"
    assert still_claimed["provider_request_id"] == "up-42", \
        "the id must survive the crash, or nothing can reconcile it"

    assert h["store"].reclaim_expired(now=_future()) == 1
    reclaimed = _target(h, job)
    assert reclaimed["status"] == "UNCERTAIN", "a delivered upload must not be retried"
    assert reclaimed["provider_request_id"] == "up-42"
    assert reclaimed["client_reference"], "the attempt needs a reference to look up"
    assert h["store"].claim_next_target("worker-2", 60) is None


def test_an_expired_lease_mid_upload_is_not_requeued(tmp_path):
    h = _harness(tmp_path)
    job = _job(h)
    claim = h["store"].claim_next_target("dead-worker", 30)
    target_id = claim["target"]["id"]
    reference = h["store"].mark_dispatch(target_id, "dead-worker")
    assert reference == f"{target_id}:1"

    assert h["store"].reclaim_expired(now=_future()) == 1
    target = _target(h, job)
    assert target["status"] == "UNCERTAIN"
    assert target["error_class"] == "provider_outcome_unknown"
    assert h["store"].claim_next_target("worker-b", 60) is None
    assert [a["status"] for a in h["store"].attempts_for(target_id)] == ["UNCERTAIN"]
    assert h["store"].attempts_for(target_id)[0]["dispatched_at"]


def test_an_expired_lease_before_dispatch_is_safely_retried(tmp_path):
    h = _harness(tmp_path)
    job = _job(h)
    claim = h["store"].claim_next_target("dead-worker", 30)
    assert claim["target"]["dispatch_state"] == "NOT_SENT"

    h["store"].reclaim_expired(now=_future())
    target = _target(h, job)
    assert target["status"] == "RETRY_WAIT"
    assert target["error_class"] == "lease_expired"
    again = h["store"].claim_next_target("worker-b", 60, now=_future(2))
    assert again["target"]["id"] == target["id"]


def test_a_lost_success_is_reconciled_as_published(tmp_path):
    h = _harness(tmp_path)
    job = _job(h)
    claim = h["store"].claim_next_target("worker-1", 30)
    target_id = claim["target"]["id"]
    h["store"].mark_dispatch(target_id, "worker-1")
    h["store"].reclaim_expired(now=_future())

    def says_published(target):
        assert target["platform"] == "tiktok"
        return {"verdict": "PUBLISHED", "published_url": "https://example.test/p/9",
                "provider_request_id": "up-9"}

    publisher = _publisher(h, [FakeAdapter(reconcile=says_published)])
    assert publisher.reconcile_uncertain() == 1

    target = _target(h, job)
    assert target["status"] == "PUBLISHED"
    assert target["published_url"] == "https://example.test/p/9"
    assert h["store"].get_job(job["id"])["status"] == "COMPLETED"


def test_a_destination_is_requeued_only_when_the_provider_says_it_was_not_posted(tmp_path):
    h = _harness(tmp_path)
    job = _job(h)
    claim = h["store"].claim_next_target("worker-1", 30)
    h["store"].mark_dispatch(claim["target"]["id"], "worker-1")
    h["store"].reclaim_expired(now=_future())

    publisher = _publisher(h, [FakeAdapter(reconcile=lambda t: "NOT_PUBLISHED")])
    assert publisher.reconcile_uncertain() == 1

    target = _target(h, job)
    assert target["status"] == "PENDING"
    assert h["store"].claim_next_target("worker-2", 60)["target"]["id"] == target["id"]


def test_a_destination_caption_reaches_the_adapter(tmp_path):
    """The composer writes per-platform captions; the upload must carry them."""
    h = _harness(tmp_path)
    _job(h, platforms=["tiktok", "youtube"], captions={
        "tiktok": {"title": "TikTok title", "description": "TikTok description"}})
    adapter = FakeAdapter()
    _publish_once(h, adapter)

    sent = {request.platform: request for request in adapter.requests}
    assert sent["tiktok"].title == "TikTok title"
    assert sent["tiktok"].description == "TikTok description"
    assert sent["youtube"].title == "Title 0", "the job caption is the fallback"
    assert sent["youtube"].description == "Description 0"


def test_reconciliation_never_guesses_without_provider_evidence(tmp_path):
    h = _harness(tmp_path)
    job = _job(h)
    claim = h["store"].claim_next_target("worker-1", 30)
    h["store"].mark_dispatch(claim["target"]["id"], "worker-1")
    h["store"].reclaim_expired(now=_future())

    class NoReconcile:
        name = "no-reconcile"

        def supports(self, platform):
            return True

        def publish(self, request):
            return PublishResult.success()

    publisher = _publisher(h, [NoReconcile()])
    assert publisher.reconcile_uncertain() == 0
    assert _target(h, job)["status"] == "UNCERTAIN"

    # An adapter that raises is unknown too, never "not published".
    publisher = _publisher(h, [FakeAdapter(reconcile=lambda t: 1 / 0)])
    assert publisher.reconcile_uncertain() == 0
    assert _target(h, job)["status"] == "UNCERTAIN"


# --- 2. graceful shutdown --------------------------------------------------

def test_shutdown_before_the_upload_releases_without_spending_an_attempt(tmp_path):
    h = _harness(tmp_path)
    job = _job(h)
    gate = threading.Event()
    adapter = FakeAdapter(block_on_supports=gate)
    publisher = _publisher(h, [adapter])
    publisher.tick()
    for _ in range(200):
        if _target(h, job)["lease_owner"] == "worker-1":
            break
        time.sleep(0.01)

    publisher.request_stop()
    publisher.shutdown()

    target = _target(h, job)
    assert target["status"] == "PENDING"
    assert target["attempts"] == 0, "a stopped worker must not burn an attempt"
    assert target["dispatch_state"] == "NOT_SENT"

    gate.set()
    publisher.join(5)
    assert adapter.requests == [], "nothing may be uploaded after the lease is gone"


def test_shutdown_during_the_upload_leaves_it_uncertain(tmp_path):
    h = _harness(tmp_path)
    job = _job(h)
    gate = threading.Event()
    adapter = FakeAdapter(block_on_publish=gate)
    publisher = _publisher(h, [adapter])
    publisher.tick()
    target_id = None
    for _ in range(300):
        target = _target(h, job)
        if target["dispatch_state"] == "SENDING":
            target_id = target["id"]
            break
        time.sleep(0.01)
    assert target_id, "the dispatch marker must be visible while the upload runs"

    publisher.request_stop()
    publisher.shutdown()

    target = _target(h, job)
    assert target["status"] == "UNCERTAIN"
    assert target["error_class"] == "provider_outcome_unknown"
    assert target["attempts"] == 1
    assert h["store"].claim_next_target("worker-2", 60) is None

    gate.set()
    publisher.join(5)


def test_a_success_that_arrives_after_shutdown_is_still_recorded(tmp_path):
    """Graceful shutdown of a slow-but-successful upload must not lose the post."""
    h = _harness(tmp_path)
    job = _job(h)
    gate = threading.Event()
    adapter = FakeAdapter(
        PublishResult.success(provider_request_id="late-1",
                              published_url="https://example.test/p/late"),
        block_on_publish=gate)
    publisher = _publisher(h, [adapter])
    publisher.tick()
    for _ in range(300):
        if _target(h, job)["dispatch_state"] == "SENDING":
            break
        time.sleep(0.01)

    publisher.request_stop()
    publisher.shutdown()
    assert _target(h, job)["status"] == "UNCERTAIN"

    gate.set()
    publisher.join(5)
    target = _target(h, job)
    assert target["status"] == "PUBLISHED"
    assert target["provider_request_id"] == "late-1"
    assert h["store"].get_job(job["id"])["status"] == "COMPLETED"


# --- 3. SQLite concurrency and recovery ------------------------------------

def test_reads_are_not_blocked_by_a_writer(tmp_path):
    h = _harness(tmp_path)
    _job(h)
    conn = sqlite3.connect(h["db_path"], timeout=5, isolation_level=None)
    conn.execute("BEGIN IMMEDIATE")
    try:
        began = time.monotonic()
        jobs, total = h["store"].list_jobs()
        elapsed = time.monotonic() - began
        assert total == 1 and len(jobs) == 1
        assert elapsed < 0.5, f"a WAL reader waited {elapsed:.2f}s for a writer"
    finally:
        conn.execute("ROLLBACK")
        conn.close()


def test_a_second_writer_waits_instead_of_raising_locked(tmp_path):
    h = _harness(tmp_path)
    conn = sqlite3.connect(h["db_path"], timeout=5, isolation_level=None)
    conn.execute("BEGIN IMMEDIATE")
    outcome = {}

    def enqueue():
        try:
            outcome["job"] = _job(h)
        except Exception as exc:            # pragma: no cover - the failure we test for
            outcome["error"] = exc

    thread = threading.Thread(target=enqueue)
    thread.start()
    time.sleep(0.3)
    conn.execute("ROLLBACK")
    conn.close()
    thread.join(10)

    assert "error" not in outcome, f"enqueue raised {outcome.get('error')!r}"
    assert outcome["job"]["status"] == "QUEUED"


def test_concurrent_enqueues_of_one_key_create_one_job(tmp_path):
    h = _harness(tmp_path)
    barrier = threading.Barrier(8)
    results = []
    # One service per thread (its own connection per call), schema created up
    # front: concurrent DDL is not what this test is about.
    services = []
    for _ in range(8):
        store = PublishStore(h["config"].database_url)
        service = PublishingService(store, MediaResolver(str(h["output"]),
                                                          h["config"].staging_dir),
                                    h["config"])
        service.ensure_ready()
        services.append(service)

    def enqueue(service):
        barrier.wait(10)
        job, created = service.create(
            caller=Caller(), job_id=JOB_ID, clip_index=0, platforms=["tiktok"],
            title="t", description="d", profile="snipzy",
            idempotency_key="race-key-0001")
        results.append((job["id"], created))

    threads = [threading.Thread(target=enqueue, args=(service,))
               for service in services]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)

    assert len(results) == 8
    assert len({job_id for job_id, _ in results}) == 1, "one key, one job"
    assert sum(1 for _, created in results if created) == 1
    _jobs, total = h["store"].list_jobs()
    assert total == 1
    assert len(h["store"].get_job(results[0][0])["targets"]) == 1


def test_a_phase_1_database_gains_the_dispatch_columns(tmp_path):
    """An existing publishing.db must migrate in place, not be recreated."""
    h = _harness(tmp_path)
    job = _job(h)
    conn = sqlite3.connect(h["db_path"], isolation_level=None)
    conn.execute("ALTER TABLE publishing_targets DROP COLUMN dispatch_state")
    conn.execute("ALTER TABLE publishing_targets DROP COLUMN client_reference")
    conn.execute("ALTER TABLE publishing_attempts DROP COLUMN dispatched_at")
    conn.close()

    upgraded = PublishStore(h["config"].database_url)      # fresh instance
    upgraded.init_schema()
    target = upgraded.get_job(job["id"])["targets"][0]
    assert target["dispatch_state"] == "NOT_SENT"
    claim = upgraded.claim_next_target("worker-1", 60)
    assert claim is not None
    assert upgraded.mark_dispatch(claim["target"]["id"], "worker-1")


def test_concurrent_workers_never_claim_one_target_twice(tmp_path):
    h = _harness(tmp_path)
    for index in range(10):
        _job(h, platforms=["tiktok", "youtube"], idempotency_key=f"claim-{index:04d}")

    claimed = []
    lock = threading.Lock()
    stores = []
    for _ in range(6):
        store = PublishStore(h["config"].database_url)
        store.init_schema()
        stores.append(store)

    def worker(name, store):
        while True:
            claim = store.claim_next_target(name, 60)
            if claim is None:
                return
            with lock:
                claimed.append(claim["target"]["id"])

    threads = [threading.Thread(target=worker, args=(f"w{i}", store))
               for i, store in enumerate(stores)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)

    assert len(claimed) == 20
    assert len(set(claimed)) == 20, "a target was handed to two workers"
    assert h["store"].claim_next_target("w-extra", 60) is None


def test_the_database_reopens_after_an_abrupt_exit(tmp_path):
    db_path = tmp_path / "abrupt" / "publish.db"
    db_path.parent.mkdir()
    script = f"""
import os
from publishing.db import PublishStore
store = PublishStore("sqlite:///" + {str(db_path)!r})
store.init_schema()
store.create_job(
    owner_id="", job_id={JOB_ID!r}, clip_index=0, render_index=0,
    title="t", description="d", platforms=["tiktok"], profile="p",
    scheduled_at=None, timezone="UTC", max_attempts=3,
    staging={{"dir": "/tmp/x", "file": "/tmp/x/a.mp4", "filename": "a.mp4",
              "bytes": 1, "sha256": "0" * 64, "marked": False}})
os._exit(1)          # no close, no checkpoint: what SIGKILL leaves behind
"""
    completed = subprocess.run([sys.executable, "-c", script], cwd=str(PROJECT_ROOT),
                               capture_output=True, text=True, timeout=90)
    assert completed.returncode == 1, completed.stderr

    store = PublishStore("sqlite:///" + str(db_path).replace("\\", "/"))
    store.init_schema()                 # must be idempotent on an existing file
    jobs, total = store.list_jobs()
    assert total == 1
    assert len(jobs[0]["targets"]) == 1
    assert store.claim_next_target("recovered-worker", 60) is not None


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals are the point of the test")
def test_sigterm_during_a_network_upload_leaves_the_outcome_uncertain(tmp_path):
    """The real thing: a worker process blocked in an HTTP upload, then SIGTERM."""
    import http.server

    h = _harness(tmp_path)
    job = _job(h)

    class Stall(http.server.BaseHTTPRequestHandler):
        def do_POST(self):                       # noqa: N802 - stdlib naming
            time.sleep(30)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Stall)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()

    env = {**os.environ,
           "OUTPUT_DIR": str(h["output"]),
           "PUBLISH_DATABASE_URL": h["config"].database_url,
           "PUBLISH_STAGING_DIR": h["config"].staging_dir,
           "PUBLISH_CONCURRENCY": "1",
           "PUBLISH_LEASE_SECONDS": "20",
           "PUBLISH_POLL_SECONDS": "0.2",
           "PUBLISH_SHUTDOWN_GRACE_SECONDS": "1",
           "UPLOAD_POST_API_KEY": "test-key",
           "UPLOAD_POST_PROFILE": "snipzy",
           "UPLOAD_POST_BASE_URL": f"http://127.0.0.1:{port}/api"}
    process = subprocess.Popen(
        [sys.executable, "-u", "-m", "publishing.worker"], cwd=str(PROJECT_ROOT),
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            target = _target(h, job)
            if target["dispatch_state"] == "SENDING":
                break
            time.sleep(0.1)
        else:
            pytest.fail("the worker never started the upload")

        process.terminate()
        output, _ = process.communicate(timeout=40)
    finally:
        if process.poll() is None:
            process.kill()
        server.shutdown()
        server.server_close()

    assert process.returncode == 0, output
    target = _target(h, job)
    assert target["status"] == "UNCERTAIN"
    assert target["error_class"] == "provider_outcome_unknown"
    assert h["store"].claim_next_target("worker-after", 60) is None
    assert "test-key" not in output, "the API key must never be logged"


# --- 4. idempotency --------------------------------------------------------

def test_a_replay_returns_the_same_job_and_unchanged_targets(tmp_path):
    h = _harness(tmp_path)

    def create(**overrides):
        payload = dict(caller=Caller(), job_id=JOB_ID, clip_index=0,
                       platforms=["tiktok", "youtube"], title="t", description="d",
                       scheduled_at=None, timezone="UTC", profile="snipzy",
                       idempotency_key="replay-key-01")
        payload.update(overrides)
        return h["service"].create(**payload)

    first, created = create(scheduled_at=to_iso(now_utc() + timedelta(hours=2)))
    assert created is True
    again, created_again = create(scheduled_at=to_iso(now_utc() + timedelta(hours=5)))

    assert created_again is False
    assert again["id"] == first["id"]
    assert again["scheduled_at"] == first["scheduled_at"], "a replay changes nothing"
    assert len(again["targets"]) == 2
    _jobs, total = h["store"].list_jobs()
    assert total == 1


def test_different_clips_are_independent_jobs(tmp_path):
    h = _harness(tmp_path)
    first = _job(h, clip_index=0, idempotency_key="clip-0-key")
    second = _job(h, clip_index=1, idempotency_key="clip-1-key")
    assert first["id"] != second["id"]
    assert first["render_index"] == 0 and second["render_index"] == 1
    assert first["media_sha256"] != second["media_sha256"]

    _publish_once(h, FakeAdapter())
    assert _target(h, first)["status"] == "PUBLISHED"
    assert _target(h, second)["status"] == "PUBLISHED"


def test_an_explicit_retry_reuses_the_job_and_its_targets(tmp_path):
    h = _harness(tmp_path)
    job = _job(h, platforms=["tiktok", "youtube"])
    _publish_once(h, FakeAdapter(PublishResult.failure(
        error_class="provider_rejected", error_message="bad caption")))
    failed = h["store"].get_job(job["id"])
    assert failed["status"] == "FAILED"
    target_ids = sorted(t["id"] for t in failed["targets"])

    retried = h["store"].retry_job(job["id"])
    assert retried["id"] == job["id"]
    assert sorted(t["id"] for t in retried["targets"]) == target_ids, \
        "a retry must not create a second job or new targets"
    assert all(t["attempts"] == 0 and t["status"] == "PENDING"
               for t in retried["targets"])
    _jobs, total = h["store"].list_jobs()
    assert total == 1


def test_a_cancelled_uncertain_job_can_be_retried_explicitly(tmp_path):
    h = _harness(tmp_path)
    job = _job(h)
    _publish_once(h, FakeAdapter(PublishResult.failure(
        error_class="network_error", error_message="reset", retryable=True)))
    assert h["store"].get_job(job["id"])["status"] == "UNCERTAIN"

    retried = h["store"].retry_job(job["id"])
    assert retried["targets"][0]["status"] == "PENDING"
    _publish_once(h, FakeAdapter())
    assert _target(h, job)["status"] == "PUBLISHED"


# --- 5. media and security -------------------------------------------------

def test_the_staging_directory_is_not_served_by_the_media_mount(tmp_path):
    h = _harness(tmp_path)
    _job(h)
    staged = h["resolver"].resolve_and_stage(JOB_ID, 0)
    relative = os.path.relpath(staged.path, str(h["output"])).replace("\\", "/")
    assert relative.startswith(".publishing/")

    assert media_auth.is_servable(relative) is False
    app_module = pytest.importorskip("app")
    assert app_module._media_guard(relative) is False
    # And the dot directory is invisible to every job sweep/size cap.
    assert app_module._not_a_job_dir(".publishing") is True


def test_a_client_can_never_name_a_staged_file(tmp_path):
    from publishing.errors import MediaUnavailable

    h = _harness(tmp_path)
    _job(h)
    job_dir = str(h["output"] / JOB_ID)
    assert MediaResolver._safe_file(job_dir, "../escape.mp4") is None
    assert MediaResolver._safe_file(job_dir, ".staged.json") is None
    assert MediaResolver._safe_file(job_dir, "clip.sh") is None

    for bad in ("../../etc", ".publishing/staging", "not-a-uuid"):
        with pytest.raises(MediaUnavailable):
            h["resolver"].job_dir(bad)
    with pytest.raises(MediaUnavailable):
        h["resolver"].staged_directory("../../tmp", 0)


def test_the_worker_uploads_the_staged_copy_not_whatever_is_on_disk_now(tmp_path):
    h = _harness(tmp_path)
    job = _job(h)
    (h["job_dir"] / f"{BASE}_clip_1.mp4").write_bytes(b"replaced after staging")

    adapter = FakeAdapter()
    _publish_once(h, adapter)

    sent = adapter.requests[0]
    assert sent.video_path.startswith(h["config"].staging_dir)
    assert Path(sent.video_path).read_bytes() == b"bytes-0"
    assert job["media_sha256"] == h["store"].get_job(job["id"])["media_sha256"]


def test_an_unapproved_clip_is_refused_before_anything_is_staged(tmp_path):
    from publishing.errors import NotApprovable

    h = _harness(tmp_path)
    metadata = h["job_dir"] / f"{BASE}_metadata.json"
    data = json.loads(metadata.read_text())
    data["shorts"][0]["approval_status"] = "REJECTED"
    metadata.write_text(json.dumps(data))

    with pytest.raises(NotApprovable):
        _job(h)
    staging = Path(h["config"].staging_dir) / JOB_ID
    assert not staging.exists(), "a refused request must not leave a staged file"
    _jobs, total = h["store"].list_jobs()
    assert total == 0


def test_a_provider_body_never_reaches_the_stored_error(tmp_path):
    h = _harness(tmp_path)
    job = _job(h)
    claim = h["store"].claim_next_target("worker-1", 60)
    h["store"].mark_dispatch(claim["target"]["id"], "worker-1")
    h["store"].finish_target(
        target_id=claim["target"]["id"], worker_id="worker-1", ok=False,
        error_class="provider_rejected", retryable=False,
        error_message="Authorization: Apikey super-secret-value",
        provider_request_id="req-x")

    target = _target(h, job)
    assert "super-secret-value" not in (target["error_message"] or "")
    assert "[redacted]" in target["error_message"]


def test_the_upload_post_adapter_cannot_reconcile_without_a_request_id(tmp_path):
    h = _harness(tmp_path)

    class NeverCalled:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, *args, **kwargs):
            raise AssertionError("no id means nothing to look up")

    adapter = UploadPostAdapter(h["config"], http_client_factory=lambda _t: NeverCalled())
    assert adapter.reconcile({"platform": "tiktok", "provider_request_id": None})[0] == "UNKNOWN"
    assert adapter.reconcile({"platform": "tiktok"})[0] == "UNKNOWN"


def test_the_upload_post_adapter_reconciles_from_the_provider_status(tmp_path):
    h = _harness(tmp_path)
    config = replace(h["config"], upload_post_api_key="k")

    def adapter_for(payload):
        class Response:
            status_code = 200

            def json(self):
                return payload

        class Client:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def get(self, url, headers=None, params=None):
                assert url.endswith("/uploadposts/status")
                assert params == {"request_id": "up-7"}
                assert headers["Authorization"].startswith("Apikey ")
                return Response()

        return UploadPostAdapter(config, http_client_factory=lambda _t: Client())

    published = adapter_for({"status": "success",
                             "results": [{"platform": "tiktok", "success": True}]})
    assert published.reconcile({"platform": "tiktok",
                                "provider_request_id": "up-7"})[0] == "PUBLISHED"

    failed = adapter_for({"status": "failed",
                          "results": [{"platform": "tiktok", "success": False}]})
    assert failed.reconcile({"platform": "tiktok",
                             "provider_request_id": "up-7"})[0] == "NOT_PUBLISHED"

    unclear = adapter_for({"status": "processing"})
    assert unclear.reconcile({"platform": "tiktok",
                              "provider_request_id": "up-7"})[0] == "UNKNOWN"
