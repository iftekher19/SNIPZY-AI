"""The source download reports how far it is, instead of one frozen label.

A 559 MB 1080p source takes ~10 minutes on this host's ~9 Mbps line
(28-nov-2026) and the dashboard had no way to tell that from a hung job: the
stage label was the only output, because yt-dlp's own progress lines are
suppressed to keep the job log readable. main.py now prints PIPELINE_PROGRESS
with a percentage, app.py stores it in the job state the dashboard already
polls, and keeps the marker out of the user's log.
"""
import io

import pytest

import job_state

app = pytest.importorskip("app")


def _feed(job_id, *lines):
    """Run enqueue_output over these stdout lines, as the log thread would."""
    stream = io.BytesIO(b"".join(line.encode("utf-8") + b"\n" for line in lines))
    app.enqueue_output(stream, job_id)


@pytest.fixture
def job(tmp_path):
    job_id = "test-download-progress"
    app.jobs[job_id] = {"logs": [], "output_dir": str(tmp_path)}
    job_state.initialize(str(tmp_path), job_id)
    yield job_id, tmp_path
    app.jobs.pop(job_id, None)


def test_records_the_percentage_for_the_status_poll(job):
    job_id, path = job
    _feed(job_id, 'PIPELINE_PROGRESS {"stage":"youtube_download","percent":42}')

    state = job_state.read(str(path))
    assert state["progress"]["stage"] == "youtube_download"
    assert state["progress"]["percent"] == 42
    # The poller reads the snapshot app.py already keeps on the job.
    assert app.jobs[job_id]["pipeline_state"]["progress"]["percent"] == 42


def test_the_marker_never_reaches_the_user_log(job):
    job_id, path = job
    _feed(job_id,
          "📥 Download attempt: direct",
          'PIPELINE_PROGRESS {"stage":"youtube_download","percent":7}')
    assert app.jobs[job_id]["logs"] == ["📥 Download attempt: direct"]


def test_a_malformed_or_out_of_range_reading_is_ignored(job):
    job_id, path = job
    _feed(job_id,
          "PIPELINE_PROGRESS not-json",
          'PIPELINE_PROGRESS {"stage":"youtube_download","percent":420}',
          "PIPELINE_PROGRESS {}")
    # Clamped, not dropped: a real reading must never leave a stage at 420%.
    assert job_state.read(str(path))["progress"]["percent"] == 100


def test_an_unknown_job_does_not_raise():
    _feed("no-such-job", 'PIPELINE_PROGRESS {"stage":"youtube_download","percent":3}')


def test_main_reports_progress_from_the_download_hook():
    """The bytes are already in the hook; nothing extra may poll the network."""
    source = open("main.py", encoding="utf-8").read()
    assert 'print("PIPELINE_PROGRESS "' in source
    assert '_report_download_progress(_dl_progress["done"], stream_total)' in source
