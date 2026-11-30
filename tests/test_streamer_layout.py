"""Streamer layout detection (streamer_layout.py).

The classifier is pure over per-frame observations, so every layout is driven
with hand-built detections: a webcam band above/below the game, a corner
overlay, a vertical split, and the cases that must NOT be auto-applied (no
face, an unstable layout, several faces).
"""

import numpy as np
import pytest

import streamer_layout as sl

W, H = 1920, 1080


def obs(faces=(), persons=(), seam_row=None, seam_col=None,
        strength=4.0, col_strength=4.0):
    return {
        "faces": [list(b) for b in faces],
        "persons": [list(b) for b in persons],
        "seam_row": seam_row,
        "seam_row_strength": strength if seam_row is not None else 0.0,
        "seam_col": seam_col,
        "seam_col_strength": col_strength if seam_col is not None else 0.0,
    }


def repeat(observation, n=10):
    return [dict(observation, faces=[list(b) for b in observation["faces"]])
            for _ in range(n)]


# A head inside a cam band: 280x220 at the top centre of a 1920x1080 frame.
TOP_FACE = [[820, 60, 280, 220]]
BOTTOM_FACE = [[820, 800, 280, 220]]
LEFT_OVERLAY = [[40, 760, 240, 180]]


def test_facecam_above_gameplay():
    result = sl.analyze_observations(repeat(obs(TOP_FACE, seam_row=0.32)), W, H)
    assert result["layout"] == "facecam_top_gameplay_bottom"
    assert result["confidence"] >= sl.MIN_CONFIDENCE
    assert result["facecam"] == {"x": 0.0, "y": 0.0, "width": 1.0, "height": 0.32}
    assert result["main_content"]["y"] == pytest.approx(0.32)
    assert result["main_content"]["height"] == pytest.approx(0.68)
    assert sl.usable_for_auto(result)


def test_facecam_below_gameplay():
    result = sl.analyze_observations(repeat(obs(BOTTOM_FACE, seam_row=0.66)), W, H)
    assert result["layout"] == "facecam_bottom_gameplay_top"
    assert result["facecam"]["y"] == pytest.approx(0.66)
    assert result["main_content"] == {"x": 0.0, "y": 0.0, "width": 1.0, "height": 0.66}


def test_facecam_overlay_without_boundary_evidence_requires_manual_review():
    result = sl.analyze_observations(repeat(obs(LEFT_OVERLAY)), W, H)
    assert result["layout"] == "facecam_overlay"
    assert result["main_content"] == {"x": 0.0, "y": 0.0, "width": 1.0, "height": 1.0}
    cam = result["facecam"]
    # Face coordinates can propose a region, but cannot verify its boundaries.
    assert cam["x"] == 0.0
    assert cam["width"] > 0.12
    assert 0.0 < cam["y"] < 0.9
    assert result["region_source"] == "face_based_estimate"
    assert result["requires_manual_review"] is True
    assert not sl.usable_for_auto(result)


def test_side_by_side():
    faces = [[1400, 380, 260, 210]]
    result = sl.analyze_observations(repeat(obs(faces, seam_col=0.68)), W, H)
    assert result["layout"] == "side_by_side"
    assert result["facecam"]["x"] == pytest.approx(0.68)
    assert result["facecam"]["width"] == pytest.approx(0.32)
    assert result["facecam_side"] == "right"
    assert result["main_content"]["width"] == pytest.approx(0.68)


def test_no_face_is_unknown_and_not_auto_applied():
    result = sl.analyze_observations(repeat(obs()), W, H)
    assert result["layout"] == "unknown"
    assert result["reason"] == "no_face"
    assert result["confidence"] == 0.0
    assert result["facecam"] is None
    assert not sl.usable_for_auto(result)


def test_no_frames_is_unknown():
    assert sl.analyze_observations([], W, H)["reason"] == "no_frames"


def test_person_detection_stands_in_for_a_small_face():
    # No face big enough for BlazeFace, but YOLO found the webcam's subject.
    result = sl.analyze_observations(
        repeat(obs(persons=[[820, 40, 260, 300]], seam_row=0.33)), W, H)
    assert result["layout"] == "facecam_top_gameplay_bottom"


def test_multiple_faces_is_classified_but_penalised():
    two = [[500, 60, 260, 200], [1200, 70, 250, 195]]
    result = sl.analyze_observations(repeat(obs(two, seam_row=0.32)), W, H)
    assert result["layout"] == "facecam_top_gameplay_bottom"
    assert result["warnings"]
    single = sl.analyze_observations(repeat(obs(TOP_FACE, seam_row=0.32)), W, H)
    assert result["confidence"] < single["confidence"]


def test_layout_changing_mid_video_is_not_forced():
    frames = repeat(obs(TOP_FACE, seam_row=0.30), 5) + \
        repeat(obs(BOTTOM_FACE, seam_row=0.70), 5)
    result = sl.analyze_observations(frames, W, H)
    # Neither seam is stable and the subject moves between the two bands.
    assert result["layout"] == "unknown"
    assert not sl.usable_for_auto(result)


def test_presenter_in_a_filmed_room_is_rejected():
    # A person filling the frame is not a webcam subject.
    frames = repeat(obs(persons=[[300, 80, 700, 980]]))
    assert sl.analyze_observations(frames, W, H)["layout"] == "unknown"


def test_seam_detection_finds_a_picture_boundary():
    # Two pictures: a dark camera band on top, a bright game area below.
    frame = np.zeros((360, 640, 3), dtype=np.uint8)
    frame[:130] = 30
    frame[130:] = 200
    row, row_strength, _col, _col_strength = sl.seam_candidates(frame)
    assert row is not None and row_strength >= sl.MIN_SEAM_STRENGTH
    assert abs(row - 130 / 359.0) < 0.03


def test_seam_candidates_handles_an_unreadable_frame():
    assert sl.seam_candidates(None) == (None, 0.0, None, 0.0)


def test_partial_width_edge_is_not_a_picture_border():
    # A bright webcam PANEL floating in the frame, not a full-width band: its
    # top edge must not be read as the camera/gameplay border.
    frame = np.full((360, 640, 3), 40, dtype=np.uint8)
    frame[40:300, 100:400] = 200
    rows, _cols = sl.seam_lines(frame)
    assert rows
    assert all(p["span"] < sl.MIN_SEAM_SPAN for p in rows)


def test_full_width_border_spans_the_frame():
    frame = np.full((360, 640, 3), 30, dtype=np.uint8)
    frame[130:] = 200
    rows, _cols = sl.seam_lines(frame)
    assert rows[0]["span"] > 0.9
    assert rows[0]["strength"] >= sl.MIN_SEAM_STRENGTH


def test_regions_are_validated_and_clamped():
    assert sl.validate_region({"x": -0.2, "y": 0.1, "width": 1.5, "height": 0.4}) == {
        "x": 0.0, "y": 0.1, "width": 1.0, "height": 0.4}
    assert sl.validate_region({"x": 0.1, "y": 0.1, "w": 0.3, "h": 0.3})["width"] == 0.3
    with pytest.raises(ValueError):
        sl.validate_region({"x": 0, "y": 0, "width": 0.01, "height": 0.5})
    with pytest.raises(ValueError):
        sl.validate_region({"x": 0, "y": 0, "width": "wide", "height": 0.5})
    with pytest.raises(ValueError):
        sl.validate_region(None)


def test_confidence_never_exceeds_one():
    result = sl.analyze_observations(repeat(obs(TOP_FACE, seam_row=0.3, strength=50)), W, H)
    assert 0.0 <= result["confidence"] <= 1.0


def test_detect_survives_an_unreadable_video(monkeypatch):
    monkeypatch.setattr(sl, "observe_frames", lambda *a, **k: ([], 0, 0))
    assert sl.detect("missing.mp4")["layout"] == "unknown"

    def boom(*a, **k):
        raise RuntimeError("cannot decode")

    monkeypatch.setattr(sl, "observe_frames", boom)
    result = sl.detect("broken.mp4")
    assert result["layout"] == "unknown"
    assert result["reason"].startswith("analysis_failed")
