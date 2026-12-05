"""
Media and Sound Control Tools for LangChain.

These tools handle media playback, volume control, and page refresh.
"""

from typing import Any, Optional
from langchain.tools import BaseTool
from pydantic import Field
import logging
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
    "mute": "Muted the audio.",
    "refresh": "Refreshed the page.",
    "reload": "Reloaded the page.",
}


class MediaControlTool(BaseTool):
    """Tool for controlling media playback, volume, and page refresh."""
    
    name: str = "media_control"
    description: str = """EXECUTE media controls: Spotify/Apple Music play, pause, stop, next_track, previous_track, volume, mute, refresh.
    
    CRITICAL: When user asks to play, pause, stop, skip tracks, control Spotify/music, change volume, or refresh - CALL THIS TOOL IMMEDIATELY.
    DO NOT explain. DO NOT describe. JUST CALL IT.
    
    Actions: play, pause, stop, next_track, previous_track, volume_up, volume_down, mute, refresh, reload.
    Pass target_app="Spotify" when the user mentions Spotify (or leave empty to auto-target running Spotify/Music).
    For refresh/reload in a named browser, pass target_app and restore_focus=true so the
    browser is focused before the shortcut and the user's previous app is restored after it.
    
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

    def _run_macos_playback(self, action: str, target_app: str, text: str) -> Optional[str]:
        if sys.platform != "darwin":
            return None
        act = action.lower()
        if act in {"volume_up", "volume_down", "mute"}:
            if act == "mute":
                ok, out = self._run_osascript(
                    'set m to output muted of (get volume settings)\n'
                    'set volume output muted (not m)\n'
                    'if m then return "unmuted" else return "muted"'
                )
                if ok:
                    return "Unmuted the audio." if out.lower() == "unmuted" else "Muted the audio."
                return None
            delta = 10 if act == "volume_up" else -10
            ok, out = self._run_osascript(
                f'set cur to output volume of (get volume settings)\n'
                f'set nxt to cur + ({delta})\n'
                f'if nxt > 100 then set nxt to 100\n'
                f'if nxt < 0 then set nxt to 0\n'
                f'set volume output volume nxt\n'
                f'return nxt'
            )
            if ok:
                return f"Turned the volume {'up' if delta > 0 else 'down'} to {out}%."
            return None

        if act not in {"play", "pause", "stop", "next_track", "previous_track"}:
            return None

        app = self._resolve_macos_music_app(target_app, text)
        if not app:
            return None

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
        **kwargs,
    ) -> str:
        """Execute media control action."""
        try:
            cmd = get_platform_modifier_key()
            
            # Map of action names to their key combinations or special handling
            action_map = {
                "play": "play",
                "pause": "pause",
                "stop": "stop",
                "next_track": "next",
                "previous_track": "previous",
                "volume_up": "volume up",
                "volume_down": "volume down",
                "mute": "mute",
                "refresh": [cmd, "r"],
                "reload": [cmd, "r"]
            }
            
            # Extract action from text if not provided
            if not action and text:
                text_lower = text.lower().strip()
                logger.info(f"Extracting action from text: '{text_lower}'")
                # Try to match common phrases
                if "refresh" in text_lower or "reload" in text_lower:
                    action = "refresh"
                elif any(w in text_lower for w in ("pause",)):
                    action = "pause"
                elif any(w in text_lower for w in ("stop", "turn off")):
                    action = "stop"
                elif any(w in text_lower for w in ("next", "skip")):
                    action = "next_track"
                elif "previous" in text_lower or "last song" in text_lower or "last track" in text_lower or "back a song" in text_lower:
                    action = "previous_track"
                elif any(w in text_lower for w in ("volume up", "turn up", "turn it up", "louder")):
                    action = "volume_up"
                elif any(w in text_lower for w in ("volume down", "turn down", "turn it down", "quieter")):
                    action = "volume_down"
                elif "mute" in text_lower:
                    action = "mute"
                elif any(w in text_lower for w in ("play", "resume", "unpause", "start")):
                    action = "play"
            
            if not action:
                logger.warning(f"Could not extract action from: action='{action}', text='{text}'")
                return "Error: No action specified. Available: play, pause, stop, next_track, previous_track, volume_up, volume_down, mute, refresh, reload"
            
            logger.info(f"Executing media control action: {action} (target_app={target_app!r})")
            
            # Handle refresh/reload with pyautogui (standard keyboard shortcut)
            if action in ["refresh", "reload"]:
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
            
            # Prefer deterministic native macOS AppleScript control (Spotify / Apple Music / system volume)
            # over blind play/pause toggle keys.
            native_result = self._run_macos_playback(action, target_app, text)
            if native_result is not None:
                logger.info("Executed %s via macOS AppleScript: %s", action, native_result)
                return native_result

            # Fallback: Handle media keys using pynput (browser video, non-macOS, etc.)
            from pynput.keyboard import Key, Controller as KeyboardController
            keyboard = KeyboardController()
            key_mapping = {
                "play": Key.media_play_pause,
                "pause": Key.media_play_pause,
                "stop": None,  # No stop key in pynput, use play/pause
                "next_track": Key.media_next,
                "previous_track": Key.media_previous,
                "volume_up": Key.media_volume_up,
                "volume_down": Key.media_volume_down,
                "mute": Key.media_volume_mute
            }
            
            key = key_mapping.get(action.lower())
            if key:
                keyboard.press(key)
                keyboard.release(key)
                logger.info(f"Executed {action} using pynput media key")
                return MEDIA_CONFIRMATIONS[action.lower()]
            elif action.lower() == "stop":
                # For stop, we'll use play/pause (toggle) - this is a limitation
                keyboard.press(Key.media_play_pause)
                keyboard.release(Key.media_play_pause)
                logger.info("Executed stop (using play/pause toggle)")
                return MEDIA_CONFIRMATIONS["stop"]
            else:
                return f"Error: Unknown action '{action}'. Available actions: {', '.join(action_map.keys())}"
            
        except ImportError as e:
            logger.error(f"Error importing required libraries: {e}")
            return f"Error: Required library not available. Install pynput: pip install pynput"
        except Exception as e:
            logger.error(f"Error in MediaControlTool: {e}", exc_info=True)
            return f"Error executing media control: {str(e)}"
    
    async def _arun(
        self,
        action: str = "",
        text: str = "",
        target_app: str = "",
        restore_focus: bool = False,
        **kwargs,
    ) -> str:
        # Filter out any unexpected arguments (like 'transcription' from Ollama)
        return self._run(
            action=action,
            text=text,
            target_app=target_app,
            restore_focus=restore_focus,
        )
