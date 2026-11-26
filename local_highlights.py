"""Deterministic transcript and speech activity based clip selection."""
from __future__ import annotations

import math
import os
import re

from clip_selection import (clip_duration_bounds, enrich_highlight_candidates,
                            shortlist_target)


_PAYOFF = re.compile(
    r"\b(but|however|because|so|therefore|finally|actually|surprising|"
    r"important|mistake|problem|solution|secret|result|lesson|never|"
    r"always|first|best|worst|why|how|what if)\b", re.I)


def _positive_float(name, default, low, high):
    try:
        value = float(os.environ.get(name, default))
    except (TypeError, ValueError):
        value = float(default)
    return min(high, max(low, value))


def _segments(transcript, duration):
    out = []
    for segment in (transcript or {}).get("segments") or []:
        if not isinstance(segment, dict):
            continue
        try:
            start = max(0.0, float(segment.get("start", 0)))
            end = min(duration, float(segment.get("end", start)))
        except (TypeError, ValueError):
            continue
        text = re.sub(r"\s+", " ", str(segment.get("text") or "")).strip()
        if end > start and text:
            out.append((start, end, text, segment))
    return out


def _activity_seconds(segments, start, end):
    intervals = sorted((max(start, s), min(end, e)) for s, e, *_ in segments
                       if min(end, e) > max(start, s))
    total = 0.0
    cursor = start
    for lo, hi in intervals:
        lo = max(lo, cursor)
        if hi > lo:
            total += hi - lo
            cursor = hi
    return total


def _candidate_score(segments, start, end):
    span = max(1.0, end - start)
    selected = [item for item in segments if item[1] > start and item[0] < end]
    text = " ".join(item[2] for item in selected)
    word_count = len(re.findall(r"\b[\w’'-]+\b", text))
    activity = _activity_seconds(segments, start, end) / span
    # The caps make scores comparable across clips of different lengths.
    speech = min(1.0, activity / 0.58)
    density = min(1.0, word_count / max(1.0, span * 1.8))
    payoff = min(1.0, len(_PAYOFF.findall(text)) / 3.0)
    punctuation = min(1.0, len(re.findall(r"[!?]", text)) / 3.0)
    score = round(42 * speech + 33 * density + 18 * payoff + 7 * punctuation)
    return score, word_count, activity, text


def local_highlights(transcript, video_duration):
    """Return non-overlapping transcript and speech-activity based picks.

    ``LOCAL_HIGHLIGHT_SECONDS``, ``LOCAL_HIGHLIGHT_MAX_CLIPS`` and
    ``LOCAL_HIGHLIGHT_MIN_WORDS`` tune span length, result count, and the
    transcript density threshold. Candidate ranking combines segment timing,
    estimated speech activity, word density, and payoff language.
    """
    try:
        duration = max(0.0, float(video_duration or 0))
    except (TypeError, ValueError):
        return []
    if not math.isfinite(duration) or duration <= 0:
        return []

    minimum, maximum = clip_duration_bounds()
    clip_seconds = _positive_float(
        "LOCAL_HIGHLIGHT_SECONDS", min(40.0, maximum), minimum, maximum)
    clip_seconds = min(clip_seconds, duration)
    if clip_seconds < minimum and duration >= minimum:
        clip_seconds = minimum
    if clip_seconds <= 0:
        return []

    try:
        max_clips = max(1, min(10, int(os.environ.get(
            "LOCAL_HIGHLIGHT_MAX_CLIPS", shortlist_target(duration)))))
    except (TypeError, ValueError):
        max_clips = shortlist_target(duration)
    try:
        min_words = max(0, int(os.environ.get("LOCAL_HIGHLIGHT_MIN_WORDS", "12")))
    except (TypeError, ValueError):
        min_words = 12

    segments = _segments(transcript, duration)
    # Silence has no transcript highlight. Visual-only sources use the
    # scene/activity selector below instead of manufacturing evenly spaced
    # speech candidates.
    if not segments:
        return []
    step = max(5.0, min(15.0, clip_seconds / 3.0))
    last_start = max(0.0, duration - clip_seconds)
    starts = {round(min(last_start, i * step), 3)
              for i in range(int(last_start / step) + 1)}
    starts.add(round(last_start, 3))
    # Segment boundaries refine the grid, but cap them so a long transcript
    # cannot turn fallback selection into a quadratic scan over thousands of
    # candidates.
    boundary_stride = max(1, math.ceil(len(segments) / 200))
    for seg_start, *_ in segments[::boundary_stride]:
        starts.add(round(min(last_start, max(0.0, seg_start)), 3))

    candidates = []
    for start in sorted(starts):
        end = min(duration, start + clip_seconds)
        score, words, activity, text = _candidate_score(segments, start, end)
        if words < min_words:
            # Sparse speech can still be useful when the source has little
            # dialogue; retain it but rank it below complete moments.
            score = max(0, score - 12)
        if words == 0 or activity <= 0:
            continue
        candidates.append({
            "start": round(start, 3),
            "end": round(end, 3),
            "quality_score": score,
            "predicted_score": score,
            "category": "moment",
            "highlight_reason": (
                f"Local timing heuristic: {words} transcript words and "
                f"{activity:.0%} speech activity in this span."
            ),
            "why": (
                f"Locally detected from {words} transcript words and "
                f"{activity:.0%} speech activity."
            ),
            "hook": "",
        })

    # Favor the heuristic's strongest spans, then return clips in timeline order.
    chosen = []
    for candidate in sorted(candidates, key=lambda item: item["quality_score"], reverse=True):
        start, end = candidate["start"], candidate["end"]
        if any(min(end, other["end"]) - max(start, other["start"])
               > min(end - start, other["end"] - other["start"]) * 0.25
               for other in chosen):
            continue
        chosen.append(candidate)
        if len(chosen) >= max_clips:
            break
    chosen.sort(key=lambda item: item["start"])
    for candidate in chosen:
        candidate["selection_method"] = "local"
        candidate["selection_label"] = "Locally detected"
        candidate["video_title_for_youtube_short"] = "Locally detected highlight"
        candidate["video_description_for_tiktok"] = ""
        candidate["video_description_for_instagram"] = ""
    return enrich_highlight_candidates(chosen, transcript, duration)


def visual_activity_highlights(samples, scene_cuts, video_duration):
    """Rank scene-aligned visual windows from sampled proxy motion and cuts.

    ``samples`` is a sequence of ``(timestamp_seconds, normalized_motion)``
    pairs from a low-resolution proxy. Empty/no-motion material gets one
    deterministic midpoint candidate labeled as a low-confidence fallback;
    it never fans out into arbitrary timeline clips.
    """
    try:
        duration = float(video_duration)
    except (TypeError, ValueError):
        return []
    if not math.isfinite(duration) or duration <= 0:
        return []
    minimum, maximum = clip_duration_bounds()
    seconds = _positive_float(
        "LOCAL_HIGHLIGHT_SECONDS", min(40.0, maximum), minimum, maximum)
    seconds = min(duration, seconds)
    if seconds <= 0:
        return []
    points = []
    for item in samples or []:
        try:
            at, motion = float(item[0]), float(item[1])
        except (TypeError, ValueError, IndexError):
            continue
        if math.isfinite(at) and math.isfinite(motion) and 0 <= at <= duration:
            points.append((at, max(0.0, motion)))
    if not points:
        return []

    cuts = []
    for cut in scene_cuts or []:
        try:
            value = float(cut)
        except (TypeError, ValueError):
            continue
        if math.isfinite(value) and 0 < value < duration:
            cuts.append(value)
    cuts.sort()
    motions = sorted(value for _, value in points)
    reference = motions[min(len(motions) - 1, int((len(motions) - 1) * 0.9))]
    has_signal = reference > 1e-6 or bool(cuts)
    last_start = max(0.0, duration - seconds)
    step = max(5.0, min(15.0, seconds / 3.0))
    starts = {round(min(last_start, i * step), 3)
              for i in range(int(last_start / step) + 1)}
    starts.add(round(last_start, 3))
    starts.update(round(min(last_start, max(0.0, cut)), 3) for cut in cuts)

    if not has_signal:
        start = round(max(0.0, min(last_start, (duration - seconds) / 2.0)), 3)
        end = min(duration, start + seconds)
        return [{
            "start": start, "end": round(end, 3),
            "start_time": start, "end_time": round(end, 3),
            "duration": round(end - start, 3),
            "quality_score": 0, "predicted_score": 0,
            "category": "moment", "hook": "",
            "highlight_reason": (
                "Low-confidence midpoint fallback; no motion or scene changes were detected."),
            "why": "Low-confidence visual fallback because the source appears static.",
            "selection_method": "local",
            "selection_label": "Local fallback · static source",
            "video_title_for_youtube_short": "Static source segment",
            "video_description_for_tiktok": "",
            "video_description_for_instagram": "",
        }]

    candidates = []
    for start in starts:
        end = min(duration, start + seconds)
        window = [value for at, value in points if start <= at < end]
        motion = sum(window) / len(window) if window else 0.0
        scene_count = sum(start < cut < end for cut in cuts)
        score = (round(70 * min(1.0, motion / reference)
                       + min(30, scene_count * 5)) if has_signal else 0)
        candidates.append({
            "start": round(start, 3), "end": round(end, 3),
            "quality_score": score, "predicted_score": score,
            "category": "moment", "hook": "",
            "highlight_reason": (
                f"Sampled visual activity: motion {motion:.3f}; "
                f"{scene_count} scene change(s)." if has_signal else
                "Low-confidence midpoint fallback; no motion or scene changes were detected."
            ),
            "why": ("Locally detected from sampled visual motion and scene changes."
                    if has_signal else
                    "Low-confidence visual fallback because the source appears static."),
            "selection_method": "local",
            "selection_label": "Locally detected · scenes" if has_signal
            else "Local fallback · static source",
            "video_title_for_youtube_short": "Local visual highlight",
            "video_description_for_tiktok": "",
            "video_description_for_instagram": "",
        })

    ranked = sorted(candidates, key=lambda item: (
        item["quality_score"],
        -abs((item["start"] + item["end"]) / 2 - duration / 2)), reverse=True)
    try:
        count = max(1, min(10, int(os.environ.get(
            "LOCAL_HIGHLIGHT_MAX_CLIPS", shortlist_target(duration)))))
    except (TypeError, ValueError):
        count = shortlist_target(duration)
    chosen = []
    for candidate in ranked:
        start, end = candidate["start"], candidate["end"]
        if any(min(end, other["end"]) - max(start, other["start"])
               > min(end - start, other["end"] - other["start"]) * 0.25
               for other in chosen):
            continue
        chosen.append(candidate)
        if len(chosen) >= count:
            break
    # Confidence order is intentional: main.py renders candidates in this
    # order so the strongest local visual moment finishes first.
    return chosen


def _mark_method(result, method, label=None):
    output = dict(result or {})
    clips = output.get("shorts") or []
    label = (label or output.get("selection_label")
             or next((clip.get("selection_label") for clip in clips
                      if isinstance(clip, dict) and clip.get("selection_label")), None)
             or ("AI-selected" if method == "ai" else "Locally detected"))
    output["selection_method"] = method
    output["selection_label"] = label
    output["shorts"] = [
        {**clip, "selection_method": method,
         "selection_label": clip.get("selection_label") or label}
        for clip in clips
    ]
    return output


def _usable_shorts(result, video_duration):
    try:
        duration = float(video_duration)
    except (TypeError, ValueError):
        return False
    minimum, maximum = clip_duration_bounds()
    for clip in (result or {}).get("shorts") or []:
        try:
            start = float(clip.get("start_time", clip.get("start")))
            end = float(clip.get("end_time", clip.get("end")))
        except (TypeError, ValueError, AttributeError):
            continue
        if (math.isfinite(start) and math.isfinite(end) and 0 <= start < end <= duration
                and minimum <= end - start <= maximum):
            return True
    return False


def select_highlights(transcript, video_duration, ai_selector=None,
                      on_fallback=None, local_selector=None):
    """Use AI when available; return local picks if it is absent or fails."""
    if ai_selector is not None:
        try:
            result = ai_selector()
            if _usable_shorts(result, video_duration):
                return _mark_method(result, "ai", "AI-selected")
            reason = "AI returned no usable highlights"
        except Exception as exc:
            status = None
            for attr in ("status_code", "code"):
                value = getattr(exc, attr, None)
                if callable(value):
                    try:
                        value = value()
                    except Exception:
                        value = None
                if value is not None:
                    match = re.search(r"\b(429|503)\b", str(value))
                    if match:
                        status = match.group(1)
                        break
            if status is None:
                match = re.search(r"\b(429|503)\b", str(exc))
                status = match.group(1) if match else None
            if status is None:
                upper = str(exc).upper()
                if "RESOURCE_EXHAUSTED" in upper:
                    status = "429"
                elif "UNAVAILABLE" in upper:
                    status = "503"
            reason = f"AI provider returned HTTP {status}" if status else (
                f"AI selection failed ({type(exc).__name__})")
        if on_fallback:
            on_fallback(reason)
    result = (local_selector() if local_selector is not None else
              {"shorts": local_highlights(transcript, video_duration)})
    return _mark_method(result, "local")
