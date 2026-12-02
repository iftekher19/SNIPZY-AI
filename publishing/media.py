"""Resolve an approved clip to a publishable file, then stage it.

The render pipeline's own resolution is spread across ``app.py``
(``_canonical_clip_file``, ``_clips_actually_rendered``, ``_media_guard``), and
the publishing worker runs in a separate process where importing ``app`` would
boot FastAPI, torch and the ffmpeg probes. So the rules are reimplemented here —
deliberately matched, and checked against ``app._canonical_clip_file`` by
``tests/test_publishing_media.py`` — on top of the modules that are importable
on their own:

* ``media_auth`` for what may ever be handed out (allowlisted extension, no
  dot segments, no traversal);
* ``watermarked`` for the free plan's ``wm_`` twin and the job's ``.marked``
  marker, so the file that leaves is the same one ``/videos`` would serve.

Staging exists because ``output/<job>/`` is swept (``JOB_RETENTION_SECONDS``, 24 h
by default) while a publish job may be scheduled days out or retried after the
sweep. The copy happens at creation time and is the worker's only source.

Every path is built from a validated UUID, an integer and a basename; the
containment check below is a second lock, not the only one.
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
import shutil
import tempfile
from dataclasses import dataclass
from typing import Optional

import media_auth
import watermarked

from .errors import NotApprovable, MediaUnavailable
from .models import JOB_ID_RE

METADATA_SUFFIX = "_metadata.json"
APPROVED = "APPROVED"
# Written next to a staged clip for debugging/verification; a dotfile so nothing
# that walks the staging directory (or a future static mount) can serve it.
STAGE_MANIFEST = ".staged.json"


@dataclass(frozen=True)
class ResolvedClip:
    job_id: str
    render_index: int
    filename: str            # the file that should be published (marked or clean)
    path: str                # absolute path of that file in the job directory
    marked_job: bool         # the render was produced for a free (marked) plan
    entitled: bool
    # The clip's metadata entry, so a caller gets the caption without a second
    # read of the metadata file.
    clip: dict = None

    @property
    def is_marked_file(self) -> bool:
        return watermarked.is_marked(self.filename)


@dataclass(frozen=True)
class StagedClip:
    job_id: str
    render_index: int
    filename: str
    path: str                # absolute path inside the staging directory
    directory: str           # absolute staging directory of this clip
    size: int
    sha256: str
    marked: bool

    def as_store_fields(self) -> dict:
        return {"dir": self.directory, "file": self.path, "filename": self.filename,
                "bytes": self.size, "sha256": self.sha256, "marked": self.marked}


class MediaResolver:
    """Job directory + staging root, and the only code that reads clip bytes."""

    def __init__(self, output_dir: str, staging_dir: str):
        self.output_dir = os.path.abspath(output_dir)
        self.staging_dir = os.path.abspath(staging_dir)

    # --- job directory -----------------------------------------------------
    def job_dir(self, job_id: str) -> str:
        if not isinstance(job_id, str) or not JOB_ID_RE.match(job_id):
            raise MediaUnavailable("Job not found")
        path = os.path.realpath(os.path.join(self.output_dir, job_id))
        if os.path.dirname(path) != os.path.realpath(self.output_dir):
            # A symlink out of output/ or a crafted id: not a job directory.
            raise MediaUnavailable("Job not found")
        if not os.path.isdir(path):
            raise MediaUnavailable("The project's working files are no longer on disk")
        return path

    def read_metadata(self, job_dir: str):
        files = sorted(glob.glob(os.path.join(job_dir, f"*{METADATA_SUFFIX}")))
        if not files:
            raise MediaUnavailable("The project's metadata is no longer on disk")
        try:
            with open(files[0], "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            raise MediaUnavailable("The project's metadata could not be read")
        if not isinstance(data, dict) or not isinstance(data.get("shorts"), list):
            raise MediaUnavailable("The project has no clip list")
        return files[0], data

    # --- clip resolution ---------------------------------------------------
    @staticmethod
    def render_index(clip, fallback: int) -> int:
        """The clip's render index (same rule as ``app._review_render_index``)."""
        try:
            return max(0, int((clip or {}).get("render_index", fallback)))
        except (TypeError, ValueError, AttributeError):
            return fallback

    def find_clip(self, data: dict, clip_index: int):
        """``(clip, render_index)`` for the requested index.

        Matched on ``render_index`` only — the value the approval endpoints and
        ``/api/clips/{job_id}`` hand out, and what ``_clips_actually_rendered``
        keys on. There is deliberately no positional fallback: a gap left by a
        clip that never rendered would silently shift it, and publishing the
        wrong clip is worse than failing. Metadata written before
        ``render_index`` existed falls back to position inside
        :meth:`render_index`, so the first loop still finds it.
        """
        clips = data.get("shorts") or []
        for position, clip in enumerate(clips):
            if self.render_index(clip, position) == int(clip_index):
                return clip, int(clip_index)
        raise MediaUnavailable("Clip not found")

    @staticmethod
    def approval_status(clip) -> str:
        status = str((clip or {}).get("approval_status") or "PENDING").upper()
        return status if status in ("PENDING", "APPROVED", "REJECTED") else "PENDING"

    def canonical_file(self, job_dir: str, base_name: str, render_index: int) -> str:
        """The newest derived file for a clip — mirrors ``app._canonical_clip_file``.

        ``subtitled_<ts>_`` / ``recut_<ts>_`` / ``hooked_<ts>_`` / legacy
        ``hook_`` / ``wm_`` prefixes are all derivations of the clean
        ``<base>_clip_<n>.mp4``, and the editor keeps the original next to each
        new style. Publishing the original would drop the captions the user
        just added.
        """
        clean = f"{base_name}_clip_{render_index + 1}.mp4"
        try:
            derived = (glob.glob(os.path.join(job_dir, f"subtitled_*_{clean}"))
                       + glob.glob(os.path.join(job_dir, f"recut_*_{clean}"))
                       + glob.glob(os.path.join(job_dir, f"hooked_*_{clean}"))
                       + glob.glob(os.path.join(job_dir, f"hook_{clean}"))
                       + glob.glob(os.path.join(job_dir, f"wm_*{clean}")))
        except Exception:
            derived = []
        if not derived:
            return clean
        return os.path.basename(max(derived, key=os.path.getmtime))

    def select_deliverable(self, job_dir: str, filename: str, entitled: bool) -> str:
        """The marked or clean twin, matching what ``/videos`` would serve.

        A job rendered for the free plan keeps ``wm_<final>`` beside the clean
        file. Publishing the clean twin for a free account would hand out the
        unmarked clip the ``/videos`` guard refuses, so:

        * marked job, not entitled -> the ``wm_`` copy;
        * marked job, entitled     -> the clean twin (an upgrade must publish
          clean, without a re-render);
        * unmarked job             -> the file itself (self-host never marks).
        """
        if not watermarked.job_is_marked(job_dir):
            return filename
        if not entitled:
            marked = watermarked.marked_name(filename)
            if os.path.isfile(os.path.join(job_dir, marked)):
                return marked
            return filename
        clean = watermarked.clean_name(filename)
        if clean != filename and os.path.isfile(os.path.join(job_dir, clean)):
            return clean
        return filename

    def resolve(self, job_id: str, clip_index: int, entitled: bool = True) -> ResolvedClip:
        """The approved clip's publishable file, or a classified failure."""
        if isinstance(clip_index, bool) or not isinstance(clip_index, int):
            raise MediaUnavailable("Clip not found")
        if clip_index < 0:
            raise MediaUnavailable("Clip not found")

        job_dir = self.job_dir(job_id)
        metadata_path, data = self.read_metadata(job_dir)
        clip, render_index = self.find_clip(data, clip_index)
        status = self.approval_status(clip)
        if status != APPROVED:
            raise NotApprovable(
                f"Approve this clip before publishing it (it is {status.lower()}).")

        base_name = os.path.basename(metadata_path)[:-len(METADATA_SUFFIX)]
        recorded = ""
        video_url = clip.get("video_url")
        if isinstance(video_url, str) and video_url:
            recorded = os.path.basename(video_url.replace("\\", "/"))

        # Newest derivation first: a re-style, recut or caption pass writes a new
        # file next to the original and updates the metadata, but a job whose
        # metadata was written before that (or before a restore) has a stale
        # ``video_url``. ``app._clips_actually_rendered`` resolves the same way.
        marked_job = watermarked.job_is_marked(job_dir)
        candidates = [self.canonical_file(job_dir, base_name, render_index)]
        if recorded and recorded != candidates[0]:
            candidates.append(recorded)
        for candidate in candidates:
            filename = self.select_deliverable(job_dir, candidate, entitled)
            path = self._safe_file(job_dir, filename)
            if path is not None:
                return ResolvedClip(job_id=job_id, render_index=render_index,
                                    filename=filename, path=path,
                                    marked_job=marked_job, entitled=bool(entitled),
                                    clip=clip)
        raise MediaUnavailable("The approved clip's video file is no longer on disk")

    def list_approved(self, job_id: str, entitled: bool = True) -> list:
        """Every approved, rendered clip of a job — the composer's picker.

        Read-only and display-only: it never stages anything, so browsing the
        picker cannot fill the staging volume. The file it names is the same
        one :meth:`resolve` would publish (newest derivation, marked/clean twin
        for the caller's plan), and a clip whose file is missing is skipped
        rather than offered and then refused at submission.
        """
        job_dir = self.job_dir(job_id)
        metadata_path, data = self.read_metadata(job_dir)
        base_name = os.path.basename(metadata_path)[:-len(METADATA_SUFFIX)]
        output = []
        for position, clip in enumerate(data.get("shorts") or []):
            if self.approval_status(clip) != APPROVED:
                continue
            index = self.render_index(clip, position)
            filename = self.canonical_file(job_dir, base_name, index)
            filename = self.select_deliverable(job_dir, filename, entitled)
            path = self._safe_file(job_dir, filename)
            if path is None:
                continue
            output.append({
                "job_id": job_id,
                "clip_index": index,
                "render_index": index,
                "title": str(clip.get("title") or ""),
                "description": str(clip.get("description") or ""),
                "filename": filename,
                "video_url": f"/videos/{job_id}/{filename}",
                "bytes": os.path.getsize(path),
                "marked": watermarked.is_marked(filename),
            })
        return output

    # --- staging -----------------------------------------------------------
    def stage(self, resolved: ResolvedClip) -> StagedClip:
        """Copy the resolved clip into the protected staging directory."""
        directory = self.staged_directory(resolved.job_id, resolved.render_index)
        os.makedirs(directory, exist_ok=True)
        destination = os.path.join(directory, os.path.basename(resolved.filename))
        if not self._inside_staging(destination):
            raise MediaUnavailable("Staging path refused")
        size, digest = _copy_atomic(resolved.path, destination)
        try:
            with open(os.path.join(directory, STAGE_MANIFEST), "w", encoding="utf-8") as out:
                json.dump({"job_id": resolved.job_id,
                           "render_index": resolved.render_index,
                           "source": os.path.basename(resolved.filename),
                           "bytes": size, "sha256": digest,
                           "marked": resolved.is_marked_file}, out)
        except OSError:
            pass          # the manifest is a convenience; the DB holds the truth
        return StagedClip(job_id=resolved.job_id, render_index=resolved.render_index,
                          filename=os.path.basename(resolved.filename),
                          path=destination, directory=directory,
                          size=size, sha256=digest,
                          marked=resolved.is_marked_file)

    def resolve_and_stage(self, job_id: str, clip_index: int,
                          entitled: bool = True) -> StagedClip:
        return self.stage(self.resolve(job_id, clip_index, entitled))

    def staged_directory(self, job_id: str, render_index: int) -> str:
        if not JOB_ID_RE.match(job_id or ""):
            raise MediaUnavailable("Job not found")
        try:
            index = max(0, int(render_index))
        except (TypeError, ValueError):
            raise MediaUnavailable("Clip not found")
        directory = os.path.join(self.staging_dir, job_id, str(index))
        if not self._inside_staging(directory):
            raise MediaUnavailable("Staging path refused")
        return os.path.abspath(directory)

    def remove_staged_directory(self, directory: str) -> bool:
        """Delete one staged clip directory (retention sweep).

        Only a directory inside the staging root may be removed, so a bad row in
        the database can never turn the sweep into ``rmtree`` somewhere else.
        """
        if not directory or not self._inside_staging(directory):
            return False
        target = os.path.abspath(directory)
        if target == os.path.realpath(self.staging_dir):
            return False
        if os.path.isdir(target):
            shutil.rmtree(target, ignore_errors=True)
        parent = os.path.dirname(target)
        try:
            if os.path.isdir(parent) and not os.listdir(parent):
                os.rmdir(parent)          # the per-job shell, now empty
        except OSError:
            pass
        return not os.path.exists(target)

    def ensure_staging_root(self) -> str:
        os.makedirs(self.staging_dir, exist_ok=True)
        return self.staging_dir

    # --- internals ---------------------------------------------------------
    def _inside_staging(self, path: str) -> bool:
        root = os.path.realpath(self.staging_dir)
        candidate = os.path.realpath(path)
        return candidate == root or candidate.startswith(root + os.sep)

    @staticmethod
    def _safe_file(job_dir: str, filename: str) -> Optional[str]:
        """The file's absolute path, or None if it is not a servable clip here."""
        if not filename or not isinstance(filename, str):
            return None
        base = os.path.basename(filename)
        if base != filename or base.startswith("."):
            return None
        if not media_auth.is_servable(base):
            return None
        path = os.path.realpath(os.path.join(job_dir, base))
        if os.path.dirname(path) != os.path.realpath(job_dir):
            return None
        try:
            if not os.path.isfile(path) or os.path.getsize(path) <= 0:
                return None
        except OSError:
            return None
        return path


def _copy_atomic(source: str, destination: str):
    """Copy ``source`` to ``destination`` atomically, returning (bytes, sha256).

    A reader of the staging directory (the worker, or a person debugging) must
    never see a half-written clip, so the copy lands in a temp file beside the
    target and is renamed over it — the same contract as ``jsonfile``.
    """
    directory = os.path.dirname(destination)
    digest = hashlib.sha256()
    size = 0
    fd, temp_path = tempfile.mkstemp(dir=directory, prefix=".staging-", suffix=".tmp")
    try:
        with open(source, "rb") as src, os.fdopen(fd, "wb") as dst:
            while True:
                chunk = src.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
                size += len(chunk)
                dst.write(chunk)
            dst.flush()
            os.fsync(dst.fileno())
        os.replace(temp_path, destination)
    except BaseException:
        try:
            os.remove(temp_path)
        except OSError:
            pass
        raise
    return size, digest.hexdigest()


__all__ = ["MediaResolver", "ResolvedClip", "StagedClip"]
