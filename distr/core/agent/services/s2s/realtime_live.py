"""OpenRouter Realtime and OpenAI Realtime live duplex S2S session backend.

Implements the same async session contract as ``GeminiLiveDuplexSession``
(``connect``, ``send_audio_pcm``, ``send_video_frame``, ``send_tool_result``,
``events``, ``close``) so ``run_live_desktop`` and ``LiveDesktopRuntimeBridge``
can swap cleanly across OpenRouter, OpenAI, and Gemini without hardwiring one
provider or model.

Endpoints:
- OpenRouter Realtime (alpha): ``wss://openrouter.ai/api/alpha/realtime?model=<model>``
- OpenAI Realtime:             ``wss://api.openai.com/v1/realtime?model=<model>``

Wire protocol (OpenAI Realtime-compatible event schema):
- Outgoing: ``session.update``, ``input_audio_buffer.append`` (16/24 kHz PCM16),
  ``conversation.item.create`` (JPEG ``input_image`` <= 1 fps, masked),
  ``conversation.item.create`` (``function_call_output``) + ``response.create``
- Incoming: ``session.created``, ``response.audio.delta`` /
  ``response.output_audio.delta`` (24 kHz PCM16),
  ``input_audio_buffer.speech_started`` (barge-in),
  ``conversation.item.input_audio_transcription.completed`` (user transcript +
  stop words), ``response.audio_transcript.delta`` / ``.done``,
  ``response.function_call_arguments.done`` (tool call), ``error``.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import ssl
import time
from typing import Any, AsyncIterator, Callable, Mapping, Sequence
from urllib.parse import quote

from PIL import Image

from distr.core.i18n import llm_language_instruction
from distr.core.safety.egress import check_egress_allowed
from .gemini_live_duplex import (
    MIN_VIDEO_INTERVAL_S,
    OUT_RATE_HZ,
    STOP_WORDS,
    LiveDuplexEvent,
    encode_masked_video_frame,
)

logger = logging.getLogger(__name__)

OPENROUTER_REALTIME_WS_URL = "wss://openrouter.ai/api/alpha/realtime"
OPENAI_REALTIME_WS_URL = "wss://api.openai.com/v1/realtime"
DEFAULT_OPENROUTER_REALTIME_MODEL = "openai/gpt-realtime-2.1"
DEFAULT_OPENAI_REALTIME_MODEL = "gpt-realtime-2.1"


def build_realtime_session_update(
    *,
    system_instruction: str = "",
    tools: Sequence[Mapping[str, Any]] = (),
    voice_name: str = "marin",
    language_code: str | None = None,
    speak: bool = False,
) -> dict[str, Any]:
    """Build an OpenAI/OpenRouter Realtime ``session.update`` payload.

    Silent by default (``speak=False``, matching FreeFall Live): the model
    answers with text only. ``speak=True`` asks for spoken audio replies.
    """
    lang_block = llm_language_instruction(language_code)
    combined = "\n\n".join(p for p in (system_instruction.strip(), lang_block.strip()) if p)
    session_cfg: dict[str, Any] = {
        "modalities": ["audio", "text"] if speak else ["text"],
        "voice": voice_name or "marin",
        "input_audio_format": "pcm16",
        "output_audio_format": "pcm16",
    }
    if combined:
        session_cfg["instructions"] = combined
    if tools:
        normalized: list[dict[str, Any]] = []
        for t in tools:
            entry = dict(t)
            if "type" not in entry and "name" in entry:
                entry["type"] = "function"
            normalized.append(entry)
        session_cfg["tools"] = normalized
    return {"type": "session.update", "session": session_cfg}


def parse_realtime_wire_event(raw: Mapping[str, Any]) -> list[LiveDuplexEvent]:
    """Normalize an OpenAI/OpenRouter Realtime JSON frame into DecisionsAI events."""
    ev_type = str(raw.get("type") or "")
    if ev_type == "session.created":
        sess = raw.get("session") if isinstance(raw.get("session"), Mapping) else {}
        return [LiveDuplexEvent("created", {"interaction_id": sess.get("id") or raw.get("event_id")})]
    if ev_type in ("response.audio.delta", "response.output_audio.delta"):
        b64 = raw.get("delta") or raw.get("data") or ""
        pcm = base64.b64decode(b64) if isinstance(b64, str) and b64 else b""
        return [LiveDuplexEvent("audio", {"pcm": pcm, "sample_rate": OUT_RATE_HZ})]
    if ev_type == "input_audio_buffer.speech_started":
        return [LiveDuplexEvent("barge_in", {"source": "speech_started"})]
    if ev_type == "conversation.item.input_audio_transcription.completed":
        text = str(raw.get("transcript") or raw.get("text") or "").strip()
        events = [LiveDuplexEvent("transcript_user", {"text": text, "final": True})]
        if text.lower().strip(" .!?") in STOP_WORDS:
            events.append(LiveDuplexEvent("stop_command", {"text": text}))
        return events
    if ev_type in (
        "response.audio_transcript.delta",
        "response.output_audio_transcript.delta",
        "response.audio_transcript.done",
        "response.output_audio_transcript.done",
    ):
        # Keep delta whitespace so streamed chunks keep the spaces between words.
        if raw.get("delta") is not None:
            text = str(raw.get("delta") or "")
        else:
            text = str(raw.get("transcript") or "").strip()
        return [LiveDuplexEvent("transcript_model", {"text": text, "final": ev_type.endswith(".done")})]
    if ev_type == "response.function_call_arguments.done":
        raw_args = raw.get("arguments")
        parsed_args: dict[str, Any]
        if isinstance(raw_args, Mapping):
            parsed_args = dict(raw_args)
        elif isinstance(raw_args, str) and raw_args.strip():
            try:
                decoded = json.loads(raw_args)
                parsed_args = decoded if isinstance(decoded, dict) else {}
            except ValueError:
                parsed_args = {}
        else:
            parsed_args = {}
        return [
            LiveDuplexEvent(
                "tool_call",
                {
                    "call_id": str(raw.get("call_id") or ""),
                    "name": str(raw.get("name") or ""),
                    "arguments": parsed_args,
                },
            )
        ]
    if ev_type == "error":
        err_obj = raw.get("error")
        if isinstance(err_obj, Mapping):
            msg = str(err_obj.get("message") or err_obj)
        else:
            msg = str(raw.get("message") or err_obj or "Realtime error")
        return [LiveDuplexEvent("error", {"message": msg})]
    return []


class OpenRouterRealtimeSession:
    """Async full-duplex live voice + 1 fps masked video session over OpenRouter/OpenAI Realtime."""

    def __init__(
        self,
        *,
        provider: str = "openrouter",
        api_key: str,
        model: str = DEFAULT_OPENROUTER_REALTIME_MODEL,
        ws_url: str | None = None,
        system_instruction: str = "",
        tools: Sequence[Mapping[str, Any]] = (),
        voice_name: str = "marin",
        language_code: str | None = None,
        allowed_live_providers: Sequence[str] | None = None,
        configured_live_provider: str | None = None,
        on_barge_in: Callable[[], Any] | None = None,
        speak: bool = False,
    ) -> None:
        self.speak = bool(speak)
        self.provider = (provider or "openrouter").strip().lower()
        self.model = (model or (
            DEFAULT_OPENAI_REALTIME_MODEL if self.provider == "openai" else DEFAULT_OPENROUTER_REALTIME_MODEL
        )).strip()
        spec = f"{self.provider}:{self.model}"
        check_egress_allowed(
            "live_provider",
            spec,
            configured_spec=configured_live_provider or spec,
            allowed_specs=allowed_live_providers,
        )
        self.api_key = api_key
        base_url = ws_url or (
            OPENAI_REALTIME_WS_URL if self.provider == "openai" else OPENROUTER_REALTIME_WS_URL
        )
        self.ws_url = f"{base_url}?model={quote(self.model, safe='/:@._-')}" if "?" not in base_url else base_url
        self.system_instruction = system_instruction
        self.tools = list(tools)
        self.voice_name = voice_name
        self.language_code = language_code
        self.on_barge_in = on_barge_in

        self._ws: Any = None
        self._closed = False
        self._last_video_sent_t = 0.0

    async def connect(self, *, ws_connect=None) -> None:
        if ws_connect is None:
            from websockets.asyncio.client import connect as ws_connect  # type: ignore

        headers: dict[str, str] = {"Authorization": f"Bearer {self.api_key}"}
        if self.provider == "openrouter":
            headers["HTTP-Referer"] = "https://decisions.tensology.com"
            headers["X-Title"] = "DecisionsAI"
        elif self.provider == "openai":
            headers["OpenAI-Beta"] = "realtime=v1"

        ssl_ctx: Any = None
        if self.ws_url.startswith("wss://"):
            try:
                import certifi

                ssl_ctx = ssl.create_default_context(cafile=certifi.where())
            except Exception:
                ssl_ctx = ssl.create_default_context()

        self._ws = await ws_connect(self.ws_url, additional_headers=headers, ssl=ssl_ctx)
        self._closed = False
        await self._send_json(
            build_realtime_session_update(
                system_instruction=self.system_instruction,
                tools=self.tools,
                voice_name=self.voice_name,
                language_code=self.language_code,
                speak=self.speak,
            )
        )

    async def _send_json(self, obj: Mapping[str, Any]) -> None:
        if self._ws is None or self._closed:
            return
        await self._ws.send(json.dumps(obj))

    async def send_audio_pcm(self, pcm16: bytes) -> None:
        if not pcm16 or self._closed:
            return
        await self._send_json(
            {
                "type": "input_audio_buffer.append",
                "audio": base64.b64encode(pcm16).decode("ascii"),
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
        data_url = "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")
        await self._send_json(
            {
                "type": "conversation.item.create",
                "item": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_image", "image_url": data_url}],
                },
            }
        )
        return True

    async def send_tool_result(self, call_id: str, name: str, result: Any, *, is_error: bool = False) -> None:
        output_str = json.dumps({"ok": not is_error, "name": name, "result": result})
        await self._send_json(
            {
                "type": "conversation.item.create",
                "item": {
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": output_str,
                },
            }
        )
        await self._send_json({"type": "response.create"})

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
            for ev in parse_realtime_wire_event(parsed):
                if ev.kind == "barge_in" and callable(self.on_barge_in):
                    try:
                        self.on_barge_in()
                    except Exception:
                        logger.debug("on_barge_in callback failed", exc_info=True)
                yield ev

    async def close(self) -> None:
        self._closed = True
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None
