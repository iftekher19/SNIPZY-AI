# Streamer webcam detection evaluation

## Scope and root cause

The earlier corner-camera path expanded a detected face by a fixed multiplier and assumed a 16:9 webcam. A face box identifies the head, not the camera panel, so that estimate could exclude shoulders or include game pixels while retaining high confidence. Strong game/sidebar seams could also win classification as side-by-side layout.

The current detector searches variable-size rectangles containing the face and scores edge support on all four sides, then aggregates agreeing candidates across sampled frames. Face-only estimates are explicitly proposals. `requires_manual_review` now blocks the composer until both normalized webcam and gameplay regions are confirmed. The existing FFmpeg composition graph remains in place.

## Real source and annotation

One real VOD excerpt was obtained from the PeerTube recording “A.E.S. tournament - Blockleague | Minetest” by opensource_gaming (franzopow). The source page says the recording and derivative edits are shared under CC BY-SA 4.0: [source and license statement](https://moltum.io/demo?lang=en); [license deed](https://creativecommons.org/licenses/by-sa/4.0/). The excerpt is about 12 seconds around 54:10, decoded as 640×360. No other real VOD layout was available for this run.

One manual ground-truth rectangle was annotated from the stable webcam border: pixel `x=6, y=5, width=102, height=86` (normalized `x=.009375, y=.013889, width=.159375, height=.238889`). The same panel position is visibly stable across the 20-frame contact sheet. Only one region annotation exists; this is not a diverse benchmark dataset.

- [Original sampled frame](../../output/.streamer_eval/minetest-frame2.png)
- [Manual ground-truth rectangle](../../output/.streamer_eval/ground-truth-annotated.jpg)
- [20-frame contact sheet](../../output/.streamer_eval/contact-sheet.jpg)
- [Rendered 1080×1920 composition](../../output/.streamer_eval/composed.jpg)
- [Eight-second composed H.264/AAC video](../../output/.streamer_eval/composed-video.mp4)
- [Frame extracted from the encoded video](../../output/.streamer_eval/composed-video-frame.jpg)

## Results

| Measure | Result | Meaning |
|---|---:|---|
| Final aggregated rectangle IoU | **0.874** | Above the 0.85 target for this one clearly bounded upper-left overlay |
| Final clip-level detection | 1/1 TP at IoU ≥ 0.85 | One annotated positive sample only |
| Clip-level precision / recall | 1.00 / 1.00 | Descriptive only; one sample cannot establish general performance |
| Candidate boxes | 16/20 sampled frames | Four samples had no rectangle proposal |
| Candidate-box precision at IoU ≥ 0.85 | 4/16 = **0.25** | Many per-frame proposals are not accurate enough individually |
| Candidate-box recall at IoU ≥ 0.85 | 4/20 = **0.20** | Frame-level boxes are unstable despite a good median result |
| Candidate IoU vs final aggregated box | median **0.933**; 13/16 ≥ 0.75 | Shows aggregation agreement, not ground-truth accuracy |
| False-positive rate | **Not measurable** | No negative real VODs were annotated |
| Clip-level false-negative rate | 0/1 for this sample | Not a population estimate; no negative sample for FPR |

The detector returned `facecam_overlay`, 20/20 face coverage, boundary confidence 0.829, temporal stability 0.882, and `requires_manual_review=false`. The real render still was visually inspected: the top panel contains the enlarged streamer and shoulders, the bottom panel is gameplay cropped beyond the original sidebar/webcam, and the output is 1080×1920. An eight-second source excerpt was also rendered to H.264/AAC. `ffprobe` reported 1080-by-1920 H.264 video (8.000 s) and one AAC audio stream (8.000 s); video starts at 0.066 s and audio at 0.000 s, preserving the source's initial timestamp offset (input video starts at 0.051 s). The encoded frame was inspected and shows the same two independent panels. This confirms one real example; it does not validate other positions, sizes, ratios, or transitions.

## Requested scenario coverage

| Scenario | Real-footage validation |
|---|---|
| Facecam above gameplay | Not available |
| Bottom-left overlay | Not available |
| Top-left overlay | **Tested once** (this report) |
| Bottom-right overlay | Not available |
| Top-right overlay | Not available |
| Different webcam sizes | Not validated across separate sources |
| Different webcam aspect ratios | Not validated across separate sources |
| Webcam position change | Not available |
| Multiple faces inside webcam | Not available |
| Gameplay without webcam | No real negative sample; synthetic/unit coverage only |

Therefore no multi-layout real-world accuracy claim is made. At the required IoU threshold the per-frame proposals also fall well short of reliable tracking, even though their median produces one good clip-level rectangle. More licensed annotated footage is needed before asserting robust real-world detection.

## Regression verification

The focused detection, composition and API suite passed after the confidence gate and manual rectangle controls: **62 passed**. Full repository suite: **2,673 passed, 49 failed, 43 skipped**. None of the reported failures were in streamer detection, streamer composition, streamer API, or the existing clip/reframe tests; failures span unrelated areas including subtitle presets, cloud-import audit, clip-floor mocking, deployment recovery, FFmpeg wrapper, live-stream probing, NVENC slots, transcription, and YouTube account tests. The current worktree has other uncommitted changes, so those failures cannot be attributed to this patch. `npx eslint src/components/MediaInput.jsx` passed; `npx vite build` exited 0 with existing environment/chunk-size warnings.
