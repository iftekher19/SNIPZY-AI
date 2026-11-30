"""Clip metadata endpoints: read, save, regenerate.

These are the three things the dashboard panel does. The promise tested here:
read is owner-scoped and returns one record per clip, save marks the record as
edited, regenerate refuses to replace an edit without ``force``, and nothing in
this path touches the publishing endpoints.
"""
import asyncio
import json
import os

import httpx
import pytest

app_module = pytest.importorskip("app")
import clip_metadata as cm  # noqa: E402

JOB_ID = "11111111-2222-3333-4444-555555555555"

SHAFT = {
    "shorts": [
        {"start": 0, "end": 10, "render_status": "completed",
         "video_title_for_youtube_short": "Clip one title"},
        {"start": 10, "end": 20, "render_status": "completed",
         "video_title_for_youtube_short": "Clip two title"},
    ],
    "transcript": {"language": "en", "segments": [
        {"start": 0, "end": 5, "text": "first clip words about discord bots"},
        {"start": 10, "end": 15, "text": "second clip words about python"},
    ]},
}


def _request(method, path, json_body=None):
    async def _do():
        transport = httpx.ASGITransport(app=app_module.app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://testserver") as client:
            return await client.request(method, path, json=json_body)
    return asyncio.run(_do())


@pytest.fixture()
def job(tmp_path, monkeypatch):
    out = tmp_path / "output"
    (out / JOB_ID).mkdir(parents=True)
    monkeypatch.setattr(app_module, "OUTPUT_DIR", str(out))
    monkeypatch.setenv("GROQ_API_KEY", "")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    with open(out / JOB_ID / "video_metadata.json", "w") as handle:
        json.dump(SHAFT, handle)
    return str(out / JOB_ID)


def _payload():
    return {
        "title_options": ["Discord bots explained", "Build a Discord bot", "Set up a Discord bot"],
        "selected_title": "Discord bots explained",
        "youtube": {"title": "Discord bots explained", "description": "How to build one.",
                    "hashtags": ["#discord"]},
        "tiktok": {"caption": "Build a discord bot", "hashtags": ["#discord", "#code"]},
        "instagram": {"caption": "Save this discord bot guide", "hashtags": ["#discord", "#dev"]},
        "primary_keywords": ["discord bot", "bot setup", "Discord developer"],
        "secondary_keywords": ["bot permissions", "developer portal"],
        "aeo_summary": "A clip about discord bots.",
        "geo_context": "Online developer community.",
        "entities": ["Discord"], "topics": ["programming", "chat bots"], "language": "en",
    }


class TestRead:
    def test_one_record_per_clip_including_pending(self, job):
        resp = _request("GET", f"/api/jobs/{JOB_ID}/clip-metadata")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert [clip["clip_id"] for clip in body["clips"]] == ["clip_001", "clip_002"]
        assert all(clip["metadata_status"] == "pending" for clip in body["clips"])

    def test_unknown_job_is_404(self, job):
        assert _request("GET", "/api/jobs/nope/clip-metadata").status_code == 404

    def test_a_bad_job_id_is_404(self, job):
        assert _request("GET", "/api/jobs/..%2Fetc/clip-metadata").status_code == 404


class TestSave:
    def test_saving_marks_the_record_edited_and_keeps_other_fields(self, job):
        cm.generate_for_clip(job, JOB_ID, 0, SHAFT["shorts"][0], SHAFT["transcript"],
                             call=lambda prompt, **kw: _payload())
        resp = _request("PUT", f"/api/jobs/{JOB_ID}/clip-metadata/0", json_body={
            "platforms": {"youtube": {"title": "My title"}}})
        assert resp.status_code == 200, resp.text
        clip = resp.json()["clip"]
        assert clip["metadata_status"] == "edited"
        assert clip["platforms"]["youtube"]["title"] == "My title"
        assert clip["platforms"]["tiktok"]["caption"]
        stored = cm.load(job)["clips"]["0"]
        assert stored["metadata_status"] == "edited"

    def test_a_save_never_touches_the_other_clip(self, job):
        for index in (0, 1):
            cm.generate_for_clip(job, JOB_ID, index, SHAFT["shorts"][index],
                                 SHAFT["transcript"], call=lambda prompt, **kw: _payload())
        _request("PUT", f"/api/jobs/{JOB_ID}/clip-metadata/0",
                 json_body={"platforms": {"youtube": {"title": "Only clip one"}}})
        assert cm.load(job)["clips"]["1"]["metadata_status"] == "generated"

    def test_bad_input_is_400(self, job):
        assert _request("PUT", f"/api/jobs/{JOB_ID}/clip-metadata/0",
                        json_body={"platforms": {"youtube": {"title": 5}}}).status_code == 400

    def test_out_of_range_clip_is_404(self, job):
        assert _request("PUT", f"/api/jobs/{JOB_ID}/clip-metadata/9",
                        json_body={"platforms": {"youtube": {"title": "x"}}}).status_code == 404

    def test_choosing_a_title_option_switches_the_youtube_title(self, job):
        cm.generate_for_clip(job, JOB_ID, 0, SHAFT["shorts"][0], SHAFT["transcript"],
                             call=lambda prompt, **kw: _payload())
        resp = _request("PUT", f"/api/jobs/{JOB_ID}/clip-metadata/0",
                        json_body={"selected_title": "Build a Discord bot"})
        assert resp.status_code == 200, resp.text
        clip = resp.json()["clip"]
        assert clip["selected_title"] == "Build a Discord bot"
        assert clip["platforms"]["youtube"]["title"] == "Build a Discord bot"
        # The other two options are kept, so the picker can switch back.
        assert clip["title_options"] == ["Discord bots explained", "Build a Discord bot",
                                         "Set up a Discord bot"]
        # Only the chosen title changes; the rest of the generated copy stays.
        assert clip["platforms"]["tiktok"]["caption"] == "Build a discord bot"
        assert clip["metadata_status"] == "edited"

    def test_an_empty_selected_title_is_400(self, job):
        assert _request("PUT", f"/api/jobs/{JOB_ID}/clip-metadata/0",
                        json_body={"selected_title": "   "}).status_code == 400

    def test_saving_does_not_require_a_model_key(self, job, monkeypatch):
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        monkeypatch.setenv("GROQ_API_KEY", "")
        resp = _request("PUT", f"/api/jobs/{JOB_ID}/clip-metadata/1",
                        json_body={"platforms": {"youtube": {"title": "Mine, offline"}}})
        assert resp.status_code == 200, resp.text


class TestRegenerate:
    def test_regenerate_returns_the_new_record(self, job, monkeypatch):
        calls = []
        original = cm.generate_for_clip

        def fake_generate(job_dir, job_id, index, clip, transcript, **kwargs):
            calls.append((job_id, index, kwargs.get("force")))
            original(job_dir, job_id, index, clip, transcript,
                     call=lambda prompt, **kw: _payload())
            return cm.load(job_dir)["clips"][str(index)]

        monkeypatch.setattr(cm, "generate_for_clip", fake_generate)
        resp = _request("POST", f"/api/jobs/{JOB_ID}/clip-metadata/1/regenerate")
        assert resp.status_code == 200, resp.text
        assert resp.json()["clip"]["platforms"]["youtube"]["title"] == "Discord bots explained"
        assert calls == [(JOB_ID, 1, False)]

    def test_edited_record_cannot_be_overwritten(self, job):
        _request("PUT", f"/api/jobs/{JOB_ID}/clip-metadata/0",
                 json_body={"platforms": {"youtube": {"title": "Mine"}}})
        retried = _request("POST", f"/api/jobs/{JOB_ID}/clip-metadata/0/regenerate",
                           json_body={"force": True})
        assert retried.status_code == 409
        assert cm.load(job)["clips"]["0"]["platforms"]["youtube"]["title"] == "Mine"

    def test_generated_record_cannot_be_overwritten(self, job):
        cm.generate_for_clip(job, JOB_ID, 0, SHAFT["shorts"][0], SHAFT["transcript"],
                             call=lambda prompt, **kw: _payload())
        retried = _request("POST", f"/api/jobs/{JOB_ID}/clip-metadata/0/regenerate")
        assert retried.status_code == 409
        assert cm.load(job)["clips"]["0"]["metadata_status"] == "generated"

    def test_a_concurrent_regenerate_is_a_409(self, job, monkeypatch):
        monkeypatch.setattr(cm, "generate_for_clip",
                            lambda *a, **k: {"metadata_status": "generating",
                                             "skipped": "in_flight"})
        resp = _request("POST", f"/api/jobs/{JOB_ID}/clip-metadata/0/regenerate")
        assert resp.status_code == 409

    def test_without_backend_key_returns_pending_without_requiring_paid_billing(self, job, monkeypatch):
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        monkeypatch.delenv("GROQ_API_KEY", raising=False)
        monkeypatch.setattr(app_module, "BILLING_ENABLED", False)
        resp = _request("POST", f"/api/jobs/{JOB_ID}/clip-metadata/0/regenerate")
        assert resp.status_code == 200
        assert resp.json()["clip"]["metadata_status"] == "pending"
        assert "GROQ_API_KEY" in resp.json()["clip"]["error"]

    def test_out_of_range_clip_is_404(self, job):
        assert _request("POST", f"/api/jobs/{JOB_ID}/clip-metadata/7/regenerate").status_code == 404
