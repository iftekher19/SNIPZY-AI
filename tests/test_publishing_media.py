"""The media resolver: approval, watermark entitlement, traversal, staging.

The rules are reimplementations of ``app._canonical_clip_file`` /
``app._strip_watermark_copy`` / the ``/videos`` allowlist, because the publisher
runs in its own process and cannot import the FastAPI module. The last test in
this file is the contract: on a directory holding every kind of derivation, the
resolver and ``app._canonical_clip_file`` must name the same file.
"""
import hashlib
import json
import os
import uuid

import pytest

from publishing.errors import MediaUnavailable, NotApprovable
from publishing.media import MediaResolver

JOB_ID = "9f1c2b7e-4a55-4c1d-9b2f-1c3d5e7f9a0b"
BASE = "My Video"


def _workspace(tmp_path, *, clips=None, files=None, marked=False):
    output = tmp_path / "output"
    job_dir = output / JOB_ID
    job_dir.mkdir(parents=True)
    clips = clips if clips is not None else [{
        "render_index": 0,
        "approval_status": "APPROVED",
        "title": "A title",
        "description": "A description",
        "video_url": f"/videos/{JOB_ID}/{BASE}_clip_1.mp4",
    }]
    (job_dir / f"{BASE}_metadata.json").write_text(
        json.dumps({"shorts": clips}), encoding="utf-8")
    default_files = {f"{BASE}_clip_1.mp4": b"video-bytes"}
    for name, body in (default_files if files is None else files).items():
        (job_dir / name).write_bytes(body)
    if marked:
        (job_dir / ".marked").write_text("1")
    resolver = MediaResolver(str(output), str(tmp_path / "staging"))
    return resolver, job_dir


def test_approved_clip_resolves_and_stages(tmp_path):
    resolver, job_dir = _workspace(tmp_path)
    resolved = resolver.resolve(JOB_ID, 0)
    assert resolved.filename == f"{BASE}_clip_1.mp4"
    assert resolved.path == str(job_dir / f"{BASE}_clip_1.mp4")
    assert resolved.is_marked_file is False

    staged = resolver.stage(resolved)
    assert os.path.isfile(staged.path)
    assert staged.path.startswith(resolver.staging_dir + os.sep)
    assert not staged.path.startswith(str(job_dir) + os.sep)
    with open(staged.path, "rb") as handle:
        assert handle.read() == b"video-bytes"
    assert staged.size == len(b"video-bytes")
    assert staged.sha256 == hashlib.sha256(b"video-bytes").hexdigest()
    # The staged copy is independent of the job directory being swept later.
    os.remove(resolved.path)
    assert os.path.isfile(staged.path)


def test_unapproved_clip_is_refused(tmp_path):
    clips = [{"render_index": 0, "approval_status": "PENDING",
              "video_url": f"/videos/{JOB_ID}/{BASE}_clip_1.mp4"}]
    resolver, _ = _workspace(tmp_path, clips=clips)
    with pytest.raises(NotApprovable):
        resolver.resolve(JOB_ID, 0)


def test_rejected_clip_is_refused(tmp_path):
    clips = [{"render_index": 0, "approval_status": "REJECTED",
              "video_url": f"/videos/{JOB_ID}/{BASE}_clip_1.mp4"}]
    resolver, _ = _workspace(tmp_path, clips=clips)
    with pytest.raises(NotApprovable):
        resolver.resolve(JOB_ID, 0)


def test_missing_media_is_reported_not_crashed(tmp_path):
    resolver, _ = _workspace(tmp_path, files={})   # metadata only, no clip
    with pytest.raises(MediaUnavailable):
        resolver.resolve(JOB_ID, 0)


def test_unknown_clip_index_is_refused(tmp_path):
    resolver, _ = _workspace(tmp_path)
    with pytest.raises(MediaUnavailable):
        resolver.resolve(JOB_ID, 7)


@pytest.mark.parametrize("job_id", [
    "../" + JOB_ID,
    JOB_ID + "/../..",
    "..",
    "",
    "not-a-uuid",
    "9F1C2B7E-4A55-4C1D-9B2F-1C3D5E7F9A0B",     # app._JOB_ID_RE is lower-case
    "9f1c2b7e-4a55-4c1d-9b2f-1c3d5e7f9a0b\x00",
])
def test_traversal_and_malformed_job_ids_are_refused(tmp_path, job_id):
    resolver, _ = _workspace(tmp_path)
    with pytest.raises(MediaUnavailable):
        resolver.resolve(job_id, 0)


def test_staging_paths_cannot_escape(tmp_path):
    resolver, _ = _workspace(tmp_path)
    with pytest.raises(MediaUnavailable):
        resolver.staged_directory("../" + JOB_ID, 0)
    assert resolver.remove_staged_directory(str(tmp_path)) is False


def test_a_recorded_filename_outside_the_job_dir_is_ignored(tmp_path):
    """``video_url`` is metadata written by the pipeline; it is not a path API."""
    clips = [{"render_index": 0, "approval_status": "APPROVED",
              "video_url": "/videos/%s/../../../../etc/passwd" % JOB_ID}]
    resolver, _ = _workspace(tmp_path, clips=clips)
    # Falls back to the canonical name on disk rather than following the value.
    resolved = resolver.resolve(JOB_ID, 0)
    assert resolved.filename == f"{BASE}_clip_1.mp4"


def test_free_plan_job_stages_the_watermarked_twin(tmp_path):
    resolver, _ = _workspace(tmp_path, marked=True,
                             files={f"{BASE}_clip_1.mp4": b"clean",
                                    f"wm_{BASE}_clip_1.mp4": b"marked"})
    free = resolver.resolve(JOB_ID, 0, entitled=False)
    assert free.filename == f"wm_{BASE}_clip_1.mp4"
    assert resolver.stage(free).marked is True

    paid = resolver.resolve(JOB_ID, 0, entitled=True)
    assert paid.filename == f"{BASE}_clip_1.mp4"
    assert resolver.stage(paid).marked is False


def test_unmarked_job_never_invents_a_marked_name(tmp_path):
    resolver, _ = _workspace(tmp_path)   # self-host: never marked
    resolved = resolver.resolve(JOB_ID, 0, entitled=False)
    assert resolved.filename == f"{BASE}_clip_1.mp4"
    assert resolved.is_marked_file is False


def test_the_newest_derivation_wins(tmp_path):
    """Captions/recuts are written next to the clip; publishing the original
    would silently drop them."""
    resolver, job_dir = _workspace(tmp_path, files={
        f"{BASE}_clip_1.mp4": b"plain",
        f"subtitled_1700000000_{BASE}_clip_1.mp4": b"captioned",
    })
    os.utime(job_dir / f"subtitled_1700000000_{BASE}_clip_1.mp4", (2_000_000, 2_000_000))
    resolved = resolver.resolve(JOB_ID, 0)
    assert resolved.filename == f"subtitled_1700000000_{BASE}_clip_1.mp4"


def test_resolution_matches_the_render_pipeline(tmp_path):
    """The publisher's copy of the rule must agree with app's, or a published
    clip is not the clip the dashboard shows."""
    app = pytest.importorskip("app")
    resolver, job_dir = _workspace(tmp_path, files={
        f"{BASE}_clip_1.mp4": b"plain",
        f"subtitled_1700000000_{BASE}_clip_1.mp4": b"captioned",
        f"recut_1700000001_{BASE}_clip_1.mp4": b"recut",
    })
    os.utime(job_dir / f"subtitled_1700000000_{BASE}_clip_1.mp4", (2_000_000, 2_000_000))
    os.utime(job_dir / f"recut_1700000001_{BASE}_clip_1.mp4", (1_000_000, 1_000_000))
    ours = resolver.canonical_file(str(job_dir), BASE, 0)
    theirs = app._canonical_clip_file(str(job_dir), BASE, 0)
    assert ours == theirs == f"subtitled_1700000000_{BASE}_clip_1.mp4"


def test_two_clips_of_one_job_are_independent(tmp_path):
    clips = [
        {"render_index": 0, "approval_status": "APPROVED",
         "video_url": f"/videos/{JOB_ID}/{BASE}_clip_1.mp4"},
        {"render_index": 1, "approval_status": "APPROVED",
         "video_url": f"/videos/{JOB_ID}/{BASE}_clip_2.mp4"},
    ]
    resolver, _ = _workspace(tmp_path, clips=clips, files={
        f"{BASE}_clip_1.mp4": b"one", f"{BASE}_clip_2.mp4": b"two"})
    first = resolver.resolve_and_stage(JOB_ID, 0)
    second = resolver.resolve_and_stage(JOB_ID, 1)
    assert first.directory != second.directory
    assert os.path.isfile(first.path) and os.path.isfile(second.path)
    assert resolver.remove_staged_directory(first.directory) is True
    assert not os.path.exists(first.path)
    assert os.path.isfile(second.path)


def test_clip_index_is_resolved_by_render_index_not_position(tmp_path):
    """A skipped clip leaves a gap: position 0 is render index 2."""
    clips = [{"render_index": 2, "approval_status": "APPROVED",
              "video_url": f"/videos/{JOB_ID}/{BASE}_clip_3.mp4"}]
    resolver, _ = _workspace(tmp_path, clips=clips,
                             files={f"{BASE}_clip_3.mp4": b"three"})
    assert resolver.resolve(JOB_ID, 2).filename == f"{BASE}_clip_3.mp4"
    with pytest.raises(MediaUnavailable):
        resolver.resolve(JOB_ID, 0)


def test_each_clip_index_must_be_an_int(tmp_path):
    resolver, _ = _workspace(tmp_path)
    for bad in ("../0", None, 1.5, True):
        with pytest.raises((MediaUnavailable, TypeError)):
            resolver.resolve(JOB_ID, bad)


def test_unique_tmpdirs_do_not_collide():
    assert uuid.uuid4() != uuid.uuid4()
