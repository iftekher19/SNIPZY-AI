"""A close-up must not be cropped into.

The 9:16 window on a 16:9 source is 1080 * 9/16 = 607px of 1920px, so a face
already ~610px wide cannot fit: cropping it produced a giant, cut-off head with
the rest of the picture thrown away, reported as "it zoom too much" on a selfie
vlog (28-nov-2026, every TRACK scene carried a 609-835px face).
"""
import numpy as np
import pytest

main = pytest.importorskip("main")


class _Frame:
    def __init__(self, index):
        self.index = index

    def get_frames(self):
        return self.index


class _Capture:
    """The bits of cv2.VideoCapture analyze_scenes_strategy touches."""

    def __init__(self, *args, **kwargs):
        pass

    def isOpened(self):
        return True

    def get(self, prop):
        return 30.0

    def release(self):
        pass


def _strategy_for(monkeypatch, face_box):
    """Classify one 150-frame scene containing the given face box."""
    frame = np.full((1080, 1920, 3), 120, dtype=np.uint8)
    monkeypatch.setattr(main.cv2, "VideoCapture", _Capture)
    monkeypatch.setattr(main.frame_sampler, "read_at_path",
                        lambda *args, **kwargs: iter([frame] * 5))
    monkeypatch.setattr(main, "detect_face_candidates",
                        lambda image: [{"box": list(face_box), "score": 1}])
    return main.analyze_scenes_strategy("ignored.mp4", [(_Frame(0), _Frame(150))])


def test_a_close_up_keeps_its_whole_shot(monkeypatch):
    # 800px face: wider than the 607px window, so no crop can hold it. It gets
    # its own layout, not GENERAL: a close-up needs a taller picture band.
    assert _strategy_for(monkeypatch, (500, 150, 800, 800)) == ["CLOSE_UP"]


def test_a_talking_head_still_tracks(monkeypatch):
    # 300px face (16% of the width): a normal podcast framing, where the crop
    # is exactly what makes the subject fill a phone screen.
    assert _strategy_for(monkeypatch, (800, 300, 300, 300)) == ["TRACK"]


def test_the_median_ignores_one_oversized_detection(monkeypatch):
    frame = np.full((1080, 1920, 3), 120, dtype=np.uint8)
    boxes = [(800, 300, 300, 300)] * 4 + [(100, 100, 900, 900)]
    monkeypatch.setattr(main.cv2, "VideoCapture", _Capture)
    monkeypatch.setattr(main.frame_sampler, "read_at_path",
                        lambda *args, **kwargs: iter([frame] * 5))
    feed = iter(boxes)
    monkeypatch.setattr(main, "detect_face_candidates",
                        lambda image: [{"box": list(next(feed)), "score": 1}])
    strategies = main.analyze_scenes_strategy("ignored.mp4",
                                              [(_Frame(0), _Frame(150))])
    assert strategies == ["TRACK"]


class TestCloseUpHelper:
    def test_no_faces_is_not_a_close_up(self):
        assert main.close_up_face([]) is False

    def test_the_threshold_is_one_ninth_sixteenth_of_the_width(self):
        assert main.close_up_face([0.31]) is False
        assert main.close_up_face([0.33]) is True

    def test_zero_turns_the_rule_off(self, monkeypatch):
        monkeypatch.setattr(main, "CLOSE_UP_FACE_FRACTION", 0.0)
        assert main.close_up_face([0.9]) is False
