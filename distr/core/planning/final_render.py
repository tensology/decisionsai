"""Multi-segment storyboard final render engine: shot chaining, durable jobs, FFmpeg audio/overlays, and versioned re-assembly."""

from __future__ import annotations

import json
import math
import re
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock, Thread
from typing import Any

from distr.core.planning.cutroom_continuity import (
    assign_beats_to_segments,
    build_sequence_continuity_state,
    compile_continuity_prompt,
    slice_previz_segment,
    validate_segment_continuity,
)
from distr.core.planning.frame_regen import _resolve_reference_files, _safe_screen_key
from distr.core.planning.gen_models import (
    GEN_MODEL_CATALOG,
    _api_key,
    _load_settings,
    download_video_url,
    poll_video_task_once,
    run_generative_node,
    submit_video_task,
)

_RUN_ID = re.compile(r"[a-f0-9]{32}")
_SHOT_ID = re.compile(r"[A-Za-z][\w-]{0,63}", re.ASCII)
_VERSION_RE = re.compile(r"^v\d{3}$")
_guard = Lock()
_running: set[tuple[Path, int]] = set()
_cancel_flags: set[tuple[Path, int, str]] = set()

SHORT_TOLERANCE_S = 0.65


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _board_dir(planning_dir: Path, board_id: int) -> Path:
    return Path(planning_dir) / "final-renders" / f"board-{int(board_id)}"


def _validate_version(version: str) -> str:
    clean = str(version or "").strip()
    if not _VERSION_RE.fullmatch(clean):
        raise ValueError("Invalid final render version identifier.")
    return clean


def _version_dir(planning_dir: Path, board_id: int, version: str) -> Path:
    return _board_dir(planning_dir, board_id) / _validate_version(version)


def _next_version_name(bdir: Path) -> str:
    existing = []
    if bdir.is_dir():
        for child in bdir.iterdir():
            if child.is_dir() and _VERSION_RE.fullmatch(child.name):
                existing.append(int(child.name[1:]))
    nxt = (max(existing) + 1) if existing else 1
    return f"v{nxt:03d}"


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(path)


def _read_job(vdir: Path) -> dict[str, Any] | None:
    job_path = vdir / "job.json"
    if not job_path.is_file():
        return None
    try:
        data = json.loads(job_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    data["has_video"] = (vdir / "final.mp4").is_file()
    return data


def list_final_renders(planning_dir: Path, board_id: int) -> list[dict[str, Any]]:
    bdir = _board_dir(planning_dir, board_id)
    if not bdir.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for child in sorted(bdir.iterdir(), key=lambda p: p.name):
        if child.is_dir() and _VERSION_RE.fullmatch(child.name):
            job = _read_job(child)
            if job:
                out.append(job)
    return out


def latest_final_render(planning_dir: Path, board_id: int) -> dict | None:
    """Return latest durable job version if present, else fall back to legacy single-clip final-*.final.json."""
    versions = list_final_renders(planning_dir, board_id)
    for item in reversed(versions):
        if item.get("has_video") or item.get("status") in {"queued", "running", "completed", "failed", "cancelled"}:
            return item

    records = sorted(Path(planning_dir).glob(f"final-{int(board_id)}-*.final.json"), key=lambda path: path.stat().st_mtime, reverse=True)
    for record in records:
        try:
            data = json.loads(record.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        key = record.name.removesuffix(".final.json")
        if isinstance(data, dict) and data.get("screen_key") == key and (Path(planning_dir) / f"{key}.mp4").is_file():
            return data
    return None


def get_final_render_media(planning_dir: Path, board_id: int, version: str, *, segment: int | None = None) -> tuple[Path, str]:
    vdir = _version_dir(planning_dir, board_id, version)
    if segment is not None:
        if segment < 0 or segment > 64:
            raise ValueError("Invalid segment index.")
        target = vdir / f"seg-{segment:02d}.mp4"
    else:
        target = vdir / "final.mp4"
    if not target.is_file():
        raise LookupError("Rendered MP4 is unavailable for this version.")
    return target, "video/mp4"


def _probe_duration(ffprobe: str, path: Path) -> float:
    probe = subprocess.run(
        [ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=duration:format=duration", "-of", "json", str(path)],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    inspected = json.loads(probe.stdout)
    try:
        return float(inspected["streams"][0].get("duration") or inspected["format"]["duration"])
    except (IndexError, KeyError, ValueError) as exc:
        raise ValueError("The model returned a video without a readable duration.") from exc


def extract_last_frame(mp4_path: Path, out_png: Path, *, at_seconds: float | None = None) -> Path:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg is required to extract chain frames.")
    staged = out_png.with_suffix(".tmp.png")
    try:
        if at_seconds is not None and float(at_seconds) > 0.05:
            seek_t = max(0.0, float(at_seconds) - 0.08)
            cmd = [ffmpeg, "-y", "-v", "error", "-ss", f"{seek_t:.3f}", "-i", str(mp4_path), "-update", "1", "-frames:v", "1", str(staged)]
        else:
            cmd = [ffmpeg, "-y", "-v", "error", "-sseof", "-0.12", "-i", str(mp4_path), "-update", "1", "-frames:v", "1", str(staged)]
        subprocess.run(cmd, check=True, capture_output=True, timeout=30)
        if not staged.is_file() or staged.stat().st_size == 0:
            subprocess.run(
                [ffmpeg, "-y", "-v", "error", "-sseof", "-0.12", "-i", str(mp4_path), "-update", "1", "-frames:v", "1", str(staged)],
                check=False,
                capture_output=True,
                timeout=30,
            )
        if not staged.is_file() or staged.stat().st_size == 0:
            subprocess.run(
                [ffmpeg, "-y", "-v", "error", "-i", str(mp4_path), "-frames:v", "1", str(staged)],
                check=True,
                capture_output=True,
                timeout=30,
            )
        staged.replace(out_png)
        return out_png
    finally:
        staged.unlink(missing_ok=True)


def _render_overlay_png(text: str, out_png: Path, *, width: int = 1280, height: int = 720) -> Path | None:
    clean = str(text or "").strip()
    if not clean:
        return None
    from PIL import Image, ImageDraw, ImageFont

    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default()
    lines = clean.splitlines()[:3]
    line_boxes = [draw.textbbox((0, 0), ln, font=font) for ln in lines]
    max_w = max((b[2] - b[0]) for b in line_boxes)
    line_h = max((b[3] - b[1]) for b in line_boxes) + 4
    pad_x, pad_y = 18, 10
    box_w = min(width - 48, max_w + pad_x * 2)
    box_h = len(lines) * line_h + pad_y * 2
    x0 = (width - box_w) // 2
    y0 = 28
    draw.rounded_rectangle([x0, y0, x0 + box_w, y0 + box_h], radius=10, fill=(10, 15, 30, 205), outline=(255, 255, 255, 65), width=2)
    for idx, ln in enumerate(lines):
        draw.text((x0 + pad_x, y0 + pad_y + idx * line_h), ln, fill=(248, 250, 252, 255), font=font)
    img.save(out_png, format="PNG")
    return out_png


def _join_video_chain(labels: list[str], durations: list[float], joins: list[float] | None) -> list[str]:
    """Chain shot videos. joins[i] is the fade into labels[i]. Zero stays a hard cut."""
    if len(labels) <= 1:
        return [f"{labels[0]}copy[vbase]"] if labels else []
    fades = list(joins or [])
    parts: list[str] = []
    current = labels[0]
    acc = float(durations[0])
    for i in range(1, len(labels)):
        fade = 0.0
        if i < len(fades):
            try:
                fade = max(0.0, float(fades[i] or 0))
            except (TypeError, ValueError):
                fade = 0.0
        fade = min(fade, float(durations[i - 1]) * 0.45, float(durations[i]) * 0.45)
        tag = f"[vj{i}]"
        if fade >= 0.04:
            offset = max(0.0, acc - fade)
            parts.append(f"{current}{labels[i]}xfade=transition=fade:duration={fade:.3f}:offset={offset:.3f}{tag}")
            acc = acc + float(durations[i]) - fade
        else:
            parts.append(f"{current}{labels[i]}concat=n=2:v=1:a=0{tag}")
            acc += float(durations[i])
        current = tag
    parts.append(f"{current}copy[vbase]")
    return parts


def _probe_dimensions(ffprobe: str, path: Path) -> tuple[int, int]:
    try:
        out = subprocess.check_output(
            [ffprobe, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-of", "csv=s=x:p=0", str(path)],
            text=True, timeout=15,
        ).strip()
        w, h = out.split("x", 1)
        return int(w), int(h)
    except Exception:
        return 1280, 720


def _assemble_segments(
    segments: list[tuple[Path, float]],
    destination: Path,
    duration: float,
    audio: Path | None,
    closing: Path | None,
    closing_at: float | None,
    *,
    audio_layers: list[dict[str, Any]] | None = None,
    text_layers: list[dict[str, Any]] | None = None,
    composited_deliverables: list[dict[str, Any]] | None = None,
    burn_overlays: bool = False,
    duck_audio: bool = True,
    joins: list[float] | None = None,
) -> list[str]:
    """Assemble 1+ raw MP4 segments, closing hold, text overlays, and hardened multi-track audio."""
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise RuntimeError("FFmpeg and ffprobe are required to finish the video.")
    if not segments:
        raise ValueError("No video segments provided for assembly.")

    warnings: list[str] = []
    src_w, src_h = _probe_dimensions(ffprobe, segments[0][0]) if Path(segments[0][0]).is_file() else (1280, 720)
    out_w, out_h = (1920, 1080) if (src_w >= 1900 or src_h >= 1060) else (1280, 720)
    fit = f"scale={out_w}:{out_h}:force_original_aspect_ratio=decrease,pad={out_w}:{out_h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=24,format=yuv420p"
    cmd: list[str] = [ffmpeg, "-y", "-v", "error"]
    filter_parts: list[str] = []
    v_labels: list[str] = []
    active_motion_target = closing_at if (closing and closing_at is not None) else duration
    allocated_total = sum(max(0.1, float(seg_dur)) for _, seg_dur in segments)

    for idx, (seg_path, seg_dur) in enumerate(segments):
        if not Path(seg_path).is_file():
            raise ValueError(f"Segment {idx + 1} video file is missing.")
        actual = _probe_duration(ffprobe, seg_path)
        target_len = max(0.1, float(seg_dur))
        # Clamp final active segment so total stays aligned with closing_at or duration
        if idx == len(segments) - 1 and allocated_total > active_motion_target + 0.05:
            target_len = max(0.1, target_len - (allocated_total - active_motion_target))

        if actual + SHORT_TOLERANCE_S < target_len:
            raise ValueError("The supplied video is too short for the storyboard. The raw model output was saved.")
        if actual + 0.08 < target_len:
            warnings.append(
                f"Segment {idx + 1} returned {actual:.2f}s for {target_len:.2f}s slot; extended final frame smoothly."
            )

        cmd += ["-i", str(seg_path)]
        pad_s = max(0.25, target_len - actual + 0.25)
        filter_parts.append(
            f"[{idx}:v]{fit},tpad=stop_mode=clone:stop_duration={pad_s:.3f},trim=duration={target_len:.3f},setpts=PTS-STARTPTS[sv{idx}]"
        )
        v_labels.append(f"[sv{idx}]")

    input_idx = len(segments)
    has_closing = bool(closing and closing_at is not None and 0 < float(closing_at) < float(duration))
    if has_closing:
        hold_dur = max(0.1, float(duration) - float(closing_at))
        cmd += ["-loop", "1", "-framerate", "24", "-i", str(closing)]
        filter_parts.append(
            f"[{input_idx}:v]{fit},trim=duration={hold_dur:.3f},setpts=PTS-STARTPTS[sv_close]"
        )
        v_labels.append("[sv_close]")
        input_idx += 1

    if len(v_labels) == 1:
        filter_parts.append(f"{v_labels[0]}copy[vbase]")
    else:
        durations = [max(0.1, float(seg_dur)) for _, seg_dur in segments]
        if has_closing:
            durations.append(max(0.1, float(duration) - float(closing_at)))
        filter_parts.extend(_join_video_chain(v_labels, durations, joins))

    overlay_dir = destination.parent / "_overlays_tmp"
    current_v = "vbase"
    if burn_overlays and text_layers:
        overlay_dir.mkdir(parents=True, exist_ok=True)
        for oidx, layer in enumerate(text_layers):
            text_val = str(layer.get("text") or layer.get("name") or "").strip()
            if not text_val:
                continue
            ov_png = _render_overlay_png(text_val, overlay_dir / f"ov-{oidx:02d}.png")
            if not ov_png:
                continue
            s_t = max(0.0, float(layer.get("start") or 0.0))
            d_t = max(0.3, float(layer.get("duration") or 2.0))
            e_t = min(float(duration), s_t + d_t)
            cmd += ["-loop", "1", "-i", str(ov_png)]
            nxt_v = f"vov{oidx}"
            filter_parts.append(
                f"[{current_v}][{input_idx}:v]overlay=0:0:shortest=1:enable='between(t,{s_t:.3f},{e_t:.3f})'[{nxt_v}]"
            )
            current_v = nxt_v
            input_idx += 1

    # Composite exact post-production deliverables (e.g. official logo PNG) so models never generate them
    for didx, deliv in enumerate(composited_deliverables or []):
        asset_raw = str(deliv.get("asset_path") or "").strip()
        if not asset_raw:
            continue
        asset_path = Path(asset_raw)
        if not asset_path.is_file():
            continue
        s_t = max(0.0, float(deliv.get("start_s") or 0.0))
        e_t = min(float(duration), max(s_t + 0.05, float(deliv.get("end_s") or duration)))
        w_pct = max(5.0, min(100.0, float(deliv.get("width_pct") if deliv.get("width_pct") is not None else 40.0)))
        target_w = max(16, int(round(out_w * w_pct / 100.0)))
        x_pct = float(deliv.get("x") if deliv.get("x") is not None else 50.0)
        y_pct = float(deliv.get("y") if deliv.get("y") is not None else 50.0)
        x_expr = f"(main_w*{x_pct / 100.0:.4f}-overlay_w/2)"
        y_expr = f"(main_h*{y_pct / 100.0:.4f}-overlay_h/2)"
        cmd += ["-loop", "1", "-i", str(asset_path)]
        scaled_tag = f"deliv_s{didx}"
        nxt_v = f"vdeliv{didx}"
        filter_parts.append(f"[{input_idx}:v]scale={target_w}:-1:flags=lanczos,format=rgba[{scaled_tag}]")
        filter_parts.append(
            f"[{current_v}][{scaled_tag}]overlay=x={x_expr}:y={y_expr}:shortest=1:enable='between(t,{s_t:.3f},{e_t:.3f})'[{nxt_v}]"
        )
        current_v = nxt_v
        input_idx += 1

    filter_parts.append(f"[{current_v}]format=yuv420p[v]")

    # Collect audio tracks + ducking spans from non-music generative layers
    audio_tracks: list[tuple[Path, float, float | None, bool]] = []
    duck_spans: list[tuple[float, float]] = []
    if audio and Path(audio).is_file():
        audio_tracks.append((Path(audio), 0.0, None, True))
    for layer in audio_layers or []:
        lp = Path(layer["path"]) if layer.get("path") else None
        if not lp or not lp.is_file():
            continue
        start_s = max(0.0, float(layer.get("start_s") or 0.0))
        raw_dur = layer.get("duration_s")
        dur_s = float(raw_dur) if raw_dur is not None and float(raw_dur) > 0 else None
        audio_tracks.append((lp, start_s, dur_s, False))
        end_s = start_s + (dur_s if dur_s is not None else 2.5)
        duck_spans.append((start_s, min(float(duration), end_s)))

    for track_path, _, _, _ in audio_tracks:
        cmd += ["-i", str(track_path)]

    fade_start = max(0.0, float(duration) - 0.05)
    audio_map: list[str] = []
    if audio_tracks:
        duck_expr = "+".join(f"between(t,{s:.3f},{e:.3f})" for s, e in duck_spans) if (duck_audio and duck_spans) else ""
        for idx, (_, start_s, dur_s, is_main) in enumerate(audio_tracks):
            in_idx = input_idx + idx
            chain = ["aformat=sample_rates=48000:channel_layouts=stereo"]
            if dur_s is not None:
                chain.append(f"atrim=0:{dur_s:.3f}")
                chain.append("asetpts=PTS-STARTPTS")
            if start_s > 0:
                delay_ms = int(round(start_s * 1000))
                chain.append(f"adelay={delay_ms}|{delay_ms}")
            if is_main and duck_expr:
                chain.append(f"volume='if({duck_expr},0.45,1.0)':eval=frame")
            filter_parts.append(f"[{in_idx}:a]{','.join(chain)}[a{idx}]")

        if len(audio_tracks) == 1:
            filter_parts.append(f"[a0]apad,alimiter=limit=0.95:latency=1,afade=t=out:st={fade_start:.3f}:d=0.05[aout]")
        else:
            inputs = "".join(f"[a{i}]" for i in range(len(audio_tracks)))
            filter_parts.append(
                f"{inputs}amix=inputs={len(audio_tracks)}:duration=longest:dropout_transition=0:normalize=0,"
                f"apad,alimiter=limit=0.95:latency=1,afade=t=out:st={fade_start:.3f}:d=0.05[aout]"
            )
        audio_map = ["-map", "[aout]", "-c:a", "aac", "-b:a", "192k", "-ar", "48000"]

    cmd += ["-filter_complex", ";".join(filter_parts), "-map", "[v]", *audio_map]
    staged = destination.with_suffix(".tmp.mp4")
    try:
        cmd += ["-t", f"{float(duration):.3f}", "-c:v", "libx264", "-preset", "veryfast", "-movflags", "+faststart", str(staged)]
        subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=240)
        staged.replace(destination)
        return warnings
    except subprocess.CalledProcessError as exc:
        err = (exc.stderr or "")[-240:]
        raise RuntimeError(f"Could not assemble the final MP4 ({err or 'FFmpeg error'}). Raw segments were preserved.") from exc
    finally:
        staged.unlink(missing_ok=True)
        shutil.rmtree(overlay_dir, ignore_errors=True)


def _assemble(
    raw: Path,
    destination: Path,
    duration: float,
    audio: Path | None,
    closing: Path | None,
    closing_at: float | None,
    audio_layers: list[dict] | None = None,
) -> None:
    """Backward-compatible single-raw-clip assembly wrapper used by Blender previz & legacy callers."""
    target_motion = float(closing_at) if (closing and closing_at is not None) else float(duration)
    _assemble_segments(
        [(raw, target_motion)],
        destination,
        duration,
        audio,
        closing,
        closing_at,
        audio_layers=audio_layers,
        burn_overlays=False,
        duck_audio=True,
    )


def _compile_segment_prompt(
    *,
    seg_index: int,
    seg_count: int,
    start_s: float,
    end_s: float,
    shots_in_seg: list[dict[str, Any]],
    bible_summary: str,
    setup_notes: str,
    camera_map: dict[str, str],
    burn_overlays: bool,
    has_closing_plate: bool,
) -> str:
    header = (
        f"Create segment {seg_index + 1} of {seg_count} ({end_s - start_s:.2f}s continuous 16:9 cinema, {start_s:.2f}s to {end_s:.2f}s) "
        "matching visual continuity cleanly from the opening frame."
    )
    locks: list[str] = []
    if bible_summary:
        locks.append(f"Style locks: {bible_summary[:320]}")
    elif setup_notes:
        locks.append(f"Direction: {setup_notes[:240]}")

    shot_lines: list[str] = []
    for sh in shots_in_seg:
        key = str(sh.get("shot_key") or "")
        cam_note = camera_map.get(key) or ""
        cam_part = f" [Camera: {cam_note}]" if cam_note else ""
        note = str(sh.get("note") or "").strip()[:180]
        rel_s = max(0.0, float(sh.get("start_s") or start_s) - start_s)
        rel_e = max(rel_s + 0.1, min(end_s, float(sh.get("end_s") or end_s)) - start_s)
        shot_lines.append(f"{rel_s:.2f}s-{rel_e:.2f}s {sh.get('caption', 'Shot')}: {note}{cam_part}".strip())

    rules = "Leave generated frames clean and free of rendered text/titles." if (burn_overlays or has_closing_plate) else ""
    parts = [header, *locks, *shot_lines, rules]
    compiled = "\n".join(p for p in parts if p).strip()
    return compiled[:1400]


def plan_render_segments(
    planning_dir: Path,
    *,
    board_id: int,
    model_id: str,
    shots: list[dict[str, Any]],
    duration_s: float,
    closing_frame: str | None = None,
    closing_at_s: float | None = None,
    chain_frames: bool = True,
    burn_overlays: bool = False,
    duck_audio: bool = True,
    film_bible_text: str = "",
    setup_notes: str = "",
    previz_spec: dict[str, Any] | None = None,
    character_sheet: dict[str, Any] | None = None,
    audio_cues: list[dict[str, Any]] | None = None,
    composited_deliverables: list[dict[str, Any]] | None = None,
    text_layers: list[dict[str, Any]] | None = None,
    strict_continuity: bool = True,
    allow_transition_effects: bool = False,
) -> dict[str, Any]:
    """Partition any-length storyboard into model-sized segments with persistent continuity state."""
    spec = next((row for row in GEN_MODEL_CATALOG if row["id"] == model_id and row["kind"] == "video"), None)
    if not spec:
        raise ValueError("Choose a supported video model.")
    if not shots:
        raise ValueError("Storyboard has no shots to render.")

    max_seg = float(spec["duration_s"])
    active_end = float(closing_at_s) if (closing_frame and closing_at_s is not None and 0 < float(closing_at_s) < float(duration_s)) else float(duration_s)
    cfg = _load_settings()
    available = bool(_api_key(spec["setting_key"], cfg))

    # Normalize shot spans inside [0, active_end]
    norm_shots: list[dict[str, Any]] = []
    for sh in shots:
        s0 = max(0.0, float(sh.get("start_s") or 0.0))
        e0 = min(active_end, float(sh.get("end_s") or active_end))
        if e0 <= s0 + 0.05:
            continue
        norm_shots.append({**sh, "start_s": s0, "end_s": e0})
    if not norm_shots:
        norm_shots = [{**shots[0], "start_s": 0.0, "end_s": active_end}]

    # Build authoritative sequence continuity state (character sheet, prop states, Blender constraints, beat sheet)
    continuity_state = build_sequence_continuity_state(
        norm_shots,
        duration_s=duration_s,
        film_bible_text=film_bible_text,
        setup_notes=setup_notes,
        previz_spec=previz_spec,
        character_sheet=character_sheet,
        audio_cues=audio_cues,
        closing_frame=closing_frame,
        closing_at_s=closing_at_s,
        text_layers=text_layers,
        composited_deliverables=composited_deliverables,
    )

    # Greedy bin-packing on shot boundaries so cuts stay clean
    windows: list[tuple[float, float]] = []
    if spec.get("accepts_video") and active_end <= max_seg + 0.25:
        windows = [(0.0, round(active_end, 3))]
    else:
        win_start = 0.0
        i = 0
        while win_start < active_end - 1e-4:
            win_limit = min(active_end, win_start + max_seg)
            candidate_end = None
            while i < len(norm_shots):
                sh_end = norm_shots[i]["end_s"]
                if sh_end <= win_limit + 1e-4:
                    candidate_end = sh_end
                    i += 1
                else:
                    break
            if candidate_end is None or candidate_end <= win_start + 0.2:
                candidate_end = win_limit
            windows.append((round(win_start, 3), round(candidate_end, 3)))
            win_start = candidate_end

    segment_contexts = assign_beats_to_segments(continuity_state, windows)
    char_ref_screens = list((continuity_state.get("character_sheet") or {}).get("reference_screens") or [])

    segments: list[dict[str, Any]] = []
    for seg_idx, (w0, w1) in enumerate(windows):
        seg_shots = [sh for sh in norm_shots if sh["end_s"] > w0 + 1e-4 and sh["start_s"] < w1 - 1e-4]
        if not seg_shots:
            seg_shots = [norm_shots[-1]]
        seg_ctx = segment_contexts[seg_idx]

        # Collect existing reference frame keys in this segment
        explicit_start = next((sh.get("start_frame") for sh in seg_shots if sh.get("start_frame")), None) or next(
            (sh.get("mid_frame") for sh in seg_shots if sh.get("mid_frame")), None
        )
        explicit_end = next((sh.get("end_frame") for sh in reversed(seg_shots) if sh.get("end_frame")), None)

        refs: list[str] = []
        if spec["max_images"] >= 1:
            if spec["max_images"] > 2:
                # Multi-reference models: preserve __chain_prev__ on seg_idx > 0 AND canonical character sheet refs
                seen_refs: set[str] = set()
                if seg_idx > 0 and chain_frames:
                    refs.append("__chain_prev__")
                    seen_refs.add("__chain_prev__")
                for crk in char_ref_screens:
                    if crk not in seen_refs and len(refs) < spec["max_images"]:
                        seen_refs.add(crk)
                        refs.append(crk)
                for sh in seg_shots:
                    for rk in (sh.get("start_frame"), sh.get("mid_frame"), sh.get("end_frame")):
                        if rk and str(rk) not in seen_refs:
                            seen_refs.add(str(rk))
                            refs.append(str(rk))
                            if len(refs) >= spec["max_images"]:
                                break
                    if len(refs) >= spec["max_images"]:
                        break
            elif seg_idx > 0 and chain_frames:
                refs.append("__chain_prev__")
                if spec["max_images"] >= 2:
                    if explicit_end:
                        refs.append(str(explicit_end))
                    elif char_ref_screens:
                        refs.append(str(char_ref_screens[0]))
            else:
                if explicit_start:
                    refs.append(str(explicit_start))
                elif char_ref_screens:
                    refs.append(str(char_ref_screens[0]))
                if spec["max_images"] >= 2 and explicit_end and explicit_end != (refs[0] if refs else None):
                    refs.append(str(explicit_end))

        prompt = compile_continuity_prompt(
            seg_ctx,
            continuity_state,
            seg_index=seg_idx,
            seg_count=len(windows),
            start_s=w0,
            end_s=w1,
            burn_overlays=burn_overlays,
            has_closing_plate=bool(closing_frame and seg_idx == len(windows) - 1),
        )
        # Never hide mismatched motion behind crossfades on chained continuous joins; only inspect opening shot
        fade_in = 0.0
        join_type = str(seg_ctx.get("join_type") or "continuous").lower()
        if seg_idx and (allow_transition_effects or (not chain_frames and join_type != "continuous")):
            try:
                fade_in = max(0.0, float(seg_shots[0].get("fade_in") or 0))
            except (TypeError, ValueError):
                fade_in = 0.0
        segments.append({
            "index": seg_idx,
            "start_s": w0,
            "end_s": w1,
            "duration_s": round(max(0.2, w1 - w0), 3),
            "fade_in": round(fade_in, 3),
            "join_policy": "transition_effect" if fade_in >= 0.04 else ("frame_matched_cut" if (seg_idx and chain_frames) else "hard_cut"),
            "shots": [sh.get("caption") or sh.get("shot_key") for sh in seg_shots],
            "shot_keys": [sh.get("shot_key") for sh in seg_shots],
            "reference_screens": refs,
            "prompt": prompt,
            "continuity": seg_ctx,
            "continuity_evidence": None,
            "status": "pending",
            "provider_task_id": None,
            "error": "",
        })

    unit_cost = spec.get("cost_usd")
    est_cost = round(float(unit_cost) * len(segments), 3) if unit_cost is not None else None
    cost_label = f"~${est_cost:.2f} ({len(segments)} x {spec['cost_label']})" if est_cost is not None else f"{len(segments)} segments"

    previz_ver = None
    if spec.get("accepts_video"):
        from distr.core.planning.blender_previz import latest_previz
        previz_ver = (previz_spec or {}).get("version") or (latest_previz(planning_dir, board_id) or {}).get("version")

    return {
        "board_id": int(board_id),
        "model_id": spec["id"],
        "model_name": spec["name"],
        "model_max_duration_s": spec["duration_s"],
        "max_images_per_segment": spec["max_images"],
        "min_images_per_segment": spec["min_images"],
        "accepts_video": bool(spec.get("accepts_video")),
        "previz_version": previz_ver,
        "available": available,
        "duration_s": round(float(duration_s), 3),
        "active_motion_end": round(active_end, 3),
        "closing_frame": closing_frame,
        "closing_at_s": closing_at_s if closing_frame else None,
        "chain_frames": bool(chain_frames),
        "burn_overlays": bool(burn_overlays),
        "duck_audio": bool(duck_audio),
        "strict_continuity": bool(strict_continuity),
        "allow_transition_effects": bool(allow_transition_effects),
        "continuity_state": continuity_state,
        "composited_deliverables": continuity_state.get("composited_deliverables") or [],
        "segment_count": len(segments),
        "estimated_cost_usd": est_cost,
        "cost_label": cost_label,
        "segments": segments,
    }


def _resolve_segment_images(planning_dir: Path, vdir: Path, seg: dict[str, Any]) -> list[Path]:
    resolved: list[Path] = []
    idx = int(seg["index"])
    for ref in seg.get("reference_screens") or []:
        if ref == "__chain_prev__" and idx > 0:
            chain_png = vdir / f"seg-{idx - 1:02d}-last.png"
            if chain_png.is_file():
                resolved.append(chain_png)
            else:
                prev_mp4 = vdir / f"seg-{idx - 1:02d}.mp4"
                if prev_mp4.is_file():
                    resolved.append(extract_last_frame(prev_mp4, chain_png))
        else:
            files = _resolve_reference_files(planning_dir, "", [str(ref)])
            if files:
                resolved.append(files[0])
    return resolved


def _run_job_worker(
    planning_dir: Path,
    board_id: int,
    version: str,
    audio: Path | None,
    audio_layers: list[dict[str, Any]],
    text_layers: list[dict[str, Any]],
    poll_interval_s: float = 4.0,
) -> None:
    pdir = Path(planning_dir)
    vdir = _version_dir(pdir, board_id, version)
    job_path = vdir / "job.json"
    scope = (pdir, int(board_id))

    try:
        job = _read_job(vdir)
        if not job:
            return
        job["status"] = "running"
        job["error"] = ""
        _write_json_atomic(job_path, job)

        model_id = job["model_id"]
        spec = next((e for e in GEN_MODEL_CATALOG if e["id"] == model_id), None)
        if not spec:
            raise ValueError("Selected model is no longer in the catalog.")

        for seg in job["segments"]:
            if (pdir, int(board_id), version) in _cancel_flags or job.get("cancel_requested"):
                job["status"] = "cancelled"
                _write_json_atomic(job_path, job)
                return

            seg_idx = int(seg["index"])
            seg_mp4 = vdir / f"seg-{seg_idx:02d}.mp4"
            if seg.get("status") == "completed" and seg_mp4.is_file():
                # Ensure chain frame exists for subsequent segments
                chain_png = vdir / f"seg-{seg_idx:02d}-last.png"
                if not chain_png.is_file() and seg_idx < len(job["segments"]) - 1:
                    extract_last_frame(seg_mp4, chain_png)
                continue

            seg["status"] = "running"
            seg["error"] = ""
            _write_json_atomic(job_path, job)

            try:
                task_id = seg.get("provider_task_id")
                previz_slice_path: Path | None = None
                if spec.get("accepts_video"):
                    from distr.core.planning.blender_previz import get_previz_media, latest_previz
                    pver = job.get("previz_version") or (latest_previz(pdir, board_id) or {}).get("version")
                    if not pver:
                        raise ValueError(f"{spec['name']} requires a rendered Blender pre-vis for board {board_id}.")
                    full_previz = get_previz_media(pdir, board_id, str(pver), "video")[0]
                    if len(job["segments"]) > 1:
                        previz_slice_path = vdir / f"seg-{seg_idx:02d}-previz.mp4"
                        if not previz_slice_path.is_file():
                            slice_previz_segment(
                                full_previz,
                                previz_slice_path,
                                start_s=float(seg.get("start_s") or 0.0),
                                end_s=float(seg.get("end_s") or 0.0),
                            )
                    else:
                        previz_slice_path = full_previz

                if not task_id:
                    img_paths = _resolve_segment_images(pdir, vdir, seg)
                    if len(img_paths) < spec["min_images"]:
                        raise ValueError(f"{spec['name']} requires at least {spec['min_images']} reference image for segment {seg_idx + 1}.")
                    submit_kwargs: dict[str, Any] = {
                        "model_id": model_id,
                        "prompt": seg["prompt"],
                        "image_paths": img_paths,
                    }
                    if previz_slice_path is not None:
                        submit_kwargs["video_paths"] = [previz_slice_path]
                    submitted = submit_video_task(**submit_kwargs)
                    task_id = submitted["task_id"]
                    seg["provider_task_id"] = task_id
                    _write_json_atomic(job_path, job)

                deadline = time.time() + 900.0
                urls: list[str] = []
                while time.time() < deadline:
                    if (pdir, int(board_id), version) in _cancel_flags:
                        job["status"] = "cancelled"
                        seg["status"] = "cancelled"
                        _write_json_atomic(job_path, job)
                        return
                    polled = poll_video_task_once(model_id=model_id, task_id=task_id)
                    if polled["state"] == "completed":
                        urls = polled["urls"]
                        break
                    if polled["state"] == "failed":
                        raise RuntimeError(polled["error"] or f"Segment {seg_idx + 1} failed.")
                    time.sleep(poll_interval_s)
                if not urls:
                    raise TimeoutError(f"Segment {seg_idx + 1} timed out waiting on provider.")

                blob = download_video_url(urls[0])
                if not blob:
                    raise RuntimeError(f"Provider returned empty video for segment {seg_idx + 1}.")
                seg_mp4.write_bytes(blob)

                # Post-generation continuity gate: validate BEFORE accepting into the timeline
                prev_last = (vdir / f"seg-{seg_idx - 1:02d}-last.png") if seg_idx > 0 else None
                strict_gate = bool(job.get("strict_continuity", True))
                evidence = validate_segment_continuity(
                    seg_mp4,
                    segment_plan=seg,
                    prev_last_frame=prev_last if (prev_last and prev_last.is_file()) else None,
                    previz_slice_mp4=previz_slice_path if (previz_slice_path and previz_slice_path.is_file()) else None,
                    strict=strict_gate,
                )
                seg["continuity_evidence"] = evidence
                _write_json_atomic(vdir / f"seg-{seg_idx:02d}-evidence.json", evidence)
                if not evidence["accepted"]:
                    reason = "; ".join(evidence.get("failures") or ["Continuity validation failed."])
                    seg["status"] = "rejected"
                    seg["error"] = reason
                    job["status"] = "failed"
                    job["error"] = f"Segment {seg_idx + 1} rejected by continuity gate: {reason}"
                    _write_json_atomic(job_path, job)
                    return

                if seg_idx < len(job["segments"]) - 1:
                    # Sample the exact frame where `_assemble_segments` will trim this segment so N+1 chains cleanly.
                    target_cut_s = float(seg.get("duration_s") or 0.0) or None
                    extract_last_frame(seg_mp4, vdir / f"seg-{seg_idx:02d}-last.png", at_seconds=target_cut_s)
                seg["status"] = "completed"
                _write_json_atomic(job_path, job)
            except Exception as exc:
                seg["status"] = "failed"
                seg["error"] = str(exc)
                job["status"] = "failed"
                job["error"] = str(exc)
                _write_json_atomic(job_path, job)
                return

        # All segments ready: assemble final MP4
        seg_inputs = [(vdir / f"seg-{int(s['index']):02d}.mp4", float(s["duration_s"])) for s in job["segments"]]
        closing_path = None
        if job.get("closing_frame"):
            closing_path = next(iter(_resolve_reference_files(pdir, "", [str(job["closing_frame"])])), None)
        valid_layers = [l for l in (audio_layers or []) if l.get("path") and Path(l["path"]).is_file()]
        warnings = _assemble_segments(
            seg_inputs,
            vdir / "final.mp4",
            float(job["duration_s"]),
            audio,
            closing_path,
            job.get("closing_at_s"),
            audio_layers=valid_layers,
            text_layers=text_layers,
            composited_deliverables=job.get("composited_deliverables") or [],
            burn_overlays=bool(job.get("burn_overlays")),
            duck_audio=bool(job.get("duck_audio", True)),
            joins=[float(s.get("fade_in") or 0) for s in job["segments"]],
        )
        job["warnings"] = warnings
        job["status"] = "completed"
        job["completed_at"] = _now_iso()
        job["has_video"] = True
        try:
            from distr.core.planning.cutroom_cinetic import extract_qa_pins

            job["qa_pins"] = extract_qa_pins(pdir, board_id, version)
        except Exception:
            pass
        _write_json_atomic(job_path, job)
    except Exception as exc:
        job = _read_job(vdir) or {}
        job["status"] = "failed"
        job["error"] = str(exc)
        _write_json_atomic(job_path, job)
    finally:
        _cancel_flags.discard((pdir, int(board_id), version))
        with _guard:
            _running.discard(scope)


def start_final_render_job(
    planning_dir: Path,
    *,
    board_id: int,
    plan: dict[str, Any],
    audio: Path | None,
    audio_layers: list[dict[str, Any]] | None = None,
    text_layers: list[dict[str, Any]] | None = None,
    prompt_overrides: dict[int, str] | None = None,
    background: bool = True,
) -> dict[str, Any]:
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise RuntimeError("FFmpeg and ffprobe are required to finish the video.")
    pdir = Path(planning_dir)
    scope = (pdir, int(board_id))
    with _guard:
        if scope in _running:
            raise ValueError("This storyboard already has a final render running.")
        _running.add(scope)

    bdir = _board_dir(pdir, board_id)
    bdir.mkdir(parents=True, exist_ok=True)
    version = _next_version_name(bdir)
    vdir = bdir / version
    vdir.mkdir(parents=True, exist_ok=True)

    segments = [dict(s) for s in (plan.get("segments") or [])]
    for s in segments:
        ov = (prompt_overrides or {}).get(int(s["index"]))
        if isinstance(ov, str) and ov.strip():
            s["prompt"] = ov.strip()[:2000]

    valid_layers = [l for l in (audio_layers or []) if l.get("path") and Path(l["path"]).is_file()]
    job: dict[str, Any] = {
        "version": version,
        "board_id": int(board_id),
        "created_at": _now_iso(),
        "completed_at": None,
        "status": "queued",
        "error": "",
        "warnings": [],
        "model_id": plan["model_id"],
        "model_name": plan["model_name"],
        "previz_version": plan.get("previz_version"),
        "duration_s": plan["duration_s"],
        "active_motion_end": plan["active_motion_end"],
        "closing_frame": plan.get("closing_frame"),
        "closing_at_s": plan.get("closing_at_s"),
        "chain_frames": bool(plan.get("chain_frames", True)),
        "burn_overlays": bool(plan.get("burn_overlays", False)),
        "duck_audio": bool(plan.get("duck_audio", True)),
        "strict_continuity": bool(plan.get("strict_continuity", True)),
        "allow_transition_effects": bool(plan.get("allow_transition_effects", False)),
        "continuity_state": plan.get("continuity_state"),
        "composited_deliverables": plan.get("composited_deliverables") or [],
        "has_audio": bool(audio or valid_layers),
        "audio_layer_count": len(valid_layers),
        "estimated_cost_usd": plan.get("estimated_cost_usd"),
        "cost_label": plan.get("cost_label"),
        "segment_count": len(segments),
        "segments": segments,
        "qa_report": None,
        "has_video": False,
    }
    _write_json_atomic(vdir / "job.json", job)

    if background:
        t = Thread(
            target=_run_job_worker,
            args=(pdir, board_id, version, audio, valid_layers, list(text_layers or [])),
            daemon=True,
        )
        t.start()
        return job
    _run_job_worker(pdir, board_id, version, audio, valid_layers, list(text_layers or []), poll_interval_s=0.05)
    return _read_job(vdir) or job


def resume_final_render_job(
    planning_dir: Path,
    *,
    board_id: int,
    version: str,
    audio: Path | None,
    audio_layers: list[dict[str, Any]] | None = None,
    text_layers: list[dict[str, Any]] | None = None,
    background: bool = True,
) -> dict[str, Any]:
    clean_ver = _validate_version(version)
    pdir = Path(planning_dir)
    vdir = _version_dir(pdir, board_id, clean_ver)
    job = _read_job(vdir)
    if not job:
        raise LookupError(f"Final render {clean_ver} was not found.")
    scope = (pdir, int(board_id))
    with _guard:
        if scope in _running:
            raise ValueError("This storyboard already has a final render running.")
        _running.add(scope)
    _cancel_flags.discard((pdir, int(board_id), clean_ver))
    job["status"] = "queued"
    job["cancel_requested"] = False
    job["error"] = ""
    _write_json_atomic(vdir / "job.json", job)
    valid_layers = [l for l in (audio_layers or []) if l.get("path") and Path(l["path"]).is_file()]
    if background:
        Thread(
            target=_run_job_worker,
            args=(pdir, board_id, clean_ver, audio, valid_layers, list(text_layers or [])),
            daemon=True,
        ).start()
        return job
    _run_job_worker(pdir, board_id, clean_ver, audio, valid_layers, list(text_layers or []), poll_interval_s=0.05)
    return _read_job(vdir) or job


def cancel_final_render_job(planning_dir: Path, *, board_id: int, version: str) -> dict[str, Any]:
    clean_ver = _validate_version(version)
    pdir = Path(planning_dir)
    vdir = _version_dir(pdir, board_id, clean_ver)
    job = _read_job(vdir)
    if not job:
        raise LookupError(f"Final render {clean_ver} was not found.")
    _cancel_flags.add((pdir, int(board_id), clean_ver))
    job["cancel_requested"] = True
    if job.get("status") in {"queued", "running"}:
        job["status"] = "cancelled"
        _write_json_atomic(vdir / "job.json", job)
    return job


def reassemble_final_render(
    planning_dir: Path,
    *,
    board_id: int,
    version: str,
    audio: Path | None,
    audio_layers: list[dict[str, Any]] | None = None,
    text_layers: list[dict[str, Any]] | None = None,
    closing_frame: str | None = None,
    closing_at_s: float | None = None,
    burn_overlays: bool | None = None,
    duck_audio: bool | None = None,
) -> dict[str, Any]:
    """Re-assemble existing raw segment MP4s for $0 with updated audio mix, closing hold, or overlays."""
    clean_ver = _validate_version(version)
    pdir = Path(planning_dir)
    src_dir = _version_dir(pdir, board_id, clean_ver)
    src_job = _read_job(src_dir)
    if not src_job:
        raise LookupError(f"Final render {clean_ver} was not found.")

    seg_inputs: list[tuple[Path, float]] = []
    for seg in src_job.get("segments") or []:
        smp4 = src_dir / f"seg-{int(seg['index']):02d}.mp4"
        if not smap_exists(smp4):
            raise ValueError(f"Segment {int(seg['index']) + 1} MP4 is incomplete; use Resume first.")
        seg_inputs.append((smp4, float(seg["duration_s"])))

    bdir = _board_dir(pdir, board_id)
    new_ver = _next_version_name(bdir)
    dst_dir = bdir / new_ver
    dst_dir.mkdir(parents=True, exist_ok=True)
    for smp4, _ in seg_inputs:
        shutil.copy2(smp4, dst_dir / smp4.name)

    use_closing = closing_frame if closing_frame is not None else src_job.get("closing_frame")
    use_closing_at = closing_at_s if closing_at_s is not None else src_job.get("closing_at_s")
    use_overlays = src_job.get("burn_overlays", False) if burn_overlays is None else bool(burn_overlays)
    use_duck = src_job.get("duck_audio", True) if duck_audio is None else bool(duck_audio)

    closing_path = next(iter(_resolve_reference_files(pdir, "", [str(use_closing)])), None) if use_closing else None
    valid_layers = [l for l in (audio_layers or []) if l.get("path") and Path(l["path"]).is_file()]

    new_segs = [(dst_dir / smp4.name, dur) for smp4, dur in seg_inputs]
    warnings = _assemble_segments(
        new_segs,
        dst_dir / "final.mp4",
        float(src_job["duration_s"]),
        audio,
        closing_path,
        use_closing_at,
        audio_layers=valid_layers,
        text_layers=list(text_layers or []),
        composited_deliverables=src_job.get("composited_deliverables") or [],
        burn_overlays=use_overlays,
        duck_audio=use_duck,
        joins=[float(seg.get("fade_in") or 0) for seg in (src_job.get("segments") or [])],
    )

    new_job = {
        **src_job,
        "version": new_ver,
        "parent_version": clean_ver,
        "created_at": _now_iso(),
        "completed_at": _now_iso(),
        "status": "completed",
        "error": "",
        "warnings": warnings,
        "closing_frame": use_closing,
        "closing_at_s": use_closing_at,
        "burn_overlays": use_overlays,
        "duck_audio": use_duck,
        "has_audio": bool(audio or valid_layers),
        "audio_layer_count": len(valid_layers),
        "estimated_cost_usd": 0.0,
        "cost_label": "$0.00 (FFmpeg re-assemble)",
        "qa_report": None,
        "has_video": True,
    }
    _write_json_atomic(dst_dir / "job.json", new_job)
    return new_job


def smap_exists(p: Path) -> bool:
    return p.is_file() and p.stat().st_size > 0


def regenerate_final_segment(
    planning_dir: Path,
    *,
    board_id: int,
    version: str,
    segment_index: int,
    prompt_override: str | None = None,
    audio: Path | None = None,
    audio_layers: list[dict[str, Any]] | None = None,
    text_layers: list[dict[str, Any]] | None = None,
    background: bool = True,
) -> dict[str, Any]:
    """Clone passing segments for $0 into a new version and re-generate ONLY one failed/rejected segment."""
    clean_ver = _validate_version(version)
    pdir = Path(planning_dir)
    src_dir = _version_dir(pdir, board_id, clean_ver)
    src_job = _read_job(src_dir)
    if not src_job:
        raise LookupError(f"Final render {clean_ver} was not found.")
    segs = [dict(s) for s in (src_job.get("segments") or [])]
    if not (0 <= segment_index < len(segs)):
        raise ValueError("Segment index out of range.")

    scope = (pdir, int(board_id))
    with _guard:
        if scope in _running:
            raise ValueError("This storyboard already has a final render running.")
        _running.add(scope)

    bdir = _board_dir(pdir, board_id)
    new_ver = _next_version_name(bdir)
    dst_dir = bdir / new_ver
    dst_dir.mkdir(parents=True, exist_ok=True)

    for s in segs:
        idx = int(s["index"])
        if idx == segment_index:
            s["status"] = "pending"
            s["provider_task_id"] = None
            s["error"] = ""
            if isinstance(prompt_override, str) and prompt_override.strip():
                s["prompt"] = prompt_override.strip()[:2000]
            continue
        src_mp4 = src_dir / f"seg-{idx:02d}.mp4"
        if src_mp4.is_file():
            shutil.copy2(src_mp4, dst_dir / src_mp4.name)
            src_last = src_dir / f"seg-{idx:02d}-last.png"
            if src_last.is_file():
                shutil.copy2(src_last, dst_dir / src_last.name)
        else:
            s["status"] = "pending"
            s["provider_task_id"] = None

    valid_layers = [l for l in (audio_layers or []) if l.get("path") and Path(l["path"]).is_file()]
    new_job = {
        **src_job,
        "version": new_ver,
        "parent_version": clean_ver,
        "created_at": _now_iso(),
        "completed_at": None,
        "status": "queued",
        "error": "",
        "warnings": [],
        "segments": segs,
        "qa_report": None,
        "has_video": False,
    }
    _write_json_atomic(dst_dir / "job.json", new_job)

    if background:
        Thread(
            target=_run_job_worker,
            args=(pdir, board_id, new_ver, audio, valid_layers, list(text_layers or [])),
            daemon=True,
        ).start()
        return new_job
    _run_job_worker(pdir, board_id, new_ver, audio, valid_layers, list(text_layers or []), poll_interval_s=0.05)
    return _read_job(dst_dir) or new_job


def render_final_video(
    planning_dir: Path,
    *,
    board_id: int,
    run_id: str,
    model_id: str,
    prompt: str,
    references: list[str],
    duration: float,
    audio: Path | None,
    closing_frame: str | None,
    closing_at: float | None,
    dry_run: bool,
    audio_layers: list[dict] | None = None,
) -> dict:
    """Legacy single-clip final render entry point kept intact for compatibility."""
    if not _RUN_ID.fullmatch(run_id):
        raise ValueError("Invalid render request ID.")
    model = next((row for row in GEN_MODEL_CATALOG if row["id"] == model_id and row["kind"] == "video"), None)
    if not model or model["duration_s"] < duration:
        raise ValueError("Choose a video model that can cover the target duration.")
    if len(set(references)) != len(references) or not all(_SHOT_ID.fullmatch(ref) for ref in references):
        raise ValueError("Choose distinct saved frame images.")
    if (closing_frame is None) != (closing_at is None):
        raise ValueError("Choose both a closing image and its start time.")
    closing = None
    if closing_frame:
        if not _SHOT_ID.fullmatch(closing_frame) or not 0 < closing_at < duration:
            raise ValueError("The closing image must start within the video.")
        closing = next(iter(_resolve_reference_files(planning_dir, "", [closing_frame])), None)
        if closing is None:
            raise ValueError("The saved closing image could not be found.")
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise RuntimeError("FFmpeg and ffprobe are required to finish the video.")
    key = f"final-{board_id}-{run_id}"
    raw_key = f"{key}-motion"
    args = dict(screen_key=raw_key, model_id=model_id, prompt=prompt, reference_screens=references)
    quote = run_generative_node(planning_dir, **args, dry_run=True)
    if [Path(name).stem for name in quote["reference_files"]] != references:
        raise ValueError("Some of the reviewed images are unavailable or exceed this model's input limit.")
    valid_layers = [l for l in (audio_layers or []) if l.get("path") and Path(l["path"]).is_file()]
    result = {
        **quote,
        "screen_key": key,
        "duration_s": duration,
        "has_audio": bool(audio or valid_layers),
        "audio_layer_count": len(valid_layers),
        "closing_frame": closing_frame,
    }
    if dry_run:
        return result
    if not quote["available"]:
        raise ValueError("The selected video model is unavailable.")
    record = planning_dir / f"{key}.final.json"
    requested = planning_dir / f"{key}.requested"
    destination = planning_dir / f"{key}.mp4"
    raw = planning_dir / f"{raw_key}.mp4"
    scope = (planning_dir, board_id)
    with _guard:
        if scope in _running:
            raise ValueError("This storyboard already has a render in progress.")
        _running.add(scope)
    try:
        if record.is_file() and destination.is_file():
            saved = json.loads(record.read_text(encoding="utf-8"))
            if any(saved.get(field) != result[field] for field in ("model_id", "reference_files", "duration_s", "closing_frame")) or saved.get("prompt") != prompt or saved.get("closing_at_s") != closing_at:
                raise ValueError("Changes to the reviewed inputs require a new render request.")
            return saved
        if not raw.is_file():
            if requested.exists():
                raise ValueError("The previous model request has no confirmed result. Review its status before submitting another render.")
            requested.touch(exist_ok=False)
            run_generative_node(planning_dir, **args)
        else:
            recorded = json.loads((planning_dir / f"{raw_key}.video.json").read_text(encoding="utf-8"))
            if recorded.get("model") != model_id or recorded.get("prompt") != prompt or recorded.get("reference_assets") != quote["reference_files"]:
                raise ValueError("Changes to the reviewed inputs require a new render request.")
        _assemble(raw, destination, duration, audio, closing, closing_at, audio_layers=valid_layers)
        result.update(ok=True, dry_run=False, prompt=prompt, closing_at_s=closing_at)
        staged = record.with_suffix(".tmp")
        staged.write_text(json.dumps(result, indent=2), encoding="utf-8")
        staged.replace(record)
        return result
    finally:
        with _guard:
            _running.remove(scope)
