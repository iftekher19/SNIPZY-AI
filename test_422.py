import sys
sys.path.insert(0, "/app")
import app as app_mod
from fastapi.testclient import TestClient
import json, os, glob

client = TestClient(app_mod.app)

# Use a real job that is in memory (recovered from disk)
job_id = None
for d in glob.glob("/app/output/*"):
    if not os.path.isdir(d):
        continue
    job_dir = os.path.basename(d)
    if job_dir in app_mod.jobs:
        job_id = job_dir
        break

if not job_id:
    app_mod._recover_jobs_from_disk()
    for jid in app_mod.jobs:
        if glob.glob(os.path.join("/app/output", jid, "*_metadata.json")):
            job_id = jid
            break

if not job_id:
    print("No job found")
    sys.exit(0)

print(f"Using job {job_id}")

get_resp = client.get(f"/api/clips/{job_id}")
print(f"GET -> {get_resp.status_code}")
if get_resp.status_code != 200:
    print(get_resp.text[:200])
    sys.exit(0)

clips_data = get_resp.json().get("clips", [])
print(f"Clips: {len(clips_data)}")
for c in clips_data[:3]:
    ci = c.get("clip_index")
    ri = c.get("render_index")
    print(f"  clip_index={ci} render_index={ri}")

if clips_data:
    clip = clips_data[0]
    ci = clip.get("clip_index")
    
    print(f"\n1. Approve with clip_index={ci} (valid)")
    put_resp = client.put(f"/api/clips/{job_id}/{ci}/approval", json={"status": "APPROVED"})
    print(f"   -> {put_resp.status_code}")
    if put_resp.status_code != 200:
        print(f"   BODY: {put_resp.text[:200]}")
    
    print(f"\n2. Approve with clip_index=invalid (should be 422)")
    put_resp = client.put(f"/api/clips/{job_id}/invalid/approval", json={"status": "APPROVED"})
    print(f"   -> {put_resp.status_code}")
    print(f"   BODY: {put_resp.text[:300]}")
    body = json.loads(put_resp.text)
    detail = body.get("detail")
    print(f"   detail type: {type(detail)}")
    print(f"   detail is string: {isinstance(detail, str)}")
    
    print(f"\n3. Reject with clip_index={ci} (valid)")
    put_resp = client.put(f"/api/clips/{job_id}/{ci}/approval", json={"status": "REJECTED"})
    print(f"   -> {put_resp.status_code}")
    if put_resp.status_code != 200:
        print(f"   BODY: {put_resp.text[:200]}")
