"""SkinConfig data model, parser, serializer, and validator.

Defines the dataclasses for skin.json configuration files and provides
functions to parse JSON into SkinConfig, serialize SkinConfig to JSON,
and validate SkinConfig objects.

Requirements: 1.1-1.14, 2.1-2.4
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Dict, List, Literal, Optional, Tuple

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

EVENT_HOOKS: List[str] = [
    "idle",
    "hands_free_listening",
    "ptt_active",
    "dictation",
    "ticket_dictation",
    "recording_action",
    "file_drop_success",
    "tts_response",
    "talking",
    "running_action",
    "running_step_runner",
    "snippet_copied",
    "thinking",
    "needs_attention",
]

GLOW_STYLES: List[str] = ["breathing", "pulse", "fade", "flash"]

PLAYBACK_MODES: List[str] = ["loop", "pingpong"]
VISEME_NAMES: Tuple[str, ...] = ("closed", "small", "ah", "oh", "ee", "fv")
VISUALIZER_MODES: Tuple[str, ...] = (
    "mist",
    "rain",
    "storm",
    "snow",
    "fire",
    "ocean",
    "aurora",
    "nebula",
    "milkdrop",
    "plasma",
    "vortex",
    "spectrum_ring",
)
VISUALIZER_SHAPES: Tuple[str, ...] = (
    "freeform",
    "cloud",
    "teardrop",
    "circle",
    "oval",
    "square",
    "rounded_square",
    "triangle",
    "diamond",
    "hexagon",
)
VISUALIZER_BG_MODES: Tuple[str, ...] = ("transparent", "fixed")
VISUALIZER_TTS_STYLES: Tuple[str, ...] = ("bloom", "ripple", "tendrils", "warp", "spectrum_ring")
MIN_SKIN_SIZE_SCALE = 4
MAX_SKIN_SIZE_SCALE = 16
DEFAULT_SKIN_SIZE_PX = 180

# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass
class EventResponse:
    """Behavioral response triggered by an Event_Hook."""

    animation: str
    show_player: bool = False
    show_chat_bubble: bool = False
    glow: bool = False
    glow_color: Tuple[int, int, int] = (0, 0, 0)
    glow_speed: int = 1000
    glow_style: str = "breathing"
    tray_icon: str = "default"
    playback: str = "loop"  # "loop" (forward restart) or "pingpong" (forward then backward)


@dataclass
class RenderingConfig:
    """Rendering metadata for a skin."""

    shape: Literal[
        "round",
        "square",
        "circle",
        "oval",
        "rounded_square",
        "triangle",
        "diamond",
        "hexagon",
        "cloud",
        "teardrop",
        "freeform",
    ]
    border: bool
    shadow: bool
    glow_on_hold: bool
    image_scale: float = 1.0
    image_offset_x: int = 0
    image_offset_y: int = 0
    chroma_key: Tuple[int, int, int] | None = None  # RGB color to make transparent, e.g. (137, 218, 239)
    chroma_threshold: int = 30  # Color distance threshold for chroma-key removal
    default_size_px: int = DEFAULT_SKIN_SIZE_PX
    unfocused_opacity_enabled: bool = False  # Whether to reduce opacity when window loses focus
    unfocused_opacity: float = 0.5  # Opacity value (0.0-1.0) when window is not focused


@dataclass
class VisualizationConfig:
    """Programmable procedural visualizer configuration for 'visualizer' skins."""

    mode: str = "mist"
    shape: str = "freeform"
    aspect_ratio: float = 1.0
    corner_radius: float = 0.18
    background_mode: str = "transparent"
    background_color: str = "#070913"
    background_opacity: float = 0.85
    border_thickness: float = 0.0
    edge_feather: float = 0.72
    idle_palette: Tuple[str, ...] = ("#94a3b8", "#cbd5e1", "#64748b", "#e2e8f0")
    tts_palette: Tuple[str, ...] = ("#ff00cc", "#00f5ff", "#a855f7", "#ffe600", "#00ff88")
    color_theme: str = "mist"
    psychedelic_mode: bool = True
    hue_offset: float = 0.0
    hue_shift_speed: float = 1.8
    color_saturation: float = 1.35
    tts_style: str = "bloom"
    tts_reactivity: float = 1.6
    bass_weight: float = 1.3
    mid_weight: float = 1.0
    treble_weight: float = 1.1
    smoke_density: float = 1.0
    turbulence: float = 1.1
    speed: float = 0.9
    trail_decay: float = 0.88
    glow_intensity: float = 1.1
    rotation_speed: float = 0.25
    scale: float = 1.0


@dataclass
class LipSyncConfig:
    """Reusable per-avatar lip-sync mouth configuration."""

    enabled: bool = False
    anchor_x: float = 0.5
    anchor_y: float = 0.28
    width: float = 0.14
    height: float = 0.10
    base_animation: Optional[str] = "idle.webm"
    hooks: Tuple[str, ...] = ("talking", "tts_response")
    sprites: Dict[str, str] = field(default_factory=dict)
    track_face: bool = True
    lip_color: Tuple[int, int, int] = (176, 108, 108)
    skin_color: Tuple[int, int, int] = (234, 206, 192)


@dataclass
class SkinConfig:
    """Complete behavioral specification for a skin."""

    type: Literal["oracle", "avatar", "visualizer", "3d"]
    name: str
    rendering: RenderingConfig
    events: Dict[str, EventResponse]
    transitions: Dict[str, str] = field(default_factory=dict)
    lip_sync: Optional[LipSyncConfig] = None
    visualization: Optional[VisualizationConfig] = None
    model_3d: Optional[str] = None


# ---------------------------------------------------------------------------
# Defaults for backward-compatible parsing of glow fields
# ---------------------------------------------------------------------------

_EVENT_RESPONSE_DEFAULTS = {
    "glow_color": [0, 0, 0],
    "glow_speed": 1000,
    "glow_style": "breathing",
    "tray_icon": "default",
    "playback": "loop",
}


# ---------------------------------------------------------------------------
# parse()
# ---------------------------------------------------------------------------


def parse(json_str: str) -> SkinConfig:
    """Parse a JSON string into a SkinConfig.

    Raises ``ValueError`` with a descriptive message on failure.
    Missing glow fields are filled with defaults for backward compatibility.
    """
    try:
        data = json.loads(json_str)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError("Skin config must be a JSON object")

    # --- top-level required fields ---
    if "type" not in data:
        raise ValueError("Missing required field: 'type'")
    if "name" not in data:
        raise ValueError("Missing required field: 'name'")
    if "rendering" not in data:
        raise ValueError("Missing required field: 'rendering'")
    if "events" not in data:
        raise ValueError("Missing required field: 'events'")

    # --- rendering ---
    rdata = data["rendering"]
    if not isinstance(rdata, dict):
        raise ValueError("'rendering' must be a JSON object")
    for rfield in ("shape", "border", "shadow", "glow_on_hold"):
        if rfield not in rdata:
            raise ValueError(f"Missing required rendering field: '{rfield}'")
    rendering = RenderingConfig(
        shape=rdata["shape"],
        border=rdata["border"],
        shadow=rdata["shadow"],
        glow_on_hold=rdata["glow_on_hold"],
        image_scale=rdata.get("image_scale", 1.0),
        image_offset_x=rdata.get("image_offset_x", 0),
        image_offset_y=rdata.get("image_offset_y", 0),
        chroma_key=tuple(rdata["chroma_key"]) if "chroma_key" in rdata and rdata["chroma_key"] else None,
        chroma_threshold=rdata.get("chroma_threshold", 30),
        unfocused_opacity_enabled=rdata.get("unfocused_opacity_enabled", False),
        unfocused_opacity=rdata.get("unfocused_opacity", 0.5),
        default_size_px=rdata.get("default_size_px", DEFAULT_SKIN_SIZE_PX),
    )

    # --- events ---
    events_data = data["events"]
    if not isinstance(events_data, dict):
        raise ValueError("'events' must be a JSON object")

    events: Dict[str, EventResponse] = {}
    for hook_name, resp_data in events_data.items():
        if not isinstance(resp_data, dict):
            raise ValueError(f"Event response for '{hook_name}' must be a JSON object")
        if "animation" not in resp_data:
            raise ValueError(f"Event '{hook_name}' missing required field: 'animation'")

        # Apply defaults for optional glow fields (backward compat)
        for key, default in _EVENT_RESPONSE_DEFAULTS.items():
            if key not in resp_data:
                resp_data[key] = default

        glow_color_raw = resp_data.get("glow_color", [0, 0, 0])
        if not isinstance(glow_color_raw, (list, tuple)) or len(glow_color_raw) != 3:
            raise ValueError(
                f"Event '{hook_name}': glow_color must be a 3-element list of ints"
            )
        glow_color = tuple(glow_color_raw)

        events[hook_name] = EventResponse(
            animation=resp_data["animation"],
            show_player=resp_data.get("show_player", False),
            show_chat_bubble=resp_data.get("show_chat_bubble", False),
            glow=resp_data.get("glow", False),
            glow_color=glow_color,
            glow_speed=resp_data.get("glow_speed", 1000),
            glow_style=resp_data.get("glow_style", "breathing"),
            tray_icon=resp_data.get("tray_icon", "default"),
            playback=resp_data.get("playback", "loop"),
        )

    # --- transitions (optional) ---
    transitions = data.get("transitions", {})
    if not isinstance(transitions, dict):
        raise ValueError("'transitions' must be a JSON object")

    # --- lip_sync (optional) ---
    lip_sync: Optional[LipSyncConfig] = None
    if "lip_sync" in data and data["lip_sync"] is not None:
        ls_data = data["lip_sync"]
        if not isinstance(ls_data, dict):
            raise ValueError("'lip_sync' must be a JSON object")
        hooks_raw = ls_data.get("hooks", ["talking", "tts_response"])
        if not isinstance(hooks_raw, (list, tuple)):
            raise ValueError("'lip_sync.hooks' must be a list of strings")
        sprites_raw = ls_data.get("sprites", {})
        if not isinstance(sprites_raw, dict):
            raise ValueError("'lip_sync.sprites' must be a JSON object")
        lip_color_raw = ls_data.get("lip_color", [176, 108, 108])
        skin_color_raw = ls_data.get("skin_color", [234, 206, 192])
        if not isinstance(lip_color_raw, (list, tuple)) or len(lip_color_raw) != 3:
            raise ValueError("'lip_sync.lip_color' must be a 3-element list of ints")
        if not isinstance(skin_color_raw, (list, tuple)) or len(skin_color_raw) != 3:
            raise ValueError("'lip_sync.skin_color' must be a 3-element list of ints")
        lip_sync = LipSyncConfig(
            enabled=bool(ls_data.get("enabled", False)),
            anchor_x=float(ls_data.get("anchor_x", 0.5)),
            anchor_y=float(ls_data.get("anchor_y", 0.28)),
            width=float(ls_data.get("width", 0.14)),
            height=float(ls_data.get("height", 0.10)),
            base_animation=ls_data.get("base_animation", "idle.webm"),
            hooks=tuple(str(h) for h in hooks_raw),
            sprites={str(k): str(v) for k, v in sprites_raw.items()},
            track_face=bool(ls_data.get("track_face", True)),
            lip_color=tuple(int(v) for v in lip_color_raw),
            skin_color=tuple(int(v) for v in skin_color_raw),
        )

    # --- visualization (optional; required for type == "visualizer") ---
    visualization: Optional[VisualizationConfig] = None
    if "visualization" in data and data["visualization"] is not None:
        vdata = data["visualization"]
        if not isinstance(vdata, dict):
            raise ValueError("'visualization' must be a JSON object")
        defaults = VisualizationConfig()
        idle_pal = vdata.get("idle_palette", list(defaults.idle_palette))
        tts_pal = vdata.get("tts_palette", list(defaults.tts_palette))
        if not isinstance(idle_pal, (list, tuple)) or not idle_pal:
            raise ValueError("'visualization.idle_palette' must be a non-empty list of hex colors")
        if not isinstance(tts_pal, (list, tuple)) or not tts_pal:
            raise ValueError("'visualization.tts_palette' must be a non-empty list of hex colors")
        try:
            visualization = VisualizationConfig(
                mode=str(vdata.get("mode", defaults.mode)),
                shape=str(vdata.get("shape", defaults.shape)),
                aspect_ratio=float(vdata.get("aspect_ratio", defaults.aspect_ratio)),
                corner_radius=float(vdata.get("corner_radius", defaults.corner_radius)),
                background_mode=str(vdata.get("background_mode", defaults.background_mode)),
                background_color=str(vdata.get("background_color", defaults.background_color)),
                background_opacity=float(vdata.get("background_opacity", defaults.background_opacity)),
                border_thickness=float(vdata.get("border_thickness", defaults.border_thickness)),
                edge_feather=float(vdata.get("edge_feather", defaults.edge_feather)),
                idle_palette=tuple(str(c) for c in idle_pal),
                tts_palette=tuple(str(c) for c in tts_pal),
                color_theme=str(vdata.get("color_theme", defaults.color_theme)),
                psychedelic_mode=bool(vdata.get("psychedelic_mode", defaults.psychedelic_mode)),
                hue_offset=float(vdata.get("hue_offset", defaults.hue_offset)),
                hue_shift_speed=float(vdata.get("hue_shift_speed", defaults.hue_shift_speed)),
                color_saturation=float(vdata.get("color_saturation", defaults.color_saturation)),
                tts_style=str(vdata.get("tts_style", defaults.tts_style)),
                tts_reactivity=float(vdata.get("tts_reactivity", defaults.tts_reactivity)),
                bass_weight=float(vdata.get("bass_weight", defaults.bass_weight)),
                mid_weight=float(vdata.get("mid_weight", defaults.mid_weight)),
                treble_weight=float(vdata.get("treble_weight", defaults.treble_weight)),
                smoke_density=float(vdata.get("smoke_density", defaults.smoke_density)),
                turbulence=float(vdata.get("turbulence", defaults.turbulence)),
                speed=float(vdata.get("speed", defaults.speed)),
                trail_decay=float(vdata.get("trail_decay", defaults.trail_decay)),
                glow_intensity=float(vdata.get("glow_intensity", defaults.glow_intensity)),
                rotation_speed=float(vdata.get("rotation_speed", defaults.rotation_speed)),
                scale=float(vdata.get("scale", defaults.scale)),
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid visualization field: {exc}") from exc
    elif data["type"] == "visualizer":
        visualization = VisualizationConfig()

    model_3d = data.get("model_3d")
    if model_3d is not None:
        model_3d = str(model_3d).strip() or None

    return SkinConfig(
        type=data["type"],
        name=data["name"],
        rendering=rendering,
        events=events,
        transitions=transitions,
        lip_sync=lip_sync,
        visualization=visualization,
        model_3d=model_3d,
    )


# ---------------------------------------------------------------------------
# to_json()
# ---------------------------------------------------------------------------


def to_json(config: SkinConfig) -> str:
    """Serialize a SkinConfig to a JSON string.

    Uses consistent key ordering and 2-space indentation.
    """

    def _event_response_dict(er: EventResponse) -> dict:
        return {
            "animation": er.animation,
            "show_player": er.show_player,
            "show_chat_bubble": er.show_chat_bubble,
            "glow": er.glow,
            "glow_color": list(er.glow_color),
            "glow_speed": er.glow_speed,
            "glow_style": er.glow_style,
            "tray_icon": er.tray_icon,
            "playback": er.playback,
        }

    obj = {
        "type": config.type,
        "name": config.name,
        "rendering": {
            "shape": config.rendering.shape,
            "border": config.rendering.border,
            "shadow": config.rendering.shadow,
            "glow_on_hold": config.rendering.glow_on_hold,
            "image_scale": config.rendering.image_scale,
            "image_offset_x": config.rendering.image_offset_x,
            "image_offset_y": config.rendering.image_offset_y,
            "chroma_key": list(config.rendering.chroma_key) if config.rendering.chroma_key else None,
            "chroma_threshold": config.rendering.chroma_threshold,
            "unfocused_opacity_enabled": config.rendering.unfocused_opacity_enabled,
            "unfocused_opacity": config.rendering.unfocused_opacity,
            "default_size_px": config.rendering.default_size_px,
        },
        "events": {
            hook: _event_response_dict(resp)
            for hook, resp in config.events.items()
        },
        "transitions": config.transitions,
    }
    if config.lip_sync is not None:
        ls = config.lip_sync
        obj["lip_sync"] = {
            "enabled": ls.enabled,
            "anchor_x": ls.anchor_x,
            "anchor_y": ls.anchor_y,
            "width": ls.width,
            "height": ls.height,
            "base_animation": ls.base_animation,
            "hooks": list(ls.hooks),
            "sprites": dict(ls.sprites),
            "track_face": ls.track_face,
            "lip_color": list(ls.lip_color),
            "skin_color": list(ls.skin_color),
        }
    if config.visualization is not None:
        v = config.visualization
        obj["visualization"] = {
            "mode": v.mode,
            "shape": v.shape,
            "aspect_ratio": v.aspect_ratio,
            "corner_radius": v.corner_radius,
            "background_mode": v.background_mode,
            "background_color": v.background_color,
            "background_opacity": v.background_opacity,
            "border_thickness": v.border_thickness,
            "edge_feather": v.edge_feather,
            "idle_palette": list(v.idle_palette),
            "tts_palette": list(v.tts_palette),
            "color_theme": v.color_theme,
            "psychedelic_mode": v.psychedelic_mode,
            "hue_offset": v.hue_offset,
            "hue_shift_speed": v.hue_shift_speed,
            "color_saturation": v.color_saturation,
            "tts_style": v.tts_style,
            "tts_reactivity": v.tts_reactivity,
            "bass_weight": v.bass_weight,
            "mid_weight": v.mid_weight,
            "treble_weight": v.treble_weight,
            "smoke_density": v.smoke_density,
            "turbulence": v.turbulence,
            "speed": v.speed,
            "trail_decay": v.trail_decay,
            "glow_intensity": v.glow_intensity,
            "rotation_speed": v.rotation_speed,
            "scale": v.scale,
        }
    if config.model_3d is not None:
        obj["model_3d"] = config.model_3d
    return json.dumps(obj, indent=2)


# ---------------------------------------------------------------------------
# validate()
# ---------------------------------------------------------------------------


def validate(config: SkinConfig) -> List[str]:
    """Return a list of validation errors for *config*. Empty list means valid."""
    errors: List[str] = []

    # type
    if config.type not in ("oracle", "avatar", "visualizer", "3d"):
        errors.append(f"type must be 'oracle', 'avatar', 'visualizer', or '3d', got '{config.type}'")

    # name
    if not isinstance(config.name, str) or not config.name:
        errors.append("name must be a non-empty string")

    # events must contain 'idle'
    if "idle" not in config.events:
        errors.append("events must contain an 'idle' key")

    # validate each EventResponse
    for hook, resp in config.events.items():
        # animation
        if not isinstance(resp.animation, str) or not resp.animation:
            errors.append(f"events.{hook}.animation must be a non-empty string")

        # booleans
        if not isinstance(resp.show_player, bool):
            errors.append(f"events.{hook}.show_player must be a bool")
        if not isinstance(resp.show_chat_bubble, bool):
            errors.append(f"events.{hook}.show_chat_bubble must be a bool")
        if not isinstance(resp.glow, bool):
            errors.append(f"events.{hook}.glow must be a bool")

        # glow_color
        gc = resp.glow_color
        if (
            not isinstance(gc, (tuple, list))
            or len(gc) != 3
            or not all(isinstance(v, int) and 0 <= v <= 255 for v in gc)
        ):
            errors.append(
                f"events.{hook}.glow_color must be a 3-element tuple of ints 0-255"
            )

        # glow_speed
        if not isinstance(resp.glow_speed, int) or resp.glow_speed <= 0:
            errors.append(f"events.{hook}.glow_speed must be a positive integer")

        # glow_style
        if resp.glow_style not in GLOW_STYLES:
            errors.append(
                f"events.{hook}.glow_style must be one of {GLOW_STYLES}, "
                f"got '{resp.glow_style}'"
            )

        # tray_icon
        if not isinstance(resp.tray_icon, str) or not resp.tray_icon:
            errors.append(f"events.{hook}.tray_icon must be a non-empty string")

        # playback
        if resp.playback not in PLAYBACK_MODES:
            errors.append(
                f"events.{hook}.playback must be one of {PLAYBACK_MODES}, "
                f"got '{resp.playback}'"
            )

    size = config.rendering.default_size_px
    if type(size) is not int or size % 20 or not MIN_SKIN_SIZE_SCALE <= size // 20 <= MAX_SKIN_SIZE_SCALE:
        errors.append("rendering.default_size_px must be a multiple of 20 from 80 to 320")

    # rendering constraints based on type
    if config.type == "oracle":
        r = config.rendering
        if r.shape != "round":
            errors.append("oracle skin rendering.shape must be 'round'")
        if r.border is not True:
            errors.append("oracle skin rendering.border must be true")
        if r.shadow is not True:
            errors.append("oracle skin rendering.shadow must be true")
        if r.glow_on_hold is not True:
            errors.append("oracle skin rendering.glow_on_hold must be true")
    elif config.type == "avatar":
        r = config.rendering
        if r.shape != "square":
            errors.append("avatar skin rendering.shape must be 'square'")
        if r.border is not False:
            errors.append("avatar skin rendering.border must be false")
        if r.shadow is not False:
            errors.append("avatar skin rendering.shadow must be false")
        if r.glow_on_hold is not False:
            errors.append("avatar skin rendering.glow_on_hold must be false")
    elif config.type == "visualizer":
        if config.visualization is None:
            errors.append("visualizer skin must include a 'visualization' object")
        else:
            errors.extend(_validate_visualization(config.visualization))
    elif config.type == "3d":
        if not config.model_3d or not config.model_3d.lower().endswith((".glb", ".gltf")):
            errors.append("3d skin must specify a 'model_3d' .glb or .gltf filename")

    if config.lip_sync is not None:
        ls = config.lip_sync
        if not isinstance(ls.enabled, bool):
            errors.append("lip_sync.enabled must be a bool")
        if not (0.0 < ls.anchor_x < 1.0):
            errors.append("lip_sync.anchor_x must be between 0 and 1")
        if not (0.0 < ls.anchor_y < 1.0):
            errors.append("lip_sync.anchor_y must be between 0 and 1")
        if not (0.0 < ls.width <= 1.0):
            errors.append("lip_sync.width must be in (0, 1]")
        if not (0.0 < ls.height <= 1.0):
            errors.append("lip_sync.height must be in (0, 1]")
        if ls.base_animation is not None and (
            not isinstance(ls.base_animation, str) or not ls.base_animation
        ):
            errors.append("lip_sync.base_animation must be a non-empty string or null")
        if not ls.hooks or not all(isinstance(h, str) and h for h in ls.hooks):
            errors.append("lip_sync.hooks must be a non-empty list of strings")
        for viseme, sprite_path in ls.sprites.items():
            if viseme not in VISEME_NAMES:
                errors.append(
                    f"lip_sync.sprites key '{viseme}' must be one of {list(VISEME_NAMES)}"
                )
            if not isinstance(sprite_path, str) or not sprite_path:
                errors.append(f"lip_sync.sprites.{viseme} must be a non-empty string")
        for color_name, color_val in (("lip_color", ls.lip_color), ("skin_color", ls.skin_color)):
            if (
                not isinstance(color_val, (tuple, list))
                or len(color_val) != 3
                or not all(isinstance(v, int) and 0 <= v <= 255 for v in color_val)
            ):
                errors.append(f"lip_sync.{color_name} must be a 3-element tuple of ints 0-255")

    return errors


def _is_hex_color(value: object) -> bool:
    if not isinstance(value, str):
        return False
    s = value.strip()
    if len(s) not in (4, 7) or not s.startswith("#"):
        return False
    return all(ch in "0123456789abcdefABCDEF" for ch in s[1:])


def _validate_visualization(v: VisualizationConfig) -> List[str]:
    """Validate a VisualizationConfig object."""
    errors: List[str] = []
    if v.mode not in VISUALIZER_MODES:
        errors.append(f"visualization.mode must be one of {list(VISUALIZER_MODES)}, got '{v.mode}'")
    if v.shape not in VISUALIZER_SHAPES:
        errors.append(f"visualization.shape must be one of {list(VISUALIZER_SHAPES)}, got '{v.shape}'")
    if not (0.4 <= v.aspect_ratio <= 2.5):
        errors.append("visualization.aspect_ratio must be between 0.4 and 2.5")
    if not (0.0 <= v.corner_radius <= 0.5):
        errors.append("visualization.corner_radius must be between 0.0 and 0.5")
    if v.background_mode not in VISUALIZER_BG_MODES:
        errors.append(f"visualization.background_mode must be one of {list(VISUALIZER_BG_MODES)}")
    if not _is_hex_color(v.background_color):
        errors.append("visualization.background_color must be a hex color like '#070913'")
    if not (0.0 <= v.background_opacity <= 1.0):
        errors.append("visualization.background_opacity must be between 0.0 and 1.0")
    if not (0.0 <= v.border_thickness <= 12.0):
        errors.append("visualization.border_thickness must be between 0.0 and 12.0")
    if not (0.0 <= v.edge_feather <= 1.0):
        errors.append("visualization.edge_feather must be between 0.0 and 1.0")
    if not v.idle_palette or not all(_is_hex_color(c) for c in v.idle_palette):
        errors.append("visualization.idle_palette must be a non-empty list of hex colors")
    if not v.tts_palette or not all(_is_hex_color(c) for c in v.tts_palette):
        errors.append("visualization.tts_palette must be a non-empty list of hex colors")
    if not isinstance(v.psychedelic_mode, bool):
        errors.append("visualization.psychedelic_mode must be a bool")
    if not (0.0 <= v.hue_offset <= 360.0):
        errors.append("visualization.hue_offset must be between 0.0 and 360.0")
    if not (0.0 <= v.hue_shift_speed <= 5.0):
        errors.append("visualization.hue_shift_speed must be between 0.0 and 5.0")
    if not (0.0 <= v.color_saturation <= 2.5):
        errors.append("visualization.color_saturation must be between 0.0 and 2.5")
    if v.tts_style not in VISUALIZER_TTS_STYLES:
        errors.append(f"visualization.tts_style must be one of {list(VISUALIZER_TTS_STYLES)}")
    if not (0.0 <= v.tts_reactivity <= 3.0):
        errors.append("visualization.tts_reactivity must be between 0.0 and 3.0")
    for name in ("bass_weight", "mid_weight", "treble_weight"):
        val = getattr(v, name)
        if not (0.0 <= val <= 2.5):
            errors.append(f"visualization.{name} must be between 0.0 and 2.5")
    if not (0.1 <= v.smoke_density <= 2.5):
        errors.append("visualization.smoke_density must be between 0.1 and 2.5")
    if not (0.0 <= v.turbulence <= 3.0):
        errors.append("visualization.turbulence must be between 0.0 and 3.0")
    if not (0.05 <= v.speed <= 4.0):
        errors.append("visualization.speed must be between 0.05 and 4.0")
    if not (0.3 <= v.trail_decay <= 0.99):
        errors.append("visualization.trail_decay must be between 0.3 and 0.99")
    if not (0.0 <= v.glow_intensity <= 2.5):
        errors.append("visualization.glow_intensity must be between 0.0 and 2.5")
    if not (-3.0 <= v.rotation_speed <= 3.0):
        errors.append("visualization.rotation_speed must be between -3.0 and 3.0")
    if not (0.3 <= v.scale <= 2.5):
        errors.append("visualization.scale must be between 0.3 and 2.5")
    return errors
