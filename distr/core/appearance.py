"""Shared sizing controls for the avatar (oracle) and the voice player pill.

One place owns the arithmetic so the settings web UI, the tray/context menu and
the agent tools cannot drift apart:

* The avatar size is stored in ``sphere_size`` pixels and moves in 20 px steps.
* The voice player has a *proportion* of the avatar width plus, for unlocked
  use, an absolute pixel width. Locked, resizing the avatar rescales the pill and
  keeps the proportion the user chose; unlocked, the pill keeps its own size.
* Enabling the player writes the active skin's ``tts_response.show_player``.
"""

from __future__ import annotations

import logging
from typing import Any

from distr.core.appearance_defaults import (
    DEFAULT_ORACLE_SIZE_PX,
    DEFAULT_PLAYER_LOCKED,
    DEFAULT_PLAYER_PROPORTION,
    DEFAULT_PLAYER_WIDTH_PX,
)
from distr.gui.player import (
    MAX_PILL_PX,
    MIN_PILL_PX,
    pill_width_for_avatar,
)
from distr.gui.voice_wave import DEFAULT_STYLE_KEY

logger = logging.getLogger(__name__)

# Both controls step in the same unit, so the arrows/menu/hotkeys feel alike.
SIZE_STEP_PX = 20
MIN_AVATAR_PX = 80   # 4 * 20
MAX_AVATAR_PX = 320  # 16 * 20


# ---------------------------------------------------------------------------
# Settings access
# ---------------------------------------------------------------------------


def _load() -> dict:
    from distr.core.settings import load_settings_from_db

    return load_settings_from_db() or {}


def _save(settings: dict) -> None:
    from distr.core.settings import save_settings_to_db

    save_settings_to_db(settings)


def player_prefs(settings: dict | None = None) -> dict:
    """Current player-size preferences plus the width they imply."""
    data = settings if settings is not None else _load()
    avatar_px = int(data.get("sphere_size") or DEFAULT_ORACLE_SIZE_PX)
    proportion = float(data.get("voice_player_proportion") or DEFAULT_PLAYER_PROPORTION)
    fixed_px = int(data.get("voice_player_px", DEFAULT_PLAYER_WIDTH_PX) or 0)
    locked = bool(data.get("voice_player_locked", DEFAULT_PLAYER_LOCKED))
    width = pill_width_for_avatar(avatar_px, proportion, locked, fixed_px)
    return {
        "proportion": proportion,
        "px": fixed_px,
        "locked": locked,
        "avatar_px": avatar_px,
        "player_px": width,
        "player_height": int(round(width / 5.0)),
        "step_px": SIZE_STEP_PX,
    }


def set_player_prefs(
    *,
    proportion: float | None = None,
    px: int | None = None,
    locked: bool | None = None,
) -> dict:
    """Persist any of the player-size controls and refresh the live pill."""
    settings = _load()
    if proportion is not None:
        settings["voice_player_proportion"] = max(0.4, min(10.0, float(proportion)))
    if px is not None:
        settings["voice_player_px"] = max(0, int(px))
    if locked is not None:
        settings["voice_player_locked"] = bool(locked)
    _save(settings)
    prefs = player_prefs(settings)
    _emit_player_prefs(prefs)
    return prefs


def _emit_player_prefs(prefs: dict) -> None:
    try:
        from distr.core.signals import signal_manager

        signal_manager.voice_player_scale_changed.emit(
            {
                "proportion": prefs["proportion"],
                "px": prefs["px"],
                "locked": prefs["locked"],
            }
        )
    except Exception:
        logger.debug("voice player prefs signal failed", exc_info=True)


# ---------------------------------------------------------------------------
# Player size
# ---------------------------------------------------------------------------


def resize_player(delta_px: int | None = None, target_px: int | None = None) -> dict:
    """Change the pill width by a step, or set it outright (pixels).

    Respects the lock: while locked the change is stored as a proportion of the
    avatar so the pill keeps growing with it; unlocked it stores pixels.
    """
    prefs = player_prefs()
    avatar_px = max(1, prefs["avatar_px"])
    current = prefs["player_px"]

    if target_px is not None:
        wanted = int(target_px)
    elif delta_px is not None:
        wanted = current + int(delta_px)
    else:
        return prefs

    wanted = max(MIN_PILL_PX, min(MAX_PILL_PX, wanted))
    if prefs["locked"]:
        return set_player_prefs(proportion=wanted / avatar_px)
    return set_player_prefs(px=wanted)


def increase_player_size(steps: int = 1) -> dict:
    return resize_player(delta_px=SIZE_STEP_PX * max(1, int(steps)))


def decrease_player_size(steps: int = 1) -> dict:
    return resize_player(delta_px=-SIZE_STEP_PX * max(1, int(steps)))


# ---------------------------------------------------------------------------
# Avatar size
# ---------------------------------------------------------------------------


def set_avatar_size(px: int) -> int:
    """Set the avatar size in pixels (clamped to the supported scale range)."""
    size = max(MIN_AVATAR_PX, min(MAX_AVATAR_PX, int(px)))
    try:
        from distr.core.signals import signal_manager

        signal_manager.oracle_size_changed.emit(size)
    except Exception:
        logger.debug("oracle size signal failed", exc_info=True)
    return size


def resize_avatar(delta_px: int | None = None, target_px: int | None = None) -> int:
    current = int(player_prefs()["avatar_px"])
    if target_px is not None:
        return set_avatar_size(int(target_px))
    if delta_px is None:
        return current
    return set_avatar_size(current + int(delta_px))


def increase_avatar_size(steps: int = 1) -> int:
    return resize_avatar(delta_px=SIZE_STEP_PX * max(1, int(steps)))


def decrease_avatar_size(steps: int = 1) -> int:
    return resize_avatar(delta_px=-SIZE_STEP_PX * max(1, int(steps)))


# ---------------------------------------------------------------------------
# Chosen visualisation
# ---------------------------------------------------------------------------


def player_style() -> str:
    """Style key the pill should show ('mutating' = the rotating look)."""
    try:
        return str(_load().get("voice_player_style") or DEFAULT_STYLE_KEY)
    except Exception:
        return DEFAULT_STYLE_KEY


def set_player_style(key: str, rotating: bool | None = None) -> str:
    """Remember the visualisation, and whether it is the rotation or a fixed look.

    The rotation and a *pinned* rotation-style look are different states with the
    same style key, so the mode is stored alongside the key.
    """
    settings = _load()
    settings["voice_player_style"] = str(key or DEFAULT_STYLE_KEY)
    if rotating is not None:
        settings["voice_player_rotation"] = bool(rotating)
    _save(settings)
    return settings["voice_player_style"]


def player_rotation() -> bool:
    """True when the pill should run the rotating cycle rather than a fixed look."""
    try:
        return bool(_load().get("voice_player_rotation", True))
    except Exception:
        return True


# ---------------------------------------------------------------------------
# Player visibility (per skin)
# ---------------------------------------------------------------------------


def active_skin_folder() -> str | None:
    try:
        from distr.core.skin_migration import migrate_selected_oracle

        return migrate_selected_oracle(str(_load().get("selected_oracle") or "oracle"))
    except Exception:
        try:
            return str(_load().get("selected_oracle") or "oracle")
        except Exception:
            return None


def player_enabled_for_skin(skin_folder: str | None = None) -> bool:
    """True when the given skin (default: the active one) asks for the pill."""
    folder = skin_folder or active_skin_folder()
    if not folder:
        return False
    try:
        from distr.core.paths import AVATARS_DIR
        from distr.core.skin_discovery import get_skin_by_name

        result = get_skin_by_name(AVATARS_DIR, folder)
        if result is None:
            return False
        config = result[1]
        response = config.events.get("tts_response") or config.events.get("talking")
        return bool(response and response.show_player)
    except Exception:
        logger.debug("player_enabled_for_skin(%s) failed", folder, exc_info=True)
        return False


def set_player_enabled(enabled: bool, skin_folder: str | None = None) -> dict[str, Any]:
    """Turn the voice player on/off for a skin and tell the running avatar."""
    folder = skin_folder or active_skin_folder()
    if not folder:
        return {"success": False, "error": "no active skin"}
    try:
        from distr.core.paths import AVATARS_DIR
        from distr.core.skin_config import parse, to_json
        from distr.core.signals import signal_manager
        from pathlib import Path

        skin_json = Path(AVATARS_DIR) / folder / "skin.json"
        config = parse(skin_json.read_text(encoding="utf-8"))
        response = config.events.get("tts_response")
        if response is None:
            return {"success": False, "error": f"skin '{folder}' has no tts_response"}
        response.show_player = bool(enabled)
        skin_json.write_text(to_json(config), encoding="utf-8")
        signal_manager.skin_config_updated.emit(folder)
        return {"success": True, "skin": folder, "enabled": bool(enabled)}
    except Exception as error:
        logger.warning("set_player_enabled(%s) failed: %s", folder, error)
        return {"success": False, "error": str(error)}
