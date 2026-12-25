"""Surgical in-place range patching and tail extension for Cutroom final renders.

Allows replacing any [start_s, end_s] window of an existing final.mp4 or appending a living
idle tail (+2s / +5s) without re-rolling passing segments or writing manual splice scripts.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from distr.core.planning.cutroom_continuity import slice_previz_segment
from distr.core.planning.final_render import (
    _board_dir,
    _next_version_name,
    _probe_dimensions,
    _probe_duration,
    _read_job,
    _version_dir,
    _write_json_atomic,
    extract_last_frame,
)
from distr.core.planning.frame_regen import _resolve_reference_files
from distr.core.planning.gen_models import (
    check_provider_preflight,
    download_video_url,
    poll_video_task_once,
    submit_video_task,
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _has_audio_stream(ffprobe: str, path: Path) -> bool:
    try:
        out = subprocess.check_output(
            [ffprobe, "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(path)],
            timeout=15,
        ).decode().strip()
        return bool(out)
    except Exception:
        return False


def _seam_delta_score(mp4_path: Path, seam_time_s: float, fps: float = 24.0) -> float | None:
    """Measure normalized mean pixel delta across a splice boundary frame pair (0=identical, 1=max)."""
    cap = cv2.VideoCapture(str(mp4_path))
    try:
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        idx = max(1, min(total - 1, int(round(seam_time_s * fps))))
        cap.set(cv2.CAP_PROP_POS_FRAMES, idx - 1)
        ok1, f1 = cap.read()
        ok2, f2 = cap.read()
        if not ok1 or not ok2:
            return None
        g1 = cv2.cvtColor(f1, cv2.COLOR_BGR2GRAY).astype(np.float32)
        g2 = cv2.cvtColor(f2, cv2.COLOR_BGR2GRAY).astype(np.float32)
        return round(float(np.mean(np.abs(g1 - g2)) / 255.0), 4)
    finally:
        cap.release()


def splice_video_range(
    base_mp4: Path,
    patch_mp4: Path,
    out_mp4: Path,
    *,
    start_s: float,
    end_s: float,
    fps: float = 24.0,
) -> dict[str, Any]:
    """Frame-exact 3-way FFmpeg splice: base[0..start_s] + patch[0..(end_s-start_s)] + base[end_s..end]."""
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise RuntimeError("FFmpeg and FFprobe are required for surgical range splicing.")

    base_dur = _probe_duration(ffprobe, base_mp4)
    width, height = _probe_dimensions(ffprobe, base_mp4)
    start_s = max(0.0, min(float(start_s), max(0.0, base_dur - 0.1)))
    end_s = max(start_s + 0.1, min(float(end_s), base_dur))
    patch_dur = round(end_s - start_s, 4)

    has_audio = _has_audio_stream(ffprobe, base_mp4)
    scale_vf = (
        f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=#030812,setsar=1,fps={fps},format=yuv420p"
    )

    parts: list[str] = []
    v_labels: list[str] = []

    if start_s > 0.02:
        parts.append(f"[0:v]trim=start=0:end={start_s:.4f},setpts=PTS-STARTPTS,{scale_vf}[v_pre]")
        v_labels.append("[v_pre]")

    parts.append(
        f"[1:v]tpad=stop_mode=clone:stop_duration={patch_dur + 1.0:.3f},"
        f"trim=start=0:end={patch_dur:.4f},setpts=PTS-STARTPTS,{scale_vf}[v_mid]"
    )
    v_labels.append("[v_mid]")

    if base_dur - end_s > 0.02:
        parts.append(f"[0:v]trim=start={end_s:.4f},setpts=PTS-STARTPTS,{scale_vf}[v_post]")
        v_labels.append("[v_post]")

    parts.append(f"{''.join(v_labels)}concat=n={len(v_labels)}:v=1:a=0[vout]")

    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(base_mp4),
        "-i", str(patch_mp4),
        "-filter_complex", ";".join(parts),
        "-map", "[vout]",
    ]
    if has_audio:
        cmd.extend(["-map", "0:a:0", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-shortest"])
    else:
        cmd.append("-an")

    staged = out_mp4.with_suffix(".tmp.mp4")
    cmd.extend([
        "-c:v", "libx264", "-preset", "medium", "-crf", "18",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        str(staged),
    ])
    subprocess.run(cmd, check=True, timeout=180)
    staged.replace(out_mp4)

    out_dur = _probe_duration(ffprobe, out_mp4)
    return {
        "duration_s": round(out_dur, 3),
        "width": width,
        "height": height,
        "start_s": round(start_s, 3),
        "end_s": round(end_s, 3),
        "seam_in_delta": _seam_delta_score(out_mp4, start_s, fps) if start_s > 0.05 else 0.0,
        "seam_out_delta": _seam_delta_score(out_mp4, end_s, fps) if (base_dur - end_s) > 0.05 else 0.0,
    }


def append_tail_video(
    base_mp4: Path,
    tail_mp4: Path,
    out_mp4: Path,
    *,
    extend_s: float,
    fps: float = 24.0,
) -> dict[str, Any]:
    """Append an I2V living idle tail of exact length `extend_s` onto `base_mp4` with matching AAC audio pad."""
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise RuntimeError("FFmpeg and FFprobe are required for tail extension.")

    base_dur = _probe_duration(ffprobe, base_mp4)
    width, height = _probe_dimensions(ffprobe, base_mp4)
    extend_s = max(0.5, min(10.0, float(extend_s)))
    has_audio = _has_audio_stream(ffprobe, base_mp4)

    scale_vf = (
        f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=#030812,setsar=1,fps={fps},format=yuv420p"
    )
    parts = [
        f"[0:v]setpts=PTS-STARTPTS,{scale_vf}[v0]",
        f"[1:v]tpad=stop_mode=clone:stop_duration={extend_s + 1.0:.3f},trim=start=0:end={extend_s:.4f},setpts=PTS-STARTPTS,{scale_vf}[v1]",
        "[v0][v1]concat=n=2:v=1:a=0[vout]",
    ]
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(base_mp4),
        "-i", str(tail_mp4),
    ]
    if has_audio:
        parts.append(f"[0:a]apad=pad_dur={extend_s:.4f},atrim=0:{base_dur + extend_s:.4f}[aout]")
        cmd.extend(["-filter_complex", ";".join(parts), "-map", "[vout]", "-map", "[aout]", "-c:a", "aac", "-b:a", "192k", "-ar", "48000"])
    else:
        cmd.extend(["-filter_complex", ";".join(parts), "-map", "[vout]", "-an"])

    staged = out_mp4.with_suffix(".tmp.mp4")
    cmd.extend([
        "-c:v", "libx264", "-preset", "medium", "-crf", "18",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        str(staged),
    ])
    subprocess.run(cmd, check=True, timeout=180)
    staged.replace(out_mp4)

    out_dur = _probe_duration(ffprobe, out_mp4)
    return {
        "duration_s": round(out_dur, 3),
        "base_duration_s": round(base_dur, 3),
        "extend_s": round(extend_s, 3),
        "width": width,
        "height": height,
        "seam_tail_delta": _seam_delta_score(out_mp4, base_dur, fps),
    }


def _poll_until_done(model_id: str, task_id: str, *, timeout_s: float = 900.0) -> str:
    import time

    deadline = time.time() + timeout_s
    while time.time() < deadline:
        res = poll_video_task_once(model_id, task_id)
        if res["state"] == "completed" and res.get("urls"):
            return str(res["urls"][0])
        if res["state"] == "failed":
            raise RuntimeError(res.get("error") or "Video generation failed.")
        time.sleep(4.0)
    raise TimeoutError("Timed out waiting for provider video generation.")


def patch_final_range(
    planning_dir: Path,
    *,
    board_id: int,
    base_version: str,
    start_s: float,
    end_s: float,
    model_id: str,
    prompt: str,
    ref_keys: list[str] | None = None,
    use_previz_guide: bool = True,
    dry_run: bool = False,
    fps: float = 24.0,
) -> dict[str, Any]:
    """Surgically regenerate [start_s, end_s] of `base_version/final.mp4` and splice into a new version."""
    pdir = Path(planning_dir)
    base_dir = _version_dir(pdir, board_id, base_version)
    base_mp4 = base_dir / "final.mp4"
    if not base_mp4.is_file():
        raise LookupError(f"Base final render {base_version} has no final.mp4.")

    ffprobe = shutil.which("ffprobe")
    base_dur = _probe_duration(ffprobe, base_mp4) if ffprobe else 10.0
    s0 = max(0.0, min(float(start_s), max(0.0, base_dur - 0.25)))
    s1 = max(s0 + 0.25, min(float(end_s), base_dur))
    req_dur = round(s1 - s0, 3)

    preflight = check_provider_preflight(
        model_id,
        duration_s=req_dur,
        image_count=len(ref_keys or []) + 2,
        has_video_guide=use_previz_guide,
        check_balance=not dry_run,
    )
    if dry_run:
        return {
            "dry_run": True,
            "base_version": base_version,
            "start_s": s0,
            "end_s": s1,
            "requested_duration_s": req_dur,
            "preflight": preflight,
        }
    if not preflight["ok"]:
        raise ValueError("; ".join(preflight["blockers"]))

    bdir = _board_dir(pdir, board_id)
    bdir.mkdir(parents=True, exist_ok=True)
    next_ver = _next_version_name(bdir)
    vdir = bdir / next_ver
    vdir.mkdir(parents=True, exist_ok=True)

    # 1. Extract exact boundary frames from base_mp4
    entry_png = extract_last_frame(base_mp4, vdir / "patch_entry.png", at_seconds=max(0.05, s0))
    exit_png = extract_last_frame(base_mp4, vdir / "patch_exit.png", at_seconds=min(base_dur, s1))
    images: list[Path] = [entry_png]
    if ref_keys:
        images.extend(_resolve_reference_files(pdir, ref_keys))
    if preflight.get("supports_last_frame"):
        images.append(exit_png)

    # 2. Optional Blender pre-viz slice for [s0, s1]
    videos: list[Path] = []
    if use_previz_guide and preflight.get("supports_video_guide"):
        from distr.core.planning.blender_previz import latest_previz

        previz = latest_previz(pdir, board_id)
        if previz and previz.get("version"):
            previz_mp4 = pdir / "blender-previz" / f"board-{int(board_id)}" / previz["version"] / "previz.mp4"
            if previz_mp4.is_file():
                sliced = slice_previz_segment(previz_mp4, s0, s1, vdir / "patch_guide.mp4")
                if sliced and sliced.is_file():
                    videos.append(sliced)

    # 3. Submit provider task and splice into final.mp4
    task_id = submit_video_task(model_id, prompt, images, videos=videos or None)
    url = _poll_until_done(model_id, task_id)
    patch_mp4 = vdir / "seg-patch.mp4"
    download_video_url(url, patch_mp4)

    out_mp4 = vdir / "final.mp4"
    splice_meta = splice_video_range(base_mp4, patch_mp4, out_mp4, start_s=s0, end_s=s1, fps=fps)

    base_job = _read_job(base_dir) or {}
    job = {
        "version": next_ver,
        "board_id": int(board_id),
        "created_at": _now_iso(),
        "completed_at": _now_iso(),
        "status": "completed",
        "model_id": model_id,
        "model_name": f"{preflight['model_name']} (Surgical patch {s0:.2f}s-{s1:.2f}s on {base_version})",
        "parent_final": base_version,
        "previz_version": base_job.get("previz_version"),
        "patch_range": [s0, s1],
        "duration_s": splice_meta["duration_s"],
        "estimated_cost_usd": preflight["estimated_cost_usd"],
        "cost_label": preflight["cost_label"],
        "has_video": True,
        "splice_meta": splice_meta,
        "segments": [{
            "index": 0,
            "start_s": s0,
            "end_s": s1,
            "duration_s": req_dur,
            "prompt": prompt,
            "status": "completed",
            "provider_task_id": task_id,
            "error": "",
        }],
    }
    _write_json_atomic(vdir / "job.json", job)

    # 4. Run $0 local Cinetic + flow QA pins automatically
    try:
        from distr.core.planning.cutroom_cinetic import extract_qa_pins

        job["qa_pins"] = extract_qa_pins(pdir, board_id, next_ver)
        _write_json_atomic(vdir / "job.json", job)
    except Exception:
        pass
    return job


def extend_final_tail(
    planning_dir: Path,
    *,
    board_id: int,
    base_version: str,
    extend_s: float = 2.0,
    model_id: str = "kie:kling-2.6/image-to-video",
    prompt: str = "Subtle living idle hold: gentle breathing, tiny ear flicks, soft ambient light reflection, locked camera framing.",
    dry_run: bool = False,
    fps: float = 24.0,
) -> dict[str, Any]:
    """Extend the end of `base_version/final.mp4` by `extend_s` seconds via Image-to-Video."""
    pdir = Path(planning_dir)
    base_dir = _version_dir(pdir, board_id, base_version)
    base_mp4 = base_dir / "final.mp4"
    if not base_mp4.is_file():
        raise LookupError(f"Base final render {base_version} has no final.mp4.")

    ext = max(0.5, min(10.0, float(extend_s or 2.0)))
    preflight = check_provider_preflight(
        model_id,
        duration_s=ext,
        image_count=1,
        has_video_guide=False,
        check_balance=not dry_run,
    )
    if dry_run:
        return {
            "dry_run": True,
            "base_version": base_version,
            "extend_s": ext,
            "preflight": preflight,
        }
    if not preflight["ok"]:
        raise ValueError("; ".join(preflight["blockers"]))

    bdir = _board_dir(pdir, board_id)
    bdir.mkdir(parents=True, exist_ok=True)
    next_ver = _next_version_name(bdir)
    vdir = bdir / next_ver
    vdir.mkdir(parents=True, exist_ok=True)

    tail_start_png = extract_last_frame(base_mp4, vdir / "tail_start.png")
    task_id = submit_video_task(model_id, prompt, [tail_start_png])
    url = _poll_until_done(model_id, task_id)
    tail_mp4 = vdir / "seg-tail.mp4"
    download_video_url(url, tail_mp4)

    out_mp4 = vdir / "final.mp4"
    tail_meta = append_tail_video(base_mp4, tail_mp4, out_mp4, extend_s=ext, fps=fps)

    base_job = _read_job(base_dir) or {}
    job = {
        "version": next_ver,
        "board_id": int(board_id),
        "created_at": _now_iso(),
        "completed_at": _now_iso(),
        "status": "completed",
        "model_id": model_id,
        "model_name": f"{preflight['model_name']} (+{ext:.1f}s living tail on {base_version})",
        "parent_final": base_version,
        "previz_version": base_job.get("previz_version"),
        "extend_s": ext,
        "duration_s": tail_meta["duration_s"],
        "estimated_cost_usd": preflight["estimated_cost_usd"],
        "cost_label": preflight["cost_label"],
        "has_video": True,
        "tail_meta": tail_meta,
        "segments": [{
            "index": 0,
            "start_s": tail_meta["base_duration_s"],
            "end_s": tail_meta["duration_s"],
            "duration_s": ext,
            "prompt": prompt,
            "status": "completed",
            "provider_task_id": task_id,
            "error": "",
        }],
    }
    _write_json_atomic(vdir / "job.json", job)

    try:
        from distr.core.planning.cutroom_cinetic import extract_qa_pins

        job["qa_pins"] = extract_qa_pins(pdir, board_id, next_ver)
        _write_json_atomic(vdir / "job.json", job)
    except Exception:
        pass
    return job
