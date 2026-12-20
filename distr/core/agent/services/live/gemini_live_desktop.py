"""Real-time Gemini Live API desktop session wired to DecisionsAI's Go sidecar.

Streams continuous resized desktop video frames (0.5-2.0 fps) and live PCM audio
or text steering directly into Gemini's BidiGenerateContent WebSocket, and
dispatches incoming tool calls immediately to the native Go sidecar and the
click-through PyQt6 ``ScreenAnnotationOverlay``.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import uuid
from typing import Any, Callable, Dict, List, Optional

from distr.core.capture import encode_jpeg
from distr.core.capture.live_frames import LiveFrames

logger = logging.getLogger("distr.core.agent.services.live.gemini_live_desktop")

DEFAULT_GEMINI_LIVE_MODEL = "gemini-2.5-flash-native-audio-preview-12-2025"
GEMINI_LIVE_WS_URL = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.BidiGenerateContent"
)

LIVE_DESKTOP_SYSTEM_INSTRUCTION = (
    "You are a real-time desktop collaborator watching the user's screen and listening live. "
    "Use the desktop tools directly to click, double-click, right-click, drag, type, press keys, "
    "scroll, focus or launch apps, and draw live transparent screen annotations (labels, boxes, "
    "arrows, checklists). All coordinates are normalized 0.0-1.0 fractions of screen width/height. "
    "Act quickly, recover immediately when a UI element shifts, ignore background chatter that is "
    "not directed at you, and always pause to confirm before irreversible actions like sending an "
    "email, deleting files, or submitting a payment."
)

DESKTOP_LIVE_FUNCTION_DECLARATIONS: List[Dict[str, Any]] = [
    {
        "name": "click",
        "description": "Click, double-click, or right-click at normalized screen coordinates (0.0-1.0).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "norm_x": {"type": "NUMBER"},
                "norm_y": {"type": "NUMBER"},
                "action": {"type": "STRING", "description": "click | double_click | right_click"},
            },
            "required": ["norm_x", "norm_y"],
        },
    },
    {
        "name": "drag",
        "description": "Drag from (from_norm_x, from_norm_y) to (to_norm_x, to_norm_y) to draw, scrub, or move.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "from_norm_x": {"type": "NUMBER"},
                "from_norm_y": {"type": "NUMBER"},
                "to_norm_x": {"type": "NUMBER"},
                "to_norm_y": {"type": "NUMBER"},
            },
            "required": ["from_norm_x", "from_norm_y", "to_norm_x", "to_norm_y"],
        },
    },
    {
        "name": "type_text",
        "description": "Type text into the focused field via fast clipboard paste.",
        "parameters": {
            "type": "OBJECT",
            "properties": {"text": {"type": "STRING"}},
            "required": ["text"],
        },
    },
    {
        "name": "press_keys",
        "description": "Press a key or shortcut combo (e.g. 'return', 'cmd,s', 'cmd,z').",
        "parameters": {
            "type": "OBJECT",
            "properties": {"keys": {"type": "STRING"}},
            "required": ["keys"],
        },
    },
    {
        "name": "scroll",
        "description": "Scroll up, down, left, or right at normalized coordinates.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "direction": {"type": "STRING"},
                "amount": {"type": "INTEGER"},
                "norm_x": {"type": "NUMBER"},
                "norm_y": {"type": "NUMBER"},
            },
            "required": ["direction"],
        },
    },
    {
        "name": "launch_app",
        "description": "Launch a desktop application by name (e.g. 'CapCut', 'Google Chrome', 'Finder').",
        "parameters": {
            "type": "OBJECT",
            "properties": {"executable": {"type": "STRING"}},
            "required": ["executable"],
        },
    },
    {
        "name": "focus_window",
        "description": "Bring an open app window to the front by process/app name.",
        "parameters": {
            "type": "OBJECT",
            "properties": {"process_name": {"type": "STRING"}},
            "required": ["process_name"],
        },
    },
    {
        "name": "annotate_screen",
        "description": "Draw a transparent click-through label, box, arrow, or checklist over the screen.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "kind": {"type": "STRING", "description": "label | box | arrow | checklist"},
                "text": {"type": "STRING"},
                "norm_x": {"type": "NUMBER"},
                "norm_y": {"type": "NUMBER"},
                "norm_w": {"type": "NUMBER"},
                "norm_h": {"type": "NUMBER"},
                "to_norm_x": {"type": "NUMBER"},
                "to_norm_y": {"type": "NUMBER"},
                "color": {"type": "STRING"},
                "font_size": {"type": "INTEGER"},
                "annotation_id": {"type": "STRING"},
            },
            "required": ["kind", "norm_x", "norm_y"],
        },
    },
    {
        "name": "clear_annotations",
        "description": "Clear one annotation by annotation_id, or all screen annotations if omitted.",
        "parameters": {
            "type": "OBJECT",
            "properties": {"annotation_id": {"type": "STRING"}},
        },
    },
]


def _validate_pinned_point(x: Any, y: Any, bounds: Any) -> tuple[int, int]:
    """Validate that desktop-point (x, y) lies strictly inside display_bounds."""
    if not isinstance(bounds, dict):
        raise ValueError("pinned_display_bounds_missing")
    bx, by = int(bounds["x"]), int(bounds["y"])
    bw, bh = int(bounds["width"]), int(bounds["height"])
    if bw <= 0 or bh <= 0:
        raise ValueError("pinned_display_bounds_invalid")
    if isinstance(x, bool) or isinstance(y, bool) or x is None or y is None:
        raise ValueError("pinned_display_coordinates_missing")
    ix, iy = int(x), int(y)
    if not (bx <= ix <= bx + bw - 1 and by <= iy <= by + bh - 1):
        raise ValueError(f"pinned_display_coordinates_out_of_bounds:({ix},{iy})")
    return ix, iy


def execute_live_desktop_tool(
    name: str,
    args: Dict[str, Any],
    *,
    sidecar_caller: Optional[Callable[..., Dict[str, Any]]] = None,
    require_pinned_coords: bool = False,
) -> Dict[str, Any]:
    """Execute one Gemini Live desktop tool call against the Go sidecar or overlay bus."""
    args = dict(args or {})
    tool_name = str(name or "").strip().lower()
    use_pinned = bool(require_pinned_coords or args.get("coordinate_space") == "desktop_points")
    bounds = args.get("display_bounds")

    if tool_name == "annotate_screen":
        from distr.core.agent.tools.input.computer_use_live import get_annotation_bus

        try:
            from distr.gui.screen_overlay import ensure_screen_overlay
            ensure_screen_overlay()
        except Exception:
            pass
        entry = get_annotation_bus().add_annotation(
            kind=str(args.get("kind") or "label"),
            text=str(args.get("text") or ""),
            norm_x=args.get("norm_x", 0.5),
            norm_y=args.get("norm_y", 0.5),
            norm_w=args.get("norm_w", 0.15),
            norm_h=args.get("norm_h", 0.08),
            to_x=args.get("to_norm_x", args.get("to_x")),
            to_y=args.get("to_norm_y", args.get("to_y")),
            color=str(args.get("color") or "cyan"),
            font_size=int(args.get("font_size") or 16),
            items=args.get("items"),
            annotation_id=args.get("annotation_id"),
        )
        return {"ok": True, "annotation_id": entry["id"], "kind": entry["kind"]}

    if tool_name == "clear_annotations":
        from distr.core.agent.tools.input.computer_use_live import get_annotation_bus

        removed = get_annotation_bus().clear_annotations(args.get("annotation_id"))
        return {"ok": True, "cleared": removed}

    call_sidecar = sidecar_caller
    if call_sidecar is None:
        from distr.core.agent.tools.input.sidecar_http import call_sidecar_tool
        call_sidecar = call_sidecar_tool

    try:
        if tool_name in ("click", "double_click", "right_click"):
            act = str(args.get("action") or tool_name).strip().lower()
            if act not in ("click", "double_click", "right_click"):
                act = "click"
            if use_pinned:
                px, py = _validate_pinned_point(args.get("x"), args.get("y"), bounds)
                # Omit norm_x/norm_y so the sidecar uses exact desktop-point (x, y) on the pinned display.
                res = call_sidecar("click_at", {"x": px, "y": py, "action": act}, timeout=10)
            else:
                res = call_sidecar(
                    "click_at",
                    {"norm_x": float(args.get("norm_x", 0.5)), "norm_y": float(args.get("norm_y", 0.5)), "action": act},
                    timeout=10,
                )
            return {"ok": bool(res.get("success", True)), "result": res}

        if tool_name == "drag":
            if use_pinned:
                fx, fy = _validate_pinned_point(args.get("from_x"), args.get("from_y"), bounds)
                tx, ty = _validate_pinned_point(args.get("to_x"), args.get("to_y"), bounds)
                # Omit *_norm_* so the sidecar drags using exact pinned desktop points.
                res = call_sidecar(
                    "drag_to",
                    {"from_x": fx, "from_y": fy, "to_x": tx, "to_y": ty},
                    timeout=15,
                )
            else:
                res = call_sidecar(
                    "drag_to",
                    {
                        "from_norm_x": float(args.get("from_norm_x", 0.5)),
                        "from_norm_y": float(args.get("from_norm_y", 0.5)),
                        "to_norm_x": float(args.get("to_norm_x", 0.5)),
                        "to_norm_y": float(args.get("to_norm_y", 0.5)),
                    },
                    timeout=15,
                )
            return {"ok": bool(res.get("success", True)), "result": res}

        if tool_name == "type_text":
            res = call_sidecar("type_clipboard", {"text": str(args.get("text") or "")}, timeout=15)
            return {"ok": bool(res.get("success", True)), "result": res}

        if tool_name == "press_keys":
            res = call_sidecar("press_keys", {"keys": str(args.get("keys") or "")}, timeout=10)
            return {"ok": bool(res.get("success", True)), "result": res}

        if tool_name == "scroll":
            params: Dict[str, Any] = {
                "direction": str(args.get("direction") or "down"),
                "amount": int(args.get("amount") or 3),
            }
            if use_pinned:
                px, py = _validate_pinned_point(args.get("x"), args.get("y"), bounds)
                params["x"] = px
                params["y"] = py
            elif "norm_x" in args:
                params["norm_x"] = float(args["norm_x"])
                params["norm_y"] = float(args.get("norm_y", 0.5))
            res = call_sidecar("scroll", params, timeout=10)
            return {"ok": bool(res.get("success", True)), "result": res}

        if tool_name == "launch_app":
            res = call_sidecar("launch_app", {"executable": str(args.get("executable") or "")}, timeout=15)
            return {"ok": bool(res.get("success", True)), "result": res}

        if tool_name == "focus_window":
            from distr.core.agent.tools.input.window_ops import resolve_window_pid

            pid, _ = resolve_window_pid(None, str(args.get("process_name") or ""), "", "")
            res = call_sidecar("focus_window", {"pid": pid}, timeout=10)
            return {"ok": bool(res.get("success", True)), "pid": pid}

        return {"ok": False, "error": f"Unknown live desktop tool: {tool_name}"}
    except Exception as exc:
        logger.warning("GeminiLiveDesktop: tool %s failed: %s", tool_name, exc)
        return {"ok": False, "error": str(exc)}


class GeminiLiveDesktopSession:
    """Bidirectional Gemini Live WebSocket session with screen streaming and sidecar tool dispatch."""

    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        fps: float = 1.0,
        response_modalities: Optional[List[str]] = None,
        on_text: Optional[Callable[[str], None]] = None,
        on_audio: Optional[Callable[[bytes], None]] = None,
        sidecar_caller: Optional[Callable[..., Dict[str, Any]]] = None,
    ) -> None:
        self.session_id = f"gemini-live-{uuid.uuid4().hex[:8]}"
        self.api_key = (api_key or "").strip() or self._resolve_api_key()
        self.model = (model or "").strip() or self._resolve_model()
        self.fps = max(0.25, min(2.0, float(fps or 1.0)))
        self.response_modalities = list(response_modalities or ["TEXT"])
        self.on_text = on_text
        self.on_audio = on_audio
        self._sidecar_caller = sidecar_caller
        self._frames = LiveFrames()
        self._ws = None
        self._running = False
        self._tasks: List[asyncio.Task] = []

    @staticmethod
    def _resolve_api_key() -> str:
        env_key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
        if env_key:
            return env_key
        try:
            from distr.core.settings import load_settings_from_db

            return str((load_settings_from_db() or {}).get("gemini_key") or "").strip()
        except Exception:
            return ""

    @staticmethod
    def _resolve_model() -> str:
        try:
            from distr.core.settings import load_settings_from_db

            configured = str((load_settings_from_db() or {}).get("gemini_live_model") or "").strip()
            if configured:
                return configured
        except Exception:
            pass
        return DEFAULT_GEMINI_LIVE_MODEL

    def build_setup_payload(self) -> Dict[str, Any]:
        model_ref = self.model if self.model.startswith("models/") else f"models/{self.model}"
        return {
            "setup": {
                "model": model_ref,
                "generationConfig": {"responseModalities": self.response_modalities},
                "systemInstruction": {
                    "parts": [{"text": LIVE_DESKTOP_SYSTEM_INSTRUCTION}],
                },
                "tools": [{"functionDeclarations": DESKTOP_LIVE_FUNCTION_DECLARATIONS}],
            }
        }

    async def start(self, ws_connect: Optional[Callable[..., Any]] = None) -> None:
        if not self.api_key:
            raise RuntimeError("Gemini API key is required for Gemini Live desktop mode (set gemini_key in Settings).")
        if ws_connect is None:
            import websockets
            ws_connect = websockets.connect

        url = f"{GEMINI_LIVE_WS_URL}?key={self.api_key}"
        self._ws = await ws_connect(url, max_size=16 * 1024 * 1024)
        await self._ws.send(json.dumps(self.build_setup_payload()))
        self._running = True

        from distr.core.agent.tools.input.computer_use_live import mark_computer_use_active

        mark_computer_use_active(self.session_id, True)
        self._tasks = [
            asyncio.create_task(self._receive_loop(), name=f"{self.session_id}-recv"),
            asyncio.create_task(self._screen_stream_loop(), name=f"{self.session_id}-screen"),
        ]
        logger.info("GeminiLiveDesktop[%s]: connected (model=%s, fps=%.2f)", self.session_id, self.model, self.fps)

    async def send_text(self, text: str) -> None:
        if not self._ws or not self._running or not str(text or "").strip():
            return
        await self._ws.send(json.dumps({
            "clientContent": {
                "turns": [{"role": "user", "parts": [{"text": str(text).strip()}]}],
                "turnComplete": True,
            }
        }))

    async def send_audio_chunk(self, pcm16_bytes: bytes, sample_rate: int = 16000) -> None:
        if not self._ws or not self._running or not pcm16_bytes:
            return
        await self._ws.send(json.dumps({
            "realtimeInput": {
                "mediaChunks": [{
                    "mimeType": f"audio/pcm;rate={int(sample_rate)}",
                    "data": base64.b64encode(pcm16_bytes).decode("ascii"),
                }]
            }
        }))

    async def send_screen_frame(self, jpeg_b64: str) -> None:
        if not self._ws or not self._running or not jpeg_b64:
            return
        await self._ws.send(json.dumps({
            "realtimeInput": {
                "mediaChunks": [{"mimeType": "image/jpeg", "data": jpeg_b64}]
            }
        }))

    async def _screen_stream_loop(self) -> None:
        interval = 1.0 / self.fps
        while self._running:
            try:
                jpeg_b64 = await asyncio.to_thread(self._capture_frame_b64)
                if jpeg_b64:
                    await self.send_screen_frame(jpeg_b64)
            except asyncio.CancelledError:
                break
            except Exception:
                logger.debug("GeminiLiveDesktop[%s]: frame capture skipped", self.session_id, exc_info=True)
            await asyncio.sleep(interval)

    def _capture_frame_b64(self) -> str:
        call_sidecar = self._sidecar_caller
        if call_sidecar is None:
            from distr.core.agent.tools.input.sidecar_http import call_sidecar_tool
            call_sidecar = call_sidecar_tool
        res = call_sidecar("capture_screen", {"format": "jpeg", "max_width": 1280}, timeout=5)
        image = self._frames.prepare(res or {})
        return base64.b64encode(encode_jpeg(image)).decode("ascii") if image else ""

    async def handle_server_message(self, message: Dict[str, Any]) -> None:
        """Process one decoded JSON message from Gemini Live (toolCall or serverContent)."""
        tool_call = message.get("toolCall")
        if isinstance(tool_call, dict):
            fn_calls = tool_call.get("functionCalls") or []
            responses = []
            for call in fn_calls:
                cid = str(call.get("id") or "")
                fname = str(call.get("name") or "")
                fargs = call.get("args") if isinstance(call.get("args"), dict) else {}
                outcome = await asyncio.to_thread(
                    execute_live_desktop_tool,
                    fname,
                    fargs,
                    sidecar_caller=self._sidecar_caller,
                )
                responses.append({"id": cid, "name": fname, "response": outcome})
            if responses and self._ws is not None:
                await self._ws.send(json.dumps({"toolResponse": {"functionResponses": responses}}))

        server_content = message.get("serverContent")
        if isinstance(server_content, dict):
            model_turn = server_content.get("modelTurn") or {}
            for part in model_turn.get("parts") or []:
                if isinstance(part, dict):
                    if part.get("text") and self.on_text:
                        self.on_text(str(part["text"]))
                    inline = part.get("inlineData")
                    if isinstance(inline, dict) and inline.get("data") and self.on_audio:
                        try:
                            self.on_audio(base64.b64decode(inline["data"]))
                        except Exception:
                            pass

    async def _receive_loop(self) -> None:
        while self._running and self._ws is not None:
            try:
                raw = await self._ws.recv()
                if not raw:
                    continue
                msg = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
                if isinstance(msg, dict):
                    await self.handle_server_message(msg)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.info("GeminiLiveDesktop[%s]: receive loop ended (%s)", self.session_id, exc)
                self._running = False
                break

    async def stop(self) -> None:
        self._running = False
        for task in self._tasks:
            task.cancel()
        self._tasks.clear()
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None
        from distr.core.agent.tools.input.computer_use_live import (
            get_annotation_bus,
            mark_computer_use_active,
        )

        mark_computer_use_active(self.session_id, False)
        get_annotation_bus().clear_annotations()
        logger.info("GeminiLiveDesktop[%s]: stopped", self.session_id)
