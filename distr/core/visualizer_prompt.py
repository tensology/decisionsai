"""Prompt-to-JSON configuration helper for procedural visualizer skins (e.g. Mist).

Tries the user's configured DecisionsAI LLM first to translate a natural-language
visual description into a validated VisualizationConfig JSON patch, with a fast
deterministic local rule parser fallback when offline or unconfigured.
"""

from __future__ import annotations

import json
import logging
import re
import urllib.request
from dataclasses import asdict
from typing import Any, Mapping
from urllib.error import URLError

from distr.core.skin_config import (
    VISUALIZER_BG_MODES,
    VISUALIZER_MODES,
    VISUALIZER_SHAPES,
    VISUALIZER_TTS_STYLES,
    VisualizationConfig,
)

logger = logging.getLogger(__name__)

_HEX_RE = re.compile(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b")

_SYSTEM_PROMPT = (
    "You configure a real-time Winamp-inspired procedural audio visualizer skin called Mist. "
    "Given the current JSON config and the user's prompt, return ONLY a valid JSON object "
    "containing the keys to change (no markdown fences, no commentary). "
    "Allowed keys and values:\n"
    f"- mode: one of {list(VISUALIZER_MODES)}\n"
    f"- shape: one of {list(VISUALIZER_SHAPES)}\n"
    "- aspect_ratio: float 0.4..2.5 (e.g. 1.45 for wide oval)\n"
    "- corner_radius: float 0.0..0.5\n"
    f"- background_mode: one of {list(VISUALIZER_BG_MODES)}\n"
    "- background_color: hex string like '#070913'\n"
    "- background_opacity: float 0.0..1.0\n"
    "- border_thickness: float 0.0..12.0 (0 = no border)\n"
    "- edge_feather: float 0.0..1.0\n"
    "- idle_palette: list of 2-6 hex strings\n"
    "- tts_palette: list of 2-6 hex strings\n"
    "- color_theme: theme key like 'mist', 'aurora', 'cyberpunk', 'ocean', 'fire', 'violet', 'emerald', 'acid', 'sunset', 'monochrome', 'custom'\n"
    "- psychedelic_mode: bool\n"
    "- hue_offset: float 0.0..360.0 (base hue rotation in degrees)\n"
    "- hue_shift_speed: float 0.0..5.0\n"
    "- color_saturation: float 0.0..2.5\n"
    f"- tts_style: one of {list(VISUALIZER_TTS_STYLES)}\n"
    "- tts_reactivity: float 0.0..3.0\n"
    "- bass_weight, mid_weight, treble_weight: float 0.0..2.5\n"
    "- smoke_density: float 0.1..2.5\n"
    "- turbulence: float 0.0..3.0\n"
    "- speed: float 0.05..4.0\n"
    "- trail_decay: float 0.3..0.99\n"
    "- glow_intensity: float 0.0..2.5\n"
    "- rotation_speed: float -3.0..3.0\n"
    "- scale: float 0.3..2.5\n"
)

_PALETTE_PRESETS: dict[str, tuple[list[str], list[str]]] = {
    "purple": (["#7c3aed", "#a78bfa", "#4c1d95", "#c4b5fd"], ["#ff00cc", "#a855f7", "#00f5ff", "#f472b6"]),
    "violet": (["#7c3aed", "#a78bfa", "#4c1d95", "#c4b5fd"], ["#ff00cc", "#a855f7", "#00f5ff", "#f472b6"]),
    "fire": (["#fb923c", "#ef4444", "#7c2d12", "#fde047"], ["#ff3d00", "#ffea00", "#ff0080", "#ff9100"]),
    "lava": (["#fb923c", "#ef4444", "#7c2d12", "#fde047"], ["#ff3d00", "#ffea00", "#ff0080", "#ff9100"]),
    "ocean": (["#38bdf8", "#0ea5e9", "#1e3a8a", "#bae6fd"], ["#00f5ff", "#00ff88", "#3b82f6", "#a855f7"]),
    "blue": (["#38bdf8", "#60a5fa", "#1e3a8a", "#cbd5e1"], ["#00f5ff", "#38bdf8", "#818cf8", "#22d3ee"]),
    "emerald": (["#34d399", "#10b981", "#064e3b", "#a7f3d0"], ["#00ff88", "#00f5ff", "#a3e635", "#fde047"]),
    "green": (["#34d399", "#10b981", "#064e3b", "#a7f3d0"], ["#00ff88", "#00f5ff", "#a3e635", "#fde047"]),
    "acid": (["#a3e635", "#22d3ee", "#c026d3", "#fde047"], ["#39ff14", "#ff00cc", "#00f5ff", "#ffe600", "#ff4d00"]),
    "rainbow": (["#94a3b8", "#cbd5e1", "#64748b", "#e2e8f0"], ["#ff0055", "#ff9900", "#ffee00", "#00ff88", "#00ccff", "#aa00ff"]),
    "cyberpunk": (["#64748b", "#94a3b8", "#334155", "#c084fc"], ["#ff00cc", "#00f5ff", "#f97316", "#a855f7"]),
    "gold": (["#fbbf24", "#f59e0b", "#78350f", "#fef08a"], ["#ffe600", "#ff9100", "#ff00cc", "#fffbeb"]),
    "crimson": (["#f87171", "#dc2626", "#450a0a", "#fca5a5"], ["#ff0055", "#ff6b00", "#ff00cc", "#ffe600"]),
}


def default_visualization_dict() -> dict[str, Any]:
    raw = asdict(VisualizationConfig())
    raw["idle_palette"] = list(raw["idle_palette"])
    raw["tts_palette"] = list(raw["tts_palette"])
    return raw


def _clamp(val: Any, lo: float, hi: float, fallback: float) -> float:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return fallback
    return round(max(lo, min(hi, num)), 3)


def _clean_palette(raw: Any, fallback: list[str]) -> list[str]:
    if not isinstance(raw, (list, tuple)):
        return list(fallback)
    cleaned = [str(c).strip() for c in raw if isinstance(c, str) and _HEX_RE.fullmatch(c.strip())]
    return cleaned[:6] if cleaned else list(fallback)


def sanitize_visualization_dict(base: Mapping[str, Any] | None, patch: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Merge *patch* onto *base* (and defaults) and clamp every field to valid bounds."""
    defaults = default_visualization_dict()
    merged = dict(defaults)
    if isinstance(base, Mapping):
        merged.update(base)
    if isinstance(patch, Mapping):
        merged.update(patch)

    mode = str(merged.get("mode", defaults["mode"])).strip().lower()
    if mode not in VISUALIZER_MODES:
        mode = defaults["mode"]

    shape = str(merged.get("shape", defaults["shape"])).strip().lower()
    if shape not in VISUALIZER_SHAPES:
        shape = defaults["shape"]

    bg_mode = str(merged.get("background_mode", defaults["background_mode"])).strip().lower()
    if bg_mode not in VISUALIZER_BG_MODES:
        bg_mode = defaults["background_mode"]

    bg_color = str(merged.get("background_color", defaults["background_color"])).strip()
    if not _HEX_RE.fullmatch(bg_color):
        bg_color = defaults["background_color"]

    tts_style = str(merged.get("tts_style", defaults["tts_style"])).strip().lower()
    if tts_style not in VISUALIZER_TTS_STYLES:
        tts_style = defaults["tts_style"]

    return {
        "mode": mode,
        "shape": shape,
        "aspect_ratio": _clamp(merged.get("aspect_ratio"), 0.4, 2.5, defaults["aspect_ratio"]),
        "corner_radius": _clamp(merged.get("corner_radius"), 0.0, 0.5, defaults["corner_radius"]),
        "background_mode": bg_mode,
        "background_color": bg_color,
        "background_opacity": _clamp(merged.get("background_opacity"), 0.0, 1.0, defaults["background_opacity"]),
        "border_thickness": _clamp(merged.get("border_thickness"), 0.0, 12.0, defaults["border_thickness"]),
        "edge_feather": _clamp(merged.get("edge_feather"), 0.0, 1.0, defaults["edge_feather"]),
        "idle_palette": _clean_palette(merged.get("idle_palette"), defaults["idle_palette"]),
        "tts_palette": _clean_palette(merged.get("tts_palette"), defaults["tts_palette"]),
        "color_theme": str(merged.get("color_theme", defaults["color_theme"]) or defaults["color_theme"]).strip().lower(),
        "psychedelic_mode": bool(merged.get("psychedelic_mode", defaults["psychedelic_mode"])),
        "hue_offset": _clamp(merged.get("hue_offset"), 0.0, 360.0, defaults["hue_offset"]),
        "hue_shift_speed": _clamp(merged.get("hue_shift_speed"), 0.0, 5.0, defaults["hue_shift_speed"]),
        "color_saturation": _clamp(merged.get("color_saturation"), 0.0, 2.5, defaults["color_saturation"]),
        "tts_style": tts_style,
        "tts_reactivity": _clamp(merged.get("tts_reactivity"), 0.0, 3.0, defaults["tts_reactivity"]),
        "bass_weight": _clamp(merged.get("bass_weight"), 0.0, 2.5, defaults["bass_weight"]),
        "mid_weight": _clamp(merged.get("mid_weight"), 0.0, 2.5, defaults["mid_weight"]),
        "treble_weight": _clamp(merged.get("treble_weight"), 0.0, 2.5, defaults["treble_weight"]),
        "smoke_density": _clamp(merged.get("smoke_density"), 0.1, 2.5, defaults["smoke_density"]),
        "turbulence": _clamp(merged.get("turbulence"), 0.0, 3.0, defaults["turbulence"]),
        "speed": _clamp(merged.get("speed"), 0.05, 4.0, defaults["speed"]),
        "trail_decay": _clamp(merged.get("trail_decay"), 0.3, 0.99, defaults["trail_decay"]),
        "glow_intensity": _clamp(merged.get("glow_intensity"), 0.0, 2.5, defaults["glow_intensity"]),
        "rotation_speed": _clamp(merged.get("rotation_speed"), -3.0, 3.0, defaults["rotation_speed"]),
        "scale": _clamp(merged.get("scale"), 0.3, 2.5, defaults["scale"]),
    }


def _extract_json_object(raw: str) -> dict[str, Any] | None:
    text = (raw or "").strip()
    if not text:
        return None
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        parsed = json.loads(text[start : end + 1])
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


def _call_configured_llm(prompt: str, current: dict[str, Any], settings: Mapping[str, Any]) -> dict[str, Any] | None:
    """Attempt a quick structured JSON patch call against the user's configured LLM."""
    user_msg = (
        f"Current visualization JSON:\n{json.dumps(current, indent=2)}\n\n"
        f"User request: {prompt}\n\n"
        "Return ONLY the JSON patch object."
    )

    provider = str(settings.get("llm_provider") or "").strip().lower()
    model = str(settings.get("llm_model") or "").strip()

    # 1. OpenAI / OpenRouter / OpenAI-compatible
    if provider in ("openai", "openrouter"):
        api_key = str(
            settings.get("openrouter_api_key" if provider == "openrouter" else "openai_api_key") or ""
        ).strip()
        if api_key and model:
            url = (
                "https://openrouter.ai/api/v1/chat/completions"
                if provider == "openrouter"
                else "https://api.openai.com/v1/chat/completions"
            )
            payload = {
                "model": model,
                "temperature": 0.2,
                "max_tokens": 500,
                "messages": [
                    {"role": "system", "content": _SYSTEM_PROMPT},
                    {"role": "user", "content": user_msg},
                ],
            }
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {api_key}",
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=8.0) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                content = (((body.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
                return _extract_json_object(content)
            except (TimeoutError, URLError, OSError, json.JSONDecodeError, KeyError, IndexError) as exc:
                logger.debug("Mist prompt LLM (%s) unavailable: %s", provider, exc)

    # 2. Local Ollama (either selected or running locally)
    ollama_model = model if provider == "ollama" and model else str(settings.get("ollama_model") or "").strip()
    if ollama_model:
        base_url = str(settings.get("ollama_base_url") or "http://127.0.0.1:11434").rstrip("/")
        payload = {
            "model": ollama_model,
            "stream": False,
            "format": "json",
            "options": {"temperature": 0.2, "num_predict": 420},
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": user_msg},
            ],
        }
        req = urllib.request.Request(
            f"{base_url}/api/chat",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=6.0) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            content = ((body.get("message") or {}).get("content") or "")
            return _extract_json_object(content)
        except (TimeoutError, URLError, OSError, json.JSONDecodeError) as exc:
            logger.debug("Mist prompt Ollama unavailable: %s", exc)

    return None


def _apply_local_prompt_rules(prompt: str, current: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Deterministic keyword/value parser so prompting Mist always works even offline."""
    low = (prompt or "").strip().lower()
    patch: dict[str, Any] = {}
    notes: list[str] = []

    if "reset" in low or "default" in low:
        return default_visualization_dict(), ["reset to default Mist settings"]

    # Shapes
    shape_map = [
        ("rounded square", "rounded_square"),
        ("rounded", "rounded_square"),
        ("triangle", "triangle"),
        ("diamond", "diamond"),
        ("hexagon", "hexagon"),
        ("hex", "hexagon"),
        ("oval", "oval"),
        ("ellipse", "oval"),
        ("circle", "circle"),
        ("round", "circle"),
        ("square", "square"),
        ("cloud", "cloud"),
        ("teardrop", "teardrop"),
        ("raindrop", "teardrop"),
        ("drop", "teardrop"),
        ("freeform", "freeform"),
    ]
    for kw, shape in shape_map:
        if re.search(rf"\b{re.escape(kw)}\b", low):
            patch["shape"] = shape
            if shape == "oval":
                patch["aspect_ratio"] = 1.45
            elif shape in ("circle", "square", "rounded_square"):
                patch["aspect_ratio"] = 1.0
            notes.append(f"shape={shape}")
            break

    # Background mode
    if "transparent" in low or "no background" in low or "clear background" in low:
        patch["background_mode"] = "transparent"
        notes.append("background=transparent")
    elif any(k in low for k in ("fixed background", "solid background", "opaque", "black background", "dark background")):
        patch["background_mode"] = "fixed"
        patch["background_opacity"] = 0.92
        if "black" in low:
            patch["background_color"] = "#000000"
        notes.append("background=fixed")

    # Modes
    mode_map = [
        ("milkdrop", "milkdrop"),
        ("winamp", "milkdrop"),
        ("plasma", "plasma"),
        ("aurora", "aurora"),
        ("northern lights", "aurora"),
        ("vortex", "vortex"),
        ("spiral", "vortex"),
        ("tunnel", "vortex"),
        ("spectrum", "spectrum_ring"),
        ("ring", "spectrum_ring"),
        ("rain", "rain"),
        ("storm", "storm"),
        ("lightning", "storm"),
        ("thunder", "storm"),
        ("snow", "snow"),
        ("blizzard", "snow"),
        ("ember", "fire"),
        ("fire", "fire"),
        ("flame", "fire"),
        ("ocean", "ocean"),
        ("wave", "ocean"),
        ("water", "ocean"),
        ("nebula", "nebula"),
        ("cosmos", "nebula"),
        ("galaxy", "nebula"),
        ("mist", "mist"),
        ("smoke", "mist"),
        ("fog", "mist"),
    ]
    for kw, mode in mode_map:
        if re.search(rf"\b{re.escape(kw)}\b", low):
            patch["mode"] = mode
            notes.append(f"mode={mode}")
            break

    # TTS style
    for kw, style in (
        ("ripple", "ripple"),
        ("tendril", "tendrils"),
        ("warp", "warp"),
        ("ring", "spectrum_ring"),
        ("bloom", "bloom"),
    ):
        if kw in low:
            patch["tts_style"] = style
            notes.append(f"tts_style={style}")
            break

    # Explicit hex colors
    hexes = _HEX_RE.findall(prompt or "")
    if hexes:
        if "background" in low and len(hexes) == 1:
            patch["background_mode"] = "fixed"
            patch["background_color"] = hexes[0]
            notes.append(f"background_color={hexes[0]}")
        else:
            patch["tts_palette"] = hexes[:6]
            notes.append(f"tts_palette={hexes[:6]}")
    else:
        for kw, (idle_pal, tts_pal) in _PALETTE_PRESETS.items():
            if re.search(rf"\b{re.escape(kw)}\b", low):
                if "idle" in low or "smoke" in low or "mist" in low:
                    patch["idle_palette"] = idle_pal
                patch["tts_palette"] = tts_pal
                notes.append(f"palette={kw}")
                break

    # Psychedelic / intensity
    if any(k in low for k in ("psychedelic", "trippy", "crazy", "wild", "neon", "rainbow")):
        patch["psychedelic_mode"] = True
        patch["hue_shift_speed"] = 2.8
        patch["color_saturation"] = 1.75
        patch["tts_reactivity"] = 2.2
        patch["glow_intensity"] = 1.65
        notes.append("boosted psychedelic intensity")
    elif any(k in low for k in ("calm", "subtle", "chill", "gentle", "minimal")):
        patch["hue_shift_speed"] = 0.6
        patch["turbulence"] = 0.65
        patch["speed"] = 0.55
        patch["tts_reactivity"] = 1.0
        notes.append("calmer motion")
    elif "monochrome" in low or "grayscale" in low or "greyscale" in low:
        patch["psychedelic_mode"] = False
        patch["color_saturation"] = 0.1
        notes.append("monochrome")

    # Speed / turbulence / density
    if any(k in low for k in ("fast", "faster", "hyper", "energetic")):
        patch["speed"] = min(3.5, float(current.get("speed", 0.9)) * 1.55)
        notes.append("faster")
    elif any(k in low for k in ("slow", "slower", "dreamy")):
        patch["speed"] = max(0.2, float(current.get("speed", 0.9)) * 0.6)
        notes.append("slower")

    if any(k in low for k in ("thick", "dense", "heavy")):
        patch["smoke_density"] = 1.65
        notes.append("denser smoke")
    elif any(k in low for k in ("wispy", "light", "thin")):
        patch["smoke_density"] = 0.65
        notes.append("lighter smoke")

    if any(k in low for k in ("chaotic", "turbulent", "swirl")):
        patch["turbulence"] = 2.1
        patch["rotation_speed"] = 0.9
        notes.append("higher turbulence")

    if "no border" in low or "borderless" in low:
        patch["border_thickness"] = 0.0
        notes.append("border_thickness=0")
    elif "thick border" in low:
        patch["border_thickness"] = 4.0
        notes.append("border_thickness=4")
    elif "border" in low:
        patch["border_thickness"] = 2.0
        notes.append("border_thickness=2")

    return patch, notes


def apply_visualizer_prompt(
    prompt: str,
    current_visualization: Mapping[str, Any] | None = None,
    settings: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], str, str]:
    """Return ``(updated_visualization_dict, summary, source)`` for a user prompt."""
    base = sanitize_visualization_dict(current_visualization)
    cleaned_prompt = (prompt or "").strip()
    if not cleaned_prompt:
        return base, "Enter a description to update Mist.", "local"

    llm_patch = None
    if settings:
        llm_patch = _call_configured_llm(cleaned_prompt, base, settings)

    if llm_patch:
        updated = sanitize_visualization_dict(base, llm_patch)
        changed = [k for k in updated if updated[k] != base.get(k)]
        summary = (
            f"Updated {', '.join(changed[:5])}{'...' if len(changed) > 5 else ''}."
            if changed
            else "Config applied."
        )
        return updated, summary, "llm"

    local_patch, notes = _apply_local_prompt_rules(cleaned_prompt, base)
    updated = sanitize_visualization_dict(base, local_patch)
    summary = (
        f"Applied {', '.join(notes)}."
        if notes
        else "No matching preset keywords found; try naming a shape, mode, background, or color."
    )
    return updated, summary, "local"
