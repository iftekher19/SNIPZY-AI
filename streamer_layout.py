"""STREAMER layout: find the facecam and the gameplay, then split the frame.

A streamer VOD is two pictures cut into one: the webcam and the game. The
layouts this repo already has answer a different question. TRACK follows a face
through a single shot, GENERAL keeps a wide frame over a blurred bed,
SCREENCAST stacks a full-width screen over a presenter, INSET grows a webcam
box out of a corner. None of them can say "this band is the camera, that band is
the game" for the three arrangements streamers actually record in:

  A. facecam band above (or below) the gameplay      -> stacked
  B. gameplay full frame, webcam composited in a corner -> overlay panel
  C. facecam and gameplay side by side (vertical split) -> stacked

What decides the class is geometry measured over samples, not one frame:

  * the SUBJECT (face, or the person YOLO finds when the face is too small)
    has to stay put: a webcam is pinned to the same pixels, a person in a room
    moves. `MAX_CENTRE_SPREAD` is what a presenter in a filmed room fails.
  * the BOUNDARY between the two pictures is a full-width (or full-height)
    line that does not move: `seam_row` / `seam_col` are the strongest
    frame-wide discontinuities, and a seam only counts when most samples agree
    on where it is. Gameplay alone produces busy rows too, but they move.
  * WHERE the subject sits relative to that seam says which side is the camera.

Face detection alone is explicitly not enough (the task says so, and it is also
true): a face tells you where a person is, not how big the camera window is. The
window comes from the seam when there is one, and from the subject's own
stability and position for an overlay. When neither is convincing the answer is
`unknown` with a confidence below the bar, and the caller must not force a
streamer composition on the video - it renders through the normal pipeline
instead (reframe_v2 does exactly that).

The public result is the JSON shape the API and the dashboard share:
``{layout, confidence, facecam, main_content, ...}`` in normalized coordinates
(0..1 of the source), so it survives a re-encode at any resolution.
"""
import json
import os

ENABLED = os.environ.get("STREAMER_LAYOUT_MODE", "0") == "1"

# Frames analysed per source. Twenty is enough to agree on a seam and a subject
# (the existing detectors use 5-24 for the same job) and costs a few seconds on
# a 4-core CPU, once per video, never per clip.
SAMPLES = max(4, int(os.environ.get("STREAMER_SAMPLES", "20")))

# Below this the detection is not applied automatically: a wrong crop of a
# streamer's face is worse than the normal pipeline's framing.
MIN_CONFIDENCE = float(os.environ.get("STREAMER_MIN_CONFIDENCE", "0.55"))

# A face this wide (fraction of frame width) is usable as the subject. Smaller
# is a photo on a wall, a thumbnail in a HUD or noise.
MIN_FACE_WIDTH = 0.03

# A person box this tall (fraction of frame height) is not a webcam subject:
# on a streamer's cam inset the person is a head and shoulders.
MAX_SUBJECT_HEIGHT = 0.75

# Share of the samples that must show the subject at all. A cutaway, a
# full-screen map or a menu with no cam is normal in a VOD, so this is lenient:
# one subject in two frames is still "this video has a facecam".
MIN_COVERAGE = 0.45

# Spread of the subject's centre between samples, as a fraction of the frame.
# Measured intuition from camera_inset (a real inset moved 3-11px, a presenter
# 316px); this is deliberately looser because a streamer leans and bobs.
MAX_CENTRE_SPREAD = 0.06

# Overlay (Layout B): the subject is small, off-centre, stable and there is no
# stable frame-wide seam - the game fills the frame behind it.
OVERLAY_MAX_WIDTH = 0.40
OVERLAY_MIN_OFFSET = 0.16      # horizontal distance from centre
OVERLAY_MIN_VERTICAL_OFFSET = 0.20
OVERLAY_FACE_WIDTHS = 3.0      # a webcam frames head and shoulders
OVERLAY_ASPECT = 16 / 9.0
OVERLAY_AUTO_CONFIDENCE = 0.75
OVERLAY_MIN_BOUNDARY = 0.62
OVERLAY_MIN_STABILITY = 0.70

# A seam is a boundary this many times stronger than the frame's median
# row-to-row (or column-to-column) difference.
MIN_SEAM_STRENGTH = 2.0
# Share of samples that must agree on the seam's position.
MIN_SEAM_SHARE = 0.6

# A picture border spans the frame; the top edge of a webcam PANEL or a HUD
# strip spans only its own width. Measured as the share of columns (rows, for a
# vertical seam) whose difference at that boundary clears a grey-level floor.
MIN_SEAM_SPAN = 0.55
SPAN_LEVEL = 10
# Tolerance for "the same seam", as a fraction of the dimension.
SEAM_TOLERANCE = 0.025

# Bands outside this are not a camera band: either a sliver or most of the
# frame (a full-screen game with a face in it).
MIN_BAND = 0.12
MAX_BAND = 0.58

# Share of subject samples that must fall on one side of the seam. A subject
# crossing the boundary means the seam is not a camera border.
MIN_SIDE_SHARE = 0.8

# Multiple persistent faces (a co-stream, a couch) are noted but not fatal: the
# biggest face is still the subject, and the confidence is discounted.
MULTI_FACE_PENALTY = 0.85

LAYOUTS = (
    "facecam_top_gameplay_bottom",
    "facecam_bottom_gameplay_top",
    "facecam_overlay",
    "side_by_side",
    "unknown",
)

# Roughly what each layout means for the composer, in one user-facing sentence.
LAYOUT_HINTS = {
    "facecam_top_gameplay_bottom": "Facecam above the gameplay",
    "facecam_bottom_gameplay_top": "Facecam below the gameplay",
    "facecam_overlay": "Gameplay full frame with the facecam in a corner",
    "side_by_side": "Facecam beside the gameplay",
    "unknown": "Could not find a facecam and gameplay split",
}


# --- small numeric helpers ----------------------------------------------------

def _even(value):
    value = int(round(value))
    return max(2, value - value % 2)


def _clamp(value, low=0.0, high=1.0):
    return max(low, min(high, float(value)))


def rect(x, y, w, h):
    """A normalized region, clamped and with even-free floats (0..1)."""
    x, y = _clamp(x), _clamp(y)
    w, h = _clamp(w, 0.0, 1.0 - x), _clamp(h, 0.0, 1.0 - y)
    return {"x": round(x, 4), "y": round(y, 4),
            "width": round(w, 4), "height": round(h, 4)}


def validate_region(value, name="region"):
    """A user-supplied region dict, clamped; raises ValueError when unusable.

    Accepts ``width``/``height`` or ``w``/``h`` so the dashboard can send the
    same shape the detection returns. Tiny regions are refused: a 2% strip is
    a typo, and rendering it would produce an unreadable panel.
    """
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object with x, y, width, height")
    try:
        w = float(value.get("width", value.get("w")))
        h = float(value.get("height", value.get("h")))
        x = float(value.get("x", 0.0))
        y = float(value.get("y", 0.0))
    except (TypeError, ValueError):
        raise ValueError(f"{name} needs numeric x, y, width and height")
    if not all(map(_finite, (x, y, w, h))):
        raise ValueError(f"{name} must be finite numbers")
    if w <= 0 or h <= 0:
        raise ValueError(f"{name} width and height must be positive")
    x, y = _clamp(x), _clamp(y)
    w, h = min(w, 1.0 - x), min(h, 1.0 - y)
    if w < 0.05 or h < 0.05:
        raise ValueError(f"{name} is too small to render (minimum 5% of the frame)")
    return rect(x, y, w, h)


def _finite(value):
    try:
        return float(value) == float(value) and abs(float(value)) != float("inf")
    except (TypeError, ValueError):
        return False


def _median_and_spread(values):
    """(median, median absolute deviation) of a list of numbers."""
    if not values:
        return 0.0, 0.0
    ordered = sorted(values)
    mid = len(ordered) // 2
    median = (ordered[mid] if len(ordered) % 2
              else (ordered[mid - 1] + ordered[mid]) / 2.0)
    deviations = sorted(abs(v - median) for v in values)
    dev_mid = len(deviations) // 2
    spread = (deviations[dev_mid] if len(deviations) % 2
              else (deviations[dev_mid - 1] + deviations[dev_mid]) / 2.0)
    return median, spread


def _box_usable(box, frame_w, frame_h):
    """A detection worth treating as the streamer."""
    try:
        _x, _y, w, h = [float(v) for v in box[:4]]
    except (TypeError, ValueError):
        return False
    return (w >= MIN_FACE_WIDTH * frame_w and 0 < h <= MAX_SUBJECT_HEIGHT * frame_h
            and w < frame_w * 0.98)


def _trim_person(box, frame_h):
    """YOLO's upper body: keep it, but refuse a person filling the frame."""
    if not box:
        return None
    try:
        _x, _y, w, h = [float(v) for v in box[:4]]
    except (TypeError, ValueError):
        return None
    if h > frame_h * 0.9 or w <= 0:
        return None
    return [box[0], box[1], w, h]


def _unknown(reason, confidence=0.0, **extra):
    out = {
        "layout": "unknown",
        "confidence": round(float(confidence), 3),
        "facecam": None,
        "main_content": None,
        "reason": reason,
        "hint": LAYOUT_HINTS["unknown"],
    }
    out.update(extra)
    return out


# --- seam detection -----------------------------------------------------------

def seam_lines(frame, top=3):
    """The strongest frame-wide boundaries of one frame, best first.

    A stacked streamer layout is two pictures: the border between them is a
    full-width line, so the ROW-MEAN of the vertical gradient spikes there while
    ordinary gameplay detail (which is strong at edges but sparse) does not.
    Returns ``(rows, cols)``, each a list of ``{"pos", "strength"}`` in frame
    fractions and multiples of the median gradient.

    More than one candidate per axis on purpose: gameplay can hold an edge that
    is stronger than the camera border (a HUD divider, a split-screen match, a
    test pattern's centre line), and taking only the strongest seam put the
    camera band on the wrong side of it. The classification scores every
    candidate against where the subject actually sits.
    """
    import numpy as np

    if frame is None or getattr(frame, "size", 0) == 0:
        return [], []
    gray = frame
    if getattr(frame, "ndim", 2) == 3:
        import cv2
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    height, width = gray.shape[:2]
    if height < 40 or width < 40:
        return [], []

    # Downscale to a fixed width: the same boundary at any source resolution,
    # and far less work than a full-frame pass.
    import cv2
    scale = 192.0 / width
    small = cv2.resize(gray, (192, max(24, int(round(height * scale)))),
                       interpolation=cv2.INTER_AREA)
    f = small.astype(np.float32)

    row_diff = np.abs(np.diff(f, axis=0))
    col_diff = np.abs(np.diff(f, axis=1))
    rows = row_diff.mean(axis=1)                          # per boundary row
    cols = col_diff.mean(axis=0)                          # per boundary column
    row_span = (row_diff > SPAN_LEVEL).mean(axis=1)
    col_span = (col_diff > SPAN_LEVEL).mean(axis=0)

    def best(profile, total, lo=0.12, hi=0.88, span=None):
        if profile.size == 0:
            return []
        a, b = int(len(profile) * lo), max(int(len(profile) * hi), 1)
        window = profile[a:b]
        if not window.size:
            return []
        # A floor on the baseline: a source whose rows differ by one grey level
        # is still content, and dividing by ~0 would call any noise a seam.
        median = max(float(np.median(profile)), 1.0)
        picked = []
        taken = []
        for idx in np.argsort(window)[::-1]:
            if len(picked) >= top:
                break
            position = int(idx) + a
            # Peaks a few rows apart are the same edge (a two-pixel border).
            if any(abs(position - other) <= max(2, int(0.02 * len(profile)))
                   for other in taken):
                continue
            taken.append(position)
            picked.append({"pos": position / float(total),
                           "strength": float(window[idx] / median),
                           "span": (float(span[position])
                                    if span is not None and position < len(span) else 0.0)})
        return picked

    return (best(rows, max(1, small.shape[0] - 1), span=row_span),
            best(cols, max(1, small.shape[1] - 1), span=col_span))


def seam_candidates(frame):
    """Strongest horizontal and vertical boundaries: (row, row_strength,
    col, col_strength), or Nones. The 4-value form tests and older callers read."""
    rows, cols = seam_lines(frame, top=1)
    row = rows[0] if rows else None
    col = cols[0] if cols else None
    return (row["pos"] if row else None, row["strength"] if row else 0.0,
            col["pos"] if col else None, col["strength"] if col else 0.0)


def _seam_pairs(observation, axis):
    """One observation's seam candidates on ``axis`` ('row' or 'col').

    Accepts the multi-candidate shape (``seam_rows`` / ``seam_cols``) and the
    original single-pair shape (``seam_row`` / ``seam_col``), so a caller or an
    older test that only knows about the strongest seam still classifies.
    """
    pairs = observation.get("seam_rows" if axis == "row" else "seam_cols")
    if pairs is not None:
        return [p for p in pairs if p and p.get("pos") is not None]
    position = observation.get("seam_row" if axis == "row" else "seam_col")
    strength = observation.get("seam_row_strength" if axis == "row"
                               else "seam_col_strength") or 0.0
    if position is None:
        return []
    return [{"pos": float(position), "strength": float(strength)}]


def _seam_clusters(observations, axis, limit=6):
    """Seams most samples agree on: ``[{pos, share, strength}]``.

    A seam only counts when it is strong AND consistently placed: gameplay
    produces strong lines that wander or move with the camera, which is exactly
    the difference this test is for. Several positions are returned because the
    strongest line in a game frame is not always the camera border (a HUD
    divider is stronger than a subtle border), and the classification scores
    each of them against where the subject sits.
    """
    total = len(observations)
    if not total:
        return []
    per_sample = [_seam_pairs(ob, axis) for ob in observations]
    points = [(p["pos"], float(p.get("strength") or 0.0))
              for pairs in per_sample for p in pairs
              if float(p.get("strength") or 0.0) >= MIN_SEAM_STRENGTH
              and float(p.get("span", 1.0)) >= MIN_SEAM_SPAN]
    points.sort(key=lambda p: -p[1])

    clusters = []
    for position, _strength in points:
        if any(abs(position - c["pos"]) <= SEAM_TOLERANCE for c in clusters):
            continue
        hits, positions, strengths = 0, [], []
        for pairs in per_sample:
            near = [p for p in pairs
                    if abs(p["pos"] - position) <= SEAM_TOLERANCE
                    and float(p.get("strength") or 0.0) >= MIN_SEAM_STRENGTH
                    and float(p.get("span", 1.0)) >= MIN_SEAM_SPAN]
            if not near:
                continue
            hits += 1
            best = max(near, key=lambda p: float(p.get("strength") or 0.0))
            positions.append(best["pos"])
            strengths.append(float(best["strength"]))
        share = hits / float(total)
        if share >= MIN_SEAM_SHARE:
            clusters.append({"pos": _median_and_spread(positions)[0],
                             "share": share,
                             "strength": _median_and_spread(strengths)[0]})
        if len(clusters) >= limit:
            break
    return clusters


# --- classification -----------------------------------------------------------

def _subject_of(observation, frame_w, frame_h):
    """The streamer box in one observation: biggest usable face, else person."""
    faces = [b for b in (observation.get("faces") or [])
             if _box_usable(b, frame_w, frame_h)]
    if faces:
        return max(faces, key=lambda b: float(b[2]) * float(b[3])), len(faces)
    person = _trim_person(observation.get("persons")[0]
                          if observation.get("persons") else None, frame_h)
    return person, 0


def _side_share(centres, split, vertical, frame_w, frame_h):
    """(share on the winning side, side name) for centres vs a split position."""
    if not centres:
        return 0.0, None
    left = sum(1 for c in centres if (c[0] / frame_w if vertical else c[1] / frame_h) < split)
    share_left = left / float(len(centres))
    if share_left >= 0.5:
        return share_left, "low"
    return 1.0 - share_left, "high"


def _overlay_box(box, frame_w, frame_h):
    """Fallback proposal around a subject; never treat this as a verified box."""
    x, y, w, h = [float(v) for v in box[:4]]
    new_w = min(frame_w, max(w * OVERLAY_FACE_WIDTHS, frame_w * 0.12))
    new_h = min(frame_h, new_w / OVERLAY_ASPECT)
    cx, cy = x + w / 2.0, y + h / 2.0
    new_x = max(0.0, min(cx - new_w / 2.0, frame_w - new_w))
    # Bias the window up: detectors return the head, and a panel needs headroom
    # rather than more chest.
    new_y = max(0.0, min(cy - new_h * 0.45, frame_h - new_h))
    return new_x / frame_w, new_y / frame_h, new_w / frame_w, new_h / frame_h


def _integral_sum(integral, x, y, w, h):
    """Sum a rectangle from cv2.integral's padded summed-area table."""
    x0, y0 = max(0, int(x)), max(0, int(y))
    x1 = min(integral.shape[1] - 1, max(x0, int(x + w)))
    y1 = min(integral.shape[0] - 1, max(y0, int(y + h)))
    return (integral[y1, x1] - integral[y0, x1]
            - integral[y1, x0] + integral[y0, x0])


def _webcam_rectangle_proposal(frame, face_box):
    """Find a face-containing rectangle from image-boundary evidence.

    Face size only bounds the proposal search. It does not define the output
    rectangle. Candidate edges are scored from multi-pixel Sobel support along
    all four sides; candidates that put the face against a panel edge or use a
    fixed webcam aspect ratio are excluded. A source-frame edge can anchor a
    side when the webcam is flush with that edge. The caller still requires
    temporal agreement before applying a proposal automatically.
    """
    import cv2
    import numpy as np

    if frame is None or not face_box:
        return None
    src_h, src_w = frame.shape[:2]
    scale = min(1.0, 640.0 / max(src_w, 1))
    if scale < 1.0:
        work = cv2.resize(frame, (640, max(40, int(round(src_h * scale)))),
                          interpolation=cv2.INTER_AREA)
    else:
        work = frame
    h, w = work.shape[:2]
    fx, fy, fw, fh = [int(round(float(v) * scale)) for v in face_box[:4]]
    fw, fh = max(fw, 2), max(fh, 2)
    fx, fy = max(0, fx), max(0, fy)
    if fx + fw > w or fy + fh > h:
        return None

    gray = cv2.cvtColor(work, cv2.COLOR_BGR2GRAY)
    gx = np.abs(cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3))
    gy = np.abs(cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3))
    # Integral masks make the multi-scale rectangle scan cheap: each side's
    # continuity is a handful of summed-area lookups, not a per-pixel loop.
    ix = cv2.integral((gx >= 28).astype(np.uint8))
    iy = cv2.integral((gy >= 28).astype(np.uint8))

    def vertical_support(x, y, height):
        if x <= 1 or x >= w - 1:
            return 0.62  # anchored to the video canvas, not an observed border
        left = _integral_sum(ix, x - 2, y, 4, height)
        right = _integral_sum(ix, x, y, 4, height)
        return float(max(left, right) / max(1, 4 * height))

    def horizontal_support(x, y, width):
        if y <= 1 or y >= h - 1:
            return 0.62
        above = _integral_sum(iy, x, y - 2, width, 4)
        below = _integral_sum(iy, x, y, width, 4)
        return float(max(above, below) / max(1, 4 * width))

    best = None
    # Search a broad range relative to the detected face. The ratios constrain
    # an inset to plausible scale; x/y remain free and are selected by border
    # evidence, so top/right/bottom/left positions and non-16:9 cams work.
    for width_factor in np.arange(2.4, 6.51, 0.2):
        rw = int(round(fw * width_factor))
        if rw > w * 0.78:
            continue
        if fw / float(rw) > 0.39:
            continue
        x_min = max(0.0, fx + fw - 0.80 * rw)
        x_max = min(float(fx - 0.20 * rw), float(w - rw))
        if x_max < x_min:
            continue
        xs = sorted(set(int(round(v)) for v in
                        (x_min, (x_min + x_max) / 2.0, x_max)))

        for height_factor in np.arange(1.8, 5.51, 0.2):
            rh = int(round(fh * height_factor))
            if rh > h * 0.78 or fh / float(rh) > 0.58:
                continue
            y_min = max(0.0, fy + fh - 0.80 * rh)
            y_max = min(float(fy - 0.20 * rh), float(h - rh))
            if y_max < y_min:
                continue
            ys = sorted(set(int(round(v)) for v in
                            (y_min, (y_min + y_max) / 2.0, y_max)))

            for x in xs:
                for y in ys:
                    sides = [vertical_support(x, y, rh),
                             vertical_support(x + rw, y, rh),
                             horizontal_support(x, y, rw),
                             horizontal_support(x, y + rh, rw)]
                    side_share = sum(value >= 0.28 for value in sides) / 4.0
                    boundary = 0.70 * (sum(sides) / 4.0) + 0.30 * side_share
                    # Favor a face well inside the box and prefer the tighter
                    # rectangle only when boundary evidence is effectively tied.
                    cx = (fx + fw / 2.0 - x) / float(rw)
                    cy = (fy + fh / 2.0 - y) / float(rh)
                    centrality = max(0.0, 1.0 - abs(cx - 0.5) - abs(cy - 0.5))
                    score = boundary * 0.90 + centrality * 0.10
                    area_fraction = rw * rh / float(w * h)
                    rank = (round(score, 3), -area_fraction)
                    if best is None or rank > best[0]:
                        best = (rank, x, y, rw, rh, boundary, side_share, score)

    if best is None:
        return None
    _, x, y, rw, rh, boundary, side_share, score = best
    # Return normalized source coordinates, not resized working-frame pixels.
    x, y, rw, rh = (v / scale for v in (x, y, rw, rh))
    return {
        "region": rect(x / src_w, y / src_h, rw / src_w, rh / src_h),
        "boundary_confidence": round(float(boundary), 3),
        "supported_sides": round(float(side_share), 3),
        "proposal_score": round(float(score), 3),
    }


def analyze_observations(observations, frame_w, frame_h):
    """Classify the source layout from sampled-frame detections.

    ``observations`` is one dict per sampled frame:
    ``{"faces": [[x, y, w, h], ...], "persons": [[x, y, w, h], ...],
       "seam_row": float|None, "seam_row_strength": float,
       "seam_col": float|None, "seam_col_strength": float}``.
    Boxes are in source pixels; seams are fractions of height/width.

    Pure: no cv2, no ffmpeg, no files. test_streamer_layout.py drives it with
    hand-built observations for each of the four layouts the feature supports.
    """
    total = len(observations or [])
    if total == 0:
        return _unknown("no_frames")

    subjects, face_counts = [], []
    for observation in observations:
        box, faces = _subject_of(observation, frame_w, frame_h)
        subjects.append(box)
        face_counts.append(faces)

    found = [b for b in subjects if b]
    coverage = len(found) / float(total)
    if not found:
        return _unknown("no_face", coverage=0.0, samples=total)
    if coverage < MIN_COVERAGE:
        return _unknown("face_not_persistent", confidence=round(coverage * 0.5, 3),
                        coverage=round(coverage, 3), samples=total)

    centres = [(float(b[0]) + float(b[2]) / 2.0, float(b[1]) + float(b[3]) / 2.0,
                float(b[2]), float(b[3])) for b in found]
    med_cx, spread_cx = _median_and_spread([c[0] for c in centres])
    med_cy, spread_cy = _median_and_spread([c[1] for c in centres])
    med_w, _ = _median_and_spread([c[2] for c in centres])
    med_h, _ = _median_and_spread([c[3] for c in centres])

    multi_face_share = sum(1 for n in face_counts if n >= 2) / float(total)
    penalty = MULTI_FACE_PENALTY if multi_face_share > 0.3 else 1.0
    stability = max(0.0, 1.0 - (spread_cx / frame_w) / MAX_CENTRE_SPREAD)
    warnings = []
    if multi_face_share > 0.3:
        warnings.append(f"{int(round(multi_face_share * total))} of {total} samples "
                        f"showed more than one face")

    row_seams = _seam_clusters(observations, "row")
    col_seams = _seam_clusters(observations, "col")

    # B. overlay: small, off-centre, pinned. A stable frame-wide seam counts
    # against it (a real split has one) but does not rule it out: a game with a
    # strong internal vertical line over a corner webcam used to be read as
    # side-by-side, which cropped and stacked the game for a two-pixel border.
    overlay = None
    width_frac = med_w / frame_w
    offset_x = abs(med_cx / frame_w - 0.5)
    offset_y = abs(med_cy / frame_h - 0.5)
    if (coverage >= 0.6 and width_frac <= OVERLAY_MAX_WIDTH
            and (offset_x >= OVERLAY_MIN_OFFSET or offset_y >= OVERLAY_MIN_VERTICAL_OFFSET)
            and spread_cx / frame_w <= 0.04 and spread_cy / frame_h <= 0.05):
        # Face location proposes a search area; visual boundary evidence in
        # sampled frames supplies the rectangle. Legacy/pure callers without
        # image observations get a proposal but can never auto-apply it.
        proposals = []
        for observation, subject in zip(observations, subjects):
            candidate = observation.get("webcam_candidate")
            if subject and candidate and isinstance(candidate.get("region"), dict):
                proposals.append(candidate)

        if proposals:
            regions = [p["region"] for p in proposals]
            med_region = {
                key: _median_and_spread([float(r[key]) for r in regions])[0]
                for key in ("x", "y", "width", "height")
            }
            agreement = [p for p in proposals
                         if _rect_iou(p["region"], med_region) >= 0.62]
            agreement_share = len(agreement) / float(total)
            if agreement:
                region = {
                    key: _median_and_spread([float(p["region"][key])
                                             for p in agreement])[0]
                    for key in ("x", "y", "width", "height")
                }
                boundary_confidence = _median_and_spread([
                    float(p.get("boundary_confidence") or 0.0)
                    for p in agreement])[0]
                supported_sides = _median_and_spread([
                    float(p.get("supported_sides") or 0.0)
                    for p in agreement])[0]
            else:
                region = med_region
                boundary_confidence = 0.0
                supported_sides = 0.0
        else:
            median_box = [
                _median_and_spread([float(b[i]) for b in found])[0]
                for i in range(4)
            ]
            fx, fy, fw, fh = _overlay_box(median_box, frame_w, frame_h)
            region = rect(fx, fy, fw, fh)
            agreement_share = 0.0
            boundary_confidence = 0.0
            supported_sides = 0.0

        face_confidence = _median_and_spread([
            float(ob.get("face_confidence") or 0.6)
            for ob, subject in zip(observations, subjects) if subject
        ])[0]
        temporal_stability = min(1.0, agreement_share / 0.85)
        overlay_confidence = (
            0.45 * boundary_confidence
            + 0.25 * temporal_stability
            + 0.20 * coverage
            + 0.10 * face_confidence
        )
        requires_manual_review = (
            not proposals
            or boundary_confidence < OVERLAY_MIN_BOUNDARY
            or supported_sides < 0.75
            or agreement_share < OVERLAY_MIN_STABILITY
            or overlay_confidence < OVERLAY_AUTO_CONFIDENCE
        )
        overlay = {
            "layout": "facecam_overlay",
            "confidence": round(min(overlay_confidence, OVERLAY_AUTO_CONFIDENCE - 0.01)
                                if requires_manual_review else overlay_confidence, 3),
            "facecam": region,
            "main_content": rect(0.0, 0.0, 1.0, 1.0),
            "warnings": warnings,
            "samples": total,
            "coverage": round(coverage, 3),
            "boundary_confidence": round(boundary_confidence, 3),
            "temporal_stability": round(temporal_stability, 3),
            "face_confidence": round(face_confidence, 3),
            "region_source": "visual_boundary" if proposals else "face_based_estimate",
            "requires_manual_review": bool(requires_manual_review),
        }

    # A and C: a stable seam with the subject on one side of it.
    stacked, side_by_side = [], []
    for seam in row_seams:
        position = seam["pos"]
        side_share, side = _side_share(centres, position, False, frame_w, frame_h)
        band = position if side == "low" else 1.0 - position
        if not (MIN_BAND <= band <= MAX_BAND and side_share >= MIN_SIDE_SHARE):
            continue
        if side == "low":
            facecam = rect(0.0, 0.0, 1.0, position)
            main = rect(0.0, position, 1.0, 1.0 - position)
            layout = "facecam_top_gameplay_bottom"
        else:
            facecam = rect(0.0, position, 1.0, 1.0 - position)
            main = rect(0.0, 0.0, 1.0, position)
            layout = "facecam_bottom_gameplay_top"
        stacked.append({
            "layout": layout,
            "confidence": _score(coverage, stability, penalty,
                                 seam["share"] * side_share
                                 * _strength_factor(seam["strength"])),
            "facecam": facecam,
            "main_content": main,
            "seam": round(position, 4),
            "warnings": warnings,
            "samples": total,
            "coverage": round(coverage, 3),
        })

    for seam in col_seams:
        position = seam["pos"]
        side_share, side = _side_share(centres, position, True, frame_w, frame_h)
        band = position if side == "low" else 1.0 - position
        if not (MIN_BAND <= band <= MAX_BAND and side_share >= MIN_SIDE_SHARE):
            continue
        # A camera panel beside the game is about as wide as the window the
        # person fills. A seam much further from the subject than that is an
        # edge INSIDE the game (a HUD divider, a split-screen match), and
        # stacking on it would cut half the gameplay away for a two-pixel line.
        if overlay is not None:
            window_w = float(overlay["facecam"]["width"])
            if band > max(window_w * 1.6, 0.10):
                continue
        if side == "low":
            facecam = rect(0.0, 0.0, position, 1.0)
            main = rect(position, 0.0, 1.0 - position, 1.0)
            facecam_side = "left"
        else:
            facecam = rect(position, 0.0, 1.0 - position, 1.0)
            main = rect(0.0, 0.0, position, 1.0)
            facecam_side = "right"
        side_by_side.append({
            "layout": "side_by_side",
            "confidence": _score(coverage, stability, penalty,
                                 seam["share"] * side_share
                                 * _strength_factor(seam["strength"])),
            "facecam": facecam,
            "main_content": main,
            "facecam_side": facecam_side,
            "seam": round(position, 4),
            "warnings": warnings,
            "samples": total,
            "coverage": round(coverage, 3),
        })

    # Choosing between the plausible layouts. Direct seam evidence first (a
    # horizontal band around the subject, or a vertical one it sits beside),
    # then the overlay window, which is a measurement of the face rather than of
    # a boundary. An overlay only outranks a stack when it reads much stronger
    # than a full-width band, which would otherwise be ignored on a talking head
    # filmed off-centre.
    best = None
    if overlay is not None and not overlay["requires_manual_review"]:
        # A measured inset rectangle is stronger evidence than a full-height
        # sidebar seam, which may include donation panels, chat or badges.
        best = overlay
    elif stacked:
        best = max(stacked, key=lambda c: c["confidence"])
        if overlay and overlay["confidence"] > best["confidence"] + 0.15:
            best = overlay
    elif side_by_side:
        best = max(side_by_side, key=lambda c: c["confidence"])
    elif overlay:
        best = overlay

    if best is None:
        return _unknown("no_stable_region", confidence=round(coverage * stability * 0.3, 3),
                        coverage=round(coverage, 3), samples=total,
                        warnings=warnings)

    best["hint"] = LAYOUT_HINTS.get(best["layout"], "")
    best["confidence"] = round(float(best["confidence"]), 3)
    if overlay is not None and best is not overlay:
        best["alternatives"] = ["facecam_overlay"]
    return best


def _strength_factor(strength):
    """0.7..1.0 for a seam this many times stronger than the median gradient."""
    return min(1.0, 0.7 + 0.3 * min(1.0, max(0.0, (strength - MIN_SEAM_STRENGTH) / 2.0)))


def _rect_iou(a, b):
    """IoU for normalized {x, y, width, height} regions."""
    ax1, ay1 = float(a["x"]), float(a["y"])
    ax2, ay2 = ax1 + float(a["width"]), ay1 + float(a["height"])
    bx1, by1 = float(b["x"]), float(b["y"])
    bx2, by2 = bx1 + float(b["width"]), by1 + float(b["height"])
    iw = max(0.0, min(ax2, bx2) - max(ax1, bx1))
    ih = max(0.0, min(ay2, by2) - max(ay1, by1))
    inter = iw * ih
    union = float(a["width"]) * float(a["height"]) + float(b["width"]) * float(b["height"]) - inter
    return inter / union if union > 0 else 0.0


def _score(coverage, stability, penalty, quality):
    """Combine the independent pieces of evidence into one 0..1 confidence."""
    return max(0.0, min(1.0, coverage * (0.6 + 0.4 * stability) * penalty * quality))


def usable_for_auto(detection, min_confidence=None):
    """Whether the detection may drive the render without asking the user."""
    if not detection or detection.get("layout") in (None, "unknown"):
        return False
    if detection.get("requires_manual_review"):
        return False
    bar = MIN_CONFIDENCE if min_confidence is None else min_confidence
    return float(detection.get("confidence") or 0.0) >= bar


# --- sampling ----------------------------------------------------------------

def observe_frames(video_path, samples=None):
    """Sample the video and return (observations, frame_w, frame_h) or ([], 0, 0).

    One pass over ``samples`` evenly spaced seeks, using the detectors the repo
    already loads (MediaPipe faces at full resolution, YOLO for a person when
    the face is too small for the source). Nothing here loads a model of its
    own, which is why it works on the 4 GB card in CPU mode too.
    """
    import cv2
    import numpy as np

    samples = samples or SAMPLES
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        return [], 0, 0
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    frame_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
    frame_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
    if total <= 0 or not frame_w or not frame_h:
        cap.release()
        return [], 0, 0

    observations = []
    try:
        import main as m
        import screencast_layout
        for index in np.linspace(0, max(total - 1, 0), samples):
            cap.set(cv2.CAP_PROP_POS_FRAMES, int(round(index)))
            ok, frame = cap.read()
            if not ok or frame is None:
                continue
            if frame.mean() < 6:      # fade to black, no layout to read
                continue
            detected_faces = screencast_layout.detect_faces_full_res(frame)
            faces = [c["box"] for c in detected_faces]
            persons = [m.detect_person_yolo(frame)] if _person_enabled() else []
            persons = [p for p in persons if p]
            rows, cols = seam_lines(frame)
            subjects = faces or persons
            webcam_candidates = [
                candidate for candidate in
                (_webcam_rectangle_proposal(frame, subject) for subject in subjects)
                if candidate
            ]
            webcam_candidate = (max(
                webcam_candidates,
                key=lambda c: (c["proposal_score"], c["boundary_confidence"]))
                if webcam_candidates else None)
            observations.append({
                "faces": faces,
                "persons": persons,
                "face_confidence": max(
                    [float(c.get("confidence") or 0.0) for c in detected_faces],
                    default=0.0),
                "webcam_candidate": webcam_candidate,
                "seam_rows": rows,
                "seam_cols": cols,
            })
    finally:
        cap.release()
    return observations, frame_w, frame_h


def _person_enabled():
    """YOLO is optional: with no weights the face path alone still classifies."""
    mode = os.environ.get("STREAMER_PERSON_DETECTION", "1").strip().lower()
    return mode not in ("0", "false", "no", "off")


def detect(video_path, samples=None):
    """Analyse a video and return the detection dict.

    Never raises for an unreadable video: a bad source returns ``unknown`` with
    the reason, because the caller's job is to keep rendering the video the
    normal way rather than to fail it.
    """
    try:
        observations, frame_w, frame_h = observe_frames(video_path, samples)
    except Exception as e:  # cv2 missing a codec, a truncated download, ...
        return _unknown(f"analysis_failed:{type(e).__name__}")
    if not observations:
        return _unknown("no_frames")
    result = analyze_observations(observations, frame_w, frame_h)
    result["source"] = {"width": frame_w, "height": frame_h, "samples": len(observations)}
    return result


# --- persistence -------------------------------------------------------------

def save(detection, path):
    """Write the detection JSON next to the job (read back by every clip)."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(detection, handle, indent=2)
    os.replace(tmp, path)
    return path


def load(path):
    """Read a saved detection, or None when missing/corrupt."""
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def detect_and_save(video_path, path, samples=None):
    detection = detect(video_path, samples)
    save(detection, path)
    return detection
