"""Alpha-transparent Blender 3D overlay renderer with dual-output (`.webm` preview + RGBA `.mov` export)."""

from __future__ import annotations

import hashlib
import json
import math
import shutil
import subprocess
from pathlib import Path
from typing import Any

from distr.core.planning.beat_content import normalize_content_type, previs_mismatch
from distr.core.planning.blender_previz import find_blender
from distr.core.planning.timeline_export import _safe_media_path

_RUNNER_PATH = Path(__file__).with_name("blender_previz_runner.py")

ENTITY_KINDS: tuple[str, ...] = (
    "device", "stage", "custom_blend", "glass_orb", "orb", "mascot", "logo", "text_3d", "ring",
    "cube", "torus", "sphere", "cylinder", "cone", "pedestal", "waveform",
)
_ENTITY_ALIASES: dict[str, str] = {
    "title": "text_3d",
}
CAMERA_MOVES: tuple[str, ...] = (
    "orbit_left", "orbit_right", "push_in", "pull_out", "pan_left", "pan_right", "tilt", "static",
)
_MOVE_ALIASES: dict[str, str] = {
    "orbit": "orbit_right",
    "hero_push": "push_in",
    "dolly": "pull_out",
    "pan": "pan_right",
}


def _hex_to_rgba(raw: str, default: tuple[float, float, float, float] = (0.976, 0.451, 0.086, 1.0)) -> list[float]:
    s = str(raw or "").strip().lstrip("#")
    if len(s) == 3:
        s = "".join(c * 2 for c in s)
    if len(s) == 6:
        try:
            return [round(int(s[0:2], 16) / 255.0, 4), round(int(s[2:4], 16) / 255.0, 4), round(int(s[4:6], 16) / 255.0, 4), 1.0]
        except ValueError:
            pass
    return list(default)


def _pose_for_move(move: str, *, radius: float = 6.8, z_pos: float = 1.85) -> tuple[list[float], list[float]]:
    if move == "orbit_left":
        return [radius * 0.45, -radius * 0.9, z_pos], [-radius * 0.55, -radius * 0.84, z_pos]
    if move == "orbit_right":
        return [-radius * 0.45, -radius * 0.9, z_pos], [radius * 0.55, -radius * 0.84, z_pos]
    if move == "push_in":
        return [0.0, -radius * 1.18, z_pos + 0.1], [0.0, -radius * 0.72, z_pos]
    if move == "pull_out":
        return [0.0, -radius * 0.72, z_pos], [0.0, -radius * 1.18, z_pos + 0.1]
    if move == "pan_left":
        return [1.2, -radius, z_pos], [-1.2, -radius, z_pos]
    if move == "pan_right":
        return [-1.2, -radius, z_pos], [1.2, -radius, z_pos]
    if move == "tilt":
        return [0.0, -radius, z_pos - 0.6], [0.0, -radius, z_pos + 0.8]
    return [0.0, -radius, z_pos], [0.0, -radius, z_pos]


def _overlay_spec_dict(spec: dict[str, Any], *, project_folder: Path | None) -> tuple[dict[str, Any], Path | None]:
    raw_kind = str(spec.get("entity_kind") or "glass_orb").strip().lower()
    kind = _ENTITY_ALIASES.get(raw_kind, raw_kind)
    if kind not in ENTITY_KINDS:
        kind = "glass_orb"
    content_type = normalize_content_type(
        spec.get("content_type"),
        " ".join(str(spec.get(key) or "") for key in ("entity_kind", "text_3d", "title", "name")),
    )
    explicit_move = bool(str(spec.get("camera_move") or "").strip())
    raw_move = str(spec.get("camera_move") or ("push_in" if content_type == "intro_3d" else "orbit_right")).strip().lower()
    move = _MOVE_ALIASES.get(raw_move, raw_move)
    if move not in CAMERA_MOVES:
        move = "push_in" if content_type == "intro_3d" else "orbit_right"
    if content_type == "intro_3d" and not explicit_move and move in {"orbit_right", "orbit_left"}:
        move = "push_in"
    accent = str(spec.get("accent_color") or spec.get("color") or "#f97316").strip()
    accent_rgba = _hex_to_rgba(accent)
    dur = round(max(0.4, min(30.0, float(spec.get("duration") or 4.0))), 2)
    width = max(128, min(1920, int(spec.get("canvas_width") or spec.get("width") or 720)))
    height = max(128, min(1920, int(spec.get("canvas_height") or spec.get("height") or 720)))
    if width % 2:
        width -= 1
    if height % 2:
        height -= 1
    fps = max(12, min(60, int(spec.get("fps") or 24)))
    transparent = False if content_type == "intro_3d" else bool(spec.get("transparent", True))
    engine = str(spec.get("engine") or "eevee").strip().lower()
    if engine not in {"eevee", "workbench"}:
        engine = "eevee"

    cam_s, cam_e = _pose_for_move(move)
    mat_style = "glass" if "glass" in kind else ("metallic" if kind in {"logo", "ring", "torus", "device"} else "glossy")
    # A full yaw is a presentation logo. A 3D intro moves the camera and the object instead.
    spins = content_type == "presentation"
    hero: dict[str, Any] = {
        "name": "Hero3D",
        "kind": kind,
        "location": [0.0, 0.0, 1.5],
        "rotation": [0.0, 0.0, 0.0],
        "rotation_deg": [0.0, 0.0, 0.0],
        "scale": [1.25, 1.25, 1.25],
        "color": accent_rgba,
        "accent_color": accent_rgba,
        "material": mat_style,
        "material_style": mat_style,
        "roughness": 0.16,
        "emission_strength": 0.45,
        "text": str(spec.get("text_3d") or spec.get("title") or "AI")[:24],
    }
    if spins:
        rot_end = [0.0, 0.0, 360.0 if kind in {"ring", "cube", "torus", "logo", "orb", "glass_orb"} else 28.0]
        hero["rotation_end"] = rot_end
        hero["rotation_end_deg"] = rot_end
    elif content_type == "hybrid" and kind in {"logo", "text_3d"}:
        hero["rotation_end"] = [0.0, 0.0, 20.0]
        hero["rotation_end_deg"] = [0.0, 0.0, 20.0]
    entities: list[dict[str, Any]] = [hero]
    if spins and kind != "ring":
        halo_hex = "#38bdf8" if accent.lower() != "#38bdf8" else "#f97316"
        halo_rgba = _hex_to_rgba(halo_hex, (0.22, 0.74, 0.97, 1.0))
        entities.append({
            "name": "OrbitHalo",
            "kind": "ring",
            "location": [0.0, 0.0, 1.5],
            "rotation": [68.0, 14.0, 0.0],
            "rotation_deg": [68.0, 14.0, 0.0],
            "rotation_end": [68.0, 14.0, -240.0],
            "rotation_end_deg": [68.0, 14.0, -240.0],
            "scale": [1.85, 1.85, 1.85],
            "color": halo_rgba,
            "material": "emissive",
            "material_style": "emissive",
            "roughness": 0.2,
            "emission_strength": 1.6,
        })

    blend_rel = str(spec.get("blend_path") or "").strip()
    blend_file = _safe_media_path(project_folder, blend_rel) if (project_folder and blend_rel) else None
    if blend_rel and blend_file is None:
        raise ValueError(f"Blender file not found: {blend_rel}")

    runner_spec = {
        "duration_s": dur,
        "width": width,
        "height": height,
        "fps": fps,
        "transparent": transparent,
        "engine": engine,
        "hud": False,
        "shots": [
            {
                "shot_key": "overlay",
                "start_s": 0.0,
                "end_s": dur,
                "lens_mm": 36.0,
                "cam_start": cam_s,
                "cam_end": cam_e,
                "target_start": [0.0, 0.0, 1.5],
                "target_end": [0.0, 0.0, 1.5],
                **({} if spins else {"object_animations": [{
                    "object": "Hero3D",
                    "start_location": [0.0, 0.0, 1.2],
                    "end_location": [0.0, 0.0, 1.7],
                }]}),
            }
        ],
        "content_type": content_type,
        "previs_mismatch": previs_mismatch(content_type, spins=spins),
        "scene_blueprint": {
            "stage": {
                "floor_style": "none" if transparent else "reflective_wet",
                "lighting": str(spec.get("lighting") or ("dark_cinematic" if content_type == "intro_3d" else "studio")),
            },
            "entities": entities,
        },
        "blend_rel": blend_rel,
    }
    return runner_spec, blend_file


def render_blender_3d_layer(
    project_folder: Path,
    spec: dict[str, Any],
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Render (or return cached) alpha `.webm` preview, RGBA `.mov` export master, and `poster.png`."""
    blender_bin, _ = find_blender()
    if not blender_bin:
        raise RuntimeError("Blender executable was not found on this machine.")
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg is required to package Blender 3D overlays.")

    pdir = Path(project_folder).resolve()
    runner_spec, blend_file = _overlay_spec_dict(spec, project_folder=pdir)
    hash_src = json.dumps(runner_spec, sort_keys=True)
    if blend_file and blend_file.is_file():
        st = blend_file.stat()
        hash_src += f":{st.st_mtime_ns}:{st.st_size}"
    spec_hash = hashlib.sha1(hash_src.encode("utf-8")).hexdigest()[:12]
    stem = str(spec.get("entity_kind") or "scene").strip().lower().replace("_", "-")
    rel_dir = f"blender3d/{stem}-{spec_hash}"
    out_dir = pdir / "media" / rel_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    webm_path = out_dir / "overlay.webm"
    mov_path = out_dir / "overlay.mov"
    poster_path = out_dir / "poster.png"
    res = {
        "media_path": f"{rel_dir}/overlay.webm",
        "export_media_path": f"{rel_dir}/overlay.mov",
        "poster_path": f"{rel_dir}/poster.png",
        "spec_hash": spec_hash,
        "canvas_width": runner_spec["width"],
        "canvas_height": runner_spec["height"],
        "fps": runner_spec["fps"],
        "duration_s": runner_spec["duration_s"],
        "cached": False,
    }
    if not force and webm_path.is_file() and mov_path.is_file() and poster_path.is_file():
        res["cached"] = True
        return res

    spec_path = out_dir / "spec.json"
    spec_path.write_text(json.dumps(runner_spec, indent=2), encoding="utf-8")

    cmd = [blender_bin, "--background"]
    if not (blend_file and blend_file.is_file()):
        cmd.append("--factory-startup")
    cmd += [
        "--python", str(_RUNNER_PATH),
        "--",
        "--mode", "overlay",
        "--spec", str(spec_path),
        "--out-dir", str(out_dir),
    ]
    if blend_file and blend_file.is_file():
        cmd += ["--blend", str(blend_file)]

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=240)
    frames_dir = out_dir / "frames"
    pngs = sorted(frames_dir.glob("frame_*.png"))
    if proc.returncode != 0 or not pngs:
        err = (proc.stderr or proc.stdout or "")[-600:]
        raise RuntimeError(f"Blender 3D overlay render failed: {err}")

    mid_png = pngs[len(pngs) // 2]
    shutil.copy2(mid_png, poster_path)

    fps = int(runner_spec["fps"])
    seq_in = str(frames_dir / "frame_%04d.png")
    # 1. Lossless RGBA QuickTime PNG .mov for exact 1:1 FFmpeg MP4 compositing
    subprocess.run(
        [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-framerate", str(fps), "-start_number", "1", "-i", seq_in,
            "-c:v", "png", "-pix_fmt", "rgba",
            str(mov_path),
        ],
        check=True, capture_output=True, text=True, timeout=120,
    )
    # 2. Alpha VP9 WebM for transparent HTML5 <video> stage preview in Chrome/Brave/Playwright
    subprocess.run(
        [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-framerate", str(fps), "-start_number", "1", "-i", seq_in,
            "-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p", "-b:v", "0", "-crf", "28", "-auto-alt-ref", "0",
            str(webm_path),
        ],
        check=True, capture_output=True, text=True, timeout=120,
    )
    shutil.rmtree(frames_dir, ignore_errors=True)
    return res
