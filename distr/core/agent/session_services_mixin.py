"""AgentSession service creation (STT, LLM, TTS, S2S) and signal bridging."""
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


class SessionServicesMixin:
    def _create_stt_service(self):
        """Create STT service based on configuration"""
        base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '../../..'))
        models_dir = os.path.join(base_dir, "distr", "core", "agent", "models")
        if getattr(sys, "frozen", False):
            from distr.core.paths import user_data_root
            models_dir = str(user_data_root() / "models")

        # Clean up old STT service before creating new one
        # CRITICAL: Preserve hands-free and PTT state before cleanup
        old_hands_free = None
        old_ptt_active = None
        if hasattr(self, 'stt_service') and self.stt_service is not None:
            old_service_type = type(self.stt_service).__name__
            self.logger.debug(f"Cleaning up old STT service: {old_service_type}")
            
            # Preserve state from old service
            if hasattr(self.stt_service, '_is_hands_free'):
                old_hands_free = self.stt_service._is_hands_free
            elif hasattr(self.stt_service, 'is_hands_free'):
                old_hands_free = self.stt_service.is_hands_free
            else:
                # Fall back to session state
                old_hands_free = self.is_hands_free
            
            if hasattr(self.stt_service, '_ptt_active'):
                old_ptt_active = self.stt_service._ptt_active
            elif hasattr(self.stt_service, 'ptt_active'):
                old_ptt_active = self.stt_service.ptt_active
            else:
                # Fall back to session state
                old_ptt_active = getattr(self, 'ptt_active', False)
            
            self.logger.debug(f"  Preserved state: hands_free={old_hands_free}, ptt_active={old_ptt_active}")
            
            try:
                # Try to clean up any resources
                # Use explicit cleanup method if available (e.g., WhisperSTTService)
                if hasattr(self.stt_service, 'cleanup'):
                    try:
                        self.logger.debug("Calling STT service cleanup method")
                        self.stt_service.cleanup()
                    except Exception as cleanup_error:
                        # Log but don't crash on cleanup errors (e.g., Metal backend issues)
                        self.logger.warning(f"Error during STT service cleanup: {cleanup_error}")

                # Fallback: manual cleanup for services without cleanup method
                if hasattr(self.stt_service, 'model'):
                    # Vosk/Whisper models might need cleanup
                    self.stt_service.model = None
                if hasattr(self.stt_service, 'recognizer'):
                    # Vosk recognizer cleanup
                    self.stt_service.recognizer = None
                # Clear audio buffers
                if hasattr(self.stt_service, '_audio_buffer'):
                    self.stt_service._audio_buffer = []
                if hasattr(self.stt_service, '_ptt_buffer_accumulator'):
                    self.stt_service._ptt_buffer_accumulator = []
            except Exception as e:
                self.logger.debug(f"Error cleaning up old STT service: {e}")
            self.stt_service = None
        
        # Create STT service
        stt_config = self.config['stt']
        use_cached_models = stt_config['engine'] in ("whisper", "vosk") and (
            getattr(sys, "frozen", False)
            or os.path.isfile(os.path.join(base_dir, "installer", ".requirements_installed_profile"))
        )
        if use_cached_models:
            from distr.core.packaged_stt import cached_model_path

        if stt_config['engine'] == 'whisper':
            # Check if pywhispercpp is available (may fail to compile on Windows)
            from distr.core.agent.libs import WHISPER_AVAILABLE
            if not WHISPER_AVAILABLE:
                self.logger.warning("⚠️  Whisper.cpp (pywhispercpp) not available — falling back to Vosk STT")
                stt_config = dict(stt_config)
                stt_config['engine'] = 'vosk'
            else:
                whisper_model = stt_config['model_path']
                if use_cached_models:
                    whisper_model = cached_model_path("whisper") or whisper_model
                self.logger.info(f"🔧 Creating Whisper.cpp STT service with model: {whisper_model} (managed by pywhispercpp)")
                self.stt_service = WhisperSTTService(
                    model_path=whisper_model,
                    event_queue=self.event_queue,
                    is_hands_free=self.is_hands_free
                )
                self.stt_service.warm_up_async()
                self.logger.info(f"✅ Whisper.cpp STT service created successfully (type: {type(self.stt_service).__name__})")
        if stt_config['engine'] == 'vosk':
            if not VOSK_AVAILABLE or VoskSTTService is None:
                raise ImportError("VoskSTTService is not available. Please ensure vosk is installed and model is downloaded.")
            vosk_model_path = os.path.join(models_dir, DEFAULT_VOSK_MODEL_DIR)
            if use_cached_models:
                vosk_model_path = cached_model_path("vosk") or vosk_model_path
            if not os.path.exists(vosk_model_path):
                raise FileNotFoundError(f"Vosk model not found at {vosk_model_path}. Please download it using Settings > AI > Transcription Model.")
            self.stt_service = VoskSTTService(
                model_path=vosk_model_path,
                event_queue=self.event_queue,
                is_hands_free=self.is_hands_free
            )
            self.logger.debug(f"✅ Vosk STT service created successfully")
        from distr.core.agent import session as _session_mod
        if stt_config['engine'] == 'openai_whisper':
            _openai_avail = getattr(_session_mod, "OPENAI_STT_AVAILABLE", OPENAI_STT_AVAILABLE)
            _openai_cls = getattr(_session_mod, "OpenAIWhisperSTTService", OpenAIWhisperSTTService)
            if not _openai_avail or _openai_cls is None:
                raise ImportError("OpenAIWhisperSTTService is not available. Please ensure openai library is installed.")
            api_key = self.settings.get('openai_key', '')
            if not api_key:
                raise ValueError("OpenAI API key is required but not found in settings for STT")
            model = stt_config.get('model', DEFAULT_OPENAI_WHISPER_MODEL)
            self.logger.debug(f"Creating OpenAI Whisper STT service with model: {model}")
            noise = (self.settings.get("openai_stt_noise_reduction") or "").strip() or None
            if noise not in ("near_field", "far_field"):
                noise = None
            self.stt_service = _openai_cls(
                api_key=api_key,
                model=model,
                event_queue=self.event_queue,
                is_hands_free=self.is_hands_free,
                prompt=(self.settings.get("openai_stt_prompt") or "").strip() or None,
                noise_reduction=noise,
            )
            self.logger.debug(f"✅ OpenAI Whisper STT service created successfully")
        if stt_config['engine'] == 'assemblyai':
            _aai_avail = getattr(_session_mod, "ASSEMBLYAI_STT_AVAILABLE", ASSEMBLYAI_STT_AVAILABLE)
            _aai_cls = getattr(_session_mod, "AssemblyAISTTService", AssemblyAISTTService)
            if not _aai_avail or _aai_cls is None:
                raise ImportError("AssemblyAISTTService is not available. Please ensure assemblyai library is installed. Install with: pip install assemblyai")
            api_key = self.settings.get('assemblyai_key', '')
            if not api_key:
                raise ValueError("AssemblyAI API key is required but not found in settings for STT")
            model_name = stt_config.get('model', DEFAULT_ASSEMBLYAI_MODEL)
            self.logger.info(f"🔧 Creating AssemblyAI STT service with model: {model_name}")
            self.stt_service = _aai_cls(
                api_key=api_key,
                model=model_name,
                event_queue=self.event_queue,
                is_hands_free=self.is_hands_free
            )
            self.logger.info(f"✅ AssemblyAI STT service created successfully (type: {type(self.stt_service).__name__})")
        if stt_config['engine'] == 'onnx_local':
            from .services import OnnxLocalSTTService
            if OnnxLocalSTTService is None:
                raise ImportError("OnnxLocalSTTService is unavailable. Install onnx-asr==0.13.0.")
            onnx_spec = stt_config.get('model') or 'parakeet:v3'
            self.logger.info(f"🔧 Creating Local ONNX STT service with model: {onnx_spec}")
            self.stt_service = OnnxLocalSTTService(
                model_spec=onnx_spec,
                event_queue=self.event_queue,
                is_hands_free=self.is_hands_free,
            )
            self.stt_service.warm_up_async()
            self.logger.info(f"✅ Local ONNX STT service created ({onnx_spec})")
        if stt_config['engine'] not in (
            'whisper',
            'vosk',
            'onnx_local',
            'openai_whisper',
            'assemblyai',
        ):
            raise ValueError(f"Unsupported STT engine: {stt_config['engine']}")
        
        # CRITICAL: Restore hands-free and PTT state after creating new STT service
        # This ensures all three interaction modes work correctly after swapping:
        #
        # 1. VAD (Voice Activity Detection):
        #    - Always enabled in the transport
        #    - Sends UserStartedSpeakingFrame/UserStoppedSpeakingFrame to STT
        #    - STT filters these based on hands_free mode:
        #      * Hands-free: VAD frames processed → can interrupt TTS/LLM
        #      * PTT: VAD frames silently ignored → no interruptions
        #
        # 2. Push-to-Talk (PTT) Mode:
        #    - set_ptt_active(True) when button pressed
        #    - STT cancels ongoing transcription, sends InterruptionFrame
        #    - Audio is KILLED (not ducked) via InterruptionFrame
        #    - VAD frames are ignored while PTT is active
        #
        # 3. Continuous Talk (Hands-free) Mode:
        #    - set_hands_free(True)
        #    - VAD frames are processed and can interrupt
        #    - Audio is ducked (volume reduced) when user speaks
        #    - Interruptions happen automatically via VAD
        if old_hands_free is not None or old_ptt_active is not None:
            # Use preserved state if available, otherwise use session state
            hands_free_state = old_hands_free if old_hands_free is not None else self.is_hands_free
            ptt_state = old_ptt_active if old_ptt_active is not None else getattr(self, 'ptt_active', False)
            
            self.logger.debug(f"🔄 Restoring STT state after swap: hands_free={hands_free_state}, ptt_active={ptt_state}")
            
            # Restore hands-free state (affects VAD interruption filtering)
            if hasattr(self.stt_service, 'set_hands_free'):
                self.stt_service.set_hands_free(hands_free_state)
                self.logger.debug(f"  ✅ Hands-free state restored: {hands_free_state} (VAD interruptions: {'enabled' if hands_free_state else 'filtered'})")
            else:
                self.logger.warning("  ⚠️  New STT service doesn't support set_hands_free() - VAD behavior may be incorrect")
            
            # Restore PTT state if it was active (affects interruption handling)
            if ptt_state:
                if hasattr(self.stt_service, 'set_ptt_active'):
                    self.stt_service.set_ptt_active(ptt_state, queue_interruption=True)
                    self.logger.debug(f"  ✅ PTT state restored: {ptt_state} (interruptions via InterruptionFrame)")
                else:
                    self.logger.warning("  ⚠️  New STT service doesn't support set_ptt_active() - PTT may not work correctly")
        else:
            # No old service existed, just ensure current session state is set
            if hasattr(self.stt_service, 'set_hands_free'):
                self.stt_service.set_hands_free(self.is_hands_free)
            if getattr(self, 'ptt_active', False):
                if hasattr(self.stt_service, 'set_ptt_active'):
                    self.stt_service.set_ptt_active(self.ptt_active)
        if getattr(self, 'is_dictating', False):
            if hasattr(self.stt_service, 'set_dictating'):
                self.stt_service.set_dictating(self.is_dictating)
        if hasattr(self.stt_service, 'set_vad_threshold'):
            try:
                self.stt_service.set_vad_threshold(
                    self.settings.get('vad_threshold', VAD_DEFAULT_THRESHOLD)
                )
            except Exception as e:
                self.logger.warning("Failed to initialize STT VAD threshold mapping: %s", e)
        if hasattr(self.stt_service, 'set_bargein_mode'):
            try:
                self.stt_service.set_bargein_mode(
                    self.settings.get('bargein_mode', 'smart')
                )
            except Exception as e:
                self.logger.warning("Failed to initialize STT barge-in mode: %s", e)

        self.logger.info(
            "✅ STT service swap complete - VAD enabled, hands_free=%s, ptt_active=%s, dictating=%s",
            self.is_hands_free,
            getattr(self, 'ptt_active', False),
            getattr(self, 'is_dictating', False),
        )
        
        self._emit_stt_ready("stt_service_created")

    def _emit_stt_ready(self, reason: str):
        """Notify the GUI that STT/PTT capture is safe to use."""
        if not self.event_queue:
            return
        try:
            self.event_queue.put(('stt_ready', {'reason': reason}), block=False)
            self.logger.info("Emitted stt_ready (%s)", reason)
        except Exception as e:
            self.logger.warning("Failed to emit stt_ready (%s): %s", reason, e)

    def _create_services(self):
        """Create STT, LLM, and TTS services based on configuration"""
        # Log system resources once at startup
        try:
            from distr.core.system_resources import log_system_resources
            log_system_resources()
        except Exception:
            pass

        base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '../../..'))
        models_dir = os.path.join(base_dir, "distr", "core", "agent", "models")
        if getattr(sys, "frozen", False):
            from distr.core.paths import user_data_root
            models_dir = str(user_data_root() / "models")

        # Create ChatManager for agent process
        # This ensures we have a database connection and can manage chats
        if not self.chat_manager:
            self.chat_manager = ChatManagerCore()
            self.logger.debug("ChatManagerCore instantiated in AgentSession (no Qt needed)")
            # Set initial current chat from settings so PTT and first input use same chat as web (congruent agent).
            if getattr(self, '_initial_chat_id', None):
                self.chat_manager.set_current_chat(self._initial_chat_id)
                self.logger.debug("ChatManager: set initial current chat to %s (from agent_current_chat_id/last_chat_id)", self._initial_chat_id)
            self._setup_signal_bridging()

        # Determine agent name from TTS config BEFORE creating LLM service
        from concurrent.futures import ThreadPoolExecutor
        from . import service_factory
        tts_config = self.config['tts']
        self.agent_name = service_factory.resolve_agent_name_from_tts_config(tts_config, self.settings)
        self.logger.debug("Agent name set to '%s' (engine=%s)", self.agent_name, tts_config.get('engine'))

        def _warm_tools():
            try:
                from distr.core.agent.tools.loader import warm_tool_cache
                warm_tool_cache(
                    chat_manager=self.chat_manager,
                    llm_service=None,  # LLM service not created yet
                    tts_service=getattr(self, 'tts_service', None),
                    llm_model=self.config['llm'].get('model_name'),
                    event_queue=self.event_queue,
                    command_queue=self.command_queue,
                    confirmation_results_dict=self.confirmation_results_dict,
                )
            except Exception as e:
                self.logger.warning("warm_tool_cache failed (tools will load on demand): %s", e)

        def _init_mcp():
            try:
                from distr.core.mcp.runtime import init_mcp_stack
                init_mcp_stack()
            except Exception as e:
                self.logger.warning("init_mcp_stack failed (MCP tools unavailable): %s", e)

        # Wave 1: overlap independent heavy initialization (STT model load, tool cache warm, MCP stack).
        with ThreadPoolExecutor(max_workers=3, thread_name_prefix="agent-boot") as pool:
            stt_future = pool.submit(self._create_stt_service)
            tools_future = pool.submit(_warm_tools)
            mcp_future = pool.submit(_init_mcp)
            stt_future.result()
            tools_future.result()
            mcp_future.result()

            # Wave 2: overlap TTS model load (depends on stt_service) and LLM service creation.
            llm_future = pool.submit(self._create_llm_service_only)
            tts_future = pool.submit(self._create_tts_service_only)
            llm_future.result()
            tts_future.result()
        self.logger.debug(f"LLM service created: {self.config['llm']['engine']} / {self.config['llm'].get('model_name')}")

        # For ElevenLabs, update agent name with the resolved voice name
        tts_config = self.config['tts']
        if tts_config['engine'] == 'elevenlabs' and hasattr(self.tts_service, '_resolved_voice_name'):
            self._apply_agent_name(self.tts_service._resolved_voice_name)

        # Ensure any locally named voice, including a Fish provider id, supplies its persona.
        _voice_key = tts_config.get('voice_id') or tts_config.get('voice_name') or ''
        if _voice_key:
            from . import service_factory
            self._load_custom_voice_personality(tts_config.get('engine') or 'kokoro', _voice_key)
            self.role = self._load_agent_role()
            service_factory.update_agent_name_on_llm(self.llm_service, self.agent_name, self.role)

        # Pass TTS service to LLM service so tools can use it
        if hasattr(self, 'llm_service') and self.llm_service:
            self.llm_service.set_tts_service(self.tts_service)

        self._create_s2s_service()

    def _create_s2s_service(self, voice_override: str | None = None):
        """Create/update the Realtime S2S bridge (always in pipeline; enabled when S2S intent)."""
        from distr.core.agent.services.s2s.openai_realtime import OpenAIRealtimeS2SBridge
        from distr.core.openai_s2s import coerce_realtime_voice

        llm_cfg = (self.config or {}).get("llm") or {}
        s2s_active = bool(llm_cfg.get("s2s_active"))
        s2s_model = llm_cfg.get("s2s_model") or "gpt-realtime-2.1"
        api_key = (self.settings or {}).get("openai_key", "") or ""
        tts_cfg = (self.config or {}).get("tts") or {}
        stt_cfg = (self.config or {}).get("stt") or {}
        voice = coerce_realtime_voice(
            voice_override
            or tts_cfg.get("voice_name")
            or tts_cfg.get("voice_id")
            or ""
        )
        instructions = ""
        try:
            instructions = (self._load_agent_role() or "").strip()
        except Exception:
            instructions = ""

        if self.s2s_service is None:
            self.s2s_service = OpenAIRealtimeS2SBridge(
                api_key=api_key,
                model=s2s_model,
                voice=voice,
                instructions=instructions,
                transcription_model=stt_cfg.get("model") or "gpt-4o-mini-transcribe",
                enabled=s2s_active,
                event_queue=self.event_queue,
                chat_manager=self.chat_manager,
                llm_service=getattr(self, "llm_service", None),
            )
        else:
            self.s2s_service.chat_manager = self.chat_manager
            self.s2s_service.llm_service = getattr(self, "llm_service", None)
            self.s2s_service.set_s2s_enabled(
                s2s_active,
                model=s2s_model,
                voice=voice,
                api_key=api_key,
                instructions=instructions,
            )
        if hasattr(self.s2s_service, "set_hands_free"):
            self.s2s_service.set_hands_free(self.is_hands_free)
        if hasattr(self.s2s_service, "set_dictating"):
            self.s2s_service.set_dictating(self.is_dictating)
        if hasattr(self.s2s_service, "set_ptt_active"):
            self.s2s_service.set_ptt_active(self.ptt_active)
        self.logger.info(
            "S2S bridge: enabled=%s model=%s voice=%s",
            s2s_active,
            s2s_model,
            voice,
        )

    def _setup_signal_bridging(self):
        """Bridge signals from ChatManager and SignalManager to event_queue"""
        if not self.event_queue:
            return
            
        self.logger.debug("Setting up signal bridging to event_queue")
        
        # Bridge ChatManagerCore events (pure Python callbacks) to event_queue
        if self.chat_manager:
            self.chat_manager.on('chat_created',
                lambda chat_id: self.event_queue.put(('chat_created', {'chat_id': chat_id}))
            )
            self.chat_manager.on('chat_updated',
                lambda chat_id: self.event_queue.put(('chat_updated', {'chat_id': chat_id}))
            )
            self.chat_manager.on('chat_deleted',
                lambda chat_id: self.event_queue.put(('chat_deleted', {'chat_id': chat_id}))
            )
            self.chat_manager.on('current_chat_changed',
                lambda chat_id: self.event_queue.put(('current_chat_changed', {'chat_id': chat_id}))
            )
            
        # Bridge SignalManager signals (emitted by OllamaLLMService)
        # Note: signals must be connected to a slot, lambda works fine
        # Guard against the signal_manager being GC'd in spawned child processes
        # (no QApplication exists there, so QObject instances get deleted immediately)
        try:
            signal_manager.chat_stream_started.connect(
                lambda chat_id: self.event_queue.put(('chat_stream_started', {'chat_id': chat_id}))
            )
            signal_manager.chat_stream_token.connect(
                lambda token: self.event_queue.put(('chat_stream_token', {'token': token}))
            )
            signal_manager.chat_stream_finished.connect(
                lambda chat_id: self.event_queue.put(('chat_stream_finished', {'chat_id': chat_id}))
            )
            signal_manager.chat_stream_error.connect(
                lambda error: self.event_queue.put((
                    'chat_stream_error',
                    {
                        'error': error,
                        'chat_id': (self.chat_manager.get_current_chat() if self.chat_manager else None),
                    }
                ))
            )
            signal_manager.typing_indicator_changed.connect(
                lambda show: self.event_queue.put(('typing_indicator_changed', {'show': show}))
            )
            signal_manager.chat_message_added.connect(
                lambda chat_id, role, content, chat_row_id: self.event_queue.put(('chat_message_added', {
                    'chat_id': chat_id,
                    'role': role,
                    'content': content,
                    'chat_row_id': chat_row_id,
                }))
            )
            signal_manager.transcription_progress.connect(
                lambda chat_id, status_text, done, clear_live_preview=False, discard_live_preview=False: self.event_queue.put(
                    ('transcription_progress', {
                        'chat_id': int(chat_id),
                        'status_text': status_text or '',
                        'done': bool(done),
                        'clear_live_preview': bool(clear_live_preview),
                        'discard_live_preview': bool(discard_live_preview),
                    }), block=False
                )
            )
            # Bridge speak_text_directly so TTS works from agent subprocess.
            # Qt signals don't cross process boundaries, so we route via event_queue
            # to the main process which re-emits on its signal_manager (which has slots connected).
            signal_manager.speak_text_directly.connect(
                lambda text: self.event_queue.put(('speak_text_directly', {'text': text}))
            )
            # Model hot-reload signal - update ChatManager model immediately
            signal_manager.model_hot_reload.connect(self._on_model_hot_reload)
            # Dictation hotkey signals — hold-to-dictate keyboard shortcut
            signal_manager.dictation_hotkey_pressed.connect(self._on_dictation_hotkey_pressed)
            signal_manager.dictation_hotkey_released.connect(self._on_dictation_hotkey_released)
            signal_manager.ticket_dictation_hotkey_pressed.connect(self._on_ticket_dictation_hotkey_pressed)
            signal_manager.ticket_dictation_hotkey_released.connect(self._on_dictation_hotkey_released)
            self.logger.debug("Signal bridging setup complete")
        except RuntimeError as e:
            # signal_manager QObject has been deleted (happens in spawned child processes
            # where no QApplication exists). Agent uses event_queue for all comms anyway.
            self.logger.debug("Signal bridging skipped (no QApplication in this process): %s", e)
    
    def _on_model_hot_reload(self, provider: str, model_name: str, chat_id: Optional[int] = None):
        """Handle model hot-reload signal — hot-swap LLM and TTS to match chat.
        
        NOTE: In the agent subprocess this is connected to signal_manager.model_hot_reload
        (a Qt signal), but since there's no Qt event loop in the agent process, this handler
        is effectively unreachable there. The agent uses event_queue instead, which routes
        through check_agent_events -> _cmd_hot_swap_llm in command_handler.py.
        
        Kept for the main-process path (settings UI model change) where Qt signals work.
        Delegates to command_handler._cmd_hot_swap_llm logic to avoid duplication.
        """
        from distr.core.chat import valid_llm_providers

        if model_name in valid_llm_providers():
            self.logger.warning("AgentSession: Rejecting provider name as model: %s", model_name)
            return

        self.logger.debug("Model hot-reload (signal): %s / %s (chat_id=%s)", provider, model_name, chat_id)

        if chat_id:
            self._agent_current_chat_id_from_signal = chat_id
        if self.chat_manager:
            self.chat_manager.update_provider(provider)
            self.chat_manager.update_model(model_name)

        # Delegate to the same path as the command queue handler
        from .command_handler import _cmd_hot_swap_llm
        _cmd_hot_swap_llm(self, {
            'provider': provider,
            'model_name': model_name,
            'chat_id': chat_id,
        })

    def _on_dictation_hotkey_pressed(self):
        try:
            from distr.core.notification_routing import record_surface_activity

            record_surface_activity("desktop", metadata={"via": "dictation_hotkey"})
        except Exception:
            pass
        try:
            if self.llm_service and hasattr(self.llm_service, '_start_dictation'):
                self.llm_service._start_dictation(one_shot=False, output_mode="context")
        except Exception as e:
            self.logger.debug("Dictation hotkey press failed: %s", e)

    def _on_ticket_dictation_hotkey_pressed(self):
        try:
            if self.llm_service and hasattr(self.llm_service, '_start_dictation'):
                self.llm_service._start_dictation(one_shot=False, output_mode="ticket")
        except Exception as e:
            self.logger.debug("Ticket dictation hotkey press failed: %s", e)

    def _on_dictation_hotkey_released(self):
        try:
            if self.llm_service and hasattr(self.llm_service, '_finish_dictation_after_pending_transcript'):
                self.llm_service._finish_dictation_after_pending_transcript()
            elif self.llm_service and hasattr(self.llm_service, '_stop_dictation'):
                self.llm_service._stop_dictation()
        except Exception as e:
            self.logger.debug("Dictation hotkey release failed: %s", e)

    def _create_llm_service_only(self):
        """Create a new LLM service from current self.config['llm'].

        Returns the newly created service (also sets self.llm_service).
        """
        from . import service_factory
        self.llm_service = service_factory.create_llm_service(
            self.config['llm'],
            role=self.role,
            agent_name=self.agent_name,
            event_queue=self.event_queue,
            is_listening=self.is_listening,
            chat_manager=self.chat_manager,
            command_queue=self.command_queue,
            confirmation_results_dict=self.confirmation_results_dict,
            is_hands_free=self.is_hands_free,
            # `chat_voice_enabled` is the persisted setting used by the web chat.
            # Prefer it over the legacy `voice_enabled` alias when both keys are
            # present, otherwise a stale legacy False can mute all chat TTS.
            voice_enabled=self.settings.get(
                'chat_voice_enabled',
                self.settings.get('voice_enabled', True),
            ),
            tts_service=getattr(self, 'tts_service', None),
        )
        try:
            self.llm_service._provider_failover_handler = self._on_provider_failover
        except Exception:
            pass
        return self.llm_service

