"""Streamer composition: crop math, filtergraphs, real ffmpeg output.

The composition is what the user approves in the preview and what the clips are
rendered with, so the geometry assertions here are about what lands on screen:
1080x1920, bands that add up, no stretching, regions inside the source.
"""

import json
import shutil
import subprocess

import pytest

import streamer_compose as sc
import streamer_layout as sl

W, H = 1920, 1080
OW, OH = 1080, 1920


def detection(layout="facecam_top_gameplay_bottom", **extra):
    base = {
        "layout": layout,
        "confidence": 0.9,
        "facecam": {"x": 0.0, "y": 0.0, "width": 1.0, "height": 0.32},
        "main_content": {"x": 0.0, "y": 0.32, "width": 1.0, "height": 0.68},
    }
    base.update(extra)
    return base


class TestPlan:
    def test_stacked_bands_fill_the_frame(self):
        plan = sc.plan(detection(), W, H, OW, OH)
        assert plan["arrangement"] == "stacked"
        assert plan["cam_first"] is True
        bands = plan["bands"]
        assert bands["facecam_h"] + bands["content_h"] == OH
        assert bands["facecam_h"] % 2 == 0 and bands["content_h"] % 2 == 0
        # 32% camera band from the detection, inside the allowed range.
        assert bands["facecam_h"] == pytest.approx(614, abs=4)

    def test_facecam_below_source_is_still_normalized_cam_first(self):
        det = detection("facecam_bottom_gameplay_top",
                        facecam={"x": 0.0, "y": 0.7, "width": 1.0, "height": 0.3},
                        main_content={"x": 0.0, "y": 0.0, "width": 1.0, "height": 0.7})
        plan = sc.plan(det, W, H, OW, OH)
        assert plan["cam_first"] is True
        graph = sc.filtergraph(plan)
        assert "[cam][game]vstack" in graph

    def test_explicit_mode_beats_the_detection(self):
        det = detection("facecam_bottom_gameplay_top")
        plan = sc.plan(det, W, H, OW, OH, mode="facecam_above")
        assert plan["cam_first"] is True

    def test_camera_ratio_is_clamped(self):
        plan = sc.plan(detection(), W, H, OW, OH, cam_ratio=0.95)
        assert plan["bands"]["facecam_h"] <= OH * sc.MAX_CAM_RATIO + 2
        plan = sc.plan(detection(), W, H, OW, OH, cam_ratio=0.01)
        assert plan["bands"]["facecam_h"] >= OH * sc.MIN_CAM_RATIO - 2

    def test_crops_stay_inside_the_source(self):
        plan = sc.plan(detection(), W, H, OW, OH)
        cam = plan["crops"]["facecam"]
        main = plan["crops"]["content"]
        assert cam["x"] + cam["w"] <= W and cam["y"] + cam["h"] <= H
        assert main["x"] + main["w"] <= W and main["y"] + main["h"] <= H
        assert cam["w"] % 2 == 0 and cam["h"] % 2 == 0

    def test_odd_source_dimensions_are_handled(self):
        plan = sc.plan(detection(), 1919, 1079, OW, OH)
        for crop in plan["crops"].values():
            assert crop["w"] % 2 == 0 and crop["h"] % 2 == 0
            assert crop["w"] <= 1918 and crop["h"] <= 1078

    def test_overlay_source_becomes_stacked_and_game_crop_excludes_camera(self):
        det = detection("facecam_overlay",
                        facecam={"x": 0.0, "y": 0.70, "width": 0.28, "height": 0.28},
                        main_content={"x": 0.0, "y": 0.0, "width": 1.0, "height": 1.0})
        plan = sc.plan(det, W, H, OW, OH)
        assert plan["arrangement"] == "stacked"
        assert plan["cam_first"] is True
        # This source cam is at lower left. The game crop must not include it.
        assert plan["content"]["x"] >= det["facecam"]["width"]
        assert plan["content"]["y"] == 0.0

    def test_unknown_layout_refuses_auto(self):
        with pytest.raises(sc.DetectionUnusable):
            sc.plan({"layout": "unknown", "confidence": 0.1}, W, H, OW, OH)

    def test_manual_regions_work_without_a_detection(self):
        plan = sc.plan({}, W, H, OW, OH, mode="manual",
                       facecam={"x": 0, "y": 0, "width": 1, "height": 0.3},
                       content={"x": 0, "y": 0.3, "width": 1, "height": 0.7})
        assert plan["arrangement"] == "stacked"
        assert plan["crops"]["facecam"]["h"] == pytest.approx(324, abs=4)

    def test_uncertain_proposal_cannot_drive_render_until_regions_are_confirmed(self):
        det = detection("facecam_overlay", requires_manual_review=True)
        with pytest.raises(sc.DetectionUnusable, match="needs review"):
            sc.plan(det, W, H, OW, OH, mode="auto")
        plan = sc.plan(
            det, W, H, OW, OH, mode="manual",
            facecam={"x": 0.02, "y": 0.03, "width": 0.25, "height": 0.24},
            content={"x": 0.28, "y": 0, "width": 0.72, "height": 1},
        )
        assert plan["facecam"]["width"] == pytest.approx(0.25)

    def test_missing_regions_raise(self):
        with pytest.raises(sc.DetectionUnusable):
            sc.plan({"layout": "unknown"}, W, H, OW, OH, mode="manual")


class TestFiltergraph:
    def test_stacked_graph_covers_without_stretching(self):
        graph = sc.filtergraph(sc.plan(detection(), W, H, OW, OH))
        assert "force_original_aspect_ratio=increase" in graph
        assert "scale=1080:614" in graph
        assert "vstack=inputs=2" in graph
        assert "setsar=1" in graph

    def test_overlay_source_graph_stacks_independent_panels(self):
        det = detection("facecam_overlay",
                        facecam={"x": 0.0, "y": 0.70, "width": 0.28, "height": 0.28},
                        main_content={"x": 0.0, "y": 0.0, "width": 1.0, "height": 1.0})
        graph = sc.filtergraph(sc.plan(det, W, H, OW, OH))
        assert "overlay=" not in graph
        assert "vstack=inputs=2" in graph
        assert graph.count("split=2") == 1

    def test_graph_has_no_stretch_scale(self):
        # scale=w:h with no force_original_aspect_ratio is the distortion bug
        # this feature would otherwise ship (a 16:9 cam into a 2:1 band).
        graph = sc.filtergraph(sc.plan(detection(), W, H, OW, OH))
        for chunk in graph.split(";"):
            if chunk.startswith("[ca]") or chunk.startswith("[ga]"):
                assert "force_original_aspect_ratio=increase" in chunk


class TestJobConfig:
    def test_off_by_default(self, monkeypatch):
        for name in ("STREAMER_LAYOUT_MODE", "STREAMER_COMPOSITION", "STREAMER_CAM_RATIO",
                     "STREAMER_FACECAM", "STREAMER_CONTENT", "STREAMER_LAYOUT_FILE"):
            monkeypatch.delenv(name, raising=False)
        config = sc.job_config()
        assert config["enabled"] is False
        assert config["composition"] == "auto"

    def test_reads_the_job_environment(self, monkeypatch):
        monkeypatch.setenv("STREAMER_LAYOUT_MODE", "1")
        monkeypatch.setenv("STREAMER_COMPOSITION", "side_by_side")
        monkeypatch.setenv("STREAMER_CAM_RATIO", "0.4")
        monkeypatch.setenv("STREAMER_FACECAM", json.dumps(
            {"x": 0, "y": 0, "width": 1, "height": 0.4}))
        monkeypatch.setenv("STREAMER_LAYOUT_FILE", "/tmp/layout.json")
        config = sc.job_config()
        assert config["enabled"] is True
        assert config["composition"] == "side_by_side"
        assert config["cam_ratio"] == pytest.approx(0.4)
        assert config["facecam"]["height"] == 0.4
        assert config["layout_file"] == "/tmp/layout.json"

    def test_junk_values_fall_back_to_safe_defaults(self, monkeypatch):
        monkeypatch.setenv("STREAMER_LAYOUT_MODE", "1")
        monkeypatch.setenv("STREAMER_COMPOSITION", "nonsense")
        monkeypatch.setenv("STREAMER_CAM_RATIO", "wide")
        monkeypatch.setenv("STREAMER_FACECAM", "{not json")
        config = sc.job_config()
        assert config["composition"] == "auto"
        assert config["cam_ratio"] is None
        assert config["facecam"] is None


FFMPEG = shutil.which("ffmpeg")


@pytest.mark.skipif(not FFMPEG, reason="ffmpeg is not installed")
class TestFfmpegComposition:
    def _source(self, path, with_audio=True):
        cmd = ["ffmpeg", "-y", "-loglevel", "error",
               "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=1"]
        if with_audio:
            cmd += ["-f", "lavfi", "-i", "sine=frequency=440:duration=1"]
        cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]
        if with_audio:
            cmd += ["-c:a", "aac", "-shortest"]
        cmd += [str(path)]
        subprocess.run(cmd, check=True)
        return str(path)

    def _probe(self, path):
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)],
            check=True, capture_output=True).stdout
        return json.loads(out)["streams"]

    def test_composes_1080x1920_h264_with_audio(self, tmp_path):
        source = self._source(tmp_path / "src.mp4")
        plan = sc.plan(detection(), 640, 360, 1080, 1920)
        out = tmp_path / "out.mp4"
        sc.compose_clip(source, str(out), plan, start=0, duration=1)
        streams = self._probe(out)
        video = next(s for s in streams if s["codec_type"] == "video")
        assert (video["width"], video["height"]) == (1080, 1920)
        assert video["codec_name"] == "h264"
        assert any(s["codec_type"] == "audio" for s in streams)

    def test_composes_without_an_audio_track(self, tmp_path):
        source = self._source(tmp_path / "silent.mp4", with_audio=False)
        plan = sc.plan(detection(), 640, 360, 1080, 1920)
        out = tmp_path / "out.mp4"
        sc.compose_clip(source, str(out), plan, start=0, duration=1)
        streams = self._probe(out)
        assert not any(s["codec_type"] == "audio" for s in streams)
        video = next(s for s in streams if s["codec_type"] == "video")
        assert (video["width"], video["height"]) == (1080, 1920)

    def test_overlay_composition_renders(self, tmp_path):
        source = self._source(tmp_path / "src.mp4")
        det = detection("facecam_overlay",
                        facecam={"x": 0.02, "y": 0.7, "width": 0.25, "height": 0.22},
                        main_content={"x": 0.0, "y": 0.0, "width": 1.0, "height": 1.0})
        sc.compose_clip(source, str(tmp_path / "out.mp4"),
                        sc.plan(det, 640, 360, 1080, 1920), start=0, duration=1)
        video = next(s for s in self._probe(tmp_path / "out.mp4")
                     if s["codec_type"] == "video")
        assert (video["width"], video["height"]) == (1080, 1920)

    def test_overlay_fixture_visually_separates_facecam_and_gameplay(self, tmp_path):
        # Representative source fixture: green gameplay with a red webcam
        # composited in the lower-left. The webcam pixels are already lost;
        # the output top must be red and the independent game panel green.
        source = tmp_path / "overlay_fixture.mp4"
        subprocess.run([
            "ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
            "color=c=green:s=640x360:r=30:d=1", "-vf",
            "drawbox=x=0:y=252:w=180:h=108:color=red:t=fill",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(source),
        ], check=True)
        det = detection("facecam_overlay",
                        facecam={"x": 0.0, "y": 0.70, "width": 0.28, "height": 0.28},
                        main_content={"x": 0.0, "y": 0.0, "width": 1.0, "height": 1.0})
        plan = sc.plan(det, 640, 360, OW, OH)
        output = tmp_path / "stacked.mp4"
        sc.compose_clip(str(source), str(output), plan, start=0, duration=1)
        frame = tmp_path / "rendered.png"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", "0.2",
                        "-i", str(output), "-frames:v", "1", str(frame)], check=True)
        import cv2
        image = cv2.imread(str(frame))
        assert image.shape[:2] == (1920, 1080)
        top = image[300, 540]
        bottom = image[1200, 540]
        assert top[2] > top[1] * 1.8  # red camera panel
        assert bottom[1] > bottom[2] * 1.8  # unobstructed green gameplay

    def test_still_preview_is_a_jpeg(self, tmp_path):
        source = self._source(tmp_path / "src.mp4")
        out = tmp_path / "preview.jpg"
        sc.render_still(source, sc.plan(detection(), 640, 360, 1080, 1920), str(out), 0.2)
        data = out.read_bytes()
        assert data[:2] == b"\xff\xd8" and len(data) > 1000


def test_layout_sidecar_round_trip(tmp_path):
    path = tmp_path / "layout.json"
    sl.save(detection(), str(path))
    assert sl.load(str(path))["layout"] == "facecam_top_gameplay_bottom"
    assert sl.load(str(tmp_path / "missing.json")) is None
    path.write_text("not json")
    assert sl.load(str(path)) is None
