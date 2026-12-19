"""Regression and integration tests for Cut Room shot-to-shot continuity."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import cv2
import numpy as np
import pytest
from PIL import Image

from distr.core.planning import blender_previz as bp
from distr.core.planning import cutroom_continuity as cc
from distr.core.planning import final_render as fr


def _make_solid_mp4(path: Path, *, duration_s: float = 3.0, bgr: tuple[int, int, int] = (180, 60, 30), fps: int = 24) -> Path:
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    writer = cv2.VideoWriter(str(path), fourcc, float(fps), (320, 180))
    frame = np.full((180, 320, 3), bgr, dtype=np.uint8)
    for _ in range(int(round(duration_s * fps))):
        writer.write(frame)
    writer.release()
    return path


def _make_hard_cut_mp4(path: Path, *, duration_s: float = 3.0, fps: int = 24) -> Path:
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    writer = cv2.VideoWriter(str(path), fourcc, float(fps), (320, 180))
    total = int(round(duration_s * fps))
    frame_a = np.full((180, 320, 3), (15, 15, 15), dtype=np.uint8)
    frame_b = np.full((180, 320, 3), (245, 245, 245), dtype=np.uint8)
    for i in range(total):
        writer.write(frame_a if i < total // 2 else frame_b)
    writer.release()
    return path


def _make_ffmpeg_mp4_bytes(tmp_path: Path, name: str, *, duration_s: float = 3.0, color: str = "0x1e3a8a") -> bytes:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "ffmpeg is required"
    out = tmp_path / name
    subprocess.run(
        [
            ffmpeg, "-y", "-v", "error",
            "-f", "lavfi", "-i", f"color=c={color}:s=640x360:d={duration_s:.2f}:r=24",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(out),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    return out.read_bytes()


def test_film_bible_characters_and_continuity_not_truncated(tmp_path: Path):
    long_style = "## Style\n" + ("Photorealistic dark studio wet obsidian floor cyan rim lighting. " * 10)
    bible = (
        f"{long_style}\n"
        "## Tone\nPlayful cinematic confidence.\n"
        "## Palette\nDeep navy, electric cyan, warm amber.\n"
        "## Characters\nCream-furred alpaca mascot wearing midnight-blue utility vest, brass collar tag, tall upright ears.\n"
        "## Continuity\nKeep wet floor reflections, collar tag, and fur grooming identical across every cut.\n"
        "## References\nignored_ref_text\n"
    )
    shots = [
        {"shot_key": "s1", "caption": "Reveal", "start_s": 0.0, "end_s": 3.0, "note": "Mascot enters stage", "start_frame": "s1"},
        {"shot_key": "s2", "caption": "React", "start_s": 3.0, "end_s": 6.0, "note": "Mascot grins at camera", "start_frame": "s2"},
    ]
    plan = fr.plan_render_segments(
        tmp_path,
        board_id=101,
        model_id="pixazo:seedance-2-5-flash/first-last-frame-to-video",
        shots=shots,
        duration_s=6.0,
        film_bible_text=bible,
        character_sheet={"name": "Alpaca", "reference_screens": ["char_turnaround"]},
    )
    assert plan["segment_count"] == 2
    for seg in plan["segments"]:
        assert "Cream-furred alpaca mascot" in seg["prompt"]
        assert "ignored_ref_text" not in seg["prompt"]
    assert plan["segments"][1]["reference_screens"][0] == "__chain_prev__"
    assert "char_turnaround" in plan["segments"][1]["reference_screens"]


def test_duplicate_beats_removed_at_source_and_boundary_shots_single_owner(tmp_path: Path):
    shots = [
        {
            "shot_key": "s1",
            "caption": "Orb Burst",
            "start_s": 0.0,
            "end_s": 2.5,
            "note": "Glass orb shatters into cyan shards; mascot startled jolt",
            "start_frame": "s1",
        },
        {
            "shot_key": "s2",
            "caption": "Scream",
            "start_s": 2.5,
            "end_s": 5.5,
            "note": "Electric lightning wave wraps chest; mascot wide-open scream",
            "start_frame": "s2",
        },
        {
            "shot_key": "s3",
            "caption": "Aftermath",
            "start_s": 5.5,
            "end_s": 7.5,
            "note": "Mascot screams again then recovers into a grin; final logo reveal",
            "start_frame": "s3",
        },
    ]
    audio_cues = [
        {"time_s": 1.2, "label": "burst"},
        {"time_s": 3.4, "label": "scream_peak"},
        {"time_s": 6.4, "label": "grin_resolve"},
    ]
    # 4s max_seg forces split at 4.0s (splitting s2 across segment 0 and segment 1)
    plan = fr.plan_render_segments(
        tmp_path,
        board_id=102,
        model_id="pixazo:seedance-2-5-flash/first-last-frame-to-video",
        shots=shots,
        duration_s=7.5,
        audio_cues=audio_cues,
    )
    cstate = plan["continuity_state"]
    # Duplicate "scream" in s3 was stripped at source
    assert any(d["shot_key"] == "s3" and d["expression"] == "scream" for d in cstate["duplicate_beats_removed"])
    s3_beat = next(b for b in cstate["beat_sheet"] if b["shot_key"] == "s3")
    assert "scream" not in s3_beat["expressions"]
    assert "grin" in s3_beat["expressions"]

    # Every beat has exactly ONE owner segment across the whole plan (no boundary duplication)
    owned_ids = [b["beat_id"] for seg in plan["segments"] for b in seg["continuity"]["owned_beats"]]
    assert len(owned_ids) == len(set(owned_ids)) == len(shots)

    # State changes established in s1 & s2 persist into later segment's incoming state
    seg1_prompt = plan["segments"][1]["prompt"]
    assert "Established incoming state (persist, do not reset)" in seg1_prompt
    assert "orb" in seg1_prompt.lower()
    assert "DO NOT REPEAT" in seg1_prompt
    assert "scream" in seg1_prompt.lower()

    # Composited logo deliverable is detected and forbidden in generation even without burn_overlays
    assert plan["composited_deliverables"]
    for seg in plan["segments"]:
        assert "Do NOT generate or render any logos" in seg["prompt"]


def test_blender_blocking_constraints_and_camera_continuity(tmp_path: Path):
    shots = [
        {"shot_key": "s1", "caption": "Stage", "start_s": 0.0, "end_s": 2.5, "note": "Push in on mascot"},
        {"shot_key": "s2", "caption": "Track", "start_s": 2.5, "end_s": 5.0, "note": "Track right across stage"},
        {"shot_key": "s3", "caption": "Cut", "start_s": 5.0, "end_s": 7.0, "note": "Wide reveal", "join_instruction": "hard_cut"},
    ]
    manifest = {"mode": "generated_3d", "bounds": {"center": [0.0, 0.0, 1.4], "radius": 6.0}, "objects": []}
    spec = bp.build_deterministic_spec(shots, manifest, 7.0, "workbench", False, tmp_path)

    # Continuous join s1 -> s2 must inherit exact cam_end as s2 cam_start (no unmotivated camera reset)
    assert spec["shots"][1]["cam_start"] == spec["shots"][0]["cam_end"]
    assert spec["shots"][1]["target_start"] == spec["shots"][0]["target_end"]

    constraints = cc.extract_blender_constraints(spec, shots)
    assert constraints["available"] is True
    assert constraints["camera_breaks"] == []
    assert constraints["per_shot"]["s1"]["cam_start"] == spec["shots"][0]["cam_start"]

    # If a supplied blocking spec has an unmotivated jump on a continuous join, it is flagged
    broken_spec = {
        "fps": 24,
        "shots": [
            {"shot_key": "s1", "start_s": 0.0, "end_s": 2.5, "camera_move": "push_in", "lens_mm": 35, "cam_start": [0, -5, 1.5], "cam_end": [0, -3, 1.5]},
            {"shot_key": "s2", "start_s": 2.5, "end_s": 5.0, "camera_move": "pan_right", "lens_mm": 35, "cam_start": [4, -8, 3.0], "cam_end": [5, -8, 3.0]},
        ],
    }
    broken_constraints = cc.extract_blender_constraints(broken_spec, shots[:2])
    assert len(broken_constraints["camera_breaks"]) == 1
    assert broken_constraints["camera_breaks"][0]["shot_key"] == "s2"


def test_continuous_chained_joins_do_not_use_dissolve_effects(tmp_path: Path):
    shots = [
        {"shot_key": "s1", "caption": "A", "start_s": 0.0, "end_s": 3.0, "note": "Start", "start_frame": "s1"},
        {"shot_key": "s2", "caption": "B", "start_s": 3.0, "end_s": 6.0, "note": "Continue", "fade_in": 0.6},
    ]
    plan = fr.plan_render_segments(
        tmp_path,
        board_id=103,
        model_id="pixazo:seedance-2-5-flash/first-last-frame-to-video",
        shots=shots,
        duration_s=6.0,
        chain_frames=True,
    )
    assert plan["segment_count"] == 2
    assert plan["segments"][1]["fade_in"] == 0.0
    assert plan["segments"][1]["join_policy"] == "frame_matched_cut"


def test_post_generation_continuity_gate_rejects_seam_reset_and_internal_hard_cut(tmp_path: Path):
    prev_last = tmp_path / "seg-00-last.png"
    Image.new("RGB", (320, 180), (15, 25, 45)).save(prev_last, format="PNG")

    # 1. Abrupt color/lighting reset on continuous join -> REJECTED
    bad_seam_mp4 = _make_solid_mp4(tmp_path / "bad_seam.mp4", duration_s=3.0, bgr=(30, 230, 240))
    seg_plan = {
        "index": 1,
        "duration_s": 3.0,
        "continuity": {"join_type": "continuous", "owned_beats": [{"beat_id": "b2", "join_instruction": "continuous"}]},
    }
    ev_bad = cc.validate_segment_continuity(bad_seam_mp4, segment_plan=seg_plan, prev_last_frame=prev_last, strict=True)
    assert ev_bad["accepted"] is False
    assert any("Seam continuity break" in f for f in ev_bad["failures"])

    # 2. Unauthorized internal hard cut -> REJECTED
    bad_cut_mp4 = _make_hard_cut_mp4(tmp_path / "bad_cut.mp4", duration_s=3.0)
    ev_cut = cc.validate_segment_continuity(bad_cut_mp4, segment_plan=seg_plan, prev_last_frame=None, strict=True)
    assert ev_cut["accepted"] is False
    assert any("unauthorized internal hard cut" in f for f in ev_cut["failures"])

    # 3. Matching seam & smooth continuous clip -> ACCEPTED with inspectable evidence
    good_mp4 = _make_solid_mp4(tmp_path / "good.mp4", duration_s=3.0, bgr=(45, 25, 15))
    ev_ok = cc.validate_segment_continuity(good_mp4, segment_plan=seg_plan, prev_last_frame=prev_last, strict=True)
    assert ev_ok["accepted"] is True
    assert ev_ok["checks"]["seam_continuity"]["passed"] is True
    assert ev_ok["checks"]["internal_continuity"]["passed"] is True
    assert ev_ok["required_state"]["owned_beats"] == ["b2"]


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="ffmpeg/ffprobe required")
def test_end_to_end_job_rejects_bad_shot_and_accepts_clean_sequence_with_composited_logo(tmp_path: Path, monkeypatch):
    pdir = tmp_path / "planning"
    pdir.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (640, 360), (30, 58, 138)).save(pdir / "s1.png", format="PNG")
    logo_png = tmp_path / "official_logo.png"
    Image.new("RGBA", (240, 80), (255, 255, 255, 255)).save(logo_png, format="PNG")

    seg0_bytes = _make_ffmpeg_mp4_bytes(tmp_path, "seg0.mp4", duration_s=3.0, color="0x1e3a8a")
    seg1_bad_bytes = _make_ffmpeg_mp4_bytes(tmp_path, "seg1_bad.mp4", duration_s=3.0, color="0xfef08a")
    seg1_good_bytes = _make_ffmpeg_mp4_bytes(tmp_path, "seg1_good.mp4", duration_s=3.0, color="0x1d4ed8")

    mode = {"seg1": "bad"}
    calls: list[dict] = []

    def fake_submit(*, model_id, prompt, image_paths, video_paths=None, settings=None):
        calls.append({"images": [p.name for p in image_paths], "prompt": prompt})
        return {"provider": "pixazo", "task_id": f"task-{len(calls)}"}

    def fake_poll(*, model_id, task_id, settings=None):
        return {"state": "completed", "urls": [f"https://cdn.example/{task_id}.mp4"], "error": ""}

    def fake_dl(url: str) -> bytes:
        if "task-1" in url or "task-3" in url:
            return seg0_bytes
        return seg1_bad_bytes if mode["seg1"] == "bad" else seg1_good_bytes

    monkeypatch.setattr(fr, "submit_video_task", fake_submit)
    monkeypatch.setattr(fr, "poll_video_task_once", fake_poll)
    monkeypatch.setattr(fr, "download_video_url", fake_dl)

    shots = [
        {"shot_key": "s1", "caption": "Opening", "start_s": 0.0, "end_s": 3.0, "note": "Orb shatters on stage", "start_frame": "s1"},
        {"shot_key": "s2", "caption": "Resolve", "start_s": 3.0, "end_s": 6.0, "note": "Mascot grins; final logo"},
    ]
    plan = fr.plan_render_segments(
        pdir,
        board_id=200,
        model_id="pixazo:seedance-2-5-flash/first-last-frame-to-video",
        shots=shots,
        duration_s=6.0,
        composited_deliverables=[
            {"id": "brand_logo", "kind": "logo", "asset_path": str(logo_png), "start_s": 4.5, "end_s": 6.0, "x": 50, "y": 50, "width_pct": 35}
        ],
    )

    # Run 1: bad seam on segment 2 is REJECTED before entering the timeline
    job_rej = fr.start_final_render_job(pdir, board_id=200, plan=plan, audio=None, background=False)
    assert job_rej["status"] == "failed"
    assert job_rej["segments"][0]["status"] == "completed"
    assert job_rej["segments"][1]["status"] == "rejected"
    assert job_rej["has_video"] is False
    v1_dir = pdir / "final-renders" / "board-200" / "v001"
    assert not (v1_dir / "final.mp4").is_file()
    ev1 = json.loads((v1_dir / "seg-01-evidence.json").read_text(encoding="utf-8"))
    assert ev1["accepted"] is False

    # Run 2: matching seam is ACCEPTED with full evidence + exact post-composited logo
    mode["seg1"] = "good"
    job_ok = fr.start_final_render_job(pdir, board_id=200, plan=plan, audio=None, background=False)
    assert job_ok["status"] == "completed"
    assert job_ok["has_video"] is True
    v2_dir = pdir / "final-renders" / "board-200" / "v002"
    assert (v2_dir / "final.mp4").is_file()
    for idx in (0, 1):
        ev = json.loads((v2_dir / f"seg-{idx:02d}-evidence.json").read_text(encoding="utf-8"))
        assert ev["accepted"] is True
        assert job_ok["segments"][idx]["continuity_evidence"]["accepted"] is True
