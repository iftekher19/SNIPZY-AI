"""Renderer contract tests without requiring an installed FFmpeg binary."""
import json
import os

import pytest

import live_clipper


def test_live_renderer_falls_back_to_cpu_and_publishes_only_validated_output(
        tmp_path, monkeypatch):
    source = tmp_path / "segment.ts"
    source.write_bytes(b"transport-stream")
    output = tmp_path / "clips" / "live.mp4"
    calls = []

    class Result:
        def __init__(self, returncode=0, stdout=b"", stderr=b""):
            self.returncode, self.stdout, self.stderr = returncode, stdout, stderr

    def fake_run(command, *, timeout):
        calls.append(command)
        if command[0] == "ffprobe":
            if "-show_entries" in command and "format=duration:stream=codec_type,width,height" in command:
                data = {"format": {"duration": "4.0"}, "streams": [
                    {"codec_type": "video", "width": 720, "height": 1280},
                    {"codec_type": "audio"},
                ]}
            else:
                data = {"streams": [{"codec_type": "video"}, {"codec_type": "audio"}]}
            return Result(stdout=json.dumps(data).encode())
        if "h264_nvenc" in command:
            return Result(returncode=1, stderr=b"NVENC unavailable")
        target = command[-1]
        with open(target, "wb") as rendered:
            rendered.write(b"validated fake mp4" * 100)
        return Result()

    monkeypatch.setattr(live_clipper, "_run", fake_run)
    info = live_clipper.render_live_clip(
        [{"path": str(source), "duration": 4}], str(output),
        work_dir=str(tmp_path), encoder_mode="auto")

    assert info["encoder"] == "x264"
    assert info["playable"] is True
    assert info["has_audio"] is True
    assert output.is_file() and output.stat().st_size > 1024
    encoders = [call for call in calls if call[0] == "ffmpeg"]
    assert len(encoders) == 2
    assert "h264_nvenc" in encoders[0]
    assert "libx264" in encoders[1]
    assert not list((tmp_path / "clips").glob("*.tmp.mp4"))
    assert not list((tmp_path / "clips").glob(".concat-*.txt"))


def test_live_renderer_rejects_segment_paths_outside_session(tmp_path):
    outside = tmp_path.parent / "outside-live-segment.ts"
    outside.write_bytes(b"do not use")
    with pytest.raises(ValueError, match="escaped"):
        live_clipper.render_live_clip(
            [str(outside)], str(tmp_path / "clips" / "bad.mp4"),
            work_dir=str(tmp_path), encoder_mode="x264")


def test_live_renderer_rejects_unplayable_source_before_encoding(tmp_path, monkeypatch):
    source = tmp_path / "segment.ts"
    source.write_bytes(b"transport-stream")
    calls = []

    class Result:
        returncode = 0
        stdout = json.dumps({"streams": [{"codec_type": "audio"}]}).encode()
        stderr = b""

    monkeypatch.setattr(live_clipper, "_run",
                        lambda command, **kwargs: calls.append(command) or Result())
    with pytest.raises(RuntimeError, match="no_video"):
        live_clipper.render_live_clip(
            [str(source)], str(tmp_path / "clips" / "bad.mp4"),
            work_dir=str(tmp_path))
    assert len(calls) == 1
    assert not list((tmp_path / "clips").glob(".concat-*.txt"))
