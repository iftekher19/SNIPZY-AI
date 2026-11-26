"""Small, testable safeguards and utilities for independent clip rendering."""
from __future__ import annotations

import math
import json
import os
import subprocess
import time
import uuid


def fast_vertical_filter(width, height, *, output_width=1080, output_height=1920):
    """Center-crop to 9:16 for the first provisional render, then scale once.

    This path deliberately avoids scene models and NVENC so it can render
    alongside GPU transcription without waiting for the ASR lock. Later clips
    still use the normal subject-aware quality renderer.
    """
    width, height = int(width), int(height)
    output_width, output_height = int(output_width), int(output_height)
    if min(width, height, output_width, output_height) <= 0:
        raise ValueError("video dimensions must be positive")
    ratio = output_width / output_height
    if width / height > ratio:
        crop_h = height - height % 2
        crop_w = max(2, min(width - width % 2,
                            int(crop_h * ratio) // 2 * 2))
        crop_x = max(0, (width - crop_w) // 2)
        crop_x -= crop_x % 2
        crop_y = 0
    else:
        crop_w = width - width % 2
        crop_h = max(2, min(height - height % 2,
                            int(crop_w / ratio) // 2 * 2))
        crop_x = 0
        crop_y = max(0, (height - crop_h) // 2)
        crop_y -= crop_y % 2
    return (f"crop={crop_w}:{crop_h}:{crop_x}:{crop_y},"
            f"scale={output_width}:{output_height}:flags=lanczos,setsar=1")


def render_fast_provisional(source_path, output_path, start, end, *,
                            output_format="vertical", ffmpeg="ffmpeg",
                            ffprobe="ffprobe", timeout=300,
                            runner=subprocess.run):
    """Render and validate the first short without initializing GPU workloads.

    It reads the source only once, seeks to the selected range, center-crops to
    the requested output ratio, and writes an atomic, browser-ready MP4 with
    faststart. Audio is timestamp-corrected while encoding to AAC; a silent
    source remains valid.
    """
    try:
        start, end = float(start), float(end)
    except (TypeError, ValueError):
        raise ValueError("clip timestamps must be numeric") from None
    if not math.isfinite(start) or not math.isfinite(end) or start < 0 or end <= start:
        raise ValueError("clip timestamps are invalid")
    if not os.path.isfile(source_path):
        raise FileNotFoundError("source video is unavailable")
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)

    probe = runner([
        ffprobe, "-v", "error", "-show_entries",
        "stream=codec_type,width,height", "-of", "json", source_path,
    ], capture_output=True, text=True, timeout=30)
    if probe.returncode != 0:
        raise RuntimeError("source video probe failed")
    try:
        streams = json.loads(probe.stdout or "{}").get("streams") or []
        video = next(item for item in streams if item.get("codec_type") == "video")
        width, height = int(video["width"]), int(video["height"])
    except (ValueError, TypeError, KeyError, StopIteration):
        raise RuntimeError("source video has no usable video stream") from None
    has_audio = any(item.get("codec_type") == "audio" for item in streams)
    if output_format == "horizontal":
        output_width, output_height = width - width % 2, height - height % 2
    elif output_format == "square":
        output_width = output_height = 1080
    else:
        output_width, output_height = 1080, 1920

    temporary = output_path + f".{uuid.uuid4().hex}.tmp.mp4"
    command = [
        ffmpeg, "-y", "-hide_banner", "-nostdin", "-loglevel", "error",
        "-ss", f"{start:.3f}", "-i", source_path,
        "-t", f"{end - start:.3f}", "-map", "0:v:0",
    ]
    if has_audio:
        command += ["-map", "0:a:0"]
    else:
        command += ["-an"]
    command += [
        "-vf", fast_vertical_filter(
            width, height, output_width=output_width, output_height=output_height),
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18",
        "-threads", "2", "-pix_fmt", "yuv420p",
    ]
    if has_audio:
        command += ["-c:a", "aac", "-b:a", "192k", "-af",
                    "aresample=async=1:first_pts=0"]
    command += ["-map_metadata", "-1", "-movflags", "+faststart", temporary]
    try:
        result = runner(command, stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE, timeout=timeout)
        if result.returncode != 0 or not os.path.isfile(temporary) \
                or os.path.getsize(temporary) < 1024:
            raise RuntimeError("first provisional clip render failed")
        validation = runner([
            ffprobe, "-v", "error", "-show_entries",
            "format=duration:stream=codec_type,width,height", "-of", "json", temporary,
        ], capture_output=True, text=True, timeout=30)
        if validation.returncode != 0:
            raise RuntimeError("first provisional clip validation failed")
        try:
            payload = json.loads(validation.stdout or "{}")
            rendered_streams = payload.get("streams") or []
            rendered_video = next(item for item in rendered_streams
                                  if item.get("codec_type") == "video")
            rendered_duration = float(payload["format"]["duration"])
            rendered_size = (int(rendered_video["width"]),
                             int(rendered_video["height"]))
        except (ValueError, TypeError, KeyError, StopIteration):
            raise RuntimeError("first provisional clip validation failed") from None
        expected_duration = end - start
        if (rendered_size != (output_width, output_height)
                or not math.isfinite(rendered_duration)
                or rendered_duration <= 0
                or abs(rendered_duration - expected_duration) > max(2.0, expected_duration * 0.1)):
            raise RuntimeError("first provisional clip validation failed")
        os.replace(temporary, output_path)
        return {
            "duration_seconds": rendered_duration,
            "width": rendered_size[0], "height": rendered_size[1],
            "has_audio": any(item.get("codec_type") == "audio"
                              for item in rendered_streams),
            "playable": True, "encoder": "libx264", "provisional": True,
        }
    finally:
        try:
            if os.path.exists(temporary):
                os.remove(temporary)
        except OSError:
            pass


def validate_render_candidates(shorts, video_duration, min_duration, max_duration):
    """Keep only finite, in-bounds candidates inside the configured duration band.

    The candidate selector is probabilistic; its output is not trusted as a
    file-processing contract. Invalid candidates are dropped before they can
    be passed to FFmpeg. Valid copies are sorted and overlap-deduplicated while
    preserving every other model field.
    """
    try:
        source_duration = float(video_duration)
        minimum = float(min_duration)
        maximum = float(max_duration)
    except (TypeError, ValueError):
        return []
    if (not all(math.isfinite(v) for v in (source_duration, minimum, maximum))
            or source_duration <= 0 or minimum <= 0 or maximum < minimum):
        return []

    valid = []
    for candidate in shorts or []:
        if not isinstance(candidate, dict):
            continue
        try:
            start = float(candidate.get("start_time", candidate.get("start")))
            end = float(candidate.get("end_time", candidate.get("end")))
        except (TypeError, ValueError):
            continue
        proposal = candidate.get("proposed")
        if isinstance(proposal, (list, tuple)) and len(proposal) == 2:
            try:
                proposed_start, proposed_end = map(float, proposal)
            except (TypeError, ValueError):
                continue
            if (not math.isfinite(proposed_start) or not math.isfinite(proposed_end)
                    or proposed_start < 0 or proposed_end <= proposed_start
                    or proposed_end > source_duration):
                continue
        duration = end - start
        if (not math.isfinite(start) or not math.isfinite(end)
                or start < 0 or end > source_duration or duration < minimum
                or duration > maximum):
            continue
        clip = dict(candidate)
        clip.update({
            "start": round(start, 3),
            "end": round(end, 3),
            "start_time": round(start, 3),
            "end_time": round(end, 3),
            "duration": round(duration, 3),
        })
        valid.append(clip)

    if not valid:
        return []
    from clip_selection import dedupe_overlapping
    return sorted(dedupe_overlapping(valid), key=lambda clip: clip["start"])


def render_with_retry(render_one, retries=1, retry_delay=0, before_retry=None,
                      sleep=time.sleep):
    """Run one clip render and retry failures sequentially; return (ok, error)."""
    attempts = max(0, int(retries)) + 1
    last_error = None
    for attempt in range(attempts):
        try:
            if render_one():
                return True, None
            last_error = RuntimeError("renderer returned an unsuccessful result")
        except Exception as exc:
            last_error = exc
        if attempt + 1 < attempts:
            if retry_delay > 0:
                sleep(retry_delay)
            if before_retry is not None:
                before_retry()
    return False, last_error


def generate_clip_thumbnail(video_path, thumbnail_path, seek_seconds):
    """Extract one JPEG preview frame without touching the rendered MP4."""
    seek = max(0.0, float(seek_seconds))
    temporary_path = f"{thumbnail_path}.{uuid.uuid4().hex}.tmp.jpg"
    command = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-ss", f"{seek:.3f}", "-i", video_path,
        "-map", "0:v:0", "-frames:v", "1", "-vf",
        "scale=540:-2:force_original_aspect_ratio=decrease",
        "-q:v", "2", "-an", temporary_path,
    ]
    try:
        result = subprocess.run(command, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, timeout=120)
        if (result.returncode != 0 or not os.path.isfile(temporary_path)
                or os.path.getsize(temporary_path) == 0):
            return False
        # Atomic replacement ensures readers never see a partial JPEG.
        os.replace(temporary_path, thumbnail_path)
        return True
    except (OSError, subprocess.SubprocessError):
        return False
    finally:
        try:
            if os.path.exists(temporary_path):
                os.remove(temporary_path)
        except OSError:
            pass
