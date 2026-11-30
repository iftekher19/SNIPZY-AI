"""Per-clip SEO/AEO/GEO metadata: the module contract.

The feature promises (a) one record per clip built from that clip's own words,
(b) edits are never silently replaced, (c) a model failure never fails a job
and still leaves usable copy, and (d) one clip's record can be regenerated
without touching the others. These tests cover exactly those promises; the
API contract is in test_clip_metadata_api.py.
"""
import json
import os
import threading
import time

import pytest

import clip_metadata as cm


TRANSCRIPT = {
    "language": "en",
    "segments": [
        {"start": 0.0, "end": 3.0, "text": "Welcome back to the stream, today we build a Discord bot."},
        {"start": 3.0, "end": 8.0, "text": "The first thing you need is the Discord developer portal."},
        {"start": 8.0, "end": 12.0, "text": "Create an application, then copy the bot token."},
        {"start": 12.0, "end": 40.0, "text": "Now we invite the bot to a test server and never share the token."},
    ],
}

CLIP = {
    "start": 3.0, "end": 12.0,
    "video_title_for_youtube_short": "Building a Discord bot in 10 minutes",
    "viral_hook_text": "Your bot is one token away",
    "why": "clear step-by-step payoff",
    "category": "explanation",
}


def _payload():
    return {
        "title_options": ["How to build a Discord bot fast", "Set up your Discord bot", "Create a Discord bot token"],
        "selected_title": "How to build a Discord bot fast",
        "youtube": {"title": "How to build a Discord bot fast",
                    "description": "Create an application and copy the bot token. Never share it.",
                    "hashtags": ["#discord", "#bots"]},
        "tiktok": {"caption": "Your bot is one token away #discord",
                   "hashtags": ["#discord", "#coding", "#techtok"]},
        "instagram": {"caption": "Build a Discord bot in 10 minutes. Save this for later.",
                      "hashtags": ["#discord", "#coding", "#developer"]},
        "primary_keywords": ["discord bot", "discord developer portal", "bot token"],
        "secondary_keywords": ["Discord application", "bot setup"],
        "aeo_summary": "This clip shows how to create a Discord application and copy its bot token.",
        "geo_context": "Online developer communities discussing Discord bots and application setup.",
        "entities": ["Discord"],
        "topics": ["programming", "chat bots"],
        "language": "en",
    }


@pytest.fixture()
def job_dir(tmp_path):
    path = tmp_path / "job"
    path.mkdir()
    return str(path)


def _fake_call(payload=None, calls=None):
    def call(prompt, **kwargs):
        if calls is not None:
            calls.append(prompt)
        return payload if payload is not None else _payload()
    return call


class TestTranscriptSlice:
    def test_only_the_clip_word_range_is_used(self):
        text = cm.clip_transcript(TRANSCRIPT, 3.0, 12.0)
        assert "developer portal" in text
        assert "Create an application" in text
        assert "Welcome back" not in text

    def test_boundary_segments_are_selected_when_they_overlap(self):
        # The segment runs 8-12 and overlaps the clip ending at 9.
        assert "Create an application" in cm.clip_transcript(TRANSCRIPT, 3.0, 9.0)

    def test_no_transcript_is_empty_not_an_error(self):
        assert cm.clip_transcript(None, 0, 10) == ""
        assert cm.clip_transcript({}, 0, 10) == ""

    def test_long_transcripts_are_bounded(self):
        huge = {"segments": [{"start": 0, "end": 60, "text": "word " * 5000}]}
        text = cm.clip_transcript(huge, 0, 60, max_chars=200)
        assert len(text) <= 201

    def test_prompt_carries_the_clip_own_words_and_platform_rules(self):
        prompt = cm.build_prompt(CLIP, "The first thing you need is the portal", "en")
        assert "The first thing you need is the portal" in prompt
        assert "TikTok" in prompt and "Instagram" in prompt and "YouTube" in prompt
        assert "transcript below" in prompt
        assert "The first thing you need is the portal" in prompt
        assert "aeo_summary" in prompt


class TestNormalize:
    def test_missing_platforms_are_filled_from_the_one_that_answered(self):
        fields = cm.normalize({"youtube": {"title": "Only a title"}})
        assert fields["platforms"]["youtube"]["title"] == "Only a title"
        assert fields["platforms"]["tiktok"]["caption"] == "Only a title"
        assert fields["platforms"]["instagram"]["caption"] == "Only a title"

    def test_hashtags_are_normalised_deduplicated_and_bounded(self):
        fields = cm.normalize({**_payload(),
                               "tiktok": {"caption": "c", "hashtags":
                                          ["discord", "#Discord", "with space", "#" + "x" * 40]}})
        tags = fields["platforms"]["tiktok"]["hashtags"]
        assert tags.count("#discord") == 1
        assert "withspace" in "".join(tags)
        assert all(len(tag) <= cm.HASHTAG_MAX_CHARS + 1 for tag in tags)

    def test_long_titles_are_clamped(self):
        fields = cm.normalize({"youtube": {"title": "t" * 400}})
        assert len(fields["platforms"]["youtube"]["title"]) == cm.TITLE_MAX

    def test_an_empty_answer_raises_so_the_caller_can_store_a_failure(self):
        with pytest.raises(ValueError):
            cm.normalize({})
        with pytest.raises(ValueError):
            cm.normalize({"youtube": {"title": "", "description": ""}})

    def test_structured_model_payload_requires_all_independent_fields(self):
        assert cm.validate_model_payload(_payload()) is not None
        with pytest.raises(ValueError, match="geo_context"):
            cm.validate_model_payload({k: v for k, v in _payload().items() if k != "geo_context"})
        with pytest.raises(ValueError, match="hashtags"):
            cm.validate_model_payload({**_payload(), "instagram": {"caption": "x", "hashtags": []}})


class TestGeneration:
    def test_default_model_is_groq_gpt_oss_20b(self, monkeypatch):
        monkeypatch.delenv("CLIP_METADATA_GROQ_MODEL", raising=False)
        assert cm._model_name() == "openai/gpt-oss-20b"

    def test_metadata_model_has_its_own_environment_override(self, monkeypatch):
        monkeypatch.setenv("CLIP_METADATA_GROQ_MODEL", "groq/custom-model")
        assert cm._model_name() == "groq/custom-model"

    def test_generates_one_record_with_all_three_platforms(self, job_dir):
        record = cm.generate_for_clip(job_dir, "job-1", 0, CLIP, TRANSCRIPT,
                                      call=_fake_call())
        assert record["metadata_status"] == "generated"
        assert record["source"] == "test"
        assert record["clip_id"] == "clip_001"
        assert set(record["platforms"]) == {"youtube", "tiktok", "instagram"}
        assert record["seo"]["primary_keywords"]
        assert record["aeo"]["summary"]
        assert record["geo"]["entities"] == ["Discord"]
        stored = json.load(open(os.path.join(job_dir, cm.FILE_NAME)))
        assert stored["clips"]["0"]["platforms"]["youtube"]["title"]

    def test_each_clip_gets_its_own_record_from_its_own_slice(self, job_dir):
        calls = []
        clips = [dict(CLIP, start=0, end=3, render_status="completed"),
                 dict(CLIP, start=3, end=12, render_status="completed")]
        cm.generate_missing(job_dir, "job-1", clips, TRANSCRIPT,
                            call=_fake_call(calls=calls), workers=1)
        assert len(calls) == 2
        assert "Welcome back" in calls[0]
        assert "developer portal" in calls[1]
        doc = cm.load(job_dir)
        assert sorted(doc["clips"]) == ["0", "1"]

    def test_parallel_clips_never_lose_a_record(self, job_dir):
        # Seen live before the document lock: two threads loaded the file,
        # each added its record and wrote the whole document, so one clip
        # vanished. Every record must survive a parallel batch.
        clips = [dict(CLIP, start=i, end=i + 5, render_status="completed")
                 for i in range(6)]
        cm.generate_missing(job_dir, "job-1", clips, TRANSCRIPT,
                            call=_fake_call(), workers=4)
        assert sorted(cm.load(job_dir)["clips"], key=int) == [str(i) for i in range(6)]

    def test_missing_provider_keys_leave_metadata_pending_without_transcript_draft(self, job_dir, monkeypatch):
        monkeypatch.delenv("GROQ_API_KEY", raising=False)
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        record = cm.generate_for_clip(job_dir, "job-1", 0, CLIP, TRANSCRIPT,
                                      )
        assert record["metadata_status"] == "pending"
        assert not record["platforms"]["youtube"]["title"]

    def test_no_request_scoped_provider_key_is_used(
            self, job_dir, monkeypatch):
        monkeypatch.setenv("GROQ_API_KEY", "")
        monkeypatch.setenv("GEMINI_API_KEY", "")
        record = cm.generate_for_clip(job_dir, "job-1", 0, CLIP, TRANSCRIPT,
                                      groq_api_key="", gemini_api_key="")
        assert record["metadata_status"] == "pending"
        assert "GROQ_API_KEY" in record["error"]

    def test_rendering_failed_clips_stay_pending(self, job_dir):
        calls = []
        clips = [dict(CLIP, render_status="failed")]
        summary = cm.generate_missing(job_dir, "job-1", clips, TRANSCRIPT,
                                      call=_fake_call(calls=calls))
        assert calls == [] and summary["generated"] == 0
        assert cm.load(job_dir)["clips"] == {}

    def test_existing_records_are_not_called_again(self, job_dir):
        calls = []
        cm.generate_missing(job_dir, "job-1", [dict(CLIP, render_status="completed")],
                            TRANSCRIPT, call=_fake_call(calls=calls))
        cm.generate_missing(job_dir, "job-1", [dict(CLIP, render_status="completed")],
                            TRANSCRIPT, call=_fake_call(calls=calls))
        assert len(calls) == 1

    def test_successful_cache_is_not_overwritten(self, job_dir):
        calls = []
        cm.generate_for_clip(job_dir, "job-1", 0, CLIP, TRANSCRIPT,
                             call=_fake_call(calls=calls))
        changed = dict(TRANSCRIPT)
        changed["segments"] = list(TRANSCRIPT["segments"])
        changed["segments"][1] = dict(changed["segments"][1], text="The portal changed")
        cm.generate_missing(job_dir, "job-1", [dict(CLIP, render_status="completed")],
                            changed, call=_fake_call(calls=calls))
        assert len(calls) == 1
        assert cm.load(job_dir)["clips"]["0"]["input_hash"]

    def test_quota_failure_is_independent_for_each_clip(self, job_dir):
        calls = []

        def quota(prompt):
            calls.append(prompt)
            raise cm.MetadataQuotaError("Groq quota exhausted")

        clips = [dict(CLIP, start=i, end=i + 5, render_status="completed")
                 for i in range(3)]
        summary = cm.generate_missing(job_dir, "job-1", clips, TRANSCRIPT, call=quota)
        records = cm.load(job_dir)["clips"]
        assert len(calls) == 3
        assert summary["pending"] == 3
        assert all(records[str(i)]["metadata_status"] == "pending" for i in range(3))

    def test_a_model_failure_stores_failed_empty_metadata_without_transcript_fallback(self, job_dir, monkeypatch):
        def broken(prompt, **kwargs):
            raise RuntimeError("503 UNAVAILABLE")

        record = cm.generate_for_clip(job_dir, "job-1", 0, CLIP, TRANSCRIPT, call=broken)
        assert record["metadata_status"] == "failed"
        assert "503" in record["error"]
        assert not record["platforms"]["youtube"]["title"]
        assert record["source"] == "groq"

    def test_quota_error_keeps_empty_metadata_pending(self, job_dir, monkeypatch):
        def quota(prompt):
            raise cm.MetadataQuotaError("quota exhausted")
        record = cm.generate_for_clip(job_dir, "job-1", 0, CLIP, TRANSCRIPT, call=quota)
        assert record["metadata_status"] == "pending"
        assert "quota" in record["error"].lower()

    def test_request_retries_transient_errors_with_backoff(self, tmp_path, monkeypatch):
        monkeypatch.setattr(cm, "_wait_for_request_slot", lambda *_: None)
        sleeps = []
        monkeypatch.setattr(cm.time, "sleep", lambda delay: sleeps.append(delay))
        class Transient(RuntimeError):
            code = 503
        calls = []
        def request():
            calls.append(1)
            if len(calls) < 3:
                raise Transient("temporarily unavailable")
            return "ok"
        assert cm._request_with_retry(request, str(tmp_path), "groq", "short prompt") == "ok"
        assert len(calls) == 3 and len(sleeps) == 2

    def test_request_stops_immediately_on_quota_error(self, tmp_path, monkeypatch):
        monkeypatch.setattr(cm, "_wait_for_request_slot", lambda *_: None)
        class Quota(RuntimeError):
            code = 429
            message = "quota limit exceeded"
        calls = []
        def request():
            calls.append(1)
            raise Quota("quota limit exceeded")
        with pytest.raises(cm.MetadataQuotaError):
            cm._request_with_retry(request, str(tmp_path), "groq", "short prompt")
        assert len(calls) == 1

    def test_model_receives_transcript_only_prompt_and_stores_success(self, job_dir):
        calls = []
        def model(prompt):
            calls.append(prompt)
            return _payload()
        record = cm.generate_for_clip(job_dir, "job-1", 0, CLIP, TRANSCRIPT, call=model)
        assert record["metadata_status"] == "generated"
        assert "Create an application" in calls[0]
        assert "frame" not in calls[0].lower()
        assert "image" not in calls[0].lower() and "audio" not in calls[0].lower()
        assert "video" not in calls[0].lower()
        assert "visual_evidence" not in record

    def test_groq_request_uses_openai_compatible_json_schema_and_text_only(self, monkeypatch):
        import urllib.request
        prompt = cm.build_prompt(CLIP, "Discord portal transcript", "en")
        captured = {}

        class Response:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self):
                return json.dumps({"choices": [{"message": {"content": json.dumps(_payload())}}]}).encode()

        def fake_urlopen(request, timeout):
            captured["request"] = request
            captured["timeout"] = timeout
            return Response()

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
        assert cm._post_groq(prompt, "secret") == _payload()
        request = captured["request"]
        body = json.loads(request.data)
        assert request.full_url == "https://api.groq.com/openai/v1/chat/completions"
        assert request.get_header("Authorization") == "Bearer secret"
        assert body["model"] == "openai/gpt-oss-20b"
        assert body["response_format"]["json_schema"]["strict"] is True
        # Reasoning tokens share this budget; low effort keeps the JSON intact.
        assert body["max_completion_tokens"] == 3000
        assert body["reasoning_effort"] == "low"
        assert body["messages"][1]["content"] == prompt
        assert all(isinstance(message["content"], str) for message in body["messages"])
        assert not any(key in json.dumps(body).lower() for key in ("image_url", "audio_url", "video_url"))
        # Cloudflare in front of Groq answers urllib's default signature with
        # 403 / "error code: 1010", so every request must name its client.
        headers = {name.lower(): value for name, value in request.headers.items()}
        assert headers["user-agent"] == cm.GROQ_USER_AGENT

    def test_non_json_gateway_error_body_is_preserved(self, monkeypatch):
        import urllib.error
        import urllib.request
        from email.message import Message
        from io import BytesIO

        def fake_urlopen(request, timeout):
            raise urllib.error.HTTPError(
                request.full_url, 403, "Forbidden", Message(),
                BytesIO(b"error code: 1010"))

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
        with pytest.raises(cm.ProviderHTTPError) as caught:
            cm._post_groq("transcript only", "secret")
        assert caught.value.status == 403
        assert "1010" in str(caught.value)
        assert "secret" not in str(caught.value)

    def test_gemini_is_used_only_as_text_fallback_after_groq_failure(self, monkeypatch, tmp_path):
        prompt = "transcript only"
        calls = []
        monkeypatch.setattr(cm, "_post_groq", lambda prompt, key: (_ for _ in ()).throw(
            RuntimeError("Groq unavailable")))
        monkeypatch.setattr(cm, "_post_gemini", lambda prompt, key: calls.append((prompt, key)) or _payload())
        monkeypatch.setattr(cm, "_request_with_retry", lambda request, *args, **kwargs: request())
        payload, provider, model = cm._generate_payload(prompt, "groq-secret", "gemini-secret", str(tmp_path))
        assert provider == "gemini"
        assert model == cm._gemini_model_name()
        assert payload["youtube"]["title"]
        assert calls == [(prompt, "gemini-secret")]

    def test_groq_success_does_not_call_gemini(self, monkeypatch, tmp_path):
        monkeypatch.setattr(cm, "_post_groq", lambda *_: _payload())
        monkeypatch.setattr(cm, "_post_gemini", lambda *_: pytest.fail("fallback should not run"))
        monkeypatch.setattr(cm, "_request_with_retry", lambda request, *args, **kwargs: request())
        _, provider, model = cm._generate_payload("transcript", "groq-secret", "gemini-secret", str(tmp_path))
        assert provider == "groq" and model == "openai/gpt-oss-20b"

    def test_fallback_quota_keeps_clip_pending_after_primary_auth_failure(self, monkeypatch, job_dir):
        monkeypatch.setattr(cm, "_post_groq", lambda *_: (_ for _ in ()).throw(
            cm.ProviderHTTPError("groq", 403, "Forbidden")))
        monkeypatch.setattr(cm, "_post_gemini", lambda *_: (_ for _ in ()).throw(
            cm.MetadataQuotaError("free-tier daily quota exceeded")))
        monkeypatch.setattr(cm, "_request_with_retry", lambda request, *args, **kwargs: request())
        record = cm.generate_for_clip(
            job_dir, "job-1", 0, CLIP, TRANSCRIPT,
            groq_api_key="groq", gemini_api_key="gemini")
        assert record["metadata_status"] == "pending"
        assert "403" in record["error"]
        assert "quota" in record["error"].lower()

    @pytest.mark.parametrize("status,retryable", [(401, False), (403, False),
                                                    (404, False), (429, True),
                                                    (503, True)])
    def test_http_status_retry_classification(self, status, retryable):
        error = cm.ProviderHTTPError("groq", status, "provider error")
        assert cm._is_retryable(error) is retryable
        assert cm._http_status(error) == status

    def test_daily_quota_retry_delay_is_parsed_without_retrying_hours(self):
        error = cm.ProviderHTTPError("gemini", 429,
                                     "quota exceeded; retry in 10h15m34s")
        assert cm._retry_after_seconds(error) == 36934

    def test_empty_transcript_does_not_call_provider(self, job_dir):
        record = cm.generate_for_clip(job_dir, "job-1", 0, CLIP, {},
                                      call=lambda prompt: pytest.fail("provider called without transcript"))
        assert record["metadata_status"] == "failed"
        assert not record["platforms"]["youtube"]["title"]

    def test_a_sentence_opener_is_not_an_entity(self):
        fields = cm.heuristic({}, "This Python script uses the pathlib module. Discord bots are next.")
        assert "This Python" not in fields["geo"]["entities"]
        assert "Python" in fields["geo"]["entities"]
        assert "Discord" in fields["geo"]["entities"]

    def test_heuristic_copy_uses_the_clip_not_the_whole_video(self):
        fields = cm.heuristic({"video_title_for_youtube_short": "Discord bot setup"},
                              "Create an application, then copy the bot token. Never share it.")
        assert fields["platforms"]["youtube"]["title"]
        assert "#discord" in fields["platforms"]["tiktok"]["hashtags"]
        assert fields["aeo"]["summary"]


class TestEditsAndDuplicates:
    def test_edits_are_stored_and_marked(self, job_dir):
        cm.generate_for_clip(job_dir, "job-1", 0, CLIP, TRANSCRIPT, call=_fake_call())
        edited = cm.apply_edits(job_dir, "job-1", 0, {
            "platforms": {"youtube": {"title": "My better title"},
                          "tiktok": {"caption": "my caption", "hashtags": "#one #two"}},
            "geo": {"entities": "Discord, Python"},
        })
        assert edited["metadata_status"] == "edited"
        assert edited["platforms"]["youtube"]["title"] == "My better title"
        assert edited["platforms"]["tiktok"]["hashtags"] == ["#one", "#two"]
        assert edited["geo"]["entities"] == ["Discord", "Python"]
        # Fields the form did not send keep their generated value.
        assert edited["platforms"]["youtube"]["description"]

    def test_edits_are_never_replaced_by_the_pipeline(self, job_dir):
        calls = []
        cm.generate_for_clip(job_dir, "job-1", 0, CLIP, TRANSCRIPT, call=_fake_call(calls=calls))
        cm.apply_edits(job_dir, "job-1", 0, {"platforms": {"youtube": {"title": "Mine"}}})
        summary = cm.generate_missing(job_dir, "job-1", [dict(CLIP, render_status="completed")],
                                      TRANSCRIPT, call=_fake_call(calls=calls))
        assert summary["skipped"] == 1 and len(calls) == 1
        assert cm.load(job_dir)["clips"]["0"]["platforms"]["youtube"]["title"] == "Mine"

    def test_regenerate_without_force_refuses_an_edited_record(self, job_dir):
        cm.apply_edits(job_dir, "job-1", 0, {"platforms": {"youtube": {"title": "Mine"}}})
        record = cm.generate_for_clip(job_dir, "job-1", 0, CLIP, TRANSCRIPT,
                                      call=_fake_call())
        assert record.get("skipped") == "edited"
        assert cm.load(job_dir)["clips"]["0"]["platforms"]["youtube"]["title"] == "Mine"

    def test_force_cannot_replace_a_manual_edit(self, job_dir):
        cm.apply_edits(job_dir, "job-1", 0, {"platforms": {"youtube": {"title": "Mine"}}})
        record = cm.generate_for_clip(job_dir, "job-1", 0, CLIP, TRANSCRIPT,
                                      call=_fake_call(), force=True)
        assert record.get("skipped") == "edited"
        assert record["metadata_status"] == "edited"
        assert record["platforms"]["youtube"]["title"] == "Mine"

    def test_a_second_call_for_the_same_clip_is_refused_not_doubled(self, job_dir):
        started, release = threading.Event(), threading.Event()

        def slow(prompt, **kwargs):
            started.set()
            release.wait(5)
            return _payload()

        result = {}
        thread = threading.Thread(target=lambda: result.update(
            cm.generate_for_clip(job_dir, "job-1", 0, CLIP, TRANSCRIPT, call=slow)))
        thread.start()
        assert started.wait(5)
        second = cm.generate_for_clip(job_dir, "job-1", 0, CLIP, TRANSCRIPT,
                                      call=_fake_call())
        release.set()
        thread.join(5)
        assert second.get("skipped") == "in_flight"
        assert result["metadata_status"] == "generated"

    def test_bad_edits_are_rejected(self, job_dir):
        with pytest.raises(ValueError):
            cm.apply_edits(job_dir, "job-1", 0, {"platforms": {"youtube": {"hashtags": 5}}})
        with pytest.raises(ValueError):
            cm.apply_edits(job_dir, "job-1", 0, {"platforms": {"youtube": {"title": 3}}})
        with pytest.raises(ValueError):
            cm.apply_edits(job_dir, "job-1", 0, {"platforms": {"youtube": {"title": ""}}})

    def test_a_failed_render_leaves_the_other_clips_alone(self, job_dir):
        cm.apply_edits(job_dir, "job-1", 0, {"platforms": {"youtube": {"title": "Mine"}}})
        cm.generate_missing(job_dir, "job-1",
                            [dict(CLIP, render_status="completed"),
                             dict(CLIP, start=8, end=12, render_status="completed")],
                            TRANSCRIPT, call=_fake_call())
        assert cm.load(job_dir)["clips"]["0"]["metadata_status"] == "edited"
        assert cm.load(job_dir)["clips"]["1"]["metadata_status"] == "generated"


class TestView:
    def test_placeholders_for_clips_without_records(self, job_dir):
        cm.generate_for_clip(job_dir, "job-1", 0, CLIP, TRANSCRIPT, call=_fake_call())
        records = cm.public_view(cm.load(job_dir), 3)
        assert len(records) == 3
        assert records[0]["metadata_status"] == "generated"
        assert records[1]["metadata_status"] == "pending"
        assert records[2]["clip_id"] == "clip_003"

    def test_an_orphaned_generating_record_reads_as_failed(self, job_dir):
        cm.save(job_dir, {"schema": cm.SCHEMA, "job_id": "job-1", "clips": {
            "0": {**cm._blank_record(0, "generating"),
                  "updated_at": "2000-01-01T00:00:00Z"}}})
        view = cm.public_view(cm.load(job_dir), 1)[0]
        assert view["metadata_status"] == "failed"
        assert "timed out" in view["error"]
        # A recent one is still honestly "in progress".
        cm.save(job_dir, {"schema": cm.SCHEMA, "job_id": "job-1", "clips": {
            "0": {**cm._blank_record(0, "generating"), "updated_at": cm._now()}}})
        assert cm.public_view(cm.load(job_dir), 1)[0]["metadata_status"] == "generating"

    def test_copy_all_is_a_pasteable_block(self, job_dir):
        record = cm.generate_for_clip(job_dir, "job-1", 0, CLIP, TRANSCRIPT,
                                      call=_fake_call())
        text = cm.copy_all(record)
        assert record["platforms"]["youtube"]["title"] in text
        assert "#discord" in text
        assert "TIKTOK" in text and "INSTAGRAM" in text

    def test_corrupt_file_is_replaced_not_fatal(self, job_dir):
        with open(os.path.join(job_dir, cm.FILE_NAME), "w") as handle:
            handle.write("{not json")
        cm.generate_for_clip(job_dir, "job-1", 0, CLIP, TRANSCRIPT, call=_fake_call())
        assert cm.load(job_dir)["clips"]["0"]["metadata_status"] == "generated"
