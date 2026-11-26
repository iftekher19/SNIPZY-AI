"""Safe, metadata-only source inspection for the Create Clips flow.

Source inspection never downloads a media file. Provider-specific extractors
can be added ahead of the yt-dlp fallback in ``SOURCE_ADAPTERS``.
"""
from __future__ import annotations

import math
import re
from urllib.parse import urlparse


class SourceInspectionError(ValueError):
    """A source cannot be safely inspected or is not one playable video."""


class YtDlpSourceAdapter:
    """Metadata-only adapter for public URLs supported by yt-dlp."""

    name = "yt-dlp"

    def supports(self, parsed_url) -> bool:
        return parsed_url.scheme.lower() in ("http", "https") and bool(parsed_url.hostname)

    def extract_info(self, url: str) -> dict:
        import ssrf_guard
        import yt_dlp

        options = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "noplaylist": True,
            "socket_timeout": 15,
            "retries": 0,
            "extractor_retries": 0,
            "cachedir": False,
        }
        # yt-dlp can follow redirects and resolve URLs embedded in a page.
        # Guard those connection-time lookups as well as the submitted URL.
        with ssrf_guard.guarded(), yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=False)
        if not isinstance(info, dict):
            raise SourceInspectionError("This link did not resolve to a video.")
        if info.get("_type") in ("playlist", "multi_video") or info.get("entries"):
            raise SourceInspectionError("Paste a link to one video, not a playlist or collection.")
        return info


# Put provider-specific adapters before this fallback as they are added.
SOURCE_ADAPTERS = (YtDlpSourceAdapter(),)


def _duration(value):
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    return round(seconds, 3) if math.isfinite(seconds) and seconds > 0 else None


def _platform(info: dict, host: str) -> str:
    key = str(info.get("extractor_key") or info.get("extractor") or "").strip()
    labels = {
        "youtube": "YouTube",
        "tiktok": "TikTok",
        "vimeo": "Vimeo",
        "twitch": "Twitch",
        "twitter": "X / Twitter",
        "instagram": "Instagram",
        "facebook": "Facebook",
        "reddit": "Reddit",
        "dailymotion": "Dailymotion",
        "streamable": "Streamable",
    }
    normalized = re.sub(r"[^a-z0-9]", "", key.lower())
    for needle, label in labels.items():
        if needle.replace("/", "").replace(" ", "") in normalized:
            return label
    return key or (host.removeprefix("www.") if host else "Video link")


def _safe_thumbnail(info: dict) -> str | None:
    candidates = [info.get("thumbnail")]
    thumbnails = info.get("thumbnails")
    if isinstance(thumbnails, list):
        candidates.extend(item.get("url") for item in reversed(thumbnails) if isinstance(item, dict))
    for candidate in candidates:
        if not isinstance(candidate, str) or not candidate.startswith("https://"):
            continue
        try:
            from security_utils import assert_public_url
            assert_public_url(candidate)
        except Exception:
            continue
        return candidate[:2048]
    return None


def normalize_source_info(info: dict, submitted_url: str, minimum_duration: int = 45) -> dict:
    """Return a small public response; never return extractor internals or paths."""
    if info.get("_type") in ("playlist", "multi_video") or info.get("entries"):
        raise SourceInspectionError("Paste a link to one video, not a playlist or collection.")

    parsed = urlparse(submitted_url)
    title = str(info.get("title") or "").strip()
    title = " ".join(title.split())[:300]
    duration = _duration(info.get("duration"))
    minimum_duration = max(0, int(minimum_duration or 0))
    return {
        "title": title or "Untitled video",
        "thumbnail": _safe_thumbnail(info),
        "duration_seconds": duration,
        "platform": _platform(info, parsed.hostname or ""),
        "minimum_duration_seconds": minimum_duration,
        "processing_eligible": None if duration is None else duration >= minimum_duration,
    }


def inspect_source(url: str, minimum_duration: int = 45) -> dict:
    """Validate and inspect one public URL without downloading its media."""
    from security_utils import UnsafeURLError, assert_public_url
    from yt_clients import youtube_non_video_reason

    if not isinstance(url, str) or len(url) > 2048:
        raise SourceInspectionError("Enter a video URL under 2048 characters.")
    try:
        parsed = urlparse(url.strip())
    except ValueError as exc:
        raise SourceInspectionError("Enter a valid video URL.") from exc
    if not any(adapter.supports(parsed) for adapter in SOURCE_ADAPTERS):
        raise SourceInspectionError("Only public HTTP or HTTPS video links can be inspected.")
    try:
        assert_public_url(url)
    except UnsafeURLError as exc:
        raise SourceInspectionError(f"This link cannot be inspected safely: {exc}") from exc

    reason = youtube_non_video_reason(url)
    if reason:
        raise SourceInspectionError(f"This link is {reason}. Paste the link to one video.")

    adapter = next(adapter for adapter in SOURCE_ADAPTERS if adapter.supports(parsed))
    try:
        info = adapter.extract_info(url)
    except SourceInspectionError:
        raise
    except Exception as exc:
        # Extractor exceptions can contain signed media URLs or local paths.
        # Do not pass their raw text to the client.
        raise SourceInspectionError(
            "Could not inspect this public video link. If extraction is unavailable, upload a video you are authorized to use."
        ) from exc
    return normalize_source_info(info, url, minimum_duration)
