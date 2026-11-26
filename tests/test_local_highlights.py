"""No-key and provider-outage highlight selection behavior."""
import pytest

from local_highlights import local_highlights, select_highlights


def _transcript():
    return {
        "language": "en",
        "segments": [
            {"start": 0, "end": 35,
             "text": "Welcome to the video. Today we explain the important idea.",
             "words": [{"word": "welcome", "start": 0.2, "end": 0.6}]},
            {"start": 48, "end": 82,
             "text": "But the surprising result is that this simple change works.",
             "words": [{"word": "surprising", "start": 49, "end": 50}]},
            {"start": 103, "end": 139,
             "text": "Finally, here is how the solution fixes the problem.",
             "words": [{"word": "finally", "start": 104, "end": 105}]},
            {"start": 151, "end": 178,
             "text": "That is the result. Thanks for watching.",
             "words": [{"word": "result", "start": 152, "end": 153}]},
        ],
    }


def test_local_selector_uses_speech_and_returns_renderable_spans():
    clips = local_highlights(_transcript(), 180)
    assert len(clips) >= 2
    assert all(15 <= clip["end"] - clip["start"] <= 60 for clip in clips)
    assert all(clip["selection_method"] == "local" for clip in clips)
    assert all(clip["transcript"] for clip in clips)


def test_no_speech_does_not_get_transcript_timeline_clips():
    clips = local_highlights({"segments": []}, 180)
    assert clips == []


def test_sparse_transcript_does_not_fill_silent_timeline_windows():
    transcript = {"segments": [{"start": 4, "end": 8,
                                 "text": "A short spoken sentence."}]}
    clips = local_highlights(transcript, 180)
    assert clips
    assert all(clip["transcript"] for clip in clips)
    assert all(clip["end"] > 4 and clip["start"] < 8 for clip in clips)


def test_visual_fallback_ranks_motion_and_scene_change_windows(monkeypatch):
    from local_highlights import visual_activity_highlights

    monkeypatch.setenv("LOCAL_HIGHLIGHT_SECONDS", "40")
    monkeypatch.setenv("CLIP_MIN_SECONDS", "15")
    monkeypatch.setenv("CLIP_MAX_SECONDS", "60")
    samples = [(second, 0.01 if second < 50 else 0.4)
               for second in range(0, 120, 2)]
    clips = visual_activity_highlights(samples, [60, 65, 70], 120)

    assert clips
    assert clips[0]["start"] >= 40
    assert clips[0]["selection_label"] == "Locally detected · scenes"


def test_static_visual_fallback_returns_one_midpoint_clip(monkeypatch):
    from local_highlights import visual_activity_highlights

    monkeypatch.setenv("LOCAL_HIGHLIGHT_SECONDS", "40")
    monkeypatch.setenv("CLIP_MIN_SECONDS", "15")
    monkeypatch.setenv("CLIP_MAX_SECONDS", "60")
    clips = visual_activity_highlights([(second, 0.0)
                                         for second in range(0, 120, 2)], [], 120)

    assert len(clips) == 1
    assert clips[0]["start"] == 40
    assert clips[0]["selection_label"] == "Local fallback · static source"


def test_ai_success_is_labeled_ai_selected():
    result = select_highlights(
        _transcript(), 180,
        ai_selector=lambda: {"shorts": [{"start": 50, "end": 80}]},
    )
    assert result["selection_label"] == "AI-selected"
    assert result["shorts"][0]["selection_method"] == "ai"


def test_http_503_uses_local_fallback_without_exposing_exception_text():
    class ServiceUnavailable(RuntimeError):
        status_code = 503

        def __str__(self):
            return "503 UNAVAILABLE api_key=should-not-be-logged"

    reasons = []

    def unavailable():
        raise ServiceUnavailable()

    result = select_highlights(_transcript(), 180, unavailable, reasons.append)
    assert result["selection_label"] == "Locally detected"
    assert result["shorts"]
    assert reasons == ["AI provider returned HTTP 503"]
    assert "should-not-be-logged" not in " ".join(reasons)


def test_missing_ai_selector_uses_local_fallback():
    result = select_highlights(_transcript(), 180)
    assert result["selection_method"] == "local"
    assert result["shorts"]


def test_gemini_selector_uses_local_fallback_when_no_key(monkeypatch):
    main = pytest.importorskip("main")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(main.llm_backend, "active", lambda: False)
    monkeypatch.setattr(main, "_get_viral_clips_with_ai",
                        lambda *args, **kwargs: pytest.fail("AI called without a key"))
    result = main.get_viral_clips(_transcript(), 180)
    assert result["selection_label"] == "Locally detected"
    assert result["shorts"]


def test_silent_video_selection_uses_local_fallback_without_key(monkeypatch):
    main = pytest.importorskip("main")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(main, "_get_visual_clips_with_ai",
                        lambda *args, **kwargs: pytest.fail("AI called without a key"))
    result = main.get_visual_clips(
        "unused.mp4", 180,
        visual_activity=[(second, 0.25) for second in range(0, 180, 2)],
        scene_cuts=[60, 120],
    )
    assert result["shorts"]
    assert all(clip["selection_method"] == "local" for clip in result["shorts"])


def test_gemini_selector_falls_back_after_503(monkeypatch):
    main = pytest.importorskip("main")
    monkeypatch.setenv("GEMINI_API_KEY", "test-only-key")
    monkeypatch.setattr(main.llm_backend, "active", lambda: False)

    def unavailable(*args, **kwargs):
        raise RuntimeError("503 UNAVAILABLE")

    monkeypatch.setattr(main, "_get_viral_clips_with_ai", unavailable)
    result = main.get_viral_clips(_transcript(), 180)
    assert result["selection_label"] == "Locally detected"
    assert result["shorts"]


def test_gemini_success_is_preserved_and_labeled(monkeypatch):
    main = pytest.importorskip("main")
    monkeypatch.setenv("GEMINI_API_KEY", "test-only-key")
    monkeypatch.setattr(main.llm_backend, "active", lambda: False)
    monkeypatch.setattr(main, "_get_viral_clips_with_ai", lambda *args, **kwargs: {
        "shorts": [{"start": 50, "end": 80, "quality_score": 90}],
    })
    result = main.get_viral_clips(_transcript(), 180)
    assert result["selection_label"] == "AI-selected"
    assert result["shorts"][0]["selection_method"] == "ai"
