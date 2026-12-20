"""Gemini Live Interactions full-duplex voice + live video backend (`gemini-live-duplex-1`).

Adapted for DecisionsAI from Freefall 0.3.0's ``live/interactions.py`` (MIT),
integrated with DecisionsAI's egress allowlist, i18n language steering, and
pixel-level secure-field masking before frame upload.

Protocol (`wss://generativelanguage.googleapis.com/v1beta/interactions/live`):
- ``interaction.create`` -> ``interaction.created`` (`interaction_id`)
- ``input.audio.append`` (16 kHz PCM16, with 100 ms zero-PCM keepalive)
- ``input.video.append`` (JPEG <= 1280 px longest edge, <= 1 fps, secure fields blacked out)
- ``output.audio.append`` (24 kHz PCM16)
- ``output.transcript.start/delta/stop`` (user transcript start triggers full-duplex barge-in)
- ``function_call`` <-> ``function_result``
- ``interaction.requires_reconnection`` -> reconnect via ``interaction.connect``
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
from io import BytesIO
import json
import logging
import ssl
import time
from typing import Any, AsyncIterator, Callable, Mapping, Sequence

from PIL import Image

from distr.core.capture.secure_field_mask import mask_secure_fields
from distr.core.i18n import llm_language_instruction
from distr.core.safety.egress import check_egress_allowed

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "gemini-live-duplex-1"
DEFAULT_WS_URL = "wss://generativelanguage.googleapis.com/v1beta/interactions/live"
IN_RATE_HZ = 16_000
OUT_RATE_HZ = 24_000
KEEPALIVE_INTERVAL_S = 0.1
ZERO_PCM_100MS = b"\x00" * (IN_RATE_HZ * 2 // 10)  # 100 ms of 16 kHz mono PCM16
MAX_VIDEO_EDGE_PX = 1280
MIN_VIDEO_INTERVAL_S = 1.0  # <= 1 fps per Live Interactions API contract
STOP_WORDS = frozenset({"stop", "cancel", "halt", "abort", "wait", "hold on", "never mind"})


@dataclass(frozen=True)
class LiveDuplexEvent:
    kind: str  # created | audio | transcript_user | transcript_model | barge_in | stop_command | tool_call | reconnect | error | closed
    data: dict[str, Any] = field(default_factory=dict)


def encode_masked_video_frame(
    img: Image.Image,
    *,
    secure_rects: Sequence[Sequence[int | float]] | None = None,
    max_edge: int = MAX_VIDEO_EDGE_PX,
    quality: int = 75,
) -> bytes:
    """Black out secure fields, clamp longest edge to ``max_edge``, and encode JPEG."""
    masked = mask_secure_fields(img, secure_rects)
    w, h = masked.size
    longest = max(w, h)
    if longest > max_edge and max_edge > 0:
        scale = max_edge / float(longest)
        masked = masked.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.Resampling.LANCZOS)
    buf = BytesIO()
    masked.save(buf, format="JPEG", quality=quality, optimize=True)
    return buf.getvalue()


def build_create_payload(
    *,
    model: str = DEFAULT_MODEL,
    system_instruction: str = "",
    tools: Sequence[Mapping[str, Any]] = (),
    voice_name: str = "Aoede",
    language_code: str | None = None,
) -> dict[str, Any]:
    """Build the ``interaction.create`` wire frame with DecisionsAI i18n steering.

    Live Interactions API (v1beta ``/interactions/live``) uses ``event_type``
    and expects ``generation_config.speech_config`` as a list of voice objects
    (e.g. ``[{"voice": "Aoede", "language": "en-US"}]``).
    """
    lang_block = llm_language_instruction(language_code)
    combined_instruction = "\n\n".join(p for p in (system_instruction.strip(), lang_block.strip()) if p)
    speech_entry: dict[str, Any] = {"voice": voice_name}
    if language_code and str(language_code).strip():
        speech_entry["language"] = str(language_code).strip()
    payload: dict[str, Any] = {
        "event_type": "interaction.create",
        "model": model,
        "store": False,
        "generation_config": {
            "speech_config": [speech_entry],
        },
    }
    if combined_instruction:
        payload["system_instruction"] = combined_instruction
    if tools:
        normalized_tools: list[dict[str, Any]] = []
        for t in tools:
            entry = dict(t)
            if "type" not in entry and "name" in entry:
                entry["type"] = "function"
            normalized_tools.append(entry)
        payload["tools"] = normalized_tools
    return payload


def parse_wire_event(
    raw: Mapping[str, Any],
    *,
    transcript_sources: dict[str, str] | None = None,
) -> list[LiveDuplexEvent]:
    """Normalize a raw Gemini Live Interactions JSON frame into DecisionsAI events."""
    ev_type = str(raw.get("event_type") or raw.get("type") or "")
    if ev_type in ("interaction.created", "interaction.start"):
        interaction_id = raw.get("interaction_id")
        if not interaction_id and isinstance(raw.get("interaction"), Mapping):
            interaction_id = raw["interaction"].get("id")
        return [LiveDuplexEvent("created", {"interaction_id": interaction_id})]
    if ev_type == "output.audio.append":
        b64 = raw.get("data") or ""
        pcm = base64.b64decode(b64) if isinstance(b64, str) and b64 else b""
        return [LiveDuplexEvent("audio", {"pcm": pcm, "sample_rate": OUT_RATE_HZ})]
    if ev_type == "output.transcript.start":
        source = str(raw.get("source") or "model")
        transcript_id = str(raw.get("transcript_id") or "")
        if transcript_sources is not None and transcript_id:
            transcript_sources[transcript_id] = source
        if source == "user":
            # Full-duplex barge-in: user started speaking over the agent
            return [LiveDuplexEvent("barge_in", {"source": "user_transcript_start", "transcript_id": transcript_id})]
        return []
    if ev_type in ("output.transcript.delta", "output.transcript.stop"):
        transcript_id = str(raw.get("transcript_id") or "")
        source = str(raw.get("source") or "")
        if not source and transcript_sources is not None and transcript_id:
            source = transcript_sources.get(transcript_id, "")
        if ev_type == "output.transcript.stop" and transcript_sources is not None and transcript_id:
            transcript_sources.pop(transcript_id, None)
        # Keep delta whitespace: streamed chunks carry the spaces between words
        # at their edges (" I", " see"). Stripping each chunk glued words together.
        raw_text = str(raw.get("text") or "")
        is_interim = str(raw.get("transcription_type") or "").strip().lower() == "interim"
        is_final = ev_type.endswith(".stop")
        events: list[LiveDuplexEvent] = []
        if source == "user":
            text = raw_text.strip()
            events.append(
                LiveDuplexEvent(
                    "transcript_user",
                    {
                        "text": text,
                        "final": is_final,
                        "interim": is_interim,
                        "transcript_id": transcript_id,
                    },
                )
            )
            if is_final and not is_interim and text.lower().strip(" .!?") in STOP_WORDS:
                events.append(LiveDuplexEvent("stop_command", {"text": text}))
        else:
            text = raw_text
            events.append(
                LiveDuplexEvent(
                    "transcript_model",
                    {
                        "text": text,
                        "final": is_final,
                        "interim": is_interim,
                        "transcript_id": transcript_id,
                    },
                )
            )
        return events
    if ev_type == "function_call":
        return [
            LiveDuplexEvent(
                "tool_call",
                {
                    "call_id": str(raw.get("call_id") or ""),
                    "name": str(raw.get("name") or ""),
                    "arguments": raw.get("arguments") or {},
                },
            )
        ]
    if ev_type == "interaction.requires_reconnection":
        return [LiveDuplexEvent("reconnect", {"interaction_id": raw.get("interaction_id")})]
    if ev_type == "output.interrupted":
        return [LiveDuplexEvent("barge_in", {"source": "output.interrupted"})]
    if ev_type == "error":
        return [LiveDuplexEvent("error", {"message": str(raw.get("message") or raw.get("error") or "Live error")})]
    return []


class GeminiLiveDuplexSession:
    """Async full-duplex voice + 1 fps masked video session for DecisionsAI."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str = DEFAULT_MODEL,
        ws_url: str = DEFAULT_WS_URL,
        system_instruction: str = "",
        tools: Sequence[Mapping[str, Any]] = (),
        voice_name: str = "Aoede",
        allowed_live_providers: Sequence[str] | None = None,
        configured_live_provider: str | None = None,
        on_barge_in: Callable[[], Any] | None = None,
    ) -> None:
        spec = f"gemini:{model}"
        check_egress_allowed(
            "live_provider",
            spec,
            configured_spec=configured_live_provider or spec,
            allowed_specs=allowed_live_providers,
        )
        self.api_key = api_key
        self.model = model
        self.ws_url = ws_url
        self.system_instruction = system_instruction
        self.tools = list(tools)
        self.voice_name = voice_name
        self.on_barge_in = on_barge_in

        self._ws: Any = None
        self._interaction_id: str | None = None
        self._closed = False
        self._last_audio_sent_t = 0.0
        self._last_video_sent_t = 0.0
        self._keepalive_task: asyncio.Task[None] | None = None
        self._transcript_sources: dict[str, str] = {}

    async def connect(self, *, ws_connect=None) -> None:
        if ws_connect is None:
            from websockets.asyncio.client import connect as ws_connect  # type: ignore

        headers = {"x-goog-api-key": self.api_key}
        ssl_ctx: Any = None
        if self.ws_url.startswith("wss://"):
            try:
                import certifi

                ssl_ctx = ssl.create_default_context(cafile=certifi.where())
            except Exception:
                ssl_ctx = ssl.create_default_context()
        self._ws = await ws_connect(self.ws_url, additional_headers=headers, ssl=ssl_ctx)
        self._closed = False
        if self._interaction_id:
            await self._send_json({"event_type": "interaction.connect", "interaction_id": self._interaction_id})
        else:
            await self._send_json(
                build_create_payload(
                    model=self.model,
                    system_instruction=self.system_instruction,
                    tools=self.tools,
                    voice_name=self.voice_name,
                )
            )
        self._last_audio_sent_t = time.monotonic()
        self._keepalive_task = asyncio.create_task(self._keepalive_loop())

    async def _send_json(self, obj: Mapping[str, Any]) -> None:
        if self._ws is None or self._closed:
            return
        await self._ws.send(json.dumps(obj))

    async def _keepalive_loop(self) -> None:
        try:
            while not self._closed:
                await asyncio.sleep(KEEPALIVE_INTERVAL_S)
                if time.monotonic() - self._last_audio_sent_t >= KEEPALIVE_INTERVAL_S:
                    await self.send_audio_pcm(ZERO_PCM_100MS)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.debug("GeminiLiveDuplex keepalive stopped: %s", exc)

    async def send_audio_pcm(self, pcm16_16khz: bytes) -> None:
        if not pcm16_16khz or self._closed:
            return
        self._last_audio_sent_t = time.monotonic()
        await self._send_json(
            {
                "event_type": "input.audio.append",
                "data": base64.b64encode(pcm16_16khz).decode("ascii"),
            }
        )

    async def send_video_frame(
        self,
        img: Image.Image,
        *,
        secure_rects: Sequence[Sequence[int | float]] | None = None,
        force: bool = False,
    ) -> bool:
        """Send a secure-field-masked JPEG frame at most once per second."""
        now = time.monotonic()
        if not force and (now - self._last_video_sent_t) < MIN_VIDEO_INTERVAL_S:
            return False
        jpeg = encode_masked_video_frame(img, secure_rects=secure_rects)
        self._last_video_sent_t = now
        await self._send_json(
            {
                "event_type": "input.video.append",
                "mime_type": "image/jpeg",
                "data": base64.b64encode(jpeg).decode("ascii"),
            }
        )
        return True

    async def send_tool_result(self, call_id: str, name: str, result: Any, *, is_error: bool = False) -> None:
        await self._send_json(
            {
                "event_type": "function_result",
                "call_id": call_id,
                "name": name,
                "result": result,
                "is_error": bool(is_error),
            }
        )

    async def events(self) -> AsyncIterator[LiveDuplexEvent]:
        if self._ws is None:
            return
        async for raw_msg in self._ws:
            try:
                parsed = json.loads(raw_msg) if isinstance(raw_msg, (str, bytes)) else raw_msg
            except ValueError:
                continue
            if not isinstance(parsed, Mapping):
                continue
            for ev in parse_wire_event(parsed, transcript_sources=self._transcript_sources):
                if ev.kind == "created" and ev.data.get("interaction_id"):
                    self._interaction_id = str(ev.data["interaction_id"])
                elif ev.kind == "barge_in" and callable(self.on_barge_in):
                    try:
                        self.on_barge_in()
                    except Exception:
                        logger.debug("on_barge_in callback failed", exc_info=True)
                yield ev

    async def close(self) -> None:
        self._closed = True
        if self._keepalive_task is not None:
            self._keepalive_task.cancel()
            await asyncio.gather(self._keepalive_task, return_exceptions=True)
            self._keepalive_task = None
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None
