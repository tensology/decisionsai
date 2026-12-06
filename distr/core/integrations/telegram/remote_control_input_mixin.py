"""Remote control mouse, keyboard, and screenshot upload mixin."""
import difflib
import logging
import os
import platform
import re
import threading
import time
from typing import Optional

try:
    import pyautogui
    pyautogui.FAILSAFE = False
    pyautogui.PAUSE = 0
except ImportError:
    pyautogui = None

try:
    import requests
except ImportError:
    requests = None

from distr.core.integrations.telegram.utils import hash_channel_id, relay_internal_token
from distr.core.integrations.whatsapp import RELAY_MEDIA_CHUNK_BYTES

logger = logging.getLogger(__name__)

_WEBRTC_SERVER_LOCK = threading.Lock()

REMOTE_STT_DIRECT_EXTS = {".wav", ".flac"}


class RemoteControlInputMixin:
    def _set_mouse_position(
        self,
        x: int,
        y: int,
        screen_number: Optional[int] = None,
        button: str = "left",
        take_screenshot: bool = False,
    ) -> bool:
        """
        Set mouse position to absolute x, y coordinates.

        Per webserver-side specification:
        - x and y are absolute coordinates in global coordinate space (already calculated by sender)
        - screen_number is required and used to lock to the specified screen
        - Validates coordinates are within the specified screen bounds
        - Clamps coordinates to screen bounds if slightly out of range (with warning)
        - No coordinate transformation is performed - coordinates are used directly

        The sender calculates absolute coordinates using:
        1. Image pixel coordinates (from click on displayed image)
        2. Logical screen coordinates (dividing by scale_factor from list_screens)
        3. Absolute coordinates (adding screen geometry offset)
        """
        try:
            if not pyautogui:
                logger.error("pyautogui not available")
                return False
            import time

            # screen_number is required per specification
            if screen_number is None:
                logger.error("set_mouse_position: screen_number is required")
                return False

            # Get screen info to validate coordinates
            screens_info = self._get_screens_list(force_update=True)
            target_screen = None
            for screen_info in screens_info:
                if screen_info.get("screen_number") == screen_number:
                    target_screen = screen_info
                    break

            if not target_screen:
                logger.error(f"set_mouse_position: Screen {screen_number} not found")
                return False

            geo = target_screen["geometry"]
            screen_x = geo["x"]
            screen_y = geo["y"]
            screen_width = geo["width"]
            screen_height = geo["height"]

            # Validate that coordinates are within the specified screen bounds
            # Coordinates are absolute, so check if they fall within this screen's geometry
            if not (
                screen_x <= x < screen_x + screen_width
                and screen_y <= y < screen_y + screen_height
            ):
                logger.warning(
                    f"set_mouse_position: Coordinates ({x}, {y}) are outside screen {screen_number} bounds "
                    f"({screen_x}, {screen_y}, {screen_width}x{screen_height}). "
                    f"Clamping to screen bounds."
                )
                # Clamp coordinates to screen bounds
                x = max(screen_x, min(x, screen_x + screen_width - 1))
                y = max(screen_y, min(y, screen_y + screen_height - 1))

            logger.info(
                f"set_mouse_position: Moving to absolute coordinates ({x}, {y}) on screen {screen_number}"
            )

            # Move mouse to absolute coordinates (no transformation needed - they're already absolute)
            pyautogui.moveTo(x, y)
            time.sleep(0.3)

            # Click
            if button == "right":
                pyautogui.rightClick(x, y)
            elif button == "middle":
                pyautogui.middleClick(x, y)
            else:
                pyautogui.click(x, y)

            # Screenshot if requested
            if take_screenshot:
                try:
                    # Use the screen_number we already validated
                    screenshot_data = self._capture_screen_screenshot(
                        screen_number, draw_cursor=True
                    )
                    if "error" not in screenshot_data:
                        channel = self._get_chat_id() or self.telegram_user_id
                        if channel:
                            self._post_screenshot_to_server(
                                channel=str(channel),
                                screen_number=screen_number,
                                image_data=screenshot_data.get("image_data"),
                                image_format=screenshot_data.get("format", "webp"),
                            )
                except Exception as e:
                    logger.error(f"Error taking screenshot after mouse move: {e}")

            return True
        except Exception as e:
            logger.error(f"Error setting mouse position: {e}")
            return False

    def _double_click(
        self,
        x: int,
        y: int,
        screen_number: Optional[int] = None,
        take_screenshot: bool = False,
    ) -> bool:
        """
        Perform a double click at the specified coordinates.

        Args:
            x: Absolute X coordinate
            y: Absolute Y coordinate
            screen_number: Target screen number (required)
            take_screenshot: Whether to take a screenshot after the click

        Returns:
            True if successful, False otherwise
        """
        try:
            if not pyautogui:
                logger.error("pyautogui not available")
                return False
            import time

            # screen_number is required per specification
            if screen_number is None:
                logger.error("double_click: screen_number is required")
                return False

            # Get screen info to validate coordinates
            screens_info = self._get_screens_list(force_update=True)
            target_screen = None
            for screen_info in screens_info:
                if screen_info.get("screen_number") == screen_number:
                    target_screen = screen_info
                    break

            if not target_screen:
                logger.error(f"double_click: Screen {screen_number} not found")
                return False

            geo = target_screen["geometry"]
            screen_x = geo["x"]
            screen_y = geo["y"]
            screen_width = geo["width"]
            screen_height = geo["height"]

            # Validate that coordinates are within the specified screen bounds
            if not (
                screen_x <= x < screen_x + screen_width
                and screen_y <= y < screen_y + screen_height
            ):
                logger.warning(
                    f"double_click: Coordinates ({x}, {y}) are outside screen {screen_number} bounds "
                    f"({screen_x}, {screen_y}, {screen_width}x{screen_height}). "
                    f"Clamping to screen bounds."
                )
                # Clamp coordinates to screen bounds
                x = max(screen_x, min(x, screen_x + screen_width - 1))
                y = max(screen_y, min(y, screen_y + screen_height - 1))

            logger.info(
                f"double_click: Double clicking at absolute coordinates ({x}, {y}) on screen {screen_number}"
            )

            # Move mouse to absolute coordinates
            pyautogui.moveTo(x, y)
            time.sleep(0.3)

            # Double click
            pyautogui.doubleClick(x, y)

            # Screenshot if requested
            if take_screenshot:
                try:
                    # Use the screen_number we already validated
                    screenshot_data = self._capture_screen_screenshot(
                        screen_number, draw_cursor=True
                    )
                    if "error" not in screenshot_data:
                        channel = self._get_chat_id() or self.telegram_user_id
                        if channel:
                            self._post_screenshot_to_server(
                                channel=str(channel),
                                screen_number=screen_number,
                                image_data=screenshot_data.get("image_data"),
                                image_format=screenshot_data.get("format", "webp"),
                            )
                except Exception as e:
                    logger.error(f"Error taking screenshot after double click: {e}")

            return True
        except Exception as e:
            logger.error(f"Error performing double click: {e}")
            return False

    def _paste_text_quick(self, text: str, take_screenshot: bool = False) -> bool:
        """Paste text through the clipboard without appending Enter."""
        try:
            import platform
            import time

            if not pyautogui:
                logger.error("pyautogui not available")
                return False

            from distr.core.agent.tools.clipboard.clipboard_actions import (
                set_clipboard_content,
            )

            if not set_clipboard_content(text):
                logger.error("Failed to set clipboard for remote paste_text")
                return False

            modifier = "command" if platform.system() == "Darwin" else "ctrl"
            time.sleep(0.08)
            pyautogui.hotkey(modifier, "v")
            success = True

            if take_screenshot:
                time.sleep(0.2)
                from distr.core.screen_utils import get_current_mouse_screen_simple

                screen_info = get_current_mouse_screen_simple()
                if screen_info and "screen_number" in screen_info:
                    target_screen_number = screen_info["screen_number"]
                    screenshot_data = self._capture_screen_screenshot(
                        target_screen_number, draw_cursor=True
                    )
                    if "error" not in screenshot_data:
                        channel = self._get_chat_id() or self.telegram_user_id
                        if channel:
                            self._post_screenshot_to_server(
                                channel=str(channel),
                                screen_number=target_screen_number,
                                image_data=screenshot_data.get("image_data"),
                                image_format=screenshot_data.get("format", "webp"),
                            )
            return success
        except Exception as e:
            logger.error(f"Error pasting text: {e}", exc_info=True)
            return False

    def _type_text_quick(
        self,
        text: str,
        take_screenshot: bool = False,
        dictation: bool = False,
        press_enter: bool = True,
    ) -> bool:
        """Quickly type text as keyboard input."""
        try:
            import time
            from distr.core.audio.dictation import insert_text

            success = insert_text(
                text,
                instant=None if dictation else True,
                press_enter=press_enter,
            )

            if take_screenshot and success:
                try:
                    time.sleep(0.2)
                    from distr.core.screen_utils import get_current_mouse_screen_simple

                    screen_info = get_current_mouse_screen_simple()
                    if screen_info and "screen_number" in screen_info:
                        target_screen_number = screen_info["screen_number"]
                        screenshot_data = self._capture_screen_screenshot(
                            target_screen_number, draw_cursor=True
                        )
                        if "error" not in screenshot_data:
                            channel = self._get_chat_id() or self.telegram_user_id
                            if channel:
                                self._post_screenshot_to_server(
                                    channel=str(channel),
                                    screen_number=target_screen_number,
                                    image_data=screenshot_data.get("image_data"),
                                    image_format=screenshot_data.get("format", "webp"),
                                )
                except Exception as e:
                    logger.error(f"Error screenshot after typing: {e}")

            return success
        except Exception as e:
            logger.error(f"Error typing text: {e}")
            return False

    def _press_key(self, key: str, take_screenshot: bool = False) -> bool:
        """Press a single key."""
        try:
            import time
            import platform

            if not pyautogui:
                logger.error("pyautogui not available")
                return False

            success = False
            system = platform.system()

            # Map key names to pyautogui key names
            key_map = {
                "up": "up",
                "down": "down",
                "enter": "enter",
                "backspace": "backspace",
                "escape": "escape",
                "pageup": "pageup",
                "pagedown": "pagedown",
            }

            pyautogui_key = key_map.get(key.lower(), key.lower())

            if system == "Darwin":  # macOS
                import subprocess

                # Map to AppleScript key codes
                applescript_key_map = {
                    "up": "126",  # Up arrow
                    "down": "125",  # Down arrow
                    "enter": "36",  # Enter
                    "pageup": "116",  # Page Up
                    "pagedown": "121",  # Page Down
                }
                key_code = applescript_key_map.get(pyautogui_key)
                if key_code:
                    try:
                        result = subprocess.run(
                            [
                                "osascript",
                                "-e",
                                f'tell application "System Events" to key code {key_code}',
                            ],
                            capture_output=True,
                            text=True,
                            timeout=5,
                        )
                        if result.returncode == 0:
                            success = True
                        else:
                            logger.warning(
                                "Remote key osascript failed for %s: %s",
                                pyautogui_key,
                                (result.stderr or result.stdout or "").strip(),
                            )
                            pyautogui.press(pyautogui_key)
                            success = True
                    except Exception:
                        # Fallback to pyautogui
                        pyautogui.press(pyautogui_key)
                        success = True
                else:
                    pyautogui.press(pyautogui_key)
                    success = True
            else:
                # Windows/Linux
                pyautogui.press(pyautogui_key)
                success = True

            if take_screenshot and success:
                try:
                    time.sleep(0.2)
                    from distr.core.screen_utils import get_current_mouse_screen_simple

                    screen_info = get_current_mouse_screen_simple()
                    if screen_info and "screen_number" in screen_info:
                        target_screen_number = screen_info["screen_number"]
                        screenshot_data = self._capture_screen_screenshot(
                            target_screen_number, draw_cursor=True
                        )
                        if "error" not in screenshot_data:
                            channel = self._get_chat_id() or self.telegram_user_id
                            if channel:
                                self._post_screenshot_to_server(
                                    channel=str(channel),
                                    screen_number=target_screen_number,
                                    image_data=screenshot_data.get("image_data"),
                                    image_format=screenshot_data.get("format", "webp"),
                                )
                                # Clean up temp file
                                image_path = screenshot_data.get("image_path")
                                if image_path and os.path.exists(image_path):
                                    try:
                                        os.unlink(image_path)
                                    except OSError:
                                        pass
                except Exception as e:
                    logger.error(f"Error taking screenshot after key press: {e}")

            logger.info("Remote control key press result: key=%s success=%s", pyautogui_key, success)
            return success
        except Exception as e:
            logger.error(f"Error pressing key: {e}", exc_info=True)
            return False

    def _press_key_combination(self, keys: list, take_screenshot: bool = False) -> bool:
        """Press a key combination (e.g., ['ctrl', 'c'])."""
        try:
            import time
            import platform

            if not pyautogui:
                logger.error("pyautogui not available")
                return False

            success = False
            system = platform.system()

            if system == "Darwin":  # macOS
                import subprocess

                if len(keys) == 2:
                    modifier = keys[0].lower()
                    key_char = keys[1].lower()

                    # Map modifier to AppleScript modifier name
                    if modifier in ["ctrl", "control"]:
                        applescript_modifier = "control"
                    elif modifier in ["cmd", "command"]:
                        applescript_modifier = "command"
                    elif modifier in ["alt", "option"]:
                        applescript_modifier = "option"
                    elif modifier == "shift":
                        applescript_modifier = "shift"
                    else:
                        applescript_modifier = modifier

                    # Map common keys to AppleScript
                    key_map = {"a": "a", "c": "c", "v": "v", "x": "x"}

                    if key_char in key_map:
                        try:
                            subprocess.run(
                                [
                                    "osascript",
                                    "-e",
                                    f'tell application "System Events" to keystroke "{key_map[key_char]}" using {applescript_modifier} down',
                                ],
                                capture_output=True,
                                timeout=5,
                            )
                            success = True
                        except Exception:
                            # Fallback to pyautogui
                            # On macOS, pyautogui.hotkey uses Command by default for standard shortcuts
                            # But we want to respect the modifier specified
                            if modifier in ["cmd", "command"]:
                                pyautogui.hotkey("command", key_char)
                            else:
                                pyautogui.hotkey(*keys)
                            success = True
                    else:
                        # Use pyautogui for other combinations
                        if modifier in ["cmd", "command"]:
                            pyautogui.hotkey("command", key_char)
                        else:
                            pyautogui.hotkey(*keys)
                        success = True
                else:
                    # Use pyautogui for other combinations
                    pyautogui.hotkey(*keys)
                    success = True
            else:
                # Windows/Linux
                pyautogui.hotkey(*keys)
                success = True

            if take_screenshot and success:
                try:
                    time.sleep(0.2)
                    from distr.core.screen_utils import get_current_mouse_screen_simple

                    screen_info = get_current_mouse_screen_simple()
                    if screen_info and "screen_number" in screen_info:
                        target_screen_number = screen_info["screen_number"]
                        screenshot_data = self._capture_screen_screenshot(
                            target_screen_number, draw_cursor=True
                        )
                        if "error" not in screenshot_data:
                            channel = self._get_chat_id() or self.telegram_user_id
                            if channel:
                                self._post_screenshot_to_server(
                                    channel=str(channel),
                                    screen_number=target_screen_number,
                                    image_data=screenshot_data.get("image_data"),
                                    image_format=screenshot_data.get("format", "webp"),
                                )
                                # Clean up temp file
                                image_path = screenshot_data.get("image_path")
                                if image_path and os.path.exists(image_path):
                                    try:
                                        os.unlink(image_path)
                                    except OSError:
                                        pass
                except Exception as e:
                    logger.error(f"Error taking screenshot after key combination: {e}")

            return success
        except Exception as e:
            logger.error(f"Error pressing key combination: {e}", exc_info=True)
            return False

    def _post_screenshot_to_server(
        self, channel: str, screen_number: int, image_data: bytes, image_format: str
    ) -> dict:
        """POST screenshot to server as multipart form data (no base64 overhead).

        The channel value is hashed with today's date so the real
        Telegram user-ID is never sent over the wire.
        """
        if requests is None:
            return {"error": "requests package not available"}

        try:
            hashed_channel = hash_channel_id(channel)

            base = self.server_url.split("/ws/")[0]
            base = base.replace("wss://", "https://").replace("ws://", "http://")
            api_url = f"{base}/api/remote/screenshot/"

            # Multipart upload — raw bytes, no base64 encoding overhead
            files = {
                "file": (f"screen_{screen_number}.{image_format}", image_data, f"image/{image_format}")
            }
            form_data = {
                "channel": hashed_channel,
                "screen_number": str(screen_number),
                "format": image_format,
            }
            relay_token = relay_internal_token()
            headers = {"X-Relay-Internal-Token": relay_token} if relay_token else {}

            logger.info(f"POSTing screenshot to {api_url} (size={len(image_data)})")
            response = requests.post(api_url, data=form_data, files=files, headers=headers, timeout=30)

            if response.status_code == 200:
                return response.json()
            else:
                return {"error": f"HTTP {response.status_code}: {response.text}"}

        except Exception as e:
            logger.error(f"Screenshot POST error: {e}")
            return {"error": str(e)}
