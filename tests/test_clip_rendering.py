import json
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from clip_rendering import (fast_vertical_filter, generate_clip_thumbnail,
                            render_fast_provisional, render_with_retry,
                            validate_render_candidates)


def test_fast_vertical_filter_centers_crop_and_preserves_target_ratio():
    assert fast_vertical_filter(1920, 1080).startswith("crop=606:1080:656:0,")
    assert fast_vertical_filter(720, 1280).startswith("crop=720:1280:0:0,")
    assert "scale=1080:1920" in fast_vertical_filter(1920, 1080)


def test_fast_provisional_render_is_single_pass_cpu_and_atomic(tmp_path):
    source = tmp_path / "source.mp4"
    output = tmp_path / "first.mp4"
    source.write_bytes(b"source")
    ffmpeg_commands = []

    def fake_runner(command, **kwargs):
        if command[0] == "ffprobe" and str(source) in command:
            return SimpleNamespace(returncode=0, stdout=json.dumps({
                "streams": [{"codec_type": "video", "width": 1920, "height": 1080},
                            {"codec_type": "audio"}],
            }))
        if command[0] == "ffmpeg":
            ffmpeg_commands.append(command)
            open(command[-1], "wb").write(b"x" * 2048)
            return SimpleNamespace(returncode=0)
        assert command[0] == "ffprobe"
        return SimpleNamespace(returncode=0, stdout=json.dumps({
            "format": {"duration": "20"},
            "streams": [{"codec_type": "video", "width": 1080, "height": 1920},
                        {"codec_type": "audio"}],
        }))

    result = render_fast_provisional(
        str(source), str(output), 10, 30, runner=fake_runner)

    assert result["playable"] is True
    assert result["encoder"] == "libx264"
    assert output.read_bytes() == b"x" * 2048
    assert len(ffmpeg_commands) == 1
    command = ffmpeg_commands[0]
    assert command[command.index("-ss") + 1] == "10.000"
    assert command[command.index("-t") + 1] == "20.000"
    assert "libx264" in command and "h264_nvenc" not in command
    assert "+faststart" in command
    assert not list(tmp_path.glob("*.tmp.mp4"))


def test_valid_candidates_are_independent_and_overlap_is_removed():
    clips = [
        {"start": 2, "end": 12, "quality_score": 70, "id": "a"},
        {"start": 25, "end": 37, "quality_score": 80, "id": "b"},
        {"start": 3, "end": 13, "quality_score": 20, "id": "duplicate"},
    ]
    valid = validate_render_candidates(clips, 60, 8, 20)

    assert [clip["id"] for clip in valid] == ["a", "b"]
    assert valid[0]["duration"] == 10
    assert valid[1]["start"] == 25
    assert all(clip is not clips[index] for index, clip in enumerate(valid))


def test_invalid_timestamps_and_duration_outliers_are_rejected():
    clips = [
        {"start": -1, "end": 10},
        {"start": 10, "end": 9},
        {"start": 0, "end": float("nan")},
        {"start": 50, "end": 61},
        {"start": 0, "end": 4},
        {"start": 0, "end": 21},
        {"start": 5, "end": 15, "proposed": [5, 65]},
    ]

    assert validate_render_candidates(clips, 60, 8, 20) == []


def test_failed_render_is_retried_and_success_is_kept():
    attempts = []
    cache_releases = []

    def render():
        attempts.append(len(attempts) + 1)
        if len(attempts) == 1:
            raise RuntimeError("transient encoder error")
        return True

    ok, error = render_with_retry(
        render, retries=1, before_retry=lambda: cache_releases.append(True),
        sleep=lambda _seconds: None)

    assert ok is True
    assert error is None
    assert len(attempts) == 2
    assert cache_releases == [True]


def test_retry_exhaustion_returns_the_render_failure():
    attempts = []
    ok, error = render_with_retry(
        lambda: attempts.append(1) or False, retries=1,
        sleep=lambda _seconds: None)
    assert ok is False
    assert isinstance(error, RuntimeError)
    assert len(attempts) == 2


def test_missing_transcript_skips_caption_generation():
    import main

    assert main.auto_caption_clip("unused.mp4", None, 0, 10) is None


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
                    reason="ffmpeg and ffprobe are required")
def test_two_candidates_render_as_separate_vertical_h264_mp4s(tmp_path, monkeypatch):
    import main

    source = tmp_path / "source.mp4"
    subprocess.run([
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "color=c=navy:s=180x320:r=12:d=4",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=4",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
        "-shortest", str(source),
    ], check=True)
    # A deterministic portrait source uses the existing pass-through reframe
    # branch and avoids model inference after the pipeline module is loaded.
    monkeypatch.setattr(main, "detect_scenes", lambda _path: ([], 12.0))
    monkeypatch.setenv("FFMPEG_ENCODER", "x264")

    clips = validate_render_candidates([
        {"start": 0.2, "end": 1.4},
        {"start": 2.0, "end": 3.2},
    ], 4, 1, 2)
    outputs = []
    for index, clip in enumerate(clips, start=1):
        cut = tmp_path / f"cut_{index}.mp4"
        output = tmp_path / f"clip_{index}.mp4"
        thumbnail = tmp_path / f"clip_{index}.jpg"
        main.cut_clip(str(source), str(cut), clip["start"], clip["end"], index)
        assert main.render_clip(str(cut), str(output), "vertical") is True
        assert main.auto_caption_clip(str(output), None, clip["start"], clip["end"]) is None
        assert generate_clip_thumbnail(str(output), str(thumbnail), 0.5) is True
        assert thumbnail.stat().st_size > 0
        outputs.append(output)

    assert len(outputs) == 2
    assert outputs[0] != outputs[1]
    for output in outputs:
        probe = subprocess.run([
            "ffprobe", "-v", "error", "-show_streams", "-show_format",
            "-of", "json", str(output),
        ], check=True, capture_output=True, text=True)
        info = json.loads(probe.stdout)
        video = next(stream for stream in info["streams"]
                     if stream["codec_type"] == "video")
        audio = next(stream for stream in info["streams"]
                     if stream["codec_type"] == "audio")
        assert video["codec_name"] == "h264"
        assert int(video["height"]) * 9 == int(video["width"]) * 16
        assert audio["codec_name"] == "aac"
        assert float(info["format"]["duration"]) >= 1.0
        assert abs(float(video["duration"]) - float(audio["duration"])) <= 0.1


# --- resumed/retried runs reuse what the previous attempt finished ----------
import main  # noqa: E402  (imported here: it pulls the FFmpeg pipeline modules)


def test_previous_served_renders_are_found_by_their_cut(tmp_path):
    (tmp_path / "V_clip_1.mp4").write_bytes(b"clip")
    (tmp_path / "V_metadata.json").write_text(json.dumps({
        "output_format": "vertical",
        "shorts": [
            {"start": 1.0, "end": 41.0, "render_status": "completed",
             "served_file": "V_clip_1.mp4", "thumbnail_file": "V_clip_1_ab.jpg"},
            {"start": 50.0, "end": 90.0, "render_status": "failed"},
            {"start": 100.0, "end": 140.0, "render_status": "completed",
             "served_file": "../escape.mp4"},
        ],
    }), encoding="utf-8")

    found = main._previous_served_renders(str(tmp_path), "vertical")

    assert list(found) == [(1.0, 41.0)]
    assert found[(1.0, 41.0)]["served_file"] == "V_clip_1.mp4"


def test_previous_served_renders_ignore_another_output_format(tmp_path):
    (tmp_path / "V_clip_1.mp4").write_bytes(b"clip")
    (tmp_path / "V_metadata.json").write_text(json.dumps({
        "output_format": "vertical",
        "shorts": [{"start": 1.0, "end": 41.0, "render_status": "completed",
                    "served_file": "V_clip_1.mp4"}],
    }), encoding="utf-8")

    assert main._previous_served_renders(str(tmp_path), "horizontal") == {}


def test_a_job_reuses_the_source_it_already_downloaded(tmp_path, monkeypatch):
    monkeypatch.delenv("MAX_SOURCE_MINUTES", raising=False)
    monkeypatch.delenv("SOURCE_CAP_MINUTES", raising=False)
    source = tmp_path / "Clip.mp4"
    source.write_bytes(b"x" * 2048)
    url = "https://www.youtube.com/watch?v=aaaaaaaaaaa"

    main._remember_job_source(str(tmp_path), url, str(source))

    assert main._job_source_already_here(str(tmp_path), url) == str(source)
    assert main._job_source_already_here(
        str(tmp_path), "https://www.youtube.com/watch?v=bbbbbbbbbbb") is None
    # A metered job's local file may be the cut preview: never reused.
    monkeypatch.setenv("SOURCE_CAP_MINUTES", "5")
    assert main._job_source_already_here(str(tmp_path), url) is None
