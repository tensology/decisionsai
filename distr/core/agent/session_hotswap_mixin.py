"""AgentSession provider failover and live LLM/TTS hot-swapping."""
import asyncio
import os
import sys
import logging
import signal
import time
import threading
from typing import Optional, Dict, Any
from queue import Queue, Empty

# Suppress MallocStackLogging warnings on macOS
if sys.platform == 'darwin':
    if "MallocStackLogging" in os.environ:
        del os.environ["MallocStackLogging"]
    if "MallocStackLoggingDirectory" in os.environ:
        del os.environ["MallocStackLoggingDirectory"]

# Suppress specific RuntimeWarning about unawaited coroutine
import warnings
warnings.filterwarnings(
    "ignore",
    category=RuntimeWarning,
    message="coroutine 'FrameProcessor.__process_frame_task_handler' was never awaited",
)

# Local imports
from .libs import (
    Pipeline, PipelineRunner, PipelineTask,
    LocalAudioTransportParams, SileroVADAnalyzer, VADParams,
    sd,
)
from distr.core.agent.transport import HotSwappableLocalAudioTransport
from distr.core.audio.echo_canceller import ReferenceBuffer, WebRTCAECFilter, resolve_aec_reference_delay_ms
from distr.core.audio.timing import AudioTiming
from .services import WhisperSTTService
try:
    from .services import VoskSTTService
    VOSK_AVAILABLE = (VoskSTTService is not None)
except ImportError:
    VOSK_AVAILABLE = False
    VoskSTTService = None
try:
    from .services import OpenAIWhisperSTTService
    OPENAI_STT_AVAILABLE = (OpenAIWhisperSTTService is not None)
except ImportError:
    OPENAI_STT_AVAILABLE = False
    OpenAIWhisperSTTService = None
try:
    from .services import AssemblyAISTTService
    ASSEMBLYAI_STT_AVAILABLE = (AssemblyAISTTService is not None)
except ImportError:
    ASSEMBLYAI_STT_AVAILABLE = False
    AssemblyAISTTService = None

from distr.core.chat_manager import ChatManagerCore
from distr.core.signals import signal_manager
from distr.core.db import get_session, Chat, Settings
from distr.core.llm_factory import normalize_provider
from distr.core.paths import WHISPER_MODEL_SIZE

logger = logging.getLogger(__name__)

# Re-export for backward compatibility (importers of session.KOKORO_VOICES still work)
from distr.core.agent.constants import (
    DEFAULT_KOKORO_VOICE, DEFAULT_KOKORO_AGENT,
    DEFAULT_MODELS, PROVIDER_TO_ENGINE, API_KEY_NAMES,
    KOKORO_VOICES, KOKORO_VOICE_BY_DISPLAY_NAME,
    VAD_DEFAULT_THRESHOLD, VAD_CONFIDENCE_MIN, VAD_CONFIDENCE_MAX, VAD_START_SECS,
    DEFAULT_OPENAI_WHISPER_MODEL, DEFAULT_ASSEMBLYAI_MODEL,
    DEFAULT_VOSK_MODEL_DIR, COMMAND_POLL_TIMEOUT,
)


class SessionHotSwapMixin:
    def _on_provider_failover(self, *, target, text, chat_id, notice, tried, is_telegram=False) -> bool:
        """Swap the chat to the next keyed provider and replay the user's turn.

        Called from inside the failing service's generation task, so the swap
        and replay are scheduled on the agent loop instead of run inline. The
        chat row is updated only after the fallback turn succeeds so a broken
        backup provider never gets persisted onto the chat.
        """
        import asyncio
        from distr.core.agent.constants import ENGINE_TO_PROVIDER

        provider_display = ENGINE_TO_PROVIDER.get(target.provider, target.provider)
        try:
            loop = asyncio.get_event_loop()
        except Exception:
            return False

        def _swap_and_replay():
            try:
                self._hot_swap_llm_service(provider_display, target.model, chat_id)
                service = self.llm_service
                service._failover_tried = list(tried)
                service._last_turn_failed = False

                async def _run_replay():
                    try:
                        await service.process_chat_input(
                            text,
                            is_telegram=bool(is_telegram),
                            skip_user_persist=True,
                            requested_chat_id=chat_id,
                        )
                    except Exception:
                        service._last_turn_failed = True
                        self.logger.error("Provider failover: replay failed", exc_info=True)
                        return
                    if chat_id and self.llm_service is service and not getattr(service, "_last_turn_failed", False):
                        try:
                            from distr.core.db import Chat, get_session

                            with get_session() as db_sess:
                                chat = db_sess.get(Chat, int(chat_id))
                                if chat is not None:
                                    chat.provider = target.provider
                                    chat.model_name = target.model
                                    db_sess.commit()
                        except Exception:
                            self.logger.warning("Provider failover: could not persist chat model", exc_info=True)

                loop.create_task(_run_replay())
                self.logger.warning(
                    "Provider failover: chat %s now on %s/%s", chat_id, target.provider, target.model
                )
            except Exception:
                self.logger.error("Provider failover: swap/replay failed", exc_info=True)

        loop.call_soon(_swap_and_replay)
        return True

    def _hot_swap_llm_service(
        self,
        provider: str,
        model_name: str,
        chat_id: int = None,
        speak: bool = None,
        voice_provider: str = None,
        voice_model: str = None,
    ):
        """Swap the LLM service in the running pipeline without restarting.

        Follows the same pattern as the proven STT hot-swap (preserve pipeline
        direction + event loop, replace processor in _processors list).
        speak: When provided (from web request), set speaker on new LLM immediately so TTS responds.
        voice_provider/voice_model: When provided (e.g. from create-chat), set agent identity from
        these so persona matches the new chat immediately.
        """
        self.logger.debug(
            "HOT-SWAP LLM: provider=%s, model=%s, chat_id=%s, speak=%s, voice=%s/%s",
            provider, model_name, chat_id, speak, voice_provider, voice_model,
        )

        from distr.core.openai_s2s import completions_model_for_chat, is_openai_s2s_model
        previous_config = dict(self.config['llm'])
        previous_identity = self.agent_name, self.role
        if is_openai_s2s_model(model_name):
            twin = completions_model_for_chat(
                model_name,
                (self.settings or {}).get("conversational_llm_model")
                or (self.settings or {}).get("agent_model"),
            )
            self.logger.info(
                "HOT-SWAP LLM: S2S model %s → Completions twin %s",
                model_name,
                twin,
            )
            if self.config and self.config.get("llm") is not None:
                self.config["llm"]["s2s_active"] = True
                self.config["llm"]["s2s_model"] = model_name
            model_name = twin
            provider = "openai" if not (provider or "").strip() else provider
        elif self.config and self.config.get("llm") is not None:
            self.config["llm"]["s2s_active"] = False
            self.config["llm"]["s2s_model"] = None

        old_service = self.llm_service
        old_pipeline_direction = getattr(old_service, '_pipeline_direction', None) if old_service else None
        old_event_loop = getattr(old_service, '_event_loop', None) if old_service else None

        norm_provider = normalize_provider(provider)
        engine = PROVIDER_TO_ENGINE.get(norm_provider, 'ollama')

        # Reload config for new provider/model
        self.config['llm']['engine'] = engine
        self.config['llm']['model_name'] = model_name

        # Resolve API key from settings
        from distr.core.settings import load_settings_from_db
        fresh_settings = load_settings_from_db()
        self.settings = fresh_settings
        if engine in API_KEY_NAMES:
            self.config['llm']['api_key'] = (fresh_settings.get(API_KEY_NAMES[engine]) or '').strip()

        # Reload agent role so persona matches the chat's voice (use params when provided, else DB)
        vp = (voice_provider or '').strip() or None
        vm = (voice_model or '').strip() or None
        if not (vp and vm) and chat_id:
            try:
                from distr.core.db import get_session, Chat
                with get_session() as db_sess:
                    chat = db_sess.get(Chat, chat_id)
                    if chat and getattr(chat, 'voice_model', None):
                        vp = (chat.voice_provider or '').strip() or None
                        vm = (chat.voice_model or '').strip() or None
            except Exception as e:
                self.logger.warning("HOT-SWAP LLM: could not load chat voice info: %s", e)
        if vp and vm:
            from . import service_factory
            new_name = service_factory.resolve_voice_to_display_name(vp, vm, self.settings or {})
            if new_name != self.agent_name:
                self.agent_name = new_name
                self.role = self._load_agent_role()
                self.logger.info("HOT-SWAP LLM: agent name changed to %s", self.agent_name)

        # Create new service
        try:
            self._create_llm_service_only()
        except Exception as e:
            self.llm_service = old_service
            self.config['llm'].clear()
            self.config['llm'].update(previous_config)
            self.agent_name, self.role = previous_identity
            self.logger.error("HOT-SWAP LLM: failed to create new service: %s", e, exc_info=True)
            return

        if old_service and self.chat_manager:
            for event_name in ('current_chat_changed', 'chat_deleted', 'chat_cleared'):
                handler = getattr(old_service, f'on_{event_name.removeprefix("current_")}', None)
                if handler:
                    self.chat_manager.off(event_name, handler)

        # Copy preserved pipeline state
        if old_pipeline_direction is not None:
            self.llm_service._pipeline_direction = old_pipeline_direction
        if old_event_loop is not None:
            self.llm_service._event_loop = old_event_loop

        # Apply web speak override immediately (new LLM created from settings; web request takes precedence)
        if speak is not None:
            self.llm_service.set_speaker_enabled(bool(speak))
            self.logger.debug("HOT-SWAP LLM: speaker set to %s (from web request)", speak)

        # Replace in pipeline
        from . import service_factory
        if hasattr(self, 'pipeline') and self.pipeline is not None and old_service is not None:
            if not service_factory.swap_processor_in_pipeline(self.pipeline, old_service, self.llm_service):
                self.logger.warning("HOT-SWAP LLM: could not find old service in pipeline processors")

        # Mark the new processor as started so Pipecat doesn't reject frames.
        # We can't send StartFrame via process_frame because the TaskManager
        # isn't initialized yet (it's created BY StartFrame processing).
        setattr(self.llm_service, '_FrameProcessor__started', True)
        self.logger.debug("HOT-SWAP LLM: marked new service as started")

        # Sync Realtime S2S bridge enable/model with chat intent
        try:
            self._create_s2s_service(
                voice_override=vm if self.config['llm'].get('s2s_active') else None
            )
            if self.s2s_service is not None and self.transport is not None:
                self.s2s_service.set_audio_out(self.transport.output())
        except Exception as e:
            self.logger.warning("HOT-SWAP LLM: S2S bridge sync failed: %s", e)

        # Update chat_manager to reflect the provider/model we actually use.
        # NOTE: Do NOT call set_current_chat here — the caller (_cmd_current_chat_changed)
        # handles that after the swap to avoid triggering on_chat_changed on the old service.
        if chat_id and self.chat_manager:
            if provider and model_name:
                self.chat_manager.current_provider = norm_provider
                self.chat_manager.current_model = model_name

        self.logger.debug("HOT-SWAP LLM: complete (engine=%s, model=%s)", engine, model_name)

    def _do_elevenlabs_quota_fallback(self):
        """Fallback to Kokoro when ElevenLabs quota exceeded. Returns new TTS service for retry."""
        kokoro_voice = (self.settings or {}).get('kokoro_voice', '') or DEFAULT_KOKORO_VOICE
        self._hot_swap_tts_service('kokoro', kokoro_voice)
        return self.tts_service

    def _create_tts_service_only(self):
        """Create a TTS service from current self.config['tts'].

        Returns the newly created service (also sets self.tts_service).
        """
        from . import service_factory
        base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '../../..'))
        models_dir = os.path.join(base_dir, "distr", "core", "agent", "models")
        if getattr(sys, "frozen", False):
            from distr.core.paths import user_data_root
            models_dir = str(user_data_root() / "models")
        # Build a settings dict with _event_queue so the factory can pass it through
        factory_settings = dict(self.settings)
        factory_settings['_event_queue'] = self.event_queue
        factory_settings['_on_quota_exceeded'] = self._do_elevenlabs_quota_fallback
        try:
            self.tts_service = service_factory.create_tts_service(
                self.config['tts'],
                settings=factory_settings,
                stt_service=self.stt_service,
                is_hands_free=self.is_hands_free,
                models_dir=models_dir,
            )
        except Exception as exc:
            # Online voice discovery must not take down the entire native
            # agent when DNS, the provider, or a remote API is unavailable.
            # Keep the requested provider in settings/config so a later
            # hot-swap can retry it, but start the microphone/VAD pipeline
            # with the offline voice immediately.
            if (self.config.get('tts') or {}).get('engine') != 'elevenlabs':
                raise
            fallback_voice = (self.settings or {}).get('kokoro_voice', '') or DEFAULT_KOKORO_VOICE
            fallback_config = {
                'engine': 'kokoro',
                'voice_id': fallback_voice,
                'voice_name': fallback_voice,
            }
            self.logger.warning(
                "ElevenLabs TTS unavailable during startup; using Kokoro fallback "
                "for this session (configured provider will remain unchanged): %s",
                exc,
            )
            self.tts_service = service_factory.create_tts_service(
                fallback_config,
                settings=factory_settings,
                stt_service=self.stt_service,
                is_hands_free=self.is_hands_free,
                models_dir=models_dir,
            )
        return self.tts_service

    def _hot_swap_tts_service(self, voice_provider: str, voice_model: str):
        """Swap TTS service in the running pipeline without restarting."""
        from .constants import normalize_voice_provider
        from . import service_factory
        from distr.core.agent.services.tts.registry import tts_registry
        from distr.core.settings import load_settings_from_db

        self.settings = load_settings_from_db()

        vp = normalize_voice_provider(voice_provider)
        self.logger.debug("HOT-SWAP TTS: provider=%s model=%s", vp, voice_model)

        old_service = self.tts_service
        old_pipeline_direction = getattr(old_service, '_pipeline_direction', None) if old_service else None
        old_event_loop = getattr(old_service, '_event_loop', None) if old_service else None

        # Resolve agent name from the new voice
        new_agent_name = service_factory.resolve_voice_to_display_name(vp, voice_model or '', self.settings or {})
        self._load_custom_voice_personality(vp, voice_model or '')

        # Look up the provider descriptor from the registry
        try:
            descriptor = tts_registry.get(vp)
        except KeyError:
            self.logger.warning("HOT-SWAP TTS: unknown provider %s, skipping", voice_provider)
            return

        # Get hot-swap config from the descriptor
        hot_swap_cfg = descriptor.get_hot_swap_config(voice_model, self.settings or {})

        # No-op guard: if target TTS config already matches current runtime config,
        # do not recreate/swap the service.  The live service check matters for
        # voice saves that arrive while a response is streaming: persisted config
        # can be behind the already-running service, and replacing the same voice
        # mid-stream drops the TTS session that received LLMFullResponseStartFrame.
        current_engine = self.config['tts'].get('engine')
        current_voice_name = self.config['tts'].get('voice_name')
        current_voice_id = self.config['tts'].get('voice_id')
        target_engine = hot_swap_cfg.get('engine')
        target_voice_name = hot_swap_cfg.get('voice_name')
        target_voice_id = hot_swap_cfg.get('voice_id')
        target_model_id = hot_swap_cfg.get('model_id')
        current_model_id = self.config['tts'].get('model_id')
        config_already_matches = (
            current_engine == target_engine
            and current_voice_name == target_voice_name
            and current_voice_id == target_voice_id
            and current_model_id == target_model_id
        )
        live_service_already_matches = self._tts_service_matches_target(
            old_service,
            target_engine=target_engine,
            target_voice_name=target_voice_name,
            target_voice_id=target_voice_id,
            target_model_id=target_model_id,
        )
        self._unmute_output_after_tts_swap()
        if old_service is not None and (config_already_matches or live_service_already_matches):
            if live_service_already_matches and not config_already_matches:
                self.config['tts']['engine'] = target_engine
                if target_voice_name is not None:
                    self.config['tts']['voice_name'] = target_voice_name
                if target_voice_id is not None:
                    self.config['tts']['voice_id'] = target_voice_id
                if target_model_id is not None:
                    self.config['tts']['model_id'] = target_model_id
                if 'api_key' in hot_swap_cfg:
                    self.config['tts']['api_key'] = hot_swap_cfg['api_key']
                if 'device' in hot_swap_cfg:
                    self.config['tts']['device'] = hot_swap_cfg['device']
            if self.chat_manager:
                self.chat_manager.current_voice_provider = vp
                self.chat_manager.current_voice_model = voice_model or ''
            self._apply_agent_name(new_agent_name)
            self.logger.debug(
                "HOT-SWAP TTS: no-op (already at target config/service: engine=%s voice_name=%s voice_id=%s)",
                target_engine,
                target_voice_name,
                target_voice_id,
            )
            return

        # Update self.config['tts'] with the hot-swap config
        self.config['tts']['engine'] = hot_swap_cfg['engine']
        if 'voice_name' in hot_swap_cfg:
            self.config['tts']['voice_name'] = hot_swap_cfg['voice_name']
        if 'voice_id' in hot_swap_cfg:
            self.config['tts']['voice_id'] = hot_swap_cfg['voice_id']
        if 'model_id' in hot_swap_cfg:
            self.config['tts']['model_id'] = hot_swap_cfg['model_id']
        if 'api_key' in hot_swap_cfg:
            self.config['tts']['api_key'] = hot_swap_cfg['api_key']
        if 'device' in hot_swap_cfg:
            self.config['tts']['device'] = hot_swap_cfg['device']

        # Unload Kanade voice cloner if switching away from a custom Kokoro voice
        if hot_swap_cfg.get('unload_kanade'):
            try:
                from distr.core.audio.voice_cloner import unload_model
                unload_model()
            except Exception:
                pass

        # --- In-place swap path ---
        if hot_swap_cfg.get('in_place') and old_service is not None:
            if vp == 'kokoro':
                from .services import KokoroTTSService
                resolved = hot_swap_cfg['voice_name']
                self._load_custom_voice_personality('kokoro', resolved)

                if resolved.startswith('custom_'):
                    _ref_path, _base_voice = self._resolve_kokoro_custom_voice(resolved)
                    new_agent_name = service_factory.resolve_voice_to_display_name('kokoro', resolved, self.settings or {})
                    if isinstance(old_service, KokoroTTSService):
                        old_service.set_voice(_base_voice)
                        old_service.set_reference_voice(_ref_path)
                        self._apply_agent_name(new_agent_name)
                        self.logger.debug("HOT-SWAP TTS: complete (voice cloning, ref=%s)", _ref_path)
                        if self.chat_manager:
                            self.chat_manager.current_voice_provider = vp
                            self.chat_manager.current_voice_model = voice_model or ''
                        return
                else:
                    from .constants import KOKORO_VOICES
                    new_agent_name = KOKORO_VOICES.get(resolved, DEFAULT_KOKORO_AGENT)
                    if isinstance(old_service, KokoroTTSService):
                        old_service.set_voice(resolved)
                        old_service.set_reference_voice(None)
                        self._apply_agent_name(new_agent_name)
                        self.logger.debug("HOT-SWAP TTS: complete (in-place voice=%s)", resolved)
                        if self.chat_manager:
                            self.chat_manager.current_voice_provider = vp
                            self.chat_manager.current_voice_model = voice_model or ''
                        return

        # --- Full service replacement (non-in-place path) ---
        self._apply_agent_name(new_agent_name)

        if old_service is not None and hasattr(old_service, "abort_pending_synthesis"):
            try:
                old_service.abort_pending_synthesis()
            except Exception:
                self.logger.debug("HOT-SWAP TTS: abort_pending_synthesis failed", exc_info=True)

        try:
            self._create_tts_service_only()
        except Exception as e:
            self.logger.error("HOT-SWAP TTS: failed: %s", e, exc_info=True)
            return

        if old_pipeline_direction is not None:
            self.tts_service._pipeline_direction = old_pipeline_direction
        if old_event_loop is not None:
            self.tts_service._event_loop = old_event_loop

        if hasattr(self, 'pipeline') and self.pipeline is not None and old_service is not None:
            if not service_factory.swap_processor_in_pipeline(self.pipeline, old_service, self.tts_service):
                self.logger.warning("HOT-SWAP TTS: could not find old service in pipeline")

        setattr(self.tts_service, '_FrameProcessor__started', True)

        if hasattr(self.tts_service, 'set_hands_free'):
            self.tts_service.set_hands_free(self.is_hands_free)
        if hasattr(self.tts_service, 'set_ptt_active'):
            self.tts_service.set_ptt_active(bool(getattr(self, 'ptt_active', False)))

        if hasattr(self, 'llm_service') and self.llm_service:
            self.llm_service.set_tts_service(self.tts_service)
            if hasattr(self.llm_service, 'set_agent_name'):
                self.llm_service.set_agent_name(self.agent_name)

        if self.chat_manager:
            self.chat_manager.current_voice_provider = vp
            self.chat_manager.current_voice_model = voice_model or ''

        if hasattr(self.stt_service, 'set_dictating') and getattr(self, 'is_dictating', False):
            self.stt_service.set_dictating(True)

        try:
            from .command_handler import _sync_audio_input_power
            _sync_audio_input_power(self, "hot_swap_tts")
        except Exception as exc:
            self.logger.debug("HOT-SWAP TTS: audio input power sync failed: %s", exc)

        self.logger.debug("HOT-SWAP TTS: complete (engine=%s, voice=%s)", self.config['tts']['engine'], voice_model)
        self._unmute_output_after_tts_swap()
        self.role = self._load_agent_role()
        service_factory.update_agent_name_on_llm(self.llm_service, self.agent_name, self.role)

        # Keep Realtime S2S voice in sync when S2S intent is active
        llm_cfg = (self.config or {}).get("llm") or {}
        if llm_cfg.get("s2s_active") and getattr(self, "s2s_service", None):
            from distr.core.openai_s2s import coerce_realtime_voice
            self.s2s_service.set_s2s_enabled(
                True,
                voice=coerce_realtime_voice(voice_model),
            )

    def _unmute_output_after_tts_swap(self):
        """Clear leftover PTT mute so the first utterance on the new TTS can play."""
        transport = getattr(self, "transport", None)
        if transport is None:
            return
        transport_out = getattr(transport, "_output", None)
        if transport_out is None and hasattr(transport, "output"):
            try:
                transport_out = transport.output()
            except Exception:
                return
        if transport_out is None:
            return
        transport_out._force_silence = False
        transport_out._pipeline_cut = False

    def _tts_service_matches_target(
        self,
        service,
        *,
        target_engine,
        target_voice_name,
        target_voice_id,
        target_model_id=None,
    ) -> bool:
        if service is None or not target_engine:
            return False

        service_module = service.__class__.__module__.lower()
        service_class = service.__class__.__name__.lower()
        engine = str(target_engine or "").lower()
        if engine not in service_module and engine not in service_class:
            return False

        if target_model_id is not None:
            live_model_id = getattr(service, "model_id", None)
            if str(live_model_id or "").strip() != str(target_model_id).strip():
                return False

        live_voice_values = {
            str(value).strip()
            for value in (
                getattr(service, "voice_id", None),
                getattr(service, "voice_name", None),
                getattr(service, "voice", None),
            )
            if value is not None and str(value).strip()
        }
        target_voice_values = {
            str(value).strip()
            for value in (target_voice_id, target_voice_name)
            if value is not None and str(value).strip()
        }
        if not target_voice_values:
            return True
        return bool(live_voice_values & target_voice_values)

    def _apply_agent_name(self, new_name: str):
        """Update agent name, role (incl. custom voice personality), and LLM system prompt."""
        from . import service_factory
        if new_name and new_name != self.agent_name:
            self.logger.info("Agent name changed to %s", new_name)
            self.agent_name = new_name
        elif new_name:
            self.agent_name = new_name
        self.role = self._load_agent_role()
        service_factory.update_agent_name_on_llm(self.llm_service, self.agent_name, self.role)

    def _resolve_kokoro_custom_voice(self, voice_id: str):
        """Resolve a Kokoro custom voice (custom_N) to (ref_audio_path, base_voice).
        
        Returns (None, 'af_heart') on failure.
        """
        ref_path = None
        base_voice = 'af_heart'
        try:
            from distr.core.db import get_session as _gs, CustomVoice as _CV
            db_id = int(voice_id.split('_', 1)[1])
            with _gs() as sess:
                cv = sess.query(_CV).filter(
                    _CV.id == db_id, _CV.provider == 'kokoro', _CV.status == 'ready'
                ).first()
                if cv and cv.audio_dir:
                    for fn in os.listdir(cv.audio_dir):
                        if fn.lower().endswith(('.wav', '.mp3', '.m4a', '.ogg', '.flac', '.webm')):
                            ref_path = os.path.join(cv.audio_dir, fn)
                            break
                gender = getattr(cv, 'gender', 'female') if cv else 'female'
                base_voice = 'am_puck' if gender == 'male' else 'af_heart'
        except Exception as e:
            self.logger.warning("Could not resolve Kokoro custom voice: %s", e)
        return ref_path, base_voice

    def _resolve_aec_engine(self) -> str:
        """Pick the AEC engine: 'livekit' (APM) or 'pywebrtc' (ring buffer).

        Env var DECISIONS_AEC_ENGINE wins, then the 'aec_engine' setting.
        """
        import os

        value = os.environ.get("DECISIONS_AEC_ENGINE")
        if not value:
            try:
                value = self.settings.get("aec_engine")
            except Exception:
                value = None
        return str(value or "livekit").strip().lower()

    def _resolve_audio_backend(self) -> str:
        """Pick the cross-platform full-duplex audio I/O backend.

        Resolution order:
          1. ``DECISIONS_AUDIO_BACKEND`` env var (explicit override)
          2. ``audio_backend`` DB setting (legacy ``mediadevices`` maps to ``auto``
             because ``rtc.MediaDevices`` hits native SIGABRT on dictation)
          3. ``auto``: macOS uses the Core Audio helper, which swaps between
             standard audio and Apple voice processing as AEC changes. Other
             platforms use sounddevice with WebRTC APM, then PortAudio.
        """
        import os
        import sys

        env_val = (os.environ.get("DECISIONS_AUDIO_BACKEND") or "").strip().lower()
        if env_val:
            raw = env_val
        else:
            try:
                raw = str(self.settings.get("audio_backend") or "auto").strip().lower()
            except Exception:
                raw = "auto"
            # Legacy unstable setting upgrades cleanly to cross-platform 'auto'.
            if raw in ("", "mediadevices"):
                raw = "auto"

        if raw == "auto":
            return "vpio" if sys.platform == "darwin" else "sdapm"
        return raw

