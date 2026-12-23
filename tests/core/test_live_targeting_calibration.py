"""Tests for Lock-On Pillar C: ScreenTransform, startup fiducial self-test, visual-servo fallback.

Covers:
- ``ScreenTransform`` point<->pixel round trip and containment.
- ``fit_transform_from_fiducials`` recovering known scale/offset and reporting residual.
- ``detect_fiducial_centers`` clustering magenta markers.
- ``run_fiducial_self_test`` happy path (+ persistence), pointer-space mismatch,
  and missing-fiducial refusal.
- ``find_template_shift`` / ``visual_servo_point`` correcting a moved target
  (no-AX surfaces) and refusing low-confidence matches.
- ``LiveDesktopRuntimeBridge.run_startup_calibration`` driving the overlay +
  capture hooks end to end.
"""

from __future__ import annotations

import base64
from io import BytesIO
from types import SimpleNamespace

import numpy as np
from PIL import Image, ImageDraw
import pytest

from distr.core.agent.services.live.targeting_calibration import (
    CalibrationReport,
    ScreenTransform,
    calibration_store_path,
    detect_fiducial_centers,
    fiducial_desktop_points,
    find_template_shift,
    fit_transform_from_fiducials,
    load_saved_calibration,
    run_fiducial_self_test,
    transform_for_display,
    visual_servo_point,
)


def _display(display_id="1", x=0, y=0, w=100, h=50):
    return SimpleNamespace(display_id=display_id, x=x, y=y, width=w, height=h)


# ---------------------------------------------------------------------------
# 1. ScreenTransform
# ---------------------------------------------------------------------------


def test_screen_transform_point_pixel_roundtrip_and_contains():
    tr = transform_for_display(_display(x=-1920, y=0, w=100, h=50), (200, 100))
    assert tr.scale_x == pytest.approx(2.0)
    assert tr.scale_y == pytest.approx(2.0)
    assert tr.source == "computed"

    px, py = tr.point_to_pixel(-1920 + 30, 10)
    assert (px, py) == (60.0, 20.0)
    rx, ry = tr.pixel_to_point(px, py)
    assert rx == pytest.approx(-1890)
    assert ry == pytest.approx(10)
    assert tr.round_trip_px_error(-1890, 10) == pytest.approx(0.0)

    assert tr.contains_point(-1920, 0)
    assert tr.contains_point(-1821, 49)
    assert not tr.contains_point(-1921, 0)
    assert not tr.contains_point(-1920 + 100, 10)

    d = tr.to_dict()
    assert d["display_id"] == "1" and d["scale_x"] == 2.0 and d["origin_x"] == -1920


def test_fit_transform_from_fiducials_recovers_scale_offset_and_residual():
    other = _display(display_id="5", x=1512, y=0, w=200, h=100)
    desk_pts = [(1600, 12), (1700, 12), (1600, 80), (1700, 80), (1650, 46)]
    # True affine: px = 3.2 + 2.5 * (dx - origin_x); py = -1.4 + 1.5 * (dy - origin_y)
    pix_pts = [
        (3.2 + 2.5 * (dx - 1512), -1.4 + 1.5 * (dy - 0))
        for dx, dy in desk_pts
    ]
    tr, residual = fit_transform_from_fiducials(
        desk_pts,
        pix_pts,
        display_id="5",
        origin_x=1512,
        origin_y=0,
        width=200,
        height=100,
        capture_width=500,
        capture_height=150,
    )
    assert tr.source == "fiducial"
    assert tr.scale_x == pytest.approx(2.5, abs=1e-6)
    assert tr.scale_y == pytest.approx(1.5, abs=1e-6)
    assert tr.offset_x == pytest.approx(3.2, abs=1e-6)
    assert tr.offset_y == pytest.approx(-1.4, abs=1e-6)
    assert residual == pytest.approx(0.0, abs=1e-6)
    # Round trip back to desktop points.
    dx, dy = tr.pixel_to_point(3.2 + 2.5 * 88, -1.4 + 1.5 * 46)
    assert dx == pytest.approx(1600.0) and dy == pytest.approx(46.0)

    with pytest.raises(ValueError):
        fit_transform_from_fiducials([(1, 1)], [(2, 2)], display_id="x", origin_x=0, origin_y=0, width=1, height=1, capture_width=1, capture_height=1)


# ---------------------------------------------------------------------------
# 2. Fiducial detection + self-test
# ---------------------------------------------------------------------------


def test_detect_fiducial_centers_finds_magenta_clusters_sorted():
    img = Image.new("RGB", (300, 200), (20, 24, 30))
    d = ImageDraw.Draw(img)
    marks = [(250, 150), (50, 40), (150, 95)]
    for x, y in marks:
        d.ellipse((x - 5, y - 5, x + 5, y + 5), fill=(255, 0, 255))
        d.ellipse((x - 2, y - 2, x + 2, y + 2), fill=(17, 24, 39))  # hollow centre like the overlay ring
    centers = detect_fiducial_centers(img)
    assert len(centers) == 3
    # Sorted top-to-bottom (24 px bands), then left-to-right.
    assert centers[0][0] == pytest.approx(50, abs=2) and centers[0][1] == pytest.approx(40, abs=2)
    assert centers[1][0] == pytest.approx(150, abs=2) and centers[1][1] == pytest.approx(95, abs=2)
    assert centers[2][0] == pytest.approx(250, abs=2) and centers[2][1] == pytest.approx(150, abs=2)
    # No magenta → nothing detected.
    assert detect_fiducial_centers(Image.new("RGB", (60, 40), (30, 30, 30))) == []


def _capture_with_markers(pts, *, scale=2.0, origin_x=0, origin_y=0, size=(200, 100), draw_markers=True):
    img = Image.new("RGB", size, (20, 20, 20))
    if draw_markers:
        d = ImageDraw.Draw(img)
        for x, y in pts:
            px = (x - origin_x) * scale
            py = (y - origin_y) * scale
            d.ellipse((px - 6, py - 6, px + 6, py + 6), fill=(255, 0, 255))
    return img


def test_run_fiducial_self_test_ok_saves_and_loads_report(tmp_path):
    disp = _display(display_id="1", x=0, y=0, w=100, h=50)
    expected_pts = fiducial_desktop_points(disp)
    shown: list = []

    def show(points):
        shown.extend(points)

    report = run_fiducial_self_test(
        disp,
        show_fiducials=show,
        capture=lambda: _capture_with_markers(expected_pts),
        pointer_probe=lambda x, y: (x, y),
        root=tmp_path,
    )
    assert isinstance(report, CalibrationReport)
    assert report.ok is True
    assert report.reason == "ok"
    assert report.fiducials_expected == 5
    assert report.fiducials_detected == 5
    assert report.fiducials_matched == 5
    assert report.max_error_px <= report.tolerance_px
    assert report.transform is not None
    assert report.transform["source"] == "fiducial"
    assert report.transform["scale_x"] == pytest.approx(2.0, abs=0.05)
    assert report.transform["scale_y"] == pytest.approx(2.0, abs=0.05)
    assert report.pointer_check is not None and report.pointer_check["ok"] is True
    assert shown == expected_pts

    # Persisted under the calibration store and loadable back.
    path = calibration_store_path("1", 100, 50, root=tmp_path)
    assert path.is_file()
    assert report.saved_path == str(path)
    saved = load_saved_calibration("1", 100, 50, root=tmp_path)
    assert saved is not None and saved["ok"] is True and saved["display_id"] == "1"


def test_run_fiducial_self_test_flags_pointer_space_mismatch(tmp_path):
    disp = _display(display_id="3", x=-1920, y=0, w=100, h=50)
    pts = fiducial_desktop_points(disp)

    report = run_fiducial_self_test(
        disp,
        show_fiducials=lambda _p: None,
        capture=lambda: _capture_with_markers(pts, origin_x=-1920, origin_y=0),
        # Pointer lands 10 px away from where desktop coordinates say it should.
        pointer_probe=lambda x, y: (x + 10, y),
        root=tmp_path,
    )
    assert report.ok is False
    assert report.reason == "pointer_space_mismatch"
    assert report.pointer_check is not None
    assert report.pointer_check["ok"] is False
    assert report.pointer_check["error_px"] == pytest.approx(10.0, abs=0.01)
    # Transform itself still fitted fine.
    assert report.max_error_px <= report.tolerance_px


def test_run_fiducial_self_test_reports_missing_fiducials_and_hide_is_called(tmp_path):
    disp = _display()
    hidden: list[bool] = []
    report = run_fiducial_self_test(
        disp,
        show_fiducials=lambda _p: None,
        capture=lambda: _capture_with_markers([], draw_markers=False),
        hide_fiducials=lambda: hidden.append(True),
        root=tmp_path,
    )
    assert report.ok is False
    assert report.reason == "fiducials_not_detected"
    assert report.fiducials_detected == 0
    assert hidden == [True]
    assert report.transform is None


# ---------------------------------------------------------------------------
# 3. Visual-servo fallback
# ---------------------------------------------------------------------------


def _textured_frames():
    rng = np.random.RandomState(42)
    ref = np.full((100, 200), 30, dtype=np.uint8)
    tex = rng.randint(40, 240, size=(24, 40)).astype(np.uint8)
    ref[32:56, 80:120] = tex  # patch centred on pixel (100, 44)
    cur = np.full((100, 200), 30, dtype=np.uint8)
    cur[32 - 6 : 56 - 6, 80 + 10 : 120 + 10] = tex  # same texture moved by (+10, -6) px
    return Image.fromarray(ref), Image.fromarray(cur)


def test_find_template_shift_and_visual_servo_point_correct_a_moved_target():
    ref, cur = _textured_frames()
    shift = find_template_shift(ref, cur, center_px=(100, 44), max_shift=30)
    assert shift is not None
    dx, dy, conf = shift
    assert (dx, dy) == (10, -6)
    assert conf > 0.95

    bounds = {"x": 0, "y": 0, "width": 100, "height": 50}  # 2 capture px per desktop point
    res = visual_servo_point(ref, cur, bounds=bounds, point=(50, 22), search_radius_px=30)
    assert res.reason == "shifted"
    assert (res.x, res.y) == (55, 19)
    assert (res.shift_x, res.shift_y) == (5, -3)
    assert res.confidence > 0.9
    assert res.converged is False

    # Unchanged frame → zero shift, converged.
    same = visual_servo_point(ref, ref, bounds=bounds, point=(50, 22), search_radius_px=30)
    assert same.converged is True
    assert (same.x, same.y) == (50, 22) and (same.shift_x, same.shift_y) == (0, 0)


def test_visual_servo_low_confidence_keeps_original_point():
    rng = np.random.RandomState(7)
    # Textured reference patch vs a black current frame → match is far too poor to trust.
    noise_patch = rng.randint(0, 255, size=(100, 200)).astype(np.uint8)
    black = np.full((100, 200), 0, dtype=np.uint8)
    ref = Image.fromarray(noise_patch)
    cur = Image.fromarray(black)
    bounds = {"x": 0, "y": 0, "width": 100, "height": 50}
    res = visual_servo_point(ref, cur, bounds=bounds, point=(50, 22), search_radius_px=20)
    assert res.reason == "low_confidence"
    assert res.converged is False
    assert (res.x, res.y) == (50, 22)
    assert (res.shift_x, res.shift_y) == (0, 0)
    # A flat / near-uniform patch has no texture to match on → refused, original point kept.
    flat = Image.fromarray(np.full((100, 200), 240, dtype=np.uint8))
    flat_res = visual_servo_point(flat, flat, bounds=bounds, point=(50, 22), search_radius_px=20)
    assert flat_res.reason == "template_unavailable"
    assert flat_res.converged is False
    assert (flat_res.x, flat_res.y) == (50, 22)
    # Out-of-frame patch → template_unavailable, original point kept.
    small = Image.fromarray(rng.randint(0, 255, size=(20, 20)).astype(np.uint8))
    oob = visual_servo_point(small, small, bounds=bounds, point=(50, 22), search_radius_px=4)
    assert oob.reason in ("template_unavailable", "low_confidence")
    assert (oob.x, oob.y) == (50, 22)


# ---------------------------------------------------------------------------
# 4. Bridge wiring: run_startup_calibration drives overlay + capture
# ---------------------------------------------------------------------------


def test_bridge_run_startup_calibration_uses_overlay_and_capture(monkeypatch):
    from distr.gui.oracle.live_runtime import LiveDesktopRuntimeBridge
    from distr.gui.oracle.live_panel import LiveDisplayOption

    displays = (
        LiveDisplayOption("1", "Built-in Retina", 100, 50, 0, 0, is_primary=True),
    )
    bridge = LiveDesktopRuntimeBridge(
        tool_executor=lambda _n, _a: {"ok": True},
        require_foreground_approval=False,
    )

    shown: list[tuple[int, int]] = []

    class FakeAnnotationState:
        def show_annotation(self, kind, x, y, **kw):
            assert kind == "point"
            assert str(kw.get("semantic_color", "")).lower() == "#ff00ff"
            shown.append((int(x), int(y)))
            return SimpleNamespace(id="calib")

        def clear(self, clear_backdrop=False):
            shown.clear()

    bridge.annotation_state = FakeAnnotationState()

    def fake_capture():
        # Render the markers the overlay just showed into a 2x capture payload.
        img = Image.new("RGB", (200, 100), (20, 20, 20))
        d = ImageDraw.Draw(img)
        for x, y in shown:
            px, py = x * 2, y * 2
            d.ellipse((px - 6, py - 6, px + 6, py + 6), fill=(255, 0, 255))
        buf = BytesIO()
        img.save(buf, format="PNG")
        return {"data": base64.b64encode(buf.getvalue()).decode("ascii")}

    rep = bridge.run_startup_calibration(displays, capture_fn=fake_capture, save=False)
    assert rep is not None
    assert rep["ok"] is True
    assert rep["reason"] == "ok"
    assert rep["fiducials_expected"] == 5
    assert rep["fiducials_detected"] == 5
    assert rep["transform"]["scale_x"] == pytest.approx(2.0, abs=0.05)
    assert bridge.last_calibration_report == rep
    assert bridge._calibration_ok is True

    # No capture_fn → nothing to calibrate.
    assert bridge.run_startup_calibration(displays, capture_fn=None, save=False) is None
