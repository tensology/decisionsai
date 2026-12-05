"""Remote control mixin — mouse, keyboard, screenshots via Telegram."""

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
_CACHED_WHATSAPP_MEDIA_PATH = re.compile(r"/api/tickets/whatsapp/relay-media/[1-9]\d*\?cached_only=true")
_INCOMING_WHATSAPP_MEDIA_PATH = re.compile(r"/api/tickets/whatsapp/incoming-media/[1-9]\d*")
_SOURCE_REPLY_WRITE_PATH = re.compile(
    r"/api/workflows/studio/tasks/[1-9][0-9]*/source-replies(?:/[a-f0-9]{32}/(?:approve|cancel))?"
)
_PROPOSAL_SOURCE_PATH = re.compile(
    r"/api/workflows/studio/incoming/proposals/source\?review_key=[a-f0-9]{64}"
    r"(?:&chat_id=[1-9][0-9]*)?(?:&source_key=[a-f0-9]{32})?"
)
# The unified Incoming list reads WhatsApp, Gmail and Mailshot in one call; it
# takes ~6.5s unloaded (measured 12 Nov 2026), so the generic 8s GET budget
# timed out under load and the phone showed a raw HTTPConnectionPool error.
_INCOMING_LIST_PATH = re.compile(r"/api/workflows/studio/incoming(?:\?limit=[1-9][0-9]{0,2})?")
# Reports -> Report/Stats period read (phone Reports section) takes ~10-12 s on the desktop
# (measured 10.1-10.6 s at 13:10 SAST, 12 Nov 2026), so the generic 8 s GET budget always
# timed out and the phone showed "took too long". Same 25 s budget as the Incoming list.
_REPORTS_PERIOD_PATH = re.compile(r"/api/workflows/studio/reports/period(?:\?[A-Za-z0-9_=&%,.-]{0,300})?")
_REVIEWED_PROPOSAL_MEDIA_PATH = re.compile(
    r"/api/workflows/studio/incoming/proposals/files/[a-f0-9]{24}\?review_key=[a-f0-9]{64}"
)
# Phone parity (12 Nov 2026). "Read to me" waits on a spoken-summary model call, so it gets
# 28 s instead of the generic 15 s POST budget (the relay server gives each api_relay 35 s).
_PROPOSAL_READ_PATH = re.compile(r"/api/workflows/studio/incoming/proposals/read")
# WhatsApp voice-note Transcribe on the phone: speech-to-text on the cached audio takes longer than
# the generic 15 s POST budget, so it gets the same 28 s as Read to me.
_WHATSAPP_ANALYZE_MEDIA_PATH = re.compile(r"/api/tickets/whatsapp/messages/[1-9][0-9]{0,15}/analyze-media")
# "Check incoming" forces a fresh proposals read (refresh=1): same 25 s budget as the Incoming list.
_PROPOSAL_REFRESH_PATH = re.compile(r"/api/workflows/studio/incoming/proposals\?limit=[1-9][0-9]{0,2}&refresh=1")
# Project file upload from the phone: the only path allowed to use the api_relay `multipart`
# option. The phone sends base64; the desktop rebuilds the multipart POST to its own endpoint.
_PROJECT_FILE_UPLOAD_PATH = re.compile(r"/api/projects/[1-9][0-9]{0,9}/files")
_DEV_APPROVAL_DECIDE_PATH = re.compile(r"/api/dev-approvals/req_[a-f0-9]+/(?:approve|deny)")
RELAY_MULTIPART_MAX_BYTES = 8 * 1024 * 1024


def _relay_multipart_post(http, url, headers, method, path, spec, timeout):
    """POST one phone file to an allow-listed local multipart endpoint. Fails closed."""
    import base64
    import binascii

    if method != "POST" or not _PROJECT_FILE_UPLOAD_PATH.fullmatch(path):
        raise ValueError("File upload from the phone is only available for project files.")
    if not isinstance(spec, dict) or (spec.get("field") or "file") != "file":
        raise ValueError("The file upload request was not valid.")
    encoded = spec.get("data_base64")
    if not isinstance(encoded, str) or not encoded:
        raise ValueError("The uploaded file is empty.")
    if len(encoded) > (RELAY_MULTIPART_MAX_BYTES * 4) // 3 + 8:
        raise ValueError("The file is larger than 8 MB. Add it from the desktop instead.")
    try:
        content = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("The uploaded file could not be read.") from None
    if not content:
        raise ValueError("The uploaded file is empty.")
    if len(content) > RELAY_MULTIPART_MAX_BYTES:
        raise ValueError("The file is larger than 8 MB. Add it from the desktop instead.")
    filename = os.path.basename(str(spec.get("filename") or "").replace("\\", "/"))[:255] or "file"
    content_type = str(spec.get("content_type") or "application/octet-stream")[:200]
    fields = spec.get("fields") if isinstance(spec.get("fields"), dict) else {}
    form = {}
    description = fields.get("description")
    if isinstance(description, str) and description.strip():
        form["description"] = description.strip()[:2000]
    # requests sets the multipart Content-Type (with boundary) itself.
    plain_headers = {k: v for k, v in headers.items() if k.lower() != "content-type"}
    return http.post(url, files={"file": (filename, content, content_type)}, data=form,
                     headers=plain_headers, timeout=timeout)


REMOTE_STT_DIRECT_MIME_PREFIXES = (
    "audio/wav",
    "audio/x-wav",
    "audio/flac",
)


class TelegramRemoteControlMixin:
    """Methods for remote-control commands received over the Telegram WebSocket."""

    def _telegram_thread_id_for_message_bus(self) -> Optional[int]:
        """Telegram DM / channel id for R15 thread ↔ chat persistence."""
        raw = None
        if hasattr(self, "_get_chat_id"):
            try:
                raw = self._get_chat_id()
            except Exception:
                raw = None
        if raw is None:
            raw = getattr(self, "telegram_user_id", None)
        if raw is None:
            return None
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _remote_voice_temp_extension(mime_type: str) -> str:
        lower = str(mime_type or "").lower()
        if "ogg" in lower or "opus" in lower:
            return ".ogg"
        if "mp4" in lower or "m4a" in lower:
            return ".mp4"
        if "wav" in lower:
            return ".wav"
        if "flac" in lower:
            return ".flac"
        if "mpeg" in lower or "mp3" in lower:
            return ".mp3"
        if "aac" in lower:
            return ".aac"
        return ".webm"

    @staticmethod
    def _remote_voice_needs_wav_normalization(audio_path: str, mime_type: str) -> bool:
        ext = os.path.splitext(str(audio_path or ""))[1].lower()
        if ext in REMOTE_STT_DIRECT_EXTS:
            return False
        lower = str(mime_type or "").lower()
        return not any(lower.startswith(prefix) for prefix in REMOTE_STT_DIRECT_MIME_PREFIXES)

    def _dispatch_api_relay(self, data: dict) -> None:
        """Relay a local HTTP API call without blocking behind screenshot streaming."""
        command_data = data.get("data", {}) or {}
        request_id = data.get("request_id")
        api_method = (command_data.get("method") or "GET").upper()
        api_path = command_data.get("path", "")
        api_body = command_data.get("body")
        response_type = (command_data.get("response_type") or "json").lower()
        marked_remote_context = False
        if not api_path:
            self._send_websocket_message({
                "type": "remote_control_response",
                "command": "api_relay",
                "request_id": request_id,
                "error": "Missing path",
                "data": {},
            })
            return

        if api_method == "POST" and "/send-to-agent" in api_path:
            try:
                from distr.core.notification_routing import record_surface_activity

                record_surface_activity("remote_request")
            except Exception:
                pass
            body = dict(api_body) if isinstance(api_body, dict) else {}
            body["origin_surface"] = "remote"
            body["origin_request_id"] = str(request_id or "")
            body["input_type"] = str(body.get("input_type") or "text")
            api_body = body
            speak_val = body.get("speak")
            speak_on = speak_val not in (False, "false", "False", 0, "0", None)
            if speak_on:
                try:
                    from distr.core.notification_routing import record_surface_activity

                    record_surface_activity("remote")
                except Exception:
                    pass
                self._mark_remote_agent_response_context(
                    request_id=request_id,
                    source_command="remote_chat",
                    mode="chat",
                )
                marked_remote_context = True

        try:
            import requests as _req
            from distr.gui.web.server import get_unified_server
            from distr.gui.web.security import INTERNAL_AUTH_HEADER, get_internal_api_token

            srv = get_unified_server()
            base = srv.get_url() if srv and srv.is_running else "http://127.0.0.1:8765"
            url = base + api_path
            headers = {
                "Content-Type": "application/json",
                INTERNAL_AUTH_HEADER: get_internal_api_token(),
            }
            review_media = _REVIEWED_PROPOSAL_MEDIA_PATH.fullmatch(api_path) is not None
            media_offset = command_data.get("media_offset", 0 if review_media else None)
            incoming_media = _INCOMING_WHATSAPP_MEDIA_PATH.fullmatch(api_path) is not None
            ranged_media = (
                api_method == "GET" and response_type == "base64"
                and (media_offset is not None or review_media)
                and (review_media or incoming_media or _CACHED_WHATSAPP_MEDIA_PATH.fullmatch(api_path))
            )
            if ranged_media:
                if type(media_offset) is not int or not 0 <= media_offset < 2**53:
                    raise ValueError("Invalid attachment byte offset")
                headers["Range"] = f"bytes={media_offset}-{media_offset + RELAY_MEDIA_CHUNK_BYTES - 1}"
            reply_write = api_method == "POST" and _SOURCE_REPLY_WRITE_PATH.fullmatch(api_path)
            dev_approval_decide = (
                api_method == "POST"
                and _DEV_APPROVAL_DECIDE_PATH.fullmatch(api_path) is not None
                and command_data.get("user_action") == "click"
            )
            if dev_approval_decide:
                from distr.gui.web.routes.dev_approvals import remote_relay_click_headers

                headers.update(remote_relay_click_headers(api_path))
            source_read = api_method == "GET" and _PROPOSAL_SOURCE_PATH.fullmatch(api_path)
            incoming_list = api_method == "GET" and _INCOMING_LIST_PATH.fullmatch(api_path)
            period_read = api_method == "GET" and _REPORTS_PERIOD_PATH.fullmatch(api_path)
            proposal_read = api_method == "POST" and (
                _PROPOSAL_READ_PATH.fullmatch(api_path) or _WHATSAPP_ANALYZE_MEDIA_PATH.fullmatch(api_path)
            )
            proposal_refresh = api_method == "GET" and _PROPOSAL_REFRESH_PATH.fullmatch(api_path)
            multipart = command_data.get("multipart")
            timeout = (90 if reply_write else 30 if dev_approval_decide
                       else 28 if proposal_read or multipart is not None
                       else 25 if incoming_media or source_read or incoming_list or period_read or proposal_refresh
                       else (8 if api_method == "GET" else 15))
            if multipart is not None:
                resp = _relay_multipart_post(_req, url, headers, api_method, api_path, multipart, timeout)
            elif api_method == "GET":
                resp = _req.get(url, headers=headers, timeout=timeout)
            elif api_method == "POST":
                resp = _req.post(url, json=api_body, headers=headers, timeout=timeout)
            elif api_method == "PATCH":
                resp = _req.patch(url, json=api_body, headers=headers, timeout=timeout)
            elif api_method == "PUT":
                resp = _req.put(url, json=api_body, headers=headers, timeout=timeout)
            elif api_method == "DELETE":
                resp = _req.delete(url, headers=headers, timeout=timeout)
            else:
                resp = _req.request(api_method, url, json=api_body, headers=headers, timeout=timeout)
            if response_type == "base64" and not ((incoming_media or review_media) and resp.status_code >= 400):
                import base64 as _base64

                if ranged_media and resp.status_code < 400 and len(resp.content) > RELAY_MEDIA_CHUNK_BYTES:
                    raise ValueError("The desktop did not return a bounded attachment chunk.")
                resp_data = {
                    "body_base64": _base64.b64encode(resp.content).decode("ascii"),
                    "content_type": resp.headers.get("content-type", ""),
                    "size_bytes": len(resp.content),
                }
                if ranged_media and resp.status_code == 206:
                    resp_data["content_range"] = resp.headers.get("content-range", "")
                    resp_data["etag"] = resp.headers.get("etag", "")
            else:
                try:
                    resp_data = resp.json()
                except Exception:
                    resp_data = {"text": resp.text}
            if resp.status_code >= 400 and marked_remote_context:
                self._discard_remote_agent_response_context(request_id)
            self._send_websocket_message({
                "type": "remote_control_response",
                "command": "api_relay",
                "request_id": request_id,
                "data": {"status": resp.status_code, "response": resp_data},
            })
        except Exception as e:
            if marked_remote_context:
                self._discard_remote_agent_response_context(request_id)
            logger.error(f"API relay error ({api_method} {api_path.split('?', 1)[0]}): {e}", exc_info=True)
            # Never ship raw requests/urllib3 text (host, port, pool) to the phone.
            if requests is not None and isinstance(e, requests.exceptions.Timeout):
                relay_error = "Decisions on your computer took too long to answer. Try again."
            elif requests is not None and isinstance(e, requests.exceptions.ConnectionError):
                relay_error = "Decisions on your computer is not answering right now. Try again."
            else:
                relay_error = str(e)
            self._send_websocket_message({
                "type": "remote_control_response",
                "command": "api_relay",
                "request_id": request_id,
                "error": relay_error,
                "data": {},
            })

    def _dispatch_list_screens(self, data: dict) -> None:
        """Return connected displays without waiting on screenshot/mouse commands."""
        request_id = data.get("request_id")
        screens_info = self._get_screens_list(force_update=True)
        formatted_screens = []
        for screen in screens_info:
            formatted_screens.append(
                {
                    "screen_number": screen.get("screen_number"),
                    "name": screen.get(
                        "screen_name",
                        screen.get("name", f"Screen {screen.get('screen_number', 1)}"),
                    ),
                    "geometry": screen.get("geometry", {}),
                    "scale_factor": screen.get("scale_factor", 1.0),
                }
            )
        self._send_websocket_message({
            "type": "remote_control_response",
            "command": "list_screens",
            "request_id": request_id,
            "data": {"screens": formatted_screens},
        })
        logger.info(
            "Sent screen list: %s screen(s) with geometry and scale_factor",
            len(formatted_screens),
        )

    def _dispatch_screenshot_stream(self, data: dict) -> None:
        """Capture and stream one screenshot frame without blocking API relay calls."""
        command_data = data.get("data", {}) or {}
        request_id = data.get("request_id")
        try:
            screen_number = int(command_data.get("screen_number") or 1)
        except (TypeError, ValueError):
            screen_number = 1
        all_screens = bool(command_data.get("all_screens")) or screen_number == 0
        import struct

        if all_screens:
            screenshot_data = self._capture_all_screens_screenshot()
            screen_number = 0
        else:
            screenshot_data = self._capture_screen_screenshot(screen_number)
        if "error" in screenshot_data:
            self._send_websocket_message({
                "type": "remote_control_response",
                "command": "screenshot_stream",
                "request_id": request_id,
                "error": screenshot_data.get("error") or "Screenshot capture failed",
                "data": {"screen_number": screen_number},
            })
            return
        image_data = screenshot_data.get("image_data")
        if image_data:
            header = struct.pack(">H", screen_number)
            self._send_websocket_binary(header + image_data)
        else:
            self._send_websocket_message({
                "type": "remote_control_response",
                "command": "screenshot_stream",
                "request_id": request_id,
                "error": "Screenshot capture returned no image",
                "data": {"screen_number": screen_number},
            })

    def _webrtc_screen_server(self):
        """Lazily create the one live-screen WebRTC server for this desktop."""
        with _WEBRTC_SERVER_LOCK:
            server = getattr(self, "_webrtc_server", None)
            if server is None:
                from distr.core.integrations.telegram.webrtc_screen import WebRTCScreenServer
                from distr.core.paths import IMAGES_DIR

                server = WebRTCScreenServer(
                    self._apply_webrtc_input,
                    cursor_path=os.path.join(IMAGES_DIR, "cursor.png"),
                )
                self._webrtc_server = server
            return server

    def _apply_webrtc_input(self, msg: dict) -> None:
        """Pointer input from the WebRTC data channel (already validated)."""
        if not pyautogui:
            return
        with self._remote_control_lock:
            if msg["command"] == "scroll":
                self._webrtc_scroll(msg.get("dx", 0), msg.get("dy", 0))
                return
            held = getattr(self, "_webrtc_button_held", None)
            if "x" in msg and "y" in msg:
                if held and platform.system() == "Darwin":
                    # macOS only treats a held move as a drag when it is a "dragged" event.
                    self._webrtc_mac_mouse("drag", held, msg["x"], msg["y"], msg.get("screen_number", 1))
                else:
                    self._move_mouse_to(msg["x"], msg["y"], msg.get("screen_number", 1), instant=True)
            button = msg.get("button") or "left"
            if msg["command"] == "mouse_down":
                if platform.system() == "Darwin":
                    self._webrtc_mac_mouse("down", button)
                else:
                    pyautogui.mouseDown(button=button)
                self._webrtc_button_held = button
            elif msg["command"] == "mouse_up":
                if platform.system() == "Darwin":
                    self._webrtc_mac_mouse("up", button)
                else:
                    pyautogui.mouseUp(button=button)
                self._webrtc_button_held = None

    def _webrtc_mac_mouse(self, action: str, button: str, x=None, y=None, screen_number: int = 1) -> None:
        """Post one Quartz mouse event: drags as dragged events, and presses carry a click
        count so a quick second tap is a real double-click."""
        import Quartz

        kinds = {
            "left": (Quartz.kCGMouseButtonLeft, Quartz.kCGEventLeftMouseDown, Quartz.kCGEventLeftMouseUp, Quartz.kCGEventLeftMouseDragged),
            "right": (Quartz.kCGMouseButtonRight, Quartz.kCGEventRightMouseDown, Quartz.kCGEventRightMouseUp, Quartz.kCGEventRightMouseDragged),
            "middle": (Quartz.kCGMouseButtonCenter, Quartz.kCGEventOtherMouseDown, Quartz.kCGEventOtherMouseUp, Quartz.kCGEventOtherMouseDragged),
        }
        cg_button, down, up, dragged = kinds.get(button, kinds["left"])
        if action == "drag":
            x, y = self._clamp_to_screen(x, y, screen_number)
            event = Quartz.CGEventCreateMouseEvent(None, dragged, (x, y), cg_button)
        else:
            loc = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
            event = Quartz.CGEventCreateMouseEvent(None, down if action == "down" else up, (loc.x, loc.y), cg_button)
            if action == "down":
                now = time.monotonic()
                last = getattr(self, "_webrtc_last_press", None)
                near = last and last[1] == button and abs(last[2] - loc.x) <= 6 and abs(last[3] - loc.y) <= 6
                count = last[4] + 1 if near and now - last[0] <= 0.5 else 1
                self._webrtc_last_press = (now, button, loc.x, loc.y, count)
            last = getattr(self, "_webrtc_last_press", None)
            Quartz.CGEventSetIntegerValueField(event, Quartz.kCGMouseEventClickState, last[4] if last else 1)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)

    def _webrtc_scroll(self, dx: int, dy: int) -> None:
        """Two-finger scroll from the phone, in screen pixels (positive dy = finger moved down)."""
        if platform.system() == "Darwin":
            import Quartz

            event = Quartz.CGEventCreateScrollWheelEvent(None, Quartz.kCGScrollEventUnitPixel, 2, int(dy), int(dx))
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)
            return
        clicks = int(dy / 40)
        if clicks:
            pyautogui.scroll(clicks)

    def _clamp_to_screen(self, x: int, y: int, screen_number: int):
        for s in self._get_screens_list():
            if s.get("screen_number") == screen_number:
                geo = s["geometry"]
                return (max(geo["x"], min(x, geo["x"] + geo["width"] - 1)),
                        max(geo["y"], min(y, geo["y"] + geo["height"] - 1)))
        return x, y

    def _dispatch_webrtc(self, data: dict) -> None:
        """Answer a live-screen WebRTC offer, or close the session, off the input lock."""
        command = data.get("command")
        request_id = data.get("request_id")
        command_data = data.get("data", {}) or {}
        session_id = str(command_data.get("session_id") or "")
        response = {"type": "remote_control_response", "command": command, "request_id": request_id}
        try:
            server = self._webrtc_screen_server()
            if command == "webrtc_close":
                response["data"] = {"success": True, "closed": server.close(session_id or None)}
            else:
                try:
                    screen_number = int(command_data.get("screen_number") or 1)
                except (TypeError, ValueError):
                    screen_number = 1
                all_screens = bool(command_data.get("all_screens")) or screen_number == 0
                screens = self._get_screens_list()
                extra_kwargs = {}
                if command_data.get("quality") is not None:
                    extra_kwargs["quality"] = command_data.get("quality")
                if command_data.get("fps") is not None:
                    extra_kwargs["fps"] = command_data.get("fps")
                if command_data.get("stream_audio") is not None:
                    extra_kwargs["stream_audio"] = bool(command_data.get("stream_audio"))
                if all_screens:
                    if not screens:
                        raise RuntimeError("No screens available")
                    from distr.core.integrations.telegram.webrtc_screen import union_geometry

                    geometry = union_geometry(screens)
                    displays = [s.get("geometry") or {} for s in screens]
                    response["data"] = server.answer(
                        command_data.get("sdp"),
                        command_data.get("type"),
                        geometry,
                        session_id,
                        ice_servers=command_data.get("ice_servers"),
                        displays=displays,
                        **extra_kwargs,
                    )
                else:
                    screen = next(
                        (s for s in screens if s.get("screen_number") == screen_number),
                        None,
                    )
                    if not screen or not (screen.get("geometry") or {}).get("width"):
                        raise RuntimeError(f"Screen {screen_number} not found")
                    response["data"] = server.answer(
                        command_data.get("sdp"),
                        command_data.get("type"),
                        screen["geometry"],
                        session_id,
                        ice_servers=command_data.get("ice_servers"),
                        **extra_kwargs,
                    )
        except Exception as exc:
            reason = str(exc) or "Live screen setup timed out"
            logger.warning("WebRTC %s failed: %s", command, reason)
            response["error"] = reason
            response["data"] = {}
        self._send_websocket_message(response)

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
        if command in ("webrtc_offer", "webrtc_close"):
            self._dispatch_webrtc(data)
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

                    from PyQt6.QtWidgets import QApplication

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
                    button = command_data.get("button", "left")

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
                    # Press and hold mouse button at optional x,y (or current position)
                    x = command_data.get("x")
                    y = command_data.get("y")
                    screen_number = command_data.get("screen_number")
                    button = command_data.get("button", "left")
                    try:
                        if x is not None and y is not None and screen_number is not None:
                            self._move_mouse_to(
                                x, y, screen_number, instant=bool(command_data.get("instant"))
                            )
                        if pyautogui:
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
                    # Release mouse button
                    button = command_data.get("button", "left")
                    try:
                        if pyautogui:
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
                    # Move mouse to absolute x,y without clicking (for drag operations)
                    x = command_data.get("x")
                    y = command_data.get("y")
                    screen_number = command_data.get("screen_number")
                    if x is not None and y is not None and screen_number is not None:
                        try:
                            self._move_mouse_to(
                                x, y, screen_number, instant=bool(command_data.get("instant"))
                            )
                            self._send_websocket_message({
                                "type": "remote_control_response", "command": "mouse_move",
                                "request_id": request_id, "data": {"success": True},
                            })
                        except Exception as e:
                            self._send_websocket_message({
                                "type": "remote_control_response", "command": "mouse_move",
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
                            if pyautogui:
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
                        if pyautogui:
                            pyautogui.click()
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
                    import platform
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
                    import platform
                    if platform.system() == "Darwin":
                        success = self._press_key_combination(["command", "m"], take_screenshot=take_screenshot)
                    else:
                        success = self._press_key_combination(["win", "down"], take_screenshot=take_screenshot)
                    self._send_websocket_message({
                        "type": "remote_control_response", "command": "key_minimize",
                        "request_id": request_id, "data": {"success": success},
                    })

                elif command == "key_maximize":
                    import platform
                    if platform.system() == "Darwin":
                        success = self._press_key_combination(["ctrl", "command", "f"], take_screenshot=take_screenshot)
                    else:
                        success = self._press_key_combination(["win", "up"], take_screenshot=take_screenshot)
                    self._send_websocket_message({
                        "type": "remote_control_response", "command": "key_maximize",
                        "request_id": request_id, "data": {"success": success},
                    })

                elif command == "key_close_window":
                    import platform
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
                    import platform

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
                    import platform

                    if platform.system() == "Darwin":
                        # Use Command on macOS for standard shortcuts
                        success = self._press_key_combination(
                            ["command", "c"], take_screenshot=take_screenshot
                        )
                    else:
                        # Use Control on Windows/Linux
                        success = self._press_key_combination(
                            ["ctrl", "c"], take_screenshot=take_screenshot
                        )
                    self._send_websocket_message(
                        {
                            "type": "remote_control_response",
                            "command": "key_copy",
                            "request_id": request_id,
                            "data": {"success": success},
                        }
                    )

                elif command == "key_paste":
                    # Control + V (or Command + V on macOS) - Paste
                    import platform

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
                                from PyQt6.QtWidgets import QApplication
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

    def _mark_remote_agent_response_context(
        self,
        request_id: Optional[str],
        source_command: str,
        mode: str = "command",
        press_enter: bool = False,
    ) -> None:
        """Store context for routing the next agent response back to remote-app."""
        try:
            ctx = {
                "request_id": request_id,
                "source_command": source_command,
                "mode": mode,
                "press_enter": bool(press_enter),
                "created_at": time.time(),
                "allow_late_exact_reply": not press_enter,
            }
            pending_queue = list(getattr(self, "_pending_remote_agent_responses", []) or [])
            superseded = [
                item for item in pending_queue
                if str((item or {}).get("request_id") or "") != str(request_id or "")
            ]
            if superseded:
                logger.info(
                    "Remote response context superseded by newer agent turn: old=%s new=%s",
                    ",".join(str((item or {}).get("request_id") or "") for item in superseded),
                    request_id,
                )
            # Agent generation is latest-wins. Keeping older request routes here
            # would correlate the new response with a canceled remote command.
            pending_queue = [ctx]
            self._pending_remote_agent_responses = pending_queue
            self._pending_remote_agent_response = ctx
            logger.info(
                "Remote response context queued: request_id=%s source=%s mode=%s depth=%s",
                request_id,
                source_command,
                mode,
                len(pending_queue),
            )
        except Exception:
            logger.exception("Failed to set remote response context")

    def _discard_remote_agent_response_context(self, request_id: Optional[str]) -> None:
        """Remove a response route when its input never reached the agent."""
        target = str(request_id or "")
        pending_queue = [
            item
            for item in list(getattr(self, "_pending_remote_agent_responses", []) or [])
            if str((item or {}).get("request_id") or "") != target
        ]
        self._pending_remote_agent_responses = pending_queue
        self._pending_remote_agent_response = pending_queue[-1] if pending_queue else None

    def _track_recent_remote_voice_command(
        self, request_id: Optional[str], transcript: str
    ) -> None:
        """Store latest command-mode voice transcript to prevent accidental auto-typing."""
        self._recent_remote_voice_command = {
            "request_id": request_id,
            "transcript": (transcript or "").strip(),
            "created_at": time.time(),
        }
        logger.info(
            "Tracked recent remote voice command: request_id=%s chars=%d",
            request_id,
            len((transcript or "").strip()),
        )

    def _get_type_text_block_reason(self, text: str, command_data: dict) -> Optional[str]:
        """
        Prevent accidental text injection after command-mode voice.

        Remote voice in command mode should route through the agent/tool stack rather than
        immediately becoming raw keyboard text. If a near-immediate type_text follows a
        command-mode voice transcript with similar text, block it unless explicitly allowed.
        """
        try:
            if bool(command_data.get("allow_from_voice")):
                return None

            recent = getattr(self, "_recent_remote_voice_command", None) or {}
            if not recent:
                return None

            recent_ts = float(recent.get("created_at") or 0)
            if (time.time() - recent_ts) > 10.0:
                return None

            recent_transcript = (recent.get("transcript") or "").strip().lower()
            current_text = (text or "").strip().lower()
            if not recent_transcript or not current_text:
                return None

            similarity = difflib.SequenceMatcher(
                None, recent_transcript, current_text
            ).ratio()
            if similarity >= 0.7:
                return (
                    "Blocked type_text after command voice transcription "
                    "(likely unintended auto-typing). Use dictate mode or set allow_from_voice=true."
                )
            return None
        except Exception:
            logger.exception("type_text safety check failed; allowing command")
            return None

    def _get_screens_list(self, force_update: bool = False) -> list:
        """Return cached screens and request refresh without blocking a relay thread."""
        screens_info = []
        try:
            from distr.core.screen_utils import _screen_info_cache

            if _screen_info_cache and "screens" in _screen_info_cache:
                screens_info = list(_screen_info_cache["screens"] or [])

            # Qt screen discovery belongs to the GUI thread. Queue a refresh,
            # but never poll/sleep here: the relay can issue list_screens many
            # times per second and one waiting thread per request causes a
            # backlog, CPU churn, and visible animation stalls.
            if force_update or not screens_info:
                now = time.monotonic()
                last_refresh = float(
                    getattr(self, "_last_screen_refresh_request_at", 0.0) or 0.0
                )
                if now - last_refresh >= 0.5:
                    self._last_screen_refresh_request_at = now
                    self._request_screen_update_signal.emit()
        except (ConnectionRefusedError, BrokenPipeError, OSError) as e:
            logger.debug(
                f"Screen update request failed during shutdown (expected): {e}"
            )
        except Exception as e:
            logger.error(f"Error requesting screen update: {e}")
        return screens_info

    def _draw_cursor_on_pil_image(self, img, screen_geo: dict):
        """Composite cursor.png onto a PIL Image in memory. Returns the modified image."""
        try:
            from PIL import Image, ImageDraw

            if not pyautogui:
                return img
            cursor_x, cursor_y = pyautogui.position()

            screen_left = screen_geo["x"]
            screen_top = screen_geo["y"]
            screen_right = screen_left + screen_geo["width"]
            screen_bottom = screen_top + screen_geo["height"]

            if not (
                screen_left <= cursor_x < screen_right
                and screen_top <= cursor_y < screen_bottom
            ):
                return img

            # Convert to RGBA for compositing
            if img.mode != "RGBA":
                img = img.convert("RGBA")

            img_width, img_height = img.size
            rel_x = cursor_x - screen_left
            rel_y = cursor_y - screen_top

            # Handle DPI scaling
            scale_factor = 1.0
            if img_width != screen_geo["width"] or img_height != screen_geo["height"]:
                scale_x = img_width / screen_geo["width"]
                scale_y = img_height / screen_geo["height"]
                scale_factor = (scale_x + scale_y) / 2.0
                rel_x = int(rel_x * scale_x)
                rel_y = int(rel_y * scale_y)

            rel_x = max(0, min(rel_x, img_width - 1))
            rel_y = max(0, min(rel_y, img_height - 1))

            from distr.core.paths import IMAGES_DIR
            cursor_img_path = os.path.join(IMAGES_DIR, "cursor.png")
            if os.path.exists(cursor_img_path):
                cursor_img = Image.open(cursor_img_path)
                if cursor_img.mode != "RGBA":
                    cursor_img = cursor_img.convert("RGBA")

                if scale_factor != 1.0:
                    new_width = max(8, int(cursor_img.width * scale_factor))
                    new_height = max(8, int(cursor_img.height * scale_factor))
                    cursor_img = cursor_img.resize(
                        (new_width, new_height), Image.Resampling.LANCZOS
                    )

                img.paste(cursor_img, (rel_x, rel_y), cursor_img)
            else:
                # Fallback marker so cursor remains visible even if cursor.png is absent.
                radius = max(5, int(6 * scale_factor))
                draw = ImageDraw.Draw(img, "RGBA")
                draw.ellipse(
                    (rel_x - radius, rel_y - radius, rel_x + radius, rel_y + radius),
                    fill=(255, 64, 64, 220),
                    outline=(255, 255, 255, 220),
                    width=max(1, int(scale_factor)),
                )
            return img

        except Exception as e:
            logger.warning(f"Failed to draw cursor marker: {e}")
            return img

    def _capture_screen_pil_image(self, screen_number: int, draw_cursor: bool = True):
        """Capture a screen as PIL Image, optionally compositing cursor marker."""
        try:
            import platform
            import subprocess
            import tempfile
            from PIL import Image

            screens_info = self._get_screens_list()
            if not screens_info:
                return None
            if screen_number < 1 or screen_number > len(screens_info):
                return None

            target_screen_info = screens_info[screen_number - 1]
            screen_geo = target_screen_info["geometry"]
            system = platform.system()
            pil_img = None

            if system == "Darwin":
                x, y = screen_geo["x"], screen_geo["y"]
                width, height = screen_geo["width"], screen_geo["height"]
                with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp_file:
                    png_tmp_path = tmp_file.name
                try:
                    result = subprocess.run(
                        ["screencapture", "-x", "-R", f"{x},{y},{width},{height}", png_tmp_path],
                        capture_output=True, timeout=10,
                    )
                    if result.returncode != 0 or not os.path.exists(png_tmp_path):
                        result = subprocess.run(
                            ["screencapture", "-x", "-R", f"{x},{y},{width},{height}", png_tmp_path],
                            capture_output=True, timeout=10,
                        )
                    if os.path.exists(png_tmp_path) and os.path.getsize(png_tmp_path) > 0:
                        pil_img = Image.open(png_tmp_path)
                        pil_img.load()
                finally:
                    try:
                        os.unlink(png_tmp_path)
                    except OSError:
                        pass
            elif system == "Windows":
                from PIL import ImageGrab
                bbox = (
                    screen_geo["x"],
                    screen_geo["y"],
                    screen_geo["x"] + screen_geo["width"],
                    screen_geo["y"] + screen_geo["height"],
                )
                pil_img = ImageGrab.grab(bbox=bbox)
            else:
                try:
                    from PIL import ImageGrab
                    bbox = (
                        screen_geo["x"],
                        screen_geo["y"],
                        screen_geo["x"] + screen_geo["width"],
                        screen_geo["y"] + screen_geo["height"],
                    )
                    pil_img = ImageGrab.grab(bbox=bbox)
                except Exception:
                    try:
                        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp_file:
                            png_tmp = tmp_file.name
                        subprocess.run(["gnome-screenshot", "-f", png_tmp], timeout=10)
                        if os.path.exists(png_tmp):
                            pil_img = Image.open(png_tmp)
                            pil_img.load()
                    finally:
                        try:
                            if 'png_tmp' in locals() and os.path.exists(png_tmp):
                                os.unlink(png_tmp)
                        except OSError:
                            pass

            if pil_img is None:
                return None

            if draw_cursor:
                pil_img = self._draw_cursor_on_pil_image(pil_img, screen_geo)

            if pil_img.mode in ("RGBA", "LA", "P"):
                rgb_img = Image.new("RGB", pil_img.size, (255, 255, 255))
                if pil_img.mode == "P":
                    pil_img = pil_img.convert("RGBA")
                rgb_img.paste(
                    pil_img, mask=pil_img.split()[-1] if pil_img.mode == "RGBA" else None
                )
                pil_img = rgb_img
            elif pil_img.mode != "RGB":
                pil_img = pil_img.convert("RGB")

            return pil_img
        except Exception:
            return None

    def _capture_screen_screenshot(
        self, screen_number: int, draw_cursor: bool = True
    ) -> dict:
        """Capture screenshot of a specific screen.
        
        Pipeline: capture → PIL Image in memory → composite cursor → single WebP encode to BytesIO → done.
        """
        try:
            import io

            screens_info = self._get_screens_list()

            if not screens_info:
                return {"error": "No screens available", "screen_number": screen_number}

            if screen_number < 1 or screen_number > len(screens_info):
                return {
                    "error": f"Invalid screen number: {screen_number}",
                    "screen_number": screen_number,
                }

            target_screen_info = screens_info[screen_number - 1]
            screen_geo = target_screen_info["geometry"]
            pil_img = self._capture_screen_pil_image(screen_number, draw_cursor=draw_cursor)

            if pil_img is None:
                return {"error": "Failed to capture screenshot", "screen_number": screen_number}

            # Single WebP encode straight to memory buffer (no temp file)
            buf = io.BytesIO()
            pil_img.save(buf, "WEBP", quality=65, method=2)
            image_data = buf.getvalue()

            return {
                "screen_number": screen_number,
                "screen_name": target_screen_info.get("name", f"Screen {screen_number}"),
                "geometry": screen_geo,
                "image_data": image_data,
                "format": "webp",
            }

        except Exception as e:
            logger.error(f"Error capturing screenshot: {e}", exc_info=True)
            return {"error": str(e), "screen_number": screen_number}

    def _capture_all_screens_screenshot(self, draw_cursor: bool = True) -> dict:
        """Capture every display and composite them onto one virtual desktop in their real arrangement."""
        try:
            import io
            from PIL import Image
            from distr.core.integrations.telegram.webrtc_screen import union_geometry

            screens_info = self._get_screens_list()
            if not screens_info:
                return {"error": "No screens available", "screen_number": 0}

            captures = []
            for screen in screens_info:
                number = screen.get("screen_number")
                geo = screen.get("geometry") or {}
                if not geo.get("width") or not geo.get("height") or not number:
                    continue
                pil_img = self._capture_screen_pil_image(number, draw_cursor=draw_cursor)
                if pil_img is None:
                    continue
                if pil_img.mode != "RGB":
                    pil_img = pil_img.convert("RGB")
                captures.append((geo, pil_img))
            if not captures:
                return {"error": "Failed to capture screenshot", "screen_number": 0}

            union = union_geometry([geo for geo, _ in captures])
            scale = max(img.width / geo["width"] for geo, img in captures)
            canvas = Image.new(
                "RGB",
                (max(1, int(round(union["width"] * scale))), max(1, int(round(union["height"] * scale)))),
                (0, 0, 0),
            )
            for geo, img in captures:
                tw = max(1, int(round(geo["width"] * scale)))
                th = max(1, int(round(geo["height"] * scale)))
                if img.size != (tw, th):
                    img = img.resize((tw, th), Image.Resampling.LANCZOS)
                canvas.paste(img, (int(round((geo["x"] - union["x"]) * scale)), int(round((geo["y"] - union["y"]) * scale))))

            buf = io.BytesIO()
            canvas.save(buf, "WEBP", quality=65, method=2)
            return {
                "screen_number": 0,
                "screen_name": "All screens",
                "geometry": union,
                "image_data": buf.getvalue(),
                "format": "webp",
            }
        except Exception as e:
            logger.error(f"Error capturing all-screens screenshot: {e}", exc_info=True)
            return {"error": str(e), "screen_number": 0}

    def _move_mouse_to(self, x: int, y: int, screen_number: int, instant: bool = False):
        """Move mouse to absolute coordinates with smooth animation. Used for drag operations.

        ``instant`` skips the animation, for live pointer tracking (WebRTC view).
        On macOS, instant moves use a Quartz warp so crossing displays stays as
        cheap as moving on one screen (pyautogui.moveTo can hitch at the seam)."""
        x, y = self._clamp_to_screen(x, y, screen_number)
        if instant and platform.system() == "Darwin":
            try:
                import Quartz

                event = Quartz.CGEventCreateMouseEvent(None, Quartz.kCGEventMouseMoved, (x, y), 0)
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)
                return
            except Exception:
                pass
        if not pyautogui:
            return
        # Calculate distance-based duration for natural drag feel
        cx, cy = pyautogui.position()
        dist = ((x - cx) ** 2 + (y - cy) ** 2) ** 0.5
        # ~0.3s for short drags, up to ~0.8s for long cross-screen drags
        duration = 0 if instant else min(0.8, max(0.2, dist / 2000))
        pyautogui.moveTo(x, y, duration=duration, _pause=False)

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
