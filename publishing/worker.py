"""The dedicated publisher worker: claims destinations and uploads them.

    python -u -m publishing.worker

A separate process from the API on purpose. The render queue inside ``app.py``
is an ``asyncio.PriorityQueue`` over an in-memory dict: it is fast, it owns the
job directories, and it dies with the API. A publish job is the opposite —
it outlives a redeploy, it must be retried hours later, and a slow upload must
not compete with a request for the event loop.

What it guarantees:

* **persistent claiming** — the target row *is* the queue. A claim is one
  ``BEGIN IMMEDIATE`` UPDATE, so two workers (or two threads) never get the
  same destination;
* **leases and heartbeats** — a claim expires unless it is renewed, and
  :meth:`publishing.db.PublishStore.reclaim_expired` hands an abandoned
  destination back to the queue (or fails it, once its attempts are spent);
* **per-destination isolation** — one thread per target. TikTok failing its
  caption does not stop YouTube from publishing, and each keeps its own attempts
  and retry clock;
* **backoff** — exponential with jitter (``publishing.retry``), bounded by
  ``PUBLISH_MAX_ATTEMPTS``;
* **a graceful SIGTERM** — stop claiming, give in-flight uploads
  ``PUBLISH_SHUTDOWN_GRACE_SECONDS`` to finish, hand back the ones that never
  started *without* spending their attempt, and mark the ones already talking
  to a provider UNCERTAIN instead of pretending they failed;
* **no blind retries** — ``PublishStore.mark_dispatch`` is committed before the
  provider is called, so a crash, a SIGKILL or a lost lease can always be told
  apart from "nothing was sent". A destination that may have been delivered is
  never retried on its own; it is reconciled against the provider when the
  adapter can, and otherwise waits for the user's explicit retry.
"""
from __future__ import annotations

import os
import signal
import socket
import threading
import time

from .adapters import (RECONCILE_NOT_PUBLISHED, RECONCILE_PUBLISHED, adapter_for,
                       build_adapters, reconcile_target)
from .adapters.base import PublishRequest, PublishResult
from .db import UNCERTAIN_MESSAGE, PublishStore
from .errors import (
    CANCELLED,
    INTERNAL_ERROR,
    MEDIA_MISSING,
    PROVIDER_NOT_CONFIGURED,
    PROVIDER_OUTCOME_UNKNOWN,
    classify_exception,
    is_ambiguous,
)
from .media import MediaResolver
from .models import DISPATCH_ANSWERED, DISPATCH_SENDING
from .retry import retry_delay

PRUNE_INTERVAL_SECONDS = 300.0


class Publisher:
    """Claims and processes publish targets. Importable, so it is testable."""

    def __init__(self, config, store: PublishStore, resolver: MediaResolver,
                 adapters, *, worker_id: str = None, log=None, delay=None):
        self.config = config
        self.store = store
        self.resolver = resolver
        self.adapters = list(adapters or [])
        self.worker_id = worker_id or f"{socket.gethostname()}:{os.getpid()}"
        self._log = log or (lambda message: print(f"[publisher] {message}", flush=True))
        self._stop = threading.Event()
        self._threads = []
        self._inflight = {}
        self._lock = threading.Lock()
        self._last_prune = 0.0
        self._delay = retry_delay if delay is None else delay

    # --- lifecycle ---------------------------------------------------------
    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    def request_stop(self) -> None:
        self._stop.set()

    def active_count(self) -> int:
        with self._lock:
            self._threads = [t for t in self._threads if t.is_alive()]
            return len(self._threads)

    def _remember(self, target_id, thread):
        with self._lock:
            self._inflight[target_id] = thread
            self._threads.append(thread)

    def _forget(self, target_id, thread):
        with self._lock:
            if self._inflight.get(target_id) is thread:
                self._inflight.pop(target_id, None)

    def join(self, timeout=None) -> None:
        """Wait for the uploads started so far (tests and shutdown both use it)."""
        with self._lock:
            threads = list(self._threads)
        deadline = None if timeout is None else time.monotonic() + float(timeout)
        for thread in threads:
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            thread.join(remaining)

    def shutdown(self) -> None:
        """Stop claiming, wait for in-flight uploads, settle what is left.

        A destination that never started is handed back without spending an
        attempt. One whose request was already sent is *not* handed back: the
        platform may hold the clip, and requeueing it would publish it twice.
        It becomes UNCERTAIN and a late success from its still-running thread
        is still accepted (:meth:`publishing.db.PublishStore.finish_target`).
        """
        self._stop.set()
        self.join(self.config.shutdown_grace_seconds)
        with self._lock:
            leftovers = dict(self._inflight)
        for target_id in leftovers:
            try:
                state = self.store.dispatch_state(target_id, self.worker_id)
                if state in (DISPATCH_SENDING, DISPATCH_ANSWERED):
                    self.store.finish_target(
                        target_id=target_id, worker_id=self.worker_id, ok=False,
                        error_class=PROVIDER_OUTCOME_UNKNOWN,
                        error_message="The publisher stopped while this upload was in flight.",
                        uncertain=True)
                    self._log(f"{target_id}: upload in flight at shutdown; left UNCERTAIN")
                    continue
                released = self.store.release_target(
                    target_id, self.worker_id,
                    "The publisher stopped before this upload finished.")
                if released:
                    self._log(f"released {target_id} back to the queue")
            except Exception as exc:
                self._log(f"could not settle {target_id} ({type(exc).__name__})")

    def run(self, max_iterations=None) -> int:
        """The main loop: reclaim, prune, claim, repeat until stopped."""
        iterations = 0
        try:
            while not self.stopping:
                started = self.tick()
                iterations += 1
                if not started:
                    # Event.wait, not sleep: SIGTERM wakes the loop at once.
                    self._stop.wait(self.config.poll_seconds)
                if max_iterations is not None and iterations >= max_iterations:
                    break
        finally:
            self.shutdown()
        return iterations

    # --- one pass ----------------------------------------------------------
    def tick(self) -> int:
        """One maintenance + claim pass. Returns how many targets were started."""
        try:
            self.store.reclaim_expired()
        except Exception as exc:
            self._log(f"lease reclaim failed ({type(exc).__name__})")
        self.reconcile_uncertain()
        now = time.monotonic()
        if now - self._last_prune >= PRUNE_INTERVAL_SECONDS:
            self._last_prune = now
            self.prune_staging()

        started = 0
        while not self.stopping and self.active_count() < self.config.concurrency:
            try:
                claim = self.store.claim_next_target(self.worker_id,
                                                     self.config.lease_seconds)
            except Exception as exc:
                self._log(f"claim failed ({type(exc).__name__}: {exc})")
                break
            if claim is None:
                break
            self._start(claim)
            started += 1
        return started

    def reconcile_uncertain(self, limit: int = 10) -> int:
        """Settle destinations whose provider answer was lost, where possible.

        Only an adapter that can genuinely ask its provider resolves anything;
        an UNKNOWN verdict leaves the destination uncertain, which is the safe
        resting state. Nothing here ever re-uploads.
        """
        try:
            rows = self.store.list_uncertain(limit)
        except Exception as exc:
            self._log(f"uncertain sweep query failed ({type(exc).__name__})")
            return 0
        resolved = 0
        for row in rows:
            if self.stopping:
                break
            adapter = adapter_for(row.get("platform"), self.adapters)
            verdict, url, request_id = reconcile_target(adapter, row)
            try:
                if verdict == RECONCILE_PUBLISHED:
                    self.store.resolve_uncertain(row["id"], published=True,
                                                 published_url=url,
                                                 provider_request_id=request_id)
                    self._log(f"{row.get('platform')}: reconciled as published")
                    resolved += 1
                elif verdict == RECONCILE_NOT_PUBLISHED:
                    self.store.resolve_uncertain(row["id"], published=False)
                    self._log(f"{row.get('platform')}: provider confirms it was not published; queued again")
                    resolved += 1
            except Exception as exc:
                self._log(f"could not record reconciliation ({type(exc).__name__})")
        return resolved

    def prune_staging(self) -> int:
        """Delete staged copies of jobs that finished long enough ago."""
        try:
            rows = self.store.expired_staging(self.config.staging_retention_seconds)
        except Exception as exc:
            self._log(f"staging sweep query failed ({type(exc).__name__})")
            return 0
        removed = 0
        for row in rows:
            try:
                self.resolver.remove_staged_directory(row.get("staging_dir") or "")
                self.store.clear_staging(row["id"])
                removed += 1
            except Exception as exc:
                self._log(f"staging sweep failed for {row.get('job_id')} "
                          f"({type(exc).__name__})")
        if removed:
            self._log(f"pruned {removed} staged clip(s)")
        return removed

    # --- adapter selection -------------------------------------------------
    def _adapter_for(self, target):
        """The adapter that executes this destination.

        A target that names its provider (``youtube`` for a channel connected
        through Google OAuth) uses that adapter, and only when that adapter
        really handles the platform. Everything else keeps the deployment's
        default order, which is Upload-Post first — so an existing job, or a
        YouTube target with no selected channel, publishes exactly as before.
        """
        provider = str((target or {}).get("provider") or "").strip().lower()
        platform = (target or {}).get("platform")
        if provider:
            for candidate in self.adapters:
                if str(getattr(candidate, "name", "")).strip().lower() != provider:
                    continue
                try:
                    if candidate.supports(platform):
                        return candidate
                except Exception:
                    continue
                return None
        return adapter_for(platform, self.adapters)

    # --- one destination ---------------------------------------------------
    def _start(self, claim) -> None:
        target = claim["target"]
        thread = threading.Thread(target=self._guarded, args=(claim,),
                                  name=f"publish-{target['platform']}", daemon=True)
        self._remember(target["id"], thread)
        thread.start()

    def _guarded(self, claim) -> None:
        target_id = claim["target"]["id"]
        thread = threading.current_thread()
        try:
            self._process(claim)
        except Exception as exc:          # never leave a target claimed
            self._log(f"{claim['target']['platform']}: unexpected "
                      f"{type(exc).__name__}: {exc}")
            # An unexpected error after the request went out is ambiguous, not
            # a safe retry: ask the store where the dispatch got to.
            try:
                state = self.store.dispatch_state(target_id, self.worker_id)
            except Exception:
                state = None
            try:
                self.store.finish_target(
                    target_id=target_id, worker_id=self.worker_id, ok=False,
                    error_class=INTERNAL_ERROR,
                    error_message=f"{type(exc).__name__}: {exc}", retryable=True,
                    uncertain=state in (DISPATCH_SENDING, DISPATCH_ANSWERED))
            except Exception:
                pass
        finally:
            self._forget(target_id, thread)

    def _process(self, claim) -> None:
        target = claim["target"]
        job = claim["job"]
        platform = target["platform"]
        target_id = target["id"]

        adapter = self._adapter_for(target)
        if adapter is None:
            self._finish(target, PublishResult.failure(
                error_class=PROVIDER_NOT_CONFIGURED,
                error_message=f"No adapter is configured for {platform}."))
            return

        video_path = job.get("staging_file") or ""
        if not video_path or not os.path.isfile(video_path):
            # The staged copy is the durable one; if even it is gone, no retry
            # can help and the job needs the user to publish again.
            self._finish(target, PublishResult.failure(
                error_class=MEDIA_MISSING,
                error_message="The staged clip is no longer on disk."))
            return

        request = PublishRequest(
            platform=platform,
            video_path=video_path,
            filename=job.get("media_filename") or os.path.basename(video_path),
            # A destination's own caption wins; otherwise the job's, which is
            # what every Phase 1 job has.
            title=target.get("title") or job.get("title") or "",
            description=target.get("description") or job.get("description") or "",
            profile=job.get("profile") or "",
            scheduled_at=job.get("scheduled_at"),
            timezone=job.get("timezone") or "UTC",
            # A destination may publish as a connected account (direct YouTube);
            # its own options were validated by the API when the job was made.
            account_id=str(target.get("platform_account_id") or ""),
            options=_target_options(target),
        )

        # Commit "the upload is starting" before anything leaves this process.
        # From here on a crash leaves SENDING behind, and the reclaim will not
        # treat the destination as safely retryable.
        reference = self.store.mark_dispatch(target_id, self.worker_id)
        if reference is None:
            self._log(f"{platform}: lease lost before the upload started; nothing sent")
            return

        loser = self._heartbeat(target_id)
        self._log(f"{platform}: uploading clip {job.get('render_index')} "
                  f"of {job.get('job_id')} (attempt {target['attempts']}, "
                  f"ref {reference})")
        try:
            result = adapter.publish(request)
        except Exception as exc:
            error_class, message, retryable = classify_exception(exc)
            result = PublishResult.failure(error_class=error_class,
                                           error_message=message,
                                           retryable=retryable)
        finally:
            loser.set()

        if result.ok and (result.provider_request_id or result.published_url):
            # Separate, immediate commit: if the process dies between the answer
            # and the success transaction, this id is what makes reconciliation
            # possible instead of a second upload.
            try:
                self.store.note_provider_response(target_id, self.worker_id,
                                                  result.provider_request_id,
                                                  result.published_url)
            except Exception as exc:
                self._log(f"{platform}: could not record the provider id ({type(exc).__name__})")
        elif result.not_sent:
            # The adapter proved nothing was transmitted: the destination may
            # be retried safely, so the dispatch marker goes back.
            try:
                self.store.clear_dispatch(target_id, self.worker_id)
            except Exception as exc:
                self._log(f"{platform}: could not clear the dispatch marker ({type(exc).__name__})")
        self._finish(target, result, dispatched=not result.not_sent)

    def _heartbeat(self, target_id: str) -> threading.Event:
        """Renew the lease in the background while the upload runs."""
        stop = threading.Event()
        interval = max(1.0, self.config.lease_seconds / 3.0)

        def beat():
            while not stop.wait(interval):
                try:
                    held = self.store.heartbeat(target_id, self.worker_id,
                                                self.config.lease_seconds)
                except Exception as exc:
                    self._log(f"heartbeat failed ({type(exc).__name__})")
                    continue
                if not held:
                    self._log(f"lost the lease on {target_id}; the result may be discarded")
                    return

        threading.Thread(target=beat, name=f"heartbeat-{target_id[:8]}",
                         daemon=True).start()
        return stop

    def _finish(self, target, result: PublishResult, *, dispatched: bool = True) -> None:
        """Record the outcome, refusing to call an unknown outcome a failure.

        A timeout, a dropped connection or an internal error *after* the
        request started means the platform may have the clip. Retrying such a
        destination is how one request becomes two public posts, so it is
        recorded as UNCERTAIN instead, with the reason kept for the user.
        """
        uncertain = (not result.ok) and dispatched and is_ambiguous(result.error_class)
        if uncertain:
            result = PublishResult(
                ok=False, provider_request_id=result.provider_request_id,
                published_url=result.published_url,
                error_class=PROVIDER_OUTCOME_UNKNOWN,
                error_message=result.error_message or UNCERTAIN_MESSAGE,
                retryable=False)
        delay = None
        if not result.ok and result.retryable and not uncertain:
            delay = self._delay(int(target["attempts"]),
                                base=self.config.retry_base_seconds,
                                max_seconds=self.config.retry_max_seconds,
                                jitter=self.config.retry_jitter)
        try:
            row = self.store.finish_target(
                target_id=target["id"], worker_id=self.worker_id, ok=result.ok,
                provider_request_id=result.provider_request_id,
                published_url=result.published_url,
                error_class=result.error_class, error_message=result.error_message,
                retryable=result.retryable, retry_after_seconds=delay,
                uncertain=uncertain)
        except Exception as exc:
            self._log(f"{target['platform']}: could not record the outcome "
                      f"({type(exc).__name__})")
            return
        if row is None:
            self._log(f"{target['platform']}: outcome discarded (lease lost)")
        elif result.ok:
            self._log(f"{target['platform']}: published")
        elif uncertain:
            self._log(f"{target['platform']}: outcome unknown; left UNCERTAIN, not retried")
        else:
            next_try = f", retry in {int(delay)}s" if delay else ""
            self._log(f"{target['platform']}: {row.get('status')} "
                      f"({result.error_class or CANCELLED}{next_try})")


def _target_options(target) -> dict:
    """A target's stored provider options, or ``{}``.

    Read defensively: the column is JSON written by the API, but a database
    that was modified by hand must fail this one destination, not the worker.
    """
    raw = (target or {}).get("platform_options")
    if not raw:
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    try:
        import json
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return dict(parsed) if isinstance(parsed, dict) else {}


def main(argv=None) -> int:
    from . import config as publish_config

    config = publish_config.load()
    store = PublishStore(config.database_url, busy_timeout=config.busy_timeout_seconds)
    store.init_schema()
    resolver = MediaResolver(os.environ.get("OUTPUT_DIR", "output"), config.staging_dir)
    resolver.ensure_staging_root()
    adapters = build_adapters(config)

    log = lambda message: print(f"[publisher] {message}", flush=True)
    log(f"starting ({config.fingerprint()})")
    if not config.upload_post_api_key:
        log("no UPLOAD_POST_API_KEY set: destinations will fail with "
            "provider_not_configured rather than uploading anywhere")
    if not config.upload_post_profile:
        log("no UPLOAD_POST_PROFILE set: a job must name its own Upload-Post profile")
    if not (config.youtube_client_id and config.youtube_client_secret
            and config.youtube_redirect_uri and config.youtube_token_encryption_key):
        log("direct YouTube is not configured: youtube destinations publish "
            "through Upload-Post only")

    publisher = Publisher(config, store, resolver, adapters, log=log)

    def _stop(signum, _frame):
        log(f"signal {signum}: finishing in-flight uploads")
        publisher.request_stop()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _stop)
        except (ValueError, OSError):        # not the main thread
            pass
    publisher.run()
    log("stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
