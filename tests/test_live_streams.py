"""Parser-level tests for safe public HLS and compatible DASH ingestion."""
import pytest
import asyncio
import json
import os
from dataclasses import replace

from live_streams import (LiveStreamError, HlsPlaylist, RollingSegmentBuffer,
                          parse_hls_playlist, parse_dash_mpd)


BASE = "https://media.example.test/live/index.m3u8"


def test_media_playlist_sequences_segments_and_detects_live_state():
    playlist = parse_hls_playlist(BASE, """#EXTM3U
#EXT-X-TARGETDURATION:6
#EXT-X-MEDIA-SEQUENCE:40
#EXTINF:5.5,
seg40.ts
#EXTINF:6,
segments/seg41.ts
""")

    assert isinstance(playlist, HlsPlaylist)
    assert playlist.media_sequence == 40
    assert playlist.ended is False
    assert [(segment.sequence, segment.duration) for segment in playlist.segments] == [
        (40, 5.5), (41, 6.0)]
    assert playlist.segments[1].url == "https://media.example.test/live/segments/seg41.ts"


def test_master_playlist_selects_highest_variant_under_bandwidth_cap():
    selected = parse_hls_playlist(BASE, """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=4000000,RESOLUTION=1920x1080
high/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=900000,RESOLUTION=640x360
low/index.m3u8
""", max_bandwidth=1_500_000)

    assert selected == "https://media.example.test/live/low/index.m3u8"


def test_encrypted_hls_is_rejected():
    with pytest.raises(LiveStreamError, match="Encrypted or DRM"):
        parse_hls_playlist(BASE, """#EXTM3U
#EXT-X-KEY:METHOD=AES-128,URI=\"key.bin\"
#EXTINF:6,
seg.ts
""")


def test_byte_range_hls_is_rejected():
    with pytest.raises(LiveStreamError, match="byte-range"):
        parse_hls_playlist(BASE, """#EXTM3U
#EXT-X-BYTERANGE:1024@0
#EXTINF:6,
seg.ts
""")


def test_private_ip_and_embedded_url_credentials_are_rejected():
    from live_streams import validate_stream_url

    with pytest.raises(LiveStreamError):
        validate_stream_url("http://127.0.0.1/stream.m3u8")
    with pytest.raises(LiveStreamError):
        validate_stream_url("https://user:pass@media.example.test/live.m3u8")


def test_endlist_marks_stream_as_finished():
    playlist = parse_hls_playlist(BASE, """#EXTM3U
#EXTINF:6,
seg.ts
#EXT-X-ENDLIST
""")

    assert playlist.ended is True


def test_dynamic_dash_timeline_expands_recent_window_and_initialization():
    mpd = '''<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="dynamic"
      availabilityStartTime="1970-01-01T00:00:00Z">
      <Period><AdaptationSet contentType="video" mimeType="video/mp4">
        <Representation id="main" bandwidth="1000000" codecs="avc1.4d401f,mp4a.40.2">
          <SegmentTemplate timescale="1" startNumber="1"
            initialization="init-$RepresentationID$.mp4" media="chunk-$Number%04d$-$Time$.m4s">
            <SegmentTimeline><S t="0" d="10" r="99"/></SegmentTimeline>
          </SegmentTemplate>
        </Representation>
      </AdaptationSet></Period></MPD>'''
    playlist = parse_dash_mpd(
        "https://media.example.test/live/manifest.mpd", mpd,
        now_epoch=1000, recent_window_seconds=30)

    assert playlist.ended is False
    assert playlist.init_segment_url == "https://media.example.test/live/init-main.mp4"
    assert [segment.sequence for segment in playlist.segments] == [98, 99, 100]
    assert playlist.segments[-1].url.endswith("chunk-0100-990.m4s")


def test_dynamic_dash_fixed_duration_is_bounded_to_recent_segments():
    mpd = '''<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="dynamic"
      availabilityStartTime="1970-01-01T00:00:00Z" timeShiftBufferDepth="PT60S">
      <Period><AdaptationSet contentType="video" mimeType="video/mp4">
        <Representation id="mux" bandwidth="500000" codecs="avc1,mp4a.40.2">
          <SegmentTemplate timescale="1" duration="6" startNumber="7"
            initialization="init.mp4" media="seg-$Number$.m4s"/>
        </Representation>
      </AdaptationSet></Period></MPD>'''
    playlist = parse_dash_mpd(
        "https://media.example.test/live/manifest.mpd", mpd,
        now_epoch=120, recent_window_seconds=30)

    assert len(playlist.segments) == 5
    assert playlist.segments[0].sequence == 22
    assert playlist.segments[-1].sequence == 26


def test_static_dash_mpd_is_marked_ended():
    mpd = '''<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static"
      mediaPresentationDuration="PT12S">
      <Period><AdaptationSet contentType="video" mimeType="video/mp4">
        <Representation id="mux" bandwidth="500000" codecs="avc1,mp4a.40.2">
          <SegmentTemplate duration="6" initialization="init.mp4" media="seg-$Number$.m4s"/>
        </Representation>
      </AdaptationSet></Period></MPD>'''
    playlist = parse_dash_mpd("https://media.example.test/vod/manifest.mpd", mpd)
    assert playlist.ended is True
    assert len(playlist.segments) == 2


def test_static_dash_segment_list_uses_explicit_timeline():
    mpd = '''<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static">
      <Period><AdaptationSet contentType="video" mimeType="video/mp4">
        <Representation id="mux" bandwidth="500000" codecs="avc1,mp4a.40.2">
          <SegmentList timescale="1"><Initialization sourceURL="init.mp4"/>
            <SegmentTimeline><S d="6" r="1"/></SegmentTimeline>
            <SegmentURL media="seg1.m4s"/><SegmentURL media="seg2.m4s"/>
          </SegmentList>
        </Representation>
      </AdaptationSet></Period></MPD>'''
    playlist = parse_dash_mpd("https://media.example.test/vod/manifest.mpd", mpd)
    assert [segment.duration for segment in playlist.segments] == [6, 6]
    assert playlist.init_segment_url.endswith("init.mp4")


def test_dash_drm_and_separate_tracks_are_rejected():
    base = '''<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="dynamic">
      <Period><AdaptationSet contentType="video" mimeType="video/mp4">
        <Representation id="v" bandwidth="500000" codecs="avc1,mp4a.40.2">
          <SegmentTemplate duration="6" initialization="init.mp4" media="seg-$Number$.m4s"/>
        </Representation></AdaptationSet>{extra}</Period></MPD>'''
    with pytest.raises(LiveStreamError, match="DRM"):
        parse_dash_mpd("https://media.example.test/live.mpd",
                       base.format(extra="<ContentProtection schemeIdUri='urn:uuid:test'/>"))
    with pytest.raises(LiveStreamError, match="separate audio and video"):
        parse_dash_mpd("https://media.example.test/live.mpd", base.format(
            extra='<AdaptationSet contentType="audio" mimeType="audio/mp4"/>').replace(
                'codecs="avc1,mp4a.40.2"', 'codecs="avc1"'))


def test_dash_unsafe_template_scheme_is_rejected():
    mpd = '''<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="dynamic">
      <Period><AdaptationSet contentType="video" mimeType="video/mp4">
        <Representation id="mux" bandwidth="500000" codecs="avc1,mp4a.40.2">
          <SegmentTemplate duration="6" initialization="init.mp4" media="file:///private/seg-$Number$.m4s"/>
        </Representation>
      </AdaptationSet></Period></MPD>'''
    with pytest.raises(LiveStreamError, match="unsupported media URL"):
        parse_dash_mpd("https://media.example.test/live.mpd", mpd)


def test_generic_live_fetcher_handles_hls_and_dash_without_network(monkeypatch):
    import live_streams
    bodies = {
        "https://media.example.test/live.m3u8": b"#EXTM3U\n#EXTINF:6,\nseg.ts\n",
        "https://media.example.test/live.mpd": b'''<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="dynamic"
          availabilityStartTime="1970-01-01T00:00:00Z">
          <Period><AdaptationSet contentType="video" mimeType="video/mp4">
            <Representation id="mux" bandwidth="500000" codecs="avc1,mp4a.40.2">
              <SegmentTemplate duration="6" initialization="init.mp4" media="seg-$Number$.m4s"/>
            </Representation></AdaptationSet></Period></MPD>''',
    }
    monkeypatch.setattr(live_streams, "validate_stream_url", lambda url: url)
    monkeypatch.setattr(live_streams, "fetch_public", lambda url, max_bytes: bodies[url])
    assert live_streams.fetch_live_playlist("https://media.example.test/live.m3u8").segments[0].url.endswith("seg.ts")
    assert live_streams.fetch_live_playlist("https://media.example.test/live.mpd").segments[0].url.endswith("seg-1.m4s")


def test_youtube_live_selects_capped_muxed_hls_and_rejects_non_live(monkeypatch):
    import live_streams
    monkeypatch.setattr(live_streams, "validate_stream_url", lambda url: url)
    _choose_youtube_live_manifest = live_streams._choose_youtube_live_manifest
    info = {
        "is_live": True,
        "formats": [
            {"protocol": "m3u8_native", "vcodec": "avc1", "acodec": "none",
             "tbr": 500, "url": "https://media.example.test/video-only.m3u8"},
            {"protocol": "m3u8_native", "vcodec": "avc1", "acodec": "mp4a",
             "tbr": 4000, "url": "https://media.example.test/muxed-4m.m3u8"},
            {"protocol": "m3u8_native", "vcodec": "avc1", "acodec": "mp4a",
             "tbr": 20000, "url": "https://media.example.test/muxed-20m.m3u8"},
        ],
    }
    assert _choose_youtube_live_manifest(
        info, max_bandwidth=8_000_000).endswith("muxed-4m.m3u8")
    with pytest.raises(LiveStreamError, match="not an active live stream"):
        _choose_youtube_live_manifest(
            {"live_status": "was_live", "formats": info["formats"]},
            max_bandwidth=8_000_000)
    with pytest.raises(LiveStreamError, match="muxed HLS"):
        _choose_youtube_live_manifest(
            {"is_live": True, "formats": [info["formats"][0]]},
            max_bandwidth=8_000_000)


def test_youtube_live_fetch_resolves_watch_url_to_hls(monkeypatch):
    import live_streams
    monkeypatch.setattr(live_streams, "validate_stream_url", lambda url: url)
    monkeypatch.setattr(
        live_streams, "_resolve_youtube_live_manifest",
        lambda url, max_bandwidth, refresh=False:
            "https://media.example.test/live/index.m3u8")
    monkeypatch.setattr(
        live_streams, "fetch_public",
        lambda url, max_bytes: b"#EXTM3U\n#EXTINF:6,\nseg.ts\n")
    playlist = live_streams.fetch_live_playlist(
        "https://www.youtube.com/watch?v=public-live")
    assert playlist.segments[0].url.endswith("seg.ts")


def test_youtube_resolver_is_metadata_only_cached_and_redacts_extractor_errors(
        monkeypatch):
    import contextlib
    import sys
    import types
    import live_streams

    calls = []

    class FakeYDL:
        def __init__(self, options):
            assert options["skip_download"] is True
            assert options["noplaylist"] is True
            assert "cookiefile" not in options

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def extract_info(self, url, download=False):
            calls.append((url, download))
            return {"is_live": True, "formats": [{
                "protocol": "m3u8_native", "vcodec": "avc1", "acodec": "mp4a",
                "tbr": 3000, "url": "https://media.example.test/live.m3u8",
            }]}

    fake_guard = types.SimpleNamespace(guarded=contextlib.nullcontext)
    fake_ytdlp = types.SimpleNamespace(YoutubeDL=FakeYDL)
    monkeypatch.setitem(sys.modules, "ssrf_guard", fake_guard)
    monkeypatch.setitem(sys.modules, "yt_dlp", fake_ytdlp)
    monkeypatch.setattr(live_streams, "validate_stream_url", lambda url: url)
    live_streams._youtube_live_manifest_cache.clear()
    url = "https://www.youtube.com/watch?v=public-live"

    first = live_streams._resolve_youtube_live_manifest(
        url, max_bandwidth=8_000_000)
    second = live_streams._resolve_youtube_live_manifest(
        url, max_bandwidth=8_000_000)
    assert first == second == "https://media.example.test/live.m3u8"
    assert calls == [(url, False)]

    class FailingYDL(FakeYDL):
        def extract_info(self, _url, download=False):
            raise RuntimeError("https://media.example.test/live?token=secret")

    monkeypatch.setitem(sys.modules, "yt_dlp", types.SimpleNamespace(YoutubeDL=FailingYDL))
    live_streams._youtube_live_manifest_cache.clear()
    with pytest.raises(LiveStreamError) as error:
        live_streams._resolve_youtube_live_manifest(
            url, max_bandwidth=8_000_000, refresh=True)
    assert "secret" not in str(error.value)


def test_rolling_buffer_is_idempotent_bounded_and_pins_active_media(tmp_path):
    buffer = RollingSegmentBuffer(
        str(tmp_path), max_seconds=8, max_bytes=100, max_segment_bytes=40)
    first = buffer.add("https://media.example.test/seg-2?token=private", 2, 4, b"two")
    assert first is not None
    assert buffer.add("https://media.example.test/seg-2?token=private", 2, 4, b"two") is None
    buffer.add("segment-1", 1, 4, b"one")
    pinned = buffer.pin_recent(8, "render-1")
    assert [item["sequence"] for item in pinned] == [1, 2]
    ranged = buffer.pin_sequence_range(1, 2, "render-range")
    assert [item["sequence"] for item in ranged] == [1, 2]
    buffer.release("render-range")

    with pytest.raises(LiveStreamError, match="active use"):
        buffer.add("segment-3", 3, 4, b"three")

    buffer.release("render-1")
    third = buffer.add("segment-3", 3, 4, b"three")
    assert third is not None
    assert [item["sequence"] for item in buffer.snapshot()] == [2, 3]
    assert "private" not in (tmp_path / ".live_buffer.json").read_text(encoding="utf-8")


def test_rolling_buffer_recovers_existing_segment_files(tmp_path):
    buffer = RollingSegmentBuffer(str(tmp_path), max_seconds=30, max_bytes=100)
    item = buffer.add("segment-1", 1, 5, b"transport-stream")

    recovered = RollingSegmentBuffer(str(tmp_path), max_seconds=30, max_bytes=100)

    assert recovered.snapshot() == [item]
    assert (tmp_path / item["file"]).read_bytes() == b"transport-stream"


def test_expired_terminal_session_prunes_buffer_but_preserves_clips(tmp_path):
    session_id = "11111111-1111-4111-8111-111111111111"
    session_dir = tmp_path / session_id
    session_dir.mkdir()
    buffer = RollingSegmentBuffer(str(session_dir), max_seconds=30, max_bytes=1024)
    item = buffer.add("segment-1", 1, 5, b"transport-stream")
    init_file = session_dir / (".init-" + "a" * 20 + ".mp4")
    init_file.write_bytes(b"init")
    clips_dir = session_dir / "clips"
    clips_dir.mkdir()
    clip = clips_dir / "ready.mp4"
    clip.write_bytes(b"already rendered")
    manifest = session_dir / ".live_session.json"
    manifest.write_text(json.dumps({
        "session_id": session_id, "status": "completed",
        "updated_at": "2000-01-01T00:00:00.000Z",
        "init_segment_file": init_file.name,
        "init_segment_digest": "old",
    }), encoding="utf-8")
    manager = __import__("live_streams").LiveSessionManager(
        str(tmp_path), buffer_seconds=30, buffer_bytes=1024,
        terminal_retention_seconds=1)

    manager._prune_old_buffers()

    assert not (session_dir / item["file"]).exists()
    assert not init_file.exists()
    assert clip.read_bytes() == b"already rendered"
    refreshed = json.loads(manifest.read_text(encoding="utf-8"))
    assert refreshed["status"] == "completed"
    assert refreshed["buffer_expired_at"]


def test_live_session_manager_ingests_then_detects_stream_end(tmp_path, monkeypatch):
    import live_streams

    monkeypatch.setattr(live_streams, "validate_stream_url", lambda url: url)
    live = parse_hls_playlist(BASE, """#EXTM3U
#EXT-X-TARGETDURATION:0.1
#EXT-X-MEDIA-SEQUENCE:10
#EXT-X-MAP:URI="init.mp4?token=init-secret"
#EXTINF:1,
seg10.ts
""")
    tail = parse_hls_playlist(BASE, """#EXTM3U
#EXT-X-MEDIA-SEQUENCE:11
#EXTINF:1,
seg11.ts
#EXT-X-ENDLIST
""")
    ended = replace(live, segments=tail.segments, ended=True)
    rotated = replace(live, segments=(replace(
        live.segments[0], url=live.segments[0].url + "?token=rotated"),))
    playlists = iter([live, rotated, ended])
    fetched_segments = []
    manager = live_streams.LiveSessionManager(
        str(tmp_path), max_sessions=1, max_session_seconds=60,
        buffer_seconds=30, buffer_bytes=1024,
        fetch_playlist=lambda _url: next(playlists),
        fetch_resource=lambda url, max_bytes: fetched_segments.append(url) or b"safe test segment",
    )

    async def scenario():
        started = await manager.start(BASE + "?token=signed-token", owner_id="owner-1")
        await manager._tasks[started["session_id"]]
        return await manager.status(started["session_id"])

    result = asyncio.run(scenario())
    assert result["status"] == "completed"
    assert result["ended_reason"] == "stream_ended"
    assert result["segment_count"] == 2
    assert result["buffered_seconds"] == 2
    assert fetched_segments.count(live.segments[0].url) == 1
    assert len([url for url in fetched_segments if url.endswith(".ts")]) == 2
    assert len([url for url in fetched_segments if "init-secret" in url]) == 1
    session_dir = tmp_path / result["session_id"]
    manifest = (session_dir / ".live_session.json").read_text(encoding="utf-8")
    assert "signed-token" not in manifest
    assert "init-secret" not in manifest
    assert len(list(session_dir.glob(".init-*.mp4"))) == 1


def test_live_session_manager_reserves_and_commits_one_minute(tmp_path, monkeypatch):
    import live_streams

    monkeypatch.setattr(live_streams, "validate_stream_url", lambda url: url)
    live = parse_hls_playlist(BASE, """#EXTM3U
#EXT-X-TARGETDURATION:0.1
#EXTINF:1,
seg.ts
""")
    ended = replace(live, segments=(), ended=True)
    playlists = iter([live, ended])
    reserved, committed, released = [], [], []

    async def reserve(owner_id, session_id):
        reserved.append((owner_id, session_id))
        return "reservation-1"

    async def commit(reservation_id):
        committed.append(reservation_id)

    async def release(reservation_id):
        released.append(reservation_id)

    manager = live_streams.LiveSessionManager(
        str(tmp_path), max_session_seconds=60, buffer_seconds=30,
        buffer_bytes=1024, fetch_playlist=lambda _url: next(playlists),
        fetch_resource=lambda _url, max_bytes: b"safe test segment",
        reserve_minute=reserve, commit_reservation=commit,
        release_reservation=release,
    )

    async def scenario():
        started = await manager.start(
            BASE, owner_id="owner-1", reserve_initial=reserve)
        await manager._tasks[started["session_id"]]
        return started, await manager.status(started["session_id"])

    started, result = asyncio.run(scenario())
    assert result["status"] == "completed"
    assert reserved == [("owner-1", started["session_id"])]
    assert committed == ["reservation-1"]
    assert released == []


def test_live_session_manager_refuses_to_exceed_aggregate_storage_limit(
        tmp_path, monkeypatch):
    import live_streams

    monkeypatch.setattr(live_streams, "validate_stream_url", lambda url: url)
    playlist = parse_hls_playlist(BASE, """#EXTM3U
#EXTINF:1,
seg.ts
""")
    manager = live_streams.LiveSessionManager(
        str(tmp_path), buffer_bytes=256, max_total_storage_bytes=100,
        fetch_playlist=lambda _url: playlist)

    async def scenario():
        with pytest.raises(LiveStreamError, match="storage is full"):
            await manager.start(BASE, owner_id="owner-1")
        assert not manager._sessions

    asyncio.run(scenario())


def test_active_live_session_recovers_from_persisted_state(tmp_path, monkeypatch):
    import live_streams
    import time

    monkeypatch.setattr(live_streams, "validate_stream_url", lambda url: url)
    session_id = "22222222-2222-4222-8222-222222222222"
    session_dir = tmp_path / session_id
    session_dir.mkdir()
    (session_dir / ".live_source_url").write_text(BASE, encoding="utf-8")
    (session_dir / ".live_session.json").write_text(json.dumps({
        "session_id": session_id, "user_id": "owner-1",
        "started_epoch": time.time(), "started_at": "2026-11-26T00:00:00Z",
        "status": "monitoring", "stage": "ingesting_live",
        "reservation_ids": [], "committed_reservation_ids": [],
        "events": [], "clips": [], "updated_at": "2026-11-26T00:00:00Z",
    }), encoding="utf-8")
    empty_live = HlsPlaylist(BASE, (), 0, 1, False)
    manager = live_streams.LiveSessionManager(
        str(tmp_path), fetch_playlist=lambda _url: empty_live)

    async def scenario():
        restored = await manager.recover()
        await asyncio.sleep(0.02)
        status = await manager.status(session_id)
        stopped = await manager.stop(session_id)
        return restored, status, stopped

    restored, status, stopped = asyncio.run(scenario())
    assert restored == 1
    assert status["status"] in {"reconnecting", "monitoring"}
    assert stopped["status"] == "cancelled"
    assert not (session_dir / ".live_source_url").exists()


def test_live_session_manager_renders_a_detected_event_while_monitoring(tmp_path, monkeypatch):
    import live_streams

    monkeypatch.setattr(live_streams, "validate_stream_url", lambda url: url)
    live = parse_hls_playlist(BASE, """#EXTM3U
#EXT-X-TARGETDURATION:0.1
#EXT-X-MEDIA-SEQUENCE:1
#EXTINF:4,
seg1.ts
#EXTINF:4,
seg2.ts
#EXTINF:4,
seg3.ts
#EXTINF:4,
seg4.ts
""")
    ended = parse_hls_playlist(BASE, """#EXTM3U
#EXT-X-TARGETDURATION:0.1
#EXT-X-MEDIA-SEQUENCE:5
#EXTINF:4,
seg5.ts
#EXT-X-ENDLIST
""")
    playlists = iter([live, ended])

    def analyze(path, init_segment_path=None):
        if b"active" in open(path, "rb").read():
            return {"audio_rms_db": -14, "audio_peak_db": -2,
                    "visual_motion": 0.75, "scene_change": True,
                    "speech_activity": 0.6}
        return {"audio_rms_db": -50, "audio_peak_db": -42,
                "visual_motion": 0.02, "scene_change": False,
                "speech_activity": 0.0}

    rendered = []

    def render(entries, output_path, *, work_dir):
        rendered.append([entry["path"] for entry in entries])
        with open(output_path, "wb") as output:
            output.write(b"mock playable output" * 120)
        return {"duration_seconds": sum(x["duration"] for x in entries),
                "has_audio": True, "encoder": "mock"}

    manager = live_streams.LiveSessionManager(
        str(tmp_path), max_session_seconds=60, buffer_seconds=30,
        buffer_bytes=1024, max_total_storage_bytes=12000,
        max_clip_bytes=4096,
        fetch_playlist=lambda _url: next(playlists),
        fetch_resource=lambda url, max_bytes: (
            b"active segment" if "seg2" in url or "seg3" in url else b"quiet segment"),
        analyze_segment=analyze, render_clip=render,
        event_pre_roll=2, event_post_roll=4, event_min_clip_seconds=5,
        event_max_clip_seconds=30, event_min_score=0.58,
        event_cooldown_seconds=10,
    )

    async def scenario():
        started = await manager.start(BASE, owner_id="owner-1")
        await manager._tasks[started["session_id"]]
        pending = list(manager._render_tasks.values())
        if pending:
            await asyncio.gather(*pending)
        status = await manager.status(started["session_id"])
        clip_path = await manager.clip_path(
            started["session_id"], status["clips"][0]["clip_id"])
        return started["session_id"], status, clip_path

    session_id, status, clip_path = asyncio.run(scenario())
    assert status["status"] == "completed"
    assert status["clip_counts"]["ready"] == 1
    assert status["events"][0]["selection_method"] == "local_signals"
    assert rendered and len(rendered[0]) == 4
    assert clip_path is not None
    assert os.path.getsize(clip_path) > 1024

    restarted = live_streams.LiveSessionManager(
        str(tmp_path), buffer_seconds=30, buffer_bytes=1024,
        max_total_storage_bytes=4096, render_clip=render)

    async def recover_completed_clip():
        restored = await restarted.recover()
        recovered_status = await restarted.status(session_id)
        recovered_path = await restarted.clip_path(
            session_id, status["clips"][0]["clip_id"])
        return restored, recovered_status, recovered_path

    restored, recovered_status, recovered_path = asyncio.run(recover_completed_clip())
    assert restored == 1
    assert recovered_status["status"] == "completed"
    assert recovered_status["clip_counts"]["ready"] == 1
    assert recovered_path == clip_path
