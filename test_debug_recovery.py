import sys
sys.path.insert(0, "/app")
import json, os, glob

OUTPUT_DIR = "/app/output"
job_id = "test-job-gap-001"
job_dir = os.path.join(OUTPUT_DIR, job_id)

print(f"Job dir exists: {os.path.isdir(job_dir)}")
print(f"Metadata files: {glob.glob(os.path.join(job_dir, '*_metadata.json'))}")

# Simulate _job_view_from_disk
job_path = os.path.join(OUTPUT_DIR, job_id)
print(f"\n_job_view_from_disk simulation:")
print(f"  job_path: {job_path}")
print(f"  isdir: {os.path.isdir(job_path)}")

# Check manifest
manifest_path = os.path.join(job_path, "manifest.json")  # or whatever _read_manifest expects
print(f"  manifest exists: {os.path.exists(manifest_path)}")

# Check for metadata
meta_files = glob.glob(os.path.join(job_path, "*_metadata.json"))
print(f"  metadata files: {meta_files}")

if meta_files:
    print("  -> Would call _recover_jobs_from_disk()")
    # Actually call it
    from app import _recover_jobs_from_disk, jobs
    print(f"  Before recovery, job in jobs: {job_id in jobs}")
    _recover_jobs_from_disk()
    print(f"  After recovery, job in jobs: {job_id in jobs}")
    if job_id in jobs:
        print(f"  Recovered job status: {jobs[job_id].get('status')}")
        print(f"  Recovered job clips: {len(jobs[job_id].get('result', {}).get('clips', []))}")
