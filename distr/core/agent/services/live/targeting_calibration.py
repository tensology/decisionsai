"""Lock-On Pillar C: screen transform invariant, startup fiducial self-test, visual-servo fallback.

Everything here runs locally on-device — zero cloud tokens.

1. ``ScreenTransform`` — the single object that converts between capture pixels
   and desktop points for one display (scale x/y, offset x/y). ``transform_for_display``
   builds the nominal transform from display bounds + capture size, and
   ``fit_transform_from_fiducials`` fits an affine transform from detected markers.

2. Startup fiducial self-test — ``run_fiducial_self_test`` shows known magenta
   fiducial markers on a display, captures the display, detects the marker
   centroids, fits the transform and checks the residual (plus an optional real
   pointer read-back). The report is persisted under
   ``~/.decisions/basejump/calibration/display-<id>-<w>x<h>.json``.

3. Visual-servo fallback for surfaces with no accessibility tree — given the
   reference frame at resolve time and the current frame, ``visual_servo_point``
   finds the local shift of the target patch (template match inside a search
   radius) and returns the corrected desktop point: observe -> measure error ->
   move -> re-observe, without any AX element or cloud call.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import logging
import math
from pathlib import Path
import time
from typing import Any, Callable, Mapping, Optional, Sequence

logger = logging.getLogger(__name__)

DEFAULT_MARKER_COLOR = (255, 0, 255)  # magenta
DEFAULT_TOLERANCE_PX = 2.0


# ---------------------------------------------------------------------------
# ScreenTransform
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ScreenTransform:
    """Capture-pixel <-> desktop-point mapping for one display.

    ``px = offset_x + scale_x * (desk_x - origin_x)``
    ``py = offset_y + scale_y * (desk_y - origin_y)``
    """

    display_id: str
    origin_x: int
    origin_y: int
    width: int  # desktop points
    height: int  # desktop points
    capture_width: int  # pixels
    capture_height: int  # pixels
    scale_x: float  # capture pixels per desktop point
    scale_y: float
    offset_x: float = 0.0
    offset_y: float = 0.0
    source: str = "computed"  # "computed" | "fiducial"

    def point_to_pixel(self, x: float, y: float) -> tuple[float, float]:
        return (
            self.offset_x + self.scale_x * (float(x) - self.origin_x),
            self.offset_y + self.scale_y * (float(y) - self.origin_y),
        )

    def pixel_to_point(self, px: float, py: float) -> tuple[float, float]:
        return (
            self.origin_x + (float(px) - self.offset_x) / (self.scale_x or 1.0),
            self.origin_y + (float(py) - self.offset_y) / (self.scale_y or 1.0),
        )

    def round_trip_px_error(self, x: float, y: float) -> float:
        px, py = self.point_to_pixel(x, y)
        rx, ry = self.pixel_to_point(px, py)
        dx, dy = rx - float(x), ry - float(y)
        return math.hypot(dx * self.scale_x, dy * self.scale_y)

    def contains_point(self, x: float, y: float) -> bool:
        return (
            self.origin_x <= float(x) < self.origin_x + self.width
            and self.origin_y <= float(y) < self.origin_y + self.height
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def transform_for_display(display: Any, capture_size: tuple[int, int]) -> ScreenTransform:
    """Nominal transform from display desktop bounds and capture pixel size."""
    ox = int(getattr(display, "x", 0) or 0)
    oy = int(getattr(display, "y", 0) or 0)
    w = max(1, int(getattr(display, "width", 1) or 1))
    h = max(1, int(getattr(display, "height", 1) or 1))
    cw = max(1, int(capture_size[0] or 1))
    ch = max(1, int(capture_size[1] or 1))
    did = str(getattr(display, "display_id", "") or "")
    return ScreenTransform(
        display_id=did,
        origin_x=ox,
        origin_y=oy,
        width=w,
        height=h,
        capture_width=cw,
        capture_height=ch,
        scale_x=cw / float(w),
        scale_y=ch / float(h),
    )


def _fit_axis(u: Sequence[float], v: Sequence[float]) -> tuple[float, float]:
    """Least-squares fit v = a + s * u. Returns (scale s, offset a)."""
    n = len(u)
    if n < 2:
        return 1.0, 0.0
    mu = sum(u) / n
    mv = sum(v) / n
    var = sum((x - mu) ** 2 for x in u)
    if var <= 1e-9:
        return 1.0, mv - mu
    cov = sum((u[i] - mu) * (v[i] - mv) for i in range(n))
    s = cov / var
    a = mv - s * mu
    return s, a


def fit_transform_from_fiducials(
    desktop_points: Sequence[tuple[float, float]],
    pixel_points: Sequence[tuple[float, float]],
    *,
    display_id: str,
    origin_x: int,
    origin_y: int,
    width: int,
    height: int,
    capture_width: int,
    capture_height: int,
) -> tuple[ScreenTransform, float]:
    """Fit an affine (scale + offset per axis) transform from matched fiducials.

    Returns ``(transform, max_residual_px)``.
    """
    if len(desktop_points) < 2 or len(desktop_points) != len(pixel_points):
        raise ValueError("need at least 2 matched fiducials to fit a transform")
    du = [float(p[0]) - float(origin_x) for p in desktop_points]
    dv = [float(p[1]) - float(origin_y) for p in desktop_points]
    pu = [float(p[0]) for p in pixel_points]
    pv = [float(p[1]) for p in pixel_points]
    sx, ax = _fit_axis(du, pu)
    sy, ay = _fit_axis(dv, pv)
    tr = ScreenTransform(
        display_id=str(display_id),
        origin_x=int(origin_x),
        origin_y=int(origin_y),
        width=int(width),
        height=int(height),
        capture_width=int(capture_width),
        capture_height=int(capture_height),
        scale_x=float(sx),
        scale_y=float(sy),
        offset_x=float(ax),
        offset_y=float(ay),
        source="fiducial",
    )
    residuals: list[float] = []
    for (dx, dy), (px, py) in zip(desktop_points, pixel_points):
        qx, qy = tr.point_to_pixel(dx, dy)
        residuals.append(math.hypot(qx - float(px), qy - float(py)))
    return tr, round(max(residuals) if residuals else 0.0, 3)


# ---------------------------------------------------------------------------
# Fiducial detection & startup self-test
# ---------------------------------------------------------------------------


def detect_fiducial_centers(
    image: Any,
    *,
    color: tuple[int, int, int] = DEFAULT_MARKER_COLOR,
    tolerance: int = 60,
    min_cluster_px: int = 4,
    merge_radius_px: float = 24.0,
) -> list[tuple[float, float]]:
    """Return centroids of magenta-ish marker pixel clusters, sorted top-to-bottom / left-to-right."""
    try:
        import numpy as np

        arr = np.asarray(image.convert("RGB"), dtype=np.int16)
    except Exception:
        return []
    if arr.ndim != 3 or arr.size == 0:
        return []
    tr, tg, tb = int(color[0]), int(color[1]), int(color[2])
    mask = (
        (np.abs(arr[:, :, 0] - tr) <= tolerance)
        & (np.abs(arr[:, :, 1] - tg) <= tolerance)
        & (np.abs(arr[:, :, 2] - tb) <= tolerance)
    )
    ys, xs = np.nonzero(mask)
    if len(xs) == 0:
        return []
    # Greedy clustering by proximity (fiducials are well separated).
    pts = list(zip(xs.tolist(), ys.tolist()))
    clusters: list[list[tuple[int, int]]] = []
    for x, y in pts:
        placed = False
        r2 = merge_radius_px * merge_radius_px
        for cl in clusters:
            cx, cy = cl[0]
            if (x - cx) ** 2 + (y - cy) ** 2 <= r2:
                cl.append((x, y))
                placed = True
                break
        if not placed:
            clusters.append([(x, y)])
    centers: list[tuple[float, float]] = []
    for cl in clusters:
        if len(cl) < max(1, int(min_cluster_px)):
            continue
        mx = sum(p[0] for p in cl) / len(cl)
        my = sum(p[1] for p in cl) / len(cl)
        centers.append((round(mx, 2), round(my, 2)))
    centers.sort(key=lambda c: (round(c[1] / 24.0), c[0]))
    return centers


def fiducial_desktop_points(
    display: Any,
    *,
    count: int = 5,
    inset_frac: float = 0.12,
) -> list[tuple[int, int]]:
    """Five well-separated marker points (centre + four inset corners) inside display bounds."""
    ox = int(getattr(display, "x", 0) or 0)
    oy = int(getattr(display, "y", 0) or 0)
    w = max(1, int(getattr(display, "width", 1) or 1))
    h = max(1, int(getattr(display, "height", 1) or 1))
    ix = int(round(w * max(0.02, min(0.4, float(inset_frac)))))
    iy = int(round(h * max(0.02, min(0.4, float(inset_frac)))))
    pts = [
        (ox + w // 2, oy + h // 2),
        (ox + ix, oy + iy),
        (ox + w - ix, oy + iy),
        (ox + ix, oy + h - iy),
        (ox + w - ix, oy + h - iy),
    ]
    return pts[: max(1, int(count))]


def calibration_store_path(
    display_id: str,
    width: int,
    height: int,
    *,
    root: Optional[Path | str] = None,
) -> Path:
    base = Path(root) if root is not None else (Path.home() / ".decisions" / "basejump" / "calibration")
    safe_id = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in str(display_id or "display"))
    return base / f"display-{safe_id}-{int(width)}x{int(height)}.json"


def load_saved_calibration(
    display_id: str,
    width: int,
    height: int,
    *,
    root: Optional[Path | str] = None,
) -> Optional[dict[str, Any]]:
    p = calibration_store_path(display_id, width, height, root=root)
    try:
        if not p.is_file():
            return None
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


@dataclass
class CalibrationReport:
    """Outcome of one display's startup fiducial self-test."""

    ok: bool
    display_id: str
    reason: str = ""
    tolerance_px: float = DEFAULT_TOLERANCE_PX
    max_error_px: float = 0.0
    fiducials_expected: int = 0
    fiducials_detected: int = 0
    fiducials_matched: int = 0
    transform: Optional[dict[str, Any]] = None
    pointer_check: Optional[dict[str, Any]] = None
    saved_path: str = ""
    duration_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def run_fiducial_self_test(
    display: Any,
    *,
    show_fiducials: Callable[[Sequence[tuple[int, int]]], Any],
    capture: Callable[[], Any],
    hide_fiducials: Optional[Callable[[], Any]] = None,
    pointer_probe: Optional[Callable[[int, int], Optional[tuple[int, int]]]] = None,
    tolerance_px: float = DEFAULT_TOLERANCE_PX,
    marker_color: tuple[int, int, int] = DEFAULT_MARKER_COLOR,
    root: Optional[Path | str] = None,
    save: bool = True,
) -> CalibrationReport:
    """Run the startup fiducial self-test for one display.

    ``show_fiducials(points)`` must display magenta markers at the given desktop
    points; ``capture()`` returns a PIL image of the display at capture
    resolution (taken while the markers are visible).  ``pointer_probe(x, y)``
    is an optional real-pointer round-trip: move the pointer to desktop ``(x, y)``
    and read back where it actually landed.
    """
    t0 = time.monotonic()
    did = str(getattr(display, "display_id", "") or "")
    pts = fiducial_desktop_points(display)
    report = CalibrationReport(
        ok=False,
        display_id=did,
        tolerance_px=float(tolerance_px),
        fiducials_expected=len(pts),
    )
    try:
        show_fiducials(pts)
    except Exception as exc:
        report.reason = f"show_fiducials_failed:{type(exc).__name__}"
        report.duration_ms = (time.monotonic() - t0) * 1000.0
        return report
    try:
        try:
            time.sleep(0.12)  # let the compositor paint the markers
            image = capture()
        except Exception as exc:
            report.reason = f"capture_failed:{type(exc).__name__}"
            return report
    finally:
        if hide_fiducials is not None:
            try:
                hide_fiducials()
            except Exception:
                pass

    if image is None or not hasattr(image, "size"):
        report.reason = "capture_returned_no_image"
        return report
    cw, ch = int(image.size[0]), int(image.size[1])
    detected = detect_fiducial_centers(image, color=marker_color)
    report.fiducials_detected = len(detected)
    if len(detected) < 2:
        report.reason = "fiducials_not_detected"
        return report

    # Predict where each expected desktop point should be, then match to nearest detected cluster.
    nominal = transform_for_display(display, (cw, ch))
    matched_desk: list[tuple[float, float]] = []
    matched_pix: list[tuple[float, float]] = []
    used: set[int] = set()
    match_radius = max(24.0, 0.06 * max(cw, ch))
    for dx, dy in pts:
        ex, ey = nominal.point_to_pixel(dx, dy)
        best_i, best_d = -1, 1e18
        for i, (px, py) in enumerate(detected):
            if i in used:
                continue
            d = math.hypot(px - ex, py - ey)
            if d < best_d:
                best_i, best_d = i, d
        if best_i >= 0 and best_d <= match_radius:
            used.add(best_i)
            matched_desk.append((dx, dy))
            matched_pix.append(detected[best_i])
    report.fiducials_matched = len(matched_desk)
    if len(matched_desk) < 2:
        report.reason = "fiducials_unmatched"
        return report

    try:
        tr, max_err = fit_transform_from_fiducials(
            matched_desk,
            matched_pix,
            display_id=did,
            origin_x=int(getattr(display, "x", 0) or 0),
            origin_y=int(getattr(display, "y", 0) or 0),
            width=int(getattr(display, "width", 1) or 1),
            height=int(getattr(display, "height", 1) or 1),
            capture_width=cw,
            capture_height=ch,
        )
    except Exception as exc:
        report.reason = f"fit_failed:{type(exc).__name__}"
        return report

    report.transform = tr.to_dict()
    report.max_error_px = max_err
    round_types = [tr.round_trip_px_error(dx, dy) for dx, dy in matched_desk]
    worst = max([max_err] + round_types)

    pointer_ok = True
    if pointer_probe is not None:
        try:
            cx, cy = matched_desk[0]
            got = pointer_probe(int(cx), int(cy))
            if got is None:
                pointer_ok = False
                report.pointer_check = {"probed": True, "ok": False, "reason": "no_pointer_readback"}
            else:
                perr = math.hypot(float(got[0]) - float(cx), float(got[1]) - float(cy))
                pointer_ok = perr <= float(tolerance_px)
                report.pointer_check = {
                    "probed": True,
                    "expected": [int(cx), int(cy)],
                    "actual": [int(got[0]), int(got[1])],
                    "error_px": round(perr, 3),
                    "ok": bool(pointer_ok),
                }
        except Exception as exc:
            pointer_ok = False
            report.pointer_check = {"probed": True, "ok": False, "reason": f"{type(exc).__name__}"}

    report.ok = bool(worst <= float(tolerance_px) and pointer_ok)
    report.max_error_px = round(max(worst, 0.0), 3)
    report.reason = "ok" if report.ok else ("pointer_space_mismatch" if not pointer_ok else "fiducial_residual_exceeded")

    if save:
        try:
            path = calibration_store_path(did, int(getattr(display, "width", 1) or 1), int(getattr(display, "height", 1) or 1), root=root)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(report.to_dict(), indent=2), encoding="utf-8")
            report.saved_path = str(path)
        except Exception:
            logger.debug("calibration report save skipped", exc_info=True)
    report.duration_ms = round((time.monotonic() - t0) * 1000.0, 2)
    return report


# ---------------------------------------------------------------------------
# Visual-servo fallback (no-AX surfaces)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ServoResult:
    """Outcome of a local visual-servo correction of one desktop point."""

    x: int
    y: int
    shift_x: int = 0
    shift_y: int = 0
    confidence: float = 0.0
    converged: bool = False
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _gray_array(image: Any) -> Any:
    import numpy as np

    try:
        return np.asarray(image.convert("L"), dtype=np.float32)
    except Exception:
        return None


def find_template_shift(
    reference: Any,
    current: Any,
    *,
    center_px: tuple[int, int],
    half_w: int = 20,
    half_h: int = 12,
    max_shift: int = 48,
) -> Optional[tuple[int, int, float]]:
    """Find how far the patch at ``center_px`` in ``reference`` moved in ``current``.

    Returns ``(dx, dy, confidence)`` where the target in ``current`` sits at
    ``(center_px.x + dx, center_px.y + dy)``; ``None`` if there is nothing to
    compare.  Confidence is 1 - normalised mean absolute difference (0..1).
    """
    try:
        import numpy as np
    except Exception:
        return None
    ref = _gray_array(reference)
    cur = _gray_array(current)
    if ref is None or cur is None:
        return None
    rh, rw = ref.shape
    ch, cw = cur.shape
    cx, cy = int(center_px[0]), int(center_px[1])
    x0, x1 = cx - half_w, cx + half_w
    y0, y1 = cy - half_h, cy + half_h
    if x0 < 0 or y0 < 0 or x1 > rw or y1 > rh:
        return None
    patch = ref[y0:y1, x0:x1]
    # A flat / near-uniform patch (solid colour button, blank area) carries no
    # texture to match on: every shift scores identically, so refuse instead of
    # inventing a shift (the original point is kept).
    try:
        if float(patch.std()) < 2.0:
            return None
    except Exception:
        pass
    best_sad = None
    best_shift = (0, 0)
    radii = int(max(0, max_shift))
    for dy in range(-radii, radii + 1):
        ty0 = y0 + dy
        ty1 = y1 + dy
        if ty0 < 0 or ty1 > ch:
            continue
        for dx in range(-radii, radii + 1):
            tx0 = x0 + dx
            tx1 = x1 + dx
            if tx0 < 0 or tx1 > cw:
                continue
            sad = float(np.mean(np.abs(cur[ty0:ty1, tx0:tx1] - patch)))
            if best_sad is None or sad < best_sad:
                best_sad = sad
                best_shift = (dx, dy)
    if best_sad is None:
        return None
    conf = max(0.0, min(1.0, 1.0 - best_sad / 255.0))
    return best_shift[0], best_shift[1], round(conf, 4)


def visual_servo_point(
    reference: Any,
    current: Any,
    *,
    bounds: Mapping[str, int],
    point: tuple[int, int],
    search_radius_px: int = 48,
    tolerance_px: float = 2.0,
    min_confidence: float = 0.6,
) -> ServoResult:
    """Local visual-servo correction of a desktop point between two frames.

    Maps the target desktop point into the reference frame, locates the same
    patch in the current frame inside ``search_radius_px`` and returns the
    corrected desktop point.  Used for no-AX surfaces (canvas, games) where the
    hit-test cannot verify the click point.
    """
    bx = int(bounds.get("x", 0))
    by = int(bounds.get("y", 0))
    bw = max(1, int(bounds.get("width", 1)))
    bh = max(1, int(bounds.get("height", 1)))
    try:
        rw, rh = int(reference.size[0]), int(reference.size[1])
    except Exception:
        return ServoResult(x=int(point[0]), y=int(point[1]), converged=False, reason="bad_reference_frame")
    sx = rw / float(bw)
    sy = rh / float(bh)
    center_px = (int(round((float(point[0]) - bx) * sx)), int(round((float(point[1]) - by) * sy)))
    shift = find_template_shift(
        reference,
        current,
        center_px=center_px,
        max_shift=max(1, int(round(search_radius_px * max(sx, sy)))),
    )
    if shift is None:
        return ServoResult(x=int(point[0]), y=int(point[1]), converged=False, reason="template_unavailable")
    dx_px, dy_px, conf = shift
    nx = int(round(float(point[0]) + dx_px / max(sx, 1e-6)))
    ny = int(round(float(point[1]) + dy_px / max(sy, 1e-6)))
    shift_pts = math.hypot(nx - float(point[0]), ny - float(point[1]))
    if conf < float(min_confidence):
        return ServoResult(
            x=int(point[0]),
            y=int(point[1]),
            shift_x=0,
            shift_y=0,
            confidence=conf,
            converged=False,
            reason="low_confidence",
        )
    return ServoResult(
        x=nx,
        y=ny,
        shift_x=int(nx) - int(point[0]),
        shift_y=int(ny) - int(point[1]),
        confidence=conf,
        converged=shift_pts <= float(tolerance_px),
        reason="ok" if shift_pts <= float(tolerance_px) else "shifted",
    )
