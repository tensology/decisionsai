"""Deliver Kokoro (or configured) TTS to the remote web app via Ogg streaming."""

from __future__ import annotations

import logging
import re
import secrets
import time
from typing import Any, Callable

from distr.core.integrations.telegram.remote_audio_stream import (
    iter_remote_audio_stream_messages,
    iter_remote_pcm_messages,
    remote_audio_stopped_message,
)
from distr.core.workflow.run_limits import RUN_HARD_CEILING_DEPLOY_S

logger = logging.getLogger(__name__)

DEFAULT_REMOTE_ACTIVE_WINDOW_S = 300.0
DEFAULT_REMOTE_CONTEXT_MAX_AGE_S = 180.0
REMOTE_EXACT_REPLY_MAX_AGE_S = RUN_HARD_CEILING_DEPLOY_S + DEFAULT_REMOTE_CONTEXT_MAX_AGE_S


def _pending_remote_contexts(manager: Any) -> list[dict]:
    if manager is None:
        return []
    pending_queue = getattr(manager, "_pending_remote_agent_responses", None)
    if isinstance(pending_queue, list):
        return [item for item in pending_queue if isinstance(item, dict)]
    legacy = getattr(manager, "_pending_remote_agent_response", None)
    if isinstance(legacy, dict) and legacy.get("request_id"):
        return [legacy]
    return []


def _store_pending_remote_contexts(manager: Any, pending_queue: list[dict]) -> None:
    if manager is None:
        return
    clean_queue = [item for item in pending_queue if isinstance(item, dict)]
    setattr(manager, "_pending_remote_agent_responses", clean_queue)
    setattr(manager, "_pending_remote_agent_response", clean_queue[-1] if clean_queue else None)


def _manager_connected(manager: Any) -> bool:
    if manager is None:
        return False
    try:
        return bool(manager.is_connected())
    except Exception:
        return False


def has_live_pending_remote_context(manager: Any, *, now: float | None = None) -> bool:
    """True only for an exact, unexpired remote command awaiting its answer."""
    current_time = float(now if now is not None else time.time())
    for ctx in _pending_remote_contexts(manager):
        request_id = str(ctx.get("request_id") or "").strip()
        created_at = float(ctx.get("created_at", 0) or 0)
        if (
            request_id
            and created_at
            and 0 <= current_time - created_at <= DEFAULT_REMOTE_CONTEXT_MAX_AGE_S
        ):
            return True
    return False


def is_remote_delivery_available(
    manager: Any,
    *,
    now: float | None = None,
    window_s: float = DEFAULT_REMOTE_ACTIVE_WINDOW_S,
) -> bool:
    """Return True when a remote web session is likely open.

    A relay blip is not "unavailable": the remote worker waits for the relay
    and retries, so a reply is never rerouted or dropped over a reconnect.
    """
    if manager is None:
        return False
    now = float(now if now is not None else time.time())
    try:
        from distr.core.notification_routing import last_surface_activity

        remote_ts = last_surface_activity("remote")
        if remote_ts is not None and now - float(remote_ts) <= window_s:
            return True
    except Exception:
        pass

    for ctx in _pending_remote_contexts(manager):
        created = float(ctx.get("created_at") or 0)
        if created and now - created <= max(window_s, 180.0):
            return True
    return False


def consume_remote_context(manager: Any, request_id: str) -> bool:
    """Forget a pending remote request once its reply was actually delivered."""
    rid = str(request_id or "").strip()
    if manager is None or not rid:
        return False
    queue = _pending_remote_contexts(manager)
    remaining = [ctx for ctx in queue if str(ctx.get("request_id") or "") != rid]
    if len(remaining) == len(queue):
        return False
    _store_pending_remote_contexts(manager, remaining)
    return True


REMOTE_RETRY_DELAYS_S = (2.0, 4.0, 8.0, 15.0, 30.0, 30.0, 30.0, 60.0)


def deliver_remote_with_retry(
    manager: Any,
    deliver: Callable[[], bool],
    request_id: str = "",
    *,
    delays: tuple[float, ...] = REMOTE_RETRY_DELAYS_S,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """Deliver, waiting out relay reconnects; consume the context only on success."""
    for attempt, delay in enumerate((0.0, *delays)):
        if delay:
            sleep(delay)
        if not _manager_connected(manager):
            continue
        try:
            delivered = bool(deliver())
        except Exception:
            logger.warning("[REMOTE TTS] Delivery attempt %d failed: request_id=%s", attempt + 1, request_id, exc_info=True)
            delivered = False
        if delivered:
            if request_id:
                consume_remote_context(manager, request_id)
            return True
    logger.error("[REMOTE TTS] Reply not delivered after %d attempts; context kept: request_id=%s", len(delays) + 1, request_id)
    return False


def build_synthetic_remote_context(data: dict | None = None) -> dict:
    """Build a remote response context when no agent turn is pending."""
    payload = data if isinstance(data, dict) else {}
    request_id = str(payload.get("request_id") or "").strip()
    if not request_id:
        request_id = f"remote-{int(time.time())}-{secrets.token_hex(4)}"
    return {
        "request_id": request_id,
        "source_command": str(
            payload.get("source_command")
            or payload.get("engagement_kind")
            or payload.get("engagement_source")
            or "notification"
        ),
        "mode": str(payload.get("mode") or payload.get("engagement_source") or "proactive"),
        "created_at": time.time(),
        "synthetic": True,
    }


def resolve_remote_delivery_context(
    manager: Any,
    data: dict | None = None,
    *,
    consume_pending: bool = False,
) -> dict | None:
    """Resolve remote routing context without stealing an in-flight agent turn."""
    payload = data if isinstance(data, dict) else {}
    proactive = bool(
        payload.get("mode") == "proactive"
        or payload.get("engagement_source") in {"workflow", "initiative"}
        or payload.get("explicit_notification_intent")
    )

    requested_id = str(
        payload.get("origin_request_id")
        or payload.get("external_request_id")
        or ""
    ).strip()
    from_remote = payload.get("origin_surface") == "remote"
    if from_remote and not requested_id and not proactive:
        return None
    explicit_remote_reply = bool(requested_id and from_remote)
    now = time.time()
    pending_queue = []
    eligible = []
    stale_request_ids = []
    for ctx in _pending_remote_contexts(manager):
        created_at = float(ctx.get("created_at", 0) or 0)
        context_id = str(ctx.get("request_id") or "")
        stale = created_at and now - created_at > DEFAULT_REMOTE_CONTEXT_MAX_AGE_S
        if stale and (
            not ctx.get("allow_late_exact_reply") or now - created_at > REMOTE_EXACT_REPLY_MAX_AGE_S
        ):
            stale_request_ids.append(context_id)
            continue
        pending_queue.append(ctx)
        # Keep the route for the original pending request after the normal
        # routing window, but never use it for an uncorrelated message.
        if not stale or (explicit_remote_reply and context_id == requested_id):
            eligible.append(ctx)
    if stale_request_ids:
        _store_pending_remote_contexts(manager, pending_queue)
        logger.warning(
            "[REMOTE TTS] Dropped %d stale response context(s): %s",
            len(stale_request_ids),
            ", ".join(value for value in stale_request_ids if value) or "unknown",
        )
    if requested_id:
        pending = next(
            (ctx for ctx in eligible if str(ctx.get("request_id") or "") == requested_id), None
        )
        if pending is None:
            return None
    else:
        pending = eligible[0] if eligible else None
    if isinstance(pending, dict) and pending.get("request_id"):
        if proactive:
            if is_remote_delivery_available(manager):
                return build_synthetic_remote_context(payload)
            return None
        if consume_pending:
            remaining = [ctx for ctx in pending_queue if ctx is not pending]
            _store_pending_remote_contexts(manager, remaining)
            logger.info(
                "[REMOTE TTS] Consumed remote context: request_id=%s source=%s mode=%s remaining=%s",
                pending.get("request_id"),
                pending.get("source_command"),
                pending.get("mode"),
                len(remaining),
            )
            return pending
        return pending

    # Recent remote-page presence alone must not steal an ordinary Telegram
    # response. Only explicitly proactive remote events may synthesize a route;
    # command responses require their exact pending request context.
    if proactive and is_remote_delivery_available(manager):
        return build_synthetic_remote_context(payload)
    return None


def remote_spoken_text(text: str, *, proactive: bool) -> str:
    """Shape remote speech the same way the desktop orchestrator does.

    Desktop proactive notices go through ``_cmd_speak_text_directly``, which runs
    ``voice_friendly_text(clean_text_for_tts(text, spoken_prose=True))``. Desktop
    agent replies are cleaned with ``clean_text_for_tts`` before they reach TTS.
    The remote path used to speak the raw text with only whitespace collapsed.
    """
    raw = (text or "").strip()
    if not raw:
        return ""
    try:
        from distr.core.agent.services.llm.text_utils import clean_text_for_tts

        spoken = clean_text_for_tts(raw, spoken_prose=True)
        if proactive:
            from distr.core.human_engagement import voice_friendly_text

            spoken = voice_friendly_text(spoken)
    except Exception:
        logger.debug("[REMOTE TTS] spoken shaping failed; using raw text", exc_info=True)
        return raw
    spoken = re.sub(r"\s+", " ", str(spoken or "")).strip()
    return spoken or raw


def deliver_remote_tts(
    manager: Any,
    text: str,
    remote_ctx: dict,
    *,
    generate_tts: Callable[[str], Any],
    convert_wav_to_ogg: Callable[[Any], Any],
    cleanup_files: Callable[..., None],
    send_text_first: bool = True,
    open_pcm_stream: Callable[[str], Any] | None = None,
    include_audio: bool = True,
) -> bool:
    """Send remote text immediately, then stream the audio.

    With ``open_pcm_stream`` the audio is streamed live as PCM while the provider
    is still synthesising (first audio after the first chunk). Without it, or when
    streaming fails before any audio exists, the whole clip is generated, converted
    to Ogg and then sent in chunks.
    """
    clean = (text or "").strip()
    if not manager or not clean or not isinstance(remote_ctx, dict):
        return False
    if not hasattr(manager, "_send_websocket_message"):
        return False

    request_id = str(remote_ctx.get("request_id") or "").strip()
    if not request_id:
        request_id = build_synthetic_remote_context(remote_ctx).get("request_id")

    # Speak what the desktop orchestrator would speak. Proactive notices have no
    # chat transcript, so their on-screen text matches the spoken text; command
    # replies keep their original display text (links, formatting) and only the
    # audio is shaped.
    proactive = str(remote_ctx.get("mode") or "").strip().lower() == "proactive"
    spoken = remote_spoken_text(clean, proactive=proactive)
    # 2026-11-12 agent-conversational: audio says "Forty percent done.", the
    # screen shows "40% done." with the same words after it.
    from distr.core.conversational_progress import display_progress

    display_text = display_progress(spoken) if proactive else clean

    voice_provider_id = voice_id = ""
    if include_audio:
        try:
            from distr.core.agent.services.tts.outbound_voice import resolve_outbound_voice_settings

            voice_provider_id, voice_id, _voice_label = resolve_outbound_voice_settings()
        except Exception:
            logger.debug("[REMOTE TTS] Could not resolve voice settings", exc_info=True)

    def response_data(*, audio_streamed: bool, audio_pending: bool, audio_mime_type: str | None = None) -> dict:
        payload = {
            "text": display_text,
            "mode": remote_ctx.get("mode") or "command",
            "source_command": remote_ctx.get("source_command"),
            "audio": None,
            "audio_streamed": audio_streamed,
            "audio_pending": audio_pending,
            "voice_provider": voice_provider_id or None,
            "voice_id": voice_id or None,
        }
        if audio_mime_type:
            payload["audio_mime_type"] = audio_mime_type
        return payload

    def is_cancelled() -> bool:
        try:
            cancelled = getattr(manager, "_cancelled_remote_audio_requests", set())
            return bool(request_id and request_id in cancelled)
        except Exception:
            return False

    logger.info(
        "[REMOTE TTS] Delivering response: request_id=%s chars=%d mode=%s source=%s",
        request_id,
        len(clean),
        remote_ctx.get("mode"),
        remote_ctx.get("source_command"),
    )

    # Agent-modal commands request Enter only after the agent turn has completed.
    # This keeps the keystroke ordered behind any tools/actions from the turn.
    if not _manager_connected(manager):
        return False

    if bool(remote_ctx.get("press_enter")) and not is_cancelled():
        remote_ctx["press_enter"] = False  # a retry after a relay blip must not press it again
        try:
            manager._press_key("enter", take_screenshot=False)
            logger.info(
                "[REMOTE TTS] Pressed Enter after completed remote agent turn: request_id=%s",
                request_id,
            )
        except Exception:
            logger.exception(
                "[REMOTE TTS] Failed pressing Enter after remote agent turn: request_id=%s",
                request_id,
            )

    if not include_audio:
        if is_cancelled():
            return True
        return manager._send_websocket_message({
            "type": "remote_agent_response",
            "request_id": request_id,
            "data": response_data(audio_streamed=False, audio_pending=False),
        }) is not False

    if send_text_first and not is_cancelled():
        text_sent = manager._send_websocket_message(
            {
                "type": "remote_agent_response",
                "request_id": request_id,
                "data": response_data(
                    audio_streamed=True,
                    audio_pending=True,
                    audio_mime_type="audio/ogg; codecs=opus",
                ),
            }
        )
        if text_sent is False:
            logger.warning("[REMOTE TTS] Relay did not take the reply text: request_id=%s", request_id)
            return False

    if open_pcm_stream is not None and not is_cancelled():
        live = _deliver_live_pcm(
            manager,
            request_id=str(request_id),
            spoken=spoken,
            open_pcm_stream=open_pcm_stream,
            is_cancelled=is_cancelled,
            send_text_first=send_text_first,
            response_data=response_data,
        )
        if live:
            return True

    generated_audio_file = None
    stream_audio_file = None
    audio_stream_ready = False

    if not is_cancelled():
        generated_audio_file = generate_tts(spoken)
        stream_audio_file = generated_audio_file
        if stream_audio_file and stream_audio_file.exists() and str(stream_audio_file).endswith(".wav"):
            stream_audio_file = convert_wav_to_ogg(stream_audio_file)

        if stream_audio_file and stream_audio_file.exists() and str(stream_audio_file).endswith(".ogg"):
            audio_stream_ready = True
            logger.info(
                "[REMOTE TTS] Ogg stream ready: request_id=%s bytes=%d file=%s",
                request_id,
                stream_audio_file.stat().st_size,
                stream_audio_file.name,
            )
        elif stream_audio_file and stream_audio_file.exists():
            logger.warning(
                "[REMOTE TTS] Skipping non-Ogg remote audio stream: request_id=%s file=%s",
                request_id,
                stream_audio_file,
            )

    if not send_text_first:
        manager._send_websocket_message(
            {
                "type": "remote_agent_response",
                "request_id": request_id,
                "data": response_data(
                    audio_streamed=audio_stream_ready,
                    audio_pending=False,
                    audio_mime_type="audio/ogg; codecs=opus" if audio_stream_ready else None,
                ),
            }
        )
    elif audio_stream_ready and not is_cancelled():
        manager._send_websocket_message(
            {
                "type": "remote_agent_response",
                "request_id": request_id,
                "data": response_data(
                    audio_streamed=True,
                    audio_pending=False,
                    audio_mime_type="audio/ogg; codecs=opus",
                ),
            }
        )

    try:
        if audio_stream_ready and stream_audio_file and not is_cancelled():
            for message in iter_remote_audio_stream_messages(
                request_id=str(request_id),
                audio_path=stream_audio_file,
            ):
                if is_cancelled():
                    manager._send_websocket_message(
                        remote_audio_stopped_message(str(request_id), reason="user_stop")
                    )
                    logger.info("[REMOTE TTS] Remote audio stream stopped: request_id=%s", request_id)
                    break
                manager._send_websocket_message(message)
                if message.get("type") == "remote_agent_audio_chunk":
                    time.sleep(0.002)
        elif send_text_first and not audio_stream_ready and not is_cancelled():
            manager._send_websocket_message(
                {
                    "type": "remote_agent_response",
                    "request_id": request_id,
                    "data": response_data(audio_streamed=False, audio_pending=False),
                }
            )
    except Exception:
        logger.exception("[REMOTE TTS] Failed streaming audio: request_id=%s", request_id)
        return False
    finally:
        time.sleep(0.5)
        cleanup_files(stream_audio_file, None, None)
        if generated_audio_file and generated_audio_file != stream_audio_file:
            cleanup_files(generated_audio_file, None, None)

    return True


def _deliver_live_pcm(
    manager: Any,
    *,
    request_id: str,
    spoken: str,
    open_pcm_stream: Callable[[str], Any],
    is_cancelled: Callable[[], bool],
    send_text_first: bool,
    response_data: Callable[..., dict],
) -> bool:
    """Stream live PCM to the remote app. False = nothing was sent, use the file path."""
    started_at = time.monotonic()
    try:
        stream = open_pcm_stream(spoken)
    except Exception:
        logger.warning("[REMOTE TTS] Live stream unavailable, using file path: request_id=%s", request_id, exc_info=True)
        return False
    if stream is None:
        return False

    audio_started = False
    sent_chunks = 0
    try:
        for message in iter_remote_pcm_messages(
            request_id=request_id,
            sample_rate=int(stream.sample_rate),
            chunks=stream.chunks,
        ):
            if is_cancelled():
                if audio_started:
                    manager._send_websocket_message(
                        remote_audio_stopped_message(request_id, reason="user_stop")
                    )
                logger.info("[REMOTE TTS] Live audio stopped by user: request_id=%s", request_id)
                return True
            if not audio_started:
                if not send_text_first:
                    manager._send_websocket_message(
                        {
                            "type": "remote_agent_response",
                            "request_id": request_id,
                            "data": response_data(
                                audio_streamed=True,
                                audio_pending=False,
                                audio_mime_type="audio/pcm; format=s16le",
                            ),
                        }
                    )
                logger.info(
                    "[REMOTE TTS] First live audio after %.2fs: request_id=%s provider=%s mode=%s rate=%s",
                    time.monotonic() - started_at,
                    request_id,
                    getattr(stream, "provider", "?"),
                    getattr(stream, "mode", "?"),
                    stream.sample_rate,
                )
                audio_started = True
            sent_via_p2p = False
            msg_type = message.get("type")
            peer = getattr(manager, "_webrtc_data_peer_instance", None)
            if peer is not None and peer.is_events_open():
                if msg_type == "remote_agent_audio_chunk":
                    try:
                        import base64 as _b64

                        raw_pcm = _b64.b64decode(str((message.get("data") or {}).get("data") or ""))
                        frame = b"AUDP" + str(request_id).encode("utf-8") + b"\x00" + raw_pcm
                        sent_via_p2p = bool(peer.send_binary(frame))
                    except Exception:
                        sent_via_p2p = False
                elif msg_type in {"remote_agent_audio_start", "remote_agent_audio_end"}:
                    # Keep start/end on the same FIFO DataChannel as AUDP chunks so
                    # early PCM frames cannot overtake remote_agent_audio_start.
                    try:
                        sent_via_p2p = bool(peer.send_event(message))
                    except Exception:
                        sent_via_p2p = False
            if not sent_via_p2p and manager._send_websocket_message(message) is False:
                raise ConnectionError("relay dropped a live audio chunk")
            if msg_type == "remote_agent_audio_chunk":
                sent_chunks += 1
        logger.info(
            "[REMOTE TTS] Live audio complete in %.2fs: request_id=%s chunks=%d",
            time.monotonic() - started_at,
            request_id,
            sent_chunks,
        )
        return True
    except Exception:
        logger.exception("[REMOTE TTS] Live audio failed: request_id=%s started=%s", request_id, audio_started)
        if not audio_started:
            return False
        # Audio is already playing: close the stream cleanly so the player finishes
        # what it has. Retrying would play the reply twice.
        try:
            manager._send_websocket_message(
                {
                    "type": "remote_agent_audio_end",
                    "request_id": request_id,
                    "data": {"chunks": sent_chunks, "truncated": True},
                }
            )
        except Exception:
            pass
        return True
    finally:
        try:
            stream.close()
        except Exception:
            pass


def enqueue_remote_tts_delivery(
    text: str,
    *,
    data: dict | None = None,
    block: bool = False,
) -> bool:
    """Queue a remote TTS delivery through the desktop event loop."""
    clean = (text or "").strip()
    if not clean:
        return False
    try:
        from distr.core.agent.services.tts.outbound_voice import voice_delivery_provider_for_event
        from distr.core.signals import get_agent_event_queue

        queue = get_agent_event_queue()
        if not queue:
            return False
        payload = {
            "text": clean,
            "provider": voice_delivery_provider_for_event(),
            "is_done": True,
        }
        if isinstance(data, dict):
            payload.update(data)
        queue.put(("send_to_remote", payload), block=block)
        return True
    except Exception:
        logger.debug("enqueue_remote_tts_delivery failed", exc_info=True)
        return False
