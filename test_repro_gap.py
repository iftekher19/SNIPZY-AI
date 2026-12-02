import sys
sys.path.insert(0, "/app")
from fastapi.testclient import TestClient
import app as app_mod
import json, os, shutil

# Use a subdirectory of the actual output dir so the backend can see it
OUTPUT_DIR = "/app/output"
job_id = "test-job-gap-001"
job_dir = os.path.join(OUTPUT_DIR, job_id)
os.makedirs(job_dir, exist_ok=True)

# Create a metadata file with 3 clips where render_index differs from position
metadata = {
    "shorts": [
        {
            "render_index": 0,
            "approval_status": "PENDING",
            "title": "Clip 0",
            "description": "Desc 0",
            "video_url": f"/videos/{job_id}/test_clip_1.mp4",
            "duration": 30.0,
        },
        {
            "render_index": 2,  # Gap: this is at position 1 but render_index=2
            "approval_status": "PENDING",
            "title": "Clip 2",
            "description": "Desc 2",
            "video_url": f"/videos/{job_id}/test_clip_3.mp4",
            "duration": 30.0,
        },
        {
            "render_index": 3,  # Gap: this is at position 2 but render_index=3
            "approval_status": "PENDING",
            "title": "Clip 3",
            "description": "Desc 3",
            "video_url": f"/videos/{job_id}/test_clip_4.mp4",
            "duration": 30.0,
        },
    ]
}

metadata_path = os.path.join(job_dir, f"{job_id}_metadata.json")
with open(metadata_path, "w") as f:
    json.dump(metadata, f, indent=2)

# Create dummy clip files so _clips_actually_rendered finds them
for ri in [0, 2, 3]:
    clip_file = os.path.join(job_dir, f"{job_id}_clip_{ri + 1}.mp4")
    with open(clip_file, "wb") as f:
        f.write(b"dummy clip data")

print(f"Created test job {job_id} with gap:")
for i, c in enumerate(metadata["shorts"]):
    ri = c["render_index"]
    st = c["approval_status"]
    print(f"  [{i}] render_index={ri}, approval_status={st}")

client = TestClient(app_mod.app)

# Get clips from API (as frontend does)
resp = client.get(f"/api/clips/{job_id}")
print(f"\nGET /api/clips/{job_id}: {resp.status_code}")
if resp.status_code == 200:
    clips_data = resp.json().get("clips", [])
    print(f"API returned {len(clips_data)} clips:")
    for c in clips_data:
        ci = c.get("clip_index")
        ri = c.get("render_index")
        status = c.get("approval_status")
        print(f"  clip_index={ci}, render_index={ri}, approval_status={status}")
    
    # Try to approve each clip - using clip_index from the API response
    for clip in clips_data:
        ci = clip.get("clip_index")
        ri = clip.get("render_index")
        print(f"\n--- Approving clip with clip_index={ci}, render_index={ri} ---")
        put_resp = client.put(
            f"/api/clips/{job_id}/{ci}/approval",
            json={"status": "APPROVED"}
        )
        print(f"PUT status: {put_resp.status_code}")
        if put_resp.status_code != 200:
            print(f"FAILURE: {put_resp.text[:300]}")
        else:
            result = put_resp.json()
            rci = result["clip"].get("clip_index")
            print(f"SUCCESS: approved clip with clip_index={rci}")
else:
    print(f"Failed: {resp.status_code} - {resp.text[:200]}")

# Cleanup
shutil.rmtree(job_dir)
