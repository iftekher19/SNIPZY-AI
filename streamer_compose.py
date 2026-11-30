"""FFmpeg composition for a detected streamer layout.

`streamer_layout` answers "where are the facecam and the game"; this module
turns that answer into a 1080x1920 picture, and nothing else. It owns three
things:

  * PLAN — normalized regions (or a detection) become pixel crop boxes and band
    heights. Every crop is scaled with ``force_original_aspect_ratio=increase``
    followed by a centred ``crop``, so a region is COVERED, never stretched.
  * GRAPH - a filtergraph that splits the source into two independently cropped
    streams and stacks the facecam above gameplay.
  * RENDER — a still (the dashboard preview) and a standalone clip encode.

Why a separate module from reframe_v2: the renderer needs one string per scene,
while the dashboard needs the same geometry to preview and to adjust by hand.
Keeping the math here means the preview a user approves is produced by the same
code that renders the clips.

The graph only handles video. Audio is mapped from the source by the caller
(``reframe_v2.encode_scenes`` maps ``1:a:0?``, which is a no-op on a silent
source); ``compose_clip`` below does the same for standalone use.
"""
import json
import os
import subprocess

from ffmpeg_utils import QUALITY_FAST, video_encode_args

MODES = ("auto", "facecam_above", "facecam_overlay", "side_by_side", "manual")

MODE_LABELS = {
    "auto": "Auto detect",
    "facecam_above": "Facecam above gameplay",
    "facecam_overlay": "Corner facecam in source",
    "side_by_side": "Side-by-side",
    "manual": "Manual crop",
}

# Share of the output height the camera band takes. The task's figure is 30-35%
# for a stacked streamer layout; the detection's own band wins when it is inside
# these bounds, so a 40% camera band is not silently shrunk to a third.
DEFAULT_CAM_RATIO = 0.33
MIN_CAM_RATIO = 0.20
MAX_CAM_RATIO = 0.45

# A crop smaller than this (fraction of the source) is a typo, not a region.
MIN_REGION = 0.05

# Which detection layouts the auto mode knows how to compose.
AUTO_LAYOUT_MODE = {
    "facecam_top_gameplay_bottom": "facecam_above",
    "facecam_bottom_gameplay_top": "facecam_above",
    # An overlay describes the SOURCE layout. The requested OUTPUT is still a
    # facecam panel over a separate gameplay panel; it must never put the small
    # original webcam back over the game.
    "facecam_overlay": "facecam_above",
    "side_by_side": "side_by_side",
}


class DetectionUnusable(ValueError):
    """No region can be composed with confidence; the caller must not guess.

    Raised by ``auto`` mode when the detection is unknown or below the
    confidence bar. reframe_v2 catches it and renders the clip through its
    normal layouts instead of forcing a streamer composition on a video where
    the facecam was never found.
    """


# --- environment -------------------------------------------------------------

def _json_env(name):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def job_config():
    """The per-job settings, from the env app.py hands the pipeline.

    ``STREAMER_LAYOUT_MODE=1`` is the only switch: without it every other value
    is ignored and the normal pipeline runs untouched.
    """
    enabled = os.environ.get("STREAMER_LAYOUT_MODE", "0").strip().lower() in (
        "1", "true", "yes", "on")
    mode = os.environ.get("STREAMER_COMPOSITION", "auto").strip().lower()
    if mode not in MODES:
        mode = "auto"
    ratio = os.environ.get("STREAMER_CAM_RATIO", "").strip()
    try:
        ratio = float(ratio) if ratio else None
    except ValueError:
        ratio = None
    return {
        "enabled": enabled,
        "composition": mode,
        "facecam": _json_env("STREAMER_FACECAM"),
        "content": _json_env("STREAMER_CONTENT"),
        "cam_ratio": ratio,
        "layout_file": os.environ.get("STREAMER_LAYOUT_FILE", "").strip() or None,
    }


# --- geometry ----------------------------------------------------------------

def _even(value, minimum=2):
    value = int(round(value))
    return max(minimum, value - value % 2)


def _region_px(region, orig_w, orig_h):
    """Normalized region -> even pixel crop box inside the source."""
    x = max(0.0, min(float(region["x"]), 1.0))
    y = max(0.0, min(float(region["y"]), 1.0))
    w = max(MIN_REGION, min(float(region["width"]), 1.0 - x))
    h = max(MIN_REGION, min(float(region["height"]), 1.0 - y))
    px, py = int(round(x * orig_w)), int(round(y * orig_h))
    max_w = orig_w - orig_w % 2
    max_h = orig_h - orig_h % 2
    pw = min(_even(w * orig_w), max_w)
    ph = min(_even(h * orig_h), max_h)
    px = max(0, min(px, orig_w - pw))
    py = max(0, min(py, orig_h - ph))
    return {"x": px - px % 2, "y": py - py % 2, "w": pw, "h": ph}


def _clamp_ratio(value, default=DEFAULT_CAM_RATIO):
    try:
        value = float(value)
    except (TypeError, ValueError):
        value = default
    return max(MIN_CAM_RATIO, min(MAX_CAM_RATIO, value))


def resolve_mode(detection, mode="auto"):
    """The composition mode to render, or raise DetectionUnusable.

    ``auto`` follows the detection. An explicit mode wins over it, because the
    user asked for it: the four modes are the answer to a detector that got the
    layout wrong, and refusing them would make the control useless.
    """
    mode = (mode or "auto").strip().lower()
    if mode not in MODES:
        mode = "auto"
    if mode != "auto":
        return mode
    layout = (detection or {}).get("layout")
    resolved = AUTO_LAYOUT_MODE.get(layout)
    if not resolved:
        raise DetectionUnusable(
            (detection or {}).get("reason") or "no streamer layout detected")
    return resolved


def plan(detection, orig_w, orig_h, out_w=1080, out_h=1920, mode="auto",
         facecam=None, content=None, cam_ratio=None):
    """Crop boxes and band heights for one composition.

    ``facecam`` / ``content`` are normalized regions that override the
    detection: that is the manual adjustment control, and also what makes
    ``mode='manual'`` possible without any detection at all.
    """
    detection = detection or {}
    if detection.get("requires_manual_review") and not (facecam and content):
        raise DetectionUnusable(
            "the proposed webcam rectangle needs review; confirm webcam and gameplay regions")
    resolved = resolve_mode(detection, mode)
    # Auto follows the detected arrangement; an explicitly chosen mode means
    # the camera band goes on top (the task's Layout A ordering).
    # Source orientation is independent of the deliverable: streamer mode
    # always places the extracted camera in the top panel.
    cam_first = True

    cam_region = facecam or detection.get("facecam")
    content_region = content or detection.get("main_content")
    if (not content and (detection.get("layout") == "facecam_overlay"
                         or resolved == "facecam_overlay")
            and cam_region):
        content_region = _gameplay_region_avoiding_facecam(
            cam_region, orig_w, orig_h, out_w, out_h, cam_ratio)
    if not cam_region or not content_region:
        raise DetectionUnusable("facecam and main content regions are required")
    return _stacked_plan(detection, cam_region, content_region, orig_w, orig_h,
                         out_w, out_h, cam_ratio, cam_first, "facecam_above")


def _gameplay_region_avoiding_facecam(facecam, orig_w, orig_h, out_w, out_h,
                                      cam_ratio):
    """Pick the largest useful source rectangle that excludes an overlay cam.

    The source pixels underneath a composited webcam are already lost. For a
    corner camera, retain the adjacent full-height or full-width gameplay area
    with the greatest visible area at the bottom panel's target aspect ratio.
    This deliberately crops the game around the obstruction instead of
    pretending the obscured pixels can be reconstructed.
    """
    x = max(0.0, min(float(facecam.get("x", 0)), 1.0))
    y = max(0.0, min(float(facecam.get("y", 0)), 1.0))
    w = max(0.0, min(float(facecam.get("width", 0)), 1.0 - x))
    h = max(0.0, min(float(facecam.get("height", 0)), 1.0 - y))
    if w <= 0 or h <= 0:
        return {"x": 0.0, "y": 0.0, "width": 1.0, "height": 1.0}

    # Expand the estimated window slightly so a soft border or imperfect face
    # box does not leak a sliver of the original webcam into gameplay.
    pad_x, pad_y = w * 0.06, h * 0.06
    left, top = max(0.0, x - pad_x), max(0.0, y - pad_y)
    right, bottom = min(1.0, x + w + pad_x), min(1.0, y + h + pad_y)
    candidates = []
    if left > 0:
        candidates.append((0.0, 0.0, left, 1.0))
    if right < 1:
        candidates.append((right, 0.0, 1.0 - right, 1.0))
    if top > 0:
        candidates.append((0.0, 0.0, 1.0, top))
    if bottom < 1:
        candidates.append((0.0, bottom, 1.0, 1.0 - bottom))
    if not candidates:
        raise DetectionUnusable("overlay facecam leaves no unobstructed gameplay crop")

    ratio = _clamp_ratio(cam_ratio)
    target_aspect = out_w / float(max(2, out_h - _even(out_h * ratio)))

    def visible_area(region):
        _rx, _ry, rw, rh = region
        source_w, source_h = rw * orig_w, rh * orig_h
        # Area remaining after the same centered cover crop the renderer uses.
        kept_w = min(source_w, source_h * target_aspect)
        kept_h = min(source_h, source_w / target_aspect)
        return kept_w * kept_h

    rx, ry, rw, rh = max(candidates, key=visible_area)
    return {"x": round(rx, 4), "y": round(ry, 4),
            "width": round(rw, 4), "height": round(rh, 4)}


def _stacked_plan(detection, cam_region, content_region, orig_w, orig_h,
                  out_w, out_h, cam_ratio, cam_first, mode_id=None):
    detected_ratio = None
    try:
        if detection.get("layout") != "facecam_overlay":
            detected_ratio = float((detection.get("facecam") or {}).get("height"))
    except (TypeError, ValueError):
        detected_ratio = None
    ratio = _clamp_ratio(cam_ratio if cam_ratio else detected_ratio)
    cam_h = _even(out_h * ratio)
    if cam_h > out_h - 120:
        cam_h = _even(out_h * DEFAULT_CAM_RATIO)
    content_h = _even(out_h - cam_h)

    return {
        "mode": mode_id or "facecam_above",
        "label": "Facecam above gameplay" if cam_first else "Facecam below gameplay",
        "arrangement": "stacked",
        "cam_first": bool(cam_first),
        "facecam": cam_region,
        "content": content_region,
        "crops": {
            "facecam": _region_px(cam_region, orig_w, orig_h),
            "content": _region_px(content_region, orig_w, orig_h),
        },
        "bands": {"facecam_h": cam_h, "content_h": content_h},
        "out": (out_w, out_h),
        "layout": detection.get("layout"),
        "confidence": detection.get("confidence"),
    }


# --- filtergraphs ------------------------------------------------------------

def _cover(label, crop, width, height):
    """A region scaled to cover width x height without distortion.

    The final crop MUST be centred (no x/y): the scaled region is wider than
    the band, and cropping from 0:0 took the left edge of the webcam strip —
    on a real streamer that is the wall beside their head, not the face
    (caught in a visual check of a composed clip, 29-nov-2026).
    """
    return (f"[{label}]crop=w={crop['w']}:h={crop['h']}:x={crop['x']}:y={crop['y']},"
            f"scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height}")


def filtergraph(p, audio_optional=True):
    """The -filter_complex graph producing ``[v]`` for a plan.

    ``audio_optional`` is documentation for the caller (the graph never touches
    audio); encode_scenes maps the source audio with ``1:a:0?``.
    """
    out_w, out_h = p["out"]
    cam_h = p["bands"]["facecam_h"]
    content_h = p["bands"]["content_h"]
    cam = _cover("ca", p["crops"]["facecam"], out_w, cam_h)
    game = _cover("ga", p["crops"]["content"], out_w, content_h)
    # vstack keeps the source timeline: both halves are decoded from the same
    # input, so playback stays in sync and the audio is mapped later from [0:a].
    if p["cam_first"]:
        return (
            "[0:v]split=2[ca][ga];"
            + cam + "[cam];"
            + game + "[game];"
            + "[cam][game]vstack=inputs=2,pad="
            f"{out_w}:{out_h}:0:0,setsar=1[v]"
        )
    return (
        "[0:v]split=2[ca][ga];"
        + cam + "[cam];"
        + game + "[game];"
        + "[game][cam]vstack=inputs=2,pad="
        f"{out_w}:{out_h}:0:0,setsar=1[v]"
    )


# --- rendering ---------------------------------------------------------------

def _run(cmd, timeout=900):
    result = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                            timeout=timeout)
    if result.returncode != 0:
        tail = (result.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        raise RuntimeError(f"ffmpeg failed ({result.returncode}): "
                           f"{tail[-1] if tail else 'no stderr'}")
    return result


def render_still(video_path, p, output_path, at_seconds=0.0):
    """Write one frame of the composition as a JPEG (the dashboard preview)."""
    seconds = max(0.0, float(at_seconds or 0.0))
    _run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{seconds:.3f}",
          "-i", video_path, "-filter_complex", filtergraph(p), "-map", "[v]",
          "-frames:v", "1", "-q:v", "3", output_path])
    return output_path


def compose_clip(video_path, output_path, p, start=0.0, duration=None,
                 encode_quality=QUALITY_FAST):
    """Standalone encode of a composed stretch, with the source's audio.

    Not on the job path (reframe_v2 renders the composition per scene so the
    clip's audio and captions keep working); this is what a caller that only
    wants "one composed video" uses, and what the tests exercise. A source with
    no audio track renders fine: ``-map 0:a?`` is optional.
    """
    cmd = ["ffmpeg", "-y", "-loglevel", "error",
           "-ss", f"{max(0.0, float(start or 0.0)):.3f}"]
    if duration:
        cmd += ["-t", f"{max(0.05, float(duration)):.3f}"]
    cmd += ["-i", video_path, "-filter_complex", filtergraph(p), "-map", "[v]",
            "-map", "0:a?", *video_encode_args(encode_quality),
            "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
            output_path]
    _run(cmd)
    return output_path
