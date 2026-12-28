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
from distr.core.safety.stop_intent import is_stop_phrase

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
    effective_max_edge = max_edge
    if max_edge == MAX_VIDEO_EDGE_PX and (w / max(1, h)) > 2.5:
        effective_max_edge = 1920
    longest = max(w, h)
    if longest > effective_max_edge and effective_max_edge > 0:
        scale = effective_max_edge / float(longest)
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
    speak: bool = True,
    media_resolution: str | None = None,
) -> dict[str, Any]:
    """Build the ``interaction.create`` wire frame with DecisionsAI i18n steering.

    Live Interactions API (v1beta ``/interactions/live``) uses ``event_type``
    and expects ``generation_config.speech_config`` as a list of voice objects
    (e.g. ``[{"voice": "Aoede", "language": "en-US"}]``). When ``speak=False``
    (``live_tts_enabled=False``), the required wire ``speech_config`` is still
    sent so Gemini streams live user/model transcripts and tool calls for the
    on-screen prompt/caption pill while local audio playback stays muted.

    Optional ``media_resolution`` (e.g. ``"MEDIA_RESOLUTION_HIGH"`` from Opensky
    commit ``a69d3e7``) requests higher-detail video frame tokenization (~527 tokens
    vs ~70 default) for accurate small-button targeting during active desktop sessions.
    """
    _ = speak
    lang_block = llm_language_instruction(language_code)
    combined_instruction = "\n\n".join(p for p in (system_instruction.strip(), lang_block.strip()) if p)
    speech_entry: dict[str, Any] = {"voice": voice_name}
    if language_code and str(language_code).strip():
        speech_entry["language"] = str(language_code).strip()
    gen_cfg: dict[str, Any] = {
        "speech_config": [speech_entry],
    }
    if media_resolution and str(media_resolution).strip():
        gen_cfg["media_resolution"] = str(media_resolution).strip()
    payload: dict[str, Any] = {
        "event_type": "interaction.create",
        "model": model,
        "store": False,
        "generation_config": gen_cfg,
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


def format_partial_plan_tail(
    executed_steps: Sequence[str],
    remaining_steps: Sequence[str],
    *,
    pause_reason: str = "waiting_for_fresh_screen",
) -> dict[str, Any]:
    """Build a structured partial-plan response for Gemini Live (Opensky commit 5ff484f, MIT).

    Prevents Gemini Live from thinking a paused multi-step batch finished completely by
    explicitly listing which steps executed and which tail steps are still pending.
    """
    done = [str(s) for s in executed_steps if str(s).strip()]
    left = [str(s) for s in remaining_steps if str(s).strip()]
    return {
        "partial_execution": bool(left),
        "executed_count": len(done),
        "executed_steps": done,
        "remaining_count": len(left),
        "remaining_steps": left,
        "pause_reason": str(pause_reason or "waiting_for_fresh_screen"),
        "note": (
            f"Ran {len(done)} step(s); {len(left)} step(s) still pending ({pause_reason}): "
            + ", ".join(left[:5])
            if left
            else f"Completed all {len(done)} step(s)."
        ),
    }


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
            if is_final and not is_interim and (text.lower().strip(" .!?") in STOP_WORDS or is_stop_phrase(text)):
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
        err_obj = raw.get("error")
        if isinstance(err_obj, Mapping):
            msg = str(err_obj.get("message") or err_obj)
        else:
            msg = str(raw.get("message") or err_obj or "Live error")
        return [LiveDuplexEvent("error", {"message": msg})]
    is_turn_done = ev_type in (
        "turn_complete",
        "interaction.turn_complete",
        "interaction.complete",
        "output.turn_complete",
    ) or bool(raw.get("turn_complete") or raw.get("turnComplete"))
    usage_obj = raw.get("usage_metadata") or raw.get("usageMetadata") or raw.get("usage")
    out_events: list[LiveDuplexEvent] = []
    if isinstance(usage_obj, Mapping):
        out_events.append(
            LiveDuplexEvent(
                "usage",
                {
                    "tokens_in": int(usage_obj.get("prompt_token_count") or usage_obj.get("promptTokenCount") or usage_obj.get("input_tokens") or 0),
                    "tokens_out": int(usage_obj.get("candidates_token_count") or usage_obj.get("candidatesTokenCount") or usage_obj.get("output_tokens") or 0),
                    "tokens_total": int(usage_obj.get("total_token_count") or usage_obj.get("totalTokenCount") or usage_obj.get("total_tokens") or 0),
                    "cache_read_tokens": int(usage_obj.get("cached_content_token_count") or usage_obj.get("cachedContentTokenCount") or 0),
                    "raw": dict(usage_obj),
                },
            )
        )
    if is_turn_done:
        out_events.append(LiveDuplexEvent("turn_complete", {"event_type": ev_type or "turn_complete"}))
    return out_events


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
        speak: bool = True,
        capture_max_width: int = MAX_VIDEO_EDGE_PX,
        zero_idle_frames: bool = True,
        roi_crop_enabled: bool = False,
    ) -> None:
        self.speak = bool(speak)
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
        self.capture_max_width = max(320, int(capture_max_width or MAX_VIDEO_EDGE_PX))
        self.zero_idle_frames = bool(zero_idle_frames)
        self.roi_crop_enabled = bool(roi_crop_enabled)

        self._ws: Any = None
        self._interaction_id: str | None = None
        self._closed = False
        self._last_audio_sent_t = 0.0
        self._last_video_sent_t = 0.0
        self._keepalive_task: asyncio.Task[None] | None = None
        self._transcript_sources: dict[str, str] = {}
        from distr.core.agent.services.live.basejump_reflex import RoiFrameCropper, ZeroIdleFrameScheduler

        self._frame_scheduler = ZeroIdleFrameScheduler(
            active_min_interval_s=MIN_VIDEO_INTERVAL_S,
            idle_heartbeat_s=15.0,
        )
        self._roi_cropper = RoiFrameCropper()
        self._burst_pending = False
        self.video_frames_suppressed_idle = 0
        self.video_frames_roi_cropped = 0

    def update_runtime_config(
        self,
        *,
        capture_max_width: int | None = None,
        zero_idle_frames: bool | None = None,
        roi_crop_enabled: bool | None = None,
    ) -> None:
        """Hot-apply video capture and cost-saving parameters without reconnecting."""
        if capture_max_width is not None:
            try:
                cw = int(capture_max_width)
                if cw >= 320:
                    self.capture_max_width = cw
            except (TypeError, ValueError):
                pass
        if zero_idle_frames is not None:
            self.zero_idle_frames = bool(zero_idle_frames)
        if roi_crop_enabled is not None:
            self.roi_crop_enabled = bool(roi_crop_enabled)
            if not self.roi_crop_enabled:
                self._roi_cropper.reset()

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
                    speak=self.speak,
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

    def trigger_video_burst(self) -> None:
        """Request an immediate unthrottled video frame push (on speech onset or post-action settle)."""
        self._burst_pending = True
        self._frame_scheduler.trigger_burst()

    async def send_video_frame(
        self,
        img: Image.Image,
        *,
        secure_rects: Sequence[Sequence[int | float]] | None = None,
        force: bool = False,
        roi_norm_bbox: tuple[float, float, float, float] | None = None,
    ) -> bool:
        """Send a secure-field-masked JPEG frame using 0-fps-at-idle diff gating + optional ROI crop."""
        now = time.monotonic()
        effective_force = bool(force or self._burst_pending)
        if not effective_force:
            if (now - self._last_video_sent_t) < MIN_VIDEO_INTERVAL_S:
                return False
            if self.zero_idle_frames:
                should_send, _reason, _score = self._frame_scheduler.should_send(img, now_t=now)
                if not should_send:
                    self.video_frames_suppressed_idle += 1
                    return False
        else:
            # Update scheduler baseline thumbnail on forced burst frames
            self._frame_scheduler.trigger_burst()
            self._frame_scheduler.should_send(img, now_t=now)
            self._burst_pending = False

        frame_img = img
        frame_secure_rects = secure_rects
        if self.roi_crop_enabled and roi_norm_bbox is not None and not force:
            roi_res = self._roi_cropper.prepare(img, roi_norm_bbox=roi_norm_bbox, now_t=now)
            if roi_res.cropped:
                frame_img = roi_res.image
                self.video_frames_roi_cropped += 1
                # Re-map pixel secure rects into the cropped coordinate frame if any
                if secure_rects:
                    w, h = img.size
                    ox = roi_res.norm_x * w
                    oy = roi_res.norm_y * h
                    cw, ch = frame_img.size
                    remapped: list[tuple[float, float, float, float]] = []
                    for r in secure_rects:
                        if len(r) >= 4:
                            rx0, ry0, rw, rh = float(r[0]), float(r[1]), float(r[2]), float(r[3])
                            nx0 = max(0.0, rx0 - ox)
                            ny0 = max(0.0, ry0 - oy)
                            nx1 = min(float(cw), rx0 + rw - ox)
                            ny1 = min(float(ch), ry0 + rh - oy)
                            if nx1 > nx0 and ny1 > ny0:
                                remapped.append((nx0, ny0, nx1 - nx0, ny1 - ny0))
                    frame_secure_rects = remapped

        jpeg = encode_masked_video_frame(
            frame_img,
            secure_rects=frame_secure_rects,
            max_edge=self.capture_max_width,
        )
        self._last_video_sent_t = now
        await self._send_json(
            {
                "event_type": "input.video.append",
                "mime_type": "image/jpeg",
                "data": base64.b64encode(jpeg).decode("ascii"),
            }
        )
        return True

    async def send_tool_result(
        self,
        call_id: str,
        name: str,
        result: Any,
        *,
        is_error: bool = False,
        scheduling: str | None = None,
    ) -> None:
        self.trigger_video_burst()
        frame: dict[str, Any] = {
            "event_type": "function_result",
            "call_id": call_id,
            "name": name,
            "result": result,
            "is_error": bool(is_error),
        }
        if scheduling and str(scheduling).strip():
            frame["scheduling"] = str(scheduling).strip().upper()
        await self._send_json(frame)

    async def send_text_input(self, text: str) -> None:
        """Send a compact structured text turn (used to resume after slow-tool socket suspension)."""
        if not text or self._closed:
            return
        await self._send_json(
            {
                "event_type": "input.text",
                "text": str(text),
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
                elif ev.kind == "barge_in":
                    self.trigger_video_burst()
                    if callable(self.on_barge_in):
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
