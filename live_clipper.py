"""Low-cost HLS segment analysis and validated live vertical clip rendering."""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
import uuid


def _run(command, *, timeout):
    return subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          timeout=timeout, check=False)


def analyze_segment(path, *, init_segment_path=None, ffmpeg="ffmpeg",
                    ffprobe="ffprobe", timeout=25):
    """Decode one finalized segment once at low cost and return local signals.

    FFmpeg samples video at 1 fps and derives motion from frame differences;
    astats summarizes audio energy. This deliberately avoids loading a large
    vision or speech model on the GTX 1050 Ti while the stream is live.
    """
    media_input = path
    if init_segment_path:
        media_input = f"concat:{os.path.abspath(init_segment_path)}|{os.path.abspath(path)}"
    probe_command = [ffprobe, "-v", "error"]
    if init_segment_path:
        probe_command += ["-f", "mov"]
    probe_command += ["-show_entries", "format=duration:stream=codec_type",
                      "-of", "json", "-i", media_input]
    probe = _run(probe_command, timeout=min(timeout, 10))
    if probe.returncode != 0:
        raise RuntimeError("live_segment_probe_failed")
    try:
        probe_info = json.loads(probe.stdout.decode("utf-8", "replace"))
        stream_types = {item.get("codec_type") for item in probe_info.get("streams", [])}
        duration = float(probe_info.get("format", {}).get("duration", 0.0))
    except (ValueError, AttributeError, TypeError):
        raise RuntimeError("live_segment_probe_invalid") from None
    if "video" not in stream_types:
        raise RuntimeError("live_segment_has_no_video")

    proxy_path = os.path.join(os.path.dirname(path),
                              f".analysis-{uuid.uuid4().hex}.mp4")
    command = [ffmpeg, "-y", "-hide_banner", "-nostdin", "-loglevel", "error",
               "-threads", "1"]
    if init_segment_path:
        command += ["-f", "mov"]
    command += ["-i", media_input]
    has_audio = "audio" in stream_types
    if has_audio:
        command += ["-map", "0:a:0", "-ac", "1", "-ar", "16000",
                    "-f", "s16le", "pipe:1"]
    command += ["-map", "0:v:0", "-vf", "fps=1,scale=160:-2,setsar=1",
                "-an", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "32",
                "-f", "mp4", proxy_path]
    try:
        result = _run(command, timeout=timeout)
        if result.returncode != 0:
            raise RuntimeError("live_segment_analysis_failed")
        import numpy as np
        import media_analysis
        audio = np.frombuffer(result.stdout, dtype="<i2").astype(np.float32) / 32768.0
        if audio.size:
            rms = float(np.sqrt(np.mean(audio * audio) + 1e-12))
            peak = float(np.max(np.abs(audio)))
            rms_db = 20.0 * math.log10(max(rms, 1e-6))
            peak_db = 20.0 * math.log10(max(peak, 1e-6))
            spans = media_analysis.speech_activity(audio, sample_rate=16000)
            speech_seconds = sum(max(0.0, end - start) for start, end in spans)
        else:
            rms_db, peak_db, speech_seconds = -100.0, -100.0, 0.0
        activities, cuts = media_analysis.sampled_visual_signals(proxy_path)
        motion = (sum(value for _at, value in activities) / len(activities)
                  if activities else 0.0)
    finally:
        try:
            os.remove(proxy_path)
        except OSError:
            pass
    scene_change = len(cuts) > 1
    return {
        "audio_rms_db": rms_db,
        "audio_peak_db": peak_db,
        "visual_motion": min(1.0, max(0.0, motion)),
        "scene_change": scene_change,
        "speech_activity": min(1.0, speech_seconds / max(duration, 0.001)),
        "analysis_method": "ffmpeg_sampled_local_signals",
    }


def _ffconcat_quote(path):
    # ffconcat single-quoted path syntax escapes an embedded quote as '\''.
    return "'" + os.path.abspath(path).replace("'", "'\\''") + "'"


def _encoder_args(mode):
    if mode == "nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p4", "-cq", "19", "-b:v", "0"]
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "19"]


def validate_output(path, ffprobe="ffprobe", *, min_duration=1.0, max_duration=90.0):
    probe = _run([
        ffprobe, "-v", "error", "-show_entries",
        "format=duration:stream=codec_type,width,height", "-of", "json", path,
    ], timeout=15)
    if probe.returncode != 0:
        raise RuntimeError("live_clip_probe_failed")
    try:
        info = json.loads(probe.stdout.decode("utf-8", "replace"))
        duration = float(info["format"]["duration"])
        streams = info.get("streams") or []
    except (ValueError, TypeError, KeyError, AttributeError):
        raise RuntimeError("live_clip_probe_invalid") from None
    types = {stream.get("codec_type") for stream in streams}
    video = next((stream for stream in streams if stream.get("codec_type") == "video"), None)
    if (not math.isfinite(duration) or duration < min_duration or duration > max_duration
            or "video" not in types or video is None
            or int(video.get("width", 0)) != 720
            or int(video.get("height", 0)) != 1280
            or not os.path.isfile(path) or os.path.getsize(path) < 1024):
        raise RuntimeError("live_clip_validation_failed")
    return {"duration_seconds": round(duration, 3), "has_audio": "audio" in types,
            "width": 720, "height": 1280, "playable": True}


def render_live_clip(segment_paths, output_path, *, work_dir,
                     encoder_mode=None, timeout=240, ffprobe="ffprobe"):
    """Join pinned HLS segments, render a vertical MP4, validate, then publish.

    Work is written to a temporary MP4 and atomically renamed only after ffprobe
    confirms a video stream, expected dimensions, duration, and nonempty bytes.
    Audio is re-encoded with async timestamp correction to preserve A/V sync.
    """
    entries = []
    for item in segment_paths:
        if isinstance(item, dict):
            path = item.get("path")
            duration = max(0.0, float(item.get("duration") or 0.0))
            init_path = item.get("init_path")
        else:
            path, duration, init_path = item, 0.0, None
        path = os.path.realpath(path)
        init_path = os.path.realpath(init_path) if init_path else None
        entries.append((path, duration, init_path))
    if not entries:
        raise ValueError("No buffered media segments were selected for rendering.")
    root = os.path.realpath(work_dir)
    if any(os.path.commonpath((root, path)) != root
           or (init_path and os.path.commonpath((root, init_path)) != root)
           for path, _duration, init_path in entries):
        raise ValueError("A live clip segment path escaped its session directory.")
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    concat_path = os.path.join(os.path.dirname(output_path),
                               f".concat-{uuid.uuid4().hex}.txt")
    temp_path = output_path + f".{uuid.uuid4().hex}.tmp.mp4"
    with open(concat_path, "w", encoding="utf-8", newline="\n") as concat:
        concat.write("ffconcat version 1.0\n")
        for path, duration, init_path in entries:
            source = (f"concat:{init_path}|{path}"
                      if init_path and path.lower().endswith(".m4s") else path)
            concat.write(f"file {_ffconcat_quote(source)}\n")
            if duration > 0:
                concat.write(f"duration {duration:.6f}\n")

    try:
        probe = _run([
            ffprobe, "-v", "error", "-f", "concat", "-safe", "0", "-i", concat_path,
            "-show_entries", "stream=codec_type", "-of", "json",
        ], timeout=min(timeout, 20))
    except (OSError, subprocess.SubprocessError) as exc:
        try:
            os.remove(concat_path)
        except OSError:
            pass
        raise RuntimeError("live_clip_source_probe_failed") from exc
    if probe.returncode != 0:
        try:
            os.remove(concat_path)
        except OSError:
            pass
        raise RuntimeError("live_clip_source_probe_failed")
    try:
        source_types = {stream.get("codec_type") for stream in
                        json.loads(probe.stdout.decode("utf-8", "replace")).get("streams", [])}
    except (ValueError, TypeError, AttributeError):
        try:
            os.remove(concat_path)
        except OSError:
            pass
        raise RuntimeError("live_clip_source_probe_invalid") from None
    if "video" not in source_types:
        try:
            os.remove(concat_path)
        except OSError:
            pass
        raise RuntimeError("live_clip_source_has_no_video")
    has_audio = "audio" in source_types

    preferred = (encoder_mode or os.environ.get(
        "LIVE_FFMPEG_ENCODER", os.environ.get("FFMPEG_ENCODER", "auto"))).lower()
    encoders = ["x264"] if preferred == "x264" else ["nvenc", "x264"]
    last_error = None
    try:
        for encoder in encoders:
            command = [
                "ffmpeg", "-y", "-hide_banner", "-nostdin", "-loglevel", "error",
                "-threads", "1", "-f", "concat", "-safe", "0", "-i", concat_path,
                "-map", "0:v:0",
            ]
            if has_audio:
                command += ["-map", "0:a:0"]
            command += ["-vf",
                "scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280,setsar=1",
                "-fps_mode", "cfr", *_encoder_args(encoder),
            ]
            if has_audio:
                command += ["-c:a", "aac", "-b:a", "192k",
                            "-af", "aresample=async=1:first_pts=0"]
            command += ["-pix_fmt", "yuv420p", "-map_metadata", "-1",
                        "-movflags", "+faststart", temp_path]
            try:
                result = _run(command, timeout=timeout)
                if result.returncode != 0:
                    last_error = RuntimeError(
                        f"live_clip_encode_failed_{encoder}_{result.returncode}")
                    try:
                        os.remove(temp_path)
                    except OSError:
                        pass
                    continue
                validation = validate_output(temp_path)
                os.replace(temp_path, output_path)
                return {**validation, "encoder": encoder,
                        "file_size_bytes": os.path.getsize(output_path)}
            except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
                last_error = exc
                try:
                    os.remove(temp_path)
                except OSError:
                    pass
        raise RuntimeError(str(last_error or "live_clip_render_failed"))
    finally:
        for path in (concat_path, temp_path):
            try:
                os.remove(path)
            except OSError:
                pass

