"""
Command handler - dispatches agent session commands to grouped handlers.

Extracted from session.py to reduce the ~770-line _handle_command method.
Each handler receives the AgentSession instance and the params dict.
"""

import asyncio
import inspect
import logging
import os
import time

import requests

from distr.core.util.speak_flag import coerce_speak_enabled

from .constants import (
    SPEED_BOUNDS, DEFAULT_MODELS,
    VAD_CONFIDENCE_MIN, VAD_CONFIDENCE_MAX,
)

logger = logging.getLogger(__name__)


def _parse_bool(value, default: bool = True) -> bool:
    """Parse bool from value - handles bool, int, str('true'/'false'), None. Avoids bool('false')=True."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ('true', '1', 'yes', 'on')
    return default


# ---------------------------------------------------------------------------
# Dispatch table
# ---------------------------------------------------------------------------

def dispatch(session, command: str, params: dict) -> bool:
    """Route a command to its handler. Returns True if handled.
    
    All handlers are wrapped in try/except to prevent unhandled exceptions
    in the command worker thread from crashing the agent session.
    """
    handler = _COMMAND_MAP.get(command)
    if handler:
        try:
            handler(session, params)
        except Exception as e:
            session.logger.error("Error in command handler '%s' (%s): %s", command, type(e).__name__, e, exc_info=True)
            if command == "process_text_input":
                _input_delivery_reply(session, params, "I could not process that input. Please retry.", error=True)
        return True
    return False


# ---------------------------------------------------------------------------
# Lifecycle commands
# ---------------------------------------------------------------------------

def _cmd_shutdown(session, params):
    session.logger.info("Shutdown command received, stopping pipeline")
    session.running = False
    _loop = getattr(session, 'runner', None) and getattr(session.runner, '_loop', None)
    if _loop and _loop.is_running():
        async def stop_runner():
            try:
                if hasattr(session, 'runner') and session.runner and hasattr(session.runner, 'stop'):
                    await session.runner.stop()
            except (asyncio.CancelledError, RuntimeError, Exception):
                pass
        asyncio.run_coroutine_threadsafe(stop_runner(), _loop)


def _cmd_reload(session, params):
    session.logger.info("Reload command received")
    chat_id = params.get('chat_id')
    if chat_id:
        session._agent_current_chat_id_from_signal = chat_id
        session.logger.debug(f"Reload: Using chat_id={chat_id} from params for _load_config")
    session.config = session._load_config()
    session.agent_name = session._determine_agent_name()
    session.logger.debug(f"Reloaded agent name: {session.agent_name}")
    session.logger.debug("Reload: Configuration updated, agent will restart via reload_agent signal")
    session._reload_event.set()


def _cmd_agent_health_probe(session, params):
    """Acknowledge that the agent command worker is still consuming input."""
    if not session.event_queue:
        return
    status = {
        'probe_id': params.get('probe_id') if isinstance(params, dict) else None,
        'timestamp': time.time(),
    }
    try:
        output = session.transport.output()
        if hasattr(output, '_active_output_route'):
            status['audio_output'] = output._active_output_route()
    except Exception:
        session.logger.debug('Output route unavailable during health probe', exc_info=True)
    session.event_queue.put(
        (
            'agent_health_ack',
            status,
        ),
        block=False,
    )


def _cmd_file_operation_confirmation_response(session, params):
    confirmation_id = params.get('confirmation_id')
    confirmed = params.get('confirmed', False)
    session.logger.debug(f"Received file_operation_confirmation_response: confirmed={confirmed} (ID: {confirmation_id})")

    try:
        from distr.core.agent.services.safety.interceptor import (
            _ensure_response_dict_initialized, _response_dict, _response_lock,
        )
        _ensure_response_dict_initialized()
        if _response_dict is not None and _response_lock is not None:
            with _response_lock:
                _response_dict[confirmation_id] = confirmed
                current_keys = list(_response_dict.keys())
                session.logger.debug(f"Stored confirmation response in _response_dict (ID: {confirmation_id}): {confirmed}")
                if confirmation_id not in current_keys:
                    session.logger.warning(f"Confirmation ID {confirmation_id} NOT found in _response_dict after storing!")
        else:
            session.logger.warning("Shared response dict not initialized - cannot store confirmation response")
    except Exception as e:
        session.logger.error(f"Error storing confirmation response: {e}", exc_info=True)


# ---------------------------------------------------------------------------
# Model / service update commands
# ---------------------------------------------------------------------------

def _cmd_update_model(session, params):
    model_name = params.get('model_name')
    if model_name:
        session.logger.debug(f"Received update_model command: {model_name}")
        if session.chat_manager:
            session.chat_manager.update_model(model_name)
            session.logger.debug(f"Updated ChatManager model to: {model_name}")
        else:
            session.logger.warning("ChatManager not available, cannot update model")
    else:
        session.logger.warning("update_model command received without model_name")


def _load_root_chat_voice(chat_id):
    """Load voice_provider and voice_model from a chat's root ancestor.
    
    Walks up the parent chain to find the root chat (parent_id IS NULL),
    then returns (voice_provider, voice_model) from that root.
    Returns (None, None) on failure.
    """
    try:
        from distr.core.db import get_session as _gs, Chat as _C
        from sqlalchemy import text
        with _gs() as _s:
            chat = _s.get(_C, chat_id)
            if chat and chat.parent_id is not None:
                root_row = _s.execute(
                    text("""
                        WITH RECURSIVE parents(id, parent_id) AS (
                            SELECT id, parent_id FROM chats WHERE id = :start_id
                            UNION ALL
                            SELECT c.id, c.parent_id FROM chats c JOIN parents p ON c.id = p.parent_id
                        )
                        SELECT id FROM parents WHERE parent_id IS NULL
                    """),
                    {"start_id": chat_id}
                ).fetchone()
                root_id = root_row[0] if root_row else chat_id
                chat = _s.get(_C, root_id) or chat
            if chat:
                vp = (chat.voice_provider or '').strip() or None
                vm = (chat.voice_model or '').strip() or None
                return vp, vm
    except Exception:
        pass
    return None, None


def _cmd_hot_swap_llm(session, params):
    provider = params.get('provider', 'Ollama')
    model_name = params.get('model_name', '')
    chat_id = params.get('chat_id')
    voice_provider = (params.get('voice_provider') or '').strip() or None
    voice_model = (params.get('voice_model') or '').strip() or None

    from distr.core.openai_s2s import apply_s2s_voice_defaults

    # Preserve the selected chat model through the session hot-swap. The session
    # owns the split between Realtime intent and the safe Completions twin. If we
    # pass the twin here, it looks exactly like the user left Realtime and the
    # bridge is disabled again.
    s2s_provider, voice_provider, voice_model = apply_s2s_voice_defaults(
        model_name=model_name,
        voice_provider=voice_provider,
        voice_model=voice_model,
    )
    if s2s_provider:
        provider = s2s_provider

    session.logger.debug(
        "hot_swap_llm: chat_id=%s provider=%s model_name=%s voice=%s/%s (will swap LLM then TTS)",
        chat_id, provider, model_name, voice_provider, voice_model,
    )
    session._hot_swap_llm_service(
        provider, model_name, chat_id,
        speak=params.get('speak'),
        voice_provider=voice_provider,
        voice_model=voice_model,
    )

    # Swap TTS to match chat's voice: use params when provided (e.g. from create-chat), else load from DB
    vp, vm = voice_provider, voice_model
    if not (vp and vm) and chat_id:
        vp, vm = _load_root_chat_voice(chat_id)
        if not (vp and vm):
            session.logger.warning("hot_swap_llm: could not load chat voice for chat_id=%s", chat_id)
    if vp and vm:
        corrected_vp = _detect_correct_voice_provider(vp, vm)
        if corrected_vp != vp:
            session.logger.info("hot_swap_llm: corrected voice provider from '%s' to '%s' for voice_model='%s'", vp, corrected_vp, vm)
            vp = corrected_vp
        session.logger.debug("hot_swap_llm: swapping TTS to voice provider=%s model=%s", vp, vm)
        session._hot_swap_tts_service(vp, vm)


def _cmd_refresh_tool_settings(session, params):
    """Reload tool/modality settings (Vision, Coding, Image, Video, Computer Use) into live session without changing the active agent's conversational model."""
    from distr.core.settings import load_settings_from_db
    fresh = load_settings_from_db()
    if isinstance(fresh, dict):
        session.settings.update(fresh)
        if getattr(session, "llm_service", None) is not None and hasattr(session.llm_service, "settings") and isinstance(session.llm_service.settings, dict):
            session.llm_service.settings.update(fresh)
        session.logger.info("Refreshed live tool/modality settings from DB without overriding active agent model")


def _cmd_hot_swap_tts(session, params):
    vp = params.get('voice_provider', '')
    vm = params.get('voice_model', '')
    session._hot_swap_tts_service(vp, vm)
    if session.llm_service and vp and vm:
        _update_agent_identity_from_chat_voice(session, vp, vm)


def _cmd_update_stt_model(session, params):
    transcription_model = params.get('transcription_model')
    session.logger.debug(f"Received command: update_stt_model (Model: {transcription_model})")
    session.logger.debug(f"Current STT service type: {type(session.stt_service).__name__ if session.stt_service else 'None'}")
    session.logger.debug(f"Current config STT engine: {session.config['stt'].get('engine')}")

    if transcription_model:
        session.settings['transcription_model'] = transcription_model
        session.logger.debug(f"Updated self.settings['transcription_model'] to: {transcription_model}")

    if not transcription_model:
        session.logger.warning("Cannot hot-swap STT: transcription_model is empty")
        return

    try:
        from . import config_loader
        stt_parsed = config_loader.resolve_stt_config(transcription_model)
        if stt_parsed['engine']:
            session.config['stt']['engine'] = stt_parsed['engine']
            if 'model' in stt_parsed:
                session.config['stt']['model'] = stt_parsed['model']
            session.logger.debug(f"Updated config: STT engine={stt_parsed['engine']}, model={stt_parsed.get('model', 'N/A')}")

        old_stt_service = session.stt_service
        old_stt_type = type(old_stt_service).__name__ if old_stt_service else 'None'
        session.logger.debug(f"Replacing STT service: {old_stt_type} -> {transcription_model}")

        # Preserve pipeline direction and event loop from old service for PTT to work
        old_pipeline_direction = getattr(old_stt_service, '_pipeline_direction', None) if old_stt_service else None
        old_event_loop = getattr(old_stt_service, '_event_loop', None) if old_stt_service else None

        session._create_stt_service()

        # Copy pipeline direction and event loop to new service so PTT works immediately
        if old_pipeline_direction is not None:
            session.stt_service._pipeline_direction = old_pipeline_direction
        if old_event_loop is not None:
            session.stt_service._event_loop = old_event_loop

        new_stt_type = type(session.stt_service).__name__ if session.stt_service else 'None'
        session.logger.debug(f"New STT service created: {new_stt_type}")

        # Update pipeline to use new STT service
        from . import service_factory
        if hasattr(session, 'pipeline') and session.pipeline is not None:
            session.logger.debug("Updating pipeline with new STT service...")
            replaced = service_factory.swap_processor_in_pipeline(
                session.pipeline, old_stt_service, session.stt_service,
            )
            if not replaced:
                session.logger.warning("Could not find old STT service in pipeline to replace - pipeline may need restart")

            # Verify
            if hasattr(session.pipeline, '_processors'):
                current_processors = [type(p).__name__ for p in session.pipeline._processors]
                session.logger.debug(f"Pipeline processors after update: {current_processors}")
        else:
            session.logger.warning("Pipeline not available, cannot update STT service reference")

        # Mark the new processor as started so Pipecat doesn't reject frames
        setattr(session.stt_service, '_FrameProcessor__started', True)
        session.logger.debug("HOT-SWAP STT: marked new service as started")

        session.logger.info(f"STT MODEL UPDATED: {transcription_model} (was {old_stt_type}, now {new_stt_type})")
    except Exception as e:
        session.logger.error(f"Error hot-swapping STT model: {e}", exc_info=True)


# ---------------------------------------------------------------------------
# Audio commands
# ---------------------------------------------------------------------------

def _normalize_audio_device_name(name) -> str:
    if not name:
        return "System Default"
    text = str(name).strip()
    if not text or text.lower() in ("system default", "system_default"):
        return "System Default"
    return text


def _active_audio_device_name(session, *, is_input: bool) -> str:
    audio = session.config.get("audio") or {}
    if is_input:
        raw = session.input_device or audio.get("input_device")
    else:
        raw = session.output_device or audio.get("output_device")
    return _normalize_audio_device_name(raw)


def _cmd_update_audio_devices(session, params):
    force_refresh = bool(params.get('force_refresh'))
    if force_refresh:
        from .config_loader import clear_probe_cache
        clear_probe_cache()
    input_device = params.get('input_device')
    output_device = params.get('output_device')
    session.logger.debug(f"Received command: update_audio_devices (Input: {input_device}, Output: {output_device})")

    prev_input = _active_audio_device_name(session, is_input=True)
    prev_output = _active_audio_device_name(session, is_input=False)
    new_input = _normalize_audio_device_name(input_device) if input_device is not None else prev_input
    new_output = _normalize_audio_device_name(output_device) if output_device is not None else prev_output
    input_changed = input_device is not None and new_input != prev_input
    output_changed = output_device is not None and new_output != prev_output

    # Keep canonical session-level overrides in sync. _load_config() prefers
    # session.input_device/output_device over persisted settings, so if these
    # are not updated a later hot-swap/reload can silently revert devices.
    if input_device is not None:
        session.input_device = input_device
    if output_device is not None:
        session.output_device = output_device

    audio_cfg = session.config.setdefault('audio', {})

    # Prefer the pipeline/runner loop; fall back to main loop.
    target_loop = getattr(getattr(session, 'runner', None), '_loop', None)
    if target_loop is None:
        target_loop = getattr(session, '_main_loop', None)

    transport = getattr(session, 'transport', None)
    input_endpoint = transport.input() if transport is not None else None
    output_endpoint = transport.output() if transport is not None else None

    if input_device:
        audio_cfg['input_device'] = input_device
        if (input_changed or force_refresh) and input_endpoint is not None:
            input_idx = session._get_device_index(input_device, is_input=True)
            session.logger.debug(f"Hot-swapping input device to index {input_idx} (None=Default)")
            swap = input_endpoint.refresh_device if force_refresh and hasattr(input_endpoint, 'refresh_device') else input_endpoint.set_device
            if target_loop and target_loop.is_running():
                target_loop.call_soon_threadsafe(swap, input_idx)
            else:
                swap(input_idx)
        elif not input_changed:
            if input_endpoint is not None and new_input == "System Default":
                session.logger.debug("Refreshing input stream for unchanged System Default selection")
                if target_loop and target_loop.is_running():
                    target_loop.call_soon_threadsafe(input_endpoint.refresh_system_default)
                else:
                    input_endpoint.refresh_system_default()
            else:
                session.logger.debug("Skipping input hot-swap (device unchanged)")

    if output_device:
        audio_cfg['output_device'] = output_device
        if (output_changed or force_refresh) and output_endpoint is not None:
            output_idx = session._get_device_index(output_device, is_input=False)
            session.logger.debug(f"Hot-swapping output device to index {output_idx} (None=Default)")
            if target_loop and target_loop.is_running():
                target_loop.call_soon_threadsafe(output_endpoint.set_device, output_idx, output_device)
            else:
                output_endpoint.set_device(output_idx, output_device)
        elif not output_changed:
            if output_endpoint is not None and new_output == "System Default":
                session.logger.debug("Refreshing output stream for unchanged System Default selection")
                if target_loop and target_loop.is_running():
                    target_loop.call_soon_threadsafe(output_endpoint.set_device, None, output_device)
                else:
                    output_endpoint.set_device(None, output_device)
            else:
                session.logger.debug("Skipping output hot-swap (device unchanged)")


def _cmd_set_playback_speed(session, params):
    speed = params.get('speed', 1.0)
    original_speed = speed

    if hasattr(session, 'tts_service') and session.tts_service:
        from .services import KokoroTTSService, ElevenLabsTTSService
        if isinstance(session.tts_service, KokoroTTSService):
            lo, hi = SPEED_BOUNDS['kokoro']
            speed = max(lo, min(hi, speed))
            if speed != original_speed:
                session.logger.warning(f"Playback speed clamped from {original_speed:.1f}x to {speed:.1f}x (Kokoro supports {lo}-{hi}x)")
        elif isinstance(session.tts_service, ElevenLabsTTSService):
            lo, hi = SPEED_BOUNDS['elevenlabs']
            speed = max(lo, min(hi, speed))
            if speed != original_speed:
                session.logger.warning(f"Playback speed clamped from {original_speed:.1f}x to {speed:.1f}x (ElevenLabs API supports {lo}-{hi}x)")
    else:
        session.logger.warning("TTS service not available, cannot update playback speed")
        return

    session.logger.debug(f"Playback speed changed to {speed:.1f}x")
    session.tts_service.set_playback_speed(speed)
    if hasattr(session, 'transport') and session.transport:
        # Providers that synthesise at the target speed must not be stretched
        # again: doing both applied the setting twice (1.25x came out nearer
        # 1.38x) and added time-stretch artefacts on top of a clean resynthesis.
        transport_speed = 1.0 if getattr(
            session.tts_service, 'applies_own_playback_speed', False
        ) else speed
        session.transport.output().set_speed(transport_speed)
    else:
        session.logger.warning("Transport not available, cannot update playback speed")


def _cmd_set_speech_volume(session, params):
    volume = params.get('volume', 100)
    volume = max(0, min(100, volume))
    session.logger.debug(f"Speech volume changed to {volume}%")
    if hasattr(session, 'transport') and session.transport:
        session.transport.output().set_volume(volume / 100.0)
    else:
        session.logger.warning("Transport not available, cannot update speech volume")


def _cmd_set_elevenlabs_voice_settings(session, params):
    from .services import ElevenLabsTTSService

    stability = params.get('stability')
    similarity_boost = params.get('similarity_boost')
    style = params.get('style')
    use_speaker_boost = params.get('use_speaker_boost')

    if stability is not None:
        session.settings['elevenlabs_stability'] = float(stability)
    if similarity_boost is not None:
        session.settings['elevenlabs_similarity_boost'] = float(similarity_boost)
    if style is not None:
        session.settings['elevenlabs_style'] = float(style)
    if use_speaker_boost is not None:
        session.settings['elevenlabs_use_speaker_boost'] = bool(use_speaker_boost)

    if hasattr(session, 'tts_service') and session.tts_service and isinstance(session.tts_service, ElevenLabsTTSService):
        session.tts_service.set_elevenlabs_voice_settings(
            stability=stability,
            similarity_boost=similarity_boost,
            style=style,
            use_speaker_boost=use_speaker_boost,
        )
        session.logger.debug("Updated ElevenLabs voice_settings in TTS service")
    else:
        session.logger.debug("TTS service is not ElevenLabs; ignoring set_elevenlabs_voice_settings")


def _cmd_set_vad_threshold(session, params):
    threshold = params.get('threshold', 50)
    confidence = max(VAD_CONFIDENCE_MIN, min(VAD_CONFIDENCE_MAX, threshold / 100.0))
    try:
        session.settings['vad_threshold'] = threshold
    except Exception:
        pass
    session.logger.debug(f"Setting VAD threshold to {threshold}% (confidence: {confidence:.2f})")

    if hasattr(session, 'stt_service') and session.stt_service and hasattr(session.stt_service, 'set_vad_threshold'):
        try:
            session.stt_service.set_vad_threshold(threshold)
        except Exception as e:
            session.logger.warning(f"Failed to update STT VAD threshold mapping: {e}")

    if hasattr(session, 'vad_analyzer') and session.vad_analyzer:
        try:
            from .libs import VADParams
            if VADParams is not None:
                try:
                    # Keep start_secs/min_volume (VADParams(confidence) alone
                    # silently reset start_secs to Pipecat's default).
                    from .vad_params import build_vad_params
                    vad_params = build_vad_params(
                        threshold, hands_free=bool(getattr(session, 'is_hands_free', False))
                    )
                    session.vad_analyzer.set_params(vad_params)
                    session.logger.debug("VAD analyzer params updated (using VADParams)")
                except Exception as e:
                    session.logger.warning(f"Failed to set VAD params with VADParams object: {e}")
            else:
                session.logger.warning("VADParams not available, skipping direct VAD update.")
        except Exception as e:
            session.logger.error(f"Failed to set VAD params: {e}")
    else:
        session.logger.warning("VAD analyzer not available")

    if hasattr(session, 'transport') and session.transport:
        try:
            session.transport.output().set_base_vad_confidence(confidence)
        except Exception as e:
            session.logger.warning(f"Failed to update transport base confidence: {e}")


def _cmd_set_bargein_mode(session, params):
    """Set the TTS-time barge-in policy: 'smart' | 'always' | 'off'."""
    mode = str(params.get('mode', 'smart') or 'smart').strip().lower()
    if mode not in ('smart', 'always', 'off'):
        session.logger.warning("Ignoring invalid barge-in mode: %r", mode)
        return
    try:
        session.settings['bargein_mode'] = mode
    except Exception:
        pass
    stt = getattr(session, 'stt_service', None)
    if stt is not None and hasattr(stt, 'set_bargein_mode'):
        try:
            stt.set_bargein_mode(mode)
        except Exception as e:
            session.logger.warning(f"Failed to set STT barge-in mode: {e}")
    session.logger.debug(f"Barge-in mode set to {mode}")


# ---------------------------------------------------------------------------
# Mode commands
# ---------------------------------------------------------------------------

def _session_running_loop(session):
    """Return the stored pipeline loop when it is running."""
    loop = getattr(getattr(session, "runner", None), "_loop", None)
    if loop is None:
        loop = getattr(session, "_main_loop", None)
    if loop is not None and getattr(loop, "is_running", lambda: False)():
        return loop
    return None


def _bind_service_event_loop(service, loop) -> None:
    """Copy the pipeline loop onto STT/S2S so PTT can schedule from another thread."""
    if service is None or loop is None:
        return
    current = getattr(service, "_event_loop", None)
    if current is None or not getattr(current, "is_running", lambda: False)():
        try:
            service._event_loop = loop
        except Exception:
            pass


def _run_on_session_loop(session, callback) -> None:
    """Run ``callback`` on the pipeline loop when PTT arrives from another thread."""
    loop = _session_running_loop(session)
    if loop is None:
        callback()
        return
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is loop:
        callback()
        return
    loop.call_soon_threadsafe(callback)


def _audio_input_should_be_active(session) -> bool:
    return bool(
        getattr(session, 'is_listening', True)
        and (
            getattr(session, 'is_hands_free', False)
            or getattr(session, 'ptt_active', False)
            or getattr(session, 'is_dictating', False)
        )
    )


def _set_audio_input_active(session, active: bool, reason: str, *, force: bool = False):
    transport = getattr(session, 'transport', None)
    if not transport or not hasattr(transport, 'input'):
        return

    try:
        input_transport = transport.input()
    except Exception as exc:
        session.logger.debug("Audio input power sync skipped (%s): %s", reason, exc)
        return

    method_name = 'resume_input' if active else 'pause_idle_input'
    method = getattr(input_transport, method_name, None)
    if method is None:
        return

    if active and not force:
        try:
            health = input_transport.get_input_health()
        except Exception:
            health = {}
        if (
            health.get("enabled")
            and health.get("stream_active")
            and health.get("audio_task_alive")
            and not health.get("stream_callbacks_stale")
        ):
            session.logger.debug("Audio input power sync: already active reason=%s", reason)
            return

    target_loop = _session_running_loop(session)

    session.logger.debug("Audio input power sync: active=%s reason=%s", active, reason)
    try:
        if inspect.iscoroutinefunction(method):
            if target_loop:
                asyncio.run_coroutine_threadsafe(method(), target_loop)
            else:
                session.logger.debug(
                    "Audio input power sync skipped (%s): no running event loop for coroutine resume",
                    reason,
                )
        elif target_loop:
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is target_loop:
                method()
            else:
                target_loop.call_soon_threadsafe(method)
        else:
            # Unit tests and startup before the pipeline loop exists.
            method()
    except RuntimeError as exc:
        session.logger.warning("Audio input power sync failed (%s): %s", reason, exc)


def _sync_audio_input_power(session, reason: str):
    _set_audio_input_active(session, _audio_input_should_be_active(session), reason)


def _schedule_audio_input_idle_pause(session, reason: str, delay: float = 1.0):
    target_loop = getattr(getattr(session, 'runner', None), '_loop', None)
    if target_loop is None:
        target_loop = getattr(session, '_main_loop', None)

    def pause_if_still_idle():
        if not _audio_input_should_be_active(session):
            _set_audio_input_active(session, False, reason)

    if target_loop and target_loop.is_running():
        async def delayed_pause():
            await asyncio.sleep(delay)
            pause_if_still_idle()

        asyncio.run_coroutine_threadsafe(delayed_pause(), target_loop)
    else:
        pause_if_still_idle()


def _cmd_set_listening(session, params):
    enabled = _parse_bool((params or {}).get('enabled'), default=True)
    old_state = getattr(session, 'is_listening', True)
    session.is_listening = enabled
    session.logger.info(f"LISTENING STATE CHANGED: {old_state} -> {enabled}")

    if not enabled:
        _cancel_pending_ptt_release(session)
        session.ptt_active = False
        session._ptt_for_dictation = False
        session.is_dictating = False
        stt = getattr(session, 'stt_service', None)
        if stt is not None and hasattr(stt, 'discard_voice_capture'):
            try:
                stt.discard_voice_capture()
            except Exception as exc:
                session.logger.debug("set_listening(False): discard_voice_capture failed: %s", exc)
        if hasattr(session, 'llm_service') and session.llm_service:
            session.llm_service.set_listening(False)
        _set_audio_input_active(session, False, "set_listening_off", force=True)
        return

    if hasattr(session, 'llm_service') and session.llm_service:
        session.llm_service.set_listening(True)
    else:
        session.logger.debug("LLM service not yet available to update listening state (expected during startup)")
    if _audio_input_should_be_active(session):
        _set_audio_input_active(session, True, "set_listening_on", force=True)
    else:
        _sync_audio_input_power(session, "set_listening")


def _apply_mode_vad_params(session):
    """Re-apply VADParams for the current mode (hands-free vs PTT)."""
    vad = getattr(session, 'vad_analyzer', None)
    if not vad:
        return
    try:
        from .vad_params import build_vad_params
        threshold = (getattr(session, 'settings', None) or {}).get('vad_threshold', 50)
        vad.set_params(build_vad_params(threshold, hands_free=bool(session.is_hands_free)))
    except Exception as e:
        session.logger.warning(f"Failed to re-apply VAD params for mode change: {e}")


def _cmd_set_hands_free(session, params):
    enabled = params.get('enabled', False)
    llm = getattr(session, 'llm_service', None)
    settings = getattr(session, 'settings', None)
    if params.get('dictation'):
        # The worker may already have finished dictation or started another one
        # by the time the temporary mode event returns from the GUI process.
        if llm is None or llm._is_hands_free != enabled:
            return
    elif llm is not None and getattr(llm, '_is_dictating', False) is True:
        if getattr(llm, '_hands_free_before_dictation', False) != enabled and settings is not None:
            settings['voice_processing_mode'] = 'auto'
            _set_voice_processing(session, bool(session.is_hands_free))
        llm._hands_free_before_dictation = enabled
        return

    clear_pending_restore = bool(params.get('clear_pending_restore', False))
    old_value = session.is_hands_free
    session.is_hands_free = enabled
    session.logger.info(f"Hands-free mode changed: {old_value} -> {enabled} (PTT mode: {not enabled})")
    if hasattr(session, 'stt_service') and session.stt_service:
        session.stt_service.set_hands_free(enabled)
    else:
        session.logger.debug("STT service not yet available - cannot update hands-free mode (expected during startup)")
    if hasattr(session, 'llm_service') and session.llm_service:
        if clear_pending_restore:
            session.llm_service._hands_free_before_dictation = False
            session.logger.info("Cleared pending hands-free restore after explicit user disable")
        session.llm_service.set_hands_free(enabled)
    if hasattr(session, 'tts_service') and session.tts_service:
        session.tts_service.set_hands_free(enabled)
    if getattr(session, 's2s_service', None) and hasattr(session.s2s_service, 'set_hands_free'):
        session.s2s_service.set_hands_free(enabled)
    _apply_mode_vad_params(session)
    _sync_audio_input_power(session, "set_hands_free")
    if old_value != enabled and not params.get('dictation') and settings is not None:
        settings['voice_processing_mode'] = 'auto'
    _set_voice_processing(session, _effective_voice_processing(session, enabled))
    session.logger.debug("All services updated - audio input power synced to active voice mode")


def _effective_voice_processing(session, hands_free: bool) -> bool:
    from distr.core.audio.voice_processing import voice_processing_enabled

    mode = (getattr(session, 'settings', None) or {}).get('voice_processing_mode', 'auto')
    return voice_processing_enabled(hands_free, mode)


def _cmd_set_voice_processing(session, params):
    """Apply the AEC override for the current listening mode."""
    params = params or {}
    if 'mode' in params:
        mode = str(params.get('mode') or 'auto').lower()
    elif 'enabled' in params:
        mode = 'on' if params.get('enabled') else 'off'
    else:
        mode = 'auto'
    if mode not in ('auto', 'on', 'off'):
        mode = 'auto'
    try:
        if session.settings is not None:
            session.settings['voice_processing_mode'] = mode
    except Exception:
        pass
    hands_free = bool(getattr(session, 'is_hands_free', False))
    effective = _effective_voice_processing(session, hands_free)
    session.logger.warning(
        "AEC switch: mode=%s (hands_free=%s) -> audio processing %s",
        mode, hands_free, "ON" if effective else "OFF",
    )
    _set_voice_processing(session, effective)


def _set_voice_processing(session, enabled: bool) -> None:
    transport = getattr(session, "transport", None)
    if transport is None or not hasattr(transport, "set_voice_processing"):
        return
    def apply():
        try:
            transport.set_voice_processing(bool(enabled))
        except Exception:
            session.logger.warning("Could not toggle voice processing", exc_info=True)

    # Commands run on a worker thread. The VPIO subprocess pipe is owned by
    # the audio event loop and must be written on that loop.
    loop = getattr(session, "_main_loop", None)
    if loop is not None and loop.is_running():
        loop.call_soon_threadsafe(apply)
    else:
        apply()


# ---------------------------------------------------------------------------
# Decisions Live: hand the mic/speaker to Live, then restore the prior state
# ---------------------------------------------------------------------------

def _live_suspend_ack_path(token: str):
    import os
    from pathlib import Path

    safe = "".join(c for c in str(token or "") if c.isalnum() or c in "-_")[:64]
    return Path.home() / ".decisions" / "cache" / f"live_voice_suspend_{safe or 'default'}.ack"


def _run_on_audio_loop(session, coro_factory, timeout: float = 3.0):
    loop = getattr(getattr(session, "runner", None), "_loop", None) or getattr(session, "_main_loop", None)
    if loop is None or not loop.is_running():
        return None
    return asyncio.run_coroutine_threadsafe(coro_factory(), loop).result(timeout=timeout)


def _helper_running_now(transport):
    """Whether the main VPIO helper process is alive right now (None if unknown)."""
    if transport is None or not hasattr(transport, "_proc"):
        return None
    proc = getattr(transport, "_proc", None)
    return proc is not None and getattr(proc, "returncode", None) is None


def _cmd_suspend_for_live(session, params):
    """Pause the main voice pipeline while Decisions Live runs and release its audio helper."""
    params = params or {}
    state = getattr(session, "_live_suspend_state", None)
    if state is None:
        state = {
            "is_listening": bool(getattr(session, "is_listening", True)),
            "helper_was_running": False,
        }
        session._live_suspend_state = state
        if state["is_listening"]:
            _cmd_set_listening(session, {"enabled": False})
        try:
            _cmd_interrupt_tts(session, {})
        except Exception:
            session.logger.debug("interrupt_tts during Live suspend failed", exc_info=True)
        transport = getattr(session, "transport", None)
        if transport is not None and hasattr(transport, "suspend_for_live"):
            # Remember whether the helper was running BEFORE stopping it, so a slow
            # release (TimeoutError on the audio loop) cannot lose that fact.
            running_before = _helper_running_now(transport)
            if running_before:
                state["helper_was_running"] = True
            try:
                released = _run_on_audio_loop(session, transport.suspend_for_live)
                state["helper_was_running"] = bool(state["helper_was_running"] or released)
            except Exception:
                session.logger.warning("Could not release audio helper for Decisions Live", exc_info=True)
                if running_before is None and _helper_running_now(transport) is None:
                    # Unknown transport shape and no result: assume it was running if Live suspended it.
                    state["helper_was_running"] = bool(getattr(transport, "_live_suspended", False))
        session.logger.info(
            "Main voice pipeline suspended for Decisions Live (was_listening=%s, helper_was_running=%s)",
            state["is_listening"],
            state["helper_was_running"],
        )
    token = params.get("token")
    if token:
        try:
            path = _live_suspend_ack_path(token)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("ok")
        except Exception:
            session.logger.debug("Could not write Live suspend ack", exc_info=True)


def _cmd_resume_after_live(session, params):
    """Restore the main voice pipeline to the state it had before Decisions Live started."""
    params = params or {}
    state = getattr(session, "_live_suspend_state", None)
    if state is not None:
        session._live_suspend_state = None
        transport = getattr(session, "transport", None)
        should_listen = bool(state.get("is_listening"))
        if transport is not None and hasattr(transport, "resume_after_live"):
            try:
                restart = bool(state.get("helper_was_running") or should_listen)
                _run_on_audio_loop(session, lambda: transport.resume_after_live(restart=restart))
            except Exception:
                session.logger.warning("Could not restore audio helper after Decisions Live", exc_info=True)
        if should_listen and not getattr(session, "is_listening", True):
            _cmd_set_listening(session, {"enabled": True})
        if should_listen:
            try:
                _set_audio_input_active(session, True, "resume_after_live", force=True)
            except Exception:
                session.logger.debug("Force audio input reactivate after Live skipped", exc_info=True)
        session.logger.info(
            "Main voice pipeline restored after Decisions Live (listening=%s)",
            getattr(session, "is_listening", None),
        )
    manager = getattr(session, "chat_manager", None)
    sync_cid = params.get("chat_id") if isinstance(params, dict) else None
    if not sync_cid and manager is not None and callable(getattr(manager, "get_current_chat", None)):
        sync_cid = manager.get_current_chat()
    if sync_cid:
        _cmd_refresh_compacted_chat(session, {"chat_id": sync_cid})


def _cmd_resume_after_wake(session, params):
    """Reopen the mic and live sockets without changing listening mode."""
    del params
    session.logger.info("Restoring voice IO after wake in the current mode")
    _set_audio_input_active(
        session,
        _audio_input_should_be_active(session),
        "system_wake",
        force=True,
    )
    if getattr(session, "is_hands_free", False):
        stt = getattr(session, "stt_service", None)
        if stt is not None and hasattr(stt, "request_realtime_reconnect"):
            stt.request_realtime_reconnect()
    s2s = getattr(session, "s2s_service", None)
    if (
        s2s is not None
        and getattr(s2s, "_enabled", False)
        and hasattr(s2s, "_schedule_coro")
        and hasattr(s2s, "_reconnect")
    ):
        s2s._schedule_coro(s2s._reconnect())


def _cmd_set_dictating(session, params):
    enabled = params.get('enabled', False)
    session.is_dictating = enabled
    session.logger.debug(f"Dictation mode changed: {enabled}")
    if hasattr(session, 'stt_service') and session.stt_service:
        if hasattr(session.stt_service, 'set_dictating'):
            session.stt_service.set_dictating(enabled)
            session.logger.debug(f"Updated STT service dictation mode: {enabled}")
        else:
            session.logger.warning("STT service does not support set_dictating()")
    else:
        session.logger.debug("STT service not yet available - dictation state will be restored when STT starts")
    if getattr(session, 's2s_service', None) and hasattr(session.s2s_service, 'set_dictating'):
        session.s2s_service.set_dictating(enabled)
    _sync_audio_input_power(session, "set_dictating")


def _cmd_set_speaker_enabled(session, params):
    """Params: speak (from web) or enabled (from Qt signal) - both mean TTS on/off."""
    val = params.get('speak', params.get('enabled'))
    enabled = _parse_bool(val, default=True)
    if hasattr(session, 'llm_service') and session.llm_service:
        session.llm_service.set_speaker_enabled(enabled)
        session.logger.debug(f"Speaker (TTS) set to: {enabled}")


def _cmd_stop_dictation(session, params):
    if getattr(session, '_ptt_for_dictation', False):
        _cmd_dictation_hotkey_released(session, params)
        return
    if hasattr(session, 'llm_service') and session.llm_service:
        if hasattr(session.llm_service, '_stop_dictation'):
            session.llm_service._stop_dictation()
            session.logger.debug("Dictation stopped via command")
        else:
            session.logger.warning("LLM service does not support dictation")


# ---------------------------------------------------------------------------
# Interaction commands
# ---------------------------------------------------------------------------

def _requested_chat_id(params):
    if not isinstance(params, dict):
        return None
    raw_chat_id = params.get('chat_id')
    if raw_chat_id in (None, ""):
        return None
    try:
        chat_id = int(raw_chat_id)
    except (TypeError, ValueError):
        return None
    return chat_id if chat_id > 0 else None


def _chat_id_exists_for_input(chat_id: int) -> bool:
    try:
        from distr.core.db import Chat, get_session

        with get_session() as db:
            return db.get(Chat, int(chat_id)) is not None
    except Exception:
        return True


def _apply_requested_chat_for_input(session, params):
    chat_id = _requested_chat_id(params)
    if chat_id is None:
        return None
    if not _chat_id_exists_for_input(chat_id):
        session.logger.warning(
            "process_text_input: ignoring stale requested chat_id=%s",
            chat_id,
        )
        return None

    session._agent_current_chat_id_from_signal = chat_id
    swap_params = {"chat_id": chat_id}
    # The chat row is the source of truth; request provider/model are applied
    # only after that swap, and only when they were explicitly provided.
    if isinstance(params, dict):
        if params.get("provider"):
            swap_params["provider"] = params.get("provider")
        if params.get("model_name"):
            swap_params["model_name"] = params.get("model_name")
    _cmd_current_chat_changed(session, swap_params)
    return chat_id

def _input_delivery_reply(session, params, text, *, error=False):
    payload = {"text": text, "error": text if error else None,
               "chat_id": _requested_chat_id(params),
               "external_surface": params.get("external_surface"),
               "external_request_id": params.get("external_request_id"),
               "is_telegram": bool(params.get("is_telegram"))}
    session.event_queue.put(("input_delivery_result", payload))
    return payload


def _route_development_input(session, params):
    chat_id = _requested_chat_id(params)
    if chat_id is None:
        if params.get("chat_id") not in (None, ""):
            raise ValueError("The requested conversation id is invalid.")
        return False
    from distr.core.db import Chat, get_session
    from distr.core.workflow.development_threads import is_development_thread
    from distr.core.workflow.development_control import enqueue_command, dispatch_command

    with get_session() as db:
        chat = db.get(Chat, chat_id)
        if chat is None:
            raise LookupError("The requested conversation is unavailable. Please select it again.")
        development = is_development_thread(db, chat)
        project_id = int(chat.project_id) if chat.project_id is not None else None
    if not development:
        return False
    text = str(params.get("text", "") or "")
    source = params.get("external_surface") or ("telegram" if params.get("is_telegram") else "desktop")
    if text.strip():
        from distr.core.workflow.canonical_execution import authorize_direct_turn

        authorize_direct_turn(
            chat_id=chat_id,
            prompt=text,
            project_id=project_id,
            source=str(source or "external_input"),
            metadata={"source_type": "external_input"},
            entry_point="agent.command_handler._route_development_input",
        )
    command = enqueue_command(chat_id, text,
                              source=params.get("external_surface") or ("telegram" if params.get("is_telegram") else "desktop"),
                              source_ref=params.get("external_request_id"))
    delivery = dispatch_command(int(command["id"]))
    if delivery.get("error"):
        raise ValueError("The Development thread could not accept the instruction. Please retry.")
    _input_delivery_reply(session, params,
                          "The Development thread accepted the instruction." if delivery.get("dispatched")
                          else "The instruction is queued in the Development thread.")
    return True


def _cmd_process_text_input(session, params):
    text = params.get('text', '')
    try:
        if _route_development_input(session, params):
            return
        requested_chat_id = _apply_requested_chat_for_input(session, params)
    except Exception:
        _input_delivery_reply(session, params, "I could not deliver that input to the requested conversation. Please retry.", error=True)
        return
    # Cancel welcome message task — but wait briefly for TTS to finish
    # the current sentence so we don't leave the player window open
    if session._welcome_task and not session._welcome_task.done():
        session.logger.debug("process_text_input: Gracefully stopping welcome message for user input")
        # Signal the welcome loop to stop after current sentence
        if hasattr(session, 'tts_service') and session.tts_service:
            session.tts_service._cancelled = True
        session._welcome_task.cancel()
        # Welcome task may have been sleeping (WELCOME_DELAY) — CancelledError path that
        # clears _cancelled might not run. LLMFullResponseStartFrame also clears this, but
        # reset now so no stray TextFrames are dropped before StartFrame arrives.
        if hasattr(session, 'tts_service') and session.tts_service:
            session.tts_service._cancelled = False
            session.logger.info(
                "process_text_input: cleared TTS _cancelled after welcome interrupt (next reply can speak)",
            )

    is_telegram = _parse_bool(params.get('is_telegram'), default=False) if isinstance(params, dict) else False
    uploaded_image_path = params.get('uploaded_image_path', None)
    speaker_val = params.get('speak') if isinstance(params, dict) and 'speak' in params else None
    speaker_override = _parse_bool(speaker_val, default=True) if speaker_val is not None else None
    telegram_input_type = (
        params.get('telegram_input_type')
        if isinstance(params, dict) and params.get('telegram_input_type') in ('text', 'voice')
        else None
    )
    external_surface = (
        str(params.get('external_surface') or '').strip().lower()
        if isinstance(params, dict)
        else ''
    ) or None
    external_request_id = (
        str(params.get('external_request_id') or '').strip()
        if isinstance(params, dict)
        else ''
    ) or None
    work_intake_uid = str(
        params.get("work_intake_uid") or ""
    ).strip() if isinstance(params, dict) else ""
    telegram_source = params.get("telegram_source") if isinstance(params, dict) and external_surface == "telegram" else None
    session.logger.debug(f"process_text_input: speak param={speaker_val}, parsed={speaker_override}, current _speaker_enabled={getattr(session.llm_service, '_speaker_enabled', None) if hasattr(session, 'llm_service') and session.llm_service else 'N/A'}")

    # Save current speaker state so we can restore it after a speak=False request.
    # Without this, speak=False (e.g. workflow reports) permanently silences the
    # agent for all subsequent user requests.
    prev_speaker_enabled = None
    if speaker_override is not None and hasattr(session, 'llm_service') and session.llm_service:
        prev_speaker_enabled = getattr(session.llm_service, '_speaker_enabled', True)
        session.llm_service.set_speaker_enabled(speaker_override)
        session.logger.debug(f"Speaker set to {speaker_override} (from request) before processing text. After set: _speaker_enabled={session.llm_service._speaker_enabled}")

    if text and hasattr(session, 'llm_service') and session.llm_service:
        session.logger.debug(f"Processing text input: '{text[:50]}...' (is_telegram={is_telegram}, uploaded_image_path={uploaded_image_path})")
        if uploaded_image_path and os.path.exists(uploaded_image_path):
            import threading
            threading.current_thread().telegram_uploaded_image = uploaded_image_path
            session.logger.debug(f"Stored uploaded image path on agent thread: {uploaded_image_path}")

        _loop = getattr(session.runner, '_loop', None) if session.runner else None
        if _loop is None:
            _loop = getattr(session, '_main_loop', None)
        if _loop and _loop.is_running():
            # Capture prev_speaker_enabled for the restore callback
            _prev = prev_speaker_enabled
            _llm = session.llm_service

            skip_user_persist = bool(
                isinstance(params, dict) and params.get('skip_user_persist')
            )

            async def _run_and_restore():
                intake_context_token = None
                if work_intake_uid or telegram_source:
                    from distr.core.chat_manager import activate_work_intake_context

                    intake_context_token = activate_work_intake_context(work_intake_uid, telegram_source=telegram_source)
                automation_run_id = (
                    int(params.get('automation_run_id'))
                    if isinstance(params, dict) and params.get('automation_run_id') is not None
                    else None
                )
                automation_name = (
                    str(params.get('automation_name') or 'Automation')
                    if isinstance(params, dict) and params.get('automation_name')
                    else 'Automation'
                )
                if automation_run_id is not None:
                    _llm._automation_subagent_run_id = automation_run_id
                    _llm._automation_subagent_name = automation_name
                try:
                    await _llm.process_chat_input(
                        text,
                        is_telegram=is_telegram,
                        uploaded_image_path=uploaded_image_path or None,
                        speaker_enabled=speaker_override,
                        telegram_input_type=telegram_input_type,
                        external_surface=external_surface,
                        external_request_id=external_request_id,
                        skip_user_persist=skip_user_persist,
                        requested_chat_id=requested_chat_id,
                    )
                except Exception:
                    _input_delivery_reply(session, params, "I could not process that input in the requested conversation. Please retry.", error=True)
                finally:
                    if intake_context_token is not None:
                        from distr.core.chat_manager import reset_work_intake_context

                        reset_work_intake_context(intake_context_token)
                    # Restore speaker state after a speak-override request so
                    # subsequent user requests are not silenced.
                    if _prev is not None and speaker_override is not None:
                        _llm.set_speaker_enabled(_prev)
                        session.logger.debug(
                            "process_text_input: restored _speaker_enabled=%s after speak=%s request",
                            _prev, speaker_override,
                        )
                    if automation_run_id is not None and getattr(_llm, '_automation_subagent_run_id', None):
                        try:
                            from distr.core.automation_subagent import finalize_automation_subagent_from_agent

                            finalize_automation_subagent_from_agent(
                                int(automation_run_id),
                                automation_name=automation_name,
                                success=False,
                                summary="Automation was interrupted before completion.",
                            )
                        except Exception:
                            session.logger.debug(
                                "process_text_input: automation finalize after interrupt failed",
                                exc_info=True,
                            )
                        _llm._automation_subagent_run_id = None
                        _llm._automation_subagent_name = None

            asyncio.run_coroutine_threadsafe(_run_and_restore(), _loop)
        else:
            session.logger.warning(
                "Cannot process text input: event loop not available (runner=%s, _main_loop=%s)",
                getattr(session.runner, '_loop', None) if session.runner else None,
                getattr(session, '_main_loop', None),
            )
            if getattr(session, '_pending_text_inputs', None) is None:
                session._pending_text_inputs = []
            # Preserve the complete request. Reconstructing a short tuple used
            # to lose speak/correlation/persistence metadata while the agent
            # event loop was still starting.
            session._pending_text_inputs.append(dict(params))
    else:
        _input_delivery_reply(session, params, "I could not process that input because the agent is unavailable or the message is empty. Please retry.", error=True)



_MIN_PTT_HOLD_SECONDS = 0.25
# Let in-flight CoreAudio / asyncio mic frames drain after key-up so the final
# spoken word/syllable is never chopped off in either Agent PTT or Dictation.
_PTT_RELEASE_TAIL_SECONDS = 0.25


def _cancel_pending_ptt_release(session):
    handle = getattr(session, "_ptt_release_handle", None)
    if handle is not None:
        try:
            handle.cancel()
        except Exception:
            session.logger.debug("PTT: Could not cancel pending release", exc_info=True)
        session._ptt_release_handle = None


def _discard_chat_voice_capture(session, previous_chat_id):
    """Cancel audio belonging to the previous chat before changing the pipeline."""
    was_capturing = _audio_input_should_be_active(session)
    llm = session.llm_service
    had_pending_transcript = llm is not None and (
        getattr(llm, '_voice_capture_pending', False) or getattr(llm, '_dictation_release_pending', False)
    )
    _cancel_pending_ptt_release(session)
    session.ptt_active = False
    session._ptt_for_dictation = False
    session.is_dictating = False
    stt = getattr(session, 'stt_service', None)
    if stt is not None:
        stt.discard_voice_capture()
        stt.set_dictating(False)
    if llm is not None:
        llm.set_ptt_active(False)
        llm._voice_capture_pending = False
        llm._last_ptt_transcription_text = None
        llm._stop_dictation()
        # Carry a restored mode into a replacement LLM before the event can
        # round-trip through the GUI and reach the new service.
        if getattr(llm, '_is_hands_free', False) is True and not session.is_hands_free:
            _cmd_set_hands_free(session, {"enabled": True, "dictation": True})
        if previous_chat_id and (was_capturing or had_pending_transcript):
            llm._notify_transcription_progress(previous_chat_id, "", done=True, discard_live_preview=True)
    tts = getattr(session, 'tts_service', None)
    if tts is not None and hasattr(tts, 'set_ptt_active'):
        tts.set_ptt_active(False)
    try:
        from .speech_gate_processor import speech_gate_for

        gate = speech_gate_for(session)
        if gate is not None:
            gate.on_cancel()
    except Exception:
        pass
    s2s = getattr(session, 's2s_service', None)
    if s2s is not None:
        s2s.discard_voice_capture()
        s2s.set_dictating(False)
    _sync_audio_input_power(session, "chat_switch")


def _cmd_push_to_talk_start(session, params):
    for_dictation = bool((params or {}).get("for_dictation"))
    if not getattr(session, "is_listening", True):
        session.logger.info(
            "PTT: Ignoring push_to_talk_start because listening is disabled (for_dictation=%s)",
            for_dictation,
        )
        return
    if getattr(session, "_live_suspend_state", None) is not None:
        # Quick-pause wake: if Basejump Live had suspended the main voice pipeline,
        # immediately restore the audio helper so dictation or agent PTT captures audio
        # cleanly instead of dropping the hotkey or recording an empty buffer.
        session.logger.info(
            "PTT: Waking main voice audio helper from Basejump Live suspend (for_dictation=%s)",
            for_dictation,
        )
        _cmd_resume_after_live(session, {})
    if getattr(session, 'ptt_active', False):
        release_pending = getattr(session, '_ptt_release_handle', None) is not None
        if not release_pending and getattr(session, '_ptt_for_dictation', False) == for_dictation:
            return
        stt = getattr(session, 'stt_service', None)
        if stt is not None:
            stt.discard_voice_capture()
    _cancel_pending_ptt_release(session)
    llm = getattr(session, 'llm_service', None)
    if not for_dictation and (
        getattr(session, '_ptt_for_dictation', False) or getattr(llm, '_dictation_release_pending', False) is True
    ):
        _cmd_set_dictating(session, {"enabled": False})
        if llm is not None:
            llm._stop_dictation()
    session.logger.debug(
        "PTT: Push-to-talk START received (for_dictation=%s)",
        for_dictation,
    )
    session.ptt_active = True
    session._ptt_started_at = time.monotonic()
    # Capture the mode for this specific press. The session-level dictation
    # flag can remain true while an asynchronous dictation transcript drains;
    # using it at release time can therefore reject a later, valid agent PTT.
    session._ptt_for_dictation = for_dictation
    try:
        from .speech_gate_processor import speech_gate_for

        gate = speech_gate_for(session)
        if gate is not None:
            # Dictation parks the response for replay after release; agent PTT
            # interrupts the old response because the user is asking anew.
            gate.on_capture_started(park=for_dictation)
    except Exception:
        pass
    if not for_dictation and hasattr(session, 'llm_service') and session.llm_service and hasattr(session.llm_service, 'set_ptt_active'):
        session.llm_service.set_ptt_active(True)
    # Resume mic forwarding before STT arms capture or pipeline interruption runs.
    _set_audio_input_active(session, True, "push_to_talk_start", force=True)

    pipeline_loop = _session_running_loop(session)
    _bind_service_event_loop(getattr(session, "stt_service", None), pipeline_loop)
    _bind_service_event_loop(getattr(session, "s2s_service", None), pipeline_loop)

    if hasattr(session, 'tts_service') and session.tts_service and hasattr(session.tts_service, 'set_ptt_active'):
        try:
            session.tts_service.set_ptt_active(True)
        except Exception as exc:
            session.logger.warning("PTT: TTS set_ptt_active failed (%s); continuing", exc)

    if getattr(session, 's2s_service', None) and hasattr(session.s2s_service, 'set_ptt_active'):
        try:
            session.s2s_service.set_ptt_active(True, queue_interruption=not for_dictation)
        except Exception as exc:
            session.logger.warning("PTT: S2S set_ptt_active failed (%s); continuing", exc)

    if hasattr(session, 'stt_service') and session.stt_service:
        # Agent PTT must interrupt current speech; dictation only captures for typing.
        try:
            session.stt_service.set_ptt_active(True, queue_interruption=not for_dictation)
        except Exception as exc:
            session.logger.warning("PTT: STT interrupt failed (%s); continuing", exc)
    else:
        session.logger.debug("PTT: STT service not yet available - PTT state will be restored when STT starts")

    # Retry resume shortly after start — mic task can lag the command thread.
    target_loop = getattr(getattr(session, 'runner', None), '_loop', None) or getattr(session, '_main_loop', None)
    if target_loop and getattr(target_loop, 'is_running', lambda: False)() is True:
        def _retry_resume():
            if not _audio_input_should_be_active(session):
                session.logger.debug("PTT: Skipping stale audio-input resume after release")
                return
            _set_audio_input_active(session, True, "push_to_talk_start_retry", force=True)
            try:
                health = session.transport.input().get_input_health()
                session.logger.info("PTT: Audio input health after start: %s", health)
            except Exception as exc:
                session.logger.debug("PTT: Could not read audio input health after start: %s", exc)

        try:
            target_loop.call_soon_threadsafe(target_loop.call_later, 0.05, _retry_resume)
        except RuntimeError as exc:
            session.logger.debug("PTT: retry resume not scheduled (%s)", exc)

    if for_dictation:
        return

    # Agent PTT: stop any in-flight speech before the new utterance is processed.
    if hasattr(session, 'llm_service') and session.llm_service:
        if hasattr(session.llm_service, '_one_shot_dictation_armed'):
            session.llm_service._one_shot_dictation_armed = False
        if hasattr(session.llm_service, '_cancelled'):
            session.llm_service._cancelled = True
    if hasattr(session, 'tts_service') and session.tts_service:
        tts = session.tts_service

        def _interrupt_tts_for_ptt():
            # A new response clears _cancelled; invalidate old sentence generations too.
            if hasattr(tts, 'abort_pending_synthesis'):
                tts.abort_pending_synthesis()
            if hasattr(tts, 'mark_bargein'):
                tts.mark_bargein()
            if hasattr(tts, '_cancelled'):
                tts._cancelled = True
                if hasattr(tts, '_cancelled_since'):
                    tts._cancelled_since = time.monotonic()
            if hasattr(tts, '_text_buffer'):
                tts._text_buffer = ""

        try:
            _run_on_session_loop(session, _interrupt_tts_for_ptt)
        except Exception as exc:
            session.logger.warning("PTT: TTS interrupt scheduling failed (%s); continuing", exc)

    # Cancel welcome message task if still running (PTT during welcome)
    welcome = getattr(session, "_welcome_task", None)
    if welcome is not None and not welcome.done():
        def _cancel_welcome():
            task = getattr(session, "_welcome_task", None)
            if task is not None and not task.done():
                task.cancel()

        try:
            _run_on_session_loop(session, _cancel_welcome)
            session.logger.debug("PTT: Cancelled welcome message task")
        except Exception:
            session.logger.debug("PTT: Could not cancel welcome task", exc_info=True)

    # Use the proper Pipecat interruption mechanism (same as barge-in and stop button).
    # push_interruption_task_frame_and_wait() broadcasts InterruptionFrame to ALL
    # processors simultaneously via PipelineTask, avoiding the sequential propagation
    # that kills the output transport's processing loop.
    stt_started = bool(
        hasattr(session, 'stt_service')
        and session.stt_service
        and getattr(session.stt_service, '_FrameProcessor__started', False)
    )
    runner_loop = getattr(getattr(session, "runner", None), "_loop", None)
    if (
        stt_started
        and isinstance(runner_loop, asyncio.AbstractEventLoop)
        and runner_loop.is_running() is True
    ):
        async def send_ptt_interruption():
            try:
                await session.stt_service.push_interruption_task_frame_and_wait()
                session.logger.debug("PTT: Pipeline interruption broadcast via PipelineTask (all processors notified)")
            except Exception as e:
                session.logger.warning(f"PTT: Could not send pipeline interruption: {e}")
        coro = send_ptt_interruption()
        try:
            asyncio.run_coroutine_threadsafe(coro, runner_loop)
        except RuntimeError as exc:
            coro.close()
            session.logger.warning("PTT: Could not schedule pipeline interruption (%s); continuing", exc)
        except Exception:
            coro.close()
            raise
    elif hasattr(session, 'stt_service') and session.stt_service and not stt_started:
        session.logger.debug("PTT: STT not started yet — skipping pipeline interruption")
    elif hasattr(session, 'stt_service') and session.stt_service:
        session.logger.warning("PTT: Runner/loop not available - STT will send InterruptionFrame on next frame")
    else:
        session.logger.debug("PTT: STT service not yet available for interruption")



def _finish_ptt_stop(session):
    session.logger.debug("PTT: Push-to-talk STOP received")
    was_ptt_active = bool(getattr(session, 'ptt_active', False))
    was_dictation_ptt = bool(getattr(session, '_ptt_for_dictation', False))
    session._ptt_release_handle = None
    session.ptt_active = False
    session._ptt_for_dictation = False
    try:
        from .speech_gate_processor import speech_gate_for

        gate = speech_gate_for(session)
        if gate is not None:
            gate.on_capture_ended()
    except Exception:
        pass
    if not was_dictation_ptt and hasattr(session, 'llm_service') and session.llm_service and hasattr(session.llm_service, 'set_ptt_active'):
        session.llm_service.set_ptt_active(
            False,
            expect_transcript=was_ptt_active and not was_dictation_ptt,
        )
    if hasattr(session, 'tts_service') and session.tts_service and hasattr(session.tts_service, 'set_ptt_active'):
        session.tts_service.set_ptt_active(False)
    if getattr(session, 's2s_service', None) and hasattr(session.s2s_service, 'set_ptt_active'):
        session.s2s_service.set_ptt_active(False)
    if hasattr(session, 'stt_service') and session.stt_service:
        session.stt_service.set_ptt_active(False)
    else:
        session.logger.debug("PTT: STT service not yet available during stop")
    try:
        input_health = session.transport.input().get_input_health()
        session.logger.info("PTT: Audio input health at stop: %s", input_health)
    except Exception as exc:
        session.logger.debug("PTT: Could not read audio input health at stop: %s", exc)
    # Keep mic warm after release so back-to-back PTT/dictation turns avoid cold CoreAudio wakeup.
    idle_delay = 5.0 if not getattr(session, 'is_dictating', False) else 5.0
    _schedule_audio_input_idle_pause(session, "push_to_talk_stop", delay=idle_delay)


def _cmd_push_to_talk_stop(session, params):
    """Release PTT after a short hold / tail drain so in-flight mic callbacks arrive.

    macOS CoreAudio delivers mic frames with ~150-250ms of pipeline latency.
    Deferring finalization by _PTT_RELEASE_TAIL_SECONDS (and at least
    _MIN_PTT_HOLD_SECONDS when no audio has arrived yet) prevents both empty
    short taps and clipped trailing words in Agent PTT and Dictation.
    """
    if getattr(session, "_live_suspend_state", None) is not None and not getattr(session, "ptt_active", False):
        return
    started_at = getattr(session, "_ptt_started_at", None)
    was_active = bool(getattr(session, "ptt_active", False))
    if was_active and not getattr(session, "is_hands_free", False):
        stt = getattr(session, "stt_service", None)
        buf = getattr(stt, "_ptt_buffer_accumulator", None)
        has_audio = isinstance(buf, (list, tuple, bytes, bytearray)) and len(buf) > 0
        warmup_remaining = (
            max(0.0, _MIN_PTT_HOLD_SECONDS - (time.monotonic() - started_at))
            if (started_at is not None and not has_audio)
            else 0.0
        )
        defer_for = max(warmup_remaining, _PTT_RELEASE_TAIL_SECONDS)
        if defer_for > 0:
            loop = _session_running_loop(session)
            if loop is not None:
                if getattr(session, "_ptt_release_handle", None) is None:
                    session.logger.info(
                        "PTT: Deferring release for %.0fms to drain trailing mic audio",
                        defer_for * 1000,
                    )

                    def _arm_release():
                        if getattr(session, "_ptt_release_handle", None) is None:
                            session._ptt_release_handle = loop.call_later(
                                defer_for,
                                _finish_ptt_stop,
                                session,
                            )

                    try:
                        running = asyncio.get_running_loop()
                    except RuntimeError:
                        running = None
                    if running is loop:
                        _arm_release()
                    else:
                        loop.call_soon_threadsafe(_arm_release)
                return
    _finish_ptt_stop(session)


def _cmd_dictation_hotkey_pressed(session, params):
    """Hold-to-dictate: put the transcript in chat as context. Do not call the LLM.

    GUI emits Qt signals; agent runs in a subprocess so we bridge via command_queue only.
    """
    session.logger.debug("Dictation hotkey: pressed")
    try:
        from distr.core.initiative.arrival import record_user_activity

        record_user_activity()
    except Exception:
        pass
    dictation_params = dict(params or {})
    dictation_params["for_dictation"] = True
    # Coalesce rapid TTS teardown so dictation capture is not starved by interrupt storms
    if hasattr(session, 'tts_service') and session.tts_service:
        if hasattr(session.tts_service, '_cancelled'):
            session.tts_service._cancelled = True
        if hasattr(session.tts_service, '_text_buffer'):
            session.tts_service._text_buffer = ""
    # Enable STT dictation flag before capture so short utterances stay in typing mode.
    _cmd_set_dictating(session, {"enabled": True})
    if hasattr(session, 'llm_service') and session.llm_service and hasattr(session.llm_service, '_start_dictation'):
        session.llm_service._start_dictation(one_shot=False, output_mode="context", worker_controls_audio=True)
    _cmd_push_to_talk_start(session, dictation_params)


def _cmd_ticket_dictation_hotkey_pressed(session, params):
    """Hold-to-dictate ticket tool: capture audio, then type a cleaned ticket."""
    session.logger.debug("Ticket dictation hotkey: pressed")
    dictation_params = dict(params or {})
    dictation_params["for_dictation"] = True
    _cmd_set_dictating(session, {"enabled": True})
    if hasattr(session, 'llm_service') and session.llm_service and hasattr(session.llm_service, '_start_dictation'):
        session.llm_service._start_dictation(one_shot=False, output_mode="ticket", worker_controls_audio=True)
    _cmd_push_to_talk_start(session, dictation_params)


def _cmd_dictation_hotkey_released(session, params):
    """End hold-to-dictate capture using the actual hotkey release state."""
    session.logger.debug("Dictation hotkey: released")
    if getattr(session, '_ptt_for_dictation', None) is False:
        return
    # Reserve the dictation result before scheduling a flush, even for empty audio.
    try:
        llm = getattr(session, 'llm_service', None)
        if llm and hasattr(llm, '_finish_dictation_after_pending_transcript'):
            llm._finish_dictation_after_pending_transcript()
        elif llm and hasattr(llm, '_stop_dictation'):
            llm._stop_dictation()
    except Exception as exc:
        session.logger.debug("Dictation hotkey release cleanup failed: %s", exc)
    _cmd_push_to_talk_stop(session, params)
    # The worker owns mic shutdown. A GUI round trip can arrive late or be deduplicated.
    session.is_dictating = False
    stt = getattr(session, 'stt_service', None)
    if stt and hasattr(stt, 'set_dictating'):
        stt.set_dictating(False)
    s2s = getattr(session, 's2s_service', None)
    if s2s and hasattr(s2s, 'set_dictating'):
        s2s.set_dictating(False)
    try:
        from .speech_gate_processor import speech_gate_for

        gate = speech_gate_for(session)
        if gate is not None:
            gate.on_capture_ended()
    except Exception:
        pass



def _cmd_cancel_chat_turn(session, params):
    """Only interrupt the pipeline while it is processing the requested turn."""
    from distr.core.chat_manager import task_owns_chat_turn
    from distr.core.chat_turns import latest_active_turn_id

    chat_id = params['chat_id']
    turn_id = params['turn_id']
    chat_manager = session.chat_manager
    llm = session.llm_service
    if not chat_manager or chat_manager.get_current_chat() != chat_id or not llm:
        return
    stream_chat_id = getattr(llm, '_active_chat_stream_id', None)
    if stream_chat_id is not None and stream_chat_id != chat_id:
        return
    generation = getattr(llm, '_generation_task', None)
    if generation is not None and not generation.done():
        if not task_owns_chat_turn(generation, chat_id, turn_id):
            return
    elif stream_chat_id != chat_id or getattr(llm, '_active_chat_stream_turn_id', None) != turn_id:
        return
    # The web route clears the pointer when it records cancellation. A new
    # pointer means a replacement turn started before this command arrived.
    active_turn = latest_active_turn_id(chat_id)
    if active_turn is None or active_turn == turn_id:
        _cmd_interrupt_tts(session, {})


def _cmd_interrupt_tts(session, params):
    session.logger.info("⏹ TTS interrupted")
    try:
        from .speech_gate_processor import speech_gate_for

        gate = speech_gate_for(session)
        if gate is not None:
            gate.on_cancel()
    except Exception:
        pass
    # A replay of the same text right after Stop must not be swallowed by the
    # direct-TTS duplicate guard.
    session._last_direct_tts_text = ''
    session._last_direct_tts_ts = 0.0
    timing = getattr(getattr(session, "stt_service", None), "_audio_timing", None)
    if timing is not None:
        timing.mark("interruption_requested")

    _loop = getattr(session.runner, '_loop', None) if session.runner else None
    if _loop is None:
        _loop = getattr(session, '_main_loop', None)

    # Set cancelled flags IMMEDIATELY (thread-safe direct attribute sets),
    # EXCEPT when the LLM is running an external-channel task (Telegram/remote):
    # desktop TTS stop / dictation hotkeys must never kill an in-flight Telegram job.
    if hasattr(session, 'llm_service') and session.llm_service:
        llm = session.llm_service
        is_external_turn = bool(getattr(llm, '_is_telegram_request', False)) or (
            getattr(llm, '_external_surface', None) in {'telegram', 'remote'}
        )
        if is_external_turn:
            session.logger.info(
                "⏹ Preserving in-flight external-channel turn during desktop TTS interrupt"
            )
        elif hasattr(llm, '_cancelled'):
            llm._cancelled = True

    if hasattr(session, 'tts_service') and session.tts_service:
        if hasattr(session.tts_service, '_cancelled'):
            session.tts_service._cancelled = True
            if hasattr(session.tts_service, '_cancelled_since'):
                import time as _time
                session.tts_service._cancelled_since = _time.monotonic()
            if hasattr(session.tts_service, '_text_buffer'):
                session.tts_service._text_buffer = ""
        # Hard-cancel queued/in-flight synthesis too, so a long direct read-aloud
        # (e.g. the About "Read about") stops instead of finishing the queue.
        if hasattr(session.tts_service, 'abort_pending_synthesis'):
            try:
                session.tts_service.abort_pending_synthesis()
            except Exception:
                pass

    # Drop any queued direct read-alouds (e.g. About "Read about" pressed many
    # times): they otherwise keep speaking after the user hit stop.
    session._direct_tts_stop_generation = getattr(session, '_direct_tts_stop_generation', 0) + 1
    direct_queue = getattr(session, '_direct_tts_queue', None)
    if direct_queue is not None:
        try:
            while not direct_queue.empty():
                direct_queue.get_nowait()
                direct_queue.task_done()
        except Exception:
            pass

    # Cancel welcome message task
    if session._welcome_task and not session._welcome_task.done():
        session._welcome_task.cancel()

    # IMMEDIATE: Kill audio in the OS/driver buffer by aborting the PyAudio
    # output stream directly from the command handler thread.  This doesn't
    # wait for the InterruptionFrame to propagate through the pipeline.
    transport_out = None
    if hasattr(session, 'transport') and session.transport:
        transport_out = getattr(session.transport, '_output', None)
        if transport_out is None and hasattr(session.transport, 'output'):
            try:
                transport_out = session.transport.output()
            except Exception:
                pass
    if transport_out is not None:
        # Only mute the live output when something is actually playing.
        # PTT always sends interrupt_tts, including for the command it just
        # captured; leaving force_silence=True while idle makes the next TTS
        # write zeros (clipboard read with no sound).
        state_name = getattr(getattr(transport_out, "_state", None), "name", "")
        if state_name in ("SYNTHESIZING", "PLAYING", "DRAINING"):
            transport_out._force_silence = True
            try:
                if _loop and _loop.is_running() and hasattr(transport_out, '_abort_output_stream_async'):
                    # Commands run on a worker thread; serialize stop with device writes.
                    asyncio.run_coroutine_threadsafe(
                        transport_out._abort_output_stream_async(), _loop
                    ).result(timeout=2.0)
                else:
                    stream = getattr(transport_out, '_out_stream', None)
                    if stream and stream.is_active():
                        abort = getattr(stream, 'abort_stream', None)
                        if callable(abort):
                            abort()
                        else:
                            stream.stop_stream()
                        stream.close()
                        transport_out._out_stream = None
            except Exception as e:
                logger.debug("Interrupt: could not abort output stream: %s", e)
        else:
            transport_out._force_silence = False

    # Emit tts_stopped IMMEDIATELY so the GUI hides the player without
    # waiting for the async InterruptionFrame to propagate.
    if hasattr(session, 'event_queue') and session.event_queue:
        try:
            session.event_queue.put(('tts_stopped', {'duration': 0.0, 'interrupted': True}), block=False)
        except Exception:
            pass
    # Reset TTS session state so it doesn't emit a duplicate tts_stopped later
    if hasattr(session, 'tts_service') and session.tts_service:
        if hasattr(session.tts_service, '_tts_session_active'):
            session.tts_service._tts_session_active = False
        if hasattr(session.tts_service, '_tts_started_emitted'):
            session.tts_service._tts_started_emitted = False
        if hasattr(session.tts_service, '_total_audio_duration'):
            session.tts_service._total_audio_duration = 0.0

    # Broadcast InterruptionFrame to all pipeline processors via PipelineTask.
    if hasattr(session, 'stt_service') and session.stt_service:
        if _loop and _loop.is_running():
            async def send_pipeline_interruption():
                try:
                    await session.stt_service.push_interruption_task_frame_and_wait()
                except Exception as e:
                    logger.warning(f"Interrupt: pipeline interruption failed: {e}")

            asyncio.run_coroutine_threadsafe(send_pipeline_interruption(), _loop)
        else:
            logger.warning("Interrupt: event loop not available")
    else:
        logger.debug("Interrupt: STT service not yet available")



def _split_text_for_direct_tts(text: str, max_chunk: int = 300) -> list[str]:
    """Split long strings at sentence/word boundaries for incremental Kokoro TTS (avoids huge buffers)."""
    import re

    t = (text or "").strip()
    if not t:
        return []
    if len(t) <= max_chunk:
        return [t]
    parts: list[str] = []
    cur = ""
    for sentence in re.split(r"(?<=[.!?])\s+", t):
        s = (sentence or "").strip()
        if not s:
            continue
        if len(cur) + len(s) + (1 if cur else 0) <= max_chunk:
            cur = f"{cur} {s}".strip() if cur else s
        else:
            if cur:
                parts.append(cur)
            while len(s) > max_chunk:
                cut = s.rfind(" ", 0, max_chunk)
                if cut <= 0:
                    cut = max_chunk
                parts.append(s[:cut].strip())
                s = s[cut:].strip()
            cur = s
    if cur:
        parts.append(cur)
    return parts if parts else [t]


async def _direct_tts_worker(session, queue):
    """Play direct-speech requests serially in arrival order."""
    while True:
        speak_request = await queue.get()
        stop_generation = getattr(session, '_direct_tts_stop_generation', 0)
        try:
            while stop_generation == getattr(session, '_direct_tts_stop_generation', 0):
                llm = getattr(session, 'llm_service', None)
                if not (
                    getattr(session, 'is_dictating', False)
                    or getattr(llm, '_is_dictating', False)
                    or getattr(llm, '_dictation_release_pending', False)
                ):
                    await speak_request()
                    break
                await asyncio.sleep(0.05)
        finally:
            queue.task_done()


def _transport_output(session):
    transport = getattr(session, 'transport', None)
    if not transport:
        return None
    out = getattr(transport, '_output', None)
    if out is None and hasattr(transport, 'output'):
        try:
            out = transport.output()
        except Exception:
            out = None
    return out


def _reset_stop_state_for_direct_tts(session, direct_tts_id: str = "") -> dict:
    """Clear stop/interrupt flags left by a previous Stop before a NEW direct utterance.

    Stop (_cmd_interrupt_tts) sets tts_service._cancelled and, while audio is
    playing, transport._force_silence directly from the command thread. Those are
    normally cleared by frames of the next response; if the InterruptionFrame or
    its follow-up frames arrive late/never, the next speak_text_directly would be
    synthesised but written as silence. Each direct utterance is a fresh, user-
    initiated response, so it starts from a clean state. Stop during this
    utterance still works because it sets the flags again afterwards.
    """
    before = {}
    tts = getattr(session, 'tts_service', None)
    if tts is not None:
        before['tts_cancelled'] = bool(getattr(tts, '_cancelled', False))
        if hasattr(tts, '_cancelled'):
            tts._cancelled = False
        if hasattr(tts, '_cancelled_since'):
            tts._cancelled_since = 0.0
        if hasattr(tts, '_text_buffer'):
            tts._text_buffer = ""
    out = _transport_output(session)
    if out is not None:
        before['transport_state'] = getattr(getattr(out, '_state', None), 'name', '')
        before['force_silence'] = bool(getattr(out, '_force_silence', False))
        before['pipeline_cut'] = bool(getattr(out, '_pipeline_cut', False))
        if hasattr(out, '_force_silence'):
            out._force_silence = False
        if hasattr(out, '_pipeline_cut'):
            out._pipeline_cut = False
    if before.get('tts_cancelled') or before.get('force_silence') or before.get('pipeline_cut'):
        session.logger.info(
            "_cmd_speak_text_directly id=%s cleared stale stop state %s", direct_tts_id, before
        )
    return before


def _cmd_speak_text_directly(session, params):
    """Speak text directly via TTS without going through LLM."""
    from .libs import TextFrame, LLMFullResponseStartFrame, LLMFullResponseEndFrame
    import time
    from distr.core.orchestrator_user_text import prepare_spoken_user_text

    if str(params.get("speech_source") or "").startswith("background:") and not params.get("_turn_gate_released"):
        session.event_queue.put(("speak_text_directly", dict(params)))
        return
    raw_text = params.get('text', '')
    from distr.core.human_engagement import voice_friendly_text
    text = voice_friendly_text(prepare_spoken_user_text(raw_text))
    has_llm = hasattr(session, 'llm_service') and session.llm_service is not None
    has_tts = hasattr(session, 'tts_service') and session.tts_service is not None
    has_loop = hasattr(session, 'runner') and session.runner is not None and hasattr(session.runner, '_loop') and session.runner._loop is not None
    session.logger.info(
        "_cmd_speak_text_directly called: text_len=%d, has_llm_service=%s, has_tts_service=%s, has_event_loop=%s",
        len(text), has_llm, has_tts, has_loop,
    )
    if text and has_tts:
        # De-duplicate repeated direct TTS within a short time window.
        # This prevents subagent->orchestrator double announcements.
        now = time.time()
        last_text = getattr(session, '_last_direct_tts_text', '')
        last_ts = float(getattr(session, '_last_direct_tts_ts', 0.0) or 0.0)
        source = params.get('speech_source', 'user_requested')
        last_source = getattr(session, '_last_direct_tts_source', 'user_requested')
        if text.strip() and text.strip() == str(last_text).strip() and source == last_source and (now - last_ts) < 4.0:
            session.logger.info("_cmd_speak_text_directly dedup: skipped duplicate direct TTS")
            return
        session._last_direct_tts_text = text
        session._last_direct_tts_source = source
        session._last_direct_tts_ts = now

        direct_tts_id = f"direct_tts_{int(now * 1000)}"
        session.logger.info(
            "_cmd_speak_text_directly start id=%s text_len=%d preview=%r",
            direct_tts_id, len(text), text[:80],
        )
        if session.runner and session.runner._loop:
            async def speak_directly():
                # Clear ONLY thread-level telegram flags so TTS speaks on desktop.
                # Do NOT touch session.llm_service._is_telegram_request — that needs
                # to stay True so the follow-up "Done" response routes to Telegram.
                import threading

                saved_flags = {}
                current_thread = threading.current_thread()
                prev_force_desktop = bool(getattr(current_thread, 'force_desktop_tts', False))
                current_thread.force_desktop_tts = True
                prev_tts_force = bool(getattr(getattr(session, 'tts_service', None), '_force_desktop_tts', False))
                if hasattr(session, 'tts_service') and session.tts_service is not None:
                    session.tts_service._force_desktop_tts = True
                    # A read-aloud must speak every sentence; without this the
                    # speech queue dropped lines once it fell behind synthesis.
                    if hasattr(session.tts_service, 'begin_read_all'):
                        session.tts_service.begin_read_all()
                for t in threading.enumerate():
                    if hasattr(t, 'telegram_request') and t.telegram_request:
                        saved_flags[t] = True
                        t.telegram_request = False
                session.logger.info(
                    "_cmd_speak_text_directly id=%s forcing desktop_tts telegram_threads_cleared=%d",
                    direct_tts_id, len(saved_flags),
                )

                try:
                    try:
                        from pipecat.processors.frame_processor import FrameDirection
                        direction = FrameDirection.DOWNSTREAM
                    except Exception:
                        direction = getattr(getattr(session, 'llm_service', None), '_pipeline_direction', None)

                    from .speech_gate_processor import speech_gate_for, _session_capture_active

                    gate = speech_gate_for(session)
                    tts = session.tts_service
                    target_proc = gate if (gate is not None and _session_capture_active(session)) else tts
                    if target_proc is tts:
                        _reset_stop_state_for_direct_tts(session, direct_tts_id)
                    await target_proc.process_frame(LLMFullResponseStartFrame(), direction)
                    chunks = _split_text_for_direct_tts(text)
                    for i, chunk in enumerate(chunks):
                        if not chunk:
                            continue
                        if target_proc is tts and getattr(tts, '_cancelled', False):
                            session.logger.info(
                                "_cmd_speak_text_directly id=%s cancelled mid-stream", direct_tts_id
                            )
                            break
                        await target_proc.process_frame(TextFrame(text=chunk), direction)
                        if target_proc is tts and i < len(chunks) - 1:
                            await asyncio.sleep(0.04)
                    await target_proc.process_frame(LLMFullResponseEndFrame(), direction)
                    session.logger.info(
                        "_cmd_speak_text_directly id=%s routed %d text chunk(s) to TTS",
                        direct_tts_id,
                        len(chunks),
                    )
                except Exception:
                    session.logger.error("_cmd_speak_text_directly failed id=%s", direct_tts_id, exc_info=True)
                finally:
                    for t, val in saved_flags.items():
                        try:
                            t.telegram_request = val
                        except Exception:
                            pass
                    current_thread.force_desktop_tts = prev_force_desktop
                    if hasattr(session, 'tts_service') and session.tts_service is not None:
                        session.tts_service._force_desktop_tts = prev_tts_force
                        if hasattr(session.tts_service, 'end_read_all'):
                            session.tts_service.end_read_all()
                    session.logger.info("_cmd_speak_text_directly done id=%s", direct_tts_id)

            async def enqueue_directly():
                queue = getattr(session, '_direct_tts_queue', None)
                if queue is None:
                    queue = asyncio.Queue(maxsize=64)
                    session._direct_tts_queue = queue
                worker = getattr(session, '_direct_tts_worker', None)
                if worker is None or worker.done():
                    worker = asyncio.create_task(_direct_tts_worker(session, queue))
                    session._direct_tts_worker = worker
                await queue.put(speak_directly)
                await queue.join()
                # Wait for actual speaker playback to finish (not just TTS synthesis/queuing)
                # before telling the GUI that the read-aloud completed.
                try:
                    transport = getattr(session, 'transport', None)
                    out = (
                        transport.output()
                        if transport is not None and hasattr(transport, 'output')
                        else None
                    )
                    wait_idle = getattr(out, 'wait_for_playback_idle', None)
                    if callable(wait_idle):
                        await wait_idle(timeout=180.0)
                except Exception:
                    session.logger.debug(
                        "read_aloud wait_for_playback_idle failed", exc_info=True
                    )
                # Tell the GUI the read finished. Direct speech does not go through
                # the player window, so no player event resets the caller's button.
                try:
                    if getattr(session, 'event_queue', None):
                        session.event_queue.put(('read_aloud_finished', {}), block=False)
                except Exception:
                    session.logger.debug(
                        "read_aloud_finished emit failed", exc_info=True
                    )

            asyncio.run_coroutine_threadsafe(enqueue_directly(), session.runner._loop)
        else:
            session.logger.warning("Cannot speak text directly: event loop not available")
    elif text:
        session.logger.warning("Cannot speak text directly: TTS service not available")


# ---------------------------------------------------------------------------
# Chat commands
# ---------------------------------------------------------------------------

def _detect_correct_voice_provider(voice_provider: str, voice_model: str) -> str:
    """Detect the correct voice provider when voice_model doesn't match voice_provider.

    Handles cases where a chat has e.g. voice_provider='kokoro' but voice_model='some ElevenLabs voice'
    (an ElevenLabs voice). Returns the corrected provider (lowercase).
    """
    from .constants import KOKORO_VOICES, KOKORO_VOICE_BY_DISPLAY_NAME
    from .constants import normalize_voice_provider as _nvp

    vp = _nvp(voice_provider)
    vm = (voice_model or '').strip()
    if not vm:
        return vp

    # Custom voices (custom_<id>) — check DB for the actual provider
    if vm.startswith('custom_'):
        try:
            from distr.core.db import get_session, CustomVoice
            db_id = int(vm.split('_', 1)[1])
            with get_session() as sess:
                cv = sess.query(CustomVoice).filter(CustomVoice.id == db_id).first()
                if cv and cv.provider:
                    return cv.provider.strip().lower()
        except Exception:
            pass
        return vp

    # Check if voice_model is a known Kokoro voice
    is_kokoro = vm in KOKORO_VOICES or vm in KOKORO_VOICE_BY_DISPLAY_NAME
    # Check both chained-TTS and Realtime OpenAI voices. Realtime voices such as
    # Marin and Cedar must never be "corrected" to ElevenLabs.
    from distr.core.openai_s2s import OPENAI_REALTIME_VOICES

    openai_voices = set(OPENAI_REALTIME_VOICES) | {'fable', 'onyx', 'nova'}
    is_openai = vm.lower() in openai_voices
    try:
        from distr.core.agent.services.tts.supertonic_descriptor import SUPERTONIC_VOICES
        is_supertonic = vm.upper() in SUPERTONIC_VOICES
    except Exception:
        is_supertonic = False

    # If the voice matches the claimed provider, no correction needed
    if 'kokoro' in vp and is_kokoro:
        return vp
    if 'openai' in vp and is_openai:
        return vp
    if 'supertonic' in vp and is_supertonic:
        return vp
    if 'elevenlabs' in vp:
        return vp  # ElevenLabs voices are dynamic (API IDs or names), trust the provider
    if 'fishaudio' in vp or vp == 'fish':
        return vp  # Fish Audio voices are library/model IDs

    # Voice doesn't match claimed provider — try to detect the correct one
    # Keep claimed Coqui when the stored id is Kokoro-shaped (legacy rows); Coqui TTS remaps invalid speakers.
    if 'coqui' in vp and is_kokoro:
        return vp

    if is_kokoro:
        return 'kokoro'
    if is_openai:
        return 'openai'
    if is_supertonic:
        return 'supertonic'

    # Not a known built-in voice — likely ElevenLabs (custom name or API voice ID)
    if not is_kokoro and not is_openai:
        # If the voice_model looks like a human name (not a Kokoro ID like af_heart),
        # it's probably an ElevenLabs voice
        if vp in ('kokoro', 'openai') and not any(c in vm for c in ('_', ':')):
            return 'elevenlabs'

    return vp


def _update_agent_identity_from_chat_voice(session, voice_provider, voice_model):
    """Update session.agent_name, session.role, and LLM system prompt from chat's voice.

    Ensures the agent identity (name + persona) shifts when loading a different chat
    (e.g. Heart -> Puck). Resolves ElevenLabs voice IDs to display names.
    """
    from . import service_factory
    from .constants import normalize_voice_provider

    vp = normalize_voice_provider(voice_provider or '')
    session._load_custom_voice_personality(vp, voice_model or '')
    new_name = service_factory.resolve_voice_to_display_name(
        vp, voice_model or '', session.settings or {}
    )
    session.agent_name = new_name
    session.role = session._load_agent_role()
    session.logger.debug(
        "Load chat: agent identity %s (custom personality=%s)",
        session.agent_name,
        bool(getattr(session, '_custom_voice_personality', '')),
    )
    service_factory.update_agent_name_on_llm(session.llm_service, session.agent_name, session.role)


def _cmd_transcribe_file(session, params):
    audio_file_path = params.get('audio_file_path')
    request_id = params.get('request_id')
    input_type = params.get('input_type', 'voice')
    source_message_id = params.get('source_message_id')

    def _send_result(success, error, transcript):
        if session.event_queue:
            session.event_queue.put(('telegram_transcription_result', {
                'request_id': request_id,
                'success': success,
                'error': error,
                'transcript': transcript,
                'input_type': input_type,
                'source_message_id': source_message_id,
            }), block=False)

    if not audio_file_path:
        session.logger.error("transcribe_file command received without audio_file_path")
        _send_result(False, 'No audio_file_path provided', None)
        return

    if not hasattr(session, 'stt_service') or not session.stt_service:
        session.logger.error("transcribe_file command received but STT service not available")
        _send_result(False, 'STT service not available', None)
        return

    if not hasattr(session.stt_service, 'transcribe_file'):
        stt_name = type(session.stt_service).__name__
        session.logger.error(f"STT service {stt_name} does not support transcribe_file method")
        _send_result(False, f'STT service {stt_name} does not support file transcription', None)
        return

    session.logger.debug(f"Transcribing file {audio_file_path} using existing STT service {type(session.stt_service).__name__}")
    try:
        transcript = session.stt_service.transcribe_file(audio_file_path)
        if transcript:
            session.logger.debug(f"File transcription successful: '{transcript[:100]}...' ({len(transcript)} chars)")
            _send_result(True, None, transcript)
        else:
            session.logger.warning("File transcription returned None")
            _send_result(False, 'Transcription returned None', None)
    except Exception as e:
        session.logger.error(f"Error transcribing file: {e}", exc_info=True)
        _send_result(False, str(e), None)


def _cmd_files_dropped(session, params):
    notification_message = params.get('notification_message', '')
    session.logger.debug(f"Received files_dropped command (message length: {len(notification_message) if notification_message else 0} chars)")

    if not notification_message:
        session.logger.warning("files_dropped command received but notification_message is empty")
        return

    if not hasattr(session, 'llm_service') or not session.llm_service:
        session.logger.warning("files_dropped command received but llm_service is not available")
        return

    if hasattr(session.llm_service, '_on_files_indexed'):
        try:
            session.llm_service._on_files_indexed(notification_message)
            session.logger.debug("Successfully forwarded files_dropped notification to LLM service")
        except Exception as e:
            session.logger.error(f"Error forwarding files_dropped notification to LLM service: {e}", exc_info=True)
    else:
        session.logger.warning(f"LLM service ({type(session.llm_service).__name__}) does not have _on_files_indexed method")


def _cmd_refresh_compacted_chat(session, params):
    """Refresh a checkpoint or externally synced Basejump Live turns without changing audio modes."""
    manager = session.chat_manager
    chat_id = params.get('chat_id')
    if not manager or not chat_id:
        return
    try:
        chat_id = int(chat_id)
    except (TypeError, ValueError):
        return
    cur_chat = manager.get_current_chat() if callable(getattr(manager, "get_current_chat", None)) else None
    llm = session.llm_service if cur_chat == chat_id else None
    generation = getattr(llm, '_generation_task', None)
    bg_chain = getattr(llm, '_background_chain', None)
    bg_active = bool(bg_chain is not None and getattr(bg_chain, 'is_active', False))
    queue = getattr(session, 'command_queue', None)
    if generation is not None and not generation.done() and queue is not None:
        # A voice turn may have started while the summarizer was running.
        # Refresh after it finishes so the checkpoint cannot cancel the reply.
        generation.get_loop().call_soon_threadsafe(
            generation.add_done_callback,
            lambda _: queue.put(('refresh_compacted_chat', params), block=False),
        )
        return
    manager.chat_histories.pop(chat_id, None)
    if llm is not None and not bg_active:
        llm.on_chat_changed(chat_id)


def _cmd_current_chat_changed(session, params):
    """Switch the agent to a different chat.

    Single entry point for all chat switches (create-chat, load-in-agent, sidebar click).
    Does ONE database read, then orchestrates LLM/TTS swap + context load in deterministic order:

      1. Read chat from DB (single query)
      2. Resolve voice provider mismatches
      3. Swap LLM service if provider/model changed
      4. Swap TTS service if voice changed
      5. Update agent identity (name + persona)
      6. Update ChatManagerCore (bookkeeping only — listeners are NOT used for orchestration)
      7. Load chat history into LLM service
    """
    from distr.core.db import get_session, Chat, Settings as SettingsModel
    from distr.core.llm_factory import normalize_provider
    from .constants import PROVIDER_TO_ENGINE, normalize_voice_provider as _nvp

    chat_id = params.get('chat_id')
    if not chat_id:
        return

    session.logger.debug("=== LOAD CHAT %s ===", chat_id)

    # ---------------------------------------------------------------
    # 1. Single DB read: get chat + settings fallbacks
    # ---------------------------------------------------------------
    chat_provider = None
    chat_model = None
    chat_voice_provider = None
    chat_voice_model = None
    try:
        with get_session() as db:
            chat = db.get(Chat, chat_id)
            if chat is None:
                return
            settings_row = db.query(SettingsModel).first()

            if chat:
                raw = (chat.provider or "").strip()
                chat_provider = normalize_provider(raw) if raw else None
                chat_model = (chat.model_name or "").strip() or None
                req_provider = (params.get("provider") or "").strip() if isinstance(params, dict) else ""
                req_model = (params.get("model_name") or "").strip() if isinstance(params, dict) else ""
                if req_provider:
                    chat_provider = normalize_provider(req_provider)
                if req_model:
                    chat_model = req_model

                chat_voice_provider = _nvp(chat.voice_provider) if chat.voice_provider else None
                chat_voice_model = (chat.voice_model or "").strip() if chat.voice_model else None

            # Fill gaps from settings (so agent matches what the UI shows)
            if settings_row:
                if not chat_provider:
                    raw = (getattr(settings_row, 'conversational_llm_provider', None)
                           or getattr(settings_row, 'agent_provider', None) or "").strip()
                    chat_provider = normalize_provider(raw) if raw else None
                if not chat_model:
                    chat_model = (getattr(settings_row, 'conversational_llm_model', None)
                                  or getattr(settings_row, 'agent_model', None) or "").strip() or None
                if not chat_voice_provider:
                    chat_voice_provider = _nvp(getattr(settings_row, 'tts_provider', None) or "kokoro")
                if not chat_voice_model:
                    from distr.core.chat import resolve_voice_model_from_global_settings

                    chat_voice_model = resolve_voice_model_from_global_settings(
                        chat_voice_provider or "", settings_row
                    )
                    if not chat_voice_model:
                        vp = chat_voice_provider or ""
                        if "kokoro" in vp:
                            chat_voice_model = (
                                getattr(settings_row, "kokoro_voice", None) or ""
                            ).strip() or "af_heart"
                        elif "openai" in vp:
                            chat_voice_model = (
                                getattr(settings_row, "openai_voice", None) or ""
                            ).strip() or "alloy"
                        elif "elevenlabs" in vp:
                            chat_voice_model = (
                                getattr(settings_row, "elevenlabs_voice", None) or ""
                            ).strip() or ""
                        else:
                            chat_voice_model = (
                                getattr(settings_row, "coqui_voice", None) or ""
                            ).strip() or "p225"
    except Exception as e:
        session.logger.warning("Load chat %s: DB read failed: %s", chat_id, e)

    # ---------------------------------------------------------------
    # 2. Apply Realtime invariants before generic voice correction
    # ---------------------------------------------------------------
    from distr.core.openai_s2s import (
        apply_s2s_voice_defaults,
        completions_model_for_chat,
        is_openai_s2s_model,
    )
    provider = chat_provider or "Ollama"
    original_voice = (chat_voice_provider, chat_voice_model)
    s2s_prov, chat_voice_provider, chat_voice_model = apply_s2s_voice_defaults(
        model_name=chat_model,
        voice_provider=chat_voice_provider,
        voice_model=chat_voice_model,
    )
    if s2s_prov:
        provider = normalize_provider(s2s_prov)

    # ---------------------------------------------------------------
    # 3. Correct non-Realtime provider mismatches
    # ---------------------------------------------------------------
    if chat_voice_provider and chat_voice_model:
        corrected = _detect_correct_voice_provider(chat_voice_provider, chat_voice_model)
        if corrected != chat_voice_provider:
            session.logger.info("Load chat %s: voice provider corrected %s -> %s (voice_model=%s)",
                                chat_id, chat_voice_provider, corrected, chat_voice_model)
            chat_voice_provider = corrected

    # Persist either a Realtime default or a genuine provider correction. This
    # prevents the next load from resolving an OpenAI Realtime voice through an
    # ElevenLabs catalogue.
    if original_voice != (chat_voice_provider, chat_voice_model):
        try:
            with get_session() as db:
                c = db.get(Chat, chat_id)
                if c:
                    c.voice_provider = chat_voice_provider
                    c.voice_model = chat_voice_model
                    db.commit()
        except Exception:
            pass

    # ---------------------------------------------------------------
    # 4. Determine what needs swapping
    # ---------------------------------------------------------------
    chat_engine = PROVIDER_TO_ENGINE.get(provider, "ollama")
    raw_model = (chat_model or "").strip() or DEFAULT_MODELS.get(chat_engine, DEFAULT_MODELS["ollama"])
    # Compare the safe Completions service model, while retaining raw_model as
    # the authoritative chat intent passed into the hot-swap.
    completions_model = (
        completions_model_for_chat(
            raw_model,
            (session.settings or {}).get("conversational_llm_model")
            or (session.settings or {}).get("agent_model"),
        )
        if is_openai_s2s_model(raw_model)
        else raw_model
    )
    llm_config = (session.config or {}).get("llm", {})
    cur_engine = llm_config.get("engine", "ollama")
    cur_model = (llm_config.get("model_name") or "").strip()
    target_s2s_active = is_openai_s2s_model(raw_model)
    s2s_changed = (
        bool(llm_config.get("s2s_active")) != target_s2s_active
        or (
            target_s2s_active
            and (llm_config.get("s2s_model") or "").strip() != raw_model
        )
    )
    need_llm_swap = (
        (cur_engine != chat_engine)
        or (cur_model != completions_model)
        or s2s_changed
    )

    session.logger.debug("Load chat %s: provider=%s model=%s completions_model=%s voice=%s/%s need_llm_swap=%s",
                         chat_id, provider, raw_model, completions_model, chat_voice_provider, chat_voice_model, need_llm_swap)
    try:
        settings = session.settings or {}
        viewed_id = settings.get("last_chat_id")
        starred_id = settings.get("agent_current_chat_id")
        request_model = (params.get("model_name") or "").strip() if isinstance(params, dict) else ""
        if (
            (viewed_id not in (None, "", chat_id) and int(viewed_id) != int(chat_id))
            or (starred_id not in (None, "", chat_id) and int(starred_id) != int(chat_id))
            or (request_model and request_model != (raw_model or ""))
        ):
            session.logger.info(
                "Chat routing mismatch: viewed_chat_id=%s starred_chat_id=%s ran_chat_id=%s "
                "request_model=%s ran_model=%s",
                viewed_id,
                starred_id,
                chat_id,
                request_model or None,
                raw_model,
            )
    except Exception:
        session.logger.debug("Chat routing mismatch log failed", exc_info=True)

    # ---------------------------------------------------------------
    # 5. Swap LLM if needed
    # ---------------------------------------------------------------
    manager = session.chat_manager
    previous_chat_id = manager.get_current_chat() if callable(getattr(manager, 'get_current_chat', None)) else None
    if previous_chat_id != chat_id and (previous_chat_id is not None or getattr(session, 'ptt_active', False)):
        _discard_chat_voice_capture(session, previous_chat_id)
    if need_llm_swap:
        session._hot_swap_llm_service(provider, raw_model, chat_id,
                                       voice_provider=chat_voice_provider,
                                       voice_model=chat_voice_model)

    # ---------------------------------------------------------------
    # 5. Swap TTS voice (always — even same provider may have different voice)
    # ---------------------------------------------------------------
    if chat_voice_provider and chat_voice_model:
        session._hot_swap_tts_service(chat_voice_provider, chat_voice_model)

    # ---------------------------------------------------------------
    # 6. Update agent identity (name + persona) from voice
    # ---------------------------------------------------------------
    if chat_voice_provider and chat_voice_model and session.llm_service:
        _update_agent_identity_from_chat_voice(session, chat_voice_provider, chat_voice_model)

    # ---------------------------------------------------------------
    # 7. Update ChatManagerCore (bookkeeping — no listeners trigger swaps)
    # ---------------------------------------------------------------
    if session.chat_manager:
        session.chat_manager.set_current_chat(chat_id, force_reload=True)

    # ---------------------------------------------------------------
    # 8. Load chat history into LLM
    # ---------------------------------------------------------------
    if session.llm_service and hasattr(session.llm_service, 'on_chat_changed'):
        session.llm_service.on_chat_changed(chat_id)

    # ---------------------------------------------------------------
    # 9. Restore speaker (TTS) state from global settings
    # ---------------------------------------------------------------
    if session.llm_service:
        settings = session.settings or {}
        # The current persisted key must win over the legacy alias. A stale
        # `voice_enabled=False` otherwise silences chat replies after loading a
        # chat, even when the web chat speaker setting is enabled.
        voice_enabled = settings.get(
            'chat_voice_enabled',
            settings.get('voice_enabled', True),
        )
        session.llm_service.set_speaker_enabled(bool(voice_enabled))

    session.logger.debug("=== LOAD CHAT %s COMPLETE ===", chat_id)

    # ---------------------------------------------------------------
    # 10. Warm the Ollama model into memory (fire-and-forget)
    # ---------------------------------------------------------------
    if chat_engine == "ollama" and completions_model:
        import threading

        def _warm_model():
            try:
                requests.post(
                    "http://localhost:11434/api/generate",
                    json={"model": completions_model, "prompt": "", "keep_alive": -1},
                    timeout=30,
                )
            except Exception:
                pass

        threading.Thread(target=_warm_model, daemon=True, name="ollama-warmup").start()

    # ---------------------------------------------------------------
    # 11. Optional initial message for create-chat flow (deterministic order)
    # ---------------------------------------------------------------
    initial_message = params.get('initial_message') if isinstance(params, dict) else None
    if initial_message:
        raw_speak = params.get('initial_speak') if isinstance(params, dict) else None
        initial_speak = coerce_speak_enabled(raw_speak, default=True)
        session.logger.info(
            "Load chat %s: process_text_input for new-chat initial_message (len=%s, speak_raw=%r speak=%s)",
            chat_id,
            len((initial_message or "")),
            raw_speak,
            initial_speak,
        )
        initial_skip_persist = bool(
            isinstance(params, dict) and params.get("skip_user_persist")
        )
        _cmd_process_text_input(
            session,
            {
                "text": initial_message,
                "speak": initial_speak,
                "skip_user_persist": initial_skip_persist,
            },
        )


# ---------------------------------------------------------------------------
# Command dispatch table
# ---------------------------------------------------------------------------

def _cmd_harness_improve(session, params):
    """Product action: improve the harness for a task (model-backed recursion).

    Runs in a background thread so the agent command worker stays responsive; emits a
    ``harness_improve_result`` event when done. ``sync`` is honoured for tests/CLI embedding.
    """
    payload = dict(params or {})
    sync = bool(payload.pop("sync", False))

    def _run():
        try:
            from distr.core.harness.action import run_harness_action

            result = run_harness_action(payload)
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "error": type(exc).__name__, "message": str(exc)[:400]}
        try:
            if session.event_queue:
                session.event_queue.put(("harness_improve_result", result), block=False)
        except Exception:
            session.logger.debug("harness_improve_result emit failed", exc_info=True)

    if sync:
        _run()
        return
    import threading

    threading.Thread(target=_run, name="harness-improve", daemon=True).start()


_COMMAND_MAP = {
    # Lifecycle
    'shutdown': _cmd_shutdown,
    'reload': _cmd_reload,
    'agent_health_probe': _cmd_agent_health_probe,
    'file_operation_confirmation_response': _cmd_file_operation_confirmation_response,
    # Model / service updates
    'update_model': _cmd_update_model,
    'hot_swap_llm': _cmd_hot_swap_llm,
    'hot_swap_tts': _cmd_hot_swap_tts,
    'update_stt_model': _cmd_update_stt_model,
    'refresh_tool_settings': _cmd_refresh_tool_settings,
    'harness_improve': _cmd_harness_improve,
    # Audio
    'update_audio_devices': _cmd_update_audio_devices,
    'set_playback_speed': _cmd_set_playback_speed,
    'set_speech_volume': _cmd_set_speech_volume,
    'set_elevenlabs_voice_settings': _cmd_set_elevenlabs_voice_settings,
    'set_vad_threshold': _cmd_set_vad_threshold,
    'set_bargein_mode': _cmd_set_bargein_mode,
    # Mode
    'set_listening': _cmd_set_listening,
    'set_hands_free': _cmd_set_hands_free,
    'set_voice_processing': _cmd_set_voice_processing,
    'resume_after_wake': _cmd_resume_after_wake,
    'suspend_for_live': _cmd_suspend_for_live,
    'resume_after_live': _cmd_resume_after_live,
    'set_dictating': _cmd_set_dictating,
    'set_speaker_enabled': _cmd_set_speaker_enabled,
    'stop_dictation': _cmd_stop_dictation,
    # Interaction
    'process_text_input': _cmd_process_text_input,
    'push_to_talk_start': _cmd_push_to_talk_start,
    'push_to_talk_stop': _cmd_push_to_talk_stop,
    'dictation_hotkey_pressed': _cmd_dictation_hotkey_pressed,
    'dictation_hotkey_released': _cmd_dictation_hotkey_released,
    'ticket_dictation_hotkey_pressed': _cmd_ticket_dictation_hotkey_pressed,
    'ticket_dictation_hotkey_released': _cmd_dictation_hotkey_released,
    'interrupt_tts': _cmd_interrupt_tts,
    'cancel_chat_turn': _cmd_cancel_chat_turn,
    'speak_text_directly': _cmd_speak_text_directly,
    # Chat
    'transcribe_file': _cmd_transcribe_file,
    'files_dropped': _cmd_files_dropped,
    'current_chat_changed': _cmd_current_chat_changed,
    'refresh_compacted_chat': _cmd_refresh_compacted_chat,
}
