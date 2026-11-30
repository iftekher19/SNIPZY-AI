"""Streamer layout mode: API contract and the OFF/ON routing.

Covers the promise the feature makes about itself:

  * OFF (the default, and every existing client) changes nothing: no env, no
    detection, no composition.
  * ON sets the per-job env, and the reframe applies the detection - or falls
    back to the normal pipeline when the layout could not be found.

The heavy work (frame sampling, ffmpeg) is stubbed: these tests are about
routing, not about pixels, which test_streamer_compose.py covers.
"""

import asyncio
import json
import os

import httpx
import pytest

app_module = pytest.importorskip("app")
import reframe_v2  # noqa: E402
import streamer_compose  # noqa: E402
import streamer_layout  # noqa: E402

JPEG = b"\xff\xd8\xff\xe0" + b"0" * 512

DETECTION = {
    "layout": "facecam_top_gameplay_bottom",
    "confidence": 0.93,
    "facecam": {"x": 0.0, "y": 0.0, "width": 1.0, "height": 0.32},
    "main_content": {"x": 0.0, "y": 0.32, "width": 1.0, "height": 0.68},
    "hint": "Facecam above the gameplay",
}


def _request(method, path, json_body=None, files=None, data=None):
    async def _do():
        transport = httpx.ASGITransport(app=app_module.app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://testserver") as client:
            return await client.request(method, path, json=json_body,
                                        files=files, data=data)
    return asyncio.run(_do())


@pytest.fixture()
def dirs(tmp_path, monkeypatch):
    out = tmp_path / "output"
    up = tmp_path / "uploads"
    out.mkdir()
    up.mkdir()
    monkeypatch.setattr(app_module, "OUTPUT_DIR", str(out))
    monkeypatch.setattr(app_module, "UPLOAD_DIR", str(up))
    monkeypatch.setattr(app_module, "STREAMER_SESSION_DIR", str(out / ".streamer"))
    # Nothing may spawn main.py during the test: the job only has to be
    # registered with its env.
    monkeypatch.setattr(app_module, "_enqueue_job", lambda *a, **k: None)
    return out, up


@pytest.fixture(autouse=True)
def clean_streamer_env(monkeypatch):
    for name in ("STREAMER_LAYOUT_MODE", "STREAMER_COMPOSITION", "STREAMER_CAM_RATIO",
                 "STREAMER_FACECAM", "STREAMER_CONTENT", "STREAMER_LAYOUT_FILE"):
        monkeypatch.delenv(name, raising=False)


class TestOptions:
    def test_absent_means_off(self):
        opts = app_module._parse_streamer_options(None, None, None, None, None)
        assert opts["enabled"] is False
        assert opts["composition"] == "auto"

    def test_explicit_off(self):
        assert app_module._parse_streamer_options("false", "manual", None, None, None)["enabled"] is False

    def test_on_with_defaults(self):
        opts = app_module._parse_streamer_options("1", None, None, None, None)
        assert opts["enabled"] is True and opts["composition"] == "auto"

    def test_unknown_composition_is_a_400(self):
        with pytest.raises(app_module.HTTPException) as exc:
            app_module._parse_streamer_options("1", "stacked", None, None, None)
        assert exc.value.status_code == 400

    def test_cam_ratio_bounds(self):
        with pytest.raises(app_module.HTTPException):
            app_module._parse_streamer_options("1", "auto", "0.9", None, None)
        opts = app_module._parse_streamer_options("1", "auto", "0.36", None, None)
        assert opts["cam_ratio"] == pytest.approx(0.36)

    def test_regions_are_validated(self):
        opts = app_module._parse_streamer_options(
            "1", "manual", None, json.dumps({"x": 0, "y": 0, "width": 1, "height": 0.3}),
            json.dumps({"x": 0, "y": 0.3, "width": 1, "height": 0.7}))
        assert opts["facecam"]["height"] == 0.3
        assert opts["content"]["y"] == 0.3
        with pytest.raises(app_module.HTTPException):
            app_module._parse_streamer_options("1", "manual", None, "{bad json", None)
        with pytest.raises(app_module.HTTPException):
            app_module._parse_streamer_options(
                "1", "manual", None,
                json.dumps({"x": 0, "y": 0, "width": 0.01, "height": 0.01}), None)


class TestProcessWiring:
    def _submit(self, **fields):
        data = {"acknowledged": "true", **fields}
        return _request("POST", "/api/process",
                        files={"file": ("clip.mp4", b"fake-bytes", "video/mp4")},
                        data=data)

    def test_off_sends_no_streamer_env(self, dirs):
        resp = self._submit()
        assert resp.status_code == 200, resp.text
        job = app_module.jobs[resp.json()["job_id"]]
        assert "STREAMER_LAYOUT_MODE" not in job["env"]
        assert resp.json()["streamer"] is None

    def test_on_sends_the_whole_configuration(self, dirs):
        facecam = json.dumps({"x": 0, "y": 0, "width": 1, "height": 0.3})
        resp = self._submit(streamer_layout_mode="1", streamer_composition="manual",
                            streamer_facecam=facecam)
        assert resp.status_code == 200, resp.text
        job = app_module.jobs[resp.json()["job_id"]]
        assert job["env"]["STREAMER_LAYOUT_MODE"] == "1"
        assert job["env"]["STREAMER_COMPOSITION"] == "manual"
        assert json.loads(job["env"]["STREAMER_FACECAM"])["height"] == 0.3
        assert resp.json()["streamer"]["composition"] == "manual"

    def test_a_bad_composition_never_creates_a_job(self, dirs):
        before = set(app_module.jobs)
        resp = self._submit(streamer_layout_mode="1", streamer_composition="bogus")
        assert resp.status_code == 400
        assert set(app_module.jobs) == before


class TestRenderRouting:
    def test_off_never_touches_detection(self, monkeypatch):
        def boom(*a, **k):
            raise AssertionError("detection must not run when the mode is off")

        monkeypatch.setattr(streamer_layout, "detect", boom)
        assert reframe_v2.streamer_plan_for("clip.mp4", 1920, 1080, 1080, 1920) is None

    def test_on_applies_the_saved_detection(self, monkeypatch, tmp_path):
        monkeypatch.setenv("STREAMER_LAYOUT_MODE", "1")
        path = tmp_path / "layout.json"
        streamer_layout.save(DETECTION, str(path))
        monkeypatch.setenv("STREAMER_LAYOUT_FILE", str(path))
        plan = reframe_v2.streamer_plan_for("clip.mp4", 1920, 1080, 1080, 1920)
        assert plan is not None
        assert plan["arrangement"] == "stacked"
        assert plan["bands"]["facecam_h"] + plan["bands"]["content_h"] == 1920

    def test_on_but_unknown_layout_falls_back(self, monkeypatch, tmp_path):
        monkeypatch.setenv("STREAMER_LAYOUT_MODE", "1")
        path = tmp_path / "layout.json"
        streamer_layout.save({"layout": "unknown", "confidence": 0.1,
                              "reason": "no_face"}, str(path))
        monkeypatch.setenv("STREAMER_LAYOUT_FILE", str(path))
        assert reframe_v2.streamer_plan_for("clip.mp4", 1920, 1080, 1080, 1920) is None

    def test_explicit_composition_works_from_manual_regions(self, monkeypatch):
        monkeypatch.setenv("STREAMER_LAYOUT_MODE", "1")
        monkeypatch.setenv("STREAMER_COMPOSITION", "manual")
        monkeypatch.setenv("STREAMER_FACECAM", json.dumps(
            {"x": 0, "y": 0, "width": 1, "height": 0.3}))
        monkeypatch.setenv("STREAMER_CONTENT", json.dumps(
            {"x": 0, "y": 0.3, "width": 1, "height": 0.7}))
        monkeypatch.setattr(streamer_layout, "detect",
                            lambda *a, **k: {"layout": "unknown", "confidence": 0.0})
        plan = reframe_v2.streamer_plan_for("clip.mp4", 1920, 1080, 1080, 1920)
        assert plan is not None and plan["arrangement"] == "stacked"

    def test_streamer_is_a_static_layout(self):
        # A fixed composition per scene: no camera trajectory to compute.
        assert "STREAMER" in reframe_v2._STATIC_LAYOUTS


class TestDetectEndpoint:
    def test_detect_returns_regions_and_a_preview(self, dirs, monkeypatch):
        monkeypatch.setattr(streamer_layout, "detect", lambda path, samples=None: dict(DETECTION))
        # The bytes are fake; the size comes from the container in real use.
        monkeypatch.setattr(app_module, "_media_dimensions", lambda path: (1920, 1080))
        resp = _request("POST", "/api/streamer/detect",
                        files={"file": ("clip.mp4", b"fake", "video/mp4")})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["detection"]["layout"] == "facecam_top_gameplay_bottom"
        assert body["automatic"] is True
        assert body["session_id"]
        assert body["preview_url"].startswith("/api/streamer/preview/")

    def test_detect_offers_manual_when_nothing_is_found(self, dirs, monkeypatch):
        unknown = {"layout": "unknown", "confidence": 0.0, "reason": "no_face",
                   "facecam": None, "main_content": None}
        monkeypatch.setattr(streamer_layout, "detect", lambda path, samples=None: dict(unknown))
        resp = _request("POST", "/api/streamer/detect",
                        files={"file": ("clip.mp4", b"fake", "video/mp4")})
        assert resp.status_code == 200
        body = resp.json()
        assert body["automatic"] is False
        assert body["preview_url"] is None
        assert "manual" in body["modes"]

    def test_detect_needs_a_source(self, dirs):
        assert _request("POST", "/api/streamer/detect",
                        data={"acknowledged": "true"}).status_code == 400

    def test_preview_of_an_unknown_session_is_404(self, dirs):
        assert _request("GET", "/api/streamer/preview/deadbeef").status_code == 404

    def test_preview_renders_a_jpeg(self, dirs, monkeypatch):
        monkeypatch.setattr(streamer_layout, "detect", lambda path, samples=None: dict(DETECTION))
        monkeypatch.setattr(streamer_layout, "usable_for_auto", lambda *a, **k: True)
        monkeypatch.setattr(app_module, "_media_dimensions", lambda path: (1920, 1080))
        created = _request("POST", "/api/streamer/detect",
                           files={"file": ("clip.mp4", b"fake", "video/mp4")}).json()

        def fake_still(source, plan, output_path, at_seconds=0.0):
            with open(output_path, "wb") as handle:
                handle.write(JPEG)
            return output_path

        monkeypatch.setattr(streamer_compose, "render_still", fake_still)
        resp = _request("GET", f"/api/streamer/preview/{created['session_id']}?mode=auto")
        assert resp.status_code == 200, resp.text
        assert resp.headers["content-type"] == "image/jpeg"
        assert resp.content[:2] == b"\xff\xd8"

    def test_preview_rejects_a_bad_region(self, dirs, monkeypatch):
        monkeypatch.setattr(streamer_layout, "detect", lambda path, samples=None: dict(DETECTION))
        created = _request("POST", "/api/streamer/detect",
                           files={"file": ("clip.mp4", b"fake", "video/mp4")}).json()
        resp = _request(
            "GET", f"/api/streamer/preview/{created['session_id']}?mode=manual"
                   f"&facecam=%7B%22x%22%3A0%2C%22y%22%3A0%2C%22width%22%3A0.01"
                   f"%2C%22height%22%3A0.01%7D")
        assert resp.status_code == 400

    def test_job_layout_endpoint_404_before_detection(self, dirs):
        assert _request("GET", "/api/streamer/layout/no-such-job").status_code == 404

    def test_job_layout_endpoint_serves_the_saved_file(self, dirs):
        job_id = "streamer-job"
        job_dir = os.path.join(app_module.OUTPUT_DIR, job_id)
        os.makedirs(job_dir, exist_ok=True)
        streamer_layout.save(DETECTION, os.path.join(job_dir, "streamer_layout.json"))
        resp = _request("GET", f"/api/streamer/layout/{job_id}")
        assert resp.status_code == 200
        assert resp.json()["detection"]["layout"] == "facecam_top_gameplay_bottom"
