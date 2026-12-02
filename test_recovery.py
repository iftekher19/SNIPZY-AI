import sys
sys.path.insert(0, "/tmp/pydeps")
import sys; sys.path.insert(0, "/app"); import app as app_mod

job_id = "test-job-gap-001"
print(f"{job_id} in jobs: {job_id in app_mod.jobs}")

app_mod._recover_jobs_from_disk()
print(f"After recovery, in jobs: {job_id in app_mod.jobs}")

if job_id in app_mod.jobs:
    job = app_mod.jobs[job_id]
    print(f"Status: {job.get('status')}")
    print(f"Output dir: {job.get('output_dir')}")
    clips = job.get("result", {}).get("clips", [])
    print(f"Clips: {len(clips)}")
    for c in clips:
        ri = c.get("render_index")
        st = c.get("approval_status")
        print(f"  render_index={ri}, approval_status={st}")
else:
    print("Job not recovered")
