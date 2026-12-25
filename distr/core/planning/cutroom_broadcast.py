"""Cutroom Multi-Aspect Broadcast Export & Automated QA Gate.

Pure local FFmpeg/FFprobe pipeline (zero cloud cost, zero external license risk):
- Exports one Cutroom master into 16:9 (YouTube/web), 9:16 (Reels/Shorts/TikTok),
  and 1:1 (LinkedIn/square) with -14 LUFS loudness normalization and +faststart.
- Verifies every rendered file for resolution, web-safe yuv420p H.264, AAC audio,
  duration, and black-frame defects before publishing.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

ASPECT_PRESETS: dict[str, tuple[int, int]] = {
    "16:9": (1920, 1080),
    "16:9-hd": (1280, 720),
    "9:16": (1080, 1920),
    "1:1": (1080, 1080),
}


def _require_bin(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise RuntimeError(f"{name} is required on PATH for Cutroom broadcast export.")
    return path


def _video_filter_for_aspect(width: int, height: int, *, mode: str = "crop") -> str:
    """Build an FFmpeg scale+crop or pad filter that never distorts aspect ratio."""
    if mode == "pad":
        return (
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=0x0b0f17,setsar=1"
        )
    # Default: smart center-crop fill (clean full-bleed for 9:16 and 1:1)
    return (
        f"scale={width}:{height}:force_original_aspect_ratio=increase,"
        f"crop={width}:{height},setsar=1"
    )


def export_multi_aspect(
    source_mp4: str | Path,
    out_dir: str | Path,
    *,
    aspects: list[str] | tuple[str, ...] = ("16:9", "9:16", "1:1"),
    mode: str = "crop",
    normalize_audio: bool = True,
    target_lufs: float = -14.0,
) -> dict[str, Any]:
    """Export one Cutroom master clip into multiple broadcast-ready aspect ratios."""
    ffmpeg = _require_bin("ffmpeg")
    src = Path(source_mp4).expanduser().resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Cutroom master video not found: {src}")

    dest = Path(out_dir).expanduser().resolve()
    dest.mkdir(parents=True, exist_ok=True)
    stem = src.stem
    outputs: dict[str, dict[str, Any]] = {}

    for key in aspects:
        if key not in ASPECT_PRESETS:
            raise ValueError(f"Unsupported aspect preset {key!r}; choose from {sorted(ASPECT_PRESETS)}")
        w, h = ASPECT_PRESETS[key]
        slug = key.replace(":", "x")
        out_path = dest / f"{stem}_{slug}.mp4"
        vf = _video_filter_for_aspect(w, h, mode=mode)
        cmd = [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(src),
            "-vf", vf,
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
        ]
        if normalize_audio:
            cmd.extend(["-af", f"loudnorm=I={float(target_lufs):.1f}:TP=-1.5:LRA=11"])
        cmd.extend(["-c:a", "aac", "-b:a", "192k", str(out_path)])

        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180, check=False)
        if proc.returncode != 0 or not out_path.is_file():
            raise RuntimeError(f"Cutroom export failed for {key}: {(proc.stderr or proc.stdout).strip()[:300]}")
        qa = verify_broadcast_export(out_path, expected_width=w, expected_height=h)
        outputs[key] = {
            "path": str(out_path),
            "width": w,
            "height": h,
            "bytes": out_path.stat().st_size,
            "qa": qa,
        }

    return {
        "ok": all(v["qa"]["ok"] for v in outputs.values()),
        "source": str(src),
        "outputs": outputs,
    }


def verify_broadcast_export(
    media_path: str | Path,
    *,
    expected_width: int | None = None,
    expected_height: int | None = None,
    require_audio: bool = True,
    max_black_fraction: float = 0.5,
) -> dict[str, Any]:
    """Run automated FFprobe + black-frame QA on a rendered Cutroom MP4."""
    ffmpeg = _require_bin("ffmpeg")
    ffprobe = _require_bin("ffprobe")
    src = Path(media_path).expanduser().resolve()
    if not src.is_file():
        return {"ok": False, "errors": [f"File not found: {src}"], "warnings": []}

    probe = subprocess.run(
        [
            ffprobe, "-v", "error",
            "-show_entries", "stream=codec_type,codec_name,width,height,pix_fmt:format=duration,size",
            "-of", "json",
            str(src),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    meta = json.loads(probe.stdout or "{}")
    streams = meta.get("streams") or []
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    duration_s = float((meta.get("format") or {}).get("duration") or 0.0)
    size_bytes = int((meta.get("format") or {}).get("size") or 0)

    errors: list[str] = []
    warnings: list[str] = []

    if not v_stream:
        errors.append("Missing video stream.")
    else:
        if v_stream.get("codec_name") != "h264":
            warnings.append(f"Video codec is {v_stream.get('codec_name')!r}, expected 'h264' for universal playback.")
        if v_stream.get("pix_fmt") != "yuv420p":
            errors.append(f"Pixel format is {v_stream.get('pix_fmt')!r}; web/mobile requires 'yuv420p'.")
        if expected_width and int(v_stream.get("width") or 0) != expected_width:
            errors.append(f"Width mismatch: got {v_stream.get('width')}, expected {expected_width}.")
        if expected_height and int(v_stream.get("height") or 0) != expected_height:
            errors.append(f"Height mismatch: got {v_stream.get('height')}, expected {expected_height}.")

    if require_audio and not a_stream:
        errors.append("Missing audio stream.")
    if duration_s <= 0.1:
        errors.append(f"Clip duration too short ({duration_s:.2f}s).")
    if size_bytes <= 0:
        errors.append("Output file is empty.")

    # Detect black-frame stretches via FFmpeg blackdetect
    black_dur = 0.0
    bd = subprocess.run(
        [
            ffmpeg, "-hide_banner", "-nostats",
            "-i", str(src),
            "-vf", "blackdetect=d=0.1:pix_th=0.08",
            "-an", "-f", "null", "-",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    for m in re.finditer(r"black_duration:([0-9.]+)", bd.stderr or ""):
        black_dur += float(m.group(1))
    black_fraction = round(black_dur / max(0.01, duration_s), 3)
    if duration_s > 0.1 and black_fraction > max_black_fraction:
        errors.append(f"Excessive black frames detected ({black_fraction * 100:.1f}% of clip).")

    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "duration_s": round(duration_s, 2),
        "bytes": size_bytes,
        "resolution": f"{v_stream.get('width')}x{v_stream.get('height')}" if v_stream else None,
        "video_codec": v_stream.get("codec_name") if v_stream else None,
        "pix_fmt": v_stream.get("pix_fmt") if v_stream else None,
        "audio_codec": a_stream.get("codec_name") if a_stream else None,
        "black_fraction": black_fraction,
    }
