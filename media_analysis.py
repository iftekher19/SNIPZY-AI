"""One-pass media preparation and lightweight pre-transcription analysis."""
from __future__ import annotations

import math
import os
import subprocess
import tempfile
import wave

import cv2
import numpy as np

from clip_selection import clip_duration_bounds


def _has_audio(path):
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0",
         "-show_entries", "stream=index", "-of", "csv=p=0", path],
        check=False, capture_output=True, text=True, timeout=60,
    )
    return bool(result.stdout.strip())


def prepare_analysis_bundle(video_path, work_dir, sample_fps=None, width=320):
    """Decode the source once into PCM audio and a small, silent analysis proxy.

    The proxy is analysis-only. Final clip renders always use ``video_path``.
    Returns (temp_dir, audio_path|None, proxy_path, duration, source_fps).
    """
    sample_fps = sample_fps or float(os.environ.get("SCENE_ANALYSIS_FPS", "1.5"))
    sample_fps = min(2.0, max(0.5, float(sample_fps)))
    temp_dir = tempfile.mkdtemp(prefix=".analysis-", dir=work_dir)
    proxy_path = os.path.join(temp_dir, "analysis-proxy.mp4")
    audio_path = os.path.join(temp_dir, "analysis-audio.wav")
    has_audio = _has_audio(video_path)
    try:
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=r_frame_rate,width,height",
             "-show_entries", "format=duration", "-of", "json", video_path],
            check=True, capture_output=True, text=True, timeout=60,
        )
        import json
        payload = json.loads(probe.stdout)
        stream = (payload.get("streams") or [{}])[0]
        duration = float((payload.get("format") or {}).get("duration") or 0)
        rate = str(stream.get("r_frame_rate") or "30/1").split("/")
        source_fps = float(rate[0]) / max(1.0, float(rate[1]))
        if duration <= 0 or not math.isfinite(duration):
            raise ValueError("Could not determine source video duration")

        command = ["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error",
                   "-i", video_path]
        if has_audio:
            command += ["-map", "0:a:0", "-vn", "-ac", "1", "-ar", "16000",
                        "-c:a", "pcm_s16le", audio_path]
        command += ["-map", "0:v:0", "-an", "-vf",
                    f"fps={sample_fps:g},scale={int(width)}:-2:flags=fast_bilinear",
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "34",
                    "-threads", "1", "-movflags", "+faststart", proxy_path]
        timeout = max(60, int(os.environ.get("ANALYSIS_PREP_TIMEOUT_SECONDS", "900")))
        subprocess.run(command, check=True, capture_output=True, timeout=timeout)
        return temp_dir, audio_path if has_audio else None, proxy_path, duration, source_fps
    except Exception:
        import shutil
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise


def read_pcm_wave(path):
    """Read the bundle's mono 16-bit PCM without another decode pass."""
    if not path:
        return None, 16000
    with wave.open(path, "rb") as source:
        rate = int(source.getframerate())
        width = int(source.getsampwidth())
        channels = int(source.getnchannels())
        frames = source.readframes(source.getnframes())
    if width != 2:
        raise ValueError(f"Expected 16-bit PCM, got {width * 8}-bit")
    samples = np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0
    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1)
    return samples, rate


def speech_activity(samples, sample_rate=16000):
    """Fast adaptive RMS speech-activity estimate; returns (start,end) seconds."""
    if samples is None or not len(samples):
        return []
    frame = max(1, int(sample_rate * 0.02))
    usable = len(samples) // frame * frame
    if usable < frame:
        return []
    blocks = np.asarray(samples[:usable], dtype=np.float32).reshape(-1, frame)
    rms = np.sqrt(np.mean(blocks * blocks, axis=1) + 1e-12)
    floor = float(np.percentile(rms, 20))
    upper = float(np.percentile(rms, 85))
    threshold = max(0.004, floor * 2.2, upper * 0.16)
    active = rms >= threshold
    # Close short gaps (breaths and consonant transitions) in linear time.
    gap_frames = max(1, int(round(0.24 / 0.02)))
    indexes = np.flatnonzero(active)
    if len(indexes):
        groups = np.split(indexes, np.flatnonzero(np.diff(indexes) > 1) + 1)
        for left, right in zip(groups, groups[1:]):
            if right[0] - left[-1] - 1 <= gap_frames:
                active[left[-1] + 1:right[0]] = True
    spans = []
    indexes = np.flatnonzero(active)
    if not len(indexes):
        return []
    groups = np.split(indexes, np.flatnonzero(np.diff(indexes) > 1) + 1)
    for group in groups:
        if len(group) < 8:  # under 160 ms is usually a click or impact
            continue
        start = float(group[0] * 0.02)
        end = float((group[-1] + 1) * 0.02)
        spans.append((start, end))
    return spans


def sampled_scene_boundaries(proxy_path, min_gap=1.0):
    """Detect coarse cuts from already-sampled low-resolution proxy frames."""
    _activity, cuts = sampled_visual_signals(proxy_path, min_gap=min_gap)
    return cuts


def sampled_visual_signals(proxy_path, min_gap=1.0):
    """Measure low-resolution frame motion and scene cuts in one proxy pass."""
    capture = cv2.VideoCapture(proxy_path)
    if not capture.isOpened():
        capture.release()
        return [], []
    fps = capture.get(cv2.CAP_PROP_FPS) or 1.0
    previous = None
    previous_small = None
    cuts = [0.0]
    activity = []
    frame_index = 0
    last_cut = -float(min_gap)
    while True:
        ok, frame = capture.read()
        if not ok:
            break
        small = cv2.resize(frame, (160, 90), interpolation=cv2.INTER_AREA)
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        at = frame_index / fps
        motion = (float(np.mean(cv2.absdiff(gray, previous_small))) / 255.0
                  if previous_small is not None else 0.0)
        activity.append((at, motion))
        hist = cv2.calcHist([gray], [0], None, [32], [0, 256]).reshape(-1)
        cv2.normalize(hist, hist)
        if previous is not None:
            distance = cv2.compareHist(previous, hist, cv2.HISTCMP_BHATTACHARYYA)
            if distance >= 0.38 and at - last_cut >= min_gap:
                cuts.append(at)
                last_cut = at
        previous = hist
        previous_small = gray
        frame_index += 1
    capture.release()
    return activity, cuts


def _speech_seconds(spans, start, end):
    intervals = sorted((max(start, lo), min(end, hi)) for lo, hi in spans
                       if min(end, hi) > max(start, lo))
    total, cursor = 0.0, start
    for lo, hi in intervals:
        lo = max(cursor, lo)
        if hi > lo:
            total += hi - lo
            cursor = hi
    return total


def audio_activity_candidates(spans, scene_cuts, duration, count=1):
    """Rank scene-aligned provisional windows using speech activity and cuts."""
    duration = max(0.0, float(duration or 0))
    if duration <= 0 or not spans:
        return []
    minimum, maximum = clip_duration_bounds()
    try:
        seconds = float(os.environ.get("EARLY_CLIP_SECONDS", "30"))
    except (TypeError, ValueError):
        seconds = 30.0
    seconds = min(maximum, max(minimum, seconds), duration)
    last_start = max(0.0, duration - seconds)
    stride = max(3.0, min(10.0, seconds / 4.0))
    starts = {round(min(last_start, i * stride), 3)
              for i in range(int(last_start / stride) + 1)}
    starts.add(round(last_start, 3))
    starts.update(round(min(last_start, max(0.0, float(cut))), 3)
                  for cut in (scene_cuts or []))

    candidates = []
    for start in starts:
        end = min(duration, start + seconds)
        active = _speech_seconds(spans or [], start, end)
        scene_count = sum(start < cut < end for cut in (scene_cuts or []))
        speech_ratio = active / max(1.0, end - start)
        score = round(min(75.0, speech_ratio * 100.0) + min(25, scene_count * 4))
        candidates.append({
            "start": round(start, 3), "end": round(end, 3),
            "quality_score": score, "predicted_score": score,
            "category": "moment", "hook": "",
            "why": (f"Provisional local pick: {active:.1f}s of speech activity "
                    f"and {scene_count} scene change(s)."),
            "highlight_reason": "Ranked from speech activity and sampled scene changes.",
            "selection_method": "local", "selection_label": "Provisional local pick",
            "is_provisional": True, "render_status": "pending",
        })

    chosen = []
    for candidate in sorted(candidates, key=lambda item: item["quality_score"], reverse=True):
        if any(min(candidate["end"], kept["end"]) - max(candidate["start"], kept["start"])
               > min(candidate["end"] - candidate["start"],
                     kept["end"] - kept["start"]) * 0.25 for kept in chosen):
            continue
        chosen.append(candidate)
        if len(chosen) >= max(1, int(count)):
            break
    return chosen
