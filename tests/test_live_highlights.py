"""Local live-event scoring tests; no media decoder or network is required."""
from live_highlights import LiveEventDetector, score_live_signals


def test_single_audio_or_scene_signal_does_not_create_a_candidate():
    loud_only = score_live_signals({
        "audio_rms_db": -8, "audio_peak_db": -1,
        "visual_motion": 0, "scene_change": False,
    })
    cut_only = score_live_signals({
        "audio_rms_db": -70, "audio_peak_db": -60,
        "visual_motion": 0, "scene_change": True,
    })
    assert not loud_only["supported"]
    assert not cut_only["supported"]


def test_combined_audio_and_visual_signals_receive_high_score():
    result = score_live_signals({
        "audio_rms_db": -14, "audio_peak_db": -2,
        "visual_motion": 0.75, "scene_change": True,
        "speech_activity": 0.6,
    })
    assert result["supported"]
    assert result["score"] >= 0.58
    assert {"audio_energy", "visual_motion", "scene_change"} <= set(result["signals"])


def test_event_uses_preroll_postroll_and_is_idempotent():
    detector = LiveEventDetector(
        "session-1", pre_roll_seconds=4, post_roll_seconds=4,
        min_clip_seconds=6, max_clip_seconds=20, cooldown_seconds=10)
    quiet = {"audio_rms_db": -50, "audio_peak_db": -42,
             "visual_motion": 0.02}
    active = {"audio_rms_db": -14, "audio_peak_db": -2,
              "visual_motion": 0.75, "scene_change": True,
              "speech_activity": 0.6}

    assert detector.update(10, 2, quiet) is None
    assert detector.update(11, 2, quiet) is None
    assert detector.update(12, 2, active) is None
    assert detector.update(13, 2, active) is None
    assert detector.update(14, 2, quiet) is None
    event = detector.update(15, 2, quiet)

    assert event is not None
    assert event["start_sequence"] == 10
    assert event["end_sequence"] == 15
    assert event["duration_seconds"] == 12
    assert event["selection_method"] == "local_signals"
    assert event["confidence"] >= 0.58
    assert detector.update(15, 2, active) is None


def test_finish_closes_event_when_stream_stops_before_postroll():
    detector = LiveEventDetector(
        "session-2", pre_roll_seconds=2, post_roll_seconds=8,
        min_clip_seconds=4, max_clip_seconds=15)
    quiet = {"audio_rms_db": -50, "audio_peak_db": -42}
    active = {"audio_rms_db": -14, "audio_peak_db": -2,
              "visual_motion": 0.75, "scene_change": True}
    detector.update(1, 3, quiet)
    detector.update(2, 3, active)
    event = detector.finish()
    assert event is not None
    assert event["start_sequence"] == 1
    assert event["end_sequence"] == 2


def test_detector_state_restores_open_event_without_duplicate_sequence():
    detector = LiveEventDetector(
        "session-3", pre_roll_seconds=2, post_roll_seconds=4,
        min_clip_seconds=4, max_clip_seconds=15)
    quiet = {"audio_rms_db": -50, "audio_peak_db": -42}
    active = {"audio_rms_db": -14, "audio_peak_db": -2,
              "visual_motion": 0.75, "scene_change": True}
    detector.update(1, 3, quiet)
    detector.update(2, 3, active)

    recovered = LiveEventDetector.from_state("session-3", detector.export_state())
    assert recovered.update(2, 3, active) is None
    event = recovered.finish()
    assert event is not None
    assert event["start_sequence"] == 1
    assert event["end_sequence"] == 2
