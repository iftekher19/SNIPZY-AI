"""Bounded, deterministic live-event scoring from inexpensive segment signals.

The scorer intentionally requires support from more than one signal. It is a
local first pass; transcript and provider reranking can be layered on later
without delaying a live candidate.
"""
from __future__ import annotations

import math
import statistics
import uuid
from collections import deque


def _unit(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return 0.0
    return min(1.0, max(0.0, value)) if math.isfinite(value) else 0.0


def score_live_signals(metrics, *, audio_baseline_db=-48.0):
    """Return normalized multi-signal confidence and reasons for a segment."""
    metrics = metrics if isinstance(metrics, dict) else {}
    try:
        rms_db = float(metrics.get("audio_rms_db", -100.0))
    except (TypeError, ValueError):
        rms_db = -100.0
    try:
        peak_db = float(metrics.get("audio_peak_db", -100.0))
    except (TypeError, ValueError):
        peak_db = -100.0
    energy = _unit((rms_db + 52.0) / 40.0)
    spike = _unit((rms_db - float(audio_baseline_db) - 5.0) / 15.0)
    peak = _unit((peak_db + 32.0) / 28.0)
    motion = _unit(metrics.get("visual_motion", 0.0))
    speech = _unit(metrics.get("speech_activity", 0.0))
    scene = 1.0 if metrics.get("scene_change") else 0.0

    audio_signal = max(energy, peak * 0.8, speech)
    visual_signal = max(motion, scene * 0.85)
    score = _unit(0.30 * energy + 0.20 * spike + 0.12 * peak
                  + 0.20 * motion + 0.10 * scene + 0.08 * speech)
    reasons = []
    if energy >= 0.35:
        reasons.append("audio_energy")
    if spike >= 0.25:
        reasons.append("audio_spike")
    if peak >= 0.45:
        reasons.append("audio_peak")
    if motion >= 0.30:
        reasons.append("visual_motion")
    if scene:
        reasons.append("scene_change")
    if speech >= 0.40:
        reasons.append("speech_activity")
    # Two independent signal families are required: unusually strong audio
    # alone or a cut alone must not create a clip.
    supported = ((audio_signal >= 0.35 and visual_signal >= 0.25)
                 or (energy >= 0.35 and speech >= 0.40)
                 or (motion >= 0.30 and scene > 0))
    return {
        "score": score,
        "supported": supported,
        "signals": reasons,
        "audio_energy": energy,
        "audio_spike": spike,
        "visual_activity": max(motion, scene),
    }


class LiveEventDetector:
    """Merge nearby segment signals into context-bounded live event windows."""

    def __init__(self, session_id, *, pre_roll_seconds=10, post_roll_seconds=8,
                 min_clip_seconds=20, max_clip_seconds=60, min_score=0.58,
                 cooldown_seconds=25, history_limit=1200):
        self.session_id = str(session_id)
        self.pre_roll_seconds = max(0.0, float(pre_roll_seconds))
        self.post_roll_seconds = max(1.0, float(post_roll_seconds))
        self.min_clip_seconds = max(1.0, float(min_clip_seconds))
        self.max_clip_seconds = max(self.min_clip_seconds, float(max_clip_seconds))
        self.min_score = _unit(min_score)
        self.cooldown_seconds = max(0.0, float(cooldown_seconds))
        self.history = deque(maxlen=max(8, int(history_limit)))
        self._offset = 0.0
        self._last_sequence = None
        self._baseline = deque(maxlen=8)
        self._open = None
        self._quiet = 0.0
        self._last_emitted_end = -math.inf

    def update(self, sequence, duration, metrics):
        """Consume one finalized segment and return a completed event, if any."""
        sequence = int(sequence)
        duration = max(0.0, float(duration))
        if duration <= 0 or (self._last_sequence is not None
                             and sequence <= self._last_sequence):
            return None
        baseline = (statistics.median(self._baseline)
                    if self._baseline else -48.0)
        scored = score_live_signals(metrics, audio_baseline_db=baseline)
        try:
            rms_db = float((metrics or {}).get("audio_rms_db", -100.0))
        except (TypeError, ValueError):
            rms_db = -100.0
        sample = {
            "sequence": sequence, "start": self._offset,
            "end": self._offset + duration, "duration": duration,
            **scored,
        }
        self.history.append(sample)
        self._offset += duration
        self._last_sequence = sequence

        active = scored["supported"] and scored["score"] >= self.min_score
        emitted = None
        if active:
            self._baseline.append(rms_db)
            self._quiet = 0.0
            if self._open is None:
                self._open = {
                    "event_start": sample["start"], "peak_score": scored["score"],
                    "signals": set(scored["signals"]),
                }
            else:
                self._open["peak_score"] = max(
                    self._open["peak_score"], scored["score"])
                self._open["signals"].update(scored["signals"])
        else:
            self._baseline.append(rms_db)
            if self._open is not None:
                self._quiet += duration
                if self._quiet >= self.post_roll_seconds:
                    emitted = self._finish(sample["end"])
        return emitted

    def _finish(self, end_offset):
        opened = self._open
        self._open = None
        self._quiet = 0.0
        if opened is None:
            return None
        start_offset = max(0.0, opened["event_start"] - self.pre_roll_seconds)
        end_offset = max(end_offset, opened["event_start"])
        if end_offset - start_offset < self.min_clip_seconds:
            end_offset = min(self._offset, start_offset + self.min_clip_seconds)
        if end_offset - start_offset > self.max_clip_seconds:
            start_offset = end_offset - self.max_clip_seconds
        if opened["event_start"] - self._last_emitted_end < self.cooldown_seconds:
            return None
        selected = [item for item in self.history
                    if item["end"] > start_offset and item["start"] < end_offset]
        if not selected:
            return None
        first, last = selected[0], selected[-1]
        self._last_emitted_end = end_offset
        start_seq, end_seq = first["sequence"], last["sequence"]
        event_id = str(uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"snipzy-live:{self.session_id}:{start_seq}:{end_seq}"))
        return {
            "event_id": event_id,
            "start_sequence": start_seq,
            "end_sequence": end_seq,
            "start_offset_seconds": round(first["start"], 3),
            "end_offset_seconds": round(last["end"], 3),
            "duration_seconds": round(last["end"] - first["start"], 3),
            "confidence": round(opened["peak_score"], 4),
            "signals": sorted(opened["signals"]),
            "selection_method": "local_signals",
            "status": "detected",
        }

    def finish(self):
        """Close an active event on Stop/ENDLIST without waiting for more media."""
        if self._open is None:
            return None
        return self._finish(self._offset)

    def export_state(self):
        opened = None
        if self._open is not None:
            opened = {**self._open, "signals": sorted(self._open["signals"])}
        return {
            "version": 1, "offset": self._offset,
            "last_sequence": self._last_sequence,
            "baseline": list(self._baseline), "open": opened,
            "quiet": self._quiet,
            "last_emitted_end": self._last_emitted_end,
            "history": list(self.history),
        }

    @classmethod
    def from_state(cls, session_id, state, **kwargs):
        detector = cls(session_id, **kwargs)
        if not isinstance(state, dict) or state.get("version") != 1:
            return detector
        detector._offset = max(0.0, float(state.get("offset", 0.0)))
        detector._last_sequence = state.get("last_sequence")
        detector._baseline.extend(float(value) for value in state.get("baseline", [])[-8:])
        detector._quiet = max(0.0, float(state.get("quiet", 0.0)))
        detector._last_emitted_end = float(state.get("last_emitted_end", -math.inf))
        for item in state.get("history", [])[-detector.history.maxlen:]:
            if isinstance(item, dict):
                detector.history.append(dict(item))
        opened = state.get("open")
        if isinstance(opened, dict):
            detector._open = {
                "event_start": float(opened.get("event_start", 0.0)),
                "peak_score": _unit(opened.get("peak_score", 0.0)),
                "signals": set(opened.get("signals") or []),
            }
        return detector

