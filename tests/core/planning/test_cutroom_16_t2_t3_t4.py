"""Section 5 Phase 2 (CutRoom #535): 16-T2 overlays, 16-T3 keyframes, and 16-T4 captions & export."""
from __future__ import annotations

import hashlib
from pathlib import Path
import pytest

from distr.core.planning import cutroom_ops

INTRO_FIXTURE_WIRE = (
    "# decisions-board-type: storyboard\n"
    "# decisions-board-duration: 9.0\n"
    'screen "S01 Intro Hook (0.0s-4.5s)" id=s01\n'
    '  heading "Intro Hook"\n'
    'screen "S02 Logo Reveal (4.5s-9.0s)" id=s02\n'
    '  heading "Logo Reveal"\n'
)


def test_16_t2_layered_video_image_text_overlays_persist_position_size_opacity_and_stacking():
    wire = INTRO_FIXTURE_WIRE
    wire = cutroom_ops.upsert_overlay_layer(
        wire, {"id": "ov-text", "kind": "text", "text": "Decisions AI", "x": 12, "y": 72, "w": 40, "h": 14, "opacity": 0.9, "z_index": 30, "start": 1.0, "duration": 4.0}
    )
    wire = cutroom_ops.upsert_overlay_layer(
        wire, {"id": "ov-video", "kind": "video", "media_path": "clips/intro.mp4", "x": 0, "y": 0, "w": 100, "h": 100, "opacity": 1.0, "z_index": 10, "start": 0.0, "duration": 9.0}
    )
    wire = cutroom_ops.upsert_overlay_layer(
        wire, {"id": "ov-image", "kind": "image", "media_path": "img/logo.png", "x": 76, "y": 8, "w": 18, "h": 18, "opacity": 0.85, "z_index": 20, "start": 0.5, "duration": 8.0}
    )

    # Reload via inspect_timeline and verify stacking order (z_index 10 -> 20 -> 30) and geometry/opacity
    inspected = cutroom_ops.inspect_timeline(wire)
    assert inspected["layer_count"] == 3
    ids = [l["id"] for l in inspected["layers"]]
    assert ids == ["ov-video", "ov-image", "ov-text"]
    by_id = {l["id"]: l for l in inspected["layers"]}
    assert (by_id["ov-image"]["x"], by_id["ov-image"]["y"], by_id["ov-image"]["w"], by_id["ov-image"]["h"]) == (76.0, 8.0, 18.0, 18.0)
    assert by_id["ov-image"]["opacity"] == 0.85
    assert by_id["ov-text"]["opacity"] == 0.9


def test_16_t3_add_move_delete_keyframes_and_interpolate_start_middle_end():
    wire = cutroom_ops.upsert_overlay_layer(
        INTRO_FIXTURE_WIRE,
        {"id": "ov-logo", "kind": "image", "x": 10, "y": 20, "w": 20, "h": 20, "opacity": 0.0, "z_index": 20, "start": 0.0, "duration": 6.0},
    )
    wire = cutroom_ops.add_layer_keyframe(wire, "ov-logo", time_s=0.0, x=10, y=20, scale=0.5, opacity=0.0)
    wire = cutroom_ops.add_layer_keyframe(wire, "ov-logo", time_s=2.0, x=50, y=40, scale=1.0, opacity=1.0)
    wire = cutroom_ops.add_layer_keyframe(wire, "ov-logo", time_s=6.0, x=70, y=60, scale=1.5, opacity=0.5)

    # Move middle keyframe from 2.0s to 3.0s
    wire = cutroom_ops.move_layer_keyframe(wire, "ov-logo", from_time_s=2.0, to_time_s=3.0)
    layer = cutroom_ops.inspect_timeline(wire)["layers"][0]

    # Check start (0.0s), middle (1.5s & 3.0s), and end (6.0s)
    at_start = cutroom_ops.interpolate_layer_keyframes(layer, 0.0)
    assert at_start == {"x": 10.0, "y": 20.0, "scale": 0.5, "opacity": 0.0}

    at_quarter = cutroom_ops.interpolate_layer_keyframes(layer, 1.5)
    assert at_quarter == {"x": 30.0, "y": 30.0, "scale": 0.75, "opacity": 0.5}

    at_mid = cutroom_ops.interpolate_layer_keyframes(layer, 3.0)
    assert at_mid == {"x": 50.0, "y": 40.0, "scale": 1.0, "opacity": 1.0}

    at_end = cutroom_ops.interpolate_layer_keyframes(layer, 6.0)
    assert at_end == {"x": 70.0, "y": 60.0, "scale": 1.5, "opacity": 0.5}

    # Delete middle keyframe -> interpolation now spans 0.0s -> 6.0s linearly
    wire = cutroom_ops.delete_layer_keyframe(wire, "ov-logo", time_s=3.0)
    layer_after = cutroom_ops.inspect_timeline(wire)["layers"][0]
    at_mid_after = cutroom_ops.interpolate_layer_keyframes(layer_after, 3.0)
    assert at_mid_after == {"x": 40.0, "y": 40.0, "scale": 1.0, "opacity": 0.25}


def test_16_t4_caption_timing_style_reload_export_and_source_untouched(tmp_path: Path):
    source_vtt = tmp_path / "source_intro.vtt"
    source_vtt.write_text("WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nOriginal caption\n", encoding="utf-8")
    source_sha = hashlib.sha256(source_vtt.read_bytes()).hexdigest()

    wire = cutroom_ops.upsert_overlay_layer(
        INTRO_FIXTURE_WIRE,
        {"id": "cap-main", "kind": "captions", "media_path": "source_intro.vtt", "x": 10, "y": 82, "w": 80, "h": 12, "opacity": 1.0, "z_index": 50, "start": 0.0, "duration": 9.0},
    )
    wire = cutroom_ops.update_caption_cues_and_style(
        wire,
        "cap-main",
        cues=[
            {"start": 0.5, "end": 3.5, "text": "Meet Decisions AI"},
            {"start": 4.0, "end": 8.5, "text": "Plan, inspect, and ship"},
        ],
        style={"font_size": 24, "color": "#ffffff", "bg_color": "rgba(13,22,66,0.85)", "position": "bottom"},
    )

    # Reload via inspect_timeline and export sidecar VTT
    reloaded_layer = cutroom_ops.inspect_timeline(wire)["layers"][0]
    assert len(reloaded_layer["cues"]) == 2
    assert reloaded_layer["caption_style"]["font_size"] == 24
    exported_vtt = tmp_path / "export_intro.vtt"
    exported_vtt.write_text(cutroom_ops.render_caption_vtt(reloaded_layer), encoding="utf-8")
    vtt_text = exported_vtt.read_text(encoding="utf-8")
    assert "00:00:00.500 --> 00:00:03.500" in vtt_text
    assert "Meet Decisions AI" in vtt_text
    assert "font-size: 24px;" in vtt_text

    # Original source file is 100% untouched
    assert hashlib.sha256(source_vtt.read_bytes()).hexdigest() == source_sha
