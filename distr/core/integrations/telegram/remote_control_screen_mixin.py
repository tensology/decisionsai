"""Remote control screen capture, cursor overlay, and response context mixin."""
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


class RemoteControlScreenMixin:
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

                source = self._mac_quartz_event_source(Quartz)
                event = Quartz.CGEventCreateMouseEvent(source, Quartz.kCGEventMouseMoved, (x, y), 0)
                Quartz.CGEventSetFlags(event, 0)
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
