"""Private, bounded scratch space for one local media-processing attempt.

Only temporary files written by the child process belong here. User uploads,
checkpoints, generated clips, and other job artifacts remain in the job root.
"""
from __future__ import annotations

import os
import math
import shutil
import tempfile
import uuid

SCRATCH_ROOT_NAME = ".processing_tmp"
DEFAULT_MAX_GB = 8


def create_attempt_dir(output_dir: str) -> str:
    """Create a unique scratch directory strictly below this job's output."""
    job_root = os.path.realpath(output_dir)
    if not os.path.isdir(job_root):
        raise ValueError("Job output directory does not exist")
    scratch_root = os.path.join(job_root, SCRATCH_ROOT_NAME)
    if os.path.islink(scratch_root):
        raise ValueError("Job scratch directory cannot be a symbolic link")
    os.makedirs(scratch_root, mode=0o700, exist_ok=True)
    if os.path.islink(scratch_root) or os.path.commonpath(
            [job_root, os.path.realpath(scratch_root)]) != job_root:
        raise ValueError("Job scratch directory is outside the job output directory")
    path = tempfile.mkdtemp(prefix=f"{uuid.uuid4().hex}-", dir=scratch_root)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass  # ACLs on Windows are inherited from the private job directory.
    return path


def cleanup_attempt_dir(output_dir: str, attempt_dir: str) -> bool:
    """Remove only the exact scratch attempt created under this job."""
    job_root = os.path.realpath(output_dir)
    scratch_root = os.path.join(job_root, SCRATCH_ROOT_NAME)
    candidate = os.path.abspath(attempt_dir)
    if (os.path.islink(candidate) or os.path.realpath(candidate) != candidate
            or os.path.dirname(candidate) != os.path.realpath(scratch_root)
            or not os.path.basename(candidate)):
        return False
    if not os.path.isdir(candidate):
        return False
    shutil.rmtree(candidate)
    try:
        os.rmdir(scratch_root)  # removes only when empty; concurrent jobs keep it.
    except OSError:
        pass
    return True


def directory_size(path: str) -> int:
    """Count regular-file bytes without following links out of scratch."""
    total = 0
    for root, dirs, files in os.walk(path, followlinks=False):
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(root, d))]
        for name in files:
            item = os.path.join(root, name)
            try:
                if not os.path.islink(item) and os.path.isfile(item):
                    total += os.path.getsize(item)
            except OSError:
                continue
    return total


def max_bytes() -> int:
    """Configured scratch ceiling (0 disables the ceiling)."""
    try:
        gb = float(os.environ.get("PROCESSING_TEMP_MAX_GB", str(DEFAULT_MAX_GB)))
    except (TypeError, ValueError):
        gb = DEFAULT_MAX_GB
    if not math.isfinite(gb):
        gb = DEFAULT_MAX_GB
    return max(0, int(gb * 1024 ** 3))


def enforce_limit(path: str, stage: str) -> int:
    """Fail clearly at stage boundaries if temporary usage exceeded its cap."""
    used = directory_size(path)
    ceiling = max_bytes()
    if ceiling and used > ceiling:
        raise RuntimeError(
            f"Temporary processing files exceeded PROCESSING_TEMP_MAX_GB "
            f"during {stage} ({used / 1024**3:.2f} GiB used; "
            f"limit {ceiling / 1024**3:.2f} GiB). Increase the setting or "
            "process a shorter source."
        )
    return used
