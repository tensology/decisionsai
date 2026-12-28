"""Parity and latency tests for Phase 1 Rust perception kernels (`decisions_native`)."""

from __future__ import annotations

import time

import pytest

from distr.core.agent.services.live.basejump_reflex import (
    detect_local_pane_scroll,
    detect_local_pane_scroll_bytes,
)
from distr.core.agent.services.live.zoom_grounder import (
    ZoomRegion,
    verify_zoom_patch_bytes,
    verify_zoom_patch_unchanged,
)
from tests.core.test_opensky_phase1_precision import _striped_pane_image


def test_zero_copy_zoom_patch_and_scroll_bytes_parity() -> None:
    before = _striped_pane_image(offset_y=0, clock_val=1)
    clock_only = _striped_pane_image(offset_y=0, clock_val=5)
    scrolled = _striped_pane_image(offset_y=-24, clock_val=1)
    w, h = before.size
    b_raw = before.tobytes()
    c_raw = clock_only.tobytes()
    s_raw = scrolled.tobytes()

    region = ZoomRegion(x=100, y=200, w=400, h=400)
    ok_same, diff_same = verify_zoom_patch_bytes(b_raw, c_raw, w, h, region)
    assert ok_same is True and diff_same == 0.0

    ok_moved, diff_moved = verify_zoom_patch_bytes(b_raw, s_raw, w, h, region)
    assert ok_moved is False and diff_moved > 4.0

    # Parity with PIL wrapper
    assert verify_zoom_patch_unchanged(before, clock_only, region)[0] is True
    assert verify_zoom_patch_unchanged(before, scrolled, region)[0] is False

    # Directional scroll over raw bytes
    r_clock = detect_local_pane_scroll_bytes(b_raw, c_raw, w, h, x_norm=350, y_norm=500, dy=200)
    assert r_clock.moved is False
    r_down = detect_local_pane_scroll_bytes(b_raw, s_raw, w, h, x_norm=350, y_norm=500, dy=200)
    assert r_down.moved is True and r_down.direction_matched is True and r_down.estimated_delta_px < 0
    r_pil = detect_local_pane_scroll(before, scrolled, x_norm=350, y_norm=500, dy=200)
    assert r_pil.moved is True and r_pil.direction_matched is True


def test_rust_native_kernels_if_compiled_are_sub_5ms() -> None:
    try:
        import decisions_native
    except Exception:
        pytest.skip("decisions_native not installed in this environment")
    if not hasattr(decisions_native, "detect_local_pane_scroll_rgb"):
        pytest.skip("decisions_native wheel not yet rebuilt with new kernels")

    before = _striped_pane_image(offset_y=0, clock_val=1)
    scrolled = _striped_pane_image(offset_y=-24, clock_val=1)
    w, h = before.size
    b_raw = before.tobytes()
    s_raw = scrolled.tobytes()

    # Warm + measure 10 runs
    decisions_native.detect_local_pane_scroll_rgb(b_raw, s_raw, w, h, 140, 150, 200)
    t0 = time.perf_counter()
    for _ in range(10):
        moved, dir_ok, delta_px, _conf = decisions_native.detect_local_pane_scroll_rgb(
            b_raw, s_raw, w, h, 140, 150, 200
        )
        assert moved is True and dir_ok is True and delta_px < 0
    avg_ms = ((time.perf_counter() - t0) * 1000.0) / 10.0
    assert avg_ms < 5.0, f"Expected sub-5ms Rust scroll kernel, got {avg_ms:.2f} ms"
