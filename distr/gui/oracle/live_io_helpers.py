"""Audio output sink, display/mic capture defaults, and TTS clause streamer for Basejump Live."""

from __future__ import annotations

import asyncio
import base64
from collections import deque
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from io import BytesIO
import logging
import os
import re
import threading
from typing import Any, Optional

from PIL import Image

from distr.core.agent.services.s2s.gemini_live_duplex import OUT_RATE_HZ
from distr.core.capture.live_frames import DisplayUnavailableError
from distr.gui.oracle.live_panel import LiveDisplayOption, LiveMicOption

logger = logging.getLogger(__name__)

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


def _encode_live_frame_payload(
    img: Image.Image,
    *,
    max_width: int = 1280,
    jpeg_quality: int = 80,
) -> tuple[str, str]:
    """Encode a display frame as fast capped-width JPEG (or lossless PNG when explicitly requested)."""
    use_png = os.environ.get("DECISIONS_BASEJUMP_LOSSLESS_PNG", "").strip().lower() in {"1", "true", "yes"}
    if not use_png and max_width > 0 and img.width > max_width:
        ratio = float(max_width) / float(img.width)
        new_h = max(1, int(round(img.height * ratio)))
        img = img.resize((int(max_width), new_h), Image.Resampling.BILINEAR)
    buf = BytesIO()
    if use_png:
        img.save(buf, format="PNG", compress_level=1)
        return base64.b64encode(buf.getvalue()).decode("ascii"), "image/png"
    if img.mode != "RGB":
        img = img.convert("RGB")
    img.save(buf, format="JPEG", quality=int(jpeg_quality), optimize=False)
    return base64.b64encode(buf.getvalue()).decode("ascii"), "image/jpeg"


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
        b64_data, mime = _encode_live_frame_payload(img, max_width=1280, jpeg_quality=80)
        return {
            "data": b64_data,
            "mime_type": mime,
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
    scale = min(1.0, 1920.0 / max(1, union["width"]))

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
        b64_data, mime = _encode_live_frame_payload(img, max_width=1920, jpeg_quality=80)
        return {
            "data": b64_data,
            "mime_type": mime,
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
    from distr.gui.oracle.live_runtime import downmix_48k_stereo_to_16k_mono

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


class _AgentTtsClauseStreamer:
    """Streams transcript_model deltas into immediate speakable clauses with zero overlap/duplication."""

    _SENTENCE_SPLIT_RE = re.compile(r"(.+?(?:[.!?]+(?:\s+|$)|\n+))", re.DOTALL)

    def __init__(self) -> None:
        self._buf: str = ""
        self._emitted_parts: list[str] = []

    def reset(self) -> None:
        self._buf = ""
        self._emitted_parts.clear()

    def feed(self, text: str, *, final: bool = False) -> list[str]:
        chunk = str(text or "")
        clauses: list[str] = []
        if final:
            if chunk.strip():
                emitted_joined = " ".join(self._emitted_parts).strip()
                clean_chunk = " ".join(chunk.split()).strip()
                if emitted_joined and clean_chunk.casefold() == emitted_joined.casefold():
                    self.reset()
                    return []
                if emitted_joined and clean_chunk.casefold().startswith(emitted_joined.casefold()):
                    rem = clean_chunk[len(emitted_joined) :].strip()
                    self.reset()
                    if rem:
                        clauses.append(rem)
                    return clauses
                self._buf += chunk
            tail = " ".join(self._buf.split()).strip()
            self.reset()
            if tail:
                clauses.append(tail)
            return clauses

        if not chunk:
            return []
        self._buf += chunk
        while True:
            m = self._SENTENCE_SPLIT_RE.match(self._buf)
            if m:
                seg = " ".join(m.group(1).split()).strip()
                self._buf = self._buf[m.end() :]
                if seg:
                    clauses.append(seg)
                    self._emitted_parts.append(seg)
                continue
            if len(self._buf) >= 48:
                comma_idx = max(self._buf.rfind(", "), self._buf.rfind("; "), self._buf.rfind(": "))
                if comma_idx >= 24:
                    seg = " ".join(self._buf[: comma_idx + 1].split()).strip()
                    self._buf = self._buf[comma_idx + 2 :]
                    if seg:
                        clauses.append(seg)
                        self._emitted_parts.append(seg)
                    continue
            break
        return clauses

