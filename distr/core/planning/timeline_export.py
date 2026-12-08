"""Local FFmpeg MP4 export for DecisionsAI storyboard timelines (zero browser WASM bloat)."""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

SAFE_EXPORT_NAME = re.compile(r"^[A-Za-z0-9._-]{1,120}\.mp4$")
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp")


def _slug(text: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", str(text or "storyboard").strip().lower()).strip("-")
    return (cleaned or "storyboard")[:48]


def _resolve_shot_image(planning_dir: Path, screen_key: str) -> Path | None:
    key = str(screen_key or "").strip()
    if not key or "/" in key or "\\" in key or ".." in key:
        return None
    shots_dir = planning_dir / "interface-shots"
    if not shots_dir.is_dir():
        return None
    for ext in IMAGE_EXTS:
        cand = shots_dir / f"{key}{ext}"
        if cand.is_file():
            return cand
    return None


def _resolve_audio_file(planning_dir: Path, audio_asset_id: str | None) -> Path | None:
    if not audio_asset_id:
        return None
    raw = str(audio_asset_id).strip()
    if not raw or "/" in raw or "\\" in raw or ".." in raw:
        return None
    for sub in ("attachments", "assets"):
        d = planning_dir / sub
        if not d.is_dir():
            continue
        direct = d / raw
        if direct.is_file():
            return direct
        for hit in d.glob(f"{raw}*"):
            if hit.is_file():
                return hit
    return None


def export_storyboard_mp4(
    planning_dir: Path,
    clips: list[dict[str, Any]],
    *,
    board_name: str = "storyboard",
    audio_path: Path | None = None,
    audio_asset_id: str | None = None,
    width: int = 1280,
    height: int = 720,
    fps: int = 30,
) -> dict[str, Any]:
    """Render ordered storyboard clips (and optional audio) into an H.264 MP4 via local FFmpeg."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg is not installed on this machine. Install ffmpeg to export MP4.")
    if not clips:
        raise ValueError("No clips provided to export.")

    exports_dir = planning_dir / "exports"
    exports_dir.mkdir(parents=True, exist_ok=True)
    filename = f"{_slug(board_name)}-{int(time.time())}.mp4"
    out_path = exports_dir / filename

    resolved_audio = audio_path if (audio_path and audio_path.is_file()) else _resolve_audio_file(planning_dir, audio_asset_id)

    total_duration = 0.0
    with tempfile.TemporaryDirectory(prefix="decisions_tl_export_") as tmp:
        tmp_dir = Path(tmp)
        segment_paths: list[Path] = []
        vf = (
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=#0b1120,setsar=1,format=yuv420p"
        )
        for idx, clip in enumerate(clips):
            dur = max(0.2, min(600.0, float(clip.get("duration") or 2.0)))
            total_duration += dur
            img = _resolve_shot_image(planning_dir, str(clip.get("screen_key") or ""))
            seg = tmp_dir / f"seg_{idx:03d}.mp4"
            if img is not None:
                cmd = [
                    ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-loop", "1", "-t", f"{dur:.3f}", "-i", str(img),
                    "-r", str(fps), "-vf", vf,
                    "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                    str(seg),
                ]
            else:
                cmd = [
                    ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", f"color=c=#0b1120:s={width}x{height}:r={fps}:d={dur:.3f}",
                    "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                    str(seg),
                ]
            subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=120)
            segment_paths.append(seg)

        concat_file = tmp_dir / "concat.txt"
        concat_file.write_text(
            "\n".join(f"file '{str(p).replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'" for p in segment_paths) + "\n",
            encoding="utf-8",
        )
        concat_cmd = [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "concat", "-safe", "0", "-i", str(concat_file),
        ]
        if resolved_audio is not None:
            concat_cmd += ["-i", str(resolved_audio), "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-shortest"]
        else:
            concat_cmd += ["-c", "copy"]
        concat_cmd += ["-movflags", "+faststart", str(out_path)]
        subprocess.run(concat_cmd, check=True, capture_output=True, text=True, timeout=120)

    return {
        "ok": True,
        "filename": filename,
        "path": str(out_path),
        "duration_s": round(total_duration, 2),
        "clip_count": len(clips),
        "has_audio": resolved_audio is not None,
    }


def resolve_export_file(planning_dir: Path, filename: str) -> Path:
    if not SAFE_EXPORT_NAME.match(str(filename or "")):
        raise ValueError("Invalid export filename.")
    target = (planning_dir / "exports" / filename).resolve()
    exports_root = (planning_dir / "exports").resolve()
    if exports_root not in target.parents or not target.is_file():
        raise LookupError("Export file not found.")
    return target
