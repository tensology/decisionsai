"""Production Start/Stop runtime bridge for the Live Eyes & Ears floating panel.

Connects ``LiveDesktopPanel`` to:
- Explicitly selected pinned display capture (fail-closed, no fallback)
- Explicitly selected microphone 16 kHz mono PCM16 stream
- Optional Mac system audio (48 kHz stereo ScreenCaptureKit helper downmixed to 16 kHz mono)
- 24 kHz mono PCM16 voice output sink with instant barge-in / interruption flush and clean Stop
- Provider-swappable live S2S sessions via ``create_live_s2s_session``
- Background ``run_live_desktop`` asyncio loop with Qt signal marshaling
- Pinned-display action coordinate mapping (offsetting into non-primary display bounds, fail-closed)
- Interruptible CONFIRM verdict prompt defaulting to deny on cancel / interrupt / Stop
- Transparent click-through visual overlay (``CopilotAnnotationState`` / ``create_qt_copilot_overlay``)
- Physical human mouse yield monitoring (``MouseYieldMonitor``) during desktop control
"""

from __future__ import annotations

import asyncio
import base64
from collections import deque
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
import inspect
from io import BytesIO
import logging
import math
import os
import threading
import time
import uuid
from typing import Any, Optional

import numpy as np
from PIL import Image
from PyQt6 import QtCore, QtGui, QtWidgets

from distr.core.agent.services.live.gemini_live_desktop import (
    DESKTOP_LIVE_FUNCTION_DECLARATIONS,
    LIVE_DESKTOP_SYSTEM_INSTRUCTION,
)
from distr.core.agent.services.s2s import create_live_s2s_session, run_live_desktop
from distr.core.agent.services.s2s.gemini_live_duplex import LiveDuplexEvent, OUT_RATE_HZ
from distr.core.capture.live_frames import DisplayUnavailableError
from distr.core.safety.acting_lease import desktop_acting_lease
from distr.core.safety.computer_gate import GateVerdict, SafetyGate
from distr.gui.copilot_overlay import (
    create_qt_live_caption,
    CopilotAnnotationState,
    MouseYieldMonitor,
    create_qt_copilot_overlay,
)
from distr.gui.oracle.live_panel import LiveDisplayOption, LiveMicOption, LiveSessionSelection

logger = logging.getLogger(__name__)


def downmix_48k_stereo_to_16k_mono(pcm48_stereo: bytes) -> bytes:
    """Convert 48 kHz 2-channel s16le PCM to 16 kHz mono s16le PCM (exact 3:1 decimation)."""
    if not pcm48_stereo:
        return b""
    frame_bytes = 4  # 2 channels * 2 bytes
    usable = (len(pcm48_stereo) // frame_bytes) * frame_bytes
    if usable == 0:
        return b""
    samples = np.frombuffer(pcm48_stereo[:usable], dtype=np.int16).reshape(-1, 2)
    mono48 = ((samples[:, 0].astype(np.int32) + samples[:, 1].astype(np.int32)) // 2).astype(np.int16)
    usable_blocks = (mono48.size // 3) * 3
    if usable_blocks == 0:
        return b""
    mono16 = mono48[:usable_blocks].reshape(-1, 3).mean(axis=1)
    return np.clip(np.rint(mono16), -32768, 32767).astype(np.int16).tobytes()


class PointerConfinementError(ValueError):
    """Raised when a pointer action cannot be safely confined to the pinned display."""


_RAW_COORD_KEYS: frozenset[str] = frozenset(
    {"x", "y", "from_x", "from_y", "to_x", "to_y", "screen_x", "screen_y", "abs_x", "abs_y", "pixel_x", "pixel_y"}
)
_POINT_REQUIRED_TOOLS: frozenset[str] = frozenset(
    {"click", "double_click", "right_click", "mouse_move", "move", "hover", "point"}
)
_DRAG_TOOLS: frozenset[str] = frozenset({"drag", "drag_to"})
_SCROLL_TOOLS: frozenset[str] = frozenset({"scroll"})
_POINTER_TOOLS: frozenset[str] = _POINT_REQUIRED_TOOLS | _DRAG_TOOLS | _SCROLL_TOOLS
_CLICK_TOOLS: frozenset[str] = frozenset({"click", "double_click", "right_click"})
_KEYBOARD_TOOLS: frozenset[str] = frozenset({"type_text", "press_keys"})
_AGENT_KEYBOARD_GRACE_S = 0.35


def _parse_unit_norm(value: Any, name: str) -> float:
    """Validate a strict normalized coordinate in [0.0, 1.0]; reject bools, NaN, inf, out-of-range."""
    if isinstance(value, bool) or value is None:
        raise PointerConfinementError(f"Invalid coordinate {name!r}: must be a finite number in [0.0, 1.0].")
    try:
        f = float(value)
    except (TypeError, ValueError) as exc:
        raise PointerConfinementError(f"Invalid coordinate {name!r}: not numeric.") from exc
    if not math.isfinite(f) or f < 0.0 or f > 1.0:
        raise PointerConfinementError(f"Coordinate {name!r}={f!r} is outside [0.0, 1.0].")
    return f


def _validate_display_mapping(
    display: Optional[LiveDisplayOption],
    *,
    screenshot_size: Optional[tuple[int, int]] = None,
) -> tuple[int, int, int, int, float]:
    """Validate pinned display point bounds and Retina scale factor; fail closed if unknown."""
    if display is None:
        raise PointerConfinementError("No pinned display selected; refusing pointer action.")
    try:
        bx, by = int(display.x), int(display.y)
        bw, bh = int(display.width), int(display.height)
    except (TypeError, ValueError) as exc:
        raise PointerConfinementError("Pinned display bounds are invalid.") from exc
    if bw <= 0 or bh <= 0:
        raise PointerConfinementError("Pinned display dimensions must be positive.")

    sf = getattr(display, "scale_factor", None)
    if sf is None or isinstance(sf, bool):
        raise PointerConfinementError("Unknown display scale_factor; refusing pointer action (fail closed).")
    try:
        scale = float(sf)
    except (TypeError, ValueError) as exc:
        raise PointerConfinementError("Invalid display scale_factor.") from exc
    if not math.isfinite(scale) or scale < 0.5 or scale > 4.0:
        raise PointerConfinementError(f"Unsupported display scale_factor {scale!r}; refusing pointer action.")

    if screenshot_size is not None:
        sw, sh = int(screenshot_size[0]), int(screenshot_size[1])
        if sw <= 0 or sh <= 0:
            raise PointerConfinementError("Invalid screenshot dimensions; refusing pointer action.")
        expected_pw = bw * scale
        expected_ph = bh * scale
        # Accept native pixel dimensions OR proportionally downscaled frames matching display aspect ratio.
        display_aspect = bw / float(bh)
        shot_aspect = sw / float(sh)
        if abs(display_aspect - shot_aspect) > 0.03:
            raise PointerConfinementError(
                f"Screenshot aspect ({sw}x{sh}) does not match pinned display ({bw}x{bh} @ {scale}x)."
            )
        if sw > expected_pw + 2 or sh > expected_ph + 2:
            raise PointerConfinementError(
                f"Screenshot size ({sw}x{sh}) exceeds pinned display native pixels ({expected_pw:.0f}x{expected_ph:.0f})."
            )

    return bx, by, bw, bh, scale


def map_action_to_pinned_display(
    tool_name: str,
    args: Mapping[str, Any],
    display: Optional[LiveDisplayOption],
    *,
    screenshot_size: Optional[tuple[int, int]] = None,
) -> dict[str, Any]:
    """Strictly confine pointer actions to ``display`` desktop points and native pixels.

    - Rejects raw coordinate overrides (x/y/from_x/to_x/screen_x/abs_x/pixel_x).
    - Rejects missing, partial, non-finite, boolean, or out-of-range ([0, 1]) coordinates.
    - Validates Retina/mixed-scale display bounds and fails closed when scale or mapping is unknown.
    - Keyboard/non-pointer tools pass through with display metadata attached (keyboard focus is OS-global).
    """
    tool = (tool_name or "").strip().lower()
    raw = dict(args or {})

    if tool not in _POINTER_TOOLS:
        # Non-pointer tools (type_text, press_keys, launch_app, focus_window, annotate_screen, clear_annotations)
        if display is not None:
            raw["display_id"] = display.display_id
        return raw

    # Reject any raw/unnormalized coordinate keys on pointer tools
    forbidden = _RAW_COORD_KEYS.intersection(raw.keys())
    if forbidden:
        raise PointerConfinementError(
            f"Raw coordinate keys {sorted(forbidden)} are forbidden on pointer action {tool!r}; use normalized [0, 1] coordinates."
        )

    bx, by, bw, bh, scale = _validate_display_mapping(display, screenshot_size=screenshot_size)
    pw = max(1, round(bw * scale))
    ph = max(1, round(bh * scale))

    def _to_point_and_pixel(nx: float, ny: float) -> tuple[int, int, int, int]:
        # Derive native screenshot pixel first (uniform binning over [0, 1]), then
        # derive the containing desktop point directly from that pixel so point and
        # pixel targets never diverge under round-half-to-even or mixed scales.
        px_px = min(pw - 1, max(0, int(math.floor(nx * pw))))
        py_px = min(ph - 1, max(0, int(math.floor(ny * ph))))
        px_pt = bx + min(bw - 1, max(0, int(math.floor(px_px / scale))))
        py_pt = by + min(bh - 1, max(0, int(math.floor(py_px / scale))))
        return px_pt, py_pt, px_px, py_px

    mapped = dict(raw)

    if tool in _POINT_REQUIRED_TOOLS:
        if "norm_x" not in raw or "norm_y" not in raw:
            raise PointerConfinementError(f"Pointer action {tool!r} requires both norm_x and norm_y.")
        nx = _parse_unit_norm(raw["norm_x"], "norm_x")
        ny = _parse_unit_norm(raw["norm_y"], "norm_y")
        x_pt, y_pt, x_px, y_px = _to_point_and_pixel(nx, ny)
        mapped["norm_x"] = nx
        mapped["norm_y"] = ny
        mapped["x"] = x_pt
        mapped["y"] = y_pt
        mapped["pixel_x"] = x_px
        mapped["pixel_y"] = y_px
    elif tool in _DRAG_TOOLS:
        req = ("from_norm_x", "from_norm_y", "to_norm_x", "to_norm_y")
        if any(k not in raw for k in req):
            raise PointerConfinementError(f"Drag action {tool!r} requires all four normalized coordinates {req}.")
        fnx = _parse_unit_norm(raw["from_norm_x"], "from_norm_x")
        fny = _parse_unit_norm(raw["from_norm_y"], "from_norm_y")
        tnx = _parse_unit_norm(raw["to_norm_x"], "to_norm_x")
        tny = _parse_unit_norm(raw["to_norm_y"], "to_norm_y")
        fx_pt, fy_pt, fx_px, fy_px = _to_point_and_pixel(fnx, fny)
        tx_pt, ty_pt, tx_px, ty_px = _to_point_and_pixel(tnx, tny)
        mapped.update(
            {
                "from_norm_x": fnx,
                "from_norm_y": fny,
                "to_norm_x": tnx,
                "to_norm_y": tny,
                "from_x": fx_pt,
                "from_y": fy_pt,
                "to_x": tx_pt,
                "to_y": ty_pt,
                "from_pixel_x": fx_px,
                "from_pixel_y": fy_px,
                "to_pixel_x": tx_px,
                "to_pixel_y": ty_px,
            }
        )
    elif tool in _SCROLL_TOOLS:
        has_x = "norm_x" in raw
        has_y = "norm_y" in raw
        if has_x != has_y:
            raise PointerConfinementError("Scroll action received partial coordinates; supply both norm_x and norm_y or neither.")
        nx = _parse_unit_norm(raw["norm_x"], "norm_x") if has_x else 0.5
        ny = _parse_unit_norm(raw["norm_y"], "norm_y") if has_y else 0.5
        x_pt, y_pt, x_px, y_px = _to_point_and_pixel(nx, ny)
        mapped["norm_x"] = nx
        mapped["norm_y"] = ny
        mapped["x"] = x_pt
        mapped["y"] = y_pt
        mapped["pixel_x"] = x_px
        mapped["pixel_y"] = y_px

    mapped["display_id"] = display.display_id
    mapped["display_bounds"] = {"x": bx, "y": by, "width": bw, "height": bh}
    mapped["scale_factor"] = scale
    mapped["coordinate_space"] = "desktop_points"
    return mapped


def compute_union_bounds(displays: Sequence[LiveDisplayOption]) -> Optional[dict[str, int]]:
    """Compute exact desktop-point union geometry across all opted-in displays (including negative origins)."""
    if not displays:
        return None
    min_x = min(int(d.x) for d in displays)
    min_y = min(int(d.y) for d in displays)
    max_x = max(int(d.x) + int(d.width) for d in displays)
    max_y = max(int(d.y) + int(d.height) for d in displays)
    if max_x <= min_x or max_y <= min_y:
        return None
    return {"x": min_x, "y": min_y, "width": max_x - min_x, "height": max_y - min_y}


def map_action_to_opted_in_displays(
    tool_name: str,
    args: Mapping[str, Any],
    displays: Sequence[LiveDisplayOption],
    *,
    active_display_id: Optional[str] = None,
    screenshot_sizes: Optional[Mapping[str, tuple[int, int]]] = None,
) -> dict[str, Any]:
    """Resolve and strictly confine a pointer action to an explicitly opted-in display.

    - If ``display_id`` is provided in ``args``, it MUST belong to ``displays`` (rejects unshared or hotplugged displays).
    - If ``len(displays) == 1`` and ``display_id`` is omitted, targets that display.
    - If ``len(displays) > 1`` and ``display_id`` is omitted, uses ``active_display_id`` if set and opted-in;
      otherwise fails closed with ``PointerConfinementError`` (never guesses a display).
    """
    tool = (tool_name or "").strip().lower()
    raw = dict(args or {})
    if tool not in _POINTER_TOOLS:
        if active_display_id:
            raw.setdefault("display_id", str(active_display_id))
        elif len(displays) == 1:
            raw.setdefault("display_id", displays[0].display_id)
        return raw

    if not displays:
        raise PointerConfinementError("No displays are shared; refusing pointer action.")

    by_id = {str(d.display_id): d for d in displays}
    requested_id = raw.get("display_id")
    if requested_id is not None and str(requested_id).strip():
        req_key = str(requested_id).strip()
        if req_key not in by_id:
            raise PointerConfinementError(
                f"Target display {req_key!r} is not in the opted-in displays {sorted(by_id.keys())}; refusing pointer action."
            )
        target = by_id[req_key]
    elif len(displays) == 1:
        target = displays[0]
    elif active_display_id is not None and str(active_display_id) in by_id:
        target = by_id[str(active_display_id)]
    else:
        raise PointerConfinementError(
            "Ambiguous pointer target across multiple shared displays; specify display_id or switch active display."
        )

    shot_size = (screenshot_sizes or {}).get(target.display_id)
    return map_action_to_pinned_display(tool, raw, target, screenshot_size=shot_size)


class LiveAudioOutputSink:
    """24 kHz mono PCM16 voice output sink with instant barge-in flush and clean close."""

    def __init__(
        self,
        *,
        sample_rate: int = OUT_RATE_HZ,
        device: Optional[str] = None,
        stream_factory: Optional[Callable[..., Any]] = None,
    ) -> None:
        self.sample_rate = int(sample_rate)
        self.device = None if not device or str(device).strip().lower() == "system default" else str(device).strip()
        self._lock = threading.Lock()
        self._buf: deque[bytes] = deque()
        self._closed = False
        self._stream: Any = None
        self._stream_factory = stream_factory

    def start(self) -> None:
        if self._stream is not None or self._closed:
            return
        kwargs: dict[str, Any] = {
            "samplerate": self.sample_rate,
            "channels": 1,
            "dtype": "int16",
            "callback": self._audio_callback,
        }
        if self.device is not None:
            kwargs["device"] = self.device
        if self._stream_factory is not None:
            self._stream = self._stream_factory(**kwargs)
        else:
            import sounddevice as sd

            kwargs["blocksize"] = 480
            self._stream = sd.RawOutputStream(**kwargs)
        if hasattr(self._stream, "start"):
            self._stream.start()

    def _audio_callback(self, outdata, frames, time_info, status) -> None:
        needed = int(frames) * 2  # mono s16le
        out = bytearray()
        with self._lock:
            while len(out) < needed and self._buf:
                head = self._buf[0]
                take = needed - len(out)
                if len(head) <= take:
                    out.extend(self._buf.popleft())
                else:
                    out.extend(head[:take])
                    self._buf[0] = head[take:]
        if len(out) < needed:
            out.extend(b"\x00" * (needed - len(out)))
        outdata[:] = bytes(out)

    def write(self, pcm_bytes: bytes) -> None:
        if not pcm_bytes or self._closed:
            return
        with self._lock:
            self._buf.append(bytes(pcm_bytes))

    def flush(self) -> None:
        """Immediately discard buffered output audio on barge-in or interruption."""
        with self._lock:
            self._buf.clear()

    def buffered_bytes(self) -> int:
        with self._lock:
            return sum(len(chunk) for chunk in self._buf)

    def close(self) -> None:
        self._closed = True
        self.flush()
        stream = self._stream
        self._stream = None
        if stream is not None:
            try:
                if hasattr(stream, "abort"):
                    stream.abort()
                elif hasattr(stream, "stop"):
                    stream.stop()
                if hasattr(stream, "close"):
                    stream.close()
            except Exception:
                pass


def _resolve_live_api_key(provider: str) -> str:
    norm = (provider or "").strip().lower()
    env_keys = {
        "openrouter": ("OPENROUTER_API_KEY",),
        "openai": ("OPENAI_API_KEY",),
        "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    }
    db_keys = {
        "openrouter": "openrouter_key",
        "openai": "openai_key",
        "gemini": "gemini_key",
    }
    canonical = (
        "openrouter"
        if norm in ("openrouter", "openrouter-realtime", "openrouter_realtime")
        else "openai"
        if norm in ("openai", "openai-realtime", "openai_realtime")
        else "gemini"
        if norm in ("gemini", "gemini-live", "gemini-live-duplex", "gemini_live_duplex")
        else ""
    )
    if not canonical:
        return ""
    for env_name in env_keys[canonical]:
        val = (os.environ.get(env_name) or "").strip()
        if val:
            return val
    try:
        from distr.core.utils import load_settings_from_db

        return str((load_settings_from_db() or {}).get(db_keys[canonical]) or "").strip()
    except Exception:
        return ""


def _default_pinned_display_capture(display: LiveDisplayOption) -> Callable[[], Mapping[str, Any]]:
    """Build a fail-closed capture callable pinned strictly to ``display``."""
    from distr.core.integrations.telegram.webrtc_screen import ScreenGrabber

    geo: dict[str, Any] = {
        "x": int(display.x),
        "y": int(display.y),
        "width": int(display.width),
        "height": int(display.height),
    }
    try:
        geo["display_id"] = int(display.display_id)
    except (TypeError, ValueError):
        pass
    grabber = ScreenGrabber(geo)

    def _capture() -> Mapping[str, Any]:
        frame, fmt = grabber._grab_one(geo)
        if frame is None:
            raise DisplayUnavailableError(
                f'Pinned display "{display.name}" [id {display.display_id}] disconnected.'
            )
        if fmt == "bgra":
            rgb = frame[:, :, [2, 1, 0]]
        else:
            rgb = frame
        img = Image.fromarray(rgb, mode="RGB")
        buf = BytesIO()
        img.save(buf, format="PNG")
        return {
            "data": base64.b64encode(buf.getvalue()).decode("ascii"),
            "mime_type": "image/png",
            "display_id": display.display_id,
            "secure_rects": [],
        }

    return _capture


def _default_multi_display_capture(displays: Sequence[LiveDisplayOption]) -> Callable[[], Mapping[str, Any]]:
    """Build a fail-closed capture callable covering all explicitly opted-in displays."""
    if len(displays) == 1:
        return _default_pinned_display_capture(displays[0])

    from distr.core.integrations.telegram.webrtc_screen import (
        ScreenGrabber,
        composite_display_frames,
        union_geometry,
    )

    geos: list[dict[str, Any]] = []
    grabbers: list[tuple[LiveDisplayOption, dict[str, Any], ScreenGrabber]] = []
    for disp in displays:
        geo: dict[str, Any] = {
            "x": int(disp.x),
            "y": int(disp.y),
            "width": int(disp.width),
            "height": int(disp.height),
        }
        try:
            geo["display_id"] = int(disp.display_id)
        except (TypeError, ValueError):
            pass
        geos.append(geo)
        grabbers.append((disp, geo, ScreenGrabber(geo)))

    union = union_geometry(geos)
    scale = min(1.0, 1280.0 / max(1, union["width"]))

    def _capture() -> Mapping[str, Any]:
        parts = []
        for disp, geo, grabber in grabbers:
            frame, fmt = grabber._grab_one(geo)
            if frame is None:
                raise DisplayUnavailableError(
                    f'Opted-in display "{disp.name}" [id {disp.display_id}] disconnected.'
                )
            parts.append((geo, frame, fmt))
        canvas, fmt = composite_display_frames(union, parts, scale=scale)
        rgb = canvas[:, :, [2, 1, 0]] if fmt == "bgra" else canvas
        img = Image.fromarray(rgb)
        buf = BytesIO()
        img.save(buf, format="PNG")
        return {
            "data": base64.b64encode(buf.getvalue()).decode("ascii"),
            "mime_type": "image/png",
            "display_ids": [d.display_id for d in displays],
            "secure_rects": [],
        }

    return _capture


async def _default_mic_stream(mic: LiveMicOption, stop_flag: threading.Event) -> AsyncIterator[bytes]:
    """Yield 16 kHz mono PCM16 chunks from the Decisions-configured microphone."""
    import queue as _queue
    import sounddevice as sd

    q: "_queue.Queue[bytes]" = _queue.Queue(maxsize=32)
    raw_id = (mic.device_id or "").strip()
    dev_idx: int | str | None
    if not raw_id or raw_id.lower() == "system default":
        dev_idx = None
    else:
        try:
            dev_idx = int(raw_id)
        except (TypeError, ValueError):
            dev_idx = raw_id

    def _cb(indata, frames, time_info, status):
        if stop_flag.is_set():
            return
        try:
            q.put_nowait(bytes(indata))
        except _queue.Full:
            pass

    kwargs: dict[str, Any] = {
        "samplerate": 16_000,
        "channels": 1,
        "dtype": "int16",
        "blocksize": 1600,
        "callback": _cb,
    }
    if dev_idx is not None:
        kwargs["device"] = dev_idx
    stream = sd.RawInputStream(**kwargs)
    stream.start()
    try:
        while not stop_flag.is_set():
            try:
                chunk = await asyncio.to_thread(q.get, True, 0.1)
                if chunk:
                    yield chunk
            except _queue.Empty:
                continue
    finally:
        try:
            stream.stop()
            stream.close()
        except Exception:
            pass


async def _default_system_audio_stream(stop_flag: threading.Event) -> AsyncIterator[bytes]:
    """Yield 16 kHz mono PCM16 chunks from macOS ScreenCaptureKit helper."""
    from distr.core.integrations.telegram.webrtc_screen import (
        _SystemAudioPump,
        system_audio_helper_path,
    )

    helper = system_audio_helper_path()
    if not helper:
        return
    pump = _SystemAudioPump(helper)
    try:
        while not stop_flag.is_set():
            raw48 = await asyncio.to_thread(pump.read_frame_bytes)
            mono16 = downmix_48k_stereo_to_16k_mono(raw48)
            if mono16:
                yield mono16
            await asyncio.sleep(0.02)
    finally:
        pump.stop()


# Read-only Live (desktop control off): the model sees the screen and hears the user,
# but has no desktop tools, so it must not claim to click or type.
LIVE_READONLY_SYSTEM_INSTRUCTION = (
    "You are a real-time desktop collaborator watching the user's screen and listening live. "
    "Desktop control is off: you cannot click, type, or press keys, so never claim to have done so. "
    "You may draw live transparent screen annotations (labels, boxes, arrows, checklists) to point "
    "things out. All coordinates are normalized 0.0-1.0 fractions of screen width/height. "
    "Keep replies short, and ignore background chatter that is not directed at you."
)


class LiveDesktopRuntimeBridge(QtCore.QObject):
    """Bridges ``LiveDesktopPanel`` Start/Stop/Interrupt/Confirm to ``run_live_desktop``."""

    event_received = QtCore.pyqtSignal(object)  # LiveDuplexEvent
    confirmation_requested = QtCore.pyqtSignal(str, str, dict, str)  # req_id, tool_name, args, reason
    confirmation_cleared = QtCore.pyqtSignal()
    _keyboard_signal = QtCore.pyqtSignal(str)
    # Overlay GUI calls requested from a worker thread run on the bridge's (main) thread.
    _overlay_call = QtCore.pyqtSignal(object)
    _caption_event = QtCore.pyqtSignal(object)  # LiveDuplexEvent, marshalled to the Qt main thread

    def __init__(
        self,
        parent: Optional[QtCore.QObject] = None,
        *,
        session_factory: Optional[Callable[..., Any]] = None,
        api_key_resolver: Optional[Callable[[str], str]] = None,
        display_capture_factory: Optional[Callable[[LiveDisplayOption], Callable[[], Mapping[str, Any]]]] = None,
        display_present_fn: Optional[Callable[[int | str], bool]] = None,
        mic_stream_factory: Optional[Callable[[LiveMicOption, threading.Event], AsyncIterator[bytes]]] = None,
        system_audio_stream_factory: Optional[Callable[[threading.Event], AsyncIterator[bytes]]] = None,
        audio_output_sink_factory: Optional[Callable[[], Any]] = None,
        tool_executor: Optional[Callable[[str, Mapping[str, Any]], Any]] = None,
        safety_gate_factory: Optional[Callable[[], SafetyGate]] = None,
        confirm_action: Optional[Callable[..., Any]] = None,
        overlay_factory: Optional[Callable[[CopilotAnnotationState], Any]] = None,
        pointer_pos_fn: Optional[Callable[[], tuple[int, int]]] = None,
        frame_interval: float = 1.0,
        speak_replies: bool = False,
        background_input: Optional[Any] = None,
        keyboard_monitor_factory: Optional[Callable[[], Any]] = None,
        caption_factory: Optional[Callable[[], Any]] = None,
    ) -> None:
        super().__init__(parent)
        self._session_factory = session_factory or create_live_s2s_session
        self._api_key_resolver = api_key_resolver or _resolve_live_api_key
        self._display_capture_factory = display_capture_factory
        self._display_present_fn = display_present_fn
        self._mic_stream_factory = mic_stream_factory or _default_mic_stream
        self._system_audio_stream_factory = system_audio_stream_factory or _default_system_audio_stream
        self._audio_output_sink_factory = audio_output_sink_factory
        self._tool_executor = tool_executor
        self._safety_gate_factory = safety_gate_factory or (lambda: SafetyGate(mode="drive", confirmations=True))
        self._custom_confirm_action = confirm_action
        self._overlay_factory = overlay_factory or create_qt_copilot_overlay
        self._caption_factory = caption_factory or create_qt_live_caption
        self._pointer_pos_fn = pointer_pos_fn
        self._frame_interval = max(1.0, float(frame_interval))
        # Silent by default (FreeFall Live default): model audio replies are dropped
        # and never reach the speaker sink. Mic input is unaffected.
        self._speak_replies = bool(speak_replies)

        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._interrupt_event: Optional[asyncio.Event] = None
        self._stop_signal: Optional[asyncio.Event] = None
        self._stream_stop_flag: Optional[threading.Event] = None
        self._active_selection: Optional[LiveSessionSelection] = None
        self._active_display_id: Optional[str] = None
        self._audio_sink: Any = None
        self._pending_confirm: Optional[tuple[str, asyncio.Future[bool]]] = None

        self.annotation_state = CopilotAnnotationState()
        self._overlay_widget: Any = None
        # Live reply captions (transcript_model) shown in a bottom-centre pill; state lives on the GUI thread.
        self._caption_widget: Any = None
        self._caption_buffer: str = ""
        self._caption_transcript_id: str = ""
        self._caption_turn_done: bool = False
        self.mouse_yield = MouseYieldMonitor(on_yield=self._on_physical_mouse_yield)
        # Slice 3: Background-mode pointer delivery (real pointer stays put) and keyboard monitor.
        self._background_input = background_input
        self._background_input_default = background_input is None
        self._keyboard_monitor_factory = keyboard_monitor_factory
        self._keyboard_monitor: Any = None
        self._agent_keyboard_busy = False
        self._agent_keyboard_done_t = 0.0
        self._agent_acting_count = 0
        self._cursor_glide_wait = True
        self.background_click_log: list[dict[str, Any]] = []
        self._agent_pointer_busy = False
        self._agent_pointer_done = False
        self._agent_pointer_path: Optional[tuple[tuple[int, int], tuple[int, int]]] = None
        self._agent_pointer_tool: str = ""

        self._pointer_timer = QtCore.QTimer(self)
        self._pointer_timer.setInterval(40)
        self._pointer_timer.timeout.connect(self._poll_pointer)
        self._keyboard_signal.connect(self._on_keyboard_signal)
        self._overlay_call.connect(self._run_overlay_call, QtCore.Qt.ConnectionType.QueuedConnection)
        self._caption_event.connect(self._handle_caption_event, QtCore.Qt.ConnectionType.QueuedConnection)

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    @property
    def audio_sink(self) -> Any:
        with self._lock:
            return self._audio_sink

    def start(self, selection: LiveSessionSelection) -> None:
        """Start the background live session for the disclosed ``selection``."""
        if not selection.model_implemented:
            raise NotImplementedError(f"{selection.model_label} is not implemented yet.")
        if not selection.has_any_source():
            raise ValueError("Select at least one source before starting.")

        if self.is_running:
            self.stop("restarting")

        api_key = self._api_key_resolver(selection.provider)
        tools = DESKTOP_LIVE_FUNCTION_DECLARATIONS if selection.desktop_control else ()
        session_kwargs: dict[str, Any] = {
            "api_key": api_key,
            "model": selection.model,
            "tools": tools,
        }
        if self._factory_accepts("system_instruction"):
            session_kwargs["system_instruction"] = (
                LIVE_DESKTOP_SYSTEM_INSTRUCTION if selection.desktop_control else LIVE_READONLY_SYSTEM_INSTRUCTION
            )
        if self._factory_accepts("speak"):
            session_kwargs["speak"] = self._speak_replies
        session = self._session_factory(selection.provider, **session_kwargs)

        # Initialize 24 kHz voice output sink using Decisions' configured output_device
        # (only when spoken replies are enabled; silent mode never opens the speaker).
        sink = None
        if self._speak_replies:
            if self._audio_output_sink_factory is not None:
                sink = self._audio_output_sink_factory()
            else:
                sink = LiveAudioOutputSink(device=selection.output_device)
            try:
                if hasattr(sink, "start"):
                    sink.start()
            except Exception as exc:
                logger.debug("LiveDesktopRuntimeBridge audio sink start skipped: %s", exc)
        with self._lock:
            self._audio_sink = sink
            self._active_display_id = selection.displays[0].display_id if len(selection.displays) == 1 else None

        stop_flag = threading.Event()
        opted_displays = selection.displays
        if opted_displays:
            if self._display_capture_factory is not None:
                capture_fn = (
                    self._display_capture_factory(opted_displays[0])
                    if len(opted_displays) == 1
                    else self._display_capture_factory(opted_displays)
                )
            else:
                capture_fn = _default_multi_display_capture(opted_displays)
        else:
            capture_fn = None
        pinned_ids = selection.display_ids
        display_bounds = compute_union_bounds(opted_displays)
        audio_iter = self._mic_stream_factory(selection.microphone, stop_flag) if selection.microphone is not None else None
        sys_audio_iter = self._system_audio_stream_factory(stop_flag) if selection.system_audio else None
        wrapped_executor = self._build_pinned_executor(selection)
        confirm_cb = self._custom_confirm_action or self._request_confirmation

        self.annotation_state.clear()
        self._ensure_overlay(display_bounds=display_bounds)
        self._spawn_agent_cursor(display_bounds)
        self._start_keyboard_monitor()

        if selection.desktop_control:
            pos = self._read_pointer_pos()
            self.mouse_yield.reset(current_xy=pos)
            self._pointer_timer.start()

        started_evt = threading.Event()

        def _worker() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            interrupt_ev = asyncio.Event()
            stop_ev = asyncio.Event()
            with self._lock:
                self._loop = loop
                self._interrupt_event = interrupt_ev
                self._stop_signal = stop_ev
                self._stream_stop_flag = stop_flag
                self._active_selection = selection
            started_evt.set()
            try:
                loop.run_until_complete(
                    run_live_desktop(
                        session,
                        audio=audio_iter,
                        system_audio=sys_audio_iter,
                        capture=capture_fn,
                        on_event=self._dispatch_event,
                        interval=self._frame_interval,
                        pinned_display_ids=pinned_ids or None,
                        display_present=self._display_present_fn,
                        allow_desktop_control=selection.desktop_control,
                        allow_annotations=True,
                        tool_executor=wrapped_executor,
                        safety_gate=self._safety_gate_factory() if selection.desktop_control else None,
                        confirm_action=confirm_cb,
                        annotation_state=self.annotation_state,
                        display_bounds=display_bounds,
                        interrupt_event=interrupt_ev,
                        stop_signal=stop_ev,
                    )
                )
            except BaseException as exc:
                self._dispatch_event(LiveDuplexEvent("error", {"message": str(exc)}))
            else:
                # Session ended (socket closed, server reconnect request, stop word, display lost).
                # Tell the panel so it leaves the "Live" state; the panel ignores this if already stopped.
                self._dispatch_event(LiveDuplexEvent("closed", {"reason": "session_ended"}))
            finally:
                stop_flag.set()
                self._cancel_pending_confirmation()
                self._close_audio_sink()
                try:
                    loop.run_until_complete(loop.shutdown_asyncgens())
                except Exception:
                    pass
                loop.close()
                with self._lock:
                    self._loop = None
                    self._interrupt_event = None
                    self._stop_signal = None
                    self._stream_stop_flag = None
                    self._active_selection = None

        thread = threading.Thread(target=_worker, name="live-desktop-runtime", daemon=True)
        with self._lock:
            self._thread = thread
        thread.start()
        started_evt.wait(timeout=2.0)

    def _factory_accepts(self, name: str) -> bool:
        try:
            params = inspect.signature(self._session_factory).parameters
        except (TypeError, ValueError):
            return False
        return name in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())

    @property
    def speak_replies(self) -> bool:
        return self._speak_replies

    def switch_active_display(self, display_id: str) -> None:
        """Explicitly switch active pointer focus to another opted-in display (fail closed if not opted-in)."""
        did = str(display_id or "").strip()
        with self._lock:
            sel = self._active_selection
            if sel is None or did not in sel.display_ids:
                raise ValueError(f"Display {did!r} is not in the currently shared displays.")
            self._active_display_id = did

    def _build_pinned_executor(
        self, selection: LiveSessionSelection
    ) -> Callable[[str, Mapping[str, Any]], Any]:
        """Wrap desktop tool execution with strict opted-in multi-display bounds and fail-closed checks."""
        inner = self._tool_executor
        opted_displays = selection.displays
        present_fn = self._display_present_fn

        async def _executor(tool_name: str, args: Mapping[str, Any]) -> Any:
            tool = (tool_name or "").strip().lower()
            is_visual = tool in ("annotate_screen", "clear_annotations")
            if not is_visual and opted_displays and present_fn is not None:
                missing = [d for d in opted_displays if not present_fn(d.display_id)]
                if missing:
                    raise DisplayUnavailableError(
                        f'Opted-in display "{missing[0].name}" [id {missing[0].display_id}] disconnected.'
                    )
            with self._lock:
                active_did = self._active_display_id
            try:
                mapped_args = map_action_to_opted_in_displays(
                    tool,
                    args,
                    opted_displays,
                    active_display_id=active_did,
                )
            except PointerConfinementError as exc:
                self._dispatch_event(
                    LiveDuplexEvent("action_blocked", {"name": tool, "reason": "pointer_confinement_rejected"})
                )
                return {"ok": False, "error": str(exc), "reason": "pointer_confinement_rejected"}

            target = inner
            if target is None:
                from distr.core.agent.services.live.gemini_live_desktop import execute_live_desktop_tool

                def _default_exec(t_name: str, t_args: Mapping[str, Any]) -> Any:
                    return execute_live_desktop_tool(
                        t_name,
                        dict(t_args),
                        require_pinned_coords=True,
                    )

                target = _default_exec

            pointer_action = tool in _POINTER_TOOLS
            keyboard_action = tool in _KEYBOARD_TOOLS
            background_done = False
            if pointer_action or keyboard_action:
                self._agent_acting_count += 1
            if keyboard_action:
                self._agent_keyboard_busy = True
            glide_target = self._cursor_target_for(tool, mapped_args)
            if glide_target is not None or keyboard_action:
                await asyncio.to_thread(self._glide_agent_cursor, glide_target)
            if pointer_action:
                start = self._read_pointer_pos()
                self._agent_pointer_tool = tool
                injected_target = self._note_injected_target(tool, mapped_args)
                if start is not None and injected_target is not None:
                    self._agent_pointer_path = (start, injected_target)
                # Only HID fallback moves the real pointer; assume busy until we know.
                self._agent_pointer_busy = True
            try:
                bg_res = None
                if pointer_action and (tool in _CLICK_TOOLS or tool in _DRAG_TOOLS or tool in _SCROLL_TOOLS):
                    bg_res = await asyncio.to_thread(self._try_background_pointer_action, tool, mapped_args)
                if bg_res is not None and bg_res.get("ok"):
                    background_done = True
                    self._agent_pointer_busy = False
                    self._agent_pointer_path = None
                    res = {"ok": True, "result": bg_res, "via": bg_res.get("via")}
                else:
                    if inspect.iscoroutinefunction(target):
                        res = await target(tool, mapped_args)
                    else:
                        res = await asyncio.to_thread(target, tool, mapped_args)
                        if inspect.isawaitable(res):
                            res = await res
                if pointer_action or keyboard_action:
                    self._pulse_agent_cursor(tool)
                return res
            finally:
                if pointer_action:
                    if not background_done:
                        self._agent_pointer_busy = False
                        self._agent_pointer_done = True
                    else:
                        self._agent_pointer_busy = False
                if keyboard_action:
                    self._agent_keyboard_busy = False
                    self._agent_keyboard_done_t = time.monotonic()
                if pointer_action or keyboard_action:
                    self._agent_acting_count = max(0, self._agent_acting_count - 1)

        return _executor

    # ------------------------------------------------------------------
    # Interruptible CONFIRM verdict bridge (defaults to deny)
    # ------------------------------------------------------------------

    async def _request_confirmation(
        self,
        tool_name: str,
        args: Mapping[str, Any],
        verdict: GateVerdict,
    ) -> bool:
        loop = asyncio.get_running_loop()
        req_id = f"confirm-{uuid.uuid4().hex[:8]}"
        fut: asyncio.Future[bool] = loop.create_future()
        with self._lock:
            self._pending_confirm = (req_id, fut)
        try:
            self.confirmation_requested.emit(req_id, str(tool_name), dict(args or {}), str(verdict.reason))
            return bool(await fut)
        except asyncio.CancelledError:
            return False
        finally:
            with self._lock:
                if self._pending_confirm and self._pending_confirm[0] == req_id:
                    self._pending_confirm = None
            try:
                self.confirmation_cleared.emit()
            except RuntimeError:
                pass

    def resolve_confirmation(self, request_id: str, approved: bool) -> None:
        """Resolve an active CONFIRM prompt from the UI thread (defaults to deny on mismatch)."""
        with self._lock:
            pending = self._pending_confirm
            loop = self._loop
        if pending is None or loop is None or loop.is_closed():
            return
        req_id, fut = pending
        if request_id and req_id != request_id:
            return

        def _set() -> None:
            if not fut.done():
                fut.set_result(bool(approved))

        try:
            loop.call_soon_threadsafe(_set)
        except RuntimeError:
            pass

    def _cancel_pending_confirmation(self) -> None:
        """Deny and clear any in-flight confirmation prompt immediately."""
        with self._lock:
            pending = self._pending_confirm
            loop = self._loop
            self._pending_confirm = None
        if pending is not None and loop is not None and not loop.is_closed():
            _, fut = pending

            def _deny() -> None:
                if not fut.done():
                    fut.set_result(False)

            try:
                loop.call_soon_threadsafe(_deny)
            except RuntimeError:
                pass
        try:
            self.confirmation_cleared.emit()
        except RuntimeError:
            pass

    # ------------------------------------------------------------------
    # Interrupt / Stop / Audio sink cleanup
    # ------------------------------------------------------------------

    def _flush_audio_sink(self) -> None:
        with self._lock:
            sink = self._audio_sink
        if sink is not None and hasattr(sink, "flush"):
            try:
                sink.flush()
            except Exception:
                pass

    def _close_audio_sink(self) -> None:
        with self._lock:
            sink = self._audio_sink
            self._audio_sink = None
        if sink is not None and hasattr(sink, "close"):
            try:
                sink.close()
            except Exception:
                pass

    def interrupt(self, reason: str = "user_interrupt") -> None:
        """Yield desktop control, flush voice output, deny pending confirmation, and cancel in-flight action."""
        self.annotation_state.agent_cursor.hide()
        self._flush_audio_sink()
        self._cancel_pending_confirmation()
        desktop_acting_lease.force_release(reason=reason)
        self.annotation_state.clear()
        with self._lock:
            loop = self._loop
            ev = self._interrupt_event
        if loop is not None and ev is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(ev.set)
            except RuntimeError:
                pass

    def stop(self, reason: str = "user_stopped") -> None:
        """Stop the background session, flush/close audio sink, deny pending confirms, stop pointer monitor, and hide overlay."""
        self._pointer_timer.stop()
        self._stop_keyboard_monitor()
        self.annotation_state.agent_cursor.hide()
        self._cancel_pending_confirmation()
        self._flush_audio_sink()
        desktop_acting_lease.force_release(reason=reason)
        self.annotation_state.clear()
        self._close_overlay()
        self._close_caption()

        with self._lock:
            loop = self._loop
            stop_ev = self._stop_signal
            flag = self._stream_stop_flag
            thread = self._thread

        if flag is not None:
            flag.set()
        if loop is not None and stop_ev is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(stop_ev.set)
            except RuntimeError:
                pass
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=3.0)
        self._close_audio_sink()
        with self._lock:
            if self._thread is thread:
                self._thread = None

    # ------------------------------------------------------------------
    # Visual overlay & physical mouse yield helpers
    # ------------------------------------------------------------------

    def _on_gui_thread(self) -> bool:
        try:
            return QtCore.QThread.currentThread() is self.thread()
        except RuntimeError:
            return True

    def _run_overlay_call(self, fn: Any) -> None:
        try:
            fn()
        except Exception as exc:
            logger.debug("Live overlay call failed: %s", exc)

    def _ensure_overlay(self, *, display_bounds: Optional[Mapping[str, int]] = None) -> None:
        # Qt widgets (NSWindow on macOS) must be created and shown on the Qt main thread.
        if not self._on_gui_thread():
            self._overlay_call.emit(lambda: self._ensure_overlay(display_bounds=display_bounds))
            return
        if self._overlay_widget is not None:
            return
        try:
            try:
                widget = self._overlay_factory(self.annotation_state, display_bounds=display_bounds)
            except TypeError:
                widget = self._overlay_factory(self.annotation_state)
            if widget is not None and hasattr(widget, "show"):
                widget.show()
            self._overlay_widget = widget
        except Exception as exc:
            logger.debug("LiveDesktopRuntimeBridge overlay unavailable: %s", exc)
            self._overlay_widget = None

    def _close_overlay(self) -> None:
        if not self._on_gui_thread():
            self._overlay_call.emit(self._close_overlay)
            return
        widget = self._overlay_widget
        self._overlay_widget = None
        if widget is not None:
            try:
                if hasattr(widget, "close"):
                    widget.close()
                elif hasattr(widget, "hide"):
                    widget.hide()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Live reply captions (transcript_model -> bottom-centre pill on the Qt main thread)
    # ------------------------------------------------------------------

    _CAPTION_STOP_KINDS = (
        "emergency_stop",
        "stop_command",
        "error",
        "closed",
        "disconnected",
        "reconnect",
        "reconnecting",
        "session_ended",
        "display_lost",
    )
    _CAPTION_RESET_KINDS = ("transcript_user", "barge_in", "action_interrupted")

    def _queue_caption_event(self, event: Any) -> None:
        # Called from the Live worker thread: only emit; the queued slot runs on the GUI thread.
        try:
            self._caption_event.emit(event)
        except RuntimeError:
            pass

    def _ensure_caption(self) -> Any:
        if not self._on_gui_thread():
            return None
        if self._caption_widget is None:
            try:
                self._caption_widget = self._caption_factory()
            except Exception as exc:
                logger.debug("Live caption overlay unavailable: %s", exc)
                self._caption_widget = None
        return self._caption_widget

    def _reset_caption_buffer(self) -> None:
        self._caption_buffer = ""
        self._caption_transcript_id = ""
        self._caption_turn_done = False

    def _hide_caption(self) -> None:
        widget = self._caption_widget
        self._reset_caption_buffer()
        if widget is not None and hasattr(widget, "hide_caption"):
            try:
                widget.hide_caption()
            except Exception as exc:
                logger.debug("Live caption hide failed: %s", exc)

    def _close_caption(self) -> None:
        if not self._on_gui_thread():
            self._overlay_call.emit(self._close_caption)
            return
        widget = self._caption_widget
        self._caption_widget = None
        self._reset_caption_buffer()
        if widget is not None:
            try:
                if hasattr(widget, "hide_caption"):
                    widget.hide_caption()
                widget.close()
            except Exception:
                pass

    def _handle_caption_event(self, event: Any) -> None:
        """Runs on the Qt main thread (queued connection). Accumulates model reply text for the pill."""
        kind = str(getattr(event, "kind", "") or "")
        data = getattr(event, "data", {}) or {}
        if kind in self._CAPTION_STOP_KINDS:
            self._hide_caption()
            return
        if not self.is_running:
            return
        if kind in self._CAPTION_RESET_KINDS:
            # New user turn / interruption: clear the previous reply caption straight away.
            self._hide_caption()
            return
        if kind != "transcript_model":
            return
        text = str(data.get("text") or "")
        transcript_id = str(data.get("transcript_id") or "")
        is_final = bool(data.get("final")) and not bool(data.get("interim"))
        if not text.strip() and not self._caption_buffer:
            return
        new_turn = False
        if self._caption_turn_done:
            # Previous model turn finished: a fresh chunk starts a fresh caption.
            new_turn = True
        elif transcript_id and self._caption_transcript_id and transcript_id != self._caption_transcript_id:
            new_turn = True
        widget = self._caption_widget
        if widget is not None and hasattr(widget, "isVisible") and not widget.isVisible() and self._caption_buffer:
            new_turn = True  # caption already faded away
        if new_turn:
            self._reset_caption_buffer()
        if transcript_id:
            self._caption_transcript_id = transcript_id
        # Same rule as the Live panel: a final event carrying the whole utterance replaces the
        # streamed text; delta chunks are appended with their edge spaces intact.
        if is_final and text.strip():
            self._caption_buffer = text
        else:
            self._caption_buffer = self._caption_buffer + text
        self._caption_turn_done = is_final
        shown = " ".join(self._caption_buffer.split())
        if not shown:
            return
        widget = self._ensure_caption()
        if widget is not None and hasattr(widget, "show_caption"):
            try:
                widget.show_caption(shown)
            except Exception as exc:
                logger.debug("Live caption update failed: %s", exc)

    # ------------------------------------------------------------------
    # Slice 3: drawn agent cursor, Background-mode pointer delivery, keyboard monitor
    # ------------------------------------------------------------------

    def _spawn_agent_cursor(self, display_bounds: Optional[Mapping[str, int]]) -> None:
        try:
            if display_bounds:
                cx = int(display_bounds["x"]) + int(display_bounds["width"]) // 2
                cy = int(display_bounds["y"]) + int(display_bounds["height"]) // 2
            else:
                screen = QtWidgets.QApplication.primaryScreen() if hasattr(QtWidgets, "QApplication") else None
                geo = screen.geometry() if screen is not None else None
                cx, cy = (geo.center().x(), geo.center().y()) if geo is not None else (0, 0)
            self.annotation_state.agent_cursor.spawn((cx, cy))
        except Exception as exc:
            logger.debug("Live agent cursor spawn skipped: %s", exc)

    @staticmethod
    def _cursor_target_for(tool: str, mapped_args: Mapping[str, Any]) -> Optional[tuple[int, int]]:
        if tool in _DRAG_TOOLS:
            x, y = mapped_args.get("from_x"), mapped_args.get("from_y")
        elif tool in _POINTER_TOOLS:
            x, y = mapped_args.get("x"), mapped_args.get("y")
        else:
            return None
        try:
            if x is None or y is None:
                return None
            return (int(x), int(y))
        except (TypeError, ValueError):
            return None

    def _glide_agent_cursor(self, target: Optional[tuple[int, int]]) -> None:
        cursor = self.annotation_state.agent_cursor
        try:
            if target is None:
                cursor.pulse("typing")
                return
            dur = cursor.glide_to(target[0], target[1])
            if self._cursor_glide_wait and dur > 0:
                time.sleep(dur)
        except Exception as exc:
            logger.debug("Live agent cursor glide skipped: %s", exc)

    def _pulse_agent_cursor(self, tool: str) -> None:
        try:
            self.annotation_state.agent_cursor.pulse("double_click" if tool == "double_click" else ("right_click" if tool == "right_click" else "click"))
        except Exception:
            pass

    def _get_background_input(self) -> Any:
        if self._background_input is None and self._background_input_default:
            try:
                from distr.core.agent.services.live.background_input import MacBackgroundInput
                self._background_input = MacBackgroundInput()
            except Exception:
                self._background_input_default = False
        return self._background_input

    def _try_background_pointer_action(self, tool: str, mapped_args: Mapping[str, Any]) -> Optional[dict[str, Any]]:
        """Deliver click/drag/scroll without moving the real pointer; None/ok=False -> sidecar HID fallback."""
        # Only replace the real sidecar path; injected test executors keep their own behaviour.
        if self._tool_executor is not None and self._background_input is None:
            return None
        bg = self._get_background_input()
        if bg is None:
            return None
        try:
            if tool in _CLICK_TOOLS:
                pt = self._cursor_target_for(tool, mapped_args)
                if pt is None:
                    return None
                act = str(mapped_args.get("action") or tool).strip().lower()
                res = bg.click(pt[0], pt[1], act if act in _CLICK_TOOLS else tool)
            elif tool in _DRAG_TOOLS:
                fx, fy = mapped_args.get("from_x"), mapped_args.get("from_y")
                tx, ty = mapped_args.get("to_x"), mapped_args.get("to_y")
                if None in (fx, fy, tx, ty):
                    return None
                res = bg.drag(int(fx), int(fy), int(tx), int(ty))
            elif tool in _SCROLL_TOOLS:
                x, y = mapped_args.get("x"), mapped_args.get("y")
                res = bg.scroll(
                    int(x) if x is not None else None,
                    int(y) if y is not None else None,
                    str(mapped_args.get("direction") or "down"),
                    int(mapped_args.get("amount") or 3),
                )
            else:
                return None
        except Exception as exc:
            res = {"ok": False, "via": "error", "error": str(exc)}
        self.background_click_log.append({"tool": tool, **dict(res or {})})
        return res

    def _agent_acting(self) -> bool:
        return self._agent_acting_count > 0

    def _agent_keyboard_is_busy(self) -> bool:
        if self._agent_keyboard_busy:
            return True
        return (time.monotonic() - self._agent_keyboard_done_t) <= _AGENT_KEYBOARD_GRACE_S and self._agent_keyboard_done_t > 0

    def _start_keyboard_monitor(self) -> None:
        if self._keyboard_monitor is not None:
            return
        try:
            if self._keyboard_monitor_factory is not None:
                mon = self._keyboard_monitor_factory()
            else:
                from distr.core.agent.services.live.input_monitor import LiveKeyboardMonitor
                mon = LiveKeyboardMonitor(
                    on_double_escape=lambda: self._keyboard_signal.emit("double_escape"),
                    on_user_key=lambda reason: self._keyboard_signal.emit(reason),
                    agent_keyboard_busy=self._agent_keyboard_is_busy,
                    agent_acting=self._agent_acting,
                )
            if hasattr(mon, "start"):
                mon.start()
            self._keyboard_monitor = mon
        except Exception as exc:
            logger.debug("Live keyboard monitor unavailable: %s", exc)
            self._keyboard_monitor = None

    def _stop_keyboard_monitor(self) -> None:
        mon = self._keyboard_monitor
        self._keyboard_monitor = None
        if mon is not None and hasattr(mon, "stop"):
            try:
                mon.stop()
            except Exception:
                pass

    def _on_keyboard_signal(self, kind: str) -> None:
        if kind == "double_escape":
            self.stop("double_escape")
            self._dispatch_event(LiveDuplexEvent("emergency_stop", {"reason": "double_escape"}))
        else:
            self.interrupt(reason=kind)
            self._dispatch_event(LiveDuplexEvent("action_interrupted", {"name": "desktop", "reason": kind}))

    def _read_pointer_pos(self) -> Optional[tuple[int, int]]:
        if self._pointer_pos_fn is not None:
            try:
                return self._pointer_pos_fn()
            except Exception:
                return None
        try:
            pt = QtGui.QCursor.pos()
            return (int(pt.x()), int(pt.y()))
        except Exception:
            return None

    def _note_injected_target(self, tool: str, mapped_args: Mapping[str, Any]) -> None:
        """Tell MouseYieldMonitor where DecisionsAI itself is about to move the pointer."""
        if tool in _DRAG_TOOLS:
            x, y = mapped_args.get("to_x"), mapped_args.get("to_y")
        else:
            x, y = mapped_args.get("x"), mapped_args.get("y")
        try:
            if x is None or y is None:
                return None
            pt = (int(x), int(y))
            self.mouse_yield.note_injected_move(*pt)
            return pt
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _distance_to_segment(pt, a, b) -> float:
        (px, py), (ax, ay), (bx, by) = pt, a, b
        dx, dy = bx - ax, by - ay
        seg_len2 = dx * dx + dy * dy
        t = 0.0 if seg_len2 == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg_len2))
        return math.hypot(px - (ax + t * dx), py - (ay + t * dy))

    def _is_agent_pointer_position(self, pos, path) -> bool:
        """True when pos is where the agent's own pointer action would put the pointer.

        Injected clicks/scrolls jump straight to the target, so only the start point and
        the target count. Drags travel along the straight line, so the whole segment counts.
        Anything else while the agent acts is the user moving the mouse.
        """
        start, target = path
        tol = self.mouse_yield.threshold_px
        if self._agent_pointer_tool in _DRAG_TOOLS:
            return self._distance_to_segment(pos, start, target) <= tol
        return math.hypot(pos[0] - start[0], pos[1] - start[1]) <= tol or math.hypot(
            pos[0] - target[0], pos[1] - target[1]
        ) <= tol

    def _poll_pointer(self) -> None:
        pos = self._read_pointer_pos()
        if self._agent_pointer_busy:
            # While the agent acts, pointer positions on the straight path from where the
            # pointer was to the agent's target are the agent's own moves. Anything off that
            # path is the user taking over and still yields.
            path = self._agent_pointer_path
            if pos is None:
                return
            if path is not None and self._is_agent_pointer_position(pos, path):
                self.mouse_yield.note_injected_move(pos[0], pos[1])
                return
            self._agent_pointer_busy = False
            self._agent_pointer_path = None
            self.mouse_yield.reset(current_xy=path[0] if path is not None else pos)
            # fall through to normal observation below
        if self._agent_pointer_done:
            # Agent action finished: rebase on the real pointer position.
            self._agent_pointer_done = False
            self._agent_pointer_path = None
            self.mouse_yield.reset(current_xy=pos)
            return
        holder = desktop_acting_lease.current_holder()
        if holder is None or holder.owner != "live-desktop":
            return
        if pos is None:
            return
        self.mouse_yield.observe_pointer(pos[0], pos[1])

    def _on_physical_mouse_yield(self, reason: str) -> None:
        self.interrupt(reason=reason)
        self._dispatch_event(LiveDuplexEvent("action_interrupted", {"name": "desktop", "reason": reason}))

    def _dispatch_event(self, event: LiveDuplexEvent) -> None:
        kind = str(getattr(event, "kind", "") or "")
        if kind == "audio":
            pcm = (getattr(event, "data", {}) or {}).get("pcm") or b""
            if not self._speak_replies:
                pcm = b""  # silent default: drop spoken audio output
            with self._lock:
                sink = self._audio_sink
            if pcm and sink is not None and hasattr(sink, "write"):
                try:
                    sink.write(pcm)
                except Exception:
                    pass
        elif kind in ("barge_in", "action_interrupted"):
            self._flush_audio_sink()
            self._cancel_pending_confirmation()
        self._queue_caption_event(event)
        try:
            self.event_received.emit(event)
        except RuntimeError:
            pass
