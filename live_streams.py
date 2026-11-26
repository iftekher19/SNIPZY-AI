"""Safe primitives for clear, public HLS and compatible DASH ingestion.

The parser is deliberately separate from the session worker: it has no model
or FFmpeg side effects and can be tested with synthetic playlists. Encrypted
HLS, byte-range segments, local URLs, and non-HTTP schemes are rejected.
"""
from __future__ import annotations

import re
import socket
import hashlib
import json
import math
import os
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse
from urllib.request import Request, urlopen


MAX_PLAYLIST_BYTES = 2 * 1024 * 1024
MAX_SEGMENT_BYTES = 64 * 1024 * 1024
FETCH_TIMEOUT_SECONDS = 30
USER_AGENT = "SNIPZY-Live-Monitor/1.0"
BUFFER_MANIFEST = ".live_buffer.json"
MAX_DASH_SEGMENTS = 1000
YOUTUBE_LIVE_RESOLVE_TTL_SECONDS = 20
_youtube_live_manifest_cache = OrderedDict()
MAX_YOUTUBE_LIVE_CACHE_ENTRIES = 256
_youtube_live_manifest_lock = threading.Lock()


class LiveStreamError(ValueError):
    """A stream is unsupported, malformed, unsafe, or over configured limits."""


@dataclass(frozen=True)
class HlsSegment:
    sequence: int
    duration: float
    url: str


@dataclass(frozen=True)
class HlsPlaylist:
    url: str
    segments: tuple[HlsSegment, ...]
    media_sequence: int
    target_duration: float
    ended: bool
    init_segment_url: str | None = None


class RollingSegmentBuffer:
    """Disk-backed ring buffer with idempotent ingest and render pinning.

    The manifest stores only a digest of the segment identity, never its URL
    (which may contain a signed query token). Segments pinned by an active
    render cannot be evicted. Both time and byte budgets are hard limits.
    """

    def __init__(self, directory, *, max_seconds=120, max_bytes=256 * 1024 * 1024,
                 max_segment_bytes=MAX_SEGMENT_BYTES):
        self.directory = os.path.realpath(directory)
        self.max_seconds = max(1.0, float(max_seconds))
        self.max_bytes = max(1, int(max_bytes))
        self.max_segment_bytes = max(1, int(max_segment_bytes))
        os.makedirs(self.directory, exist_ok=True)
        self._manifest_path = os.path.join(self.directory, BUFFER_MANIFEST)
        self._lock = threading.RLock()
        self._segments = OrderedDict()
        self._pins = {}
        self._load()

    def _load(self):
        try:
            with open(self._manifest_path, encoding="utf-8") as source:
                payload = json.load(source)
        except (OSError, ValueError):
            return
        if not isinstance(payload, dict) or payload.get("schema") != 1:
            return
        for item in payload.get("segments") or []:
            if not isinstance(item, dict):
                continue
            name = item.get("file")
            if not isinstance(name, str) or os.path.basename(name) != name:
                continue
            path = os.path.realpath(os.path.join(self.directory, name))
            try:
                if os.path.commonpath((self.directory, path)) != self.directory:
                    continue
                if os.path.islink(os.path.join(self.directory, name)):
                    continue
                size = os.path.getsize(path)
                if size != int(item.get("size", -1)) or size > self.max_segment_bytes:
                    continue
                segment = {
                    "key": str(item["key"]), "sequence": int(item["sequence"]),
                    "duration": float(item["duration"]), "file": name,
                    "size": size, "sha256": str(item.get("sha256") or ""),
                    "init_segment_digest": item.get("init_segment_digest"),
                }
                if segment["duration"] > 0:
                    self._segments[segment["key"]] = segment
            except (OSError, KeyError, TypeError, ValueError):
                continue
        self._sort_segments()
        keys = set(self._segments)
        for pin_id, segment_keys in (payload.get("pins") or {}).items():
            if isinstance(pin_id, str) and isinstance(segment_keys, list):
                kept = [key for key in segment_keys if key in keys]
                if kept:
                    self._pins[pin_id] = kept
        self._evict()

    def _write_manifest(self):
        from jsonfile import write_json_atomic
        payload = {
            "schema": 1,
            "segments": list(self._segments.values()),
            "pins": self._pins,
        }
        write_json_atomic(self._manifest_path, payload, ensure_ascii=False)

    def _pinned_keys(self):
        return {key for keys in self._pins.values() for key in keys}

    def _sort_segments(self):
        # Reconnects can return finalized media out of order. Keep the ring in
        # sequence order so recent-window selection remains temporal.
        self._segments = OrderedDict(sorted(
            self._segments.items(), key=lambda pair: pair[1]["sequence"]))

    def _totals(self):
        return (sum(item["duration"] for item in self._segments.values()),
                sum(item["size"] for item in self._segments.values()))

    def _evict(self):
        pinned = self._pinned_keys()
        duration, size = self._totals()
        for key in list(self._segments):
            if duration <= self.max_seconds and size <= self.max_bytes:
                break
            if key in pinned:
                continue
            item = self._segments.pop(key)
            duration -= item["duration"]
            size -= item["size"]
            try:
                os.remove(os.path.join(self.directory, item["file"]))
            except OSError:
                pass
        for pin_id in list(self._pins):
            self._pins[pin_id] = [key for key in self._pins[pin_id]
                                  if key in self._segments]
            if not self._pins[pin_id]:
                del self._pins[pin_id]

    def has(self, identity):
        key = hashlib.sha256(str(identity).encode("utf-8")).hexdigest()
        with self._lock:
            return key in self._segments

    def add(self, identity, sequence, duration, payload, *, extension="ts",
            init_segment_digest=None):
        """Atomically store a segment once; return its metadata or None if duplicate."""
        try:
            sequence = int(sequence)
            duration = float(duration)
        except (TypeError, ValueError) as exc:
            raise LiveStreamError("Invalid segment timing metadata.") from exc
        if duration <= 0 or not isinstance(payload, (bytes, bytearray)) or not payload:
            raise LiveStreamError("The live segment is empty or has invalid duration.")
        size = len(payload)
        if size > self.max_segment_bytes or size > self.max_bytes:
            raise LiveStreamError("A live segment exceeds the configured buffer limit.")
        key = hashlib.sha256(str(identity).encode("utf-8")).hexdigest()
        ext = str(extension).lower().lstrip(".")
        if ext not in {"ts", "m4s", "mp4", "aac", "bin"}:
            ext = "bin"
        with self._lock:
            if key in self._segments:
                return None
            if duration > self.max_seconds:
                raise LiveStreamError("A single segment exceeds the rolling window duration.")
            total_duration, total_size = self._totals()
            pinned = self._pinned_keys()
            for old_key in list(self._segments):
                if (total_duration + duration <= self.max_seconds
                        and total_size + size <= self.max_bytes):
                    break
                if old_key in pinned:
                    continue
                old = self._segments.pop(old_key)
                total_duration -= old["duration"]
                total_size -= old["size"]
                try:
                    os.remove(os.path.join(self.directory, old["file"]))
                except OSError:
                    pass
            if (total_duration + duration > self.max_seconds
                    or total_size + size > self.max_bytes):
                raise LiveStreamError(
                    "The rolling buffer is full while earlier segments are in active use.")

            filename = f"segment-{sequence}-{key[:12]}.{ext}"
            target = os.path.join(self.directory, filename)
            fd, temporary = tempfile.mkstemp(prefix=".segment-", suffix=".tmp",
                                             dir=self.directory)
            try:
                with os.fdopen(fd, "wb") as output:
                    output.write(payload)
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(temporary, target)
            except BaseException:
                try:
                    os.remove(temporary)
                except OSError:
                    pass
                raise
            item = {
                "key": key, "sequence": sequence, "duration": duration,
                "file": filename, "size": size,
                "sha256": hashlib.sha256(payload).hexdigest(),
                "init_segment_digest": (str(init_segment_digest)
                                        if init_segment_digest else None),
            }
            self._segments[key] = item
            self._sort_segments()
            self._write_manifest()
            return dict(item)

    def pin_recent(self, seconds, pin_id):
        """Pin the newest segment suffix covering `seconds` until release()."""
        try:
            seconds = max(0.0, float(seconds))
        except (TypeError, ValueError):
            raise LiveStreamError("The requested live clip window is invalid.")
        with self._lock:
            chosen = []
            covered = 0.0
            for key, item in reversed(self._segments.items()):
                chosen.append(key)
                covered += item["duration"]
                if covered >= seconds:
                    break
            chosen.reverse()
            if covered < seconds:
                raise LiveStreamError("Not enough buffered live footage is available yet.")
            self._pins[str(pin_id)] = chosen
            self._write_manifest()
            return [dict(self._segments[key]) for key in chosen]

    def pin_sequence_range(self, start_sequence, end_sequence, pin_id):
        """Pin media segments whose sequence is within a detected window."""
        start_sequence, end_sequence = int(start_sequence), int(end_sequence)
        if end_sequence < start_sequence:
            raise LiveStreamError("The detected live clip window is invalid.")
        with self._lock:
            chosen = [key for key, item in self._segments.items()
                      if start_sequence <= item["sequence"] <= end_sequence]
            if not chosen:
                raise LiveStreamError("The detected event media is no longer buffered.")
            self._pins[str(pin_id)] = chosen
            self._write_manifest()
            return [dict(self._segments[key]) for key in chosen]

    def release(self, pin_id):
        with self._lock:
            self._pins.pop(str(pin_id), None)
            self._evict()
            self._write_manifest()

    def snapshot(self):
        with self._lock:
            return [dict(item) for item in self._segments.values()]

    def clear(self):
        """Remove unpinned buffered segments and persist an empty index."""
        with self._lock:
            pinned = self._pinned_keys()
            for key, item in list(self._segments.items()):
                if key in pinned:
                    continue
                self._segments.pop(key, None)
                try:
                    os.remove(os.path.join(self.directory, item["file"]))
                except OSError:
                    pass
            self._write_manifest()
            return not self._segments


class LiveSessionManager:
    """Bounded async HLS/DASH capture; segments stay on disk, never RAM."""

    def __init__(self, root, *, max_sessions=2, max_sessions_per_owner=1,
                 max_session_seconds=4 * 60 * 60, buffer_seconds=120,
                 buffer_bytes=256 * 1024 * 1024, max_segment_bytes=MAX_SEGMENT_BYTES,
                 max_total_storage_bytes=2 * 1024 * 1024 * 1024,
                 max_clip_bytes=150 * 1024 * 1024,
                 terminal_retention_seconds=24 * 60 * 60,
                 fetch_playlist=None, fetch_resource=None, reserve_minute=None,
                 commit_reservation=None, release_reservation=None,
                 analyze_segment=None, render_clip=None,
                 event_pre_roll=10, event_post_roll=8,
                 event_min_clip_seconds=20, event_max_clip_seconds=60,
                 event_min_score=0.58, event_cooldown_seconds=25,
                 max_clips_per_session=20):
        self.root = os.path.realpath(root)
        os.makedirs(self.root, exist_ok=True)
        self.max_sessions = max(1, int(max_sessions))
        self.max_sessions_per_owner = max(1, int(max_sessions_per_owner))
        self.max_session_seconds = max(60, int(max_session_seconds))
        self.buffer_seconds = max(10, int(buffer_seconds))
        self.buffer_bytes = max(1, int(buffer_bytes))
        self.max_segment_bytes = max(1, int(max_segment_bytes))
        self.max_total_storage_bytes = max(1, int(max_total_storage_bytes))
        self.max_clip_bytes = max(1, int(max_clip_bytes))
        self.terminal_retention_seconds = max(0, int(terminal_retention_seconds))
        self._fetch_playlist = fetch_playlist or fetch_live_playlist
        self._fetch_resource = fetch_resource or fetch_public
        self._reserve_minute = reserve_minute
        self._commit_reservation = commit_reservation
        self._release_reservation = release_reservation
        self._analyze_segment = analyze_segment
        self._render_clip = render_clip
        from live_highlights import LiveEventDetector
        self._detector_options = {
            "pre_roll_seconds": event_pre_roll,
            "post_roll_seconds": event_post_roll,
            "min_clip_seconds": event_min_clip_seconds,
            "max_clip_seconds": event_max_clip_seconds,
            "min_score": event_min_score,
            "cooldown_seconds": event_cooldown_seconds,
        }
        self.max_clips_per_session = max(1, int(max_clips_per_session))
        self._detector_class = LiveEventDetector
        self._sessions = {}
        self._tasks = {}
        self._render_tasks = {}
        self._storage_reservations = {}
        self._lock = None
        self._render_semaphore = None

    def _async_lock(self):
        import asyncio
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    @staticmethod
    def _now():
        return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace(
            "+00:00", "Z")

    def _session_dir(self, session_id):
        if not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
                            str(session_id)):
            raise LiveStreamError("Invalid live session identifier.")
        path = os.path.realpath(os.path.join(self.root, str(session_id)))
        if os.path.dirname(path) != self.root:
            raise LiveStreamError("Invalid live session path.")
        return path

    def _persist(self, session):
        from jsonfile import write_json_atomic
        detector = session.get("detector")
        if detector is not None:
            session["detector_state"] = detector.export_state()
        public = {key: value for key, value in session.items()
                  if key not in {"source_url", "buffer", "stop_event", "directory",
                                 "reserve_minute", "commit_reservation",
                                 "release_reservation", "detector"}}
        public["updated_at"] = self._now()
        write_json_atomic(os.path.join(session["directory"], ".live_session.json"),
                          public, ensure_ascii=False)

    @staticmethod
    def _public(session):
        buffer = session["buffer"]
        segments = buffer.snapshot()
        elapsed = max(0, int((session.get("ended_epoch") or time.time())
                             - session["started_epoch"]))
        return {
            "session_id": session["session_id"],
            "status": session["status"], "stage": session["stage"],
            "started_at": session["started_at"], "duration_seconds": elapsed,
            "segment_count": len(segments),
            "buffered_seconds": round(sum(item["duration"] for item in segments), 2),
            "last_segment_at": session.get("last_segment_at"),
            "reconnect_count": session.get("reconnect_count", 0),
            "last_error": session.get("last_error"),
            "ended_reason": session.get("ended_reason"),
            "last_analysis_at": session.get("last_analysis_at"),
            "analysis_error": session.get("analysis_error"),
            "events": [{key: event.get(key) for key in (
                "event_id", "start_sequence", "end_sequence",
                "start_offset_seconds", "end_offset_seconds", "duration_seconds",
                "confidence", "signals", "selection_method", "status", "error")}
                for event in session.get("events", [])[-100:]],
            "clips": [{key: clip.get(key) for key in (
                "clip_id", "event_id", "status", "confidence", "duration_seconds",
                "selection_method", "error")}
                | ({"url": f"/api/live-sessions/{session['session_id']}/clips/{clip['clip_id']}"}
                   if clip.get("status") == "ready" else {})
                for clip in session.get("clips", [])[-100:]],
            "clip_counts": {
                "rendering": sum(clip.get("status") == "rendering"
                                  for clip in session.get("clips", [])),
                "ready": sum(clip.get("status") == "ready"
                             for clip in session.get("clips", [])),
                "failed": sum(clip.get("status") == "failed"
                              for clip in session.get("clips", [])),
            },
        }

    async def start(self, url, *, owner_id=None, session_id=None,
                    initial_reservation_id=None, reserve_initial=None):
        import asyncio

        source_url = validate_stream_url(url)
        # Confirm this is a live media playlist before allocating the bounded
        # buffer. HTTP work runs off-loop and never logs the submitted URL.
        initial = await asyncio.to_thread(self._fetch_playlist, source_url)
        if initial.ended:
            raise LiveStreamError("This live source has ended; use Generate for a recorded video.")
        if not initial.segments:
            raise LiveStreamError("This live source has no finalized segments yet.")

        async with self._async_lock():
            active = [item for item in self._sessions.values()
                      if item["status"] in ("connecting", "monitoring", "reconnecting", "stopping")]
            if len(active) >= self.max_sessions:
                raise LiveStreamError("The live-monitoring session limit has been reached.")
            owned = [item for item in active
                     if str(item.get("user_id")) == str(owner_id)]
            if owner_id is not None and len(owned) >= self.max_sessions_per_owner:
                raise LiveStreamError("You already have a live-monitoring session running.")

            self._prune_old_buffers()
            reserved_outputs = sum(self._storage_reservations.values())
            required = self._root_bytes() + (len(active) + 1) * self.buffer_bytes + reserved_outputs
            if required > self.max_total_storage_bytes:
                raise LiveStreamError(
                    "Live monitoring storage is full. Remove old session data or increase LIVE_MAX_TOTAL_STORAGE_MB.")

            session_id = str(uuid.UUID(str(session_id))) if session_id else str(uuid.uuid4())
            if session_id in self._sessions:
                raise LiveStreamError("This live session identifier is already in use.")

            directory = self._session_dir(session_id)
            os.makedirs(directory, mode=0o700, exist_ok=False)
            source_path = os.path.join(directory, ".live_source_url")
            fd = os.open(source_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as target:
                target.write(source_url)
            buffer = RollingSegmentBuffer(
                directory, max_seconds=self.buffer_seconds,
                max_bytes=self.buffer_bytes,
                max_segment_bytes=self.max_segment_bytes)
            if reserve_initial is not None:
                try:
                    initial_reservation_id = await reserve_initial(
                        str(owner_id), session_id)
                except BaseException:
                    import shutil
                    shutil.rmtree(directory, ignore_errors=True)
                    raise
            session = {
                "session_id": session_id,
                "user_id": str(owner_id) if owner_id is not None else None,
                "directory": directory, "source_url": source_url,
                "started_epoch": time.time(), "started_at": self._now(),
                "ended_epoch": None,
                "status": "connecting", "stage": "ingesting_live",
                "last_segment_at": None, "last_error": None,
                "reconnect_count": 0, "consecutive_errors": 0,
                "ended_reason": None, "buffer": buffer,
                "reservation_ids": ([str(initial_reservation_id)]
                                    if initial_reservation_id else []),
                "committed_reservation_ids": [],
                "reserve_minute": self._reserve_minute,
                "commit_reservation": self._commit_reservation,
                "release_reservation": self._release_reservation,
                "init_segment_file": None,
                "init_segment_digest": None,
                "detector": self._detector_class(
                    session_id, **self._detector_options),
                "events": [], "clips": [],
                "last_analysis_at": None, "analysis_error": None,
                "stop_event": asyncio.Event(),
            }
            self._sessions[session_id] = session
            self._persist(session)
            self._tasks[session_id] = asyncio.create_task(
                self._run(session, initial), name=f"live-{session_id}")
            return self._public(session)

    async def _bill_elapsed(self, session, *, final=False):
        """Reserve/commit whole minutes as actually monitored; never run cloud
        capture beyond the amount currently reserved.
        """
        reserve = session.get("reserve_minute")
        if reserve is None:
            return True
        elapsed = max(0.0, time.time() - session["started_epoch"])
        reservations = session.setdefault("reservation_ids", [])
        committed = set(session.setdefault("committed_reservation_ids", []))
        needed = (math.ceil(elapsed / 60.0) if elapsed > 0 else 0) if final else max(
            1, math.ceil(elapsed / 60.0))
        while len(reservations) < needed:
            try:
                reservation_id = await reserve(session["user_id"], session["session_id"])
            except Exception as exc:
                session["last_error"] = type(exc).__name__
                session["status"] = "failed"
                session["ended_reason"] = "quota_limit"
                return False
            if not reservation_id:
                session["status"] = "failed"
                session["ended_reason"] = "quota_limit"
                return False
            reservations.append(str(reservation_id))
            self._persist(session)

        for index, reservation_id in enumerate(reservations):
            should_commit = elapsed >= (index + 1) * 60 or (
                final and elapsed > index * 60)
            if reservation_id in committed or not should_commit:
                continue
            commit = session.get("commit_reservation")
            if commit is None:
                continue
            try:
                await commit(reservation_id)
            except Exception as exc:
                session["last_error"] = type(exc).__name__
                session["status"] = "failed"
                session["ended_reason"] = "billing_error"
                return False
            committed.add(reservation_id)
            session["committed_reservation_ids"] = sorted(committed)
            self._persist(session)

        if final:
            release = session.get("release_reservation")
            if release is not None:
                for reservation_id in reservations:
                    if reservation_id in committed:
                        continue
                    try:
                        await release(reservation_id)
                    except Exception as exc:
                        session["last_error"] = type(exc).__name__
                        session["ended_reason"] = "billing_error"
                        session["status"] = "failed"
                        return False
        return True

    async def _run(self, session, initial=None):
        import asyncio

        playlist = initial
        session_id = session["session_id"]
        try:
            while not session["stop_event"].is_set():
                elapsed = time.time() - session["started_epoch"]
                if elapsed >= self.max_session_seconds:
                    session["ended_reason"] = "session_limit"
                    session["status"] = "completed"
                    break
                try:
                    if not await self._bill_elapsed(session):
                        break
                    if playlist is None:
                        playlist = await asyncio.to_thread(
                            self._fetch_playlist, session["source_url"])
                    await self._ensure_init_segment(session, playlist)
                    session["last_success_at"] = self._now()
                    session["consecutive_errors"] = 0
                    session["last_error"] = None
                    session["status"] = "monitoring"
                    session["stage"] = "ingesting_live"
                    for segment in playlist.segments:
                        if session["stop_event"].is_set():
                            break
                        if not await self._bill_elapsed(session):
                            break
                        parsed_segment = urlparse(segment.url)
                        # CDNs often rotate signed query tokens on every
                        # playlist refresh. Keying the ring buffer by the full
                        # URL would ingest the same media sequence repeatedly.
                        identity = "{}:{}:{}".format(
                            segment.sequence, parsed_segment.netloc,
                            parsed_segment.path)
                        if session["buffer"].has(identity):
                            continue
                        payload = await asyncio.to_thread(
                            self._fetch_resource, segment.url,
                            max_bytes=self.max_segment_bytes)
                        path = urlparse(segment.url).path.lower()
                        extension = os.path.splitext(path)[1].lstrip(".") or "ts"
                        stored_segment = session["buffer"].add(
                            identity, segment.sequence, segment.duration,
                            payload, extension=extension,
                            init_segment_digest=session.get("init_segment_digest"))
                        session["last_segment_at"] = self._now()
                        if self._analyze_segment is not None and stored_segment:
                            await self._analyze_new_segment(
                                session, segment.sequence, segment.duration,
                                os.path.join(session["directory"], stored_segment["file"]))
                        self._persist(session)
                    if session["stop_event"].is_set():
                        break
                    if session["status"] == "failed":
                        break
                    if playlist.ended:
                        await self._finish_open_event(session)
                        session["status"] = "completed"
                        session["ended_reason"] = "stream_ended"
                        break
                    delay = max(1.0, min(15.0,
                                         (playlist.target_duration or 6.0) / 2.0))
                    playlist = None
                    try:
                        await asyncio.wait_for(session["stop_event"].wait(), timeout=delay)
                    except asyncio.TimeoutError:
                        pass
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    session["consecutive_errors"] += 1
                    session["reconnect_count"] += 1
                    session["last_error"] = type(exc).__name__
                    session["status"] = "reconnecting"
                    session["stage"] = "reconnecting"
                    self._persist(session)
                    if session["consecutive_errors"] >= 5:
                        session["status"] = "failed"
                        session["ended_reason"] = "reconnect_limit"
                        break
                    delay = min(30.0, 2.0 ** min(session["consecutive_errors"], 5))
                    try:
                        await asyncio.wait_for(session["stop_event"].wait(), timeout=delay)
                    except asyncio.TimeoutError:
                        pass
                    playlist = None
            if session["status"] not in ("completed", "failed"):
                await self._finish_open_event(session)
                session["status"] = "cancelled"
                session["ended_reason"] = "stopped_by_user"
        except asyncio.CancelledError:
            session["status"] = "cancelled"
            session["ended_reason"] = "worker_stopped"
            raise
        finally:
            if session.get("detector") is not None and session["status"] not in (
                    "completed", "failed"):
                await self._finish_open_event(session)
            await self._bill_elapsed(session, final=True)
            if session["status"] in ("completed", "failed", "cancelled"):
                session["ended_epoch"] = session.get("ended_epoch") or time.time()
            session["stage"] = session["status"].lower()
            self._persist(session)
            if session["status"] in ("completed", "failed", "cancelled"):
                try:
                    os.remove(os.path.join(session["directory"], ".live_source_url"))
                except OSError:
                    pass
            self._tasks.pop(session_id, None)

    async def _analyze_new_segment(self, session, sequence, duration, path):
        import asyncio
        init_path = None
        digest = session.get("init_segment_digest")
        if digest and re.fullmatch(r"[0-9a-f]{64}", str(digest)):
            candidate = os.path.join(session["directory"], f".init-{digest[:20]}.mp4")
            if os.path.isfile(candidate):
                init_path = candidate
        session["stage"] = "analyzing_live_segment"
        try:
            metrics = await asyncio.to_thread(
                self._analyze_segment, path, init_segment_path=init_path)
            session["analysis_error"] = None
            session["last_analysis_at"] = self._now()
            event = session["detector"].update(sequence, duration, metrics)
            if event is not None:
                await self._schedule_live_event(session, event)
        except Exception as exc:
            session["analysis_error"] = f"Segment analysis failed ({type(exc).__name__})."
            session["last_error"] = type(exc).__name__
        finally:
            session["stage"] = ("rendering_live_clip" if any(
                clip.get("status") == "rendering" for clip in session.get("clips", []))
                else "ingesting_live")
            self._persist(session)

    async def _finish_open_event(self, session):
        detector = session.get("detector")
        if detector is None:
            return
        event = detector.finish()
        if event is not None:
            await self._schedule_live_event(session, event)

    async def _schedule_live_event(self, session, event):
        import asyncio
        if any(item.get("event_id") == event["event_id"]
               for item in session.get("events", [])):
            return
        clip_id = event["event_id"]
        if len(session.get("clips", [])) >= self.max_clips_per_session:
            event.update({"status": "skipped", "error": "session_clip_limit"})
            session.setdefault("events", []).append(event)
            self._persist(session)
            return
        event["status"] = "rendering" if self._render_clip is not None else "detected"
        session.setdefault("events", []).append(event)
        clip = {
            "clip_id": clip_id, "event_id": clip_id,
            "status": "rendering" if self._render_clip is not None else "detected",
            "confidence": event["confidence"],
            "duration_seconds": event["duration_seconds"],
            "selection_method": event["selection_method"],
            "file": None, "error": None,
        }
        session.setdefault("clips", []).append(clip)
        self._persist(session)
        if self._render_clip is not None:
            task = asyncio.create_task(
                self._render_live_event(session, event, clip),
                name=f"live-render-{clip_id}")
            self._render_tasks[clip_id] = task
            task.add_done_callback(
                lambda _task, key=clip_id: self._render_tasks.pop(key, None))

    async def _render_live_event(self, session, event, clip):
        import asyncio
        pin_id = event["event_id"]
        storage_reserved = False
        try:
            if self._render_semaphore is None:
                self._render_semaphore = asyncio.Semaphore(1)
            async with self._render_semaphore:
                async with self._async_lock():
                    active_count = sum(item["status"] in (
                        "connecting", "monitoring", "reconnecting", "stopping")
                        for item in self._sessions.values())
                    reserved_outputs = sum(self._storage_reservations.values())
                    required = (self._root_bytes() + active_count * self.buffer_bytes
                                + reserved_outputs + self.max_clip_bytes)
                    if required > self.max_total_storage_bytes:
                        raise LiveStreamError(
                            "Live storage limit reached; this event was not rendered.")
                    self._storage_reservations[clip["clip_id"]] = self.max_clip_bytes
                    storage_reserved = True
                session["stage"] = "rendering_live_clip"
                self._persist(session)
                entries = session["buffer"].pin_sequence_range(
                    event["start_sequence"], event["end_sequence"], pin_id)
                render_inputs = []
                for item in entries:
                    init_path = None
                    digest = item.get("init_segment_digest")
                    if digest and re.fullmatch(r"[0-9a-f]{64}", str(digest)):
                        candidate = os.path.join(
                            session["directory"], f".init-{digest[:20]}.mp4")
                        if os.path.isfile(candidate):
                            init_path = candidate
                    if item["file"].lower().endswith(".m4s") and not init_path:
                        raise LiveStreamError(
                            "The fMP4 initialization segment is no longer available.")
                    render_inputs.append({
                        "path": os.path.join(session["directory"], item["file"]),
                        "duration": item["duration"], "init_path": init_path,
                    })
                clip_dir = os.path.join(session["directory"], "clips")
                os.makedirs(clip_dir, exist_ok=True)
                target = os.path.join(clip_dir, f"{clip['clip_id']}.mp4")
                if os.path.isfile(target) and os.path.getsize(target) > 1024:
                    from live_clipper import validate_output
                    info = await asyncio.to_thread(validate_output, target)
                else:
                    info = await asyncio.to_thread(
                        self._render_clip, render_inputs, target,
                        work_dir=session["directory"])
                if not os.path.isfile(target) or os.path.getsize(target) <= 0:
                    raise LiveStreamError("The live clip renderer produced no playable output.")
                if os.path.getsize(target) > self.max_clip_bytes:
                    os.remove(target)
                    raise LiveStreamError("The rendered live clip exceeded its configured storage limit.")
                clip.update({
                    "status": "ready", "file": os.path.relpath(
                        target, session["directory"]),
                    "duration_seconds": info.get("duration_seconds",
                                                  clip["duration_seconds"]),
                    "has_audio": info.get("has_audio"),
                    "encoder": info.get("encoder"),
                    "file_size_bytes": os.path.getsize(target),
                })
                event["status"] = "ready"
        except Exception as exc:
            clip["status"] = "failed"
            clip["error"] = f"Clip render failed ({type(exc).__name__})."
            event["status"] = "failed"
            event["error"] = clip["error"]
            session["last_error"] = type(exc).__name__
        finally:
            if storage_reserved:
                self._storage_reservations.pop(clip["clip_id"], None)
            try:
                session["buffer"].release(pin_id)
            except Exception:
                pass
            session["stage"] = ("rendering_live_clip" if any(
                item.get("status") == "rendering" for item in session.get("clips", []))
                else session.get("status", "monitoring").lower())
            self._persist(session)

    def _root_bytes(self):
        total = 0
        for directory, _subdirs, files in os.walk(self.root):
            for filename in files:
                try:
                    total += os.path.getsize(os.path.join(directory, filename))
                except OSError:
                    continue
        return total

    def _prune_old_buffers(self):
        """Expire only old terminal capture segments; preserve session records
        and any user-facing clip artifacts in the same directory.
        """
        from jsonfile import write_json_atomic
        cutoff = time.time() - self.terminal_retention_seconds
        try:
            names = os.listdir(self.root)
        except OSError:
            return
        terminal = {"completed", "failed", "cancelled"}
        for name in names:
            try:
                session_id = str(uuid.UUID(name))
                directory = self._session_dir(session_id)
                manifest = os.path.join(directory, ".live_session.json")
                with open(manifest, encoding="utf-8") as source:
                    state = json.load(source)
                if state.get("status") not in terminal:
                    continue
                updated_at = datetime.fromisoformat(
                    str(state.get("updated_at", "")).replace("Z", "+00:00")).timestamp()
                if updated_at > cutoff:
                    continue
                buffer = RollingSegmentBuffer(
                    directory, max_seconds=self.buffer_seconds,
                    max_bytes=self.buffer_bytes,
                    max_segment_bytes=self.max_segment_bytes)
                if not buffer.clear():
                    continue
                for init_file in os.listdir(directory):
                    if not re.fullmatch(r"\.init-[0-9a-f]{20}\.mp4", init_file):
                        continue
                    try:
                        os.remove(os.path.join(directory, init_file))
                    except OSError:
                        pass
                state["init_segment_file"] = None
                state["init_segment_digest"] = None
                state["buffer_expired_at"] = self._now()
                write_json_atomic(manifest, state, ensure_ascii=False)
            except (OSError, ValueError, TypeError, LiveStreamError):
                continue

    async def _ensure_init_segment(self, session, playlist):
        """Persist the current clear fMP4 initialization segment once.

        The signed init URL is used only for the fetch and represented in state
        by a digest. Replacing a stream map removes its old unpinned init file.
        """
        import asyncio
        init_url = playlist.init_segment_url
        if not init_url:
            return
        digest = hashlib.sha256(init_url.encode("utf-8")).hexdigest()
        if (session.get("init_segment_digest") == digest
                and session.get("init_segment_file")
                and os.path.isfile(os.path.join(
                    session["directory"], session["init_segment_file"]))):
            return
        payload = await asyncio.to_thread(
            self._fetch_resource, init_url, max_bytes=self.max_segment_bytes)
        if not payload or len(payload) > self.max_segment_bytes:
            raise LiveStreamError("The HLS initialization segment is empty or too large.")
        filename = f".init-{digest[:20]}.mp4"
        target = os.path.join(session["directory"], filename)
        fd, temporary = tempfile.mkstemp(prefix=".init-", suffix=".tmp",
                                         dir=session["directory"])
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(payload)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, target)
        except BaseException:
            try:
                os.remove(temporary)
            except OSError:
                pass
            raise
        session["init_segment_file"] = filename
        session["init_segment_digest"] = digest
        self._persist(session)

    async def status(self, session_id):
        async with self._async_lock():
            session = self._sessions.get(str(session_id))
            return self._public(session) if session else None

    async def owner_record(self, session_id):
        """Return the minimal ownership record used by the API tenant guard."""
        async with self._async_lock():
            session = self._sessions.get(str(session_id))
            return {"user_id": session.get("user_id")} if session else None

    async def stop(self, session_id):
        import asyncio

        async with self._async_lock():
            session = self._sessions.get(str(session_id))
            if session is None:
                return None
            if session["status"] in ("completed", "failed", "cancelled"):
                return self._public(session)
            session["status"] = "stopping"
            session["stop_event"].set()
            self._persist(session)
            task = self._tasks.get(str(session_id))
        if task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=3.0)
            except asyncio.TimeoutError:
                pass
        return self._public(session)

    async def recover(self):
        """Resume persisted monitoring sessions after a worker process restart."""
        import asyncio

        try:
            entries = os.listdir(self.root)
        except OSError:
            return 0
        restored = 0
        async with self._async_lock():
            for name in entries:
                try:
                    session_id = str(uuid.UUID(name))
                    directory = self._session_dir(session_id)
                    with open(os.path.join(directory, ".live_session.json"),
                              encoding="utf-8") as source:
                        state = json.load(source)
                    persisted_status = state.get("status")
                    active_status = persisted_status in (
                        "connecting", "monitoring", "reconnecting", "stopping")
                    terminal_status = persisted_status in (
                        "completed", "failed", "cancelled")
                    if not active_status and not terminal_status:
                        continue
                    source_url = ""
                    if active_status:
                        with open(os.path.join(directory, ".live_source_url"),
                                  encoding="utf-8") as source:
                            source_url = source.read().strip()
                        if not source_url:
                            continue
                        source_url = validate_stream_url(source_url)
                    started_at = state.get("started_at") or self._now()
                    started_epoch = float(state.get("started_epoch") or time.time())
                    session = {
                        **{key: state.get(key) for key in (
                            "session_id", "user_id", "last_segment_at", "last_error",
                            "reconnect_count", "consecutive_errors", "ended_reason")},
                        "session_id": session_id, "directory": directory,
                        "source_url": source_url,
                        "started_epoch": started_epoch, "started_at": started_at,
                        "ended_epoch": state.get("ended_epoch"),
                        "status": "reconnecting" if active_status else persisted_status,
                        "stage": "reconnecting" if active_status else persisted_status.lower(),
                        "buffer": RollingSegmentBuffer(
                            directory, max_seconds=self.buffer_seconds,
                            max_bytes=self.buffer_bytes,
                            max_segment_bytes=self.max_segment_bytes),
                        "reservation_ids": list(state.get("reservation_ids") or []),
                        "committed_reservation_ids": list(
                            state.get("committed_reservation_ids") or []),
                        "reserve_minute": self._reserve_minute,
                        "commit_reservation": self._commit_reservation,
                        "release_reservation": self._release_reservation,
                        "detector": self._detector_class.from_state(
                            session_id, state.get("detector_state"),
                            **self._detector_options),
                        "events": list(state.get("events") or []),
                        "clips": list(state.get("clips") or []),
                        "last_analysis_at": state.get("last_analysis_at"),
                        "analysis_error": state.get("analysis_error"),
                        "init_segment_file": (state.get("init_segment_file")
                                              if isinstance(state.get("init_segment_file"), str)
                                              and os.path.basename(state["init_segment_file"]) == state["init_segment_file"]
                                              else None),
                        "init_segment_digest": state.get("init_segment_digest"),
                        "stop_event": asyncio.Event(),
                    }
                    self._sessions[session_id] = session
                    if active_status:
                        self._tasks[session_id] = asyncio.create_task(self._run(session))
                    for event in session["events"]:
                        clip = next((item for item in session["clips"]
                                     if item.get("clip_id") == event.get("event_id")), None)
                        if (clip is not None and clip.get("status") == "rendering"
                                and self._render_clip is not None):
                            task = asyncio.create_task(
                                self._render_live_event(session, event, clip),
                                name=f"live-render-{clip['clip_id']}")
                            self._render_tasks[clip["clip_id"]] = task
                            task.add_done_callback(
                                lambda _task, key=clip["clip_id"]:
                                self._render_tasks.pop(key, None))
                    restored += 1
                except (OSError, ValueError, LiveStreamError, TypeError):
                    continue
        return restored

    async def purge_owner(self, owner_id):
        """Stop and remove this owner's session data as part of account erasure."""
        import asyncio
        async with self._async_lock():
            session_ids = [sid for sid, item in self._sessions.items()
                           if str(item.get("user_id")) == str(owner_id)]
        for session_id in session_ids:
            await self.stop(session_id)
            capture_task = self._tasks.get(session_id)
            if capture_task is not None:
                await asyncio.gather(capture_task, return_exceptions=True)
            async with self._async_lock():
                session = self._sessions.pop(session_id, None)
            if session:
                import shutil
                tasks = [self._render_tasks.get(clip.get("clip_id"))
                         for clip in session.get("clips", [])]
                tasks = [task for task in tasks if task is not None]
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
                shutil.rmtree(session["directory"], ignore_errors=True)
        return len(session_ids)

    async def stop_all(self):
        """Stop active workers during a graceful application shutdown."""
        async with self._async_lock():
            session_ids = list(self._tasks)
        for session_id in session_ids:
            await self.stop(session_id)
        capture_tasks = list(self._tasks.values())
        if capture_tasks:
            await asyncio.gather(*capture_tasks, return_exceptions=True)
        tasks = list(self._render_tasks.values())
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def clip_path(self, session_id, clip_id):
        """Resolve only a validated, ready clip path from session state."""
        try:
            safe_clip_id = str(uuid.UUID(str(clip_id)))
            directory = self._session_dir(session_id)
        except (ValueError, TypeError, LiveStreamError):
            return None
        async with self._async_lock():
            session = self._sessions.get(str(session_id))
            if session is None:
                return None
            clip = next((item for item in session.get("clips", [])
                         if item.get("clip_id") == safe_clip_id
                         and item.get("status") == "ready"), None)
            if clip is None or not isinstance(clip.get("file"), str):
                return None
            path = os.path.realpath(os.path.join(directory, clip["file"]))
            clips_root = os.path.realpath(os.path.join(directory, "clips"))
            if (os.path.commonpath((clips_root, path)) != clips_root
                    or not os.path.isfile(path)):
                return None
            return path


def validate_stream_url(url: str) -> str:
    """Validate an HTTP(S) stream URL and reject embedded credentials."""
    if not isinstance(url, str) or len(url) > 2048:
        raise LiveStreamError("Enter an HTTP or HTTPS stream URL under 2048 characters.")
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise LiveStreamError("Only public HTTP or HTTPS stream URLs are supported.")
    if parsed.username is not None or parsed.password is not None:
        raise LiveStreamError("Stream URLs must not contain embedded credentials.")
    from security_utils import UnsafeURLError, assert_public_url
    try:
        return assert_public_url(url.strip())
    except UnsafeURLError as exc:
        raise LiveStreamError("This stream URL cannot be fetched safely.") from exc


def _absolute_http_url(base_url: str, value: str) -> str:
    candidate = urljoin(base_url, value.strip())
    parsed = urlparse(candidate)
    if (parsed.scheme.lower() not in ("http", "https") or not parsed.hostname
            or parsed.username is not None or parsed.password is not None):
        raise LiveStreamError("The live manifest contains an unsupported media URL.")
    return candidate


def _attributes(value: str) -> dict[str, str]:
    attributes = {}
    for match in re.finditer(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)', value):
        raw = match.group(2).strip()
        attributes[match.group(1)] = raw[1:-1] if raw.startswith('"') else raw
    return attributes


def parse_hls_playlist(base_url: str, body: str, *, max_bandwidth: int = 12_000_000):
    """Parse a master or media playlist without fetching any referenced URL.

    For a master playlist, return a selected variant URL. For a media playlist,
    return an immutable `HlsPlaylist` with sequence-numbered, de-duplicable
    segment references and an optional fMP4 initialization segment.
    """
    if not isinstance(body, str) or len(body.encode("utf-8")) > MAX_PLAYLIST_BYTES:
        raise LiveStreamError("The HLS playlist exceeds the configured size limit.")
    lines = [line.strip() for line in body.lstrip("\ufeff").splitlines() if line.strip()]
    if not lines or lines[0] != "#EXTM3U":
        raise LiveStreamError("The URL did not return a valid HLS playlist.")

    variants = []
    pending_bandwidth = None
    for line in lines[1:]:
        if line.startswith("#EXT-X-STREAM-INF:"):
            attrs = _attributes(line.split(":", 1)[1])
            try:
                pending_bandwidth = int(attrs.get("BANDWIDTH", "0"))
            except ValueError:
                pending_bandwidth = 0
        elif pending_bandwidth is not None and not line.startswith("#"):
            variants.append((pending_bandwidth, _absolute_http_url(base_url, line)))
            pending_bandwidth = None
    if variants:
        under_cap = [item for item in variants if item[0] <= max(1, int(max_bandwidth))]
        return max(under_cap or variants, key=lambda item: item[0])[1]

    media_sequence = 0
    target_duration = 0.0
    next_duration = None
    sequence = None
    ended = False
    init_url = None
    segments = []
    for line in lines[1:]:
        if line.startswith("#EXT-X-KEY:") or line.startswith("#EXT-X-SESSION-KEY:"):
            attrs = _attributes(line.split(":", 1)[1])
            if attrs.get("METHOD", "NONE").upper() != "NONE":
                raise LiveStreamError("Encrypted or DRM-protected HLS streams are not supported.")
        elif line.startswith("#EXT-X-BYTERANGE:"):
            raise LiveStreamError("HLS byte-range segments are not supported by live monitoring.")
        elif line.startswith("#EXT-X-MAP:"):
            attrs = _attributes(line.split(":", 1)[1])
            if not attrs.get("URI"):
                raise LiveStreamError("The HLS initialization segment is missing its URL.")
            init_url = _absolute_http_url(base_url, attrs["URI"])
        elif line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            try:
                media_sequence = int(line.split(":", 1)[1])
            except ValueError as exc:
                raise LiveStreamError("The HLS media sequence is invalid.") from exc
            sequence = media_sequence
        elif line.startswith("#EXT-X-TARGETDURATION:"):
            try:
                target_duration = float(line.split(":", 1)[1])
            except ValueError as exc:
                raise LiveStreamError("The HLS target duration is invalid.") from exc
        elif line.startswith("#EXTINF:"):
            try:
                next_duration = float(line.split(":", 1)[1].split(",", 1)[0])
            except ValueError as exc:
                raise LiveStreamError("An HLS segment duration is invalid.") from exc
            if next_duration <= 0:
                raise LiveStreamError("HLS segments must have a positive duration.")
        elif line == "#EXT-X-ENDLIST":
            ended = True
        elif line.startswith("#EXT-X-PLAYLIST-TYPE:VOD"):
            ended = True
        elif line.startswith("#EXT-X-PART:") or line.startswith("#EXT-X-PRELOAD-HINT:"):
            # Low-latency HLS partials can overlap the finalized segment list;
            # consuming both causes duplicate media and invalid timestamps.
            continue
        elif line.startswith("#"):
            continue
        else:
            if next_duration is None:
                raise LiveStreamError("An HLS media segment has no EXTINF duration.")
            if sequence is None:
                sequence = media_sequence
            segments.append(HlsSegment(
                sequence=sequence,
                duration=next_duration,
                url=_absolute_http_url(base_url, line),
            ))
            sequence += 1
            next_duration = None

    if not segments and not ended:
        raise LiveStreamError("The HLS playlist contains no finalized media segments yet.")
    return HlsPlaylist(
        url=base_url, segments=tuple(segments), media_sequence=media_sequence,
        target_duration=target_duration, ended=ended, init_segment_url=init_url,
    )


def fetch_public(url: str, *, max_bytes: int) -> bytes:
    """Fetch one public resource with bounded response size and guarded DNS.

    The socket guard remains active through redirects and connection-time name
    resolution, closing the DNS rebinding and private redirect gaps for urllib.
    The URL is never included in an exception message or log.
    """
    validate_stream_url(url)
    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive")
    import ssrf_guard
    request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    try:
        with ssrf_guard.guarded(), urlopen(request, timeout=FETCH_TIMEOUT_SECONDS) as response:
            length = response.headers.get("Content-Length")
            if length:
                try:
                    if int(length) > max_bytes:
                        raise LiveStreamError("A live-stream resource exceeded its size limit.")
                except ValueError:
                    pass
            chunks = []
            total = 0
            while True:
                chunk = response.read(min(64 * 1024, max_bytes + 1 - total))
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise LiveStreamError("A live-stream resource exceeded its size limit.")
                chunks.append(chunk)
            return b"".join(chunks)
    except LiveStreamError:
        raise
    except (OSError, socket.timeout) as exc:
        raise LiveStreamError(
            f"Could not fetch a live-stream resource ({type(exc).__name__}).") from exc


def fetch_hls_playlist(url: str, *, max_bandwidth: int = 12_000_000):
    """Fetch an HLS manifest and select a clear media playlist if needed."""
    safe_url = validate_stream_url(url)
    body = fetch_public(safe_url, max_bytes=MAX_PLAYLIST_BYTES).decode("utf-8", "replace")
    parsed = parse_hls_playlist(safe_url, body, max_bandwidth=max_bandwidth)
    if isinstance(parsed, str):
        selected = parsed
        body = fetch_public(selected, max_bytes=MAX_PLAYLIST_BYTES).decode(
            "utf-8", "replace")
        parsed = parse_hls_playlist(selected, body, max_bandwidth=max_bandwidth)
        if isinstance(parsed, str):
            raise LiveStreamError("Nested HLS master playlists are not supported.")
    return parsed


def _xml_children(element, name):
    return [child for child in list(element)
            if child.tag.rsplit("}", 1)[-1] == name]


def _xml_child(element, name):
    return next(iter(_xml_children(element, name)), None)


def _iso_duration_seconds(value, *, default=0.0):
    if not value:
        return default
    match = re.fullmatch(
        r"P(?:(?P<days>[\d.]+)D)?(?:T(?:(?P<hours>[\d.]+)H)?"
        r"(?:(?P<minutes>[\d.]+)M)?(?:(?P<seconds>[\d.]+)S)?)?", value)
    if not match:
        raise LiveStreamError("The DASH manifest contains an invalid duration.")
    parts = {key: float(number or 0.0) for key, number in match.groupdict().items()}
    return (parts["days"] * 86400 + parts["hours"] * 3600
            + parts["minutes"] * 60 + parts["seconds"])


def _dash_time(value):
    if not value:
        return None
    try:
        normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
        parsed = datetime.fromisoformat(normalized)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except (ValueError, OverflowError):
        raise LiveStreamError("The DASH manifest has an invalid availability timestamp.") from None


def _dash_base(parent_url, element):
    base = _xml_child(element, "BaseURL")
    return _absolute_http_url(parent_url, (base.text or "").strip()) if base is not None else parent_url


def _expand_dash_template(template, *, representation_id, bandwidth, number, time_value):
    if not template:
        raise LiveStreamError("The DASH manifest is missing a segment URL template.")
    sentinel = "\x00DOLLAR\x00"
    template = template.replace("$$", sentinel)

    def replace(match):
        name, format_spec = match.groups()
        value = {
            "RepresentationID": representation_id or "",
            "Bandwidth": str(bandwidth or 0),
            "Number": str(number),
            "Time": str(time_value),
        }[name]
        if format_spec and name in ("Number", "Time"):
            width = int(re.search(r"%0(\d+)d", format_spec).group(1))
            value = value.zfill(width)
        return value

    expanded = re.sub(
        r"\$(RepresentationID|Bandwidth|Number|Time)(%0\d+d)?\$",
        replace, template)
    if "$" in expanded:
        raise LiveStreamError("The DASH manifest uses an unsupported segment template token.")
    return expanded.replace(sentinel, "$")


def _dash_representation_data(root, period, base_url, max_bandwidth):
    period_base = _dash_base(base_url, period)
    adaptations = _xml_children(period, "AdaptationSet")
    audio_adaptations = []
    video_options = []
    for adaptation in adaptations:
        content_type = (adaptation.get("contentType") or "").lower()
        mime = (adaptation.get("mimeType") or "").lower()
        adaptation_codecs = (adaptation.get("codecs") or "").lower()
        reps = _xml_children(adaptation, "Representation")
        if not reps and (content_type or mime):
            reps = [adaptation]
        is_audio = content_type == "audio" or mime.startswith("audio/")
        is_video = content_type == "video" or mime.startswith("video/")
        if is_audio:
            audio_adaptations.append(adaptation)
            continue
        if not is_video:
            continue
        for representation in reps:
            codecs = (representation.get("codecs") or adaptation_codecs).lower()
            try:
                bandwidth = int(representation.get("bandwidth") or 0)
            except ValueError:
                bandwidth = 0
            rep_base = _dash_base(_dash_base(period_base, adaptation), representation)
            video_options.append((bandwidth, adaptation, representation, rep_base, codecs))
    if not video_options:
        raise LiveStreamError("The DASH manifest has no supported video representation.")
    under_cap = [item for item in video_options if item[0] <= max(1, int(max_bandwidth))]
    bandwidth, adaptation, representation, rep_base, codecs = max(
        under_cap or video_options, key=lambda item: item[0])

    audio_codecs = ("mp4a", "aac", "ac-3", "ec-3", "opus", "vorbis", "alac")
    muxed_audio = any(codec in codecs for codec in audio_codecs)
    if audio_adaptations and not muxed_audio:
        raise LiveStreamError(
            "DASH sources with separate audio and video tracks are not supported yet; use a muxed representation or HLS.")

    inherited_templates = [
        _xml_child(root, "SegmentTemplate"),
        _xml_child(period, "SegmentTemplate"),
        _xml_child(adaptation, "SegmentTemplate"),
        _xml_child(representation, "SegmentTemplate"),
    ]
    template = {}
    timeline = None
    for source in inherited_templates:
        if source is None:
            continue
        template.update(source.attrib)
        found_timeline = _xml_child(source, "SegmentTimeline")
        if found_timeline is not None:
            timeline = found_timeline
    return (bandwidth, adaptation, representation, rep_base, codecs,
            template, timeline)


def parse_dash_mpd(base_url: str, body: str, *, max_bandwidth=12_000_000,
                   recent_window_seconds=120, now_epoch=None):
    """Parse bounded clear DASH SegmentTemplate or SegmentList media.

    Only muxed video/audio representations can be rendered by this pipeline.
    DRM, SegmentBase, xlink, unsupported template tokens, and unbounded
    expansion are rejected explicitly.
    """
    if not isinstance(body, str) or len(body.encode("utf-8")) > MAX_PLAYLIST_BYTES:
        raise LiveStreamError("The DASH manifest exceeds the configured size limit.")
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)", body, re.IGNORECASE):
        raise LiveStreamError("DASH document types and entities are not supported.")
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(body)
    except (ET.ParseError, ValueError):
        raise LiveStreamError("The URL did not return a valid DASH manifest.") from None
    if root.tag.rsplit("}", 1)[-1] != "MPD":
        raise LiveStreamError("The URL did not return a valid DASH MPD.")
    if _xml_children(root, "ContentProtection") or any(
            element.tag.rsplit("}", 1)[-1] == "ContentProtection"
            for element in root.iter()):
        raise LiveStreamError("Encrypted or DRM-protected DASH streams are not supported.")
    if any(element.get("href") for element in root.iter()):
        raise LiveStreamError("DASH xlink references are not supported.")
    mpd_type = (root.get("type") or "static").lower()
    dynamic = mpd_type == "dynamic"
    if mpd_type not in ("dynamic", "static"):
        raise LiveStreamError("This DASH manifest type is not supported.")
    periods = _xml_children(root, "Period")
    if len(periods) != 1:
        raise LiveStreamError("DASH manifests with multiple periods are not supported yet.")
    period = periods[0]
    (bandwidth, adaptation, representation, rep_base, _codecs,
     template, timeline) = _dash_representation_data(
        root, period, _dash_base(base_url, root), max_bandwidth)
    rep_id = representation.get("id")
    if not template:
        # SegmentList is a straightforward bounded representation when every
        # segment URL is enumerated explicitly in the manifest.
        segment_list = (_xml_child(representation, "SegmentList")
                        or _xml_child(adaptation, "SegmentList"))
        if segment_list is None:
            raise LiveStreamError("DASH SegmentBase and inherited segment addressing are not supported.")
        init = _xml_child(segment_list, "Initialization")
        if init is None or not init.get("sourceURL"):
            raise LiveStreamError("The DASH initialization segment is missing.")
        initialization_url = _absolute_http_url(rep_base, init.get("sourceURL"))
        try:
            timescale = max(1, int(segment_list.get("timescale") or 1))
        except ValueError:
            raise LiveStreamError("The DASH segment timescale is invalid.") from None
        list_timeline = _xml_child(segment_list, "SegmentTimeline")
        duration_units = segment_list.get("duration") or template.get("duration")
        durations = []
        if list_timeline is not None:
            for item in _xml_children(list_timeline, "S"):
                try:
                    d = int(item.get("d"))
                    repeat = int(item.get("r") or 0)
                except (TypeError, ValueError):
                    raise LiveStreamError("The DASH segment timeline is invalid.") from None
                if d <= 0 or repeat < 0 or len(durations) + repeat + 1 > MAX_DASH_SEGMENTS:
                    raise LiveStreamError("The DASH segment timeline exceeds its supported bounds.")
                durations.extend([d / timescale] * (repeat + 1))
        elif duration_units:
            try:
                duration = int(duration_units) / timescale
            except ValueError:
                raise LiveStreamError("The DASH segment duration is invalid.") from None
            if duration <= 0:
                raise LiveStreamError("The DASH segment duration is invalid.")
            durations = [duration] * min(MAX_DASH_SEGMENTS,
                                           len(_xml_children(segment_list, "SegmentURL")))
        if dynamic and durations:
            bounded = []
            covered = 0.0
            for duration in reversed(durations):
                if bounded and covered + duration > recent_window_seconds:
                    break
                bounded.append(duration)
                covered += duration
            durations = list(reversed(bounded))
        segments = []
        sequence = 0
        segment_urls = _xml_children(segment_list, "SegmentURL")
        if dynamic and len(segment_urls) > len(durations):
            segment_urls = segment_urls[-len(durations):] if durations else []
        for segment in segment_urls:
            media = segment.get("media")
            if not media:
                raise LiveStreamError("A DASH segment is missing its media URL.")
            duration = durations[sequence] if sequence < len(durations) else 0.0
            if duration <= 0:
                raise LiveStreamError("A DASH SegmentList needs timing information for each segment.")
            segments.append(HlsSegment(sequence, duration,
                                       _absolute_http_url(rep_base, media)))
            sequence += 1
        return HlsPlaylist(base_url, tuple(segments), 0, 2.0,
                           ended=not dynamic,
                           init_segment_url=initialization_url)

    if "media" not in template or "initialization" not in template:
        raise LiveStreamError("DASH SegmentTemplate needs media and initialization URLs.")
    try:
        timescale = max(1, int(template.get("timescale") or 1))
        start_number = int(template.get("startNumber") or 1)
    except ValueError:
        raise LiveStreamError("The DASH segment template timing is invalid.") from None
    if start_number < 0:
        raise LiveStreamError("The DASH startNumber must not be negative.")
    initialization_url = _absolute_http_url(rep_base, _expand_dash_template(
        template["initialization"], representation_id=rep_id,
        bandwidth=bandwidth, number=start_number, time_value=0))

    period_start = _iso_duration_seconds(period.get("start"), default=0.0)
    period_duration = _iso_duration_seconds(
        period.get("duration") or root.get("mediaPresentationDuration"), default=0.0)
    now_epoch = time.time() if now_epoch is None else float(now_epoch)
    availability_start = _dash_time(root.get("availabilityStartTime"))
    segments = []
    if timeline is not None:
        timeline_items = _xml_children(timeline, "S")
        current_time = 0
        number = start_number
        edge_time = None
        if dynamic and availability_start is not None:
            edge_time = max(0, int((now_epoch - availability_start - period_start)
                                   * timescale))
        for index, item in enumerate(timeline_items):
            try:
                duration = int(item.get("d"))
                repeat = int(item.get("r") or 0)
                current_time = int(item.get("t", current_time))
            except (TypeError, ValueError):
                raise LiveStreamError("The DASH segment timeline is invalid.") from None
            if duration <= 0 or repeat < -1:
                raise LiveStreamError("The DASH segment timeline has invalid timing.")
            if repeat == -1:
                next_time = None
                if index + 1 < len(timeline_items) and timeline_items[index + 1].get("t"):
                    try:
                        next_time = int(timeline_items[index + 1].get("t"))
                    except ValueError:
                        raise LiveStreamError("The DASH segment timeline is invalid.") from None
                elif edge_time is not None:
                    next_time = edge_time
                elif period_duration:
                    next_time = int(period_duration * timescale)
                if next_time is None or next_time <= current_time:
                    raise LiveStreamError("An unbounded DASH timeline repeat is not supported.")
                repeat = max(0, math.ceil((next_time - current_time) / duration) - 1)
            if len(segments) + repeat + 1 > MAX_DASH_SEGMENTS:
                # Keep the newest bounded slice of a long DVR timeline.
                excess = len(segments) + repeat + 1 - MAX_DASH_SEGMENTS
                if excess > len(segments):
                    skip_current = excess - len(segments)
                    current_time += skip_current * duration
                    number += skip_current
                    repeat -= skip_current
                    segments.clear()
                else:
                    segments = segments[excess:]
            for _ in range(repeat + 1):
                url = _expand_dash_template(
                    template["media"], representation_id=rep_id,
                    bandwidth=bandwidth, number=number, time_value=current_time)
                segments.append(HlsSegment(
                    number, duration / timescale, _absolute_http_url(rep_base, url)))
                current_time += duration
                number += 1
        if dynamic:
            # A DVR MPD can describe hours of timeline history. Keep only the
            # recent window the live ring buffer can actually retain.
            retained = []
            covered = 0.0
            for segment in reversed(segments):
                if retained and covered + segment.duration > recent_window_seconds:
                    break
                retained.append(segment)
                covered += segment.duration
            segments = list(reversed(retained))
    else:
        try:
            duration_units = int(template.get("duration") or 0)
        except ValueError:
            raise LiveStreamError("The DASH segment duration is invalid.") from None
        if duration_units <= 0:
            raise LiveStreamError("DASH SegmentTemplate needs a duration or SegmentTimeline.")
        duration_seconds = duration_units / timescale
        if dynamic:
            if availability_start is None:
                raise LiveStreamError(
                    "A duration-based dynamic DASH manifest needs availabilityStartTime.")
            latest_index = math.floor(
                (now_epoch - availability_start - period_start) / duration_seconds) - 1
            window = min(max(1, math.ceil(recent_window_seconds / duration_seconds)),
                         MAX_DASH_SEGMENTS)
            if root.get("timeShiftBufferDepth"):
                window = min(window, max(1, math.ceil(
                    _iso_duration_seconds(root.get("timeShiftBufferDepth"))
                    / duration_seconds)))
            first_index = max(0, latest_index - window + 1)
            indexes = range(first_index, latest_index + 1)
        else:
            if not period_duration:
                raise LiveStreamError("A static DASH period needs a known duration.")
            count = min(MAX_DASH_SEGMENTS,
                        max(1, math.ceil(period_duration / duration_seconds)))
            indexes = range(count)
        for index in indexes:
            number = start_number + index
            time_value = index * duration_units
            url = _expand_dash_template(
                template["media"], representation_id=rep_id,
                bandwidth=bandwidth, number=number, time_value=time_value)
            segments.append(HlsSegment(
                number, duration_seconds, _absolute_http_url(rep_base, url)))

    if not segments:
        raise LiveStreamError("The DASH manifest has no finalized media segments yet.")
    minimum_update = _iso_duration_seconds(root.get("minimumUpdatePeriod"), default=2.0)
    return HlsPlaylist(
        base_url, tuple(segments), segments[0].sequence,
        min(15.0, max(1.0, minimum_update)), ended=not dynamic,
        init_segment_url=initialization_url)


def _is_youtube_watch_url(url):
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    return host == "youtu.be" or host == "youtube.com" or host.endswith(
        (".youtube.com", ".youtube-nocookie.com")) or host == "youtube-nocookie.com"


def _choose_youtube_live_manifest(info, *, max_bandwidth):
    """Choose only a public live, muxed HLS rendition from yt-dlp metadata."""
    live_status = str(info.get("live_status") or "").lower()
    if info.get("is_live") is not True and live_status not in ("is_live", "live"):
        raise LiveStreamError("This YouTube URL is not an active live stream.")
    formats = info.get("formats")
    if not isinstance(formats, list):
        raise LiveStreamError("YouTube did not provide a supported live HLS stream.")
    candidates = []
    for item in formats:
        if not isinstance(item, dict):
            continue
        protocol = str(item.get("protocol") or "").lower()
        if "m3u8" not in protocol:
            continue
        if str(item.get("vcodec") or "none").lower() == "none":
            continue
        if str(item.get("acodec") or "none").lower() == "none":
            continue
        manifest_url = item.get("manifest_url") or item.get("url")
        if not isinstance(manifest_url, str):
            continue
        try:
            bitrate = float(item.get("tbr") or item.get("abr") or 0) * 1000
        except (TypeError, ValueError):
            bitrate = 0
        candidates.append((bitrate, manifest_url))
    if not candidates:
        raise LiveStreamError(
            "YouTube live monitoring requires a clear muxed HLS audio/video rendition.")
    under_cap = [item for item in candidates if item[0] <= max_bandwidth]
    selected = (max(under_cap, key=lambda item: item[0]) if under_cap
                else min(candidates, key=lambda item: item[0]))[1]
    return validate_stream_url(selected)


def _resolve_youtube_live_manifest(url, *, max_bandwidth, refresh=False):
    cache_identity = f"{url}\0{int(max_bandwidth)}"
    key = hashlib.sha256(cache_identity.encode("utf-8")).hexdigest()
    now = time.monotonic()
    if not refresh:
        with _youtube_live_manifest_lock:
            cached = _youtube_live_manifest_cache.get(key)
            if cached:
                _youtube_live_manifest_cache.move_to_end(key)
        if cached and cached[0] > now:
            return validate_stream_url(cached[1])
    try:
        import ssrf_guard
        import yt_dlp
        options = {
            "quiet": True, "no_warnings": True, "skip_download": True,
            "noplaylist": True, "socket_timeout": FETCH_TIMEOUT_SECONDS,
            "retries": 0, "extractor_retries": 0, "cachedir": False,
        }
        with ssrf_guard.guarded(), yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=False)
        if not isinstance(info, dict):
            raise LiveStreamError("YouTube did not return live stream metadata.")
        manifest_url = _choose_youtube_live_manifest(
            info, max_bandwidth=max_bandwidth)
    except LiveStreamError:
        raise
    except Exception as exc:
        # Extractor exceptions can contain signed URLs, cookies, and headers.
        # Never surface their text or write it to a log.
        raise LiveStreamError(
            f"Could not resolve the public YouTube live stream ({type(exc).__name__}).") from exc
    with _youtube_live_manifest_lock:
        _youtube_live_manifest_cache[key] = (
            time.monotonic() + YOUTUBE_LIVE_RESOLVE_TTL_SECONDS, manifest_url)
        _youtube_live_manifest_cache.move_to_end(key)
        for old_key in list(_youtube_live_manifest_cache):
            if _youtube_live_manifest_cache[old_key][0] <= time.monotonic():
                _youtube_live_manifest_cache.pop(old_key, None)
        while len(_youtube_live_manifest_cache) > MAX_YOUTUBE_LIVE_CACHE_ENTRIES:
            _youtube_live_manifest_cache.popitem(last=False)
    return manifest_url


def _fetch_live_manifest(safe_url, *, max_bandwidth):
    body = fetch_public(safe_url, max_bytes=MAX_PLAYLIST_BYTES).decode("utf-8", "replace")
    if body.lstrip("\ufeff \t\r\n").startswith("#EXTM3U"):
        parsed = parse_hls_playlist(safe_url, body, max_bandwidth=max_bandwidth)
        if isinstance(parsed, str):
            body = fetch_public(parsed, max_bytes=MAX_PLAYLIST_BYTES).decode(
                "utf-8", "replace")
            parsed = parse_hls_playlist(parsed, body, max_bandwidth=max_bandwidth)
            if isinstance(parsed, str):
                raise LiveStreamError("Nested HLS master playlists are not supported.")
        return parsed
    return parse_dash_mpd(safe_url, body, max_bandwidth=max_bandwidth)


def fetch_live_playlist(url: str, *, max_bandwidth=12_000_000, _youtube_retry=True):
    """Fetch a public HLS or DASH manifest and return its bounded media window."""
    source_url = validate_stream_url(url)
    is_youtube = _is_youtube_watch_url(source_url)
    manifest_url = (_resolve_youtube_live_manifest(
        source_url, max_bandwidth=max_bandwidth) if is_youtube else source_url)
    try:
        return _fetch_live_manifest(manifest_url, max_bandwidth=max_bandwidth)
    except LiveStreamError:
        if is_youtube and _youtube_retry:
            refreshed_url = _resolve_youtube_live_manifest(
                source_url, max_bandwidth=max_bandwidth, refresh=True)
            return _fetch_live_manifest(refreshed_url, max_bandwidth=max_bandwidth)
        raise
