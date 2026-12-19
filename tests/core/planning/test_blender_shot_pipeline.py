"""End-to-end tests for the Blender-driven shot pipeline (markers -> keyframes -> chunks -> stitch)."""

from __future__ import annotations

import io
import json
import math
import shutil
import struct
import subprocess
import wave
from pathlib import Path

import cv2
import numpy as np
import pytest
from PIL import Image

from distr.core.planning import blender_previz as bp
from distr.core.planning import blender_shot_pipeline as bsp


def _make_wav(path: Path, duration_s: float = 5.0, rate: int = 24000) -> Path:
    buf = io.BytesIO()
    n = int(round(rate * duration_s))
    rng = np.random.default_rng(42)
    t = np.arange(n, dtype=np.float64) / float(rate)
    # Non-periodic broadband chirp + beat clicks so cross-correlation lag is unambiguous
    sig = 0.35 * np.sin(2.0 * math.pi * (220.0 + 95.0 * t) * t) + 0.18 * rng.normal(0.0, 1.0, size=n)
    pcm = np.clip(sig * 16000.0, -32000, 32000).astype("<i2")
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(pcm.tobytes())
    path.write_bytes(buf.getvalue())
    return path


def _make_interpolated_chunk(first_png: Path, last_png: Path, out_mp4: Path, *, duration_s: float, fps: int = 24) -> Path:
    """Create a smooth synthetic chunk interpolating from Blender first_frame to last_frame."""
    a = cv2.imread(str(first_png))
    b = cv2.imread(str(last_png))
    assert a is not None and b is not None
    h, w = a.shape[:2]
    b = cv2.resize(b, (w, h), interpolation=cv2.INTER_AREA)
    total = max(2, int(round(duration_s * fps)))
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    writer = cv2.VideoWriter(str(out_mp4), fourcc, float(fps), (w, h))
    for i in range(total):
        t = i / float(total - 1)
        blended = cv2.addWeighted(a, 1.0 - t, b, t, 0.0)
        writer.write(blended)
    writer.release()
    return out_mp4


def _make_bad_chunk(out_mp4: Path, *, duration_s: float, fps: int = 24) -> Path:
    """Create a bad chunk with an abrupt internal hard cut and wrong end color."""
    total = max(4, int(round(duration_s * fps)))
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    writer = cv2.VideoWriter(str(out_mp4), fourcc, float(fps), (320, 180))
    dark = np.full((180, 320, 3), (10, 10, 10), dtype=np.uint8)
    bright = np.full((180, 320, 3), (250, 250, 250), dtype=np.uint8)
    for i in range(total):
        writer.write(dark if i < total // 2 else bright)
    writer.release()
    return out_mp4


def test_parse_shot_markers_rejects_oversized_shot_with_split_recommendation():
    markers = [
        {"name": "SHOT:s01_intro", "frame": 1},
        {"name": "SHOT:s02_too_long", "frame": 25},
        {"name": "SHOT:s03_end", "frame": 169},
    ]
    parsed = bsp.parse_shot_markers(markers, fps=24.0, frame_end=192, max_duration_s=4.0)
    assert parsed["valid"] is False
    assert len(parsed["split_required"]) == 1
    bad = parsed["split_required"][0]
    assert bad["shot_id"] == "s02_too_long"
    assert bad["duration_s"] == 6.0
    assert bad["recommended_split_frames"] == [97]


def _create_5shot_test_blend(blend_path: Path) -> None:
    blender_bin, _ = bp.find_blender()
    assert blender_bin, "Blender is required"
    builder = blend_path.with_suffix(".py")
    builder.write_text(
        f"""
import bpy
bpy.ops.wm.read_factory_settings(use_empty=True)
s = bpy.context.scene
s.render.fps = 24
s.frame_start = 1
s.frame_end = 120
s.render.resolution_x = 320
s.render.resolution_y = 180

# World
s.world = bpy.data.worlds.new("Stage")
s.world.use_nodes = True
s.world.node_tree.nodes["Background"].inputs[0].default_value = (0.02, 0.05, 0.12, 1.0)

# Camera animated across 5 shots (1..24, 25..48, 49..72, 73..96, 97..120)
cam_data = bpy.data.cameras.new("MainCam")
cam_data.lens = 35.0
cam = bpy.data.objects.new("MainCam", cam_data)
s.collection.objects.link(cam)
s.camera = cam
for f, loc in [(1, (0, -7, 1.5)), (24, (0, -6, 1.5)), (48, (1.5, -5.5, 1.6)), (72, (3.0, -4.0, 1.5)), (96, (0.5, -4.2, 1.8)), (120, (0, -8.0, 1.6))]:
    cam.location = loc
    cam.rotation_euler = (1.45, 0.0, 0.0)
    cam.keyframe_insert(data_path="location", frame=f)
    cam.keyframe_insert(data_path="rotation_euler", frame=f)

# Subject cube with warm golden material
bpy.ops.mesh.primitive_uv_sphere_add(location=(0, 0, 1.2))
hero = bpy.context.object
hero.name = "Hero"
mat = bpy.data.materials.new("Gold")
mat.use_nodes = True
mat.node_tree.nodes["Principled BSDF"].inputs["Base Color"].default_value = (0.85, 0.45, 0.10, 1.0)
hero.data.materials.append(mat)
for f, loc in [(1, (0, 0, 1.0)), (48, (0, 0, 1.4)), (96, (0.2, 0, 1.3)), (120, (0, 0, 1.2))]:
    hero.location = loc
    hero.keyframe_insert(data_path="location", frame=f)

# Light
ldata = bpy.data.lights.new("Key", "POINT")
ldata.energy = 800
light = bpy.data.objects.new("Key", ldata)
light.location = (-2, -4, 4)
s.collection.objects.link(light)

# 5 authoritative Blender timeline markers
for f, name in [(1, "SHOT:s01_awaken"), (25, "SHOT:s02_burst"), (49, "SHOT:s03_rear_entry"), (73, "SHOT:s04_scream"), (97, "SHOT:s05_lockup")]:
    s.timeline_markers.new(name, frame=f)

bpy.ops.wm.save_as_mainfile(filepath={str(blend_path)!r})
""",
        encoding="utf-8",
    )
    subprocess.run([blender_bin, "--background", "--python-exit-code", "1", "--python", str(builder)], check=True, capture_output=True, timeout=60)


@pytest.mark.skipif(not bp.find_blender()[0] or not shutil.which("ffmpeg"), reason="Blender and FFmpeg required")
def test_end_to_end_5shot_blender_marker_pipeline_with_rejection_retry_and_repro(tmp_path: Path):
    blend_path = tmp_path / "five_shot_scene.blend"
    _create_5shot_test_blend(blend_path)

    char_ref = tmp_path / "character_bible.png"
    Image.new("RGB", (320, 180), (180, 110, 40)).save(char_ref, format="PNG")
    logo_png = tmp_path / "brand_logo.png"
    Image.new("RGBA", (200, 60), (255, 255, 255, 255)).save(logo_png, format="PNG")
    audio_wav = _make_wav(tmp_path / "master.wav", duration_s=5.0)

    beat_sheet = [
        {"shot_id": "s01_awaken", "action": "Oracle blooms over dark reflective floor", "start_state": "Empty dark stage", "end_state": "Glowing orb centered", "expression": ""},
        {"shot_id": "s02_burst", "action": "Llama bursts face-first through the orb and lands", "start_state": "Emerging through glass", "end_state": "Planted on four hooves", "expression": "smirk"},
        {"shot_id": "s03_rear_entry", "action": "Waveform darts under tail into backside", "start_state": "Waveform approaching rear", "end_state": "Glow inside hindquarters", "expression": "startled"},
        {"shot_id": "s04_scream", "action": "Llama opens mouth once and blasts waveform forward", "start_state": "Glow rising up throat", "end_state": "Waveform blasting straight out", "expression": "scream"},
        {"shot_id": "s05_lockup", "action": "Llama settles into confident stance beside Oracle; final logo", "start_state": "Pulling back from scream", "end_state": "Confident wide stance", "expression": "grin"},
    ]
    timing_map = [
        {"shot_id": "s01_awaken", "start_s": 0.0},
        {"shot_id": "s02_burst", "start_s": 1.0},
        {"shot_id": "s03_rear_entry", "start_s": 2.0},
        {"shot_id": "s04_scream", "start_s": 3.0},
        {"shot_id": "s05_lockup", "start_s": 4.0},
    ]
    composites = [
        {"id": "official_logo", "asset_path": str(logo_png), "start_s": 4.2, "end_s": 5.0, "x": 25, "y": 50, "width_pct": 30},
    ]

    prompts_seen: dict[str, str] = {}

    def fake_provider(submission: dict, out_mp4: Path, attempt: int) -> Path:
        sid = submission["shot_id"]
        prompts_seen[sid] = submission["prompt"]
        # Verify character reference is attached to EVERY shot
        assert str(char_ref) in submission["character_refs"]
        # Force shot 3 attempt 1 to fail validation so we prove rejection + automatic regeneration
        if sid == "s03_rear_entry" and attempt == 1:
            return _make_bad_chunk(out_mp4, duration_s=submission["duration_s"])
        return _make_interpolated_chunk(
            Path(submission["first_frame"]),
            Path(submission["last_frame"]),
            out_mp4,
            duration_s=submission["duration_s"],
        )

    out1 = tmp_path / "run1"
    report1 = bsp.run_blender_shot_pipeline(
        blend_path,
        beat_sheet=beat_sheet,
        character_refs=[char_ref],
        out_dir=out1,
        model_id="pixazo:seedance-2-5-flash/first-last-frame-to-video",
        audio_path=audio_wav,
        audio_timing_map=timing_map,
        composited_elements=composites,
        max_retries=2,
        provider_runner=fake_provider,
    )

    assert report1["status"] == "completed"
    assert report1["shot_count"] == 5
    assert report1["accepted_count"] == 5
    assert (out1 / "final_stitched.mp4").is_file()
    assert (out1 / "validation_report.json").is_file()

    # Shot 3 was rejected on attempt 1 and regenerated on attempt 2!
    s3 = next(s for s in report1["shots"] if s["shot_id"] == "s03_rear_entry")
    assert s3["passed"] is True
    assert s3["attempt_count"] == 2
    assert s3["attempts"][0]["passed"] is False
    assert s3["attempts"][1]["passed"] is True

    # Each shot prompt contains ONLY its own beat (never the whole story) and forbids logos
    assert "Oracle blooms" in prompts_seen["s01_awaken"]
    assert "blasts waveform" not in prompts_seen["s01_awaken"]
    assert "DO NOT REPEAT" in prompts_seen["s04_scream"]
    assert "startled" in prompts_seen["s04_scream"]
    assert "no logos" in prompts_seen["s05_lockup"].lower()

    # Assembly used zero transition effects, preserved audio, matched timing map, composited logo
    asm = report1["assembly"]
    assert asm["transition_effects_used"] == 0
    assert asm["audio_preserved"] is True
    assert asm["audio_sync"]["aligned"] is True
    assert asm["all_cuts_within_tolerance"] is True
    assert asm["composited_elements"] == ["official_logo"]

    # Reproducibility check: re-running from scratch produces identical 5-shot marker structure
    out2 = tmp_path / "run2"
    report2 = bsp.run_blender_shot_pipeline(
        blend_path,
        beat_sheet=beat_sheet,
        character_refs=[char_ref],
        out_dir=out2,
        model_id="pixazo:seedance-2-5-flash/first-last-frame-to-video",
        audio_path=audio_wav,
        audio_timing_map=timing_map,
        composited_elements=composites,
        max_retries=2,
        provider_runner=fake_provider,
    )
    assert report2["status"] == "completed"
    assert [(s["shot_id"], s["start_frame"], s["end_frame"]) for s in report2["shots"]] == [
        (s["shot_id"], s["start_frame"], s["end_frame"]) for s in report1["shots"]
    ]
