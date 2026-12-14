"""Local FFmpeg MP4 export for DecisionsAI Cutroom timelines (video clips, multi-audio, overlays, captions)."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import textwrap
import time
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

SAFE_EXPORT_NAME = re.compile(r"^[A-Za-z0-9._-]{1,120}\.mp4$")
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp")
VIDEO_EXTS = (".mp4", ".mov", ".m4v", ".webm")


def _slug(text: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", str(text or "storyboard").strip().lower()).strip("-")
    return (cleaned or "storyboard")[:48]


def _resolve_shot_image(planning_dir: Path, screen_key: str) -> Path | None:
    key = str(screen_key or "").strip()
    if not key or "/" in key or "\\" in key or ".." in key:
        return None
    for base in (planning_dir, planning_dir / "interface-shots"):
        if not base.is_dir():
            continue
        for ext in IMAGE_EXTS:
            cand = base / f"{key}{ext}"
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


def _safe_media_path(project_folder: Path | None, rel_path: str | None) -> Path | None:
    if not project_folder or not rel_path:
        return None
    clean = str(rel_path).strip().lstrip("/")
    if not clean or ".." in clean or "\\" in clean:
        return None
    if clean.startswith("media/"):
        clean = clean[len("media/") :]
    media_root = (Path(project_folder) / "media").resolve()
    target = (media_root / clean).resolve()
    if (media_root == target or media_root in target.parents) and target.is_file():
        return target
    return None


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for font_path in (
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ):
        if Path(font_path).is_file():
            try:
                return ImageFont.truetype(font_path, max(12, int(size)))
            except Exception:
                continue
    return ImageFont.load_default()


def _parse_hex_rgba(value: str | None, fallback: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    raw = str(value or "").strip()
    m = re.fullmatch(r"#([0-9a-fA-F]{6})([0-9a-fA-F]{2})?", raw)
    if m:
        hx = m.group(1)
        alpha = int(m.group(2), 16) if m.group(2) else 255
        return (int(hx[0:2], 16), int(hx[2:4], 16), int(hx[4:6], 16), alpha)
    return fallback


def _render_box_overlay_png(
    out_png: Path,
    *,
    width: int,
    height: int,
    text: str,
    title: str = "",
    x_pct: float = 10.0,
    y_pct: float = 78.0,
    w_pct: float = 80.0,
    font_size: int = 28,
    fg_hex: str = "#f8fafc",
    bg_hex: str = "#0b1124d9",
    accent_hex: str = "#f97316",
    is_widget: bool = False,
) -> Path:
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    fg = _parse_hex_rgba(fg_hex, (248, 250, 252, 255))
    bg = _parse_hex_rgba(bg_hex, (11, 17, 36, 220))
    accent = _parse_hex_rgba(accent_hex, (249, 115, 22, 255))
    font = _load_font(font_size)
    title_font = _load_font(max(14, int(font_size * 0.65)))

    bx = max(8, int(round(width * max(0.0, min(90.0, x_pct)) / 100.0)))
    by = max(8, int(round(height * max(0.0, min(92.0, y_pct)) / 100.0)))
    bw = max(160, min(width - bx - 8, int(round(width * max(12.0, min(96.0, w_pct)) / 100.0))))

    lines = textwrap.wrap(str(text or "").strip(), width=max(16, int(bw / max(10, font_size * 0.56))))[:4]
    pad_x, pad_y = 20, 14
    line_h = int(font_size * 1.32)
    title_h = int(font_size * 0.95) if (is_widget and title) else 0
    bh = max(44, pad_y * 2 + title_h + max(1, len(lines)) * line_h)
    if by + bh > height - 8:
        by = max(8, height - bh - 8)

    draw.rounded_rectangle([bx, by, bx + bw, by + bh], radius=12, fill=bg, outline=accent if is_widget else None, width=2 if is_widget else 0)
    ty = by + pad_y
    if title_h:
        draw.text((bx + pad_x, ty), str(title).upper()[:48], fill=accent, font=title_font)
        ty += title_h
    for ln in lines:
        draw.text((bx + pad_x, ty), ln, fill=fg, font=font)
        ty += line_h
    img.save(out_png, format="PNG")
    return out_png


def _collect_timed_overlays(
    tmp_dir: Path,
    *,
    visual_layers: list[dict[str, Any]],
    project_folder: Path | None,
    width: int,
    height: int,
) -> list[dict[str, Any]]:
    from distr.core.planning.tutorial_import import parse_vtt_cues

    overlays: list[dict[str, Any]] = []
    idx = 0
    for layer in visual_layers:
        if not isinstance(layer, dict) or layer.get("hidden"):
            continue
        kind = str(layer.get("kind") or "text").strip().lower()
        start = max(0.0, float(layer.get("start") or 0.0))
        dur = max(0.2, float(layer.get("duration") or 3.0))
        end = start + dur

        if kind == "captions":
            vtt_file = _safe_media_path(project_folder, layer.get("media_path"))
            for cue in parse_vtt_cues(vtt_file) if vtt_file else []:
                c_start = round(start + float(cue["start_s"]), 3)
                c_end = round(min(end, start + float(cue["end_s"])), 3)
                if c_end <= c_start + 0.05:
                    continue
                idx += 1
                png_path = _render_box_overlay_png(
                    tmp_dir / f"ov_{idx:04d}.png",
                    width=width,
                    height=height,
                    text=cue["text"],
                    x_pct=12.0,
                    y_pct=82.0,
                    w_pct=76.0,
                    font_size=26,
                    bg_hex="#070b18cc",
                )
                overlays.append({"path": png_path, "start": c_start, "end": c_end, "x": 0, "y": 0})
        elif kind == "text":
            txt = str(layer.get("text") or layer.get("name") or "").strip()
            if not txt:
                continue
            idx += 1
            png_path = _render_box_overlay_png(
                tmp_dir / f"ov_{idx:04d}.png",
                width=width,
                height=height,
                text=txt,
                x_pct=float(layer.get("x") if layer.get("x") is not None else 12.0),
                y_pct=float(layer.get("y") if layer.get("y") is not None else 76.0),
                w_pct=float(layer.get("w") if layer.get("w") is not None else (layer.get("width_pct") if layer.get("width_pct") is not None else 76.0)),
                font_size=int(layer.get("font_size") or 30),
                fg_hex=str(layer.get("color") or "#f8fafc"),
                bg_hex=str(layer.get("bg_color") or "#0b1124cc"),
            )
            overlays.append({"path": png_path, "start": start, "end": end, "x": 0, "y": 0})
        elif kind == "widget":
            title = str(layer.get("title") or layer.get("widget_type") or "Note").strip()
            body = str(layer.get("text") or layer.get("body") or layer.get("name") or "").strip()
            if not (title or body):
                continue
            idx += 1
            png_path = _render_box_overlay_png(
                tmp_dir / f"ov_{idx:04d}.png",
                width=width,
                height=height,
                text=body,
                title=title,
                x_pct=float(layer.get("x") if layer.get("x") is not None else 6.0),
                y_pct=float(layer.get("y") if layer.get("y") is not None else 72.0),
                w_pct=float(layer.get("w") if layer.get("w") is not None else (layer.get("width_pct") if layer.get("width_pct") is not None else 48.0)),
                font_size=int(layer.get("font_size") or 24),
                fg_hex=str(layer.get("color") or "#f8fafc"),
                bg_hex=str(layer.get("bg_color") or "#0b1124e0"),
                accent_hex=str(layer.get("accent_color") or "#f97316"),
                is_widget=True,
            )
            overlays.append({"path": png_path, "start": start, "end": end, "x": 0, "y": 0})
        elif kind == "image":
            img_path = _safe_media_path(project_folder, layer.get("media_path"))
            if img_path and img_path.suffix.lower() in IMAGE_EXTS:
                idx += 1
                ox = int(round(width * max(0.0, min(95.0, float(layer.get("x") or 8.0))) / 100.0))
                oy = int(round(height * max(0.0, min(95.0, float(layer.get("y") or 8.0))) / 100.0))
                ow = max(32, int(round(width * max(4.0, min(100.0, float(layer.get("w") or layer.get("width_pct") or 24.0))) / 100.0)))
                resized = tmp_dir / f"ov_img_{idx:04d}.png"
                with Image.open(img_path) as im:
                    im = im.convert("RGBA")
                    im.thumbnail((ow, height))
                    im.save(resized, format="PNG")
                overlays.append({"path": resized, "start": start, "end": end, "x": ox, "y": oy})
    return overlays


def _build_audio_mix(
    ffmpeg: str,
    *,
    tmp_dir: Path,
    audio_tracks: list[dict[str, Any]],
    total_duration: float,
) -> Path | None:
    usable = [t for t in audio_tracks if t.get("path") and Path(t["path"]).is_file() and not t.get("muted") and float(t.get("volume", 1.0)) > 0.001]
    if not usable:
        return None
    out_wav = tmp_dir / "mixed_audio.wav"
    cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error"]
    filter_parts: list[str] = []
    mix_labels: list[str] = []
    for i, trk in enumerate(usable):
        src_start = max(0.0, float(trk.get("source_start") or 0.0))
        dur = max(0.1, float(trk.get("duration") or total_duration))
        start_ms = max(0, int(round(float(trk.get("start") or 0.0) * 1000)))
        vol = max(0.0, min(2.0, float(trk.get("volume", 1.0))))
        cmd += ["-ss", f"{src_start:.3f}", "-t", f"{dur:.3f}", "-i", str(trk["path"])]
        chain = f"[{i}:a]aformat=sample_rates=44100:channel_layouts=stereo,volume={vol:.3f}"
        fin = max(0.0, float(trk.get("fade_in") or 0.0))
        fout = max(0.0, float(trk.get("fade_out") or 0.0))
        if fin > 0.02 and dur > fin * 1.2:
            chain += f",afade=t=in:st=0:d={fin:.3f}"
        if fout > 0.02 and dur > fout * 1.2:
            chain += f",afade=t=out:st={max(0.0, dur - fout):.3f}:d={fout:.3f}"
        if start_ms > 0:
            chain += f",adelay={start_ms}|{start_ms}"
        lbl = f"a{i}"
        filter_parts.append(f"{chain}[{lbl}]")
        mix_labels.append(f"[{lbl}]")

    joined = "".join(mix_labels)
    filter_parts.append(f"{joined}amix=inputs={len(usable)}:duration=longest:dropout_transition=0,alimiter=limit=0.95,atrim=duration={total_duration:.3f}[aout]")
    cmd += ["-filter_complex", ";".join(filter_parts), "-map", "[aout]", "-c:a", "pcm_s16le", str(out_wav)]
    subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=180)
    return out_wav if out_wav.is_file() else None


def export_storyboard_mp4(
    planning_dir: Path,
    clips: list[dict[str, Any]],
    *,
    board_name: str = "storyboard",
    audio_path: Path | None = None,
    audio_asset_id: str | None = None,
    project_folder: Path | None = None,
    audio_layers: list[dict[str, Any]] | None = None,
    visual_layers: list[dict[str, Any]] | None = None,
    width: int = 1280,
    height: int = 720,
    fps: int = 30,
) -> dict[str, Any]:
    """Render ordered Cutroom clips (stills + videos), multi-track audio, and overlays into H.264 MP4."""
    from distr.core.planning.tutorial_import import probe_video_info

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg is not installed on this machine. Install ffmpeg to export MP4.")
    if not clips:
        raise ValueError("No clips provided to export.")

    pdir = Path(planning_dir)
    proj_root = Path(project_folder) if project_folder else pdir.parent
    exports_dir = pdir / "exports"
    exports_dir.mkdir(parents=True, exist_ok=True)
    filename = f"{_slug(board_name)}-{int(time.time())}.mp4"
    out_path = exports_dir / filename

    resolved_audio = audio_path if (audio_path and audio_path.is_file()) else _resolve_audio_file(pdir, audio_asset_id)

    total_duration = 0.0
    collected_audio: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="decisions_tl_export_") as tmp:
        tmp_dir = Path(tmp)
        segment_paths: list[Path] = []
        vf = (
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=#0b1120,setsar=1,format=yuv420p"
        )
        for idx, clip in enumerate(clips):
            dur = max(0.2, min(1800.0, float(clip.get("duration") or 2.0)))
            clip_start = total_duration
            total_duration += dur
            src_start = max(0.0, float(clip.get("source_start") or 0.0))
            vid = _safe_media_path(proj_root, clip.get("media_path"))
            seg = tmp_dir / f"seg_{idx:03d}.mp4"
            if vid is not None and vid.suffix.lower() in VIDEO_EXTS:
                cmd = [
                    ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-ss", f"{src_start:.3f}", "-t", f"{dur:.3f}", "-i", str(vid),
                    "-an", "-r", str(fps), "-vf", vf,
                    "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                    str(seg),
                ]
                if not clip.get("muted"):
                    try:
                        if probe_video_info(vid).get("has_audio"):
                            collected_audio.append({
                                "path": vid,
                                "start": clip_start,
                                "source_start": src_start,
                                "duration": dur,
                                "volume": float(clip.get("volume", 1.0)),
                                "muted": False,
                            })
                    except Exception:
                        pass
            else:
                img = _resolve_shot_image(pdir, str(clip.get("screen_key") or ""))
                if img is not None:
                    cmd = [
                        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                        "-loop", "1", "-t", f"{dur:.3f}", "-i", str(img),
                        "-an", "-r", str(fps), "-vf", vf,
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
            subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=180)
            segment_paths.append(seg)

        concat_file = tmp_dir / "concat.txt"
        concat_file.write_text(
            "\n".join(f"file '{str(p).replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'" for p in segment_paths) + "\n",
            encoding="utf-8",
        )
        base_mp4 = tmp_dir / "base.mp4"
        subprocess.run(
            [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(concat_file), "-c", "copy", str(base_mp4)],
            check=True, capture_output=True, text=True, timeout=180,
        )

        # Apply timed overlays in small chunks so FFmpeg filtergraph stays well within argument limits
        current_video = base_mp4
        overlays = _collect_timed_overlays(tmp_dir, visual_layers=list(visual_layers or []), project_folder=proj_root, width=width, height=height)
        for batch_idx in range(0, len(overlays), 12):
            chunk = overlays[batch_idx : batch_idx + 12]
            nxt_video = tmp_dir / f"ov_step_{batch_idx}.mp4"
            ov_cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", str(current_video)]
            f_parts = []
            prev_lbl = "[0:v]"
            for j, ov in enumerate(chunk, start=1):
                ov_cmd += ["-loop", "1", "-t", f"{total_duration:.3f}", "-i", str(ov["path"])]
                out_lbl = f"[v{j}]" if j < len(chunk) else "[vout]"
                f_parts.append(f"{prev_lbl}[{j}:v]overlay={int(ov['x'])}:{int(ov['y'])}:enable='between(t,{ov['start']:.3f},{ov['end']:.3f})'{out_lbl}")
                prev_lbl = out_lbl
            ov_cmd += ["-filter_complex", ";".join(f_parts), "-map", "[vout]", "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", str(nxt_video)]
            subprocess.run(ov_cmd, check=True, capture_output=True, text=True, timeout=180)
            current_video = nxt_video

        if resolved_audio is not None:
            collected_audio.append({"path": resolved_audio, "start": 0.0, "source_start": 0.0, "duration": total_duration, "volume": 1.0, "muted": False})
        for al in audio_layers or []:
            if not isinstance(al, dict):
                continue
            apath = _safe_media_path(proj_root, al.get("media_path"))
            if not apath and al.get("path") and Path(str(al["path"])).is_file():
                apath = Path(str(al["path"]))
            if apath:
                collected_audio.append({
                    "path": apath,
                    "start": float(al.get("start") or 0.0),
                    "source_start": float(al.get("source_start") or 0.0),
                    "duration": float(al.get("duration") or total_duration),
                    "volume": float(al.get("volume", 1.0)),
                    "fade_in": float(al.get("fade_in") or 0.0),
                    "fade_out": float(al.get("fade_out") or 0.0),
                    "muted": bool(al.get("muted")),
                })

        mixed_wav = _build_audio_mix(ffmpeg, tmp_dir=tmp_dir, audio_tracks=collected_audio, total_duration=total_duration)
        if mixed_wav is not None:
            final_cmd = [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(current_video), "-i", str(mixed_wav),
                "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-shortest",
                "-movflags", "+faststart", str(out_path),
            ]
        else:
            final_cmd = [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(current_video), "-c:v", "copy", "-movflags", "+faststart", str(out_path),
            ]
        subprocess.run(final_cmd, check=True, capture_output=True, text=True, timeout=180)

    return {
        "ok": True,
        "filename": filename,
        "path": str(out_path),
        "duration_s": round(total_duration, 2),
        "clip_count": len(clips),
        "overlay_count": len(overlays),
        "has_audio": mixed_wav is not None,
    }


def resolve_export_file(planning_dir: Path, filename: str) -> Path:
    if not SAFE_EXPORT_NAME.match(str(filename or "")):
        raise ValueError("Invalid export filename.")
    target = (planning_dir / "exports" / filename).resolve()
    exports_root = (planning_dir / "exports").resolve()
    if exports_root not in target.parents or not target.is_file():
        raise LookupError("Export file not found.")
    return target
