"""Blender background 3D previz, camera flow diagram, revision loop, and storyboard bridge."""

from __future__ import annotations

import base64
import io
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Any

from distr.core.planning.beat_content import normalize_content_type, previs_mismatch
from distr.core.planning.film_bible import read_film_bible
from distr.core.planning.final_render import _assemble
from distr.core.planning.frame_regen import _resolve_reference_files, _safe_screen_key, _write_thumb

logger = logging.getLogger(__name__)

CAMERA_MOVES: tuple[str, ...] = (
    "static",
    "push_in",
    "pull_out",
    "orbit_left",
    "orbit_right",
    "pan_left",
    "pan_right",
    "crane_up",
    "crane_down",
    "track_left",
    "track_right",
)
RENDER_ENGINES: tuple[str, ...] = ("workbench", "eevee")
LIGHTING_PRESETS: tuple[str, ...] = ("dark_cinematic", "bright_studio", "neon_cyan", "warm_golden", "dramatic_rim")
FLOOR_STYLES: tuple[str, ...] = ("reflective_wet", "dark_matte", "studio_grid", "light_cyclorama", "none")
ENTITY_KINDS: tuple[str, ...] = (
    "glass_orb", "orb", "character", "mascot", "figure", "waveform", "ribbon",
    "lightning", "shard_burst", "explosion", "text_3d", "logo", "arch",
    "pedestal", "pillar", "ring", "sphere", "cube", "cylinder", "cone", "torus", "plane",
)
MATERIAL_STYLES: tuple[str, ...] = ("matte", "glossy", "metallic", "glass", "emissive")
_EARS_STYLES = frozenset({"none", "tall", "round"})
_LIGHT_TYPES = frozenset({"AREA", "POINT", "SPOT"})
_SCENE_ACTIONS = frozenset({"transform", "hide", "show", "add_primitive", "color"})
_PRIMITIVES = frozenset({"sphere", "cube", "cylinder", "plane", "cone"})
_VERSION_RE = re.compile(r"^v\d{3}$")
_RUNNER_PATH = Path(__file__).with_name("blender_previz_runner.py")

_guard = Lock()
_running: set[tuple[Path, int]] = set()
_blender_cache: dict[str, tuple[str | None, str | None]] = {}


def find_blender() -> tuple[str | None, str | None]:
    """Locate the local Blender executable and version string."""
    candidates: list[str] = []
    env_bin = os.environ.get("BLENDER_BIN", "").strip()
    if env_bin:
        candidates.append(env_bin)
    which_bin = shutil.which("blender")
    if which_bin:
        candidates.append(which_bin)
    candidates.extend([
        "/Applications/Blender.app/Contents/MacOS/Blender",
        "/usr/bin/blender",
        "/snap/bin/blender",
    ])
    resolved = next((p for p in candidates if p and Path(p).is_file()), None)
    if not resolved:
        return None, None
    cached = _blender_cache.get(resolved)
    if cached is not None:
        return cached
    try:
        res = subprocess.run([resolved, "--version"], capture_output=True, text=True, timeout=10, check=True)
        m = re.search(r"Blender\s+([0-9]+(?:\.[0-9]+)*)", res.stdout or "")
        version = m.group(1) if m else (res.stdout.splitlines()[0].strip() if res.stdout else "installed")
    except Exception:
        version = "installed"
    _blender_cache[resolved] = (resolved, version)
    return resolved, version


def blender_status() -> dict[str, Any]:
    path, version = find_blender()
    return {
        "available": bool(path),
        "binary": path,
        "version": version,
        "engines": list(RENDER_ENGINES),
        "camera_moves": list(CAMERA_MOVES),
    }


def _board_dir(planning_dir: Path, board_id: int) -> Path:
    return Path(planning_dir) / "blender-previz" / f"board-{int(board_id)}"


def _validate_version(version: str) -> str:
    clean = str(version or "").strip()
    if not _VERSION_RE.fullmatch(clean):
        raise ValueError("Invalid previz version identifier.")
    return clean


def _version_dir(planning_dir: Path, board_id: int, version: str) -> Path:
    return _board_dir(planning_dir, board_id) / _validate_version(version)


def _run_blender(args: list[str], *, timeout: int = 240, use_factory: bool = False) -> None:
    blender_bin, _ = find_blender()
    if not blender_bin:
        raise ValueError(
            "Blender is not installed on this machine. Install Blender (macOS: /Applications/Blender.app) "
            "or set BLENDER_BIN to render 3D storyboards."
        )
    cmd = [blender_bin, "--background"]
    if use_factory:
        cmd.append("--factory-startup")
    cmd += ["--python-exit-code", "1", "--python", str(_RUNNER_PATH), "--", *args]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if res.returncode != 0:
        tail = (res.stderr or res.stdout or "").strip().splitlines()[-8:]
        detail = " | ".join(line.strip() for line in tail if line.strip())
        raise ValueError(f"Blender failed (exit {res.returncode}): {detail[:400] or 'check the .blend or shot timing.'}")


def inspect_blend_scene(planning_dir: Path, board_id: int, blend_path: Path | None) -> dict[str, Any]:
    """Return object/camera/bounds manifest for an attached .blend, or generated_3d defaults."""
    if not blend_path or not Path(blend_path).is_file():
        return {
            "mode": "generated_3d",
            "blend_name": None,
            "object_count": 0,
            "objects": [],
            "cameras": [],
            "active_camera": None,
            "active_camera_animated": False,
            "bounds": {
                "min": [-6.0, -4.0, 0.0],
                "max": [6.0, 4.0, 3.0],
                "center": [0.0, 0.0, 1.4],
                "radius": 6.0,
            },
            "frame_range": [1, 240],
        }

    bpath = Path(blend_path).resolve()
    stat = bpath.stat()
    bdir = _board_dir(planning_dir, board_id)
    bdir.mkdir(parents=True, exist_ok=True)
    cache_path = bdir / "scene-manifest.json"
    if cache_path.is_file():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if (
                cached.get("_source_path") == str(bpath)
                and cached.get("_mtime_ns") == stat.st_mtime_ns
                and cached.get("_size") == stat.st_size
            ):
                return cached
        except (OSError, ValueError):
            pass

    out_tmp = bdir / "scene-manifest.tmp.json"
    _run_blender(
        ["--mode", "inspect", "--blend", str(bpath), "--out", str(out_tmp)],
        timeout=60,
        use_factory=False,
    )
    manifest = json.loads(out_tmp.read_text(encoding="utf-8"))
    manifest["_source_path"] = str(bpath)
    manifest["_mtime_ns"] = stat.st_mtime_ns
    manifest["_size"] = stat.st_size
    out_tmp.replace(cache_path)
    return manifest


def _infer_camera_move(text: str, index: int, content_type: str = "hybrid") -> str:
    low = text.lower()
    if any(k in low for k in ("push in", "push-in", "dolly in", "zoom in", "tighter", "close up", "close-up", "approach")):
        return "push_in"
    if any(k in low for k in ("pull out", "pull back", "pull-back", "dolly out", "reveal", "wide", "zoom out")):
        return "pull_out"
    if any(k in low for k in ("orbit left", "circle left", "arc left")):
        return "orbit_left"
    if any(k in low for k in ("orbit", "circle", "360", "revolve", "spin")):
        return "orbit_right"
    if any(k in low for k in ("crane up", "boom up", "rise", "elevate", "aerial", "ascend")):
        return "crane_up"
    if any(k in low for k in ("crane down", "descend", "drop")):
        return "crane_down"
    if any(k in low for k in ("pan left", "look left")):
        return "pan_left"
    if any(k in low for k in ("pan", "look right", "sweep")):
        return "pan_right"
    if any(k in low for k in ("track left", "truck left", "slide left")):
        return "track_left"
    if any(k in low for k in ("track", "truck", "slide", "lateral")):
        return "track_right"
    cycle = (
        ("push_in", "track_right", "pull_out", "crane_up")
        if content_type == "intro_3d"
        else ("push_in", "orbit_right", "track_right", "pull_out", "crane_up", "orbit_left")
    )
    return cycle[index % len(cycle)]


def _match_target_object(text: str, manifest: dict[str, Any]) -> dict[str, Any] | None:
    objects = manifest.get("objects") or []
    if not objects:
        return None
    words = [w for w in re.findall(r"[a-z0-9]{3,}", text.lower()) if w not in {"shot", "camera", "the", "and", "with", "into", "from"}]
    best = None
    best_score = 0
    for obj in objects:
        name = str(obj.get("name") or "").lower()
        score = sum(2 if w == name else 1 for w in words if w in name)
        if score > best_score:
            best_score = score
            best = obj
    return best or objects[0]


def _rotate_xy(vec: list[float], center: list[float], angle_rad: float) -> list[float]:
    dx = vec[0] - center[0]
    dy = vec[1] - center[1]
    ca = math.cos(angle_rad)
    sa = math.sin(angle_rad)
    return [round(center[0] + dx * ca - dy * sa, 3), round(center[1] + dx * sa + dy * ca, 3), round(vec[2], 3)]


def _compute_move_endpoints(
    move: str,
    target_center: list[float],
    dist: float,
    yaw_rad: float = 0.0,
) -> tuple[list[float], list[float], list[float], list[float]]:
    tx, ty, tz = [float(v) for v in target_center]
    # Canonical front approach is from -Y looking toward +Y at target
    base_d = max(3.2, min(28.0, float(dist)))
    eye_z = tz + base_d * 0.14
    t_start = [round(tx, 3), round(ty, 3), round(tz, 3)]
    t_end = list(t_start)
    c_start = [tx, ty - base_d, eye_z]
    c_end = [tx, ty - base_d, eye_z]

    if move == "push_in":
        c_start = [tx, ty - base_d * 1.25, eye_z + base_d * 0.08]
        c_end = [tx, ty - base_d * 0.62, tz + base_d * 0.03]
    elif move == "pull_out":
        c_start = [tx, ty - base_d * 0.62, tz + base_d * 0.03]
        c_end = [tx, ty - base_d * 1.32, eye_z + base_d * 0.12]
    elif move == "orbit_left":
        c_start = _rotate_xy([tx, ty - base_d, eye_z], t_start, math.radians(-26))
        c_end = _rotate_xy([tx, ty - base_d, eye_z], t_start, math.radians(26))
    elif move == "orbit_right":
        c_start = _rotate_xy([tx, ty - base_d, eye_z], t_start, math.radians(26))
        c_end = _rotate_xy([tx, ty - base_d, eye_z], t_start, math.radians(-26))
    elif move == "pan_left":
        t_start = [tx + base_d * 0.35, ty, tz]
        t_end = [tx - base_d * 0.35, ty, tz]
    elif move == "pan_right":
        t_start = [tx - base_d * 0.35, ty, tz]
        t_end = [tx + base_d * 0.35, ty, tz]
    elif move == "crane_up":
        c_start = [tx, ty - base_d * 0.95, max(0.35, tz - base_d * 0.1)]
        c_end = [tx, ty - base_d * 1.15, tz + base_d * 0.65]
    elif move == "crane_down":
        c_start = [tx, ty - base_d * 1.15, tz + base_d * 0.65]
        c_end = [tx, ty - base_d * 0.95, max(0.45, tz)]
    elif move == "track_left":
        c_start = [tx + base_d * 0.45, ty - base_d, eye_z]
        c_end = [tx - base_d * 0.45, ty - base_d, eye_z]
        t_start = [tx + base_d * 0.2, ty, tz]
        t_end = [tx - base_d * 0.2, ty, tz]
    elif move == "track_right":
        c_start = [tx - base_d * 0.45, ty - base_d, eye_z]
        c_end = [tx + base_d * 0.45, ty - base_d, eye_z]
        t_start = [tx - base_d * 0.2, ty, tz]
        t_end = [tx + base_d * 0.2, ty, tz]

    if abs(yaw_rad) > 1e-4:
        c_start = _rotate_xy(c_start, [tx, ty, tz], -yaw_rad)
        c_end = _rotate_xy(c_end, [tx, ty, tz], -yaw_rad)
        t_start = _rotate_xy(t_start, [tx, ty, tz], -yaw_rad)
        t_end = _rotate_xy(t_end, [tx, ty, tz], -yaw_rad)

    return (
        [round(float(v), 3) for v in c_start],
        [round(float(v), 3) for v in c_end],
        [round(float(v), 3) for v in t_start],
        [round(float(v), 3) for v in t_end],
    )


def _resolve_shot_ref_image(planning_dir: Path, shot_key: str, ref_keys: list[str] | None = None) -> str:
    candidates: list[str] = []
    if shot_key:
        candidates.append(shot_key)
    for rk in ref_keys or []:
        cleaned = str(rk or "").removeprefix("image:")
        if cleaned and cleaned not in candidates:
            candidates.append(cleaned)
    files = _resolve_reference_files(planning_dir, shot_key, candidates)
    return str(files[0]) if files else ""


def _vec3(val: Any, fallback: list[float]) -> list[float]:
    if isinstance(val, (list, tuple)) and len(val) == 3:
        out: list[float] = []
        for idx, item in enumerate(val):
            try:
                num = float(item)
            except (TypeError, ValueError):
                return list(fallback)
            if not math.isfinite(num):
                return list(fallback)
            out.append(round(max(-500.0, min(500.0, num)), 3))
        return out
    return list(fallback)


def _sanitize_name(raw: Any, default: str = "") -> str:
    clean = re.sub(r"[^A-Za-z0-9._ -]+", "", str(raw or "").strip())[:80]
    return clean or default


def _extract_title_from_text(film_bible_text: str, shots_input: list[dict[str, Any]]) -> tuple[str, str]:
    main_title = ""
    for line in str(film_bible_text or "").splitlines():
        m = re.match(r"^#\s*Film Bible\s*[-:\u2013\u2014]\s*(.+)$", line.strip(), flags=re.IGNORECASE)
        if m:
            candidate = re.sub(r"\b(intro|video|storyboard|teaser|trailer)\b", "", m.group(1), flags=re.IGNORECASE).strip(" -:")
            if candidate:
                main_title = candidate
                break
    blob = f"{film_bible_text} " + " ".join(f"{s.get('caption', '')} {s.get('note', '')}" for s in shots_input)
    low = blob.lower()
    if "decisions" in low:
        return ("Decisions", "AI")
    if main_title:
        parts = main_title.split()
        if len(parts) >= 2 and parts[-1].upper() == "AI":
            return (" ".join(parts[:-1]), "AI")
        return (main_title[:24], "")
    return ("Title", "AI")


def _validate_scene_blueprint(raw: Any, duration_s: float) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    dur = max(0.2, float(duration_s or 1.0))

    raw_stage = raw.get("stage") if isinstance(raw.get("stage"), dict) else {}
    floor_style = str(raw_stage.get("floor_style") or "reflective_wet").strip().lower()
    if floor_style not in FLOOR_STYLES:
        floor_style = "reflective_wet"
    lpreset = str(raw_stage.get("lighting_preset") or "dark_cinematic").strip().lower()
    if lpreset not in LIGHTING_PRESETS:
        lpreset = "dark_cinematic"
    stage_out: dict[str, Any] = {
        "floor_style": floor_style,
        "lighting_preset": lpreset,
        "floor_color": _clamp_vec(raw_stage.get("floor_color"), lo=0.0, hi=1.0) or [0.025, 0.032, 0.055],
        "world_color": _clamp_vec(raw_stage.get("world_color"), lo=0.0, hi=1.0) or [0.015, 0.022, 0.04],
    }

    lights_out: list[dict[str, Any]] = []
    for idx, ld in enumerate((raw_stage.get("lights") or [])[:6]):
        if not isinstance(ld, dict):
            continue
        ltype = str(ld.get("type") or "AREA").strip().upper()
        if ltype not in _LIGHT_TYPES:
            ltype = "AREA"
        try:
            energy = round(max(5.0, min(5000.0, float(ld.get("energy") or 500.0))), 1)
        except (TypeError, ValueError):
            energy = 500.0
        try:
            size = round(max(0.25, min(15.0, float(ld.get("size") or 4.0))), 2)
        except (TypeError, ValueError):
            size = 4.0
        lights_out.append({
            "name": _sanitize_name(ld.get("name"), f"PrevizLight_{idx + 1}"),
            "type": ltype,
            "location": _clamp_vec(ld.get("location"), lo=-100.0, hi=100.0) or [4.0, -6.0, 5.0],
            "target": _clamp_vec(ld.get("target"), lo=-100.0, hi=100.0) or [0.0, 0.0, 1.2],
            "color": _clamp_vec(ld.get("color"), lo=0.0, hi=1.0) or [0.85, 0.94, 1.0],
            "energy": energy,
            "size": size,
        })
    if lights_out:
        stage_out["lights"] = lights_out

    entities_out: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for idx, ent in enumerate((raw.get("entities") or [])[:32]):
        if not isinstance(ent, dict):
            continue
        base_name = _sanitize_name(ent.get("name"), f"Entity_{idx + 1}")
        name = base_name
        suffix = 2
        while name in seen_names:
            name = f"{base_name}_{suffix}"
            suffix += 1
        seen_names.add(name)

        kind = str(ent.get("kind") or "cube").strip().lower()
        if kind not in ENTITY_KINDS:
            kind = "cube"
        mat_style = str(ent.get("material") or "matte").strip().lower()
        if mat_style not in MATERIAL_STYLES:
            mat_style = "matte"
        try:
            em = round(max(0.0, min(50.0, float(ent.get("emission_strength") or 0.0))), 2)
        except (TypeError, ValueError):
            em = 0.0

        clean_ent: dict[str, Any] = {
            "name": name,
            "kind": kind,
            "location": _clamp_vec(ent.get("location"), lo=-200.0, hi=200.0) or [0.0, 0.0, 1.2],
            "rotation_deg": _clamp_vec(ent.get("rotation_deg"), lo=-3600.0, hi=3600.0) or [0.0, 0.0, 0.0],
            "scale": _clamp_vec(ent.get("scale"), lo=0.05, hi=50.0) or [1.0, 1.0, 1.0],
            "color": _clamp_vec(ent.get("color"), lo=0.0, hi=1.0) or [0.22, 0.76, 1.0],
            "material": mat_style,
            "emission_strength": em,
        }
        accent = _clamp_vec(ent.get("accent_color"), lo=0.0, hi=1.0)
        if accent:
            clean_ent["accent_color"] = accent
        for t_key in ("visible_from_s", "visible_until_s"):
            if ent.get(t_key) is not None:
                try:
                    t_val = float(ent[t_key])
                    if math.isfinite(t_val):
                        clean_ent[t_key] = round(max(0.0, min(dur, t_val)), 3)
                except (TypeError, ValueError):
                    pass
        if isinstance(ent.get("text"), str) and ent["text"].strip():
            clean_ent["text"] = ent["text"].strip()[:48]
        if isinstance(ent.get("accent_text"), str) and ent["accent_text"].strip():
            clean_ent["accent_text"] = ent["accent_text"].strip()[:16]
        ears = str(ent.get("ears") or "").strip().lower()
        if ears in _EARS_STYLES:
            clean_ent["ears"] = ears
        if "glasses" in ent:
            clean_ent["glasses"] = bool(ent["glasses"])
        if "headphones" in ent:
            clean_ent["headphones"] = bool(ent["headphones"])
        if ent.get("length") is not None:
            try:
                clean_ent["length"] = round(max(1.0, min(40.0, float(ent["length"]))), 2)
            except (TypeError, ValueError):
                pass
        if ent.get("amplitude") is not None:
            try:
                clean_ent["amplitude"] = round(max(0.1, min(6.0, float(ent["amplitude"]))), 2)
            except (TypeError, ValueError):
                pass
        if ent.get("strands") is not None:
            try:
                clean_ent["strands"] = max(1, min(4, int(ent["strands"])))
            except (TypeError, ValueError):
                pass
        entities_out.append(clean_ent)

    if not entities_out:
        return {}
    return {"stage": stage_out, "entities": entities_out}


def _match_keyword_span(shots: list[dict[str, Any]], keywords: tuple[str, ...]) -> tuple[float, float] | None:
    spans = []
    for s in shots:
        text = f"{s.get('caption', '')} {s.get('note', '')} {s.get('notes', '')}".lower()
        if any(k in text for k in keywords):
            spans.append((float(s["start_s"]), float(s["end_s"])))
    if not spans:
        return None
    return min(sp[0] for sp in spans), max(sp[1] for sp in spans)


def _build_deterministic_blueprint(
    shots: list[dict[str, Any]],
    film_bible_text: str,
    duration_s: float,
    allow_logo: bool = True,
) -> dict[str, Any]:
    """Construct a real 3D blocked scene blueprint from Film Bible & shot notes (never flat TV cards)."""
    all_text = f"{film_bible_text}\n" + "\n".join(f"{s.get('caption', '')} {s.get('note', '')}" for s in shots)
    low = all_text.lower()
    dur = max(0.2, float(duration_s or 1.0))

    if any(k in low for k in ("bright", "daylight", "white studio", "clean white")):
        floor_style = "light_cyclorama"
        lighting_preset = "bright_studio"
        world_color = [0.22, 0.25, 0.30]
        floor_color = [0.76, 0.80, 0.86]
    elif any(k in low for k in ("wet", "obsidian", "reflective", "mirror", "dark stage", "void")):
        floor_style = "reflective_wet"
        lighting_preset = "neon_cyan"
        world_color = [0.012, 0.018, 0.036]
        floor_color = [0.02, 0.028, 0.048]
    else:
        floor_style = "studio_grid"
        lighting_preset = "dark_cinematic"
        world_color = [0.02, 0.03, 0.055]
        floor_color = [0.05, 0.065, 0.1]

    entities: list[dict[str, Any]] = []
    orb_span = _match_keyword_span(shots, ("orb", "oracle", "sphere", "crystal", "pinpoint", "glow", "shell"))
    shatter_span = _match_keyword_span(shots, ("shatter", "burst", "explode", "explosion", "shard", "shockwave", "break out"))
    char_span = _match_keyword_span(shots, ("llama", "mascot", "character", "hero", "person", "creature", "robot", "host", "avatar"))
    wave_span = _match_keyword_span(shots, ("wave", "waveform", "ribbon", "tide", "pulse", "stream", "frequency"))
    bolt_span = _match_keyword_span(shots, ("lightning", "bolt", "strike", "electric", "spark"))
    logo_span = _match_keyword_span(shots, ("logo", "title", "wordmark", "lockup", "badge", "brand"))

    if orb_span:
        until_s = shatter_span[1] if shatter_span else orb_span[1]
        entities.append({
            "name": "OracleOrb",
            "kind": "glass_orb",
            "location": [0.0, 0.0, 1.45],
            "scale": [1.05, 1.05, 1.05],
            "color": [0.18, 0.82, 1.0],
            "accent_color": [0.08, 0.45, 1.0],
            "material": "glass",
            "emission_strength": 5.5,
            "visible_from_s": orb_span[0],
            "visible_until_s": min(dur, until_s + 0.35),
        })

    if shatter_span:
        entities.append({
            "name": "ShardBurst",
            "kind": "shard_burst",
            "location": [0.0, 0.0, 1.45],
            "scale": [1.1, 1.1, 1.1],
            "color": [0.22, 0.88, 1.0],
            "accent_color": [0.95, 0.98, 1.0],
            "material": "glass",
            "emission_strength": 6.5,
            "visible_from_s": shatter_span[0],
            "visible_until_s": min(dur, shatter_span[1] + 0.5),
        })

    has_both_hero_and_logo = bool(char_span and logo_span)
    if char_span:
        ears = "tall" if any(k in low for k in ("llama", "alpaca", "rabbit", "bunny", "fox", "deer")) else (
            "round" if any(k in low for k in ("bear", "mouse", "panda")) else "none"
        )
        is_gold = any(k in low for k in ("gold", "golden", "amber", "llama", "tan", "warm fur"))
        entities.append({
            "name": "HeroCharacter",
            "kind": "character",
            "location": [-1.45, -0.2, 1.15] if has_both_hero_and_logo else [0.0, 0.0, 1.35],
            "scale": [0.78, 0.78, 0.78] if has_both_hero_and_logo else [1.0, 1.0, 1.0],
            "color": [0.88, 0.58, 0.24] if is_gold else [0.78, 0.82, 0.88],
            "accent_color": [0.85, 0.36, 0.14],
            "material": "matte",
            "emission_strength": 0.4,
            "ears": ears,
            "glasses": any(k in low for k in ("glasses", "aviator", "sunglass", "shades", "goggle")),
            "headphones": any(k in low for k in ("headphone", "headset", "earcup", "copper")),
            "visible_from_s": char_span[0],
            "visible_until_s": min(dur, (wave_span[1] if wave_span else char_span[1]) + 0.2),
        })

    if wave_span:
        entities.append({
            "name": "EnergyWaveform",
            "kind": "waveform",
            "location": [0.0, 0.25, 1.35],
            "scale": [1.0, 1.0, 1.0],
            "color": [0.15, 0.86, 1.0],
            "accent_color": [0.92, 0.22, 0.72],
            "material": "emissive",
            "emission_strength": 6.0,
            "length": 11.0,
            "amplitude": 0.85,
            "strands": 3,
            "visible_from_s": wave_span[0],
            "visible_until_s": dur,
        })

    if bolt_span:
        entities.append({
            "name": "LightningBolt",
            "kind": "lightning",
            "location": [0.4, -0.1, 2.0],
            "scale": [0.85, 0.85, 0.85],
            "color": [0.68, 0.94, 1.0],
            "accent_color": [0.22, 0.65, 1.0],
            "material": "emissive",
            "emission_strength": 14.0,
            "visible_from_s": bolt_span[0],
            "visible_until_s": min(dur, bolt_span[1] + 0.25),
        })

    if logo_span and allow_logo:
        title_txt, accent_txt = _extract_title_from_text(film_bible_text, shots)
        entities.append({
            "name": "TitleLogo",
            "kind": "text_3d",
            "location": [0.55, 0.45, 1.55] if has_both_hero_and_logo else [0.0, 0.0, 1.5],
            "scale": [0.50, 0.50, 0.50] if has_both_hero_and_logo else [0.62, 0.62, 0.62],
            "color": [0.95, 0.97, 1.0],
            "accent_color": [0.95, 0.42, 0.14],
            "material": "emissive",
            "emission_strength": 5.5,
            "text": title_txt,
            "accent_text": accent_txt,
            "visible_from_s": logo_span[0],
            "visible_until_s": dur,
        })

    if entities and min(float(e.get("visible_from_s") or 0.0) for e in entities) > 0.0:
        earliest = min(entities, key=lambda e: float(e.get("visible_from_s") or 0.0))
        earliest["visible_from_s"] = 0.0

    if not entities:
        entities = [
            {
                "name": "HeroSubject",
                "kind": "glass_orb",
                "location": [0.0, 0.0, 1.45],
                "scale": [1.0, 1.0, 1.0],
                "color": [0.22, 0.78, 1.0],
                "accent_color": [0.95, 0.56, 0.18],
                "material": "glass",
                "emission_strength": 4.5,
            },
            {
                "name": "StagePedestal",
                "kind": "pedestal",
                "location": [0.0, 0.0, 0.35],
                "scale": [1.0, 1.0, 1.0],
                "color": [0.16, 0.22, 0.32],
                "accent_color": [0.25, 0.75, 1.0],
                "material": "metallic",
                "emission_strength": 1.2,
            },
            {
                "name": "BackdropArch",
                "kind": "arch",
                "location": [0.0, 3.6, 1.5],
                "scale": [1.2, 1.0, 1.2],
                "color": [0.18, 0.26, 0.42],
                "material": "glossy",
                "emission_strength": 0.4,
            },
        ]

    stage = {
        "floor_style": floor_style,
        "lighting_preset": lighting_preset,
        "floor_color": floor_color,
        "world_color": world_color,
        "lights": [
            {"name": "KeyCyan", "type": "AREA", "location": [-5.0, -6.5, 5.2], "target": [0.0, 0.0, 1.4], "color": [0.35, 0.85, 1.0], "energy": 680.0, "size": 5.0},
            {"name": "WarmRim", "type": "AREA", "location": [5.8, -5.0, 4.2], "target": [0.0, 0.0, 1.4], "color": [1.0, 0.65, 0.32], "energy": 480.0, "size": 5.0},
            {"name": "BackHalo", "type": "AREA", "location": [0.0, 7.5, 5.5], "target": [0.0, 0.0, 1.4], "color": [0.42, 0.82, 1.0], "energy": 560.0, "size": 6.5},
        ],
    }
    return {"stage": stage, "entities": entities}


def _match_blueprint_entity_for_shot(
    combined_text: str,
    shot_start: float,
    shot_end: float,
    entities: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if not entities:
        return None
    mid_s = (shot_start + shot_end) * 0.5
    active = [
        e for e in entities
        if float(e.get("visible_from_s") or 0.0) <= mid_s + 0.05
        and float(e.get("visible_until_s") if e.get("visible_until_s") is not None else 9999.0) >= mid_s - 0.05
    ]
    pool = active or entities
    low = combined_text.lower()
    keyword_map = (
        (("logo", "title", "wordmark", "lockup", "badge", "decisions"), {"text_3d", "logo"}),
        (("lightning", "bolt", "strike", "electric"), {"lightning"}),
        (("llama", "mascot", "character", "hero", "figure", "person"), {"character", "mascot", "figure"}),
        (("shatter", "burst", "explode", "shard", "shockwave"), {"shard_burst", "explosion"}),
        (("wave", "waveform", "ribbon", "tide", "pulse", "frequency"), {"waveform", "ribbon"}),
        (("orb", "oracle", "sphere", "crystal", "pinpoint", "glow"), {"glass_orb", "orb"}),
    )
    for kws, kinds in keyword_map:
        if any(k in low for k in kws):
            for ent in pool:
                if ent.get("kind") in kinds:
                    return ent
    words = [w for w in re.findall(r"[a-z0-9]{3,}", low) if w not in {"shot", "camera", "the", "and", "with", "into", "from"}]
    best = None
    best_score = 0
    for ent in pool:
        ename = str(ent.get("name") or "").lower()
        score = sum(2 if w == ename else 1 for w in words if w in ename)
        if score > best_score:
            best_score = score
            best = ent
    return best or pool[0]


def build_deterministic_spec(
    shots_input: list[dict[str, Any]],
    manifest: dict[str, Any],
    duration_s: float,
    engine: str,
    hud: bool,
    planning_dir: Path,
    *,
    film_bible_text: str = "",
) -> dict[str, Any]:
    scene_mode = "blend" if manifest.get("mode") == "blend" else "generated_3d"
    bounds = manifest.get("bounds") or {}
    radius = float(bounds.get("radius") or 6.0)
    center = bounds.get("center") or [0.0, 0.0, 1.4]

    n = max(1, len(shots_input))
    fallback_step = float(duration_s) / n
    cursor = 0.0
    normalized_inputs: list[dict[str, Any]] = []
    for raw_shot in shots_input:
        s_raw = raw_shot.get("start_s")
        e_raw = raw_shot.get("end_s")
        s_val = float(s_raw) if s_raw is not None and math.isfinite(float(s_raw)) else cursor
        e_val = float(e_raw) if e_raw is not None and math.isfinite(float(e_raw)) else s_val + fallback_step
        s_val = max(0.0, min(float(duration_s) - 0.1, round(s_val, 3)))
        e_val = max(s_val + 0.1, min(float(duration_s), round(e_val, 3)))
        cursor = e_val
        normalized_inputs.append({**raw_shot, "start_s": s_val, "end_s": e_val})

    blueprint: dict[str, Any] = {}
    if scene_mode != "blend":
        bible_text = film_bible_text
        if not bible_text:
            bible_text = str((read_film_bible(planning_dir) or {}).get("content") or "")
        shot_types = [
            normalize_content_type(s.get("content_type"), f"{s.get('caption', '')} {s.get('note', '')}")
            for s in normalized_inputs
        ]
        allow_logo = not shot_types or any(kind != "intro_3d" for kind in shot_types)
        blueprint = _build_deterministic_blueprint(normalized_inputs, bible_text, duration_s, allow_logo=allow_logo)

    specs: list[dict[str, Any]] = []
    entities = blueprint.get("entities") or []
    for idx, raw_shot in enumerate(normalized_inputs):
        shot_key = str(raw_shot.get("shot_key") or raw_shot.get("key") or f"shot_{idx + 1}").strip()
        try:
            safe_key = _safe_screen_key(shot_key)
        except ValueError:
            safe_key = f"shot_{idx + 1}"
        caption = str(raw_shot.get("caption") or f"Shot {idx + 1}").strip()[:120]
        note = str(raw_shot.get("note") or "").strip()[:1000]
        s_val = float(raw_shot["start_s"])
        e_val = float(raw_shot["end_s"])

        combined_text = f"{caption} {note}"
        content_type = normalize_content_type(raw_shot.get("content_type"), combined_text)
        move = _infer_camera_move(combined_text, idx, content_type)

        if scene_mode == "blend":
            matched = _match_target_object(combined_text, manifest)
            target_name = str(matched.get("name") or "") if matched else ""
            target_pt = matched.get("center") if matched else list(center)
            dist = max(3.5, min(24.0, radius * 1.15))
        else:
            matched_ent = _match_blueprint_entity_for_shot(combined_text, s_val, e_val, entities)
            target_name = str(matched_ent.get("name") or "") if matched_ent else ""
            target_pt = list(matched_ent.get("location") or center) if matched_ent else list(center)
            dist = 5.4 if (matched_ent and matched_ent.get("kind") in {"waveform", "text_3d", "logo"}) else 4.8

        mismatch = None
        if content_type == "intro_3d" and target_name == "TitleLogo":
            target_name = ""
            target_pt = list(center)
            if move in {"orbit_right", "orbit_left", "static"}:
                move = "push_in"
            mismatch = previs_mismatch(content_type, spins=True)
        lens_mm = 28.0 if move in {"pull_out", "crane_up"} else (50.0 if move in {"push_in", "orbit_left", "orbit_right"} else 35.0)
        cam_start, cam_end, target_start, target_end = _compute_move_endpoints(move, target_pt, dist, 0.0)
        join_instruction = str(raw_shot.get("join_instruction") or ("hard_cut" if idx == 0 else "continuous")).strip().lower()
        motion_class = str(raw_shot.get("motion_class") or "").strip().lower()
        # Preserve camera continuity across continuous joins instead of teleporting back to yaw=0
        if (
            idx > 0
            and specs
            and join_instruction == "continuous"
            and motion_class != "new_scene"
            and specs[-1].get("cam_end")
            and specs[-1].get("target_end")
        ):
            prev_cam_end = list(specs[-1]["cam_end"])
            prev_target_end = list(specs[-1]["target_end"])
            delta_cam = [cam_end[j] - cam_start[j] for j in range(3)]
            cam_start = prev_cam_end
            cam_end = [round(prev_cam_end[j] + delta_cam[j], 3) for j in range(3)]
            target_start = prev_target_end
        ref_keys = [str(k) for k in (raw_shot.get("ref_keys") or []) if k]
        ref_image = _resolve_shot_ref_image(planning_dir, safe_key, ref_keys)

        shot_entry: dict[str, Any] = {
            "index": idx,
            "shot_key": shot_key,
            "safe_shot_key": safe_key,
            "caption": caption,
            "start_s": s_val,
            "end_s": e_val,
            "content_type": content_type,
            "join_instruction": join_instruction,
            "previs_mismatch": mismatch,
            "camera_move": move,
            "lens_mm": lens_mm,
            "target_object": target_name,
            "cam_start": cam_start,
            "cam_end": cam_end,
            "target_start": target_start,
            "target_end": target_end,
            "subject_motion": note[:180],
            "ref_image": ref_image,
            "notes": note[:320] or f"{move.replace('_', ' ')} framing on {target_name or caption}",
        }
        if scene_mode != "blend" and target_name == "OracleOrb" and any(k in combined_text.lower() for k in ("pinpoint", "grow", "bloom", "appear")):
            shot_entry["object_animations"] = [{"object": "OracleOrb", "start_scale": [0.18, 0.18, 0.18], "end_scale": [1.05, 1.05, 1.05]}]
        elif scene_mode != "blend" and target_name == "ShardBurst":
            shot_entry["object_animations"] = [{"object": "ShardBurst", "start_scale": [0.35, 0.35, 0.35], "end_scale": [2.2, 2.2, 2.2]}]
        elif scene_mode != "blend" and target_name == "TitleLogo" and any(k in combined_text.lower() for k in ("reveal", "resolve", "lock", "hold")):
            shot_entry["object_animations"] = [{"object": "TitleLogo", "start_scale": [0.75, 0.75, 0.75], "end_scale": [1.05, 1.05, 1.05]}]
        specs.append(shot_entry)

    out: dict[str, Any] = {
        "fps": 24,
        "width": 1280,
        "height": 720,
        "duration_s": round(float(duration_s), 3),
        "engine": engine if engine in RENDER_ENGINES else "workbench",
        "hud": bool(hud),
        "scene_mode": scene_mode,
        "shots": specs,
    }
    if blueprint:
        out["scene_blueprint"] = blueprint
    return out


def _clamp_vec(raw: Any, *, lo: float = -500.0, hi: float = 500.0) -> list[float] | None:
    if not isinstance(raw, (list, tuple)) or len(raw) != 3:
        return None
    out: list[float] = []
    for item in raw:
        try:
            val = float(item)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(val):
            return None
        out.append(round(max(lo, min(hi, val)), 3))
    return out


def _validate_scene_edits(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    lighting = raw.get("lighting")
    if isinstance(lighting, dict):
        l_out: dict[str, Any] = {}
        preset = str(lighting.get("preset") or "").strip().lower()
        if preset in LIGHTING_PRESETS:
            l_out["preset"] = preset
        if lighting.get("energy_scale") is not None:
            try:
                es = float(lighting["energy_scale"])
                if math.isfinite(es):
                    l_out["energy_scale"] = round(max(0.1, min(4.0, es)), 2)
            except (TypeError, ValueError):
                pass
        wcol = _clamp_vec(lighting.get("world_color"), lo=0.0, hi=1.0)
        if wcol:
            l_out["world_color"] = wcol
        if l_out:
            out["lighting"] = l_out

    raw_objs = raw.get("objects")
    if isinstance(raw_objs, list):
        objs_out: list[dict[str, Any]] = []
        for entry in raw_objs[:24]:
            if not isinstance(entry, dict):
                continue
            name = re.sub(r"[^A-Za-z0-9._ -]+", "", str(entry.get("name") or "").strip())[:80]
            if not name:
                continue
            action = str(entry.get("action") or "transform").strip().lower()
            if action not in _SCENE_ACTIONS:
                action = "transform"
            clean: dict[str, Any] = {"name": name, "action": action}
            if action == "add_primitive":
                prim = str(entry.get("primitive") or "cube").strip().lower()
                clean["primitive"] = prim if prim in _PRIMITIVES else "cube"
            loc = _clamp_vec(entry.get("location"), lo=-500.0, hi=500.0)
            if loc:
                clean["location"] = loc
            rot = _clamp_vec(entry.get("rotation_deg"), lo=-3600.0, hi=3600.0)
            if rot:
                clean["rotation_deg"] = rot
            scl = _clamp_vec(entry.get("scale"), lo=0.05, hi=50.0)
            if scl:
                clean["scale"] = scl
            col = _clamp_vec(entry.get("color"), lo=0.0, hi=1.0)
            if col:
                clean["color"] = col
            objs_out.append(clean)
        if objs_out:
            out["objects"] = objs_out
    return out


def _validate_object_animations(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for entry in raw[:12]:
        if not isinstance(entry, dict):
            continue
        obj_name = re.sub(r"[^A-Za-z0-9._ -]+", "", str(entry.get("object") or "").strip())[:80]
        if not obj_name:
            continue
        clean: dict[str, Any] = {"object": obj_name}
        for key, bounds in (
            ("start_location", (-500.0, 500.0)),
            ("end_location", (-500.0, 500.0)),
            ("start_scale", (0.05, 50.0)),
            ("end_scale", (0.05, 50.0)),
            ("start_rotation_deg", (-3600.0, 3600.0)),
            ("end_rotation_deg", (-3600.0, 3600.0)),
        ):
            vec = _clamp_vec(entry.get(key), lo=bounds[0], hi=bounds[1])
            if vec:
                clean[key] = vec
        if "visible" in entry and isinstance(entry["visible"], bool):
            clean["visible"] = entry["visible"]
        for em_key in ("start_emission", "end_emission"):
            if entry.get(em_key) is not None:
                try:
                    ev = float(entry[em_key])
                    if math.isfinite(ev):
                        clean[em_key] = round(max(0.0, min(50.0, ev)), 2)
                except (TypeError, ValueError):
                    pass
        if len(clean) > 1:
            out.append(clean)
    return out


def validate_and_clamp_spec(
    raw_spec: dict[str, Any] | None,
    shots_input: list[dict[str, Any]],
    manifest: dict[str, Any],
    duration_s: float,
    engine: str,
    hud: bool,
    planning_dir: Path,
) -> dict[str, Any]:
    """Merge AI or user-edited PrevizSpec safely onto a valid baseline spec."""
    base = build_deterministic_spec(shots_input, manifest, duration_s, engine, hud, planning_dir)
    if not isinstance(raw_spec, dict):
        return base

    if base["scene_mode"] != "blend":
        bp = _validate_scene_blueprint(raw_spec.get("scene_blueprint"), duration_s)
        if bp:
            base["scene_blueprint"] = bp

    if base["scene_mode"] == "blend" and raw_spec.get("preserve_blend_camera") is True:
        base["preserve_blend_camera"] = True

    scene_edits = _validate_scene_edits(raw_spec.get("scene_edits"))
    if scene_edits:
        base["scene_edits"] = scene_edits

    raw_shots = raw_spec.get("shots")
    if not isinstance(raw_shots, list):
        return base

    by_key = {
        str(item.get("shot_key") or ""): item
        for item in raw_shots
        if isinstance(item, dict) and item.get("shot_key")
    }
    objects_by_name: dict[str, dict[str, Any]] = {
        str(obj.get("name") or ""): {"center": obj.get("center") or [0.0, 0.0, 1.4]}
        for obj in (manifest.get("objects") or [])
        if obj.get("name")
    }
    for ent in (base.get("scene_blueprint") or {}).get("entities") or []:
        if isinstance(ent, dict) and ent.get("name"):
            objects_by_name[str(ent["name"])] = {"center": ent.get("location") or [0.0, 0.0, 1.4]}

    for idx, bshot in enumerate(base["shots"]):
        cand = by_key.get(bshot["shot_key"]) or (raw_shots[idx] if idx < len(raw_shots) and isinstance(raw_shots[idx], dict) else None)
        if not cand:
            continue

        move = str(cand.get("camera_move") or bshot["camera_move"]).strip().lower()
        if move not in CAMERA_MOVES:
            move = bshot["camera_move"]

        try:
            lens = float(cand.get("lens_mm") if cand.get("lens_mm") is not None else bshot["lens_mm"])
            if not math.isfinite(lens):
                lens = bshot["lens_mm"]
        except (TypeError, ValueError):
            lens = bshot["lens_mm"]
        lens = round(max(14.0, min(200.0, lens)), 1)

        target_obj = str(cand.get("target_object") if cand.get("target_object") is not None else bshot["target_object"]).strip()[:120]

        has_explicit_vectors = isinstance(cand.get("cam_start"), (list, tuple)) and isinstance(cand.get("cam_end"), (list, tuple))
        recompute_move = bool(cand.get("_recompute_move")) or (
            not has_explicit_vectors and (move != bshot["camera_move"] or target_obj != bshot["target_object"])
        )

        if recompute_move:
            target_pt = bshot["target_start"]
            if target_obj in objects_by_name:
                target_pt = objects_by_name[target_obj]["center"]
            dist = 4.8 if base["scene_mode"] != "blend" else max(3.5, min(24.0, float((manifest.get("bounds") or {}).get("radius") or 6.0) * 1.15))
            cs, ce, ts, te = _compute_move_endpoints(move, target_pt, dist, 0.0)
        else:
            cs = _vec3(cand.get("cam_start"), bshot["cam_start"])
            ce = _vec3(cand.get("cam_end"), bshot["cam_end"])
            ts = _vec3(cand.get("target_start"), bshot["target_start"])
            te = _vec3(cand.get("target_end"), bshot["target_end"])

        bshot["camera_move"] = move
        bshot["lens_mm"] = lens
        bshot["target_object"] = target_obj
        bshot["cam_start"] = cs
        bshot["cam_end"] = ce
        bshot["target_start"] = ts
        bshot["target_end"] = te
        anims = _validate_object_animations(cand.get("object_animations"))
        if anims:
            bshot["object_animations"] = anims
        if isinstance(cand.get("subject_motion"), str) and cand["subject_motion"].strip():
            bshot["subject_motion"] = cand["subject_motion"].strip()[:240]
        if isinstance(cand.get("notes"), str) and cand["notes"].strip():
            bshot["notes"] = cand["notes"].strip()[:320]

    return base


def _extract_json_block(text: str) -> dict[str, Any] | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", raw)
    if fence:
        raw = fence.group(1).strip()
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        parsed = json.loads(raw[start : end + 1])
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        return None


def _apply_shot_overrides(spec: dict[str, Any], overrides: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    if not overrides:
        return spec["shots"]
    by_key = {str(o.get("shot_key") or ""): o for o in overrides if isinstance(o, dict)}
    out: list[dict[str, Any]] = []
    for idx, shot in enumerate(spec.get("shots") or []):
        merged = dict(shot)
        ov = by_key.get(shot["shot_key"]) or (overrides[idx] if idx < len(overrides) and isinstance(overrides[idx], dict) else None)
        if ov:
            new_move = str(ov.get("camera_move") or merged["camera_move"]).strip().lower()
            new_target = str(ov.get("target_object") if ov.get("target_object") is not None else merged["target_object"]).strip()
            if new_move != merged["camera_move"] or new_target != merged["target_object"]:
                merged["_recompute_move"] = True
            if "camera_move" in ov:
                merged["camera_move"] = new_move
            if "lens_mm" in ov and ov["lens_mm"] not in (None, ""):
                merged["lens_mm"] = ov["lens_mm"]
            if "target_object" in ov:
                merged["target_object"] = new_target
            if isinstance(ov.get("notes"), str):
                merged["notes"] = ov["notes"]
        out.append(merged)
    return out


def _sample_evenly(items: list[Any], limit: int) -> list[Any]:
    if len(items) <= limit:
        return items
    if limit <= 1:
        return [items[0]]
    idxs = sorted({round(i * (len(items) - 1) / (limit - 1)) for i in range(limit)})
    return [items[i] for i in idxs]


def _build_vision_image_blocks(spec_shots: list[dict[str, Any]], *, parent_diagram: Path | None = None) -> list[dict[str, Any]]:
    """Attach up to 6 evenly sampled storyboard stills (640px) + optional parent diagram for multimodal AI 3D scene design."""
    from PIL import Image

    blocks: list[dict[str, Any]] = []
    paths: list[tuple[str, Path]] = []
    if parent_diagram and parent_diagram.is_file():
        paths.append(("Previous top-down camera & motion flow diagram", parent_diagram))
    shot_refs: list[tuple[str, Path]] = []
    for idx, s in enumerate(spec_shots):
        ref = str(s.get("ref_image") or "").strip()
        if ref and Path(ref).is_file():
            shot_refs.append((
                f"Shot {idx + 1} ({s.get('start_s', 0)}s-{s.get('end_s', 0)}s: {s.get('caption', '')}) reference frame",
                Path(ref),
            ))
    paths.extend(_sample_evenly(shot_refs, 6))

    for label, img_path in paths:
        try:
            with Image.open(img_path) as im:
                im = im.convert("RGB")
                im.thumbnail((640, 640))
                buf = io.BytesIO()
                im.save(buf, format="JPEG", quality=82)
            b64 = base64.b64encode(buf.getvalue()).decode("ascii")
            blocks.append({"type": "text", "text": f"[Visual context: {label}]"})
            blocks.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
        except Exception:
            continue
    return blocks


def _apply_feedback_heuristics(spec: dict[str, Any], feedback: str) -> dict[str, Any]:
    """Deterministic fallback adjustments when AI route is unavailable during quick feedback tests."""
    low = feedback.lower().strip()
    if not low:
        return spec
    edits = dict(spec.get("scene_edits") or {})
    if any(k in low for k in ("darker", "dramatic", "moody")):
        edits["lighting"] = {"preset": "dark_cinematic", "energy_scale": 0.7}
    elif any(k in low for k in ("bright", "brighter", "daylight")):
        edits["lighting"] = {"preset": "bright_studio", "energy_scale": 1.6}
    elif "neon" in low or "cyan" in low:
        edits["lighting"] = {"preset": "neon_cyan", "energy_scale": 1.2}
    elif "warm" in low or "golden" in low:
        edits["lighting"] = {"preset": "warm_golden", "energy_scale": 1.3}
    if edits:
        spec["scene_edits"] = _validate_scene_edits(edits)

    for shot in spec.get("shots") or []:
        if "wider" in low or "pull out" in low:
            shot["lens_mm"] = round(max(18.0, float(shot.get("lens_mm") or 35.0) - 10.0), 1)
        elif "zoom in" in low or "tighter" in low or "closer" in low:
            shot["lens_mm"] = round(min(100.0, float(shot.get("lens_mm") or 35.0) + 12.0), 1)
    return spec


def _sync_poses_from_projection(spec: dict[str, Any], proj_path: Path, spec_path: Path | None = None) -> None:
    if not proj_path.is_file():
        return
    try:
        proj = json.loads(proj_path.read_text(encoding="utf-8"))
        for s_orig, s_proj in zip(spec.get("shots") or [], proj.get("shots") or []):
            for k in ("cam_start", "cam_end", "target_start", "target_end", "lens_mm"):
                if s_proj.get(k) is not None:
                    s_orig[k] = s_proj[k]
        if spec_path is not None:
            spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")
    except (OSError, ValueError):
        pass


def _patched_baseline(baseline: dict[str, Any], shots_list: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "shots": shots_list,
        "scene_edits": baseline.get("scene_edits"),
        "scene_blueprint": baseline.get("scene_blueprint"),
    }


def plan_previz_spec_with_ai(
    shots_input: list[dict[str, Any]],
    manifest: dict[str, Any],
    duration_s: float,
    engine: str,
    hud: bool,
    planning_dir: Path,
    *,
    use_ai: bool = True,
    feedback: str = "",
    parent_spec: dict[str, Any] | None = None,
    spec_overrides: list[dict[str, Any]] | None = None,
    board_context: str = "",
    parent_diagram: Path | None = None,
) -> tuple[dict[str, Any], str, str]:
    """Produce a validated PrevizSpec via configured Vision LLM (with Film Bible + frames) or deterministic 3D choreography."""
    bible_data = read_film_bible(planning_dir)
    bible_excerpt = str(bible_data.get("content") or "").split("## References")[0].strip()[:3500]
    baseline = build_deterministic_spec(shots_input, manifest, duration_s, engine, hud, planning_dir, film_bible_text=bible_excerpt)
    if parent_spec:
        baseline = validate_and_clamp_spec(parent_spec, shots_input, manifest, duration_s, engine, hud, planning_dir)

    if spec_overrides and not feedback.strip():
        final_spec = validate_and_clamp_spec(_patched_baseline(baseline, _apply_shot_overrides(baseline, spec_overrides)), shots_input, manifest, duration_s, engine, hud, planning_dir)
        return final_spec, "manual", "Applied direct per-shot camera overrides."

    if manifest.get("mode") == "blend" and manifest.get("active_camera_animated") and not feedback.strip() and not spec_overrides and not parent_spec:
        baseline["preserve_blend_camera"] = True
        cam_name = manifest.get("active_camera") or "MainCamera"
        return baseline, "blend_native", f"Using native animated camera ({cam_name}) from {manifest.get('blend_name') or '.blend'}."

    if not use_ai:
        if spec_overrides:
            baseline = validate_and_clamp_spec(_patched_baseline(baseline, _apply_shot_overrides(baseline, spec_overrides)), shots_input, manifest, duration_s, engine, hud, planning_dir)
        baseline = _apply_feedback_heuristics(baseline, feedback)
        return baseline, "deterministic", "Built 3D blocked scene deterministically from Film Bible, shot notes, and timing."

    try:
        from distr.core import llm_factory
        from distr.core.agent.services.llm.image_utils import check_vision_model_support, resolve_vision_model
        from distr.core.settings import load_settings_from_db

        settings = load_settings_from_db() or {}
        provider, model = llm_factory.resolve_settings_keys(settings)
        vision_blocks = _build_vision_image_blocks(baseline["shots"], parent_diagram=parent_diagram)

        if vision_blocks and (not provider or not model or not check_vision_model_support(model, provider)):
            vision_pair = resolve_vision_model(settings)
            if vision_pair:
                provider = llm_factory.normalize_provider(vision_pair[0])
                model = vision_pair[1]

        if not provider or not model:
            raise ValueError("No planning or vision LLM is configured.")

        has_vision = bool(vision_blocks) and check_vision_model_support(model, provider)
        scene_mode = manifest.get("mode", "generated_3d")

        scene_summary = {
            "mode": scene_mode,
            "blend_name": manifest.get("blend_name"),
            "bounds": manifest.get("bounds"),
            "objects": [
                {"name": o.get("name"), "type": o.get("type"), "center": o.get("center"), "size": o.get("size"), "has_animation": o.get("has_animation")}
                for o in (manifest.get("objects") or [])[:30]
            ],
            "existing_cameras": manifest.get("cameras") or [],
        }
        shot_summary = [
            {
                "shot_key": s["shot_key"],
                "caption": s["caption"],
                "start_s": s["start_s"],
                "end_s": s["end_s"],
                "default_target_object": s["target_object"],
                "default_cam_start": s["cam_start"],
                "default_cam_end": s["cam_end"],
                "default_target_start": s["target_start"],
                "note": s["notes"],
            }
            for s in baseline["shots"]
        ]
        user_payload: dict[str, Any] = {
            "scene_mode": scene_mode,
            "allowed_camera_moves": list(CAMERA_MOVES),
            "allowed_lighting_presets": list(LIGHTING_PRESETS),
            "allowed_floor_styles": list(FLOOR_STYLES),
            "allowed_entity_kinds": list(ENTITY_KINDS),
            "allowed_material_styles": list(MATERIAL_STYLES),
            "allowed_scene_actions": sorted(_SCENE_ACTIONS),
            "allowed_primitives": sorted(_PRIMITIVES),
            "scene_manifest": scene_summary,
            "shots": shot_summary,
            "film_bible": bible_excerpt,
            "board_context": board_context[:3000],
        }
        if scene_mode != "blend" and baseline.get("scene_blueprint"):
            user_payload["default_scene_blueprint"] = baseline["scene_blueprint"]
        if parent_spec:
            user_payload["previous_scene_blueprint"] = parent_spec.get("scene_blueprint")
            user_payload["previous_scene_edits"] = parent_spec.get("scene_edits") or {}
            user_payload["previous_spec"] = [
                {
                    "shot_key": s.get("shot_key"),
                    "camera_move": s.get("camera_move"),
                    "lens_mm": s.get("lens_mm"),
                    "target_object": s.get("target_object"),
                    "cam_start": s.get("cam_start"),
                    "cam_end": s.get("cam_end"),
                    "target_start": s.get("target_start"),
                    "target_end": s.get("target_end"),
                    "object_animations": s.get("object_animations"),
                    "notes": s.get("notes"),
                }
                for s in (parent_spec.get("shots") or [])
            ]
        if feedback.strip():
            user_payload["user_revision_feedback"] = feedback.strip()

        sys_msg = {
            "role": "system",
            "content": (
                "You are a 3D Blender Scene & Cinematography Director. The user drives ALL Blender changes via natural language; "
                "never tell them to edit Blender manually. NEVER build flat screens, billboards, or image cards.\n"
                "Inspect every attached storyboard reference frame closely alongside film_bible and shots.\n"
                "When scene_mode is 'generated_3d': design a complete 3D \"scene_blueprint\" representing the ACTUAL physical objects, "
                "characters/mascots, stages, lighting, waveforms, explosions, lightning, and 3D text/logos INSIDE the screenshots:\n"
                "  \"scene_blueprint\": {\n"
                "    \"stage\": {\"floor_style\": one of allowed_floor_styles, \"lighting_preset\": one of allowed_lighting_presets, "
                "\"floor_color\": [r,g,b], \"world_color\": [r,g,b], "
                "\"lights\": [{\"name\", \"type\": \"AREA\"|\"POINT\"|\"SPOT\", \"location\": [x,y,z], \"target\": [x,y,z], \"color\": [r,g,b], \"energy\", \"size\"}]},\n"
                "    \"entities\": [{\"name\", \"kind\": one of allowed_entity_kinds, \"location\": [x,y,z], \"rotation_deg\": [x,y,z], \"scale\": [x,y,z], "
                "\"color\": [r,g,b], \"accent_color\": [r,g,b], \"material\": one of allowed_material_styles, \"emission_strength\": 0..50, "
                "\"visible_from_s\": float, \"visible_until_s\": float, optional character props \"ears\": \"none\"|\"tall\"|\"round\", "
                "\"glasses\": bool, \"headphones\": bool, optional text props \"text\", \"accent_text\", optional wave props \"length\", \"amplitude\", \"strands\"}]\n"
                "  }\n"
                "When scene_mode is 'blend': use the real objects from scene_manifest and optionally apply \"scene_edits\": "
                "{\"lighting\": {\"preset\", \"energy_scale\", \"world_color\"}, \"objects\": [{\"name\", \"action\", \"primitive\", \"location\", \"rotation_deg\", \"scale\", \"color\"}]}.\n"
                "Return ONLY one valid JSON object containing \"shots\" (every shot_key in order: shot_key, camera_move, lens_mm, target_object, "
                "cam_start [x,y,z], cam_end [x,y,z], target_start [x,y,z], target_end [x,y,z], subject_motion, notes, optional object_animations "
                "[{\"object\", \"visible\", \"start_location\", \"end_location\", \"start_scale\", \"end_scale\", \"start_rotation_deg\", \"end_rotation_deg\", \"start_emission\", \"end_emission\"}]) "
                "plus \"scene_blueprint\" (when generated_3d) and/or optional \"scene_edits\".\n"
                "Avoid duplicate overlapping entities for the same subject (use one text_3d entity with text + accent_text for a logo lockup), "
                "and keep camera distance >= 3.2m from characters so foreground ribbons do not clip the lens.\n"
                "In Blender, characters/logos face -Y (toward the camera at negative Y). Place entities coherently around origin so camera paths flow smoothly between shots."
            ),
        }
        json_text = json.dumps(user_payload, indent=2)
        text_only_messages = [sys_msg, {"role": "user", "content": json_text}]
        used_vision = False
        if has_vision:
            mm_messages = [sys_msg, {"role": "user", "content": [{"type": "text", "text": json_text}, *vision_blocks]}]
            try:
                reply = "".join(llm_factory.create_stream(provider, model, mm_messages, settings))
                used_vision = True
            except Exception as vis_exc:
                logger.warning("Multimodal Blender AI call failed (%s), retrying text-only", vis_exc)
                reply = "".join(llm_factory.create_stream(provider, model, text_only_messages, settings))
        else:
            reply = "".join(llm_factory.create_stream(provider, model, text_only_messages, settings))

        parsed = _extract_json_block(reply)
        if not parsed or not isinstance(parsed.get("shots"), list):
            raise ValueError("LLM response did not contain a valid PrevizSpec JSON object.")
        if parent_spec and parent_spec.get("scene_edits") and "scene_edits" not in parsed:
            parsed["scene_edits"] = parent_spec["scene_edits"]
        if parent_spec and parent_spec.get("scene_blueprint") and "scene_blueprint" not in parsed:
            parsed["scene_blueprint"] = parent_spec["scene_blueprint"]
        if spec_overrides:
            validated_first = validate_and_clamp_spec(parsed, shots_input, manifest, duration_s, engine, hud, planning_dir)
            parsed["shots"] = _apply_shot_overrides(validated_first, spec_overrides)
        final_spec = validate_and_clamp_spec(parsed, shots_input, manifest, duration_s, engine, hud, planning_dir)
        mode_tag = "ai_vision" if used_vision else "ai_text"
        note_tag = f"Planned with {provider}:{model}" + (" (vision frames + Film Bible)." if used_vision else " (Film Bible + shot notes).")
        return final_spec, mode_tag, note_tag
    except Exception as exc:
        logger.warning("AI choreography unavailable, falling back to deterministic previz planner: %s", exc)
        if spec_overrides:
            baseline = validate_and_clamp_spec(_patched_baseline(baseline, _apply_shot_overrides(baseline, spec_overrides)), shots_input, manifest, duration_s, engine, hud, planning_dir)
        baseline = _apply_feedback_heuristics(baseline, feedback)
        return baseline, "deterministic", f"Built 3D scene deterministically (AI unavailable: {str(exc)[:140]})."


def _project_point(pt: list[float] | None, proj: dict[str, Any]) -> tuple[float, float] | None:
    if not isinstance(pt, (list, tuple)) or len(pt) < 2:
        return None
    w = float(proj.get("width") or 1280)
    h = float(proj.get("height") or 720)
    scale = max(0.01, float(proj.get("ortho_scale") or 10.0))
    ortho_h = scale * (h / w)
    cx = float(proj.get("cam_x") or 0.0)
    cy = float(proj.get("cam_y") or 0.0)
    u = (float(pt[0]) - cx) / scale + 0.5
    v = 0.5 - (float(pt[1]) - cy) / ortho_h
    return (u * w, v * h)


def _draw_arrow(draw, p1: tuple[float, float], p2: tuple[float, float], *, color: tuple[int, int, int, int], width: int = 3) -> None:
    draw.line([p1, p2], fill=color, width=width)
    dx = p2[0] - p1[0]
    dy = p2[1] - p1[1]
    length = math.hypot(dx, dy)
    if length < 8.0:
        return
    ux, uy = dx / length, dy / length
    size = 11.0
    left = (p2[0] - ux * size - uy * (size * 0.55), p2[1] - uy * size + ux * (size * 0.55))
    right = (p2[0] - ux * size + uy * (size * 0.55), p2[1] - uy * size - ux * (size * 0.55))
    draw.polygon([p2, left, right], fill=color)


def _annotate_flow_diagram(raw_png: Path, projection_path: Path, spec: dict[str, Any], out_png: Path) -> None:
    from PIL import Image, ImageDraw, ImageFont

    proj = json.loads(projection_path.read_text(encoding="utf-8")) if projection_path.is_file() else {}
    with Image.open(raw_png) as img:
        canvas = img.convert("RGBA")

    overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font = ImageFont.load_default()
    w, h = canvas.size

    cyan = (56, 189, 248, 255)
    amber = (251, 191, 36, 255)
    target_col = (129, 140, 248, 220)
    cut_col = (148, 163, 184, 175)
    badge_bg = (15, 23, 42, 220)
    badge_border = (56, 189, 248, 220)
    white = (248, 250, 252, 255)

    proj_shots = proj.get("shots") or spec.get("shots") or []
    prev_end_px: tuple[float, float] | None = None
    placed_boxes: list[tuple[float, float, float, float]] = []

    for idx, shot in enumerate(proj_shots):
        cs = _project_point(shot.get("cam_start"), proj)
        ce = _project_point(shot.get("cam_end"), proj)
        ts = _project_point(shot.get("target_start"), proj)
        if cs and prev_end_px and math.hypot(cs[0] - prev_end_px[0], cs[1] - prev_end_px[1]) > 4.0:
            draw.line([prev_end_px, cs], fill=cut_col, width=2)
        if cs and ts:
            draw.line([cs, ts], fill=target_col, width=2)
            draw.ellipse([ts[0] - 4, ts[1] - 4, ts[0] + 4, ts[1] + 4], fill=target_col, outline=white, width=1)
        if cs and ce:
            if math.hypot(ce[0] - cs[0], ce[1] - cs[1]) > 5.0:
                _draw_arrow(draw, cs, ce, color=amber, width=3)
            draw.ellipse([cs[0] - 6, cs[1] - 6, cs[0] + 6, cs[1] + 6], fill=cyan, outline=white, width=2)
            prev_end_px = ce

            move_txt = str(shot.get("camera_move") or "static").replace("_", " ")
            lens_txt = f"{int(round(float(shot.get('lens_mm') or 35)))}mm"
            caption = str(shot.get("caption") or f"Shot {idx + 1}")[:20]
            label = f"S{idx + 1}: {caption} ({move_txt}, {lens_txt})"

            bbox = draw.textbbox((0, 0), label, font=font)
            tw = (bbox[2] - bbox[0]) + 14
            th = (bbox[3] - bbox[1]) + 10
            candidates = [
                (cs[0] + 12.0, cs[1] - th - 8.0),
                (cs[0] + 12.0, cs[1] + 10.0),
                (cs[0] - tw - 12.0, cs[1] - th - 8.0),
                (cs[0] - tw - 12.0, cs[1] + 10.0),
            ]
            lx, ly = candidates[0]
            placed = False
            for cx_cand, cy_cand in candidates:
                cand_x = max(10.0, min(w - tw - 10.0, cx_cand))
                cand_y = max(44.0, min(h - th - 46.0, cy_cand))
                if not any(not (cand_x + tw < bx1 or cand_x > bx2 or cand_y + th < by1 or cand_y > by2) for bx1, by1, bx2, by2 in placed_boxes):
                    lx, ly = cand_x, cand_y
                    placed = True
                    break
            if not placed:
                lx = max(10.0, min(w - tw - 10.0, cs[0] + 12.0))
                ly = max(44.0, min(h - th - 46.0, cs[1] - th - 8.0))
                for _ in range(16):
                    hit = next((b for b in placed_boxes if not (lx + tw + 4 < b[0] or lx - 4 > b[2] or ly + th + 4 < b[1] or ly - 4 > b[3])), None)
                    if not hit:
                        break
                    if hit[3] + 6.0 + th <= h - 46.0:
                        ly = hit[3] + 6.0
                    elif hit[1] - 6.0 - th >= 44.0:
                        ly = hit[1] - 6.0 - th
                    else:
                        lx = max(10.0, min(w - tw - 10.0, lx - tw - 14.0 if lx > w / 2 else lx + tw + 14.0))
                        break
            placed_boxes.append((lx, ly, lx + tw, ly + th))
            if math.hypot((lx + tw / 2.0) - cs[0], (ly + th / 2.0) - cs[1]) > 42.0:
                draw.line([cs, (lx + (0.0 if lx >= cs[0] else tw), ly + th / 2.0)], fill=(56, 189, 248, 120), width=1)

            draw.rounded_rectangle([lx, ly, lx + tw, ly + th], radius=5, fill=badge_bg, outline=badge_border, width=1)
            draw.text((lx + 7, ly + 5), label, fill=white, font=font)

    # Top-left title chip & bottom-left legend bar
    header_txt = f"Camera & Motion Flow Diagram · {len(proj_shots)} shots · Top-down orthographic"
    hb = draw.textbbox((0, 0), header_txt, font=font)
    draw.rounded_rectangle([12, 12, (hb[2] - hb[0]) + 30, (hb[3] - hb[1]) + 24], radius=6, fill=(10, 15, 28, 220), outline=(71, 85, 105, 200), width=1)
    draw.text((21, 18), header_txt, fill=white, font=font)

    legend_y = h - 34
    draw.rounded_rectangle([12, legend_y, 520, h - 10], radius=6, fill=(10, 15, 28, 220), outline=(71, 85, 105, 200), width=1)
    draw.ellipse([22, legend_y + 7, 32, legend_y + 17], fill=cyan, outline=white)
    draw.text((38, legend_y + 6), "Cam start", fill=white, font=font)
    draw.line([(114, legend_y + 12), (138, legend_y + 12)], fill=amber, width=3)
    draw.text((144, legend_y + 6), "Cam move", fill=white, font=font)
    draw.ellipse([222, legend_y + 8, 230, legend_y + 16], fill=target_col)
    draw.text((236, legend_y + 6), "Aim target", fill=white, font=font)
    draw.line([(322, legend_y + 12), (344, legend_y + 12)], fill=cut_col, width=2)
    draw.text((350, legend_y + 6), "Shot cut transition", fill=white, font=font)

    combined = Image.alpha_composite(canvas, overlay).convert("RGB")
    combined.save(out_png, format="PNG", optimize=True)


def format_camera_map_context(meta_or_spec: dict[str, Any] | None) -> str:
    if not isinstance(meta_or_spec, dict):
        return ""
    spec = meta_or_spec.get("spec") if isinstance(meta_or_spec.get("spec"), dict) else meta_or_spec
    shots = spec.get("shots") or []
    if not shots:
        return ""
    lines = []
    for idx, shot in enumerate(shots):
        move = str(shot.get("camera_move") or "static").replace("_", " ")
        lens = int(round(float(shot.get("lens_mm") or 35)))
        target = str(shot.get("target_object") or "").strip()
        target_part = f" targeting {target}" if target else ""
        motion = str(shot.get("subject_motion") or "").strip()
        motion_part = f" · {motion}" if motion else ""
        lines.append(
            f"Shot {idx + 1} ({shot.get('start_s', 0):.2f}s-{shot.get('end_s', 0):.2f}s, {shot.get('caption', '')}): "
            f"{move}, {lens}mm lens{target_part}{motion_part}"
        )
    return "\n".join(lines)


def _next_version_name(bdir: Path) -> str:
    existing = []
    if bdir.is_dir():
        for child in bdir.iterdir():
            if child.is_dir() and _VERSION_RE.fullmatch(child.name):
                existing.append(int(child.name[1:]))
    nxt = (max(existing) + 1) if existing else 1
    return f"v{nxt:03d}"


def _read_version_meta(vdir: Path) -> dict[str, Any] | None:
    meta_path = vdir / "meta.json"
    if not meta_path.is_file():
        return None
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    data["has_video"] = (vdir / "previz.mp4").is_file()
    data["has_diagram"] = (vdir / "flow-diagram.png").is_file()
    data["has_blend"] = (vdir / "scene.blend").is_file()
    return data


def list_previz_versions(planning_dir: Path, board_id: int) -> list[dict[str, Any]]:
    bdir = _board_dir(planning_dir, board_id)
    if not bdir.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for child in sorted(bdir.iterdir(), key=lambda p: p.name):
        if child.is_dir() and _VERSION_RE.fullmatch(child.name):
            meta = _read_version_meta(child)
            if meta:
                out.append(meta)
    return out


def latest_previz(planning_dir: Path, board_id: int) -> dict[str, Any] | None:
    versions = list_previz_versions(planning_dir, board_id)
    for item in reversed(versions):
        if item.get("has_video"):
            return item
    return versions[-1] if versions else None


def get_previz_media(planning_dir: Path, board_id: int, version: str, kind: str) -> tuple[Path, str]:
    vdir = _version_dir(planning_dir, board_id, version)
    mapping = {
        "video": (vdir / "previz.mp4", "video/mp4"),
        "diagram": (vdir / "flow-diagram.png", "image/png"),
        "blend": (vdir / "scene.blend", "application/octet-stream"),
    }
    if kind not in mapping:
        raise LookupError("Unknown previz media type.")
    target, mime = mapping[kind]
    if not target.is_file():
        raise LookupError(f"Previz {kind} file is unavailable for {version}.")
    return target, mime


def render_blender_previz(
    planning_dir: Path,
    *,
    board_id: int,
    shots: list[dict[str, Any]],
    duration_s: float,
    blend_path: Path | None,
    audio: Path | None,
    audio_layers: list[dict[str, Any]] | None = None,
    engine: str = "workbench",
    hud: bool = True,
    feedback: str = "",
    parent_version: str | None = None,
    spec_overrides: list[dict[str, Any]] | None = None,
    use_ai: bool = True,
    board_context: str = "",
) -> dict[str, Any]:
    if engine not in RENDER_ENGINES:
        raise ValueError("Choose either workbench or eevee render engine.")
    if not shots:
        raise ValueError("Add shots to the storyboard before rendering Blender previz.")
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise ValueError("FFmpeg and ffprobe are required to assemble previz MP4.")

    pdir = Path(planning_dir)
    scope = (pdir, int(board_id))
    with _guard:
        if scope in _running:
            raise ValueError("Blender previz is already rendering for this storyboard.")
        _running.add(scope)

    try:
        manifest = inspect_blend_scene(pdir, board_id, blend_path)
        parent_spec = None
        clean_parent = None
        parent_diagram = None
        if parent_version:
            clean_parent = _validate_version(parent_version)
            pdir_ver = _version_dir(pdir, board_id, clean_parent)
            p_spec_path = pdir_ver / "spec.json"
            p_diag_path = pdir_ver / "flow-diagram.png"
            if p_diag_path.is_file():
                parent_diagram = p_diag_path
            if p_spec_path.is_file():
                try:
                    parent_spec = json.loads(p_spec_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    parent_spec = None

        spec, planner_mode, planner_note = plan_previz_spec_with_ai(
            shots,
            manifest,
            duration_s,
            engine,
            hud,
            pdir,
            use_ai=use_ai,
            feedback=feedback,
            parent_spec=parent_spec,
            spec_overrides=spec_overrides,
            board_context=board_context,
            parent_diagram=parent_diagram,
        )

        bdir = _board_dir(pdir, board_id)
        bdir.mkdir(parents=True, exist_ok=True)
        version = _next_version_name(bdir)
        vdir = bdir / version
        vdir.mkdir(parents=True, exist_ok=True)

        spec_path = vdir / "spec.json"
        spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")

        runner_args = ["--mode", "render", "--spec", str(spec_path), "--out-dir", str(vdir)]
        if spec["scene_mode"] == "blend" and blend_path and Path(blend_path).is_file():
            runner_args += ["--blend", str(blend_path)]
        _run_blender(runner_args, timeout=300, use_factory=(spec["scene_mode"] != "blend"))

        proj_path = vdir / "diagram-projection.json"
        if spec.get("preserve_blend_camera"):
            _sync_poses_from_projection(spec, proj_path, spec_path)

        diagram_out = vdir / "flow-diagram.png"
        _annotate_flow_diagram(vdir / "flow-diagram-raw.png", proj_path, spec, diagram_out)

        valid_layers = [l for l in (audio_layers or []) if l.get("path") and Path(l["path"]).is_file()]
        previz_mp4 = vdir / "previz.mp4"
        _assemble(vdir / "raw.mp4", previz_mp4, duration_s, audio, None, None, audio_layers=valid_layers)

        if spec["scene_mode"] == "blend":
            scene_entities = [str(o.get("name") or "") for o in (manifest.get("objects") or [])[:16] if o.get("name")]
        else:
            scene_entities = [str(e.get("name") or "") for e in ((spec.get("scene_blueprint") or {}).get("entities") or []) if e.get("name")]

        _, blender_ver = find_blender()
        meta = {
            "version": version,
            "parent_version": clean_parent,
            "board_id": int(board_id),
            "created_at": datetime.now(timezone.utc).isoformat(),
            "engine": spec["engine"],
            "hud": spec["hud"],
            "scene_mode": spec["scene_mode"],
            "blend_name": manifest.get("blend_name"),
            "object_count": len(scene_entities) if spec["scene_mode"] != "blend" else manifest.get("object_count", 0),
            "scene_entities": scene_entities,
            "duration_s": round(float(duration_s), 3),
            "has_audio": bool(audio or valid_layers),
            "audio_layer_count": len(valid_layers),
            "feedback": feedback.strip(),
            "planner_mode": planner_mode,
            "planner_note": planner_note,
            "blender_version": blender_ver,
            "spec": spec,
            "camera_map_context": format_camera_map_context(spec),
            "has_video": True,
            "has_diagram": diagram_out.is_file(),
            "has_blend": (vdir / "scene.blend").is_file(),
        }
        (vdir / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        return meta
    finally:
        with _guard:
            _running.remove(scope)


def rerender_from_blend(
    planning_dir: Path,
    *,
    board_id: int,
    version: str,
    audio: Path | None,
    audio_layers: list[dict[str, Any]] | None = None,
    engine: str | None = None,
    hud: bool | None = None,
) -> dict[str, Any]:
    clean_ver = _validate_version(version)
    pdir = Path(planning_dir)
    src_dir = _version_dir(pdir, board_id, clean_ver)
    src_blend = src_dir / "scene.blend"
    src_spec_path = src_dir / "spec.json"
    if not src_blend.is_file() or not src_spec_path.is_file():
        raise LookupError(f"Saved Blender scene for {clean_ver} was not found.")

    scope = (pdir, int(board_id))
    with _guard:
        if scope in _running:
            raise ValueError("Blender previz is already rendering for this storyboard.")
        _running.add(scope)

    try:
        spec = json.loads(src_spec_path.read_text(encoding="utf-8"))
        if engine in RENDER_ENGINES:
            spec["engine"] = engine
        if hud is not None:
            spec["hud"] = bool(hud)

        bdir = _board_dir(pdir, board_id)
        new_version = _next_version_name(bdir)
        out_dir = bdir / new_version
        out_dir.mkdir(parents=True, exist_ok=True)
        new_spec_path = out_dir / "spec.json"
        new_spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")

        _run_blender(
            ["--mode", "rerender", "--blend", str(src_blend), "--spec", str(new_spec_path), "--out-dir", str(out_dir)],
            timeout=300,
            use_factory=False,
        )

        # Update spec shot poses if edited inside Blender
        proj_path = out_dir / "diagram-projection.json"
        _sync_poses_from_projection(spec, proj_path, new_spec_path)

        diagram_out = out_dir / "flow-diagram.png"
        _annotate_flow_diagram(out_dir / "flow-diagram-raw.png", proj_path, spec, diagram_out)

        duration_s = float(spec.get("duration_s") or 5.0)
        valid_layers = [l for l in (audio_layers or []) if l.get("path") and Path(l["path"]).is_file()]
        _assemble(out_dir / "raw.mp4", out_dir / "previz.mp4", duration_s, audio, None, None, audio_layers=valid_layers)

        src_meta = _read_version_meta(src_dir) or {}
        _, blender_ver = find_blender()
        meta = {
            "version": new_version,
            "parent_version": clean_ver,
            "board_id": int(board_id),
            "created_at": datetime.now(timezone.utc).isoformat(),
            "engine": spec["engine"],
            "hud": spec["hud"],
            "scene_mode": spec.get("scene_mode", src_meta.get("scene_mode", "generated_3d")),
            "blend_name": src_meta.get("blend_name"),
            "object_count": src_meta.get("object_count", 0),
            "scene_entities": src_meta.get("scene_entities") or [],
            "duration_s": round(duration_s, 3),
            "has_audio": bool(audio or valid_layers),
            "audio_layer_count": len(valid_layers),
            "feedback": f"Re-rendered from edited {clean_ver} .blend",
            "planner_mode": "blend_edit",
            "planner_note": f"Re-rendered directly from edited {clean_ver}/scene.blend.",
            "blender_version": blender_ver,
            "spec": spec,
            "camera_map_context": format_camera_map_context(spec),
            "has_video": True,
            "has_diagram": diagram_out.is_file(),
            "has_blend": (out_dir / "scene.blend").is_file(),
        }
        (out_dir / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        return meta
    finally:
        with _guard:
            _running.remove(scope)


def open_in_blender(planning_dir: Path, *, board_id: int, version: str) -> dict[str, Any]:
    clean_ver = _validate_version(version)
    blend_file = _version_dir(Path(planning_dir), board_id, clean_ver) / "scene.blend"
    if not blend_file.is_file():
        raise LookupError(f"Saved scene.blend for {clean_ver} was not found.")
    blender_bin, _ = find_blender()
    if not blender_bin:
        raise ValueError("Blender is not installed on this machine.")
    if sys.platform == "darwin":
        subprocess.Popen(["open", "-a", "Blender", str(blend_file)])
    else:
        subprocess.Popen([blender_bin, str(blend_file)])
    return {"ok": True, "version": clean_ver, "blend_file": str(blend_file)}


def export_previz_keyframes(
    planning_dir: Path,
    *,
    board_id: int,
    version: str,
    overwrite: bool = False,
) -> dict[str, Any]:
    clean_ver = _validate_version(version)
    pdir = Path(planning_dir)
    vdir = _version_dir(pdir, board_id, clean_ver)
    blend_file = vdir / "scene.blend"
    spec_path = vdir / "spec.json"
    if not blend_file.is_file() or not spec_path.is_file():
        raise LookupError(f"Previz {clean_ver} scene was not found.")

    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    kf_dir = vdir / "keyframes"
    kf_dir.mkdir(parents=True, exist_ok=True)
    _run_blender(
        ["--mode", "keyframes", "--blend", str(blend_file), "--spec", str(spec_path), "--out-dir", str(kf_dir)],
        timeout=180,
        use_factory=False,
    )

    exported: list[str] = []
    skipped: list[str] = []
    now_iso = datetime.now(timezone.utc).isoformat()
    for shot in spec.get("shots") or []:
        raw_key = str(shot.get("safe_shot_key") or shot.get("shot_key") or "").strip()
        if not raw_key:
            continue
        key = _safe_screen_key(raw_key)
        rendered_png = kf_dir / f"{key}.png"
        if not rendered_png.is_file():
            continue
        dest_png = pdir / f"{key}.png"
        if dest_png.is_file() and not overwrite:
            skipped.append(key)
            continue
        shutil.copy2(rendered_png, dest_png)
        _write_thumb(dest_png, pdir / f"{key}.thumb.jpg")
        meta_path = pdir / f"{key}.json"
        meta: dict[str, Any] = {}
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                meta = {}
        meta.update({
            "screen_id": key,
            "captured_at": now_iso,
            "start_s": shot.get("start_s"),
            "end_s": shot.get("end_s"),
            "source": "blender_previz",
            "previz_version": clean_ver,
            "camera_move": shot.get("camera_move"),
            "lens_mm": shot.get("lens_mm"),
        })
        meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        exported.append(key)

    return {"ok": True, "version": clean_ver, "exported": exported, "skipped": skipped, "total": len(exported) + len(skipped)}
