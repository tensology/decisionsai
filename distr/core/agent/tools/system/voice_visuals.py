"""Agent tools for avatar and voice-player appearance.

Both controls step in 20 px increments, matching the size arrows and the menus,
so "a bit bigger" behaves the same whichever way the user asks.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from langchain.tools import BaseTool
from pydantic import Field

logger = logging.getLogger(__name__)


class AvatarSizeTool(BaseTool):
    """Change the size of the avatar/oracle."""

    name: str = "resize_avatar"
    description: str = """Change the size of the avatar / oracle on the desktop.

    Steps are 20 px, the same increment as the menu arrows and the settings slider.

    Actions:
    - "increase"  -> one step bigger (optionally "steps": 2)
    - "decrease"  -> one step smaller
    - "set"       -> exact pixel size in "size_px" (clamped to 80-320)

    Examples:
    - "make the oracle bigger" -> action="increase"
    - "shrink the avatar a little" -> action="decrease"
    - "set the oracle to 240 pixels" -> action="set", size_px=240

    CALL THE TOOL rather than describing it."""

    chat_manager: Optional[Any] = Field(default=None, exclude=True)
    event_queue: Optional[Any] = Field(default=None, exclude=True)

    def __init__(self, chat_manager=None, event_queue=None, **kwargs):
        super().__init__(**kwargs)
        self._chat_manager = chat_manager
        self._event_queue = event_queue

    def _run(self, action: str = "", size_px: int = 0, steps: int = 1, **kwargs) -> str:
        from distr.core import appearance

        action = (action or "").strip().lower() or "increase"
        steps = max(1, int(steps or 1))
        if action in ("increase", "bigger", "grow", "up"):
            px = appearance.increase_avatar_size(steps)
            return f"Avatar increased to {px} px."
        if action in ("decrease", "smaller", "shrink", "down"):
            px = appearance.decrease_avatar_size(steps)
            return f"Avatar decreased to {px} px."
        if action in ("set", "size", "exact"):
            if not size_px:
                return "Error: 'set' needs size_px (for example 240)."
            px = appearance.resize_avatar(target_px=int(size_px))
            return f"Avatar set to {px} px."
        return f"Error: unknown action '{action}'. Use increase, decrease or set."


class VoicePlayerTool(BaseTool):
    """Turn the voice player pill on or off and resize it."""

    name: str = "voice_player"
    description: str = """Control the animated voice player pill shown while the avatar speaks.

    The pill size moves in 20 px steps. While the proportion is locked, the pill
    also scales with the avatar; unlocking pins it at its own pixel size.

    Actions:
    - "enable" / "disable"        -> show or hide the pill for the active skin
    - "increase" / "decrease"     -> one 20 px step (optionally "steps": 2)
    - "set_size"                  -> exact width in "size_px" (180-760)
    - "lock" / "unlock"           -> tie the pill's size to the avatar or not
    - "status"                    -> report the current size and lock state

    Examples:
    - "turn the voice player on" -> action="enable"
    - "make the wave bigger" -> action="increase"
    - "set the player to 300 pixels" -> action="set_size", size_px=300
    - "stop scaling the player with the avatar" -> action="unlock"

    CALL THE TOOL rather than describing it."""

    chat_manager: Optional[Any] = Field(default=None, exclude=True)
    event_queue: Optional[Any] = Field(default=None, exclude=True)

    def __init__(self, chat_manager=None, event_queue=None, **kwargs):
        super().__init__(**kwargs)
        self._chat_manager = chat_manager
        self._event_queue = event_queue

    def _run(self, action: str = "", size_px: int = 0, steps: int = 1, **kwargs) -> str:
        from distr.core import appearance

        action = (action or "").strip().lower() or "status"
        steps = max(1, int(steps or 1))

        if action in ("status", "info", "report"):
            prefs = appearance.player_prefs()
            lock = "locked" if prefs["locked"] else "unlocked"
            enabled = "on" if appearance.player_enabled_for_skin() else "off"
            return (
                f"Voice player is {enabled} for skin '{appearance.active_skin_folder()}', "
                f"{prefs['player_px']}x{prefs['player_height']} px, {lock} "
                f"(avatar {prefs['avatar_px']} px)."
            )
        if action in ("enable", "on", "show", "start"):
            result = appearance.set_player_enabled(True)
            return (
                f"Voice player enabled for {result.get('skin')}."
                if result.get("success")
                else f"Could not enable the voice player: {result.get('error')}"
            )
        if action in ("disable", "off", "hide", "stop"):
            result = appearance.set_player_enabled(False)
            return (
                f"Voice player disabled for {result.get('skin')}."
                if result.get("success")
                else f"Could not disable the voice player: {result.get('error')}"
            )
        if action in ("increase", "bigger", "grow", "up"):
            prefs = appearance.increase_player_size(steps)
            return f"Voice player is now {prefs['player_px']} px wide."
        if action in ("decrease", "smaller", "shrink", "down"):
            prefs = appearance.decrease_player_size(steps)
            return f"Voice player is now {prefs['player_px']} px wide."
        if action in ("set_size", "size", "set"):
            if not size_px:
                return "Error: 'set_size' needs size_px (for example 300)."
            prefs = appearance.resize_player(target_px=int(size_px))
            return f"Voice player set to {prefs['player_px']} px wide."
        if action == "lock":
            prefs = appearance.set_player_prefs(locked=True)
            return f"Voice player locked to the avatar proportion ({prefs['player_px']} px)."
        if action == "unlock":
            current = int(appearance.player_prefs()["player_px"])
            prefs = appearance.set_player_prefs(locked=False, px=current)
            return f"Voice player unlocked at {prefs['player_px']} px."
        return f"Error: unknown action '{action}'."
