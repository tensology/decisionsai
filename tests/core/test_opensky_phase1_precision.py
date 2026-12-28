"""Offline unit and integration tests for Opensky Phase 1 precision & reflex upgrades."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageDraw

from distr.core.agent.services.live.actuator import BaseJumpActuator
from distr.core.agent.services.live.basejump_reflex import (
    RepeatActionGuard,
    detect_local_pane_scroll,
    verified_instant_scroll,
)
from distr.core.agent.services.live.target_resolver import AdaptiveVisionSizer
from distr.core.agent.services.live.zoom_grounder import (
    ZoomBudgetTracker,
    ZoomRegion,
    crop_for_zoom,
    translate_zoom_point,
    verify_zoom_patch_unchanged,
)
from tests.core.test_base_jump_run_mt01_acceptance import (
    _FakeBG,
    _display_1080,
    _patch_window_control,
)


def _striped_pane_image(offset_y: int = 0, *, clock_val: int = 0) -> Image.Image:
    """Create a 400x300 synthetic UI with a scrollable left pane and a ticking top-right clock."""
    img = Image.new("RGB", (400, 300), (245, 245, 248))
    draw = ImageDraw.Draw(img)
    # Static header
    draw.rectangle((0, 0, 400, 30), fill=(30, 34, 42))
    # Ticking clock in top-right corner (unrelated to scroll pane)
    draw.rectangle((330, 4, 392, 26), fill=(255, (clock_val * 53) % 255, (clock_val * 97) % 255))
    # Scrollable list in left-center pane (x=20..260, y=40..270) with unique colored bars
    colors = [
        (210, 60, 60),
        (50, 140, 210),
        (60, 170, 90),
        (190, 130, 40),
        (140, 70, 190),
        (40, 160, 160),
        (200, 90, 140),
        (90, 110, 50),
        (170, 170, 40),
        (70, 90, 200),
    ]
    for i in range(20):
        y0 = 42 + i * 24 + offset_y
        y1 = y0 + 14
        if y1 < 40 or y0 > 270:
            continue
        c = colors[i % len(colors)]
        draw.rectangle((30, max(40, y0), 120 + (i % 4) * 30, min(270, y1)), fill=c)
        # Distinct right-side marker per row
        draw.rectangle((210 + (i % 3) * 12, max(40, y0 + 2), 230 + (i % 3) * 12, min(270, y1 - 2)), fill=(40, 40, 50))
    return img


def test_zoom_region_validation_and_retina_translation() -> None:
    region = ZoomRegion.from_mapping({"x": 400, "y": 300, "w": 200, "h": 150})
    assert region.is_valid()

    # Out-of-bounds or too-small regions must fail
    with pytest.raises(ValueError):
        ZoomRegion.from_mapping({"x": 900, "y": 300, "w": 200, "h": 150})
    with pytest.raises(ValueError):
        ZoomRegion.from_mapping({"x": 100, "y": 100, "w": 5, "h": 50})

    # Center of crop maps to center of region in full-screen 0-1000 coords
    fx, fy = translate_zoom_point(500, 500, region, display_width=1920, display_height=1080)
    assert fx == pytest.approx(500.0)
    assert fy == pytest.approx(375.0)

    # Exact exclusive boundary 1000.0 must be rejected so clicks never escape crop
    with pytest.raises(ValueError):
        translate_zoom_point(1000, 500, region, display_width=1920, display_height=1080)


def test_zoom_patch_stability_and_budget() -> None:
    img1 = _striped_pane_image(offset_y=0, clock_val=1)
    img2_same_region = _striped_pane_image(offset_y=0, clock_val=5)  # only clock changed
    img3_mutated_region = _striped_pane_image(offset_y=-48, clock_val=1)  # pane moved

    region = ZoomRegion(x=100, y=200, w=400, h=400)
    ok_same, diff_same = verify_zoom_patch_unchanged(img1, img2_same_region, region)
    assert ok_same is True and diff_same == 0.0

    ok_moved, diff_moved = verify_zoom_patch_unchanged(img1, img3_mutated_region, region)
    assert ok_moved is False and diff_moved > 4.0

    crop = crop_for_zoom(img1, region, quality=92)
    assert crop.crop_width > 0 and crop.crop_height > 0 and len(crop.crop_jpeg_b64) > 50

    budget = ZoomBudgetTracker(max_zooms=3)
    assert budget.consume()[0] is True
    assert budget.consume()[0] is True
    assert budget.consume()[0] is True
    assert budget.consume()[0] is False


def test_directional_local_pane_scroll_ignores_clock_and_verifies_direction() -> None:
    before = _striped_pane_image(offset_y=0, clock_val=1)
    clock_only = _striped_pane_image(offset_y=0, clock_val=4)
    scrolled_down = _striped_pane_image(offset_y=-24, clock_val=1)  # content moved UP -> dy > 0
    scrolled_up = _striped_pane_image(offset_y=24, clock_val=1)  # content moved DOWN -> dy < 0

    # Unrelated clock tick in top-right must NOT register as pane scroll
    res_clock = detect_local_pane_scroll(before, clock_only, x_norm=350, y_norm=500, dy=200)
    assert res_clock.moved is False

    # Scrolling down (dy > 0) with content shifted UP must pass
    res_down = detect_local_pane_scroll(before, scrolled_down, x_norm=350, y_norm=500, dy=200)
    assert res_down.moved is True
    assert res_down.direction_matched is True
    assert res_down.estimated_delta_px < 0

    # Asking for scroll UP (dy < 0) when content moved UP must fail direction check
    res_wrong = detect_local_pane_scroll(before, scrolled_down, x_norm=350, y_norm=500, dy=-200)
    assert res_wrong.moved is False
    assert res_wrong.direction_matched is False

    # verified_instant_scroll integration with directional coords
    frames = [before, scrolled_up]
    idx = {"i": 0}

    def _cap() -> Image.Image:
        out = frames[min(idx["i"], len(frames) - 1)]
        idx["i"] += 1
        return out

    v_res = verified_instant_scroll(
        lambda: "ok",
        _cap,
        settle_s=0.0,
        x_norm=350,
        y_norm=500,
        dy=-200,
    )
    assert v_res["moved"] is True
    assert v_res["direction_matched"] is True
    assert v_res["estimated_delta_px"] > 0


def test_repeat_action_guard_blind_vs_stepper_vs_stale_scene() -> None:
    guard = RepeatActionGuard(max_blind_repeats=5, max_stepper_repeats=12, max_unchanged_repeats=3)

    # Blind repeats stop on 6th identical call
    for i in range(1, 6):
        v = guard.record("click:Add to Cart", is_stepper=False, scene_changed=True)
        assert v.stopped is False and v.repeat_count == i
    v6 = guard.record("click:Add to Cart", is_stepper=False, scene_changed=True)
    assert v6.stopped is True and v6.repeat_count == 6

    # Intentional stepper (e.g., calendar next month) allowed up to 12 times while scene changes
    guard.reset()
    for i in range(1, 13):
        v = guard.record("click:Next Month", is_stepper=True, scene_changed=True)
        assert v.stopped is False and v.repeat_count == i
    v13 = guard.record("click:Next Month", is_stepper=True, scene_changed=True)
    assert v13.stopped is True and v13.repeat_count == 13

    # Unchanged scene_revision halts early at 3 consecutive repeats even for steppers
    guard.reset()
    assert guard.record("scroll:down", is_stepper=True, scene_changed=False).stopped is False
    assert guard.record("scroll:down", is_stepper=True, scene_changed=False).stopped is False
    v_stale = guard.record("scroll:down", is_stepper=True, scene_changed=False)
    assert v_stale.stopped is True
    assert "scene_revision" in v_stale.reason


def test_adaptive_vision_sizer_steps_down_slow_local_only() -> None:
    sizer = AdaptiveVisionSizer(default_edge=1920, reduced_edge=1024, slow_threshold_s=30.0)
    assert sizer.max_edge_for("ollama", "qwen3-vl:8b") == 1920
    # Hosted providers are not downscaled
    assert sizer.record_latency("openai", "gpt-5", 45.0) is False
    assert sizer.max_edge_for("openai", "gpt-5") == 1920
    # Slow local call (>30s) triggers step-down to 1024px
    assert sizer.record_latency("ollama", "qwen3-vl:8b", 34.2) is True
    assert sizer.max_edge_for("ollama", "qwen3-vl:8b") == 1024


@pytest.mark.asyncio
async def test_actuator_zoom_verb_crop_and_outdated_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_window_control(monkeypatch, owner="Brave Browser")
    frame_seq = [_striped_pane_image(offset_y=0), _striped_pane_image(offset_y=0)]
    call_idx = {"i": 0}

    def _cap() -> dict[str, Any]:
        img = frame_seq[min(call_idx["i"], len(frame_seq) - 1)]
        call_idx["i"] += 1
        return {"pil_image": img}

    actuator = BaseJumpActuator(
        displays=(_display_1080(),),
        background_input=_FakeBG(),
        ax_collector=lambda _d: [],
        vision_caller=lambda _img, _prompt: "{}",
        frame_capturer=_cap,
        foreground_inspector=lambda: {
            "frontmost_owner": "Brave Browser",
            "window_title": "Mailshot",
            "pid": 4242,
            "modal_surface": "",
        },
        diagnostic_root_dir=tmp_path,
        auto_start_keyboard_monitor=False,
    )
    actuator.warm()

    # Valid zoom returns high-res crop without mutating desktop
    res_ok = await actuator.act(
        run_id="zoom-test-1",
        goal={"verb": "zoom", "target": "toolbar", "success_condition": "Inspect close-up"},
        step={"verb": "zoom", "x": 100, "y": 200, "w": 300, "h": 300},
    )
    assert res_ok["ok"] is True
    assert res_ok["acted"] is False
    assert res_ok["observation"]["zoom_region"] == {"x": 100, "y": 200, "w": 300, "h": 300}
    assert len(res_ok["observation"]["crop_jpeg_b64"]) > 50

    # If the target region changes between pre_img and fresh zoom capture, must refuse as outdated
    frame_seq[:] = [_striped_pane_image(offset_y=0), _striped_pane_image(offset_y=-48)]
    call_idx["i"] = 0
    res_stale = await actuator.act(
        run_id="zoom-test-2",
        goal={"verb": "zoom", "target": "toolbar", "success_condition": "Inspect close-up"},
        step={"verb": "zoom", "x": 100, "y": 200, "w": 300, "h": 300},
    )
    assert res_stale["ok"] is False
    assert res_stale["status"] == "refused_zoom_outdated"
    assert res_stale["observation"]["outdated"] is True
