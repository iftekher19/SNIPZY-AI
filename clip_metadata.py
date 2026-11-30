"""Per-clip SEO, AEO and GEO copy: one record per generated short.

The selection pass already writes a title and two captions per clip. That copy
describes the moment the model *chose*, not the clip the user actually got: a
clip re-rendered in pro mode, recut, or trimmed by the renderer announces a
different hook, and every clip shares the source's keyword space. This module
takes the clip's own slice of the transcript plus what the pipeline already
knows about it (hook, why, category, language) and writes its own package:

    title/description/hashtags for YouTube Shorts,
    caption/hashtags for TikTok and Instagram,
    primary keywords, an AEO summary, and GEO entities/topics.

Nothing here publishes. It writes ``clip_copy.json`` next to the clips and
the dashboard shows it for review; the user copies what they want and posts it
themselves. No endpoint in the app connects this file to ``/api/social/post``.

Cost: one text-only call per clip, and only for clips the pipeline actually
rendered. A generated record is reused while its transcript-and-prompt hash
matches. Groq is primary; Gemini Flash is an optional text-only fallback. A
user-edited record is never overwritten unless the caller explicitly asks for
``force=True``.

Failure policy: a model error stores a ``failed`` or retryable ``pending``
record without fabricated transcript-only copy. Video generation is never
affected; the CLI entry point is wrapped by the caller.
"""
from __future__ import annotations

import json
import logging
import os
import re
import random
import sqlite3
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional

from jsonfile import write_json_atomic

# Deliberately NOT ``*_metadata.json``: that suffix is the job's own
# ``<video_title>_metadata.json`` and is globbed all over app.py (job
# recovery, /api/hook, result rebuild). A second file matching it would be
# read as the clip list or make an unfinished job look recovered.
FILE_NAME = "clip_copy.json"
SCHEMA = 1
PLATFORMS = ("youtube", "tiktok", "instagram")
# pending    - no copy yet (a clip whose render failed, or not attempted)
# generating - a call is in flight in this process
# generated  - written by the model
# heuristic  - legacy status from versions that created local transcript drafts
# failed     - provider call failed; no generic transcript fallback is attached
# edited     - the user changed it; never overwritten without force
STATUSES = ("pending", "processing", "generated", "failed", "edited")

# A record left "generating" by a killed process is treated as failed after
# this long when read, so the dashboard never spins forever on a dead job.
GENERATING_STALE_SECONDS = 600

# The model sees this much of the clip's speech: a short clip is a few hundred
# characters, a long one is trimmed rather than billed whole.
MAX_TRANSCRIPT_CHARS = 2500
DEFAULT_GROQ_RPM = 6
DEFAULT_GROQ_RPD = 900
DEFAULT_GROQ_TPM = 7000
DEFAULT_GEMINI_RPM = 2
DEFAULT_GEMINI_RPD = 18
# gpt-oss-20b is a reasoning model on Groq and its reasoning tokens are drawn
# from this same completion budget. A 1200-token cap truncated the JSON
# mid-object (observed: 1109 reasoning tokens before the answer started) and
# Groq answered HTTP 400 "Failed to validate JSON". 3000 leaves room for the
# reasoning plus the full record.
MAX_OUTPUT_TOKENS = 3000
MAX_MODEL_ATTEMPTS = 4
# Groq sits behind Cloudflare, which rejects urllib's default
# "Python-urllib/3.x" signature with HTTP 403 and body "error code: 1010"
# before the Authorization header is ever evaluated. A named client is
# required; the API key is not the problem when that code appears.
GROQ_USER_AGENT = "SNIPZY-clip-metadata/1.0"
# Unconstrained gpt-oss reasoning ate the whole completion budget on real
# clip prompts (4137 reasoning tokens, truncated JSON). "low" produced the
# same schema-valid record with 6 reasoning tokens. Set the env var to an
# empty string when pointing CLIP_METADATA_GROQ_MODEL at a non-reasoning model.
DEFAULT_GROQ_REASONING_EFFORT = "low"

TITLE_MAX = 100          # YouTube's hard limit
YOUTUBE_DESC_MAX = 5000
TIKTOK_CAPTION_MAX = 2200
INSTAGRAM_CAPTION_MAX = 2200
HASHTAG_MAX_CHARS = 24
HASHTAG_LIMITS = {"youtube": (1, 5), "tiktok": (2, 8), "instagram": (2, 10)}

_GUARD = threading.Lock()
_LOCKS: Dict[str, threading.Lock] = {}
_INFLIGHT: set = set()
# The document is one file shared by every clip of the job. Two generation
# threads that load it, add their own record and write it back lose one of the
# two records (seen live: only clip 2 survived), so every read-modify-write
# takes this lock; writes are a few milliseconds and a job has few clips.
_DOC_LOCK = threading.RLock()
_LOG = logging.getLogger("snipzy.clip_metadata")

_STOPWORDS = {
    "the", "and", "that", "this", "with", "from", "have", "will", "your", "you",
    "for", "are", "was", "were", "but", "not", "what", "when", "how", "why",
    "they", "them", "then", "than", "there", "here", "just", "like", "into",
    "about", "because", "would", "could", "should", "really", "very", "more",
    "some", "thing", "things", "make", "made", "going", "gonna", "want", "know",
    "think", "actually", "basically", "right", "okay", "yeah", "guy", "guys",
    # Generic actions that appear in nearly every transcript: as hashtags they
    # say nothing about the clip ("#create #copy" was the first offline draft).
    "create", "copy", "first", "need", "next", "also", "even", "still", "every",
    "never", "share", "watch", "look", "take", "give", "show", "tell", "talk",
    "start", "using", "used", "says", "said", "mean", "gets", "got", "get",
    "today", "tomorrow", "yesterday", "welcome", "back", "build", "building",
    "video", "everyone", "something", "anything", "let", "lets",
}


# --------------------------------------------------------------------------- #
# Records
# --------------------------------------------------------------------------- #
def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def clip_id(index) -> str:
    return f"clip_{int(index) + 1:03d}"


def _doc_path(job_dir) -> str:
    return os.path.join(str(job_dir), FILE_NAME)


def load(job_dir) -> dict:
    """The job's metadata document; a fresh one when absent or unreadable."""
    try:
        with open(_doc_path(job_dir), encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, dict) and data.get("schema") == SCHEMA:
            clips = data.get("clips")
            data["clips"] = clips if isinstance(clips, dict) else {}
            return data
    except (OSError, ValueError):
        pass
    return {"schema": SCHEMA, "job_id": None, "clips": {}}


def save(job_dir, doc: dict) -> dict:
    doc = dict(doc)
    doc["schema"] = SCHEMA
    doc.setdefault("clips", {})
    doc["updated_at"] = _now()
    write_json_atomic(_doc_path(job_dir), doc, ensure_ascii=False, indent=2)
    return doc


def _record(doc, index) -> Optional[dict]:
    record = (doc.get("clips") or {}).get(str(int(index)))
    return record if isinstance(record, dict) else None


def _stale_view(record: dict) -> dict:
    """A generating record from a died process reads as failed, not forever."""
    if record.get("metadata_status") not in ("processing", "generating"):
        return record
    try:
        started = datetime.fromisoformat(str(record.get("updated_at") or "").replace("Z", "+00:00"))
        age = (datetime.now(timezone.utc) - started).total_seconds()
    except (TypeError, ValueError):
        return record
    if age < GENERATING_STALE_SECONDS:
        return record
    view = dict(record)
    view.update(metadata_status="failed",
                error=record.get("error") or "metadata generation timed out")
    return view


def public_view(doc: dict, clip_count: int) -> List[dict]:
    """One record per clip, placeholders included, for the dashboard."""
    out = []
    for index in range(max(0, int(clip_count))):
        record = _record(doc, index)
        if record is None:
            out.append(_blank_record(index, status="pending"))
        else:
            out.append(_stale_view(record))
    return out


def _blank_record(index: int, status: str = "pending") -> dict:
    return {
        "clip_id": clip_id(index), "index": int(index),
        "metadata_status": status, "source": None, "error": None,
        "language": "", "title_options": [], "selected_title": "",
        "platforms": {}, "seo": {"primary_keywords": [], "secondary_keywords": []},
        "aeo": {"summary": ""}, "geo": {"entities": [], "topics": []},
        "created_at": None, "updated_at": None, "edited_at": None,
    }


# --------------------------------------------------------------------------- #
# Transcript slicing and the prompt
# --------------------------------------------------------------------------- #
def clip_transcript(transcript, start, end, *, max_chars: int = MAX_TRANSCRIPT_CHARS) -> str:
    """The words spoken inside ``[start, end)``, joined into one paragraph."""
    if not isinstance(transcript, dict):
        return ""
    try:
        start, end = float(start), float(end)
    except (TypeError, ValueError):
        start, end = 0.0, float("inf")
    if end <= start:
        end = start + 1.0
    parts = []
    for segment in transcript.get("segments") or []:
        if not isinstance(segment, dict):
            continue
        try:
            seg_start = float(segment.get("start"))
            seg_end = float(segment.get("end"))
        except (TypeError, ValueError):
            continue
        # Include every segment overlapping the clip, including partial
        # boundary segments, while preserving Faster-Whisper's original order.
        if seg_end > start and seg_start < end:
            text = str(segment.get("text") or "").strip()
            if text:
                parts.append(text)
    joined = re.sub(r"\s+", " ", " ".join(parts)).strip()
    if len(joined) > max_chars:
        joined = joined[:max_chars].rsplit(" ", 1)[0] + "…"
    return joined


def _clip_language(transcript, clip) -> str:
    for value in ((transcript or {}).get("language") if isinstance(transcript, dict) else None,
                  (clip or {}).get("language")):
        if isinstance(value, str) and value.strip() and value.strip().lower() not in ("none", "pending"):
            return value.strip()
    return ""


def build_prompt(clip: dict, transcript_text: str, language: str = "") -> str:
    transcript_text = str(transcript_text or "").strip()
    if not transcript_text:
        raise ValueError("clip transcript is empty; text-only metadata cannot be generated")
    return f"""Create publishing metadata for ONE short-form piece using only the transcript below.
The transcript is the only clip-specific content supplied to you. Do not infer
visual details, actions, locations, people, brands, outcomes, or facts absent
from the transcript. If a detail is not spoken, omit it or say it is unspecified.

TRANSCRIPT (this clip only):
<transcript>
{transcript_text}
</transcript>

Write in the transcript's language. Never translate. Do not describe anything
that cannot be established from the spoken words. Do not fill gaps with generic labels or claims.

RULES
- YouTube: title at most 90 characters; description 2 to 4 short sentences,
  at most 700 characters; 3 to 5 relevant hashtags.
- TikTok: caption at most 150 characters, conversational; 4 to 6 hashtags.
- Instagram Reels: caption 1 to 3 sentences, at most 400 characters; 5 to 8 hashtags.
- Adapt wording and tone for each platform; do not copy one caption everywhere.
- Hashtags start with '#', contain no spaces, are relevant and not duplicated.
- primary_keywords: 3 to 6 specific search terms supported by the transcript.
- aeo_summary: one or two complete sentences explaining the clip.
- entities: people, brands, products, tools or places explicitly named in the transcript;
  use an empty list when none are named.
- topics: 2 to 5 specific subject labels supported by the transcript.
- geo_context: only name a place or community if the transcript explicitly supports it;
  otherwise say location is unspecified.
- language: ISO code for the language used.
- Return exactly three distinct title_options and select the strongest as selected_title.
- Return 3-6 primary_keywords and at least 2 secondary_keywords.
- No ALL CAPS, no em dashes, no clickbait the transcript does not support.
- No ALL CAPS, no em dashes, no clickbait the clip does not pay off.
- YouTube: title at most 90 characters, front-loading the main subject and the
  payoff (search results cut long titles); description 2 to 4 short sentences,
  at most 700 characters, first sentence must work alone as the search snippet;
  3 to 5 hashtags.
- TikTok: caption at most 150 characters, conversational, one line that earns
  the watch and invites a comment; 4 to 6 hashtags.
- Instagram Reels: caption 1 to 3 sentences, at most 400 characters, with a
  save or share prompt; 5 to 8 hashtags.
- The three platforms must not receive the same wording: adapt tone and length
  per platform instead of copying one string into all three.
- Hashtags start with '#', contain no spaces, lowercase unless a proper noun,
  at most {HASHTAG_MAX_CHARS} characters each, no duplicates across the whole
  response, and fit the clip (no generic floods like #fyp #viral #foryou alone).
- primary_keywords: 3 to 6 terms a viewer would actually type into search.
- aeo_summary: one or two complete sentences that answer "what is this clip
  about" and can be quoted by an assistant without extra context.
- entities: people, brands, products, tools or places explicitly named above
  (empty list when none).
- topics: 2 to 5 broad subject labels.
- geo_context: one short context string connecting only supported places,
  communities, products, or subject areas. Say the location is unspecified
  rather than guessing when no place is visible or spoken.
- language: the ISO code you wrote in.

Return JSON only, exactly this shape:
{{
  "title_options": ["...", "...", "..."],
  "selected_title": "...",
  "youtube": {{"title": "...", "description": "...", "hashtags": ["#..."]}},
  "tiktok": {{"caption": "...", "hashtags": ["#..."]}},
  "instagram": {{"caption": "...", "hashtags": ["#..."]}},
  "primary_keywords": ["..."],
  "secondary_keywords": ["..."],
  "aeo_summary": "...",
  "geo_context": "...",
  "entities": ["..."],
  "topics": ["..."],
  "language": "en"
}}"""


# --------------------------------------------------------------------------- #
# Model call
# --------------------------------------------------------------------------- #
def _model_name() -> str:
    return os.environ.get("CLIP_METADATA_GROQ_MODEL") or "openai/gpt-oss-20b"


def _reasoning_effort() -> str:
    raw = os.environ.get("CLIP_METADATA_GROQ_REASONING_EFFORT")
    if raw is None:
        return DEFAULT_GROQ_REASONING_EFFORT
    return raw.strip().lower()


def _max_output_tokens() -> int:
    try:
        value = int(os.environ.get("CLIP_METADATA_MAX_OUTPUT_TOKENS",
                                   str(MAX_OUTPUT_TOKENS)))
    except (TypeError, ValueError):
        value = MAX_OUTPUT_TOKENS
    return max(MAX_OUTPUT_TOKENS // 2, min(8000, value))


def _groq_key(api_key: Optional[str] = None) -> Optional[str]:
    if api_key is not None:
        return str(api_key).strip() or None
    return (os.environ.get("GROQ_API_KEY") or "").strip() or None


def _gemini_key(api_key: Optional[str] = None) -> Optional[str]:
    if api_key is not None:
        return str(api_key).strip() or None
    return (os.environ.get("GEMINI_API_KEY") or "").strip() or None


def _gemini_model_name() -> str:
    return os.environ.get("CLIP_METADATA_GEMINI_MODEL") or "gemini-3.8-flash"


def _payload_model():
    """The pydantic shape, built lazily so importing this module stays cheap."""
    from pydantic import BaseModel
    from typing import List as _List

    class YouTubeCopy(BaseModel):
        title: str
        description: str
        hashtags: _List[str]

    class CaptionCopy(BaseModel):
        caption: str
        hashtags: _List[str]

    class ClipCopy(BaseModel):
        title_options: _List[str]
        selected_title: str
        youtube: YouTubeCopy
        tiktok: CaptionCopy
        instagram: CaptionCopy
        primary_keywords: _List[str]
        secondary_keywords: _List[str]
        aeo_summary: str
        geo_context: str
        entities: _List[str]
        topics: _List[str]
        language: str

    return ClipCopy


def validate_model_payload(payload: dict) -> dict:
    """Reject incomplete provider responses rather than fabricate copy."""
    if not isinstance(payload, dict):
        raise ValueError("provider response must be a JSON object")
    required_text = (
        ("youtube", "title"), ("youtube", "description"),
        ("tiktok", "caption"), ("instagram", "caption"),
    )
    for block_name, field in required_text:
        value = (payload.get(block_name) or {}).get(field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"provider response is missing {block_name}.{field}")
    for key, minimum in (("title_options", 3), ("primary_keywords", 3),
                         ("secondary_keywords", 2), ("topics", 2)):
        values = payload.get(key)
        if not isinstance(values, list) or len([x for x in values if str(x).strip()]) < minimum:
            raise ValueError(f"provider response needs at least {minimum} {key}")
    if len([x for x in payload["title_options"] if str(x).strip()]) != 3:
        raise ValueError("provider response must have exactly three title_options")
    if not isinstance(payload.get("selected_title"), str) or not payload["selected_title"].strip():
        raise ValueError("provider response is missing selected_title")
    if payload["selected_title"].strip() not in [str(x).strip() for x in payload["title_options"]]:
        raise ValueError("selected_title must be one of title_options")
    if not isinstance(payload.get("aeo_summary"), str) or not payload["aeo_summary"].strip():
        raise ValueError("provider response is missing aeo_summary")
    if not isinstance(payload.get("geo_context"), str) or not payload["geo_context"].strip():
        raise ValueError("provider response is missing geo_context")
    for platform in ("youtube", "tiktok", "instagram"):
        tags = (payload.get(platform) or {}).get("hashtags")
        minimum = HASHTAG_LIMITS[platform][0]
        if not isinstance(tags, list) or len([x for x in tags if str(x).strip()]) < minimum:
            raise ValueError(f"provider response needs {minimum} {platform} hashtags")
    return payload


def _json_schema() -> dict:
    """Groq strict structured-output schema; every property is required."""
    string_array = {"type": "array", "items": {"type": "string"}}
    object_schema = lambda properties: {
        "type": "object", "properties": properties,
        "required": list(properties), "additionalProperties": False,
    }
    return object_schema({
        "title_options": string_array,
        "selected_title": {"type": "string"},
        "youtube": object_schema({"title": {"type": "string"},
                                   "description": {"type": "string"},
                                   "hashtags": string_array}),
        "tiktok": object_schema({"caption": {"type": "string"},
                                  "hashtags": string_array}),
        "instagram": object_schema({"caption": {"type": "string"},
                                     "hashtags": string_array}),
        "primary_keywords": string_array,
        "secondary_keywords": string_array,
        "aeo_summary": {"type": "string"},
        "geo_context": {"type": "string"},
        "entities": string_array,
        "topics": string_array,
        "language": {"type": "string"},
    })


class ProviderHTTPError(RuntimeError):
    def __init__(self, provider: str, status: int, message: str, retry_after=None,
                 response_body: str = ""):
        detail = message or response_body or f"{provider} HTTP {status}"
        super().__init__(f"{provider} HTTP {status}: {detail}")
        self.provider = provider
        self.status = int(status)
        self.code = int(status)
        self.retry_after = retry_after
        self.response_body = response_body


def _post_groq(prompt: str, api_key: str) -> dict:
    """Call Groq's OpenAI-compatible chat completions endpoint with text only."""
    from urllib.error import HTTPError, URLError
    from urllib.request import Request, urlopen

    body = {
        "model": _model_name(),
        "messages": [
            {"role": "system", "content": "Follow the user's transcript-only metadata instructions. Return the required structured result."},
            {"role": "user", "content": prompt},
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "clip_metadata", "strict": True,
                             "schema": _json_schema()},
        },
        "max_completion_tokens": _max_output_tokens(),
        "temperature": 0.2,
    }
    reasoning_effort = _reasoning_effort()
    if reasoning_effort:
        body["reasoning_effort"] = reasoning_effort
    request = Request(
        "https://api.groq.com/openai/v1/chat/completions",
        data=json.dumps(body).encode("utf-8"), method="POST",
        headers={"Authorization": f"Bearer {api_key}",
                 "Content-Type": "application/json",
                 "Accept": "application/json",
                 "User-Agent": GROQ_USER_AGENT},
    )
    try:
        with urlopen(request, timeout=60) as response:
            data = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        # Keep the body even when it is not JSON: Cloudflare (and Groq's own
        # gateway) answer with plain text or HTML, and discarding it is what
        # reduced real 403s to a useless "groq HTTP 403" with no cause.
        try:
            response_body = error.read().decode("utf-8", errors="replace")
        except Exception:
            response_body = ""
        message = ""
        try:
            details = json.loads(response_body)
            error_detail = details.get("error") or {}
            message = str(error_detail.get("message") or "")
            failed_generation = str(error_detail.get("failed_generation") or "").strip()
            if failed_generation:
                message = f"{message} (failed_generation starts: {failed_generation[:160]})"
        except Exception:
            message = response_body.strip()[:300]
        raise ProviderHTTPError("groq", error.code, message,
                                error.headers.get("Retry-After"),
                                response_body=response_body[:4000]) from error
    except (URLError, TimeoutError) as error:
        raise RuntimeError(f"Groq network error: {type(error).__name__}") from error
    try:
        content = data["choices"][0]["message"]["content"]
        if not isinstance(content, str):
            raise ValueError("Groq returned non-text structured content")
        try:
            return json.loads(content)
        except json.JSONDecodeError as error:
            raise ValueError(f"Groq returned malformed JSON: {content[:2000]}") from error
    except (KeyError, IndexError, TypeError) as error:
        raise ValueError(f"Groq response lacked structured content: {type(error).__name__}") from error


def _post_gemini(prompt: str, api_key: str) -> dict:
    """Optional Gemini Flash text-only fallback using its JSON response schema."""
    import gemini_worker
    from google.genai import types as genai_types

    config = genai_types.GenerateContentConfig(
        response_mime_type="application/json", response_schema=_payload_model(),
        temperature=0.2, max_output_tokens=MAX_OUTPUT_TOKENS,
    )
    client = gemini_worker.new_client(api_key)
    response = client.models.generate_content(
        model=_gemini_model_name(), contents=prompt, config=config)
    gemini_worker.raise_if_blocked(response)
    parsed = getattr(response, "parsed", None)
    if parsed is not None:
        return parsed.model_dump() if hasattr(parsed, "model_dump") else dict(parsed)
    text = gemini_worker._get_response_text(response)
    try:
        return gemini_worker._parse_json_response_text(text)
    except Exception as error:
        finishes = []
        for candidate in getattr(response, "candidates", []) or []:
            reason = getattr(candidate, "finish_reason", None)
            finishes.append(getattr(reason, "name", None) or str(reason or "unknown"))
        raise ValueError(
            f"Gemini returned malformed JSON (finish_reason={','.join(finishes) or 'unknown'}): "
            f"{str(text)[:2000]}") from error


class MetadataQuotaError(RuntimeError):
    """A provider limit is exhausted; try fallback or leave this clip retryable."""


class MetadataUnavailable(RuntimeError):
    """Neither configured metadata provider has a backend API key."""


class MetadataProvidersError(RuntimeError):
    """All providers failed; retain provider/model/status-specific causes."""

    def __init__(self, errors):
        self.provider_errors = list(errors)
        self.metadata_retry_count = sum(
            int(getattr(error, "metadata_retry_count", 0) or 0)
            for _provider, _model, error in self.provider_errors)
        statuses = [_http_status(error)
                    for _provider, _model, error in self.provider_errors]
        self.status = next((status for status in statuses if status is not None), None)
        self.has_quota_error = any(
            isinstance(error, MetadataQuotaError) or _is_quota_error(error)
            for _provider, _model, error in self.provider_errors)
        summary = "; ".join(
            f"{provider}/{model}: {type(error).__name__}"
            f" status={getattr(error, 'status', getattr(error, 'code', 'n/a'))}: {error}"
            for provider, model, error in self.provider_errors)
        super().__init__(summary or "No metadata provider could generate a response")


def _generate_payload(prompt: str, groq_api_key: Optional[str],
                      gemini_api_key: Optional[str], rate_dir: str,
                      clip_label: str = "unknown"):
    """Try Groq first; use Gemini Flash only when configured as fallback."""
    errors = []
    providers = []
    if groq_api_key:
        providers.append(("groq", groq_api_key, _model_name(), _post_groq))
    if gemini_api_key:
        providers.append(("gemini", gemini_api_key, _gemini_model_name(), _post_gemini))
    if not providers:
        raise MetadataUnavailable("GROQ_API_KEY is not configured; Gemini fallback is also unavailable")

    for provider, key, model, post in providers:
        try:
            response = _request_with_retry(
                lambda post=post, key=key: post(prompt, key), rate_dir,
                provider, prompt, clip_label=clip_label, model=model, api_key=key)
            return validate_model_payload(response), provider, model
        except Exception as error:
            errors.append((provider, model, error))
    if errors and all(isinstance(error, MetadataQuotaError) or _is_quota_error(error)
                      for _provider, _model, error in errors):
        quota_error = MetadataQuotaError("Groq and Gemini rate or quota limits are exhausted")
        quota_error.metadata_retry_count = sum(
            int(getattr(error, "metadata_retry_count", 0) or 0)
            for _provider, _model, error in errors)
        raise quota_error
    raise MetadataProvidersError(errors)


def _metadata_rpm(provider: str = "groq") -> float:
    env_name = "CLIP_METADATA_GROQ_RPM" if provider == "groq" else "CLIP_METADATA_GEMINI_RPM"
    default = DEFAULT_GROQ_RPM if provider == "groq" else DEFAULT_GEMINI_RPM
    try:
        value = float(os.environ.get(env_name, os.environ.get(
            "CLIP_METADATA_RPM", str(default))))
        return max(0.1, min(30.0, value))
    except (TypeError, ValueError):
        return float(default)


def _metadata_tpm(provider: str) -> int:
    env_name = "CLIP_METADATA_GROQ_TPM" if provider == "groq" else "CLIP_METADATA_GEMINI_TPM"
    default = DEFAULT_GROQ_TPM
    try:
        return max(1000, min(100000, int(os.environ.get(env_name, str(default)))))
    except (TypeError, ValueError):
        return default


def _metadata_rpd(provider: str) -> Optional[int]:
    if provider != "groq":
        raw = os.environ.get("CLIP_METADATA_GEMINI_RPD", str(DEFAULT_GEMINI_RPD))
    else:
        raw = os.environ.get("CLIP_METADATA_GROQ_RPD", str(DEFAULT_GROQ_RPD))
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return DEFAULT_GROQ_RPD if provider == "groq" else None


def _wait_for_request_slot(rate_dir: str, provider: str = "groq",
                           estimated_tokens: int = 0) -> None:
    """Share request, daily, and token budgets across local workers/jobs."""
    rate_dir = os.path.abspath(rate_dir)
    os.makedirs(rate_dir, exist_ok=True)
    db_path = os.path.join(rate_dir, ".clip_metadata_rate.sqlite3")
    interval = 60.0 / _metadata_rpm(provider)
    token_cap = _metadata_tpm(provider)
    estimated_tokens = max(1, int(estimated_tokens))
    if estimated_tokens > token_cap:
        raise MetadataQuotaError(f"{provider} request exceeds its configured TPM budget")
    daily_cap = _metadata_rpd(provider)
    with sqlite3.connect(db_path, timeout=30) as db:
        db.execute("CREATE TABLE IF NOT EXISTS provider_limiter (provider TEXT PRIMARY KEY, next_at REAL NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS provider_requests (provider TEXT NOT NULL, at REAL NOT NULL, tokens INTEGER NOT NULL)")
        db.execute("BEGIN IMMEDIATE")
        now = time.time()
        db.execute("DELETE FROM provider_requests WHERE at < ?", (now - 86400,))
        if daily_cap is not None:
            count = db.execute("SELECT COUNT(*) FROM provider_requests WHERE provider=? AND at>=?",
                               (provider, now - 86400)).fetchone()[0]
            if count >= daily_cap:
                raise MetadataQuotaError(f"{provider} daily request budget reached")
        row = db.execute("SELECT next_at FROM provider_limiter WHERE provider=?",
                         (provider,)).fetchone()
        slot = max(now, float(row[0]) if row else now)
        # Reserve a slot whose rolling 60-second token window stays inside
        # the configured TPM ceiling. Prompt text is estimated at 4 chars/token
        # and the completion cap is included by the caller.
        while True:
            window = db.execute(
                "SELECT at,tokens FROM provider_requests WHERE provider=? AND at>? AND at<=?",
                (provider, slot - 60, slot)).fetchall()
            if sum(int(item[1]) for item in window) + estimated_tokens <= token_cap:
                break
            slot = max(slot + 0.1, min(float(item[0]) for item in window) + 60.0)
        db.execute("INSERT INTO provider_limiter(provider,next_at) VALUES(?,?) "
                   "ON CONFLICT(provider) DO UPDATE SET next_at=excluded.next_at",
                   (provider, slot + interval))
        db.execute("INSERT INTO provider_requests(provider,at,tokens) VALUES(?,?,?)",
                   (provider, slot, estimated_tokens))
        db.commit()
    delay = slot - time.time()
    if delay > 0:
        time.sleep(delay)


def _error_text(error: Exception) -> str:
    return " ".join(str(getattr(error, name, "") or "")
                    for name in ("code", "status", "message")) + " " + str(error)


def _http_status(error: Exception):
    for attr in ("status_code", "http_status", "status", "code"):
        value = getattr(error, attr, None)
        try:
            value = int(value)
            if 100 <= value <= 599:
                return value
        except (TypeError, ValueError):
            pass
    match = re.search(r"\b(401|403|404|408|429|500|502|503|504)\b", _error_text(error))
    return int(match.group(1)) if match else None


def _retry_after_seconds(error: Exception):
    value = getattr(error, "retry_after", None)
    try:
        if value is not None:
            return max(0.0, float(value))
    except (TypeError, ValueError):
        pass
    text = _error_text(error).lower()
    seconds = 0.0
    for number, unit in re.findall(r"(\d+(?:\.\d+)?)\s*(h|m|s)", text):
        seconds += float(number) * {"h": 3600, "m": 60, "s": 1}[unit]
    return seconds or None


def _is_quota_error(error: Exception) -> bool:
    if _http_status(error) == 429:
        return True
    text = _error_text(error).lower()
    return ("resource_exhausted" in text
            or ("429" in text and any(word in text for word in
                                       ("quota", "limit", "exhaust", "rate_limit"))))


def _is_retryable(error: Exception) -> bool:
    text = _error_text(error).lower()
    if _http_status(error) in (408, 429, 500, 502, 503, 504):
        return True
    return any(token in text for token in ("timeout", "temporarily unavailable", "connection reset"))


def _request_with_retry(request: Callable[[], object], rate_dir: str,
                        provider: str, prompt: str, *, clip_label="unknown",
                        model="unknown", api_key=None):
    """Retry transient provider errors with exponential backoff and rate headers."""
    estimated_tokens = (len(prompt) + 3) // 4 + _max_output_tokens()
    for attempt in range(MAX_MODEL_ATTEMPTS):
        _wait_for_request_slot(rate_dir, provider, estimated_tokens)
        started = time.monotonic()
        try:
            result = request()
            _LOG.info(
                "metadata_provider_success provider=%s model=%s clip_id=%s duration_seconds=%.3f "
                "http_status=200 retry_count=%d",
                provider, model, clip_label, time.monotonic() - started, attempt + 1)
            return result
        except Exception as error:
            duration = time.monotonic() - started
            retry = _is_retryable(error)
            quota = _is_quota_error(error)
            status = _http_status(error)
            retry_after_seconds = _retry_after_seconds(error)
            response = getattr(error, "response_body", "") or str(error)
            safe_error = _safe_error(error, api_key)
            safe_response = response
            if api_key:
                safe_response = safe_response.replace(api_key, "[redacted]")
            safe_response = re.sub(r"(?i)(key|token|authorization)\s*[:=]\s*\S+",
                                   r"\1=[redacted]", safe_response)
            _LOG.error(
                "metadata_provider_attempt provider=%s model=%s clip_id=%s duration_seconds=%.3f "
                "http_status=%s exception_type=%s retry_count=%d retrying=%s provider_response=%s\n%s",
                provider, model, clip_label, duration,
                status if status is not None else "n/a", type(error).__name__, attempt + 1,
                ((retry_after_seconds is not None and 0 < retry_after_seconds <= 30)
                 if quota else retry) and attempt + 1 < MAX_MODEL_ATTEMPTS,
                safe_response[:2000],
                re.sub(r"(?i)(key|token|authorization)\s*[:=]\s*\S+",
                       r"\1=[redacted]", traceback.format_exc().replace(api_key or "\0", "[redacted]")))
            try:
                error.metadata_retry_count = attempt + 1
            except Exception:
                pass
            if quota:
                retry_after = retry_after_seconds
                # Retry short, explicit server cooldowns; long/day quota hits
                # go directly to the fallback provider.
                if retry_after is not None and 0 < retry_after <= 30 and attempt + 1 < MAX_MODEL_ATTEMPTS:
                    time.sleep(retry_after)
                    continue
                quota_error = MetadataQuotaError(
                    f"{provider} rate or quota limit reached; trying fallback")
                quota_error.metadata_retry_count = attempt + 1
                raise quota_error from error
            if attempt + 1 >= MAX_MODEL_ATTEMPTS or not retry:
                raise
            retry_after = retry_after_seconds or 0.0
            time.sleep(max(retry_after, min(30.0, 2.0 ** attempt))
                       + random.uniform(0.0, 0.25))
    raise RuntimeError(f"{provider} request retry loop ended unexpectedly")


# --------------------------------------------------------------------------- #
# Normalisation
# --------------------------------------------------------------------------- #
def _text(value, limit: int) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    text = text.replace("—", ",").replace("–", ",")
    text = re.sub(r"\s*,\s*", ", ", text)
    return text[:limit].strip()


def _hashtags(values, platform: str, fallback: List[str], *,
              drop_generic: bool = True) -> List[str]:
    """Clean, dedupe and bound a platform's tags; never empty when possible.

    ``drop_generic`` filters words that carry no topic ("#create"); it is off
    for a user's own edit, where the tags are kept as typed (still cleaned).
    """
    low, high = HASHTAG_LIMITS.get(platform, (1, 8))
    seen, tags = set(), []
    for value in list(values or []) + list(fallback or []):
        tag = str(value or "").strip()
        tag = re.sub(r"\s+", "", tag.split("#")[-1] if "#" in tag else tag)
        tag = re.sub(r"[^0-9A-Za-z_]", "", tag)
        if not tag or len(tag) > HASHTAG_MAX_CHARS:
            continue
        key = tag.lower()
        if (drop_generic and key in _STOPWORDS) or key in seen:
            continue
        seen.add(key)
        tags.append("#" + tag)
        if len(tags) >= high:
            break
    return tags[:high] if len(tags) >= low else tags


def _keyword_list(values, limit: int) -> List[str]:
    seen, out = set(), []
    for value in values or []:
        word = re.sub(r"\s+", " ", str(value or "")).strip().strip("#").strip()
        if not word or len(word) > 48:
            continue
        if word.lower() in seen:
            continue
        seen.add(word.lower())
        out.append(word)
        if len(out) >= limit:
            break
    return out


def normalize(payload: dict, *, keywords_fallback: Optional[List[str]] = None,
              language: str = "") -> dict:
    """Validate and clean a model response into the stored field shape.

    Raises ``ValueError`` when the response carries no usable copy at all, so
    the caller stores an honest ``failed`` record instead of empty strings.
    """
    if not isinstance(payload, dict):
        raise ValueError("model did not answer with a JSON object")
    fallback_keywords = _keyword_list(keywords_fallback or [], 6)
    fallback_tags = fallback_keywords + ["shorts"]

    def block(name: str) -> dict:
        raw = payload.get(name)
        return raw if isinstance(raw, dict) else {}

    youtube = block("youtube")
    tiktok = block("tiktok")
    instagram = block("instagram")
    title_options = [_text(value, TITLE_MAX) for value in payload.get("title_options", [])]
    selected_title = _text(payload.get("selected_title") or youtube.get("title"), TITLE_MAX)
    yt_title = _text(selected_title or youtube.get("title") or payload.get("title"), TITLE_MAX)
    tt_caption = _text(tiktok.get("caption") or tiktok.get("description"), TIKTOK_CAPTION_MAX)
    ig_caption = _text(instagram.get("caption") or instagram.get("description"),
                       INSTAGRAM_CAPTION_MAX)
    if not (yt_title or tt_caption or ig_caption):
        raise ValueError("model returned no title or caption")
    # A missing platform still gets copy: reuse the closest one rather than
    # showing three empty tabs for a response that only answered one.
    tt_caption = tt_caption or ig_caption or yt_title
    ig_caption = ig_caption or tt_caption or yt_title
    yt_title = yt_title or tt_caption[:TITLE_MAX]
    yt_desc = _text(youtube.get("description") or payload.get("description"),
                    YOUTUBE_DESC_MAX) or tt_caption

    return {
        "title_options": title_options,
        "selected_title": yt_title,
        "platforms": {
            "youtube": {
                "title": yt_title,
                "description": yt_desc,
                "hashtags": _hashtags(youtube.get("hashtags"), "youtube", fallback_tags),
            },
            "tiktok": {
                "caption": tt_caption,
                "hashtags": _hashtags(tiktok.get("hashtags"), "tiktok", fallback_tags),
            },
            "instagram": {
                "caption": ig_caption,
                "hashtags": _hashtags(instagram.get("hashtags"), "instagram", fallback_tags),
            },
        },
        "seo": {"primary_keywords": _keyword_list(
            payload.get("primary_keywords") or payload.get("keywords") or fallback_keywords, 6),
                "secondary_keywords": _keyword_list(payload.get("secondary_keywords"), 10)},
        "aeo": {"summary": _text(payload.get("aeo_summary") or payload.get("summary"), 600)},
        "geo": {
            "context": _text(payload.get("geo_context") or (
                payload.get("geo", {}).get("context")
                if isinstance(payload.get("geo"), dict) else ""), 600),
            "entities": _keyword_list(payload.get("entities"), 8),
            "topics": _keyword_list(payload.get("topics"), 5),
        },
        "language": _text(payload.get("language") or language, 16),
    }


def _sentence(text: str, limit: int = 180) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    stop = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    return (cut[:stop + 1] if stop > 40 else cut.rstrip() + "…").strip()


def _words(text: str) -> List[str]:
    return [w for w in re.findall(r"[A-Za-zÀ-ÿ][A-Za-zÀ-ÿ0-9'-]{2,}", text or "")]


_DETERMINERS = {"this", "that", "these", "those", "the", "a", "an", "it", "its",
                "my", "our", "your", "their", "his", "her", "we", "i", "you",
                "today", "tomorrow", "now", "then", "here", "there"}


def _keywords_from_text(text: str, limit: int = 6) -> List[str]:
    counts: Dict[str, int] = {}
    order: List[str] = []
    for word in _words(text):
        key = word.lower().strip("'-")
        if len(key) < 4 or key in _STOPWORDS or key.isdigit():
            continue
        if key not in counts:
            counts[key] = 0
            order.append(key)
        counts[key] += 1
    ranked = sorted(order, key=lambda w: (-counts[w], order.index(w)))
    return ranked[:limit]


def _entities_from_text(text: str, limit: int = 6) -> List[str]:
    """Capitalised multi-word names, minus sentence openers and plain English."""
    found, seen = [], set()
    for match in re.findall(r"\b([A-Z][A-Za-z0-9]{1,}(?:\s+[A-Z][A-Za-z0-9]{1,}){0,2})", text or ""):
        name = re.sub(r"\s+", " ", match).strip()
        # A sentence opener is capitalised too; "This Python" is not an entity.
        words = name.split()
        while len(words) > 1 and words[0].lower() in _DETERMINERS:
            words.pop(0)
        name = " ".join(words)
        if len(name) < 3 or name.lower() in _STOPWORDS:
            continue
        if name.lower() in seen:
            continue
        seen.add(name.lower())
        found.append(name)
        if len(found) >= limit:
            break
    return found


def heuristic(clip: dict, transcript_text: str, language: str = "") -> dict:
    """Copy assembled without a model, so a clip is never left blank.

    Deliberately plain: it repeats what the clip says rather than inventing a
    hook. It is what the dashboard shows when no provider is configured or the
    call failed, next to a notice saying so.
    """
    clip = clip or {}
    title_seed = _text(clip.get("video_title_for_youtube_short") or clip.get("title")
                       or clip.get("viral_hook_text"), TITLE_MAX)
    # The title names the subject; the transcript supplies the specifics. Lead
    # with the title's words or a clip about "Discord bots" gets #create.
    keywords = _keyword_list(_keywords_from_text(title_seed) + _keywords_from_text(transcript_text), 8)
    entities = _entities_from_text(transcript_text)
    topics = _keyword_list(keywords[:3], 3)
    summary = _sentence(transcript_text) or title_seed
    first = _sentence(transcript_text, 240) or title_seed
    hashtags = keywords[:5] + ["shorts"]
    youtube_title = title_seed or (first[:70] if first else "New clip")
    return normalize({
        "youtube": {"title": youtube_title,
                    "description": " ".join(x for x in (title_seed, first) if x)[:700],
                    "hashtags": hashtags},
        "tiktok": {"caption": (title_seed or first)[:150], "hashtags": (keywords[:4] + ["shorts", "clips"])},
        "instagram": {"caption": (first or title_seed)[:400], "hashtags": hashtags},
        "primary_keywords": keywords,
        "aeo_summary": summary,
        "entities": entities,
        "topics": topics,
        "language": language,
    }, keywords_fallback=keywords, language=language)


# --------------------------------------------------------------------------- #
# Generation
# --------------------------------------------------------------------------- #
def _lock_for(key: str) -> threading.Lock:
    with _GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = _LOCKS[key] = threading.Lock()
        return lock


def _store(job_dir, doc, index, fields, *, status, source, error=None,
           model=None, input_hash=None) -> dict:
    with _DOC_LOCK:
        # Re-read under the lock: another clip's thread may have saved while
        # this one was talking to the model.
        doc = load(job_dir)
        previous = _record(doc, index) or _blank_record(index)
        now = _now()
        record = {**previous, **fields,
                  "clip_id": clip_id(index), "index": int(index),
                  "metadata_status": status, "source": source, "error": error,
                  "model": model, "updated_at": now,
                  "created_at": previous.get("created_at") or now}
        record.pop("skipped", None)
        # New transcript-only records never retain old multimodal evidence.
        record.pop("visual_evidence", None)
        if input_hash:
            record["input_hash"] = input_hash
        doc.setdefault("clips", {})[str(int(index))] = record
        save(job_dir, doc)
        return record


def _save_progress(job_dir, doc, index, clip, model=None) -> dict:
    with _DOC_LOCK:
        doc = load(job_dir)
        record = dict(_record(doc, index) or _blank_record(index))
        record.update(metadata_status="processing", error=None,
                      model=model or _model_name(), updated_at=_now(),
                      clip={"start": clip.get("start"), "end": clip.get("end"),
                            "duration": _duration(clip)})
        doc.setdefault("clips", {})[str(int(index))] = record
        save(job_dir, doc)
        return record


def _duration(clip) -> float:
    try:
        return round(float(clip.get("end")) - float(clip.get("start")), 3)
    except (TypeError, ValueError):
        return 0.0


def _empty_fields() -> dict:
    return {"platforms": {"youtube": {"title": "", "description": "", "hashtags": []},
                           "tiktok": {"caption": "", "hashtags": []},
                           "instagram": {"caption": "", "hashtags": []}},
            "title_options": [], "selected_title": "",
            "seo": {"primary_keywords": [], "secondary_keywords": []}, "aeo": {"summary": ""},
            "geo": {"context": "", "entities": [], "topics": []}}


def _clip_fingerprint(prompt: str, groq_enabled: bool = True,
                      gemini_enabled: bool = True) -> str:
    """Cache key for the exact text sent to the model and provider settings."""
    import hashlib
    material = "\\0".join((prompt, _model_name(), _gemini_model_name(),
                             str(bool(groq_enabled)), str(bool(gemini_enabled))))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _safe_error(error: Exception, *api_keys: Optional[str]) -> str:
    message = f"{type(error).__name__}: {error}"
    for api_key in api_keys:
        if api_key:
            message = message.replace(api_key, "[redacted]")
    return re.sub(r"(?i)(key|token|authorization)\s*[:=]\s*\S+",
                  r"\1=[redacted]", message)[:2000]


def generate_for_clip(job_dir, job_id: Optional[str], index: int, clip: dict,
                      transcript=None, *, groq_api_key: Optional[str] = None,
                      gemini_api_key: Optional[str] = None,
                      force: bool = False, call: Optional[Callable[[str], dict]] = None,
                      ) -> dict:
    """Write one clip's transcript-only metadata; failures never fail video."""
    index = int(index)
    key = f"{os.path.abspath(str(job_dir))}|{index}"
    with _GUARD:
        if key in _INFLIGHT:
            doc = load(job_dir)
            record = _record(doc, index) or _blank_record(index, "processing")
            return {**record, "skipped": "in_flight"}
    with _lock_for(key):
        with _GUARD:
            if key in _INFLIGHT:
                doc = load(job_dir)
                record = _record(doc, index) or _blank_record(index, "processing")
                return {**record, "skipped": "in_flight"}
            doc = load(job_dir)
            existing = _record(doc, index)
            existing_status = _stale_view(existing).get("metadata_status") if existing else "pending"
            if existing_status == "edited":
                return {**existing, "skipped": "edited"}
            if existing and existing_status not in ("pending", "failed"):
                return {**existing, "skipped": existing_status}
            _INFLIGHT.add(key)
        provider = "groq"
        model = _model_name()
        input_hash = None
        started = time.monotonic()
        try:
            doc["job_id"] = str(job_id) if job_id is not None else doc.get("job_id")
            _save_progress(job_dir, doc, index, clip or {})
            language = _clip_language(transcript, clip)
            text = clip_transcript(transcript, (clip or {}).get("start"),
                                  (clip or {}).get("end"))
            prompt = build_prompt(clip or {}, text, language)
            groq_key = _groq_key(groq_api_key)
            gemini_key = _gemini_key(gemini_api_key)
            input_hash = _clip_fingerprint(prompt, bool(groq_key), bool(gemini_key))
            if call is None:
                _save_progress(job_dir, doc, index, clip or {}, model=_model_name())
                payload, provider, model = _generate_payload(
                    prompt, groq_key, gemini_key,
                    os.path.dirname(os.path.abspath(str(job_dir))),
                    clip_label=clip_id(index))
            else:
                payload = validate_model_payload(call(prompt))
                provider, model = "test", "test-call"
            fields = normalize(payload, keywords_fallback=[],
                               language=language)
            return _store(job_dir, doc, index, fields, status="generated",
                          source=provider, model=model, input_hash=input_hash)
        except Exception as error:  # a metadata failure must not fail video processing
            groq_key = _groq_key(groq_api_key)
            gemini_key = _gemini_key(gemini_api_key)
            reason = _safe_error(error, groq_key, gemini_key)
            is_provider_quota = (isinstance(error, MetadataQuotaError)
                                 or getattr(error, "has_quota_error", False))
            status = "pending" if isinstance(error, MetadataUnavailable) or is_provider_quota else "failed"
            if isinstance(error, MetadataProvidersError):
                provider = "+".join(item[0] for item in error.provider_errors)
            duration = time.monotonic() - started
            trace = traceback.format_exc()
            for secret in (groq_key, gemini_key):
                if secret:
                    trace = trace.replace(secret, "[redacted]")
            trace = re.sub(r"(?i)(key|token|authorization)\s*[:=]\s*\S+",
                           r"\1=[redacted]", trace)
            retry_count = int(getattr(error, "metadata_retry_count", 0) or 0)
            _LOG.error(
                "metadata_generation_failed provider=%s model=%s clip_id=%s duration_seconds=%.3f "
                "http_status=%s exception_type=%s retry_count=%d provider_error=%s\n%s",
                provider, model, clip_id(index), duration,
                _http_status(error) if _http_status(error) is not None else "n/a",
                type(error).__name__, retry_count, reason, trace)
            fields = _empty_fields()
            return _store(job_dir, doc, index, fields, status=status, source=provider,
                          error=reason, model=model, input_hash=input_hash)
        finally:
            with _GUARD:
                _INFLIGHT.discard(key)


def generate_missing(job_dir, job_id: Optional[str], clips: List[dict], transcript=None,
                     *, call: Optional[Callable[[str], dict]] = None,
                     groq_api_key: Optional[str] = None,
                     gemini_api_key: Optional[str] = None,
                     workers: int = 3, timeout: Optional[float] = None,
                     only_completed: bool = True) -> dict:
    """Fill records for clips that have none; keep everything already written.

    Each clip runs as an independent task; the old batch-wide deadline left
    unattempted clips pending when one provider call stalled. Provider request
    timeouts and bounded retries cap each task instead. ``timeout`` remains an
    accepted compatibility argument but does not cancel unrelated clip tasks.
    """
    doc = load(job_dir)
    if job_id is not None:
        doc["job_id"] = str(job_id)
    pending, skipped, failed = [], 0, 0
    for index, clip in enumerate(clips or []):
        if not isinstance(clip, dict):
            continue
        existing = _record(doc, index)
        existing_status = _stale_view(existing).get("metadata_status") if existing else "pending"
        if existing_status == "edited":
            skipped += 1
            continue
        if existing and existing_status not in ("pending", "failed"):
            skipped += 1
            continue
        if only_completed and clip.get("render_status") not in ("completed", "rendered"):
            # A failed render has no clip to describe: keep it pending instead
            # of spending a call on copy nobody can use.
            continue
        if existing_status == "generated":
            skipped += 1
            continue
        pending.append((index, clip, False))
    if not pending:
        return {"generated": 0, "heuristic": 0, "skipped": skipped,
                "failed": 0, "pending": 0}

    results = []

    def run_one(item):
        index, clip, retry_generated = item
        return generate_for_clip(
            job_dir, job_id, index, clip, transcript, call=call,
            groq_api_key=groq_api_key, gemini_api_key=gemini_api_key,
            force=retry_generated)

    with ThreadPoolExecutor(max_workers=max(1, min(int(workers or 1), 5))) as pool:
        futures = {pool.submit(run_one, item): item[0] for item in pending}
        for future in as_completed(futures):
            try:
                results.append(future.result())
            except Exception as error:
                failed += 1
                _LOG.exception("metadata_clip_task_crashed clip_id=%s exception_type=%s",
                               clip_id(futures[future]), type(error).__name__)
    statuses = [record.get("metadata_status") for record in results]
    failed += statuses.count("failed")
    return {"generated": statuses.count("generated"),
            "heuristic": 0, "skipped": skipped, "failed": failed,
            "pending": statuses.count("pending")}


# --------------------------------------------------------------------------- #
# User edits
# --------------------------------------------------------------------------- #
_ALLOWED_PLATFORM_FIELDS = {
    "youtube": ("title", "description", "hashtags"),
    "tiktok": ("caption", "hashtags"),
    "instagram": ("caption", "hashtags"),
}


def apply_edits(job_dir, job_id: Optional[str], index: int, edits: dict) -> dict:
    """Save the user's own copy. Raises ``ValueError`` on unusable input."""
    with _DOC_LOCK:
        return _apply_edits(job_dir, job_id, index, edits)


def _apply_edits(job_dir, job_id: Optional[str], index: int, edits: dict) -> dict:
    """The body of ``apply_edits``; the caller already holds the document lock.

    Only the fields in ``_ALLOWED_PLATFORM_FIELDS`` plus the seo/aeo/geo blocks
    are accepted; a client cannot write arbitrary keys into the job directory
    through this path. Everything not sent keeps its current value.
    """
    if not isinstance(edits, dict):
        raise ValueError("expected an object of fields to save")
    index = int(index)
    doc = load(job_dir)
    if job_id is not None:
        doc["job_id"] = str(job_id)
    record = _record(doc, index) or _blank_record(index)
    current = record.get("platforms") if isinstance(record.get("platforms"), dict) else {}

    incoming = edits.get("platforms") if isinstance(edits.get("platforms"), dict) else edits
    platforms = {name: dict((current.get(name) or {})) for name in PLATFORMS}
    for name in PLATFORMS:
        block = incoming.get(name) if isinstance(incoming, dict) else None
        if not isinstance(block, dict):
            continue
        for field in _ALLOWED_PLATFORM_FIELDS[name]:
            if field not in block:
                continue
            value = block.get(field)
            if field == "hashtags":
                if isinstance(value, str):
                    value = [part for part in re.split(r"[\s,]+", value) if part]
                if not isinstance(value, list):
                    raise ValueError(f"{name}.hashtags must be a list or a string")
                platforms[name]["hashtags"] = _hashtags(value, name, [], drop_generic=False)
            else:
                if not isinstance(value, str):
                    raise ValueError(f"{name}.{field} must be text")
                limit = {"youtube": TITLE_MAX if field == "title" else YOUTUBE_DESC_MAX,
                         "tiktok": TIKTOK_CAPTION_MAX,
                         "instagram": INSTAGRAM_CAPTION_MAX}[name]
                platforms[name][field] = _text(value, limit)
        if name != "youtube" and not platforms[name].get("hashtags"):
            platforms[name]["hashtags"] = (current.get(name) or {}).get("hashtags") or []

    seo = dict(record.get("seo") or {})
    aeo = dict(record.get("aeo") or {})
    geo = dict(record.get("geo") or {})
    if isinstance(edits.get("seo"), dict) and "primary_keywords" in edits["seo"]:
        value = edits["seo"]["primary_keywords"]
        if isinstance(value, str):
            value = [part.strip() for part in value.split(",") if part.strip()]
        if not isinstance(value, list):
            raise ValueError("seo.primary_keywords must be a list or a string")
        seo["primary_keywords"] = _keyword_list(value, 10)
    if isinstance(edits.get("aeo"), dict) and "summary" in edits["aeo"]:
        if not isinstance(edits["aeo"]["summary"], str):
            raise ValueError("aeo.summary must be text")
        aeo["summary"] = _text(edits["aeo"]["summary"], 600)
    if isinstance(edits.get("geo"), dict):
        for field in ("entities", "topics"):
            if field not in edits["geo"]:
                continue
            value = edits["geo"][field]
            if isinstance(value, str):
                value = [part.strip() for part in value.split(",") if part.strip()]
            if not isinstance(value, list):
                raise ValueError(f"geo.{field} must be a list or a string")
            geo[field] = _keyword_list(value, 10 if field == "entities" else 5)

    # The dashboard offers the generated title options as a picker. Choosing one
    # is a save of the YouTube title, not a new generation, so other copy stays.
    chosen_title = edits.get("selected_title")
    options = [str(option) for option in (record.get("title_options") or [])
               if str(option).strip()]
    if chosen_title is not None:
        if not isinstance(chosen_title, str):
            raise ValueError("selected_title must be text")
        chosen_title = _text(chosen_title, TITLE_MAX)
        if not chosen_title:
            raise ValueError("selected_title must not be empty")
        platforms["youtube"]["title"] = chosen_title
        if chosen_title not in options:
            options = (options + [chosen_title])[:5]

    if not platforms["youtube"].get("title") and not platforms["youtube"].get("description"):
        raise ValueError("youtube.title is required")

    now = _now()
    updated = {**record, "platforms": platforms, "seo": seo, "aeo": aeo, "geo": geo,
               "clip_id": clip_id(index), "index": index,
               "title_options": options,
               "metadata_status": "edited", "source": "user", "error": None,
               "edited_at": now, "updated_at": now,
               "created_at": record.get("created_at") or now}
    if platforms["youtube"].get("title"):
        updated["selected_title"] = platforms["youtube"]["title"]
    doc.setdefault("clips", {})[str(index)] = updated
    save(job_dir, doc)
    return updated


def copy_all(record: dict) -> str:
    """The block a user pastes into a note or an uploader.

    Plain text, in the order a creator fills a form: title, description,
    hashtags, then the platform variants a scheduler may want.
    """
    if not isinstance(record, dict):
        return ""
    platforms = record.get("platforms") or {}
    youtube = platforms.get("youtube") or {}
    lines = [str(youtube.get("title") or "").strip()]
    description = str(youtube.get("description") or "").strip()
    if description:
        lines += ["", description]
    tags = " ".join(str(tag) for tag in (youtube.get("hashtags") or []))
    if tags:
        lines += ["", tags]
    for name in ("tiktok", "instagram"):
        block = platforms.get(name) or {}
        caption = str(block.get("caption") or "").strip()
        if not caption:
            continue
        lines += ["", f"{name.upper()}", caption,
                  " ".join(str(tag) for tag in (block.get("hashtags") or []))]
    return "\n".join(line for line in lines if line is not None).strip()
