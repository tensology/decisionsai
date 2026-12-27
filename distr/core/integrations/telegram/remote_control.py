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
_WEBRTC_DATA_PEER_LOCK = threading.Lock()
_LOCAL_API_SESSION_LOCK = threading.Lock()
_LOCAL_API_SESSION = None


def _get_local_api_http(method: str):
    """Return a pooled keep-alive requests.Session in production, honoring test monkeypatches."""
    global _LOCAL_API_SESSION
    import requests as _req

    method_attr = method.lower()
    fn = getattr(_req, method_attr, None)
    # Existing unit tests monkeypatch requests.get / requests.post directly.
    if fn is not None and getattr(fn, "__module__", "") != "requests.api":
        return _req
    with _LOCAL_API_SESSION_LOCK:
        if _LOCAL_API_SESSION is None:
            session = _req.Session()
            adapter = _req.adapters.HTTPAdapter(pool_connections=16, pool_maxsize=32)
            session.mount("http://", adapter)
            session.mount("https://", adapter)
            _LOCAL_API_SESSION = session
        return _LOCAL_API_SESSION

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


from distr.core.integrations.telegram.remote_control_commands_mixin import RemoteControlCommandsMixin
from distr.core.integrations.telegram.remote_control_screen_mixin import RemoteControlScreenMixin
from distr.core.integrations.telegram.remote_control_input_mixin import RemoteControlInputMixin


class TelegramRemoteControlMixin(
    RemoteControlCommandsMixin,
    RemoteControlScreenMixin,
    RemoteControlInputMixin,
):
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

    def _execute_local_api_relay(self, command_data: dict, *, request_id=None) -> dict:
        """Execute one local loopback HTTP API call for either WS api_relay or WebRTC rpc."""
        command_data = command_data or {}
        api_method = (command_data.get("method") or "GET").upper()
        api_path = command_data.get("path", "")
        api_body = command_data.get("body")
        response_type = (command_data.get("response_type") or "json").lower()
        marked_remote_context = False
        if not api_path:
            return {"error": "Missing path", "data": {}}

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
            _http = _get_local_api_http(api_method)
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
                resp = _relay_multipart_post(_http, url, headers, api_method, api_path, multipart, timeout)
            elif api_method == "GET":
                resp = _http.get(url, headers=headers, timeout=timeout)
            elif api_method == "POST":
                resp = _http.post(url, json=api_body, headers=headers, timeout=timeout)
            elif api_method == "PATCH":
                resp = _http.patch(url, json=api_body, headers=headers, timeout=timeout)
            elif api_method == "PUT":
                resp = _http.put(url, json=api_body, headers=headers, timeout=timeout)
            elif api_method == "DELETE":
                resp = _http.delete(url, headers=headers, timeout=timeout)
            else:
                resp = _http.request(api_method, url, json=api_body, headers=headers, timeout=timeout)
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
            return {"data": {"status": resp.status_code, "response": resp_data}}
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
            return {"error": relay_error, "data": {}}

    def _dispatch_api_relay(self, data: dict) -> None:
        """Relay a local HTTP API call without blocking behind screenshot streaming."""
        command_data = data.get("data", {}) or {}
        request_id = data.get("request_id")
        result = self._execute_local_api_relay(command_data, request_id=request_id)
        payload = {
            "type": "remote_control_response",
            "command": "api_relay",
            "request_id": request_id,
            "data": result.get("data", {}),
        }
        if "error" in result:
            payload["error"] = result["error"]
        self._send_websocket_message(payload)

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
                    on_pointer_frame=self._on_webrtc_pointer_frame,
                )
                self._webrtc_server = server
            return server

    def _screen_containing_point(self, screens: list, x: int, y: int) -> Optional[dict]:
        for s in screens or ():
            geo = s.get("geometry") or {}
            w = geo.get("width") or 0
            h = geo.get("height") or 0
            gx = geo.get("x") or 0
            gy = geo.get("y") or 0
            if gx <= x < gx + w and gy <= y < gy + h:
                return s
        return None

    def _switch_screen_from_desktop(self, target: dict) -> None:
        try:
            target_num = int(target.get("screen_number") or 1)
            server = self._webrtc_screen_server()
            server.switch_screen(target["geometry"])
            self._active_remote_screen = {"screen_number": target_num, "all_screens": False}
            self._send_websocket_message({
                "type": "remote_screen_state",
                "screen_number": target_num,
                "all_screens": False,
                "source": "desktop",
            })
        except Exception as exc:
            logger.debug("Desktop screen-follow switch failed: %s", exc)
        finally:
            self._desktop_switch_inflight = False

    def _on_webrtc_pointer_frame(self, pointer: Optional[dict]) -> None:
        if not isinstance(pointer, dict):
            return
        px, py = pointer.get("x"), pointer.get("y")
        if not isinstance(px, (int, float)) or not isinstance(py, (int, float)):
            return
        now = time.monotonic()
        screens = self._get_screens_list() or []
        hit = self._screen_containing_point(screens, int(px), int(py))
        cur_screen_num = hit.get("screen_number") if hit else None

        last_remote = float(getattr(self, "_last_remote_input_ts", 0.0) or 0.0)
        if now - last_remote > 0.12:
            last_pos = getattr(self, "_last_pointer_emit_pos", None)
            last_ts = float(getattr(self, "_last_pointer_emit_ts", 0.0) or 0.0)
            if pointer != last_pos and now - last_ts >= 0.05:
                self._last_pointer_emit_pos = dict(pointer)
                self._last_pointer_emit_ts = now
                self._send_websocket_message({
                    "type": "remote_pointer_sync",
                    "pointer": {"x": pointer["x"], "y": pointer["y"]},
                    "screen_number": cur_screen_num,
                })

        active = getattr(self, "_active_remote_screen", None) or {"screen_number": 1, "all_screens": False}
        if active.get("all_screens") or len(screens) <= 1 or now - last_remote <= 0.5:
            self._desktop_screen_candidate = (None, 0.0)
            return
        if hit is not None and cur_screen_num != active.get("screen_number"):
            cand_num, cand_since = getattr(self, "_desktop_screen_candidate", (None, 0.0))
            if cand_num != cur_screen_num:
                self._desktop_screen_candidate = (cur_screen_num, now)
            elif now - cand_since >= 0.25 and not getattr(self, "_desktop_switch_inflight", False):
                self._desktop_screen_candidate = (None, 0.0)
                self._desktop_switch_inflight = True
                threading.Thread(
                    target=self._switch_screen_from_desktop,
                    args=(hit,),
                    name="webrtc-desktop-screen-switch",
                    daemon=True,
                ).start()
        else:
            self._desktop_screen_candidate = (None, 0.0)

    @staticmethod
    def _normalize_mouse_button(button: object) -> str:
        """Strictly normalize mouse button names to left, right, or middle."""
        raw = str(button or "").strip().lower()
        return raw if raw in ("left", "right", "middle") else "left"

    @staticmethod
    def _mac_quartz_event_source(quartz_mod):
        """Return a private Quartz event source so synthetic flags stay isolated from HID state."""
        create = getattr(quartz_mod, "CGEventSourceCreate", None)
        private_state = getattr(quartz_mod, "kCGEventSourceStatePrivate", None)
        if create is not None and private_state is not None:
            try:
                return create(private_state)
            except Exception:
                return None
        return None

    @staticmethod
    def _mac_quartz_button_spec(quartz_mod, button: str):
        kinds = {
            "left": (quartz_mod.kCGMouseButtonLeft, quartz_mod.kCGEventLeftMouseDown, quartz_mod.kCGEventLeftMouseUp, quartz_mod.kCGEventLeftMouseDragged),
            "right": (quartz_mod.kCGMouseButtonRight, quartz_mod.kCGEventRightMouseDown, quartz_mod.kCGEventRightMouseUp, quartz_mod.kCGEventRightMouseDragged),
            "middle": (quartz_mod.kCGMouseButtonCenter, quartz_mod.kCGEventOtherMouseDown, quartz_mod.kCGEventOtherMouseUp, quartz_mod.kCGEventOtherMouseDragged),
        }
        return kinds.get(button, kinds["left"])

    def _mac_quartz_mouse_click(self, button: str, x=None, y=None, clicks: int = 1) -> bool:
        """Post explicit down/up Quartz mouse clicks with zero inherited modifier flags."""
        try:
            import Quartz

            btn = self._normalize_mouse_button(button)
            source = self._mac_quartz_event_source(Quartz)
            cg_button, down, up, _ = self._mac_quartz_button_spec(Quartz, btn)
            if x is None or y is None:
                loc = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
                pt = (loc.x, loc.y)
            else:
                pt = (x, y)
            for i in range(max(1, int(clicks))):
                for kind in (down, up):
                    event = Quartz.CGEventCreateMouseEvent(source, kind, pt, cg_button)
                    Quartz.CGEventSetFlags(event, 0)
                    Quartz.CGEventSetIntegerValueField(event, Quartz.kCGMouseEventClickState, i + 1)
                    Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)
            return True
        except Exception as exc:
            logger.debug("Quartz mouse click failed for button=%s: %s", button, exc)
            return False

    def _apply_webrtc_input(self, msg: dict) -> None:
        """Pointer input from the WebRTC data channel (already validated)."""
        if not pyautogui:
            return
        self._last_remote_input_ts = time.monotonic()
        with self._remote_control_lock:
            if msg["command"] == "scroll":
                self._webrtc_scroll(msg.get("dx", 0), msg.get("dy", 0))
                return
            button = self._normalize_mouse_button(msg.get("button"))
            held = getattr(self, "_webrtc_button_held", None)
            if msg["command"] == "mouse_down" and held:
                # Release any prior held button (e.g. lost right-click mouse_up) before pressing a new button.
                if platform.system() == "Darwin":
                    self._webrtc_mac_mouse("up", held)
                else:
                    pyautogui.mouseUp(button=held)
                self._webrtc_button_held = None
                held = None
            if "x" in msg and "y" in msg:
                if held and platform.system() == "Darwin":
                    # macOS only treats a held move as a drag when it is a "dragged" event.
                    self._webrtc_mac_mouse("drag", held, msg["x"], msg["y"], msg.get("screen_number", 1))
                else:
                    self._move_mouse_to(msg["x"], msg["y"], msg.get("screen_number", 1), instant=True)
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

        button = self._normalize_mouse_button(button)
        source = self._mac_quartz_event_source(Quartz)
        cg_button, down, up, dragged = self._mac_quartz_button_spec(Quartz, button)
        if action == "drag":
            x, y = self._clamp_to_screen(x, y, screen_number)
            event = Quartz.CGEventCreateMouseEvent(source, dragged, (x, y), cg_button)
            Quartz.CGEventSetFlags(event, 0)
        else:
            if x is not None and y is not None:
                px, py = self._clamp_to_screen(x, y, screen_number)
            else:
                loc = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
                px, py = loc.x, loc.y
            event = Quartz.CGEventCreateMouseEvent(source, down if action == "down" else up, (px, py), cg_button)
            Quartz.CGEventSetFlags(event, 0)
            if action == "down":
                now = time.monotonic()
                last = getattr(self, "_webrtc_last_press", None)
                near = last and last[1] == button and abs(last[2] - px) <= 6 and abs(last[3] - py) <= 6
                count = last[4] + 1 if near and now - last[0] <= 0.5 else 1
                self._webrtc_last_press = (now, button, px, py, count)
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
        """Answer a live-screen WebRTC offer, publish to SFU, or close the session, off the input lock."""
        command = data.get("command")
        request_id = data.get("request_id")
        command_data = data.get("data", {}) or {}
        session_id = str(command_data.get("session_id") or "")
        response = {"type": "remote_control_response", "command": command, "request_id": request_id}
        try:
            server = self._webrtc_screen_server()
            if command in ("webrtc_close", "webrtc_sfu_stop"):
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
                else:
                    screen = next(
                        (s for s in screens if s.get("screen_number") == screen_number),
                        None,
                    )
                    if not screen or not (screen.get("geometry") or {}).get("width"):
                        raise RuntimeError(f"Screen {screen_number} not found")
                    geometry = screen["geometry"]
                    displays = None

                if command == "set_active_screen":
                    self._last_remote_input_ts = time.monotonic()
                    self._active_remote_screen = {
                        "screen_number": 0 if all_screens else screen_number,
                        "all_screens": bool(all_screens),
                    }
                    switched = server.switch_screen(
                        geometry,
                        displays=displays if all_screens else None,
                        quality=command_data.get("quality"),
                    )
                    if not all_screens:
                        pt = switched.get("pointer")
                        if not isinstance(pt, dict) or not (
                            geometry["x"] <= pt.get("x", -1) < geometry["x"] + geometry["width"]
                            and geometry["y"] <= pt.get("y", -1) < geometry["y"] + geometry["height"]
                        ):
                            cx = geometry["x"] + geometry["width"] // 2
                            cy = geometry["y"] + geometry["height"] // 2
                            self._move_mouse_to(cx, cy, screen_number, instant=True)
                    response["data"] = {
                        "success": True,
                        "screen_number": 0 if all_screens else screen_number,
                        "all_screens": bool(all_screens),
                        **switched,
                    }
                elif command == "webrtc_sfu_start":
                    self._active_remote_screen = {
                        "screen_number": 0 if all_screens else screen_number,
                        "all_screens": bool(all_screens),
                    }
                    headers = {}
                    if command_data.get("sfu_token"):
                        headers["X-Decisions-SFU-Token"] = str(command_data["sfu_token"])
                    if all_screens:
                        extra_kwargs["displays"] = displays
                    response["data"] = {
                        **server.publish_whip(
                            command_data.get("whip_url"),
                            headers,
                            geometry,
                            session_id,
                            ice_servers=command_data.get("ice_servers"),
                            **extra_kwargs,
                        ),
                        "screen_number": 0 if all_screens else screen_number,
                        "all_screens": bool(all_screens),
                    }
                else:
                    self._active_remote_screen = {
                        "screen_number": 0 if all_screens else screen_number,
                        "all_screens": bool(all_screens),
                    }
                    if all_screens:
                        extra_kwargs["displays"] = displays
                    response["data"] = {
                        **server.answer(
                            command_data.get("sdp"),
                            command_data.get("type"),
                            geometry,
                            session_id,
                            ice_servers=command_data.get("ice_servers"),
                            **extra_kwargs,
                        ),
                        "screen_number": 0 if all_screens else screen_number,
                        "all_screens": bool(all_screens),
                    }
        except Exception as exc:
            reason = str(exc) or "Live screen setup timed out"
            logger.warning("WebRTC %s failed: %s", command, reason)
            response["error"] = reason
            response["data"] = {}
        self._send_websocket_message(response)

    def _webrtc_data_peer(self):
        """Lazily create the standalone data-only WebRTC peer (rpc + events)."""
        with _WEBRTC_DATA_PEER_LOCK:
            peer = getattr(self, "_webrtc_data_peer_instance", None)
            if peer is None:
                from distr.core.integrations.telegram.webrtc_data_peer import WebRTCDataPeer
                from distr.core.integrations.telegram.remote_chat_events import replay_events_since

                def _rpc_dispatch(msg: dict) -> dict:
                    req_id = msg.get("request_id")
                    payload = msg.get("data") if isinstance(msg.get("data"), dict) else msg
                    return self._execute_local_api_relay(payload, request_id=req_id)

                peer = WebRTCDataPeer(
                    _rpc_dispatch,
                    replay_handler=replay_events_since,
                )
                self._webrtc_data_peer_instance = peer
            return peer

    def _dispatch_webrtc_data(self, data: dict) -> None:
        """Answer or close the decoupled data-only WebRTC peer (works in App View + SFU)."""
        command = data.get("command")
        request_id = data.get("request_id")
        command_data = data.get("data", {}) or {}
        session_id = str(command_data.get("session_id") or "")
        response = {"type": "remote_control_response", "command": command, "request_id": request_id}
        try:
            peer = self._webrtc_data_peer()
            if command == "webrtc_data_close":
                response["data"] = {"success": True, "closed": peer.close(session_id or None)}
            else:
                response["data"] = peer.answer(
                    command_data.get("sdp"),
                    command_data.get("type") or "offer",
                    session_id,
                    ice_servers=command_data.get("ice_servers"),
                )
        except Exception as exc:
            reason = str(exc) or "WebRTC data channel setup failed"
            logger.warning("WebRTC data %s failed: %s", command, reason)
            response["error"] = reason
            response["data"] = {}
        self._send_websocket_message(response)

    def _dispatch_resume_events(self, data: dict) -> None:
        """Replay buffered chat/app events newer than since_seq after a reconnect."""
        from distr.core.integrations.telegram.remote_chat_events import (
            latest_event_seq,
            replay_events_since,
        )

        request_id = data.get("request_id")
        command_data = data.get("data", {}) or {}
        try:
            since_seq = int(command_data.get("since_seq") or 0)
        except (TypeError, ValueError):
            since_seq = 0
        events = replay_events_since(since_seq)
        self._send_websocket_message({
            "type": "remote_control_response",
            "command": "resume_events",
            "request_id": request_id,
            "data": {
                "success": True,
                "latest_seq": latest_event_seq(),
                "events": events,
            },
        })

    def _remote_e2ee_session(self):
        """Lazily create the silent ECDH P-256 E2EE session for WS fallback."""
        session = getattr(self, "_remote_e2ee_session_instance", None)
        if session is None:
            from distr.core.integrations.telegram.remote_e2ee import RemoteE2EESession

            session = RemoteE2EESession()
            self._remote_e2ee_session_instance = session
        return session

    def _dispatch_e2ee_hello(self, data: dict) -> None:
        """Complete silent ECDH P-256 handshake for zero-knowledge WS fallback."""
        request_id = data.get("request_id")
        command_data = data.get("data", {}) or {}
        response = {"type": "remote_control_response", "command": "e2ee_hello", "request_id": request_id}
        try:
            session = self._remote_e2ee_session()
            response["data"] = session.handle_hello(
                command_data.get("client_pub_b64") or "",
                curve=command_data.get("curve") or "P-256",
            )
        except Exception as exc:
            logger.warning("Remote E2EE handshake failed: %s", exc)
            response["error"] = str(exc) or "E2EE handshake failed"
            response["data"] = {}
        self._send_websocket_message(response)

