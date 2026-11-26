import pytest

import security_utils
import source_adapters
import yt_clients


class FakeAdapter:
    def __init__(self, info=None, error=None):
        self.info = info or {}
        self.error = error

    def supports(self, parsed_url):
        return parsed_url.hostname == "video.example"

    def extract_info(self, url):
        if self.error:
            raise self.error
        return self.info


@pytest.fixture(autouse=True)
def allow_test_urls(monkeypatch):
    monkeypatch.setattr(security_utils, "assert_public_url", lambda _url: None)
    monkeypatch.setattr(yt_clients, "youtube_non_video_reason", lambda _url: None)


def test_inspect_returns_safe_metadata_without_extractor_fields(monkeypatch):
    adapter = FakeAdapter({
        "title": "  Example   talk ",
        "duration": 123.4567,
        "thumbnail": "https://thumb.example/image.jpg",
        "extractor_key": "YouTube",
        "filepath": "C:/private/video.mp4",
        "formats": [{"url": "https://signed.example/token"}],
    })
    monkeypatch.setattr(source_adapters, "SOURCE_ADAPTERS", (adapter,))

    result = source_adapters.inspect_source("https://video.example/watch", 45)

    assert result == {
        "title": "Example talk",
        "thumbnail": "https://thumb.example/image.jpg",
        "duration_seconds": 123.457,
        "platform": "YouTube",
        "minimum_duration_seconds": 45,
        "processing_eligible": True,
    }


def test_short_source_is_marked_ineligible(monkeypatch):
    monkeypatch.setattr(source_adapters, "SOURCE_ADAPTERS", (FakeAdapter({"duration": 20}),))
    result = source_adapters.inspect_source("https://video.example/watch", 45)
    assert result["processing_eligible"] is False


def test_unsafe_urls_and_collections_are_rejected(monkeypatch):
    monkeypatch.setattr(security_utils, "assert_public_url", lambda _url: (_ for _ in ()).throw(
        security_utils.UnsafeURLError("private address")))
    with pytest.raises(source_adapters.SourceInspectionError, match="safely"):
        source_adapters.inspect_source("http://video.example/watch")

    monkeypatch.setattr(security_utils, "assert_public_url", lambda _url: None)
    monkeypatch.setattr(yt_clients, "youtube_non_video_reason", lambda _url: "a playlist")
    with pytest.raises(source_adapters.SourceInspectionError, match="playlist"):
        source_adapters.inspect_source("https://video.example/watch")


def test_extractor_errors_are_not_disclosed(monkeypatch):
    adapter = FakeAdapter(error=RuntimeError("token=https://private.example/signed/path"))
    monkeypatch.setattr(source_adapters, "SOURCE_ADAPTERS", (adapter,))
    with pytest.raises(source_adapters.SourceInspectionError) as exc:
        source_adapters.inspect_source("https://video.example/watch")
    assert "private.example" not in str(exc.value)
