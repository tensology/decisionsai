"""Blender-driven shot pipeline for AI video generation (markers -> keyframes -> chunks -> stitch).

Core principle:
  Blender is the single source of truth for shot boundaries, camera blocking, and start/end
  keyframes. The AI video model only generates in-between motion for ONE shot at a time,
  conditioned on Blender's first frame, last frame, locked character reference sheet, and a
  single-shot beat line (never the whole story).

Stages:
  1. Marker extraction      : Parse Blender timeline markers (SHOT:<id>) and reject shots
                              exceeding the provider's max duration with exact split points.
  2. Keyframe render        : Render exact first and last frames per shot at provider resolution.
  3. Optional control passes: Selectable depth/normal passes for control-capable pipelines.
  4. Submission             : Submit one shot at a time with first/last frames + character refs
                              + shot-only beat prompt (no logos, no audio).
  5. Per-shot validation    : Gate each returned chunk against start/end keyframes, character
                              identity, beat-sheet anti-duplication, and camera blocking.
                              Rejected shots are regenerated up to max_retries, never negotiated.
  6. Assemble               : Hard-cut stitch in marker order with FFmpeg (zero transition
                              effects), verify cut alignment to audio timing map, preserve
                              original audio, and apply post-production composited overlays.
  7. Evidence               : Emit per-shot pass/fail receipts in validation_report.json.
"""

from __future__ import annotations

import json
import math
import re
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import cv2
import numpy as np

from distr.core.planning import blender_previz as bp
from distr.core.planning import cutroom_continuity as cc
from distr.core.planning import cutroom_flow as flow
from distr.core.planning import cutroom_sync as sync
from distr.core.planning import gen_models as gm

_EXTRACTOR_PATH = Path(__file__).with_name("blender_shot_extractor.py")
_SHOT_MARKER_RE = re.compile(r"^SHOT:([A-Za-z0-9_-]{1,64})(?::(START|END))?$", re.IGNORECASE)
_CONTROL_PASS_PROVIDERS = frozenset({"local:controlnet-video", "local:wan-control"})


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(path)


# ---------------------------------------------------------------------------
# Provider constraints (Stage 1 / Requirements)
# ---------------------------------------------------------------------------

def get_provider_constraints(model_id: str) -> dict[str, Any]:
    """Read aspect ratio, resolution, fps, and duration limits from the chosen provider."""
    spec = next((row for row in gm.GEN_MODEL_CATALOG if row["id"] == model_id and row["kind"] == "video"), None)
    if not spec:
        raise ValueError(f"Unsupported video model provider: {model_id}")

    res_str = str(spec.get("resolution") or ("480p" if spec["provider"] == "pixazo" else "720p")).lower()
    if "1080" in res_str:
        width, height = 1920, 1080
    elif "480" in res_str:
        width, height = 854, 480
    else:
        width, height = 1280, 720

    return {
        "model_id": spec["id"],
        "provider": spec["provider"],
        "name": spec["name"],
        "max_duration_s": float(spec["duration_s"]),
        "aspect_ratio": "16:9",
        "width": width,
        "height": height,
        "fps": 24,
        "min_images": int(spec.get("min_images") or 0),
        "max_images": int(spec.get("max_images") or 0),
        "supports_first_last": int(spec.get("max_images") or 0) >= 2,
        "supports_control_passes": bool(spec.get("supports_control_passes") or spec["id"] in _CONTROL_PASS_PROVIDERS),
    }


# ---------------------------------------------------------------------------
# Stage 1: Marker extraction
# ---------------------------------------------------------------------------

def parse_shot_markers(
    markers: list[dict[str, Any]],
    *,
    fps: float,
    frame_end: int,
    max_duration_s: float,
    camera_poses: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Parse ordered SHOT:<id> timeline markers into shots and reject any over-duration shot."""
    if fps <= 0:
        raise ValueError("Blender scene fps must be positive.")

    starts: list[tuple[int, str]] = []
    explicit_ends: dict[str, int] = {}
    for m in sorted(markers, key=lambda item: (int(item["frame"]), str(item["name"]))):
        match = _SHOT_MARKER_RE.match(str(m.get("name") or "").strip())
        if not match:
            continue
        sid = match.group(1)
        kind = (match.group(2) or "START").upper()
        fr = int(m["frame"])
        if kind == "END":
            explicit_ends[sid] = fr
        else:
            starts.append((fr, sid))

    if not starts:
        raise ValueError("No SHOT:<id> timeline markers found in Blender scene.")

    seen_ids: set[str] = set()
    shots: list[dict[str, Any]] = []
    oversized: list[dict[str, Any]] = []
    poses = camera_poses or {}

    for idx, (f_start, sid) in enumerate(starts):
        if sid in seen_ids:
            raise ValueError(f"Duplicate shot marker ID '{sid}' in Blender timeline.")
        seen_ids.add(sid)

        if sid in explicit_ends:
            f_end = explicit_ends[sid]
        elif idx + 1 < len(starts):
            f_end = starts[idx + 1][0] - 1
        else:
            f_end = int(frame_end)

        if f_end <= f_start:
            raise ValueError(f"Shot '{sid}' has invalid frame range [{f_start}, {f_end}].")

        frame_count = (f_end - f_start) + 1
        duration_s = round(frame_count / float(fps), 4)
        start_s = round((f_start - starts[0][0]) / float(fps), 4)
        end_s = round(start_s + duration_s, 4)

        shot_row = {
            "index": idx,
            "shot_id": sid,
            "start_frame": f_start,
            "end_frame": f_end,
            "frame_count": frame_count,
            "start_s": start_s,
            "end_s": end_s,
            "duration_s": duration_s,
            "camera_start": poses.get(str(f_start)),
            "camera_end": poses.get(str(f_end)),
        }
        shots.append(shot_row)

        if duration_s > float(max_duration_s) + 1e-4:
            chunks_needed = int(math.ceil(duration_s / float(max_duration_s)))
            step = frame_count // chunks_needed
            split_frames = [f_start + step * k for k in range(1, chunks_needed)]
            oversized.append({
                "shot_id": sid,
                "start_frame": f_start,
                "end_frame": f_end,
                "duration_s": duration_s,
                "max_duration_s": float(max_duration_s),
                "recommended_split_frames": split_frames,
                "reason": (
                    f"Shot '{sid}' is {duration_s:.2f}s, exceeding provider limit {max_duration_s:.2f}s. "
                    f"Split at marker frame(s) {split_frames}."
                ),
            })

    return {
        "fps": round(float(fps), 4),
        "shot_count": len(shots),
        "shots": shots,
        "valid": len(oversized) == 0,
        "split_required": oversized,
    }


def _run_blender_extractor(blend_path: Path, args: list[str], *, timeout: int = 180) -> None:
    blender_bin, _ = bp.find_blender()
    if not blender_bin:
        raise RuntimeError("Blender executable was not found. Install Blender or set BLENDER_BIN.")
    cmd = [
        blender_bin, "--background", str(Path(blend_path).resolve()),
        "--python-exit-code", "1", "--python", str(_EXTRACTOR_PATH),
        "--", *args,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if res.returncode != 0:
        tail = (res.stderr or res.stdout or "").strip().splitlines()[-8:]
        raise RuntimeError(f"Blender extractor failed (exit {res.returncode}): {' | '.join(tail)}")


def extract_markers_from_blend(
    blend_path: Path,
    *,
    out_dir: Path,
    model_id: str,
) -> dict[str, Any]:
    """Stage 1: Extract timeline markers from .blend and enforce provider duration limits."""
    constraints = get_provider_constraints(model_id)
    raw_json = Path(out_dir) / "markers_raw.json"
    _run_blender_extractor(blend_path, ["--mode", "markers", "--out", str(raw_json)], timeout=60)
    raw = json.loads(raw_json.read_text(encoding="utf-8"))
    parsed = parse_shot_markers(
        raw.get("markers") or [],
        fps=float(raw.get("fps") or 24.0),
        frame_end=int(raw.get("frame_end") or 1),
        max_duration_s=constraints["max_duration_s"],
        camera_poses=raw.get("camera_poses") or {},
    )
    parsed["provider_constraints"] = constraints
    parsed["blend_path"] = str(Path(blend_path).resolve())
    _write_json_atomic(Path(out_dir) / "shots_manifest.json", parsed)
    return parsed


# ---------------------------------------------------------------------------
# Stages 2 & 3: Keyframe + optional control-pass rendering
# ---------------------------------------------------------------------------

def render_shot_keyframes(
    blend_path: Path,
    shots: list[dict[str, Any]],
    *,
    out_dir: Path,
    provider_constraints: dict[str, Any],
    control_passes: bool = False,
) -> list[dict[str, Any]]:
    """Stage 2 (+ optional Stage 3): Render first & last frames (+ optional depth/normal passes)."""
    kf_dir = Path(out_dir) / "keyframes"
    kf_dir.mkdir(parents=True, exist_ok=True)
    shots_json = kf_dir / "shots_input.json"
    _write_json_atomic(shots_json, shots)

    args = [
        "--mode", "keyframes",
        "--out", str(kf_dir),
        "--shots-json", str(shots_json),
        "--width", str(int(provider_constraints["width"])),
        "--height", str(int(provider_constraints["height"])),
    ]
    if control_passes:
        args.append("--control-passes")

    _run_blender_extractor(blend_path, args, timeout=max(120, len(shots) * 45))
    manifest_path = kf_dir / "keyframes_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    by_id = {row["shot_id"]: row for row in manifest}
    enriched: list[dict[str, Any]] = []
    for sh in shots:
        info = by_id.get(sh["shot_id"]) or {}
        enriched.append({
            **sh,
            "first_frame_path": info.get("first_frame_path"),
            "last_frame_path": info.get("last_frame_path"),
            "camera_start": info.get("camera_start") or sh.get("camera_start"),
            "camera_end": info.get("camera_end") or sh.get("camera_end"),
            "control_passes": info.get("control_passes") or {},
        })
    return enriched


# ---------------------------------------------------------------------------
# Stage 4: Single-shot prompt & payload builder (NEVER the whole story)
# ---------------------------------------------------------------------------

def build_shot_submission(
    shot: dict[str, Any],
    *,
    beat_entry: dict[str, Any],
    character_refs: list[Path],
    provider_constraints: dict[str, Any],
    completed_expressions: list[str] | None = None,
    use_control_passes: bool = False,
) -> dict[str, Any]:
    """Assemble a strict single-shot generation payload from Blender keyframes + beat line only."""
    sid = str(shot["shot_id"])
    first_frame = Path(str(shot["first_frame_path"]))
    last_frame = Path(str(shot["last_frame_path"]))
    if not first_frame.is_file() or not last_frame.is_file():
        raise FileNotFoundError(f"Missing rendered Blender keyframes for shot '{sid}'.")

    action = str(beat_entry.get("action") or "").strip()
    start_state = str(beat_entry.get("start_state") or "").strip()
    end_state = str(beat_entry.get("end_state") or "").strip()
    expression = str(beat_entry.get("expression") or "").strip()
    if not action:
        raise ValueError(f"Beat sheet entry for shot '{sid}' is missing required 'action'.")

    # Strip any logo/title phrasing so the model never generates composited elements
    clean_action = cc._STRIP_LOGO_PHRASE_RE.sub("", action).strip(" ,;-") or action
    prompt_lines = [
        f"Single shot {sid} ({shot['duration_s']:.2f}s, {provider_constraints['aspect_ratio']}, {provider_constraints['fps']}fps). "
        "Animate smooth natural motion strictly from the supplied first frame to the supplied last frame.",
        f"Action: {clean_action}",
    ]
    if start_state:
        prompt_lines.append(f"Required start state: {start_state}")
    if end_state:
        prompt_lines.append(f"Required end state: {end_state}")
    if expression:
        prompt_lines.append(f"Perform expression ONCE: {expression}")
    if completed_expressions:
        prompt_lines.append("Already performed in earlier shots (DO NOT REPEAT): " + ", ".join(completed_expressions))
    prompt_lines.append(
        "Preserve exact character identity from reference sheet. No cuts, no audio/music, no logos, no text overlays."
    )

    # Image conditioning: first frame, last frame, plus locked character references up to provider max_images
    valid_char_refs = [Path(p) for p in character_refs if Path(p).is_file()]
    if not valid_char_refs:
        raise ValueError("At least one locked character reference image is required for every shot.")

    max_imgs = int(provider_constraints.get("max_images") or 2)
    image_paths: list[Path] = [first_frame]
    if max_imgs >= 2:
        image_paths.append(last_frame)
    for cref in valid_char_refs:
        if len(image_paths) < max_imgs and cref not in image_paths:
            image_paths.append(cref)

    return {
        "shot_id": sid,
        "model_id": provider_constraints["model_id"],
        "duration_s": shot["duration_s"],
        "first_frame": str(first_frame),
        "last_frame": str(last_frame),
        "character_refs": [str(p) for p in valid_char_refs],
        "image_paths": [str(p) for p in image_paths],
        "control_passes": shot.get("control_passes") if use_control_passes else {},
        "prompt": "\n".join(prompt_lines),
    }


# ---------------------------------------------------------------------------
# Stage 5: Per-shot validation gate (reject -> regenerate, never negotiate)
# ---------------------------------------------------------------------------

def _frame_similarity(img_a: np.ndarray, img_b: np.ndarray) -> dict[str, float]:
    return cc._compare_boundary_frames(img_a, img_b)


def _camera_blocking_move(cam_start: dict[str, Any] | None, cam_end: dict[str, Any] | None) -> dict[str, Any]:
    if not cam_start or not cam_end:
        return {"distance_m": 0.0, "expected_motion": "unknown"}
    a = np.array(cam_start.get("location") or [0.0, 0.0, 0.0], dtype=float)
    b = np.array(cam_end.get("location") or [0.0, 0.0, 0.0], dtype=float)
    dist = float(np.linalg.norm(b - a))
    # Approximate radial push/pull relative to world origin
    ra = float(np.linalg.norm(a[:2]))
    rb = float(np.linalg.norm(b[:2]))
    if dist < 0.05:
        expected = "static"
    elif rb < ra - 0.35:
        expected = "push_in"
    elif rb > ra + 0.35:
        expected = "pull_out"
    else:
        expected = "orbit_or_pan"
    return {"distance_m": round(dist, 4), "expected_motion": expected}


def validate_shot_chunk(
    chunk_mp4: Path,
    *,
    shot: dict[str, Any],
    beat_entry: dict[str, Any],
    character_refs: list[Path],
    completed_expressions: list[str],
    provider_constraints: dict[str, Any],
) -> dict[str, Any]:
    """Validate one generated shot chunk against Blender keyframes, character sheet, and beat sheet."""
    failures: list[str] = []
    warnings: list[str] = []
    checks: dict[str, Any] = {}

    if not Path(chunk_mp4).is_file():
        return {
            "shot_id": shot["shot_id"],
            "passed": False,
            "measured_at": _now_iso(),
            "failures": ["Generated chunk MP4 file is missing."],
            "warnings": [],
            "checks": {},
        }

    cap = cv2.VideoCapture(str(chunk_mp4))
    frames: list[np.ndarray] = []
    fps = 0.0
    width = 0
    height = 0
    try:
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        while len(frames) < 480:
            ok, frame = cap.read()
            if not ok:
                break
            frames.append(cv2.resize(frame, (320, 180), interpolation=cv2.INTER_AREA))
    finally:
        cap.release()

    actual_dur = (len(frames) / fps) if (fps > 0 and frames) else 0.0
    target_dur = float(shot["duration_s"])
    max_dur = float(provider_constraints["max_duration_s"])
    dur_ok = bool(frames and fps >= 1.0 and actual_dur + 0.35 >= target_dur and target_dur <= max_dur + 1e-4)
    checks["stream_and_duration"] = {
        "passed": dur_ok,
        "frames": len(frames),
        "fps": round(fps, 3),
        "width": width,
        "height": height,
        "actual_duration_s": round(actual_dur, 3),
        "target_duration_s": round(target_dur, 3),
    }
    if not dur_ok:
        failures.append(f"Duration/stream mismatch: got {actual_dur:.2f}s ({len(frames)} frames) for {target_dur:.2f}s shot.")

    # 2. Start state matches Blender first_frame
    first_ref = cv2.imread(str(shot["first_frame_path"])) if shot.get("first_frame_path") else None
    if frames and first_ref is not None:
        m_start = _frame_similarity(first_ref, frames[0])
        start_ok = not (m_start["hist_corr"] < 0.25 and m_start["mad"] > 60.0)
        checks["start_state_match"] = {"passed": start_ok, "required": beat_entry.get("start_state", ""), **m_start}
        if not start_ok:
            failures.append(f"Start frame mismatch vs Blender first keyframe (hist_corr={m_start['hist_corr']}, mad={m_start['mad']}).")

    # 3. End state matches Blender last_frame
    last_ref = cv2.imread(str(shot["last_frame_path"])) if shot.get("last_frame_path") else None
    if frames and last_ref is not None:
        m_end = _frame_similarity(last_ref, frames[-1])
        end_ok = not (m_end["hist_corr"] < 0.25 and m_end["mad"] > 60.0)
        checks["end_state_match"] = {"passed": end_ok, "required": beat_entry.get("end_state", ""), **m_end}
        if not end_ok:
            failures.append(f"End frame mismatch vs Blender last keyframe (hist_corr={m_end['hist_corr']}, mad={m_end['mad']}).")

    # 4. Character identity preservation check against locked character reference sheet
    char_scores: list[dict[str, Any]] = []
    if frames and character_refs:
        mid_frame = frames[len(frames) // 2]
        for cref in character_refs:
            cimg = cv2.imread(str(cref))
            if cimg is not None:
                sim = _frame_similarity(cimg, mid_frame)
                char_scores.append({"ref": Path(cref).name, **sim})
    if char_scores:
        best_char = max(char_scores, key=lambda r: r["hist_corr"])
        # Flag severe palette/identity collapse (completely inverted or blank frame)
        id_ok = not (best_char["hist_corr"] < -0.15 and best_char["mad"] > 120.0)
        checks["identity_preserved"] = {"passed": id_ok, "character_refs_checked": len(char_scores), "best_match": best_char}
        if not id_ok:
            failures.append(f"Character identity drift detected vs {best_char['ref']} (hist_corr={best_char['hist_corr']}).")

    # 5. Anti-duplication & internal hard-cut check
    expr = str(beat_entry.get("expression") or "").strip().lower()
    inferred_exprs = cc.extract_expression_tokens(str(beat_entry.get("action") or ""))
    shot_exprs = ([expr] if expr else []) + [e for e in inferred_exprs if e != expr]
    repeated_exprs = [e for e in shot_exprs if e in completed_expressions and not beat_entry.get("allow_repeat_expression")]

    hard_cuts: list[int] = []
    if len(frames) >= 2:
        for i in range(1, len(frames)):
            if flow.transition(frames[i - 1], frames[i])["hard_cut"]:
                hard_cuts.append(i)

    beat_ok = (len(repeated_exprs) == 0) and (len(hard_cuts) == 0)
    checks["no_duplicate_beat"] = {
        "passed": beat_ok,
        "shot_expressions": shot_exprs,
        "repeated_expressions": repeated_exprs,
        "internal_hard_cuts": hard_cuts[:10],
    }
    if repeated_exprs:
        failures.append(f"Duplicated performance from earlier shot: {repeated_exprs}.")
    if hard_cuts:
        failures.append(f"Unauthorized internal hard cut(s) inside single shot at frame(s) {hard_cuts[:6]}.")

    # 6. Camera blocking alignment
    cam_info = _camera_blocking_move(shot.get("camera_start"), shot.get("camera_end"))
    measured_scale = cc._measure_segment_camera_scale(frames)
    cam_ok = True
    if measured_scale is not None:
        if cam_info["expected_motion"] == "push_in" and measured_scale < 0.85:
            cam_ok = False
        elif cam_info["expected_motion"] == "pull_out" and measured_scale > 1.18:
            cam_ok = False
    checks["camera_matches_blocking"] = {
        "passed": cam_ok,
        "expected_motion": cam_info["expected_motion"],
        "blocking_distance_m": cam_info["distance_m"],
        "measured_scale": measured_scale,
    }
    if not cam_ok:
        failures.append(
            f"Camera motion contradicts Blender blocking '{cam_info['expected_motion']}' (measured_scale={measured_scale})."
        )

    return {
        "shot_id": shot["shot_id"],
        "passed": len(failures) == 0,
        "measured_at": _now_iso(),
        "beat_sheet": {
            "action": beat_entry.get("action"),
            "start_state": beat_entry.get("start_state"),
            "end_state": beat_entry.get("end_state"),
            "expression": expr or None,
        },
        "failures": failures,
        "warnings": warnings,
        "checks": checks,
    }


# ---------------------------------------------------------------------------
# Stage 6: Assemble (hard cuts only, audio sync, post-composited overlays)
# ---------------------------------------------------------------------------

def assemble_stitched_video(
    accepted_shots: list[dict[str, Any]],
    *,
    out_mp4: Path,
    fps: float,
    width: int,
    height: int,
    audio_path: Path | None = None,
    audio_timing_map: list[dict[str, Any]] | None = None,
    composited_elements: list[dict[str, Any]] | None = None,
    cut_tolerance_ms: float = 65.0,
) -> dict[str, Any]:
    """Stage 6: Hard-cut concat in marker order (zero xfade), preserve audio, apply post-composites."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg is required to assemble the stitched video.")
    if not accepted_shots:
        raise ValueError("No accepted shots to assemble.")

    out_mp4 = Path(out_mp4)
    out_mp4.parent.mkdir(parents=True, exist_ok=True)

    # Verify cut alignment against audio timing map BEFORE assembling
    timing_checks: list[dict[str, Any]] = []
    if audio_timing_map:
        by_id = {str(t.get("shot_id") or ""): t for t in audio_timing_map if isinstance(t, dict)}
        for sh in accepted_shots:
            entry = by_id.get(sh["shot_id"])
            if entry and entry.get("start_s") is not None:
                expected_s = float(entry["start_s"])
                actual_s = float(sh["start_s"])
                err_ms = round(abs(actual_s - expected_s) * 1000.0, 2)
                timing_checks.append({
                    "shot_id": sh["shot_id"],
                    "expected_start_s": expected_s,
                    "actual_start_s": actual_s,
                    "error_ms": err_ms,
                    "within_tolerance": err_ms <= cut_tolerance_ms,
                })

    fit = (
        f"scale={int(width)}:{int(height)}:force_original_aspect_ratio=decrease,"
        f"pad={int(width)}:{int(height)}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={int(round(fps))},format=yuv420p"
    )
    cmd: list[str] = [ffmpeg, "-y", "-v", "error"]
    filter_parts: list[str] = []
    v_labels: list[str] = []
    total_dur = 0.0

    for idx, sh in enumerate(accepted_shots):
        chunk_path = Path(sh["chunk_path"])
        if not chunk_path.is_file():
            raise FileNotFoundError(f"Accepted chunk missing for shot '{sh['shot_id']}': {chunk_path}")
        dur = float(sh["duration_s"])
        total_dur += dur
        cmd += ["-i", str(chunk_path)]
        filter_parts.append(
            f"[{idx}:v]{fit},tpad=stop_mode=clone:stop_duration=0.25,trim=duration={dur:.4f},setpts=PTS-STARTPTS[sv{idx}]"
        )
        v_labels.append(f"[sv{idx}]")

    # Strict hard-cut concat ONLY: NEVER xfade or dissolve to hide mismatched motion!
    if len(v_labels) == 1:
        filter_parts.append(f"{v_labels[0]}copy[vbase]")
    else:
        filter_parts.append(f"{''.join(v_labels)}concat=n={len(v_labels)}:v=1:a=0[vbase]")

    input_idx = len(accepted_shots)
    current_v = "vbase"
    applied_composites: list[str] = []

    for cidx, comp in enumerate(composited_elements or []):
        asset_raw = str(comp.get("asset_path") or comp.get("path") or "").strip()
        if not asset_raw or not Path(asset_raw).is_file():
            continue
        s_t = max(0.0, float(comp.get("start_s") or 0.0))
        e_t = min(total_dur, max(s_t + 0.05, float(comp.get("end_s") or total_dur)))
        w_pct = max(5.0, min(100.0, float(comp.get("width_pct") if comp.get("width_pct") is not None else 35.0)))
        target_w = max(16, int(round(width * w_pct / 100.0)))
        x_pct = float(comp.get("x") if comp.get("x") is not None else 50.0)
        y_pct = float(comp.get("y") if comp.get("y") is not None else 50.0)
        x_expr = f"(main_w*{x_pct / 100.0:.4f}-overlay_w/2)"
        y_expr = f"(main_h*{y_pct / 100.0:.4f}-overlay_h/2)"
        cmd += ["-loop", "1", "-i", str(asset_raw)]
        stag = f"cs{cidx}"
        nxt = f"vc{cidx}"
        filter_parts.append(f"[{input_idx}:v]scale={target_w}:-1:flags=lanczos,format=rgba[{stag}]")
        filter_parts.append(
            f"[{current_v}][{stag}]overlay=x={x_expr}:y={y_expr}:shortest=1:enable='between(t,{s_t:.4f},{e_t:.4f})'[{nxt}]"
        )
        current_v = nxt
        input_idx += 1
        applied_composites.append(str(comp.get("id") or Path(asset_raw).name))

    filter_parts.append(f"[{current_v}]format=yuv420p[vout]")

    audio_map: list[str] = []
    has_audio = bool(audio_path and Path(audio_path).is_file())
    if has_audio:
        cmd += ["-i", str(audio_path)]
        audio_map = ["-map", f"{input_idx}:a:0", "-c:a", "aac", "-b:a", "192k", "-ar", "48000"]

    staged = out_mp4.with_suffix(".tmp.mp4")
    try:
        cmd += [
            "-filter_complex", ";".join(filter_parts),
            "-map", "[vout]", *audio_map,
            "-t", f"{total_dur:.4f}",
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            str(staged),
        ]
        subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=240)
        staged.replace(out_mp4)
    finally:
        staged.unlink(missing_ok=True)

    audio_sync_report = None
    if has_audio:
        try:
            audio_sync_report = sync.compare_audio(sync._pcm(Path(audio_path)), sync._pcm(out_mp4), int(round(fps)))
        except Exception as exc:
            audio_sync_report = {"aligned": False, "error": str(exc)}

    return {
        "output_mp4": str(out_mp4),
        "shot_count": len(accepted_shots),
        "total_duration_s": round(total_dur, 4),
        "transition_effects_used": 0,
        "composited_elements": applied_composites,
        "audio_preserved": has_audio,
        "audio_sync": audio_sync_report,
        "cut_timing_checks": timing_checks,
        "all_cuts_within_tolerance": all(c["within_tolerance"] for c in timing_checks) if timing_checks else True,
    }


# ---------------------------------------------------------------------------
# Stage 7: End-to-End Pipeline Orchestrator
# ---------------------------------------------------------------------------

def _default_provider_runner(submission: dict[str, Any], out_mp4: Path, attempt: int) -> Path:
    """Default hosted provider runner using DecisionsAI's gen_models adapter."""
    res = gm.submit_video_task(
        model_id=submission["model_id"],
        prompt=submission["prompt"],
        image_paths=[Path(p) for p in submission["image_paths"]],
    )
    task_id = res["task_id"]
    deadline = time.time() + 900.0
    urls: list[str] = []
    while time.time() < deadline:
        polled = gm.poll_video_task_once(model_id=submission["model_id"], task_id=task_id)
        if polled["state"] == "completed":
            urls = polled["urls"]
            break
        if polled["state"] == "failed":
            raise RuntimeError(polled["error"] or f"Provider failed for {submission['shot_id']}.")
        time.sleep(5.0)
    if not urls:
        raise TimeoutError(f"Provider timed out waiting for {submission['shot_id']}.")
    blob = gm.download_video_url(urls[0])
    out_mp4.write_bytes(blob)
    return out_mp4


def run_blender_shot_pipeline(
    blend_path: Path,
    *,
    beat_sheet: list[dict[str, Any]],
    character_refs: list[Path],
    out_dir: Path,
    model_id: str = "pixazo:seedance-2-5-flash/first-last-frame-to-video",
    audio_path: Path | None = None,
    audio_timing_map: list[dict[str, Any]] | None = None,
    composited_elements: list[dict[str, Any]] | None = None,
    control_passes: bool = False,
    max_retries: int = 2,
    cut_tolerance_ms: float = 65.0,
    provider_runner: Callable[[dict[str, Any], Path, int], Path] | None = None,
) -> dict[str, Any]:
    """Execute stages 1-7 end-to-end from a .blend file's timeline markers and beat sheet."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # Stage 1: Marker extraction + duration limit enforcement
    extracted = extract_markers_from_blend(blend_path, out_dir=out_dir, model_id=model_id)
    constraints = extracted["provider_constraints"]
    if not extracted["valid"]:
        report = {
            "status": "split_required",
            "blend_path": str(Path(blend_path).resolve()),
            "model_id": model_id,
            "provider_constraints": constraints,
            "split_required": extracted["split_required"],
            "shots": [],
            "assembly": None,
        }
        _write_json_atomic(out_dir / "validation_report.json", report)
        return report

    beats_by_id = {str(b["shot_id"]): b for b in beat_sheet if isinstance(b, dict) and b.get("shot_id")}
    missing_beats = [sh["shot_id"] for sh in extracted["shots"] if sh["shot_id"] not in beats_by_id]
    if missing_beats:
        raise ValueError(f"Beat sheet is missing entries for marker shot(s): {missing_beats}")

    # Stages 2 & 3: Render Blender first/last keyframes (+ optional depth/normal control passes)
    shots_with_kf = render_shot_keyframes(
        blend_path,
        extracted["shots"],
        out_dir=out_dir,
        provider_constraints=constraints,
        control_passes=control_passes,
    )

    # Stages 4 & 5: Submit one shot at a time, validate, regenerate on rejection
    runner = provider_runner or _default_provider_runner
    chunks_dir = out_dir / "chunks"
    chunks_dir.mkdir(parents=True, exist_ok=True)

    completed_expressions: list[str] = []
    shot_receipts: list[dict[str, Any]] = []
    accepted_shots: list[dict[str, Any]] = []
    all_passed = True

    for sh in shots_with_kf:
        sid = sh["shot_id"]
        beat = beats_by_id[sid]
        submission = build_shot_submission(
            sh,
            beat_entry=beat,
            character_refs=character_refs,
            provider_constraints=constraints,
            completed_expressions=list(completed_expressions),
            use_control_passes=control_passes,
        )

        attempts_log: list[dict[str, Any]] = []
        accepted_chunk: Path | None = None
        last_validation: dict[str, Any] = {}

        for attempt in range(1, max(1, int(max_retries)) + 1):
            attempt_mp4 = chunks_dir / f"{sid}_attempt{attempt}.mp4"
            runner(submission, attempt_mp4, attempt)
            val = validate_shot_chunk(
                attempt_mp4,
                shot=sh,
                beat_entry=beat,
                character_refs=character_refs,
                completed_expressions=list(completed_expressions),
                provider_constraints=constraints,
            )
            last_validation = val
            attempts_log.append({
                "attempt": attempt,
                "chunk_path": str(attempt_mp4),
                "passed": val["passed"],
                "failures": val["failures"],
                "checks": val["checks"],
            })
            if val["passed"]:
                final_chunk = chunks_dir / f"{sid}.mp4"
                shutil.copy2(attempt_mp4, final_chunk)
                accepted_chunk = final_chunk
                break

        receipt = {
            "shot_id": sid,
            "start_frame": sh["start_frame"],
            "end_frame": sh["end_frame"],
            "start_s": sh["start_s"],
            "end_s": sh["end_s"],
            "duration_s": sh["duration_s"],
            "keyframes": {
                "first": sh["first_frame_path"],
                "last": sh["last_frame_path"],
            },
            "control_passes": sh.get("control_passes") or {},
            "submission": {
                "prompt": submission["prompt"],
                "image_paths": submission["image_paths"],
                "character_refs": submission["character_refs"],
            },
            "passed": accepted_chunk is not None,
            "attempt_count": len(attempts_log),
            "attempts": attempts_log,
            "final_validation": last_validation,
            "chunk_path": str(accepted_chunk) if accepted_chunk else None,
        }
        shot_receipts.append(receipt)

        if accepted_chunk is None:
            all_passed = False
            break

        accepted_shots.append({**sh, "chunk_path": str(accepted_chunk)})
        for expr in last_validation.get("checks", {}).get("no_duplicate_beat", {}).get("shot_expressions") or []:
            if expr not in completed_expressions:
                completed_expressions.append(expr)

    # Stage 6: Assemble ONLY if every shot passed validation
    assembly = None
    if all_passed and len(accepted_shots) == len(shots_with_kf):
        assembly = assemble_stitched_video(
            accepted_shots,
            out_mp4=out_dir / "final_stitched.mp4",
            fps=extracted["fps"],
            width=constraints["width"],
            height=constraints["height"],
            audio_path=audio_path,
            audio_timing_map=audio_timing_map,
            composited_elements=composited_elements,
            cut_tolerance_ms=cut_tolerance_ms,
        )

    # Stage 7: Write per-shot evidence & validation receipt
    report = {
        "schema_version": 1,
        "generated_at": _now_iso(),
        "status": "completed" if (all_passed and assembly is not None) else "failed",
        "blend_path": str(Path(blend_path).resolve()),
        "model_id": model_id,
        "control_passes_enabled": bool(control_passes),
        "provider_constraints": constraints,
        "shot_count": len(shots_with_kf),
        "accepted_count": len(accepted_shots),
        "shots": shot_receipts,
        "assembly": assembly,
    }
    _write_json_atomic(out_dir / "validation_report.json", report)
    return report
