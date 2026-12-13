"""
Media and Sound Control Tools for LangChain.

Handles media playback (Spotify, Apple Music, generic media keys), exact and
relative volume control (Mac system output volume, Spotify/Apple Music app
volume, and agent speech volume), deterministic mute/unmute, now-playing info,
and browser page refresh.
"""

from typing import Any, Optional
from langchain.tools import BaseTool
from pydantic import Field
import logging
import re
import subprocess
import sys
import time
from distr.core.agent.tools.base import get_platform_modifier_key

# PyAutoGUI - import at module level and disable FAILSAFE
try:
    import pyautogui
    pyautogui.FAILSAFE = False
except ImportError:
    pyautogui = None

logger = logging.getLogger(__name__)

MEDIA_CONFIRMATIONS = {
    "play": "Playing your media.",
    "pause": "Paused your media.",
    "stop": "Stopped playback.",
    "next_track": "Skipped to the next track.",
    "previous_track": "Went back to the previous track.",
    "volume_up": "Turned the volume up.",
    "volume_down": "Turned the volume down.",
    "set_volume": "Updated the volume.",
    "mute": "Muted the audio.",
    "unmute": "Unmuted the audio.",
    "get_volume": "Checked the volume.",
    "now_playing": "Checked what is playing.",
    "refresh": "Refreshed the page.",
    "reload": "Reloaded the page.",
}

_VOLUME_ACTIONS = {"volume_up", "volume_down", "set_volume", "mute", "unmute", "get_volume"}


def _clamp_level(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        num = int(round(float(str(value).strip().rstrip("%"))))
    except (TypeError, ValueError):
        return None
    return max(0, min(100, num))


def _extract_volume_level(text: str) -> Optional[int]:
    low = (text or "").lower().strip()
    if not low:
        return None
    if re.search(
        r"\b(?:max(?:\s+out|\s+it\s+out|\s+volume)?|maximum|full(?:\s+volume)?|all\s+the\s+way\s+up|100\s*%?|crank(?:\s+it)?\s+to\s+max|loudest)\b",
        low,
    ):
        return 100
    if re.search(
        r"\b(?:all\s+the\s+way\s+down|zero(?:\s+percent)?|minimum|min\s+volume|0\s*%)\b",
        low,
    ):
        return 0
    if re.search(r"\b(?:half(?:\s+volume|\s+way)?|fifty\s+percent|50\s*%)\b", low):
        return 50
    m = re.search(r"\b(?:to|at|volume(?:\s+to|\s+at)?)\s+(\d{1,3})\s*(?:%|percent)?\b", low)
    if m:
        return _clamp_level(m.group(1))
    m2 = re.search(r"\b(\d{1,3})\s*(?:%|percent)\b", low)
    if m2:
        return _clamp_level(m2.group(1))
    return None


def _extract_volume_target(volume_target: str, target_app: str, text: str) -> str:
    """Resolve whether volume refers to 'system', 'spotify', 'music', or 'agent'."""
    explicit = (volume_target or "").strip().lower()
    if explicit in {"system", "mac", "machine", "computer", "laptop", "speakers", "speaker", "output"}:
        return "system"
    if explicit in {"spotify"}:
        return "spotify"
    if explicit in {"music", "apple music", "apple_music"}:
        return "music"
    if explicit in {"agent", "voice", "speech", "oracle", "tts"}:
        return "agent"

    app_hint = (target_app or "").strip().lower()
    if "spotify" in app_hint:
        return "spotify"
    if "music" in app_hint:
        return "music"

    low = (text or "").lower()
    if re.search(r"\b(?:your\s+voice|oracle(?:'s)?\s+volume|agent(?:'s)?\s+volume|speech\s+volume|tts\s+volume)\b", low):
        return "agent"
    if re.search(r"\b(?:mac|macbook|computer|machine|laptop|system|speaker|speakers)\b", low):
        return "system"
    if "spotify" in low:
        return "spotify"
    if "apple music" in low:
        return "music"
    if re.search(r"\b(?:the\s+|my\s+)?music\b", low):
        return "music_auto"
    return "system"


class MediaControlTool(BaseTool):
    """Tool for controlling media playback, system/music volume, and page refresh."""

    name: str = "media_control"
    description: str = """EXECUTE media playback and volume controls: Spotify/Apple Music play, pause, stop, next_track, previous_track, now_playing, plus exact/relative Mac system volume, Spotify/Apple Music volume, mute, unmute, get_volume, and browser refresh.

    CRITICAL: When the user asks to play, pause, stop, skip tracks, check what is playing, change or max out the Mac volume or music/Spotify volume, mute/unmute, or refresh - CALL THIS TOOL IMMEDIATELY.
    DO NOT explain. DO NOT claim you cannot set exact or maximum volume. JUST CALL IT.

    Actions:
    - Playback: play, pause, stop, next_track, previous_track, now_playing
    - Volume: set_volume (with level 0-100, e.g. 100 for max, 50 for half), volume_up, volume_down, mute, unmute, get_volume
    - Browser: refresh, reload

    Parameters:
    - action: one of the actions above
    - level: integer 0-100 for set_volume (100 = max, 0 = silent, 50 = half)
    - volume_target: 'system' (Mac/computer volume), 'spotify', 'music' (Apple Music), or 'agent' (Oracle TTS volume)
    - target_app: 'Spotify' or 'Music' for playback, or named browser for refresh/reload
    - restore_focus: return focus to previous app after browser refresh/reload

    CALL THE TOOL - never explain it."""

    chat_manager: Optional[Any] = Field(default=None, exclude=True)

    def __init__(self, chat_manager=None, **kwargs):
        super().__init__(**kwargs)
        self._chat_manager = chat_manager

    @staticmethod
    def _run_osascript(script: str, timeout: float = 6.0) -> tuple[bool, str]:
        try:
            proc = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            if proc.returncode == 0:
                return True, (proc.stdout or "").strip()
            return False, (proc.stderr or proc.stdout or "").strip()
        except Exception as exc:
            return False, str(exc)

    def _macos_app_running(self, app_name: str) -> bool:
        ok, out = self._run_osascript(f'application "{app_name}" is running')
        return ok and out.lower() == "true"

    def _resolve_macos_music_app(self, target_app: str, text: str) -> str:
        hint = f"{target_app or ''} {text or ''}".lower()
        if "spotify" in hint:
            return "Spotify"
        if "apple music" in hint:
            return "Music"
        if self._macos_app_running("Spotify"):
            return "Spotify"
        if self._macos_app_running("Music"):
            return "Music"
        return ""

    def _macos_get_system_volume(self) -> tuple[Optional[int], Optional[bool]]:
        ok, out = self._run_osascript(
            'set vs to get volume settings\n'
            'return (output volume of vs as text) & "," & (output muted of vs as text)'
        )
        if not ok or "," not in out:
            return None, None
        vol_s, muted_s = out.split(",", 1)
        return _clamp_level(vol_s), muted_s.strip().lower() == "true"

    def _macos_set_system_volume(self, level: int) -> Optional[int]:
        clamped = max(0, min(100, int(level)))
        unmute_line = "set volume output muted false\n" if clamped > 0 else ""
        ok, out = self._run_osascript(
            f"{unmute_line}"
            f"set volume output volume {clamped}\n"
            f"return output volume of (get volume settings)"
        )
        if ok:
            return _clamp_level(out) if _clamp_level(out) is not None else clamped
        return None

    def _macos_get_app_volume(self, app_name: str) -> Optional[int]:
        if not self._macos_app_running(app_name):
            return None
        ok, out = self._run_osascript(f'tell application "{app_name}" to return sound volume')
        return _clamp_level(out) if ok else None

    def _macos_set_app_volume(self, app_name: str, level: int) -> Optional[int]:
        if not self._macos_app_running(app_name):
            return None
        clamped = max(0, min(100, int(level)))
        ok, out = self._run_osascript(
            f'tell application "{app_name}"\n'
            f'  set sound volume to {clamped}\n'
            f'  return sound volume\n'
            f'end tell'
        )
        if ok:
            return _clamp_level(out) if _clamp_level(out) is not None else clamped
        return None

    def _handle_agent_speech_volume(self, action: str, level: Optional[int]) -> str:
        try:
            from distr.core.settings import load_settings_from_db, save_settings_to_db

            settings = load_settings_from_db() or {}
            cur = _clamp_level(settings.get("speech_volume", 100))
            if cur is None:
                cur = 100
            if action == "get_volume":
                return f"My voice volume is set to {cur}%."
            if action == "mute":
                nxt = 0
            elif action == "unmute":
                nxt = cur if cur > 0 else 80
            elif action == "set_volume" and level is not None:
                nxt = max(0, min(100, int(level)))
            elif action == "volume_up":
                nxt = min(100, cur + 15)
            elif action == "volume_down":
                nxt = max(0, cur - 15)
            else:
                nxt = cur
            settings["speech_volume"] = nxt
            save_settings_to_db(settings)
            return f"Set my voice volume to {nxt}%."
        except Exception as exc:
            logger.warning("Failed updating agent speech_volume: %s", exc)
            return f"Error: Could not update voice volume: {exc}"

    def _run_macos_volume(
        self,
        action: str,
        level: Optional[int],
        volume_target: str,
        target_app: str,
        text: str,
    ) -> Optional[str]:
        if sys.platform != "darwin":
            return None

        target = _extract_volume_target(volume_target, target_app, text)
        if target == "agent":
            return self._handle_agent_speech_volume(action, level)

        music_app = ""
        if target == "spotify":
            music_app = "Spotify"
        elif target == "music":
            music_app = "Music"
        elif target == "music_auto":
            music_app = self._resolve_macos_music_app(target_app, text)

        if action == "get_volume":
            sys_vol, muted = self._macos_get_system_volume()
            parts = []
            if sys_vol is not None:
                mute_note = " (muted)" if muted else ""
                parts.append(f"Your Mac volume is at {sys_vol}%{mute_note}")
            running_music = music_app or self._resolve_macos_music_app("", "")
            if running_music:
                app_vol = self._macos_get_app_volume(running_music)
                if app_vol is not None:
                    parts.append(f"{running_music} is at {app_vol}%")
            return ". ".join(parts) + "." if parts else None

        # App-specific volume control (Spotify / Apple Music) when targeted and running
        if music_app and self._macos_app_running(music_app):
            cur_app = self._macos_get_app_volume(music_app)
            if action == "set_volume" and level is not None:
                applied = self._macos_set_app_volume(music_app, level)
                if applied is not None:
                    # If user maxed out music and Mac is muted, unmute Mac too so audio is heard
                    if applied > 0:
                        sys_vol, muted = self._macos_get_system_volume()
                        if muted:
                            self._run_osascript("set volume output muted false")
                            return f"Set {music_app} volume to {applied}% and unmuted your Mac."
                        if applied == 100 and sys_vol is not None and sys_vol < 100 and target == "music_auto":
                            return f"Set {music_app} volume to 100%. Your Mac volume is at {sys_vol}%."
                    return f"Set {music_app} volume to {applied}%."
            elif action == "mute":
                applied = self._macos_set_app_volume(music_app, 0)
                if applied is not None:
                    return f"Muted {music_app}."
            elif action == "unmute":
                target_vol = cur_app if (cur_app is not None and cur_app > 0) else 70
                applied = self._macos_set_app_volume(music_app, target_vol)
                self._run_osascript("set volume output muted false")
                if applied is not None:
                    return f"Unmuted {music_app} at {applied}%."
            elif action in {"volume_up", "volume_down"} and cur_app is not None:
                delta = 15 if action == "volume_up" else -15
                # Smart overflow: if user said "turn the music up" and Spotify is already 100%,
                # bump Mac system output volume instead of doing nothing.
                if target == "music_auto" and action == "volume_up" and cur_app >= 100:
                    sys_vol, _ = self._macos_get_system_volume()
                    if sys_vol is not None and sys_vol < 100:
                        nxt_sys = self._macos_set_system_volume(min(100, sys_vol + 15))
                        if nxt_sys is not None:
                            return f"{music_app} is already at 100%, so I turned your Mac volume up to {nxt_sys}%."
                nxt_app = max(0, min(100, cur_app + delta))
                applied = self._macos_set_app_volume(music_app, nxt_app)
                if applied is not None:
                    direction = "up" if delta > 0 else "down"
                    return f"Turned {music_app} volume {direction} to {applied}%."

        # System (Mac) output volume control
        if action == "mute":
            ok, _ = self._run_osascript("set volume output muted true")
            if ok:
                return "Muted your Mac."
            return None

        if action == "unmute":
            ok, _ = self._run_osascript("set volume output muted false")
            if ok:
                sys_vol, _ = self._macos_get_system_volume()
                if sys_vol == 0:
                    sys_vol = self._macos_set_system_volume(50)
                return f"Unmuted your Mac. Volume is at {sys_vol}%." if sys_vol is not None else "Unmuted your Mac."
            return None

        if action == "set_volume" and level is not None:
            applied = self._macos_set_system_volume(level)
            if applied is not None:
                if applied == 100:
                    return "Set your Mac volume to maximum (100%)."
                if applied == 0:
                    return "Set your Mac volume to 0%."
                return f"Set your Mac volume to {applied}%."
            return None

        if action in {"volume_up", "volume_down"}:
            delta = 15 if action == "volume_up" else -15
            cur_sys, _ = self._macos_get_system_volume()
            if cur_sys is None:
                return None
            nxt = max(0, min(100, cur_sys + delta))
            applied = self._macos_set_system_volume(nxt)
            if applied is not None:
                direction = "up" if delta > 0 else "down"
                return f"Turned your Mac volume {direction} to {applied}%."
            return None

        return None

    def _run_macos_playback(
        self,
        action: str,
        target_app: str,
        text: str,
        level: Optional[int] = None,
        volume_target: str = "",
    ) -> Optional[str]:
        if sys.platform != "darwin":
            return None
        act = action.lower()
        if act in _VOLUME_ACTIONS:
            return self._run_macos_volume(act, level, volume_target, target_app, text)

        if act not in {"play", "pause", "stop", "next_track", "previous_track", "now_playing"}:
            return None

        app = self._resolve_macos_music_app(target_app, text)
        if not app:
            if act == "now_playing":
                return "No music app is running right now."
            return None

        if act == "now_playing":
            if not self._macos_app_running(app):
                return f"{app} is not running right now."
            script = (
                f'tell application "{app}"\n'
                '  set pstate to (player state as string)\n'
                '  try\n'
                '    set tname to name of current track\n'
                '    set tartist to artist of current track\n'
                '    return pstate & "|" & tname & " by " & tartist\n'
                '  on error\n'
                '    return pstate & "|"\n'
                '  end try\n'
                'end tell'
            )
            ok, out = self._run_osascript(script)
            if ok and "|" in out:
                st, track = out.split("|", 1)
                if track.strip():
                    verb = "Playing" if "play" in st.lower() else "Paused on"
                    return f"{verb}: {track.strip()} on {app}."
                return f"{app} is {st.strip()}."
            logger.warning("MediaControlTool: macOS %s now_playing failed: %s", app, out)
            return f"Could not check what is playing on {app}."

        if act == "play":
            script = (
                f'tell application "{app}"\n'
                '  play\n'
                '  delay 0.15\n'
                '  try\n'
                '    set tname to name of current track\n'
                '    set tartist to artist of current track\n'
                '    return tname & " by " & tartist\n'
                '  on error\n'
                '    return ""\n'
                '  end try\n'
                'end tell'
            )
            ok, out = self._run_osascript(script)
            if ok:
                return f"Playing {out} on {app}." if out else f"Playing {app}."
            logger.warning("MediaControlTool: macOS %s play failed: %s", app, out)
            return None

        if act in {"pause", "stop"}:
            if not self._macos_app_running(app):
                return f"{app} is already stopped."
            ok, out = self._run_osascript(f'tell application "{app}" to pause')
            if ok:
                verb = "Stopped" if act == "stop" else "Paused"
                return f"{verb} {app}."
            logger.warning("MediaControlTool: macOS %s pause failed: %s", app, out)
            return None

        if act == "next_track":
            if not self._macos_app_running(app):
                return None
            ok, out = self._run_osascript(
                f'tell application "{app}"\n'
                '  next track\n'
                '  delay 0.15\n'
                '  try\n'
                '    return (name of current track) & " by " & (artist of current track)\n'
                '  on error\n'
                '    return ""\n'
                '  end try\n'
                'end tell'
            )
            if ok:
                return f"Skipped to {out} on {app}." if out else f"Skipped to the next track on {app}."
            return None

        if act == "previous_track":
            if not self._macos_app_running(app):
                return None
            ok, out = self._run_osascript(
                f'tell application "{app}"\n'
                '  previous track\n'
                '  delay 0.15\n'
                '  try\n'
                '    return (name of current track) & " by " & (artist of current track)\n'
                '  on error\n'
                '    return ""\n'
                '  end try\n'
                'end tell'
            )
            if ok:
                return f"Went back to {out} on {app}." if out else f"Went back to the previous track on {app}."
            return None

        return None

    def _run(
        self,
        action: str = "",
        text: str = "",
        target_app: str = "",
        restore_focus: bool = False,
        level: Optional[int] = None,
        volume_target: str = "",
        **kwargs,
    ) -> str:
        """Execute media control action."""
        try:
            cmd = get_platform_modifier_key()

            action_map = {
                "play": "play",
                "pause": "pause",
                "stop": "stop",
                "next_track": "next",
                "previous_track": "previous",
                "now_playing": "now_playing",
                "volume_up": "volume up",
                "volume_down": "volume down",
                "set_volume": "set volume",
                "get_volume": "get volume",
                "mute": "mute",
                "unmute": "unmute",
                "refresh": [cmd, "r"],
                "reload": [cmd, "r"],
            }

            parsed_level = _clamp_level(level)
            if parsed_level is None and text:
                parsed_level = _extract_volume_level(text)

            # Upgrade volume_up/volume_down to set_volume ONLY when an absolute target was stated
            # (never hijack relative requests like "turn volume up by 20%" or "down 20%").
            is_relative_volume = bool(
                text and re.search(r"\b(?:by\s+\d+|(?:up|down|louder|quieter)\s+\d+)\b", text.lower())
            )
            if action.lower() in {"volume_up", "volume_down"} and parsed_level is not None and not is_relative_volume:
                action = "set_volume"
            # Upgrade mute to unmute when the spoken text clearly asked to unmute
            if action.lower() == "mute" and text and re.search(r"\bunmute\b", text.lower()):
                action = "unmute"

            # Extract action from text if not provided
            if not action and text:
                text_lower = text.lower().strip()
                logger.info(f"Extracting action from text: '{text_lower}'")
                if "refresh" in text_lower or "reload" in text_lower:
                    action = "refresh"
                elif re.search(r"\b(?:what(?:'s|\s+is)\s+(?:the\s+)?(?:current\s+)?volume|how\s+loud\s+is)\b", text_lower):
                    action = "get_volume"
                elif re.search(r"\b(?:what(?:'s|\s+is)\s+playing|what\s+(?:song|track)\s+is\s+(?:this|playing)|current\s+(?:song|track))\b", text_lower):
                    action = "now_playing"
                elif re.search(r"\bunmute\b", text_lower):
                    action = "unmute"
                elif re.search(r"\bmute\b", text_lower):
                    action = "mute"
                elif parsed_level is not None and re.search(r"\b(?:volume|sound|audio|music|spotify|loud|quiet|mac|speaker)\b", text_lower):
                    action = "set_volume"
                elif any(w in text_lower for w in ("pause",)):
                    action = "pause"
                elif any(w in text_lower for w in ("stop", "turn off")):
                    action = "stop"
                elif any(w in text_lower for w in ("next", "skip")):
                    action = "next_track"
                elif "previous" in text_lower or "last song" in text_lower or "last track" in text_lower or "back a song" in text_lower:
                    action = "previous_track"
                elif any(w in text_lower for w in ("volume up", "turn up", "turn it up", "louder", "increase the volume", "raise the volume", "boost the volume")):
                    action = "volume_up"
                elif any(w in text_lower for w in ("volume down", "turn down", "turn it down", "quieter", "softer", "lower the volume", "decrease the volume")):
                    action = "volume_down"
                elif any(w in text_lower for w in ("play", "resume", "unpause", "start")):
                    action = "play"

            if not action:
                logger.warning(f"Could not extract action from: action='{action}', text='{text}'")
                return "Error: No action specified. Available: play, pause, stop, next_track, previous_track, now_playing, set_volume, volume_up, volume_down, mute, unmute, get_volume, refresh, reload"

            logger.info(
                "Executing media control action: %s (target_app=%r, volume_target=%r, level=%r)",
                action,
                target_app,
                volume_target,
                parsed_level,
            )

            # Handle refresh/reload with pyautogui (standard keyboard shortcut)
            if action.lower() in ["refresh", "reload"]:
                if not pyautogui:
                    return "Error: pyautogui not available"
                previous_app = ""
                focused_app = ""
                if target_app:
                    from distr.core.actions.desktop import (
                        APP_ALIASES,
                        get_frontmost_app_name,
                        get_remembered_external_frontmost_app,
                        is_own_app_name,
                    )
                    from distr.core.agent.tools.input.window_ops import (
                        FocusWindowTool,
                        LaunchAppTool,
                    )

                    focused_app = APP_ALIASES.get(
                        " ".join(target_app.lower().split()), target_app.strip()
                    )
                    current_app = (get_frontmost_app_name() or "").strip()
                    previous_app = (
                        current_app
                        if current_app and not is_own_app_name(current_app)
                        else (get_remembered_external_frontmost_app() or "").strip()
                    )
                    focus_result = FocusWindowTool()._run(process_name=focused_app)
                    if focus_result.startswith("Error:") or "failed" in focus_result.lower():
                        launch_result = LaunchAppTool()._run(executable=focused_app)
                        if launch_result.startswith("Error:") or "failed" in launch_result.lower():
                            return f"Error: Could not focus {focused_app}: {focus_result}"
                        time.sleep(0.3)
                        focus_result = FocusWindowTool()._run(process_name=focused_app)
                        if focus_result.startswith("Error:") or "failed" in focus_result.lower():
                            return f"Error: Could not focus {focused_app}: {focus_result}"

                keys = action_map.get(action.lower())
                if isinstance(keys, list):
                    pyautogui.hotkey(*keys)
                else:
                    pyautogui.press(keys)
                logger.info(f"Executed {action} using pyautogui")
                if restore_focus and previous_app:
                    previous_norm = previous_app.lower()
                    focused_norm = focused_app.lower()
                    same_app = previous_norm in focused_norm or focused_norm in previous_norm
                    if not same_app:
                        time.sleep(0.15)
                        restore_result = FocusWindowTool()._run(process_name=previous_app)
                        if restore_result.startswith("Error:"):
                            return (
                                f"Reloaded {focused_app}, but could not return focus to "
                                f"{previous_app}: {restore_result}"
                            )
                        return f"Reloaded {focused_app} and returned focus to {previous_app}."
                return f"Reloaded {focused_app}." if focused_app else MEDIA_CONFIRMATIONS[action.lower()]

            # Prefer deterministic native macOS AppleScript control
            native_result = self._run_macos_playback(
                action,
                target_app,
                text,
                level=parsed_level,
                volume_target=volume_target,
            )
            if native_result is not None:
                logger.info("Executed %s via macOS AppleScript: %s", action, native_result)
                return native_result

            # Fallback: Handle media keys using pynput (browser video, non-macOS, etc.)
            from pynput.keyboard import Key, Controller as KeyboardController
            keyboard = KeyboardController()
            key_mapping = {
                "play": Key.media_play_pause,
                "pause": Key.media_play_pause,
                "stop": None,
                "next_track": Key.media_next,
                "previous_track": Key.media_previous,
                "volume_up": Key.media_volume_up,
                "volume_down": Key.media_volume_down,
                "mute": Key.media_volume_mute,
                "unmute": Key.media_volume_mute,
            }

            key = key_mapping.get(action.lower())
            if key:
                keyboard.press(key)
                keyboard.release(key)
                logger.info(f"Executed {action} using pynput media key")
                return MEDIA_CONFIRMATIONS[action.lower()]
            elif action.lower() == "stop":
                keyboard.press(Key.media_play_pause)
                keyboard.release(Key.media_play_pause)
                logger.info("Executed stop (using play/pause toggle)")
                return MEDIA_CONFIRMATIONS["stop"]
            else:
                return f"Error: Unknown action '{action}'. Available actions: {', '.join(action_map.keys())}"

        except ImportError as e:
            logger.error(f"Error importing required libraries: {e}")
            return "Error: Required library not available. Install pynput: pip install pynput"
        except Exception as e:
            logger.error(f"Error in MediaControlTool: {e}", exc_info=True)
            return f"Error executing media control: {str(e)}"

    async def _arun(
        self,
        action: str = "",
        text: str = "",
        target_app: str = "",
        restore_focus: bool = False,
        level: Optional[int] = None,
        volume_target: str = "",
        **kwargs,
    ) -> str:
        return self._run(
            action=action,
            text=text,
            target_app=target_app,
            restore_focus=restore_focus,
            level=level,
            volume_target=volume_target,
        )
