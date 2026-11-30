# Streamer layout mode (facecam + gameplay)

Optional, per-job, **off by default**. An ordinary video keeps the exact
pipeline it had; only a job submitted with `streamer_layout_mode` on detects a
facecam and composes the 9:16 clips from it.

## Why a new layout instead of another flag on the old ones

The existing layouts answer different questions. TRACK follows a face through
one shot, GENERAL keeps a wide frame over a blurred bed, SCREENCAST stacks a
full-width screen over a presenter, INSET grows a webcam box out of a corner.
None of them can say *"this band is the camera, that band is the game"* — which
is what a streamer VOD needs, in three arrangements:

| Layout | Original | Output |
| --- | --- | --- |
| A | facecam band above (or below) the gameplay | camera band on top (~30-35%), game below |
| B | gameplay full frame, webcam composited in a corner | extracted camera above an unobstructed gameplay crop |
| C | facecam beside the gameplay (vertical split) | camera band on top, game below |
| D | none of the above / low confidence | **not applied**: normal framing, manual crop offered |

## Flow

```
POST /api/process (streamer_layout_mode=1, streamer_composition=auto|facecam_above|
                   facecam_overlay|side_by_side|manual, optional streamer_facecam /
                   streamer_content normalized regions, streamer_cam_ratio)
        │  app.py:_parse_streamer_options -> env
        ▼
main.py  (once per SOURCE, before the clip loop)
        streamer_layout.detect_and_save -> output/<job>/streamer_layout.json
        STREAMER_LAYOUT_FILE=<that path>
        ▼
main.py  (per clip)  reframe_v2.render
        strategies = ['STREAMER'] * scenes          (all scenes, one composition)
        streamer_compose.plan(...)  -> crop boxes + bands
        streamer_compose.filtergraph(...)           (two independent streams, vstack)
        ▼
existing caption / hook / delivery chain, unchanged
```

Detection runs **once per video**, and every clip reads the same JSON, so a
job pays for it once (about the cost of a handful of YOLO/MediaPipe frames).

## Detection (`streamer_layout.py`)

Sampled frames only (`STREAMER_SAMPLES`, default 20). Per frame: MediaPipe
faces at full resolution, YOLO person as the fallback when the face is too
small, and the strongest frame-wide horizontal / vertical discontinuity.

The class comes from three measurements over those samples:

1. **Subject stability.** A webcam is pinned to the same pixels; a presenter in
   a filmed room moves (`MAX_CENTRE_SPREAD`). This is what stops an ordinary
   talking head from becoming a facecam band.
2. **A stable seam.** A boundary between two pictures is a strong row (or
   column) difference that most samples agree on. Gameplay produces strong rows
   too, but they wander, so a seam only counts at `MIN_SEAM_SHARE` of samples.
3. **Where the subject sits relative to the seam.** That decides which side is
   the camera, and therefore top-vs-bottom and left-vs-right.

Face detection alone is not sufficient, by design: it gives a point, not the
window. For corner overlays, sampled frames search candidate rectangles around
each detected face and score visible support along all four edges. Face size
only limits the search; it does not set the rectangle. Candidate regions are
compared across frames and median-aggregated. When only a face-derived estimate
is available, or boundary support / temporal agreement is weak, the result is
marked `requires_manual_review` and cannot drive a render until the webcam and
gameplay rectangles are supplied by the user. The preview API exposes the
proposal and accepts normalized manual rectangles.

The previous approach expanded a face box by a fixed factor and assumed a
16:9 rectangle. That often cut off shoulders or included unrelated pixels
while still reporting high confidence. A strong full-height sidebar edge
could also be mistaken for a side-by-side webcam. The current method reduces
these errors but is not a learned webcam segmenter: soft borders, animated
overlays, multiple faces and layout changes can remain ambiguous. In those
cases the render refuses the proposal, falls back to normal framing, and keeps
the region available for manual review.

Real-world measurement currently covers one licensed upper-left overlay VOD
excerpt only. See the [evaluation report](streamer-detection-evaluation.md)
for ground truth, IoU, frame proposal variation, a rendered still and the
layout scenarios that remain unvalidated. No broad accuracy claim should be
inferred from that single clip.

## Composition (`streamer_compose.py`)

Normalized regions (0..1) survive any source resolution; the composer converts
them to even pixel crops and band heights for 1080x1920.

* **stacked** — camera band on top, game taking the rest. Both
  regions are scaled with `force_original_aspect_ratio=increase` and then
  centrally cropped: the region is *covered*, never stretched. A fixed-height
  band with a plain `scale` would squash a 16:9 webcam sideways, which is the
  bug this avoids.
* **corner overlay source** — the estimated camera rectangle is extracted for
  the top panel. The gameplay crop is selected outside that rectangle, so the
  original tiny webcam is not retained below. Pixels hidden beneath the webcam
  cannot be recovered.

Band heights: the detected camera band is used when it is inside 20-45% of the
height; the UI slider (`streamer_cam_ratio`) overrides it.

The composition is a filtergraph, so `reframe_v2.encode_scenes` renders it
through the normal per-scene encode (and the GPU renderer when it can), keeps
the source audio (`-map 1:a:0?`) and writes the usual `<clip>.layout.json`
sidecar. `streamer_compose.compose_clip` is the standalone path (one composed
file) used by tests; a source with no audio renders fine.

## Preview and manual control

`POST /api/streamer/detect` (a file, or `job_id` for a source already on disk)
returns the detection, a session id and a preview URL. Nothing is queued: it
samples frames and renders one still through the same graph the clips use.

`GET /api/streamer/preview/<session>?mode=…&cam_ratio=…&facecam=…&content=…`
returns that still as JPEG (no-store). Passing regions is the manual crop
adjustment; the dashboard sends the camera band the user set as
`streamer_facecam` with the complement as `streamer_content`.

`GET /api/streamer/layout/<job_id>` serves the detection a running or finished
job made, for the dashboard.

In the dashboard (`MediaInput.jsx`) the toggle sits under the output-format
selector, unchecked on every visit (it is deliberately not remembered), and
only shows the composition selector, the camera-size slider, the manual
top/height fields and the detect/preview button when ticked. A URL submission
is detected when the job starts, after the video is fetched; a file can be
previewed before submitting (up to `STREAMER_PREVIEW_MAX_MB`, default 1024 MB —
larger files are still analysed when the job runs).

## Settings

| Env | Default | Meaning |
| --- | --- | --- |
| `STREAMER_LAYOUT_MODE` | `0` | master switch (set by `/api/process`, never by hand) |
| `STREAMER_COMPOSITION` | `auto` | composition chosen for the job |
| `STREAMER_CAM_RATIO` | from detection | camera band share of the frame height |
| `STREAMER_FACECAM` / `STREAMER_CONTENT` | unset | manual normalized regions (JSON) |
| `STREAMER_LAYOUT_FILE` | job dir | cached detection every clip reads |
| `STREAMER_SAMPLES` | `20` | frames analysed per source |
| `STREAMER_MIN_CONFIDENCE` | `0.55` | below this, auto is refused |
| `STREAMER_PERSON_DETECTION` | `1` | YOLO fallback when the face is too small |
| `STREAMER_PREVIEW_MAX_MB` | `1024` | largest file the pre-submit preview accepts |

## Tests

* `tests/test_streamer_layout.py` — the four layouts, no face, several faces, a
  layout that changes mid-video, a filmed presenter, seam detection, region
  validation.
* `tests/test_streamer_compose.py` — band arithmetic, crops inside the source,
  odd dimensions, ratio clamping, overlay-source exclusion, graph has no stretch scale,
  `DetectionUnusable`, env parsing, and real ffmpeg encodes (1080x1920 H.264,
  with and without an audio track, plus a still preview).
* `tests/test_streamer_api.py` — request parsing, OFF sends no env, ON sends the
  whole configuration, a bad composition is a 400 with no job created,
  detection is never called when off, low confidence falls back, and the
  detect/preview/layout endpoints.
