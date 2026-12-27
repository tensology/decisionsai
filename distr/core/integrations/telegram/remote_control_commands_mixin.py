"""Remote control command dispatch mixin."""
import collections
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
except Exception:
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

FAST_INPUT_COMMANDS = frozenset({
    "mouse_move",
    "mouse_down",
    "mouse_up",
    "scroll",
    "left_click",
    "right_click",
    "double_click",
    "set_mouse_position",
    "type_text",
    "paste_text",
    "set_clipboard",
    "get_clipboard",
    "key_up",
    "key_down",
    "key_left",
    "key_right",
    "key_enter",
    "key_space",
    "key_tab",
    "key_backspace",
    "key_delete",
    "key_escape",
    "key_home",
    "key_end",
    "key_page_up",
    "key_page_down",
    "key_break",
    "key_swap_window",
    "key_minimize",
    "key_maximize",
    "key_close_window",
    "key_select_all",
    "key_copy",
    "key_paste",
    "key_combo",
})


class RemoteControlCommandsMixin:
    def _ensure_fast_input_worker(self):
        cond = getattr(self, "_fast_input_cond", None)
        if cond is None:
            cond = threading.Condition()
            self._fast_input_cond = cond
            self._fast_input_queue = collections.deque()
            self._fast_pending_move = None
            self._fast_pending_scroll = None
            self._fast_input_worker = threading.Thread(
                target=self._run_fast_input_worker,
                name="rc-fast-input",
                daemon=True,
            )
            self._fast_input_worker.start()
        return cond

    def _run_fast_input_worker(self):
        cond = self._fast_input_cond
        while True:
            with cond:
                while (
                    self._fast_pending_move is None
                    and self._fast_pending_scroll is None
                    and not self._fast_input_queue
                ):
                    cond.wait()
                pending_move = self._fast_pending_move
                self._fast_pending_move = None
                pending_scroll = self._fast_pending_scroll
                self._fast_pending_scroll = None
                next_item = self._fast_input_queue.popleft() if self._fast_input_queue else None

            if pending_move is not None:
                try:
                    self._handle_remote_control_command(pending_move)
                except Exception as exc:
                    logger.debug("Fast mouse_move worker error: %s", exc)
            if pending_scroll is not None:
                try:
                    self._handle_remote_control_command(pending_scroll)
                except Exception as exc:
                    logger.debug("Fast scroll worker error: %s", exc)
            if next_item is not None:
                try:
                    self._handle_remote_control_command(next_item)
                except Exception as exc:
                    logger.debug("Fast input worker error: %s", exc)

    def _enqueue_fast_input(self, data: dict) -> None:
        """Coalesce bursts of mouse_move/scroll while keeping key/click ordering intact."""
        cond = self._ensure_fast_input_worker()
        cmd = data.get("command")
        with cond:
            if cmd == "mouse_move":
                self._fast_pending_move = data
            elif cmd == "scroll":
                cmd_data = data.get("data") if isinstance(data.get("data"), dict) else {}
                try:
                    dx = int(cmd_data.get("dx") or 0)
                    dy = int(cmd_data.get("dy") or 0)
                except (TypeError, ValueError):
                    dx, dy = 0, 0
                prev = self._fast_pending_scroll
                if prev is not None and isinstance(prev.get("data"), dict):
                    dx += int(prev["data"].get("dx") or 0)
                    dy += int(prev["data"].get("dy") or 0)
                self._fast_pending_scroll = {
                    **data,
                    "data": {**cmd_data, "dx": dx, "dy": dy},
                }
            else:
                self._fast_input_queue.append(data)
            cond.notify()
    def _handle_remote_control_command(self, data: dict):
        """
        Handle remote control commands from the server via WebSocket.
        Supported commands: list_screens, screenshot, set_mouse_position, left_click, right_click, double_click, type_text, paste_text,
        key_up, key_down, key_enter, key_space, key_tab, key_page_up, key_page_down, key_break,
        key_select_all, key_copy, key_paste, instruction
        """
        # Emit signal for app visibility
        self.remote_control_command_received.emit(data)
        try:
            from distr.core.notification_routing import record_surface_activity

            record_surface_activity("remote")
            if data.get("command") in {"instruction", "voice_text_input", "voice_transcribe"}:
                record_surface_activity("remote_request")
        except Exception:
            pass

        command = data.get("command")
        request_id = data.get("request_id")
        logger.info("Remote control command received: %s, request_id=%s", command, request_id)

        # Fast path: never queue lightweight reads behind screenshot streaming or mouse input.
        if command == "api_relay":
            self._dispatch_api_relay(data)
            return
        if command == "list_screens":
            self._dispatch_list_screens(data)
            return
        if command == "screenshot_stream":
            self._dispatch_screenshot_stream(data)
            return
        if command in ("webrtc_offer", "webrtc_close", "webrtc_sfu_start", "webrtc_sfu_stop", "set_active_screen"):
            self._dispatch_webrtc(data)
            return
        if command in ("webrtc_data_offer", "webrtc_data_close"):
            self._dispatch_webrtc_data(data)
            return
        if command == "resume_events":
            self._dispatch_resume_events(data)
            return
        if command == "e2ee_hello":
            self._dispatch_e2ee_hello(data)
            return
        if command == "remote_presence":
            from distr.core.signals import get_agent_event_queue
            queue = get_agent_event_queue()
            payload = data.get("data")
            turn = payload.get("turn_signal") if isinstance(payload, dict) else None
            if queue is not None and isinstance(turn, dict) and turn.get("kind") in {"capture", "playback"} and isinstance(turn.get("active"), bool):
                queue.put(("remote_turn_signal", {"kind": turn["kind"], "active": turn["active"]}), block=False)
            try:
                from distr.core.notification_routing import record_surface_activity

                record_surface_activity("remote")
            except Exception:
                pass
            self._send_websocket_message(
                {
                    "type": "remote_control_response",
                    "command": "remote_presence",
                    "request_id": request_id,
                    "data": {"success": True},
                }
            )
            return

        # Serialize mouse/keyboard commands to prevent race conditions.
        with self._remote_control_lock:
            try:
                command_data = data.get("data", {})
                take_screenshot = bool(command_data.get("take_screenshot", True))

                if command == "remote_audio_stop":
                    audio_request_id = str(command_data.get("request_id") or request_id or "")
                    if not hasattr(self, "_cancelled_remote_audio_requests"):
                        self._cancelled_remote_audio_requests = set()
                    if audio_request_id:
                        self._cancelled_remote_audio_requests.add(audio_request_id)
                        if len(self._cancelled_remote_audio_requests) > 100:
                            self._cancelled_remote_audio_requests = set(
                                list(self._cancelled_remote_audio_requests)[-50:]
                            )
                    if audio_request_id:
                        pending_queue = list(
                            getattr(self, "_pending_remote_agent_responses", []) or []
                        )
                        if pending_queue:
                            pending_queue = [
                                item
                                for item in pending_queue
                                if str((item or {}).get("request_id") or "") != audio_request_id
                            ]
                            self._pending_remote_agent_responses = pending_queue
                            self._pending_remote_agent_response = (
                                pending_queue[-1] if pending_queue else None
                            )
                        else:
                            pending = getattr(self, "_pending_remote_agent_response", None) or {}
                            if pending.get("request_id") == audio_request_id:
                                self._pending_remote_agent_response = None
                    self._send_websocket_message(
                        {
                            "type": "remote_control_response",
                            "command": "remote_audio_stop",
                            "request_id": request_id,
                            "data": {"success": True, "audio_request_id": audio_request_id},
                        }
                    )

                elif command == "remote_mic_audio":
                    audio_b64 = str(command_data.get("audio_data") or "")
                    mime_type = str(command_data.get("mime_type") or "audio/webm")
                    auto_switch_input = bool(command_data.get("auto_switch_input", True))
                    play_over_speakers = bool(command_data.get("play_over_speakers", False))
                    from distr.core.audio.virtual_mic import play_remote_mic_audio

                    ok, detail = play_remote_mic_audio(
                        audio_b64,
                        mime_type=mime_type,
                        auto_switch_input=auto_switch_input,
                        play_over_speakers=play_over_speakers,
                    )
                    self._send_websocket_message(
                        {
                            "type": "remote_control_response",
                            "command": "remote_mic_audio",
                            "request_id": request_id,
                            "data": {
                                "success": ok,
                                "device": detail if ok else "",
                                "error": "" if ok else detail,
                            },
                        }
                    )

                elif command == "remote_agent_interrupt":
                    # The user pressed PTT while a previous remote turn was still
                    # running. Cancel LLM/TTS first so the next transcribe_file
                    # command is not stuck behind obsolete work.
                    interrupted_request_id = str(
                        command_data.get("request_id") or ""
                    )
                    pending_queue = list(
                        getattr(self, "_pending_remote_agent_responses", []) or []
                    )
                    if interrupted_request_id:
                        pending_queue = [
                            item
                            for item in pending_queue
                            if str((item or {}).get("request_id") or "")
                            != interrupted_request_id
                        ]
                    else:
                        pending_queue = []
                    self._pending_remote_agent_responses = pending_queue
                    self._pending_remote_agent_response = (
                        pending_queue[-1] if pending_queue else None
                    )

                    from PySide6.QtWidgets import QApplication

                    app = QApplication.instance()
                    if not app or not hasattr(app, "agent_command_queue"):
                        self._send_websocket_message(
                            {
                                "type": "remote_control_response",
                                "command": "remote_agent_interrupt",
                                "request_id": request_id,
                                "error": "Agent not available",
                                "data": {
                                    "interrupted_request_id": interrupted_request_id
                                },
                            }
                        )
                    else:
                        app.agent_command_queue.put(
                            ("interrupt_tts", {}), block=False
                        )
                        self._send_websocket_message(
                            {
                                "type": "remote_control_response",
                                "command": "remote_agent_interrupt",
                                "request_id": request_id,
                                "data": {
                                    "success": True,
                                    "interrupted_request_id": interrupted_request_id,
                                },
                            }
                        )

                elif command == "screenshot":
                    # Capture screenshot of specific screen
                    screen_number = command_data.get("screen_number", 1)

                    # Get channel ID
                    channel = self._get_chat_id() or self.telegram_user_id
                    if not channel:
                        error_msg = "Channel ID not available (chat_id or telegram_user_id required)"
                        self._send_websocket_message(
                            {
                                "type": "remote_control_response",
                                "command": "screenshot",
                                "request_id": request_id,
                                "error": error_msg,
                                "data": {"screen_number": screen_number},
                            }
                        )
                        return

                    # Capture and upload
                    screenshot_data = self._capture_screen_screenshot(screen_number)
                    if "error" in screenshot_data:
                        self._send_websocket_message(
                            {
                                "type": "remote_control_response",
                                "command": "screenshot",
                                "request_id": request_id,
                                "error": screenshot_data.get("error"),
                                "data": {"screen_number": screen_number},
                            }
                        )
                    else:
                        # POST screenshot to server
                        post_result = self._post_screenshot_to_server(
                            channel=str(channel),
                            screen_number=screen_number,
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

                        if "error" in post_result:
                            self._send_websocket_message(
                                {
                                    "type": "remote_control_response",
                                    "command": "screenshot",
                                    "request_id": request_id,
                                    "error": post_result.get("error"),
                                    "data": {"screen_number": screen_number},
                                }
                            )
                        else:
                            # Get screen info for response
                            screens_info = self._get_screens_list()
                            screen_info = None
                            for screen in screens_info:
                                if screen.get("screen_number") == screen_number:
                                    screen_info = screen
                                    break

                            # Success - include all required fields per reference
                            response_data = {
                                "screen_number": screen_number,
                                "screen_name": screen_info.get(
                                    "screen_name", f"Screen {screen_number}"
                                )
                                if screen_info
                                else f"Screen {screen_number}",
                                "geometry": screen_info.get("geometry", {})
                                if screen_info
                                else {},
                                "format": screenshot_data.get("format", "jpeg"),
                                "filename": post_result.get("filename"),
                                "size": post_result.get("size"),
                            }
                            self._send_websocket_message(
                                {
                                    "type": "remote_control_response",
                                    "command": "screenshot",
                                    "request_id": request_id,
                                    "data": response_data,
                                }
                            )

                elif command == "set_mouse_position":
                    x = command_data.get("x")
                    y = command_data.get("y")
                    screen_number = command_data.get("screen_number")
                    button = self._normalize_mouse_button(command_data.get("button", "left"))

                    logger.info(
                        f"set_mouse_position received: x={x}, y={y}, screen={screen_number}"
                    )

                    # Validate required fields per specification
                    if x is None or y is None:
                        self._send_websocket_message(
                            {
                                "type": "remote_control_response",
                                "command": "set_mouse_position",
                                "request_id": request_id,
                                "error": "Missing x or y coordinates",
                                "data": {},
                            }
                        )
                        return

                    if screen_number is None:
                        self._send_websocket_message(
                            {
                                "type": "remote_control_response",
                                "command": "set_mouse_position",
                                "request_id": request_id,
                                "error": "Missing screen_number (required)",
                                "data": {},
                            }
                        )
                        return

                    # Coordinates are absolute - use them directly
                    success = self._set_mouse_position(
                        x,
                        y,
                        screen_number=screen_number,
                        button=button,
                        take_screenshot=take_screenshot,
                    )
                    self._send_websocket_message(
                        {
                            "type": "remote_control_response",
                            "command": "set_mouse_position",
                            "request_id": request_id,
                            "data": {"success": success, "x": x, "y": y},
                        }
                    )

                elif command == "mouse_down":
                    self._last_remote_input_ts = time.monotonic()
                    # Press and hold mouse button at optional x,y (or current position)
                    x = command_data.get("x")
                    y = command_data.get("y")
                    screen_number = command_data.get("screen_number")
                    button = self._normalize_mouse_button(command_data.get("button", "left"))
                    instant = bool(command_data.get("instant"))
                    try:
                        held = getattr(self, "_webrtc_button_held", None)
                        if held:
                            if platform.system() == "Darwin":
                                self._webrtc_mac_mouse("up", held)
                            elif pyautogui:
                                pyautogui.mouseUp(button=held)
                            self._webrtc_button_held = None
                        if x is not None and y is not None and screen_number is not None:
                            self._move_mouse_to(
                                x, y, screen_number, instant=instant
                            )
                        if instant and platform.system() == "Darwin":
                            self._webrtc_mac_mouse("down", button)
                            self._webrtc_button_held = button
                        elif pyautogui:
                            pyautogui.mouseDown(button=button)
                        self._send_websocket_message({
                            "type": "remote_control_response", "command": "mouse_down",
                            "request_id": request_id, "data": {"success": True},
                        })
                    except Exception as e:
                        self._send_websocket_message({
                            "type": "remote_control_response", "command": "mouse_down",
                            "request_id": request_id, "error": str(e), "data": {},
                        })

                elif command == "mouse_up":
                    self._last_remote_input_ts = time.monotonic()
                    # Release mouse button
                    button = self._normalize_mouse_button(command_data.get("button", "left"))
                    try:
                        if (bool(command_data.get("instant")) or getattr(self, "_webrtc_button_held", None)) and platform.system() == "Darwin":
                            self._webrtc_mac_mouse("up", button)
                            self._webrtc_button_held = None
                        elif pyautogui:
                            pyautogui.mouseUp(button=button)
                        self._send_websocket_message({
                            "type": "remote_control_response", "command": "mouse_up",
                            "request_id": request_id, "data": {"success": True},
                        })
                    except Exception as e:
                        self._send_websocket_message({
                            "type": "remote_control_response", "command": "mouse_up",
                            "request_id": request_id, "error": str(e), "data": {},
                        })

                elif command == "mouse_move":
                    self._last_remote_input_ts = time.monotonic()
                    # Move mouse to absolute x,y without clicking (for drag operations)
                    x = command_data.get("x")
                    y = command_data.get("y")
                    screen_number = command_data.get("screen_number")
                    if x is not None and y is not None and screen_number is not None:
                        try:
                            held = getattr(self, "_webrtc_button_held", None)
                            if held and platform.system() == "Darwin":
                                self._webrtc_mac_mouse("drag", held, x, y, screen_number)
                            else:
                                self._move_mouse_to(
                                    x, y, screen_number, instant=bool(command_data.get("instant"))
                                )
                            if not command_data.get("no_ack"):
                                self._send_websocket_message({
                                    "type": "remote_control_response", "command": "mouse_move",
                                    "request_id": request_id, "data": {"success": True},
                                })
                        except Exception as e:
                            self._send_websocket_message({
                                "type": "remote_control_response", "command": "mouse_move",
                                "request_id": request_id, "error": str(e), "data": {},
                            })

                elif command == "scroll":
                    self._last_remote_input_ts = time.monotonic()
                    try:
                        dx = int(command_data.get("dx") or 0)
                        dy = int(command_data.get("dy") or 0)
                        self._webrtc_scroll(dx, dy)
                        if not command_data.get("no_ack"):
                            self._send_websocket_message({
                                "type": "remote_control_response", "command": "scroll",
                                "request_id": request_id, "data": {"success": True},
                            })
                    except Exception as e:
                        self._send_websocket_message({
                            "type": "remote_control_response", "command": "scroll",
                            "request_id": request_id, "error": str(e), "data": {},
                        })

                elif command == "right_click":
                    x = command_data.get("x")
                    y = command_data.get("y")
                    screen_number = command_data.get("screen_number")

                    if x is not None and y is not None:
                        success = self._set_mouse_position(
                            x,
                            y,
                            screen_number=screen_number,
                            button="right",
                            take_screenshot=take_screenshot,
                        )
                        self._send_websocket_message(
                            {
                                "type": "remote_control_response",
                                "command": "right_click",
                                "request_id": request_id,
                                "data": {"success": success},
                            }
                        )
                    else:
                        # Right click current pos
                        try:
                            if platform.system() == "Darwin" and self._mac_quartz_mouse_click("right"):
                                pass
                            elif pyautogui:
                                pyautogui.rightClick()
                            # Take screenshot
                            screens_info = self._get_screens_list()
                            # Logic simplified for brevity - assumes current screen capture logic if needed
                            # For now just strictly obey command
                            self._send_websocket_message(
                                {
                                    "type": "remote_control_response",
                                    "command": "right_click",
                                    "request_id": request_id,
                                    "data": {"success": True},
                                }
                            )
                        except ImportError:
                            self._send_websocket_message(
                                {
                                    "type": "remote_control_response",
                                    "command": "right_click",
                                    "request_id": request_id,
                                    "error": "pyautogui not available",
                                    "data": {},
                                }
                            )

                elif command == "left_click":
                    # Left click at current cursor position (no coordinates needed)
                    try:
                        if platform.system() == "Darwin" and self._mac_quartz_mouse_click("left"):
                            pass
                        elif pyautogui:
                            pyautogui.click(button="left")
                        if take_screenshot:
                            # Take screenshot after click
                            try:
                                time.sleep(0.15)
                                from distr.core.screen_utils import (
                                    get_current_mouse_screen_simple,
                                )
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
                                logger.error(f"Error taking screenshot after left click: {e}")
                        self._send_websocket_message(
                            {
                                "type": "remote_control_response",
                                "command": "left_click",
                                "request_id": request_id,
                                "data": {"success": True},
                            }
                        )
                    except ImportError:
                        self._send_websocket_message(
                            {
                                "type": "remote_control_response",
                                "command": "left_click",
                                "request_id": request_id,
                                "error": "pyautogui not available",
                                "data": {},
                            }
                        )
                    except Exception as e:
                        logger.error(f"Error performing left click: {e}")
                        self._send_websocket_message(
                            {
                                "type": "remote_control_response",
                                "command": "left_click",
                                "request_id": request_id,
                                "error": f"Failed to perform left click: {str(e)}",
                                "data": {},
                            }
                        )

                elif command == "double_click":
                    x = command_data.get("x")
                    y = command_data.get("y")
                    screen_number = command_data.get("screen_number")

                    if x is not None and y is not None:
                        success = self._double_click(
                            x, y, screen_number=screen_number, take_screenshot=take_screenshot
                        )
                        self._send_websocket_message(
                            {
                                "type": "remote_control_response",
                                "command": "double_click",
                                "request_id": request_id,
                                "data": {"success": success},
                            }
                        )
                    else:
                        # Double click current pos
                        try:
                            if pyautogui:
                                pyautogui.doubleClick()
                            success = True
                            # Take screenshot after double click
                            if success and take_screenshot:
                                try:
                                    time.sleep(0.2)
                                    from distr.core.screen_utils import (
                                        get_current_mouse_screen_simple,
                                    )

                                    screen_info = get_current_mouse_screen_simple()
                                    if screen_info and "screen_number" in screen_info:
                                        target_screen_number = screen_info[
                                            "screen_number"
                                        ]
                                        screenshot_data = (
                                            self._capture_screen_screenshot(
                                                target_screen_number, draw_cursor=True
                                            )
                                        )
                                        if "error" not in screenshot_data:
                                            channel = (
                                                self._get_chat_id()
                                                or self.telegram_user_id
                                            )
                                            if channel:
                                                self._post_screenshot_to_server(
                                                    channel=str(channel),
                                                    screen_number=target_screen_number,
                                                    image_data=screenshot_data.get(
                                                        "image_data"
                                                    ),
                                                    image_format=screenshot_data.get(
                                                        "format", "webp"
                                                    ),
                                                )
                                except Exception as e:
                                    logger.error(
                                        f"Error taking screenshot after double click: {e}"
                                    )
                            self._send_websocket_message(
                                {
                                    "type": "remote_control_response",
                                    "command": "double_click",
                                    "request_id": request_id,
                                    "data": {"success": success},
                                }
                            )
                        except ImportError:
                            self._send_websocket_message(
                                {
                                    "type": "remote_control_response",
                                    "command": "double_click",
                                    "request_id": request_id,
                                    "error": "pyautogui not available",
                                    "data": {},
                                }
                            )
                        except Exception as e:
                            logger.error(f"Error performing double click: {e}")
                            self._send_websocket_message(
                                {
                                    "type": "remote_control_response",
                                    "command": "double_click",
                                    "request_id": request_id,
                                    "error": f"Failed to perform double click: {str(e)}",
                                    "data": {},
                                }
                            )

                elif command == "type_text":
                    text_to_type = command_data.get("text", "")
                    if text_to_type:
                        block_reason = self._get_type_text_block_reason(
                            text=text_to_type, command_data=command_data
                        )
                        if block_reason:
                            logger.warning(
                                "Blocked type_text command request_id=%s: %s",
                                request_id,
                                block_reason,
                            )
                            self._send_websocket_message(
                                {
                                    "type": "remote_control_response",
                                    "command": "type_text",
                                    "request_id": request_id,
                                    "error": block_reason,
                                    "data": {},
                                }
                            )
                            return
                        press_enter = bool(command_data.get("press_enter", True))
                        success = self._type_text_quick(
                            text_to_type,
                            take_screenshot=take_screenshot,
                            dictation=bool(command_data.get("dictation")),
                            press_enter=press_enter,
                        )
                        response = {
                            "type": "remote_control_response",
                            "command": "type_text",
                            "request_id": request_id,
                            "data": {
                                "success": bool(success),
                                "text_length": len(text_to_type),
                                "status": "submitted" if success and press_enter else (
                                    "typed" if success else "failed"
                                ),
                                "typed": bool(success),
                                "submitted": bool(success and press_enter),
                                "press_enter": press_enter,
                            },
                        }
                        if not success:
                            response["error"] = "Keyboard text insertion failed"
                        self._send_websocket_message(response)
                    else:
                        self._send_websocket_message(
                            {
                                "type": "remote_control_response",
                                "command": "type_text",
                                "request_id": request_id,
                                "error": "Missing text parameter",
                                "data": {},
                            }
                        )

                elif command == "paste_text":
                    text_to_paste = command_data.get("text", "")
                    if text_to_paste:
                        success = self._paste_text_quick(
                            str(text_to_paste), take_screenshot=take_screenshot
                        )
                        self._send_websocket_message(
                            {
                                "type": "remote_control_response",
                                "command": "paste_text",
                                "request_id": request_id,
                                "data": {
                                    "success": success,
                                    "text_length": len(str(text_to_paste)),
                                },
                            }
                        )
                    else:
                        self._send_websocket_message(
                            {
                                "type": "remote_control_response",
                                "command": "paste_text",
                                "request_id": request_id,
                                "error": "Missing text parameter",
                                "data": {},
                            }
                        )

                elif command == "key_up":
                    success = self._press_key("up", take_screenshot=take_screenshot)
                    self._send_websocket_message(
                        {
                            "type": "remote_control_response",
                            "command": "key_up",
                            "request_id": request_id,
                            "data": {"success": success},
                        }
                    )

                elif command == "key_down":
                    success = self._press_key("down", take_screenshot=take_screenshot)
                    self._send_websocket_message(
                        {
                            "type": "remote_control_response",
                            "command": "key_down",
                            "request_id": request_id,
                            "data": {"success": success},
                        }
                    )

                elif command == "key_left":
                    success = self._press_key("left", take_screenshot=take_screenshot)
                    self._send_websocket_message(
                        {
                            "type": "remote_control_response",
                            "command": "key_left",
                            "request_id": request_id,
                            "data": {"success": success},
                        }
                    )

                elif command == "key_right":
                    success = self._press_key("right", take_screenshot=take_screenshot)
                    self._send_websocket_message(
                        {
                            "type": "remote_control_response",
                            "command": "key_right",
                            "request_id": request_id,
                            "data": {"success": success},
                        }
                    )

                elif command == "key_delete":
                    success = self._press_key("delete", take_screenshot=take_screenshot)
                    self._send_websocket_message(
                        {
                            "type": "remote_control_response",
                            "command": "key_delete",
                            "request_id": request_id,
                            "data": {"success": success},
                        }
                    )

                elif command == "key_home":
                    success = self._press_key("home", take_screenshot=take_screenshot)
                    self._send_websocket_message(
                        {
                            "type": "remote_control_response",
                            "command": "key_home",
                            "request_id": request_id,
                            "data": {"success": success},
                        }
                    )

                elif command == "key_end":
                    success = self._press_key("end", take_screenshot=take_screenshot)
                    self._send_websocket_message(
                        {
                            "type": "remote_control_response",
                            "command": "key_end",
                            "request_id": request_id,
                            "data": {"success": success},
                        }
                    )

                elif command == "key_combo":
                    raw_keys = command_data.get("keys")
                    keys = [
                        str(k).strip().lower()
                        for k in (raw_keys if isinstance(raw_keys, list) else [])
                        if isinstance(k, str) and 1 <= len(k.strip()) <= 16
                    ]
                    if keys:
                        success = self._press_key_combination(
                            keys, take_screenshot=take_screenshot
                        )
                    else:
                        success = False
                    resp_data = {"success": success}
                    if success and command_data.get("sync_clipboard") and keys and keys[-1] in ("c", "x"):
                        time.sleep(0.05)
                        resp_data["clipboard_text"] = self._get_remote_clipboard_text()
                    self._send_websocket_message(
                        {
                            "type": "remote_control_response",
                            "command": "key_combo",
                            "request_id": request_id,
                            "data": resp_data,
                        }
                    )

                elif command == "key_enter":
                    success = self._press_key("enter", take_screenshot=take_screenshot)
                    self._send_websocket_message(
                        {
                            "type": "remote_control_response",
                            "command": "key_enter",
                            "request_id": request_id,
                            "data": {"success": success},
                        }
                    )

                elif command == "key_space":
                    success = self._press_key("space", take_screenshot=take_screenshot)
                    self._send_websocket_message(
                        {
                            "type": "remote_control_response",
                            "command": "key_space",
                            "request_id": request_id,
                            "data": {"success": success},
                        }
                    )

                elif command == "key_tab":
                    success = self._press_key("tab", take_screenshot=take_screenshot)
                    self._send_websocket_message(
                        {
                            "type": "remote_control_response",
                            "command": "key_tab",
                            "request_id": request_id,
                            "data": {"success": success},
                        }
                    )

                elif command == "key_backspace":
                    success = self._press_key("backspace", take_screenshot=take_screenshot)
                    self._send_websocket_message(
                        {
                            "type": "remote_control_response",
                            "command": "key_backspace",
                            "request_id": request_id,
                            "data": {"success": success},
                        }
                    )

                elif command == "key_escape":
                    success = self._press_key("escape", take_screenshot=take_screenshot)
                    self._send_websocket_message(
                        {
                            "type": "remote_control_response",
                            "command": "key_escape",
                            "request_id": request_id,
                            "data": {"success": success},
                        }
                    )

                elif command == "key_page_up":
                    success = self._press_key("pageup", take_screenshot=take_screenshot)
                    self._send_websocket_message(
                        {
                            "type": "remote_control_response",
                            "command": "key_page_up",
                            "request_id": request_id,
                            "data": {"success": success},
                        }
                    )

                elif command == "key_page_down":
                    success = self._press_key("pagedown", take_screenshot=take_screenshot)
                    self._send_websocket_message(
                        {
                            "type": "remote_control_response",
                            "command": "key_page_down",
                            "request_id": request_id,
                            "data": {"success": success},
                        }
                    )

                elif command == "key_break":
                    # Control + C (break/interrupt in terminal)
                    success = self._press_key_combination(
                        ["ctrl", "c"], take_screenshot=take_screenshot
                    )
                    self._send_websocket_message(
                        {
                            "type": "remote_control_response",
                            "command": "key_break",
                            "request_id": request_id,
                            "data": {"success": success},
                        }
                    )

                elif command == "key_swap_window":
                    # Command + ~ (macOS) or Alt + Tab (Windows/Linux) — switch windows
                    if platform.system() == "Darwin":
                        success = self._press_key_combination(
                            ["command", "`"], take_screenshot=take_screenshot
                        )
                    else:
                        success = self._press_key_combination(
                            ["alt", "tab"], take_screenshot=take_screenshot
                        )
                    self._send_websocket_message(
                        {
                            "type": "remote_control_response",
                            "command": "key_swap_window",
                            "request_id": request_id,
                            "data": {"success": success},
                        }
                    )

                elif command == "key_minimize":
                    if platform.system() == "Darwin":
                        success = self._press_key_combination(["command", "m"], take_screenshot=take_screenshot)
                    else:
                        success = self._press_key_combination(["win", "down"], take_screenshot=take_screenshot)
                    self._send_websocket_message({
                        "type": "remote_control_response", "command": "key_minimize",
                        "request_id": request_id, "data": {"success": success},
                    })

                elif command == "key_maximize":
                    if platform.system() == "Darwin":
                        success = self._press_key_combination(["ctrl", "command", "f"], take_screenshot=take_screenshot)
                    else:
                        success = self._press_key_combination(["win", "up"], take_screenshot=take_screenshot)
                    self._send_websocket_message({
                        "type": "remote_control_response", "command": "key_maximize",
                        "request_id": request_id, "data": {"success": success},
                    })

                elif command == "key_close_window":
                    if platform.system() == "Darwin":
                        success = self._press_key_combination(["command", "w"], take_screenshot=take_screenshot)
                    else:
                        success = self._press_key_combination(["ctrl", "w"], take_screenshot=take_screenshot)
                    self._send_websocket_message({
                        "type": "remote_control_response", "command": "key_close_window",
                        "request_id": request_id, "data": {"success": success},
                    })

                elif command == "key_select_all":
                    # Control + A (or Command + A on macOS) - Select all
                    if platform.system() == "Darwin":
                        # Use Command on macOS for standard shortcuts
                        success = self._press_key_combination(
                            ["command", "a"], take_screenshot=take_screenshot
                        )
                    else:
                        # Use Control on Windows/Linux
                        success = self._press_key_combination(
                            ["ctrl", "a"], take_screenshot=take_screenshot
                        )
                    self._send_websocket_message(
                        {
                            "type": "remote_control_response",
                            "command": "key_select_all",
                            "request_id": request_id,
                            "data": {"success": success},
                        }
                    )

                elif command == "key_copy":
                    # Control + C (or Command + C on macOS) - Copy
                    if platform.system() == "Darwin":
                        success = self._press_key_combination(
                            ["command", "c"], take_screenshot=take_screenshot
                        )
                    else:
                        success = self._press_key_combination(
                            ["ctrl", "c"], take_screenshot=take_screenshot
                        )
                    resp_data = {"success": success}
                    if success and command_data.get("sync_clipboard"):
                        time.sleep(0.05)
                        resp_data["clipboard_text"] = self._get_remote_clipboard_text()
                    self._send_websocket_message(
                        {
                            "type": "remote_control_response",
                            "command": "key_copy",
                            "request_id": request_id,
                            "data": resp_data,
                        }
                    )

                elif command == "set_clipboard":
                    clip_text = command_data.get("text")
                    if clip_text is None:
                        clip_text = ""
                    success = self._set_remote_clipboard_text(str(clip_text))
                    if not command_data.get("no_ack"):
                        self._send_websocket_message(
                            {
                                "type": "remote_control_response",
                                "command": "set_clipboard",
                                "request_id": request_id,
                                "data": {"success": bool(success)},
                            }
                        )

                elif command == "get_clipboard":
                    clip_text = self._get_remote_clipboard_text()
                    self._send_websocket_message(
                        {
                            "type": "remote_control_response",
                            "command": "get_clipboard",
                            "request_id": request_id,
                            "data": {"success": True, "clipboard_text": clip_text},
                        }
                    )

                elif command == "key_paste":
                    # Control + V (or Command + V on macOS) - Paste
                    if platform.system() == "Darwin":
                        # Use Command on macOS for standard shortcuts
                        success = self._press_key_combination(
                            ["command", "v"], take_screenshot=take_screenshot
                        )
                    else:
                        # Use Control on Windows/Linux
                        success = self._press_key_combination(
                            ["ctrl", "v"], take_screenshot=take_screenshot
                        )
                    self._send_websocket_message(
                        {
                            "type": "remote_control_response",
                            "command": "key_paste",
                            "request_id": request_id,
                            "data": {"success": success},
                        }
                    )

                elif command == "instruction":
                    # Send instruction to agent as if it came from Telegram
                    instruction_text = command_data.get("text", "")
                    if not instruction_text:
                        self._send_websocket_message(
                            {
                                "type": "remote_control_response",
                                "command": "instruction",
                                "request_id": request_id,
                                "error": "Missing required field: text",
                                "data": {},
                            }
                        )
                    else:
                        try:
                            from distr.core.integrations.bus import (
                                get_integration_message_bus,
                            )

                            # Remote-app voice/text instructions should follow the
                            # remote return path (no local desktop player window).
                            # Treat as Telegram-originated and force text-format
                            # response so the remote app can handle TTS playback.
                            self._mark_remote_agent_response_context(
                                request_id=request_id,
                                source_command="instruction",
                                mode="command",
                            )
                            accepted = get_integration_message_bus().deliver_remote_user_input(
                                text=str(instruction_text),
                                image_path=None,
                                request_id=request_id,
                                speak=False,
                                input_type="text",
                                allow_queue=False,
                            )
                            if accepted is False:
                                self._discard_remote_agent_response_context(request_id)
                                raise RuntimeError("Agent input handoff failed")
                            logger.info(
                                f"Forwarded instruction to agent via message bus: '{instruction_text[:50]}...'"
                            )
                            self._send_websocket_message(
                                {
                                    "type": "remote_control_response",
                                    "command": "instruction",
                                    "request_id": request_id,
                                    "data": {
                                        "success": True,
                                        "message": "Instruction forwarded to agent",
                                    },
                                }
                            )
                        except Exception as e:
                            logger.error(
                                f"Failed to forward instruction to agent: {e}",
                                exc_info=True,
                            )
                            self._send_websocket_message(
                                {
                                    "type": "remote_control_response",
                                    "command": "instruction",
                                    "request_id": request_id,
                                    "error": f"Failed to forward instruction: {str(e)}",
                                    "data": {},
                                }
                            )

                elif command == "file_download":
                    # Stream a file from desktop to server as binary WS chunks
                    # Server will forward these to the phone as HTTP response
                    import os
                    file_path = command_data.get("path", "")
                    home = os.path.realpath(os.path.expanduser("~"))
                    try:
                        real = os.path.realpath(file_path)
                        if real != home and not real.startswith(home + os.sep):
                            raise PermissionError("Path outside home directory")
                        if not os.path.isfile(real):
                            raise FileNotFoundError(f"Not a file: {real}")
                        file_size = os.path.getsize(real)
                        file_name = os.path.basename(real)
                        # Send metadata first as JSON
                        self._send_websocket_message({
                            "type": "remote_control_response",
                            "command": "file_download",
                            "request_id": request_id,
                            "data": {"name": file_name, "size": file_size, "status": "starting"},
                        })
                        # Stream file as binary chunks
                        # Binary frame format: [4 bytes "FILE"] [request_id as null-terminated string] [chunk data]
                        CHUNK_SIZE = 128 * 1024  # 128KB chunks to reduce socket monopolization
                        rid_bytes = request_id.encode("utf-8") + b"\x00"
                        with open(real, "rb") as f:
                            while True:
                                chunk = f.read(CHUNK_SIZE)
                                if not chunk:
                                    break
                                frame = b"FILE" + rid_bytes + chunk
                                self._send_websocket_binary(frame)
                                # Yield between chunks so control commands can be processed promptly.
                                time.sleep(0.005)
                        # Send completion marker
                        self._send_websocket_message({
                            "type": "remote_control_response",
                            "command": "file_download",
                            "request_id": request_id,
                            "data": {"status": "complete", "name": file_name, "size": file_size},
                        })
                    except Exception as e:
                        logger.error(f"File download error: {e}", exc_info=True)
                        self._send_websocket_message({
                            "type": "remote_control_response",
                            "command": "file_download",
                            "request_id": request_id,
                            "error": str(e), "data": {},
                        })

                elif command == "file_upload_init":
                    # Prepare to receive a file upload from server
                    # Server will send binary chunks, desktop writes them to disk
                    import os
                    directory = command_data.get("directory", "")
                    filename = command_data.get("filename", "")
                    file_size = command_data.get("size", 0)
                    home = os.path.realpath(os.path.expanduser("~"))
                    try:
                        real_dir = os.path.realpath(directory)
                        if real_dir != home and not real_dir.startswith(home + os.sep):
                            raise PermissionError("Directory outside home")
                        if not os.path.isdir(real_dir):
                            raise FileNotFoundError(f"Not a directory: {real_dir}")
                        safe_name = os.path.basename(filename)
                        dest = os.path.join(real_dir, safe_name)
                        # Store upload state
                        if not hasattr(self, '_pending_uploads'):
                            self._pending_uploads = {}
                        self._pending_uploads[request_id] = {
                            "path": dest, "size": file_size, "received": 0,
                            "file": open(dest, "wb"),
                        }
                        self._send_websocket_message({
                            "type": "remote_control_response",
                            "command": "file_upload_init",
                            "request_id": request_id,
                            "data": {"status": "ready", "path": dest},
                        })
                    except Exception as e:
                        logger.error(f"File upload init error: {e}", exc_info=True)
                        self._send_websocket_message({
                            "type": "remote_control_response",
                            "command": "file_upload_init",
                            "request_id": request_id,
                            "error": str(e), "data": {},
                        })

                elif command == "voice_text_input":
                    # Text input from remote UI modal (tap on voice button)
                    # No transcription needed — just route the text
                    text = command_data.get("text", "").strip()
                    mode = command_data.get("mode", "dictate")
                    press_enter = bool(command_data.get("press_enter", True))
                    if not text:
                        self._send_websocket_message({
                            "type": "remote_control_response", "command": "voice_text_input",
                            "request_id": request_id, "error": "No text", "data": {"mode": mode},
                        })
                    else:
                        if mode == "command":
                            from distr.core.integrations.bus import (
                                get_integration_message_bus,
                            )

                            self._mark_remote_agent_response_context(
                                request_id=request_id,
                                source_command="voice_text_input",
                                mode=mode,
                                press_enter=press_enter,
                            )
                            accepted = get_integration_message_bus().deliver_remote_user_input(
                                text=str(text),
                                image_path=None,
                                request_id=request_id,
                                speak=False,
                                input_type="text",
                                allow_queue=False,
                            )
                            if accepted is False:
                                self._discard_remote_agent_response_context(request_id)
                                raise RuntimeError("Agent input handoff failed")
                            status = "submitted_to_agent"
                            typed = False
                            submitted = True
                        elif mode == "dictate":
                            typed_result = self._type_text_quick(
                                text,
                                dictation=True,
                                press_enter=press_enter,
                            )
                            if typed_result is False:
                                self._send_websocket_message({
                                    "type": "remote_control_response",
                                    "command": "voice_text_input",
                                    "request_id": request_id,
                                    "error": "Keyboard text insertion failed",
                                    "data": {
                                        "text": text,
                                        "mode": mode,
                                        "status": "failed",
                                        "typed": False,
                                        "submitted": False,
                                        "press_enter": press_enter,
                                    },
                                })
                                return
                            status = "submitted" if press_enter else "typed"
                            typed = True
                            submitted = press_enter
                        else:
                            self._send_websocket_message({
                                "type": "remote_control_response",
                                "command": "voice_text_input",
                                "request_id": request_id,
                                "error": f"Unknown voice input mode: {mode}",
                                "data": {"mode": mode, "status": "failed"},
                            })
                            return
                        self._send_websocket_message({
                            "type": "remote_control_response", "command": "voice_text_input",
                            "request_id": request_id,
                            "data": {
                                "text": text,
                                "mode": mode,
                                "status": status,
                                "typed": typed,
                                "submitted": submitted,
                                "press_enter": press_enter,
                            },
                        })

                elif command == "voice_transcribe":
                    # Voice transcription from remote UI — save audio, send to agent's loaded STT
                    import base64 as _b64
                    import tempfile
                    import uuid
                    import threading

                    audio_b64 = command_data.get("audio_data", "")
                    mime_type = command_data.get("mime_type", "audio/webm")
                    mode = command_data.get("mode", "dictate")

                    if not audio_b64:
                        self._send_websocket_message({
                            "type": "remote_control_response", "command": "voice_transcribe",
                            "request_id": request_id, "error": "No audio data", "data": {"mode": mode},
                        })
                    else:
                        def _do_voice_transcribe():
                            try:
                                audio_bytes = _b64.b64decode(audio_b64)

                                # Preserve the original compressed format when we can.
                                ext = self._remote_voice_temp_extension(mime_type)

                                # Save to temp file
                                tmp = tempfile.NamedTemporaryFile(suffix=ext, delete=False)
                                tmp.write(audio_bytes)
                                tmp.close()
                                audio_path = tmp.name

                                # Keep network uploads compact, but normalize browser-recorded
                                # containers back to mono 16 kHz WAV for the desktop STT stack.
                                if self._remote_voice_needs_wav_normalization(audio_path, mime_type):
                                    wav_path = audio_path + ".wav"
                                    try:
                                        import subprocess

                                        result = subprocess.run(
                                            ["ffmpeg", "-y", "-i", audio_path, "-ar", "16000", "-ac", "1", wav_path],
                                            capture_output=True,
                                            timeout=10,
                                        )
                                        if result.returncode == 0:
                                            import os

                                            os.unlink(audio_path)
                                            audio_path = wav_path
                                        else:
                                            logger.warning(
                                                "ffmpeg conversion failed (rc=%d), using original",
                                                result.returncode,
                                            )
                                    except FileNotFoundError:
                                        logger.warning("ffmpeg not found, using original audio file")
                                    except Exception as e:
                                        logger.warning("ffmpeg error: %s, using original", e)

                                # Send to agent's STT via command queue
                                from PySide6.QtWidgets import QApplication
                                app = QApplication.instance()
                                if not app or not hasattr(app, "agent_command_queue"):
                                    self._send_websocket_message({
                                        "type": "remote_control_response", "command": "voice_transcribe",
                                        "request_id": request_id, "error": "Agent not available", "data": {"mode": mode},
                                    })
                                    return

                                voice_req_id = str(uuid.uuid4())

                                # Register callback for this transcription result
                                import threading as _thr
                                result_event = _thr.Event()
                                result_holder = {}

                                if not hasattr(self, '_pending_voice_callbacks'):
                                    self._pending_voice_callbacks = {}
                                self._pending_voice_callbacks[voice_req_id] = (result_event, result_holder)

                                app.agent_command_queue.put(
                                    ("transcribe_file", {
                                        "audio_file_path": audio_path,
                                        "request_id": voice_req_id,
                                        "input_type": "voice",
                                    }),
                                    block=False,
                                )

                                # Wait for result (up to 30s)
                                if result_event.wait(timeout=30.0):
                                    transcript = result_holder.get("transcript", "")
                                    error = result_holder.get("error")
                                    if transcript:
                                        handoff_ok = True
                                        # For command mode, also send the text to the agent as input
                                        if mode == "command":
                                            from distr.core.integrations.bus import (
                                                get_integration_message_bus,
                                            )

                                            self._track_recent_remote_voice_command(
                                                request_id=request_id, transcript=str(transcript)
                                            )
                                            # Route as Telegram-originated so the desktop
                                            # player does not open for remote-app voice
                                            # requests. Force text response format so the
                                            # remote app can stream/play TTS itself.
                                            self._mark_remote_agent_response_context(
                                                request_id=request_id,
                                                source_command="voice_transcribe",
                                                mode=mode,
                                            )
                                            accepted = get_integration_message_bus().deliver_remote_user_input(
                                                text=str(transcript),
                                                image_path=None,
                                                request_id=request_id,
                                                speak=False,
                                                input_type="voice",
                                                allow_queue=False,
                                            )
                                            if accepted is False:
                                                handoff_ok = False
                                                self._discard_remote_agent_response_context(request_id)
                                                self._send_websocket_message({
                                                    "type": "remote_control_response",
                                                    "command": "voice_transcribe",
                                                    "request_id": request_id,
                                                    "error": "Agent input handoff failed",
                                                    "data": {
                                                        "text": transcript,
                                                        "mode": mode,
                                                        "status": "failed",
                                                        "submitted": False,
                                                    },
                                                })
                                        if handoff_ok:
                                            submitted = mode == "command"
                                            self._send_websocket_message({
                                                "type": "remote_control_response", "command": "voice_transcribe",
                                                "request_id": request_id,
                                                "data": {
                                                    "text": transcript,
                                                    "mode": mode,
                                                    "status": (
                                                        "submitted_to_agent"
                                                        if submitted else "transcribed"
                                                    ),
                                                    "submitted": submitted,
                                                },
                                            })
                                    else:
                                        self._send_websocket_message({
                                            "type": "remote_control_response", "command": "voice_transcribe",
                                            "request_id": request_id,
                                            "error": error or "No speech detected", "data": {"mode": mode},
                                        })
                                else:
                                    self._pending_voice_callbacks.pop(voice_req_id, None)
                                    self._send_websocket_message({
                                        "type": "remote_control_response", "command": "voice_transcribe",
                                        "request_id": request_id,
                                        "error": "Transcription timed out", "data": {"mode": mode},
                                    })

                                # Cleanup temp file
                                try:
                                    import os
                                    os.unlink(audio_path)
                                except OSError:
                                    pass

                            except Exception as e:
                                self._discard_remote_agent_response_context(request_id)
                                logger.error("voice_transcribe error: %s", e, exc_info=True)
                                self._send_websocket_message({
                                    "type": "remote_control_response", "command": "voice_transcribe",
                                    "request_id": request_id, "error": str(e), "data": {"mode": mode},
                                })

                        threading.Thread(target=_do_voice_transcribe, daemon=True, name="VoiceTranscribe").start()

                else:
                    self._send_websocket_message(
                        {
                            "type": "remote_control_response",
                            "command": command,
                            "request_id": request_id,
                            "error": f"Unknown command: {command}",
                            "data": {},
                        }
                    )

            except Exception as e:
                logger.error(
                    f"Error handling remote control command: {e}", exc_info=True
                )
                self._send_websocket_message(
                    {
                        "type": "remote_control_response",
                        "command": data.get("command", "unknown"),
                        "request_id": data.get("request_id"),
                        "error": str(e),
                        "data": {},
                    }
                )
