"""A clip whose filename contains "#" must still be fetchable by the player.

Observed 1-dec-2026, job 5640472f: every clip rendered as
``5640472f-…_V2_#2-1_clip_1.mp4``. The dashboard puts that name straight into
``<video src>``, so the browser treated "#2-1_clip_1.mp4" as a fragment,
requested only ``…_V2_`` and got a 404; the card showed a black frame and
``0:00`` although the file was a healthy 30 s H.264/AAC MP4.

``/videos`` (restoring_static.RestoringStaticFiles) already serves the file
correctly when the name is percent-encoded — the dashboard's ``getApiUrl`` now
does that (dashboard/src/lib/mediaUrl.js). These tests pin the serving half, so
a future change to the mount or the allowlist cannot silently bring the 404
back.
"""
import os

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

import media_auth
from restoring_static import RestoringStaticFiles

JOB = "5640472f-5b63-451d-bad9-ce7a8245a710"
CLIP = f"{JOB}_V2_#2-1_clip_1.mp4"
CLIP_BYTES = bytes(range(256)) * 40  # 10240 bytes, enough for a Range slice


@pytest.fixture()
def client_and_file(tmp_path):
    app = Starlette()
    app.mount("/videos", RestoringStaticFiles(
        directory=str(tmp_path), guard=media_auth.is_servable))
    job_dir = tmp_path / JOB
    os.makedirs(job_dir)
    (job_dir / CLIP).write_bytes(CLIP_BYTES)
    return TestClient(app), tmp_path


def _encoded(name=CLIP):
    return f"/videos/{JOB}/{name.replace('#', '%23')}"


def test_encoded_url_delivers_the_whole_clip(client_and_file):
    client, _root = client_and_file
    r = client.get(_encoded())
    assert r.status_code == 200
    assert r.headers["content-type"] == "video/mp4"
    assert r.headers["accept-ranges"] == "bytes"
    # Full body: the player needs the moov atom and the real length before it
    # can report a duration instead of 0:00.
    assert int(r.headers["content-length"]) == len(CLIP_BYTES)
    assert r.content == CLIP_BYTES


def test_encoded_url_supports_the_seek_range_the_player_asks_for(client_and_file):
    client, _root = client_and_file
    r = client.get(_encoded(), headers={"Range": "bytes=0-99"})
    assert r.status_code == 206
    assert r.headers["content-type"] == "video/mp4"
    assert r.headers["content-range"] == f"bytes 0-99/{len(CLIP_BYTES)}"
    assert r.content == CLIP_BYTES[:100]


def test_truncated_fragment_url_is_a_404_which_is_what_the_player_saw(client_and_file):
    """The browser stops at "#": this is the request that produced the grey card."""
    client, _root = client_and_file
    assert client.get(f"/videos/{JOB}/{JOB}_V2_").status_code == 404


def test_the_allowlist_reads_the_decoded_filename(client_and_file):
    """Serving decodes %23 before the guard runs, so a "#" name is deliverable.

    A raw "#" in a request URL cannot reach the server at all — every client
    (browser, httpx) ends the URL there, which is why the name must be encoded
    by whoever builds the URL and not handled afterwards.
    """
    assert media_auth.is_servable(f"{JOB}/{CLIP}") is True
    client, _root = client_and_file
    raw = client.get(f"/videos/{JOB}/{CLIP}")
    truncated = client.get(f"/videos/{JOB}/{JOB}_V2_")
    assert raw.status_code == 404 and truncated.status_code == 404
    assert raw.request.url.path == truncated.request.url.path
