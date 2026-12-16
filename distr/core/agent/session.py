"""
AgentSession - Pipecat-based Voice Agent Session

This module provides a Pipecat-based agent session that integrates with the
application's settings system and supports real-time voice interaction.

Key Features:
- Pipecat pipeline integration
- Signal-based communication
- Multithreaded execution
- Settings integration and reloading
- Device selection support
- Hands-free and push-to-talk modes
"""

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


from distr.core.agent.session_services_mixin import SessionServicesMixin
from distr.core.agent.session_hotswap_mixin import SessionHotSwapMixin
from distr.core.agent.session_pipeline_mixin import SessionPipelineMixin


class AgentSession(SessionServicesMixin, SessionHotSwapMixin, SessionPipelineMixin):
    """
    Pipecat-based agent session that manages voice interaction.
    
    This class creates and manages a Pipecat pipeline with STT, LLM, and TTS services.
    It supports settings-based configuration, device selection, and signal-based
    communication with the main application.
    """
    
    # Default configurations (used when settings are not available)
    DEFAULT_CONFIG = {
        'stt': {
            'engine': 'whisper',
            'model_path': WHISPER_MODEL_SIZE
        },
        'llm': {
            'engine': 'ollama',
            'model_name': DEFAULT_MODELS['ollama'],
            'system_prompt': None
        },
        'tts': {
            'engine': 'kokoro',
            'voice_name': DEFAULT_KOKORO_VOICE
        },
        'audio': {
            'input_sample_rate': 16000,
            'output_sample_rate': 44100,  # Stable playback rate; transport resamples TTS to this
            # Speaker/driver/acoustic delay for WebRTC AEC3 (ReferenceBuffer
            # pull + AudioProcessor.stream_delay_ms). 0/unset resolves to 40ms.
            'aec_reference_delay_ms': 95.0,
            'input_device': None,  # None = system default
            'output_device': None  # None = system default
        },
        'vad': {
            'enabled': True
        }
    }
    
    def __init__(self, 
                 settings: Optional[Dict[str, Any]] = None,
                 input_device: Optional[str] = None,
                 output_device: Optional[str] = None,
                 command_queue: Optional[Queue] = None,
                 event_queue: Optional[Queue] = None,
                 confirmation_results_dict=None,
                 skip_welcome: bool = False,
                 agent_current_chat_id: Optional[int] = None,
                 **kwargs):
        """
        Initialize the agent session.
        
        Args:
            settings: Settings dictionary from database
            input_device: Input device name (overrides settings)
            output_device: Output device name (overrides settings)
            command_queue: Queue for receiving commands from main process
            event_queue: Queue for sending events to main process
            skip_welcome: If True, skip the welcome message on startup (used for reloads)
            agent_current_chat_id: Optional chat ID passed from model_hot_reload signal (for hot reloads)
        """
        self.logger = logging.getLogger(__name__)
        self.settings = settings or {}
        self._agent_current_chat_id_from_signal = agent_current_chat_id  # Store for _load_config
        self.command_queue = command_queue
        self.event_queue = event_queue
        self.confirmation_results_dict = confirmation_results_dict
        self.skip_welcome = skip_welcome

        # Set module-level event queue so speak_text_directly_event_queue()
        # can route TTS text through the event_queue from anywhere in the
        # agent subprocess (tools, LLM service, workflows, etc.).
        from distr.core.signals import set_agent_event_queue
        set_agent_event_queue(event_queue)
        
        self.running = False
        self._stop_event = threading.Event()
        self._reload_event = asyncio.Event() # Changed from threading.Event() as per instruction
        self._restart_requested = False # Added as per instruction
        
        # Pipeline components
        self.pipeline = None
        self.runner = None
        self.task = None
        self.transport = None
        self.stt_service = None
        self.llm_service = None
        self.tts_service = None
        self.s2s_service = None  # OpenAI Realtime S2S bridge (passthrough when inactive)
        self.vad_analyzer = None
        self.chat_manager = None  # Will be instantiated in _create_services
        
        # Thread management
        self._command_thread = None
        
        # Welcome message task (for cancellation)
        self._welcome_task = None
        
        # Device configuration
        self.input_device = input_device
        self.output_device = output_device
        
        # State management
        self.is_listening = bool(self.settings.get('last_listening_state', True))
        # Default to False (push-to-talk mode) if not set
        # Explicitly check for False to avoid any truthy value issues
        hands_free_setting = settings.get('hands_free_mode', False)
        self.is_hands_free = bool(hands_free_setting) if hands_free_setting is not None else False
        self.ptt_active = False  # Push-to-talk state
        self.is_dictating = False
        
        # Log initial state for debugging
        self.logger.debug(f"AgentSession initialized: hands_free_mode={self.is_hands_free} (PTT mode: {not self.is_hands_free}, default: push-to-talk)")
        self.logger.debug(f"  - Raw setting value: {settings.get('hands_free_mode', 'NOT SET')}")
        self.logger.debug(f"  - Settings keys: {list(settings.keys()) if settings else 'NO SETTINGS'}")
        self.logger.debug(f"  - Agent Model in Settings: {settings.get('agent_model', 'NOT SET')}")
        
        # Agent name default; will be set from config (chat's voice) after _load_config so role matches voice
        self.agent_name = DEFAULT_KOKORO_AGENT
        self._custom_voice_personality = ''  # Personality from custom voice DB, appended to role
        
        # Load configuration from settings/DB (includes current chat's voice from agent_current_chat_id)
        self.config = self._load_config()
        
        # Set agent name and role from TTS config (chat's voice) so LLM gets correct persona.
        try:
            from . import service_factory
            tts_cfg = self.config.get('tts') or {}
            engine = (tts_cfg.get('engine') or '').strip().lower()
            # Resolve voice_model for custom voice personality loading
            vm = tts_cfg.get('voice_id') or tts_cfg.get('voice_name') or ''
            if vm:
                self._load_custom_voice_personality(engine or 'kokoro', vm)
            self.agent_name = service_factory.resolve_agent_name_from_tts_config(tts_cfg, self.settings)
            self.role = self._load_agent_role()
            self.logger.debug("Agent name from config: '%s' (%s)", self.agent_name, engine or 'default')
        except Exception as e:
            self.logger.warning("Could not set agent/role from config (using fallback): %s", e, exc_info=True)
            self.agent_name = DEFAULT_KOKORO_AGENT
            self.role = self._load_agent_role()
        
        # Log final STT configuration for debugging
        self.logger.debug(f"🔍 FINAL STT CONFIG: engine={self.config['stt'].get('engine')}, model={self.config['stt'].get('model', 'N/A')}")
        self.logger.debug(f"AgentSession initialized with agent: {self.agent_name}")
    
    def _determine_agent_name(self) -> str:
        """Determine agent name from current TTS config or settings.
        
        Delegates to service_factory.resolve_agent_name_from_tts_config which is
        the single source of truth for voice → display name resolution.
        """
        from . import service_factory
        tts_cfg = (self.config or {}).get('tts') or {}
        return service_factory.resolve_agent_name_from_tts_config(tts_cfg, self.settings)
    
    def _load_custom_voice_personality(self, provider: str, voice_id: str):
        """Look up personality from CustomVoice DB for the given provider/voice_id.
        Sets self._custom_voice_personality. Call before _load_agent_role()."""
        self._custom_voice_personality = ''
        if not voice_id:
            return
        try:
            from distr.core.db import get_session, CustomVoice
            session = get_session()
            try:
                cv = None
                if voice_id.startswith('custom_'):
                    try:
                        db_id = int(voice_id.split('_', 1)[1])
                    except (TypeError, ValueError):
                        db_id = -1
                    cv = session.query(CustomVoice).filter(
                        CustomVoice.id == db_id, CustomVoice.status == 'ready'
                    ).first()
                else:
                    # Match the voice id first and only fall back to the provider
                    # pair. The same voice is stored under several provider labels
                    # ("fishaudio" vs "Fish Audio (Online)"), and a strict pair
                    # match silently produced a generic persona.
                    cv = session.query(CustomVoice).filter(
                        CustomVoice.provider_voice_id == voice_id,
                        CustomVoice.status == 'ready',
                    ).order_by(CustomVoice.id.desc()).first()
                    if cv is None:
                        cv = session.query(CustomVoice).filter(
                            CustomVoice.provider == provider,
                            CustomVoice.provider_voice_id == voice_id,
                            CustomVoice.status == 'ready',
                        ).first()
                if cv and cv.personality:
                    self._custom_voice_personality = cv.personality.strip()
                    self.logger.info(
                        "Loaded custom voice personality for %s (%s chars)",
                        voice_id,
                        len(self._custom_voice_personality),
                    )
                else:
                    # Loud on purpose: a missing personality used to be invisible.
                    self.logger.warning(
                        "No custom voice personality matched provider=%s voice=%s; using the default persona",
                        provider,
                        voice_id,
                    )
            finally:
                session.close()
        except Exception as e:
            self.logger.warning("Could not load custom voice personality: %s", e, exc_info=True)

    def _load_agent_role(self) -> str:
        """Return the agent persona, appending any custom voice personality."""
        from .constants import DEFAULT_PERSONA
        role = DEFAULT_PERSONA
        if getattr(self, '_custom_voice_personality', ''):
            role += f"\n\n{self._custom_voice_personality}"
        return role
    
    def _load_config(self, agent_config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Load configuration from settings or use defaults"""
        agent_config = agent_config or {}
        config = self.DEFAULT_CONFIG.copy()
        
        # Log all settings for debugging
        self.logger.debug(f"🔧 _load_config: settings keys = {list(self.settings.keys())}")
        self.logger.debug(f"🔧 _load_config: agent_config = {agent_config}")
        
        # STT configuration
        # PRIORITY: User settings (transcription_model) FIRST, then agent config as fallback
        transcription_model = self.settings.get('transcription_model', '')
        # Also check old input_speech setting for backwards compatibility
        if not transcription_model:
            transcription_model = self.settings.get('input_speech', '')
            if transcription_model:
                self.logger.debug(f"📝 STT Configuration: Using legacy input_speech='{transcription_model}' (transcription_model not set)")
        
        # If still no transcription model, fall back to agent config
        if not transcription_model:
            stt_engine = agent_config.get('sst') or agent_config.get('stt')
            if stt_engine:
                transcription_model = stt_engine
                self.logger.debug(f"📝 STT Configuration: Using agent config fallback: '{transcription_model}'")
        
        if getattr(sys, "frozen", False):
            from distr.core.packaged_stt import ONNX_ENGINES, selected_model
            from distr.core.audio.onnx_local_speech import SPEC_TO_DISPLAY_LABEL
            selection = selected_model()
            if not selection:
                raise RuntimeError("Choose and download a speech engine using the Speech engine menu before enabling voice.")
            if selection["engine"] == "vosk":
                transcription_model = "Vosk"
            elif selection["engine"] in ONNX_ENGINES:
                transcription_model = SPEC_TO_DISPLAY_LABEL[selection["engine"]]
            else:
                transcription_model = "Whisper"

        self.logger.debug(f"📝 STT Configuration: transcription_model='{transcription_model}'")
        self.logger.debug(f"📝 STT Configuration: All settings keys: {list(self.settings.keys())}")
        self.logger.debug(f"📝 STT Configuration: input_speech='{self.settings.get('input_speech', 'NOT SET')}'")
        
        from . import config_loader
        stt_parsed = config_loader.resolve_stt_config(transcription_model)
        if stt_parsed['engine']:
            config['stt']['engine'] = stt_parsed['engine']
            if 'model' in stt_parsed:
                config['stt']['model'] = stt_parsed['model']
            self.logger.debug(f"✅ Selected STT engine: {stt_parsed['engine']} (model: {stt_parsed.get('model', 'N/A')})")
        # Fallback to old input_speech setting
        elif self.settings.get('input_speech') == 'Whisper':
            config['stt']['engine'] = 'whisper'
            self.logger.debug(f"✅ Selected STT engine: whisper (from input_speech fallback)")
        elif self.settings.get('input_speech') == 'Vosk':
            config['stt']['engine'] = 'vosk'
            self.logger.debug(f"✅ Selected STT engine: vosk (from input_speech fallback)")
        else:
            self.logger.warning(f"⚠️  No STT engine matched transcription_model='{transcription_model}', using default: whisper")
            config['stt']['engine'] = 'whisper'
        
        # LLM and TTS configuration: check current chat first (provider, model, voice), then fall back to settings
        # Query database directly since ChatManager might not exist yet during initialization
        chat_provider = None
        chat_model = None
        chat_voice_provider = None
        chat_voice_model = None
        try:
            session = get_session()
            settings_row = session.query(Settings).first()
            chat = None
            
            # Use agent_current_chat_id from signal first (for hot reloads), then from settings
            effective_chat_id = self._agent_current_chat_id_from_signal
            if not effective_chat_id and settings_row:
                effective_chat_id = getattr(settings_row, 'agent_current_chat_id', None) if settings_row else None
            
            last_cid = getattr(settings_row, 'last_chat_id', None) if settings_row else None
            from distr.core.workflow.development_threads import resolve_conversational_chat_id

            effective_chat_id = resolve_conversational_chat_id(
                session,
                effective_chat_id,
                last_cid,
            )
            last_cid = effective_chat_id
            self.logger.debug(f"🔧 _load_config: effective_chat_id={effective_chat_id} (from_signal={self._agent_current_chat_id_from_signal is not None}), last_chat_id={last_cid}")
            # Store for _create_services so chat_manager gets initial current chat (PTT and first input use same chat as web).
            self._initial_chat_id = effective_chat_id or last_cid

            # Prefer agent_current_chat_id (chat "in agent") so TTS/voice from loaded chat is used after create/load-in-agent
            if effective_chat_id:
                chat = session.get(Chat, effective_chat_id)
                if chat:
                    self.logger.debug(f"🔧 _load_config: Loaded chat by effective_chat_id={effective_chat_id}: provider={getattr(chat, 'provider', None)}, model_name={getattr(chat, 'model_name', None)}")
                else:
                    self.logger.warning(f"🔧 _load_config: No chat found for effective_chat_id={effective_chat_id}, falling back to last_chat_id")
            if not chat and last_cid:
                chat = session.get(Chat, last_cid)
                if chat:
                    self.logger.debug(f"🔧 _load_config: Loaded chat by last_chat_id={last_cid}: provider={getattr(chat, 'provider', None)}, model_name={getattr(chat, 'model_name', None)}")
            if chat:
                if chat.provider:
                    raw = (chat.provider or "").strip()
                    chat_provider = normalize_provider(raw) if raw else None
                    chat_model = chat.model_name
                    self.logger.debug(f"Using chat provider from database: {chat_provider}, model: {chat_model}")
                if getattr(chat, 'voice_provider', None) or getattr(chat, 'voice_model', None):
                    from .constants import normalize_voice_provider as _nvp
                    chat_voice_provider = _nvp(chat.voice_provider) if chat.voice_provider else None
                    chat_voice_model = (chat.voice_model or "").strip() if chat.voice_model else None
                    if chat_voice_provider or chat_voice_model:
                        self.logger.debug(f"Using chat voice from database: provider={chat_voice_provider}, model={chat_voice_model} (TTS will use this voice)")
            session.close()
        except Exception as e:
            self.logger.warning(f"Could not get chat provider from database: {e}")
        
        # Also try ChatManager if it exists (for hot-reload scenarios)
        if not chat_provider and self.chat_manager:
            current_chat_id = self.chat_manager.get_current_chat()
            if current_chat_id:
                try:
                    session = get_session()
                    chat = session.get(Chat, current_chat_id)
                    if chat:
                        if chat.provider:
                            raw = (chat.provider or "").strip()
                            chat_provider = normalize_provider(raw) if raw else None
                            chat_model = chat.model_name
                            self.logger.debug(f"Using chat provider from ChatManager: {chat_provider}, model: {chat_model}")
                        if not chat_voice_provider and (getattr(chat, 'voice_provider', None) or getattr(chat, 'voice_model', None)):
                            chat_voice_provider = _nvp(chat.voice_provider) if chat.voice_provider else None
                            chat_voice_model = (chat.voice_model or "").strip() if chat.voice_model else None
                            if chat_voice_provider or chat_voice_model:
                                self.logger.debug(f"Using chat voice from ChatManager: provider={chat_voice_provider}, model={chat_voice_model}")
                    session.close()
                except Exception as e:
                    self.logger.warning(f"Could not get chat provider from ChatManager: {e}")
        
        # Use chat provider/model first; then conversational_llm_* (what web/settings UI shows); then legacy agent_*
        raw_provider = chat_provider or self.settings.get('conversational_llm_provider') or self.settings.get('agent_provider', 'Ollama')
        provider = normalize_provider(raw_provider)
        chat_or_global_model = (chat_model or self.settings.get('conversational_llm_model') or self.settings.get('agent_model', '') or '').strip()

        from distr.core.openai_s2s import (
            completions_model_for_chat,
            is_openai_s2s_model,
        )
        s2s_intent_model = chat_or_global_model if is_openai_s2s_model(chat_or_global_model) else None
        if s2s_intent_model:
            # Completions twin = globals (must stay non-Realtime). Chat row holds S2S intent.
            model_name = completions_model_for_chat(
                chat_or_global_model,
                self.settings.get('conversational_llm_model') or self.settings.get('agent_model', ''),
            )
            self.logger.info(
                "S2S intent active (chat model=%s); Completions twin=%s; "
                "dictation uses transcription_model; agent talk uses Realtime S2S",
                s2s_intent_model,
                model_name,
            )
            config['llm']['s2s_model'] = s2s_intent_model
            config['llm']['s2s_active'] = True
            # Realtime owns its voice provider. Repair legacy/corrupted chat
            # rows before chained TTS services are constructed so Marin cannot
            # be resolved through ElevenLabs and silently change identity.
            from distr.core.openai_s2s import apply_s2s_voice_defaults

            _s2s_provider, realtime_voice_provider, realtime_voice_model = apply_s2s_voice_defaults(
                model_name=s2s_intent_model,
                voice_provider=chat_voice_provider,
                voice_model=chat_voice_model,
            )
            voice_changed = (
                chat_voice_provider,
                chat_voice_model,
            ) != (realtime_voice_provider, realtime_voice_model)
            chat_voice_provider = realtime_voice_provider
            chat_voice_model = realtime_voice_model
            if voice_changed and self._initial_chat_id:
                try:
                    with get_session() as voice_session:
                        voice_chat = voice_session.get(Chat, self._initial_chat_id)
                        if voice_chat:
                            voice_chat.voice_provider = chat_voice_provider
                            voice_chat.voice_model = chat_voice_model
                            voice_session.commit()
                except Exception:
                    self.logger.warning(
                        "Could not persist Realtime voice defaults for chat %s",
                        self._initial_chat_id,
                        exc_info=True,
                    )
        else:
            model_name = chat_or_global_model
            config['llm']['s2s_active'] = False
            config['llm']['s2s_model'] = None

        # Infer provider from Completions model (not Realtime id)
        from distr.core.llm_factory import infer_provider_from_model
        provider = infer_provider_from_model(provider, model_name)
        self.logger.debug("_load_config: LLM provider=%s model=%s s2s=%s", provider, model_name, bool(s2s_intent_model))

        # Map provider to engine and resolve config
        from .constants import PROVIDER_TO_ENGINE
        engine = PROVIDER_TO_ENGINE.get(provider, 'ollama')
        config['llm']['engine'] = engine
        config['llm']['model_name'] = model_name or agent_config.get('llm') or DEFAULT_MODELS.get(engine, DEFAULT_MODELS['ollama'])
        if is_openai_s2s_model(config['llm']['model_name']):
            # Last-resort guard — never put Realtime on Completions service
            config['llm']['model_name'] = completions_model_for_chat(
                config['llm']['model_name'],
                self.settings.get('conversational_llm_model'),
            )
            self.logger.warning(
                "Blocked Realtime model on Completions path; using twin %s",
                config['llm']['model_name'],
            )
        if engine in API_KEY_NAMES:
            config['llm']['api_key'] = self.settings.get(API_KEY_NAMES[engine], '')
        
        # TTS configuration
        # Prefer current chat's voice, then voice_provider setting, then tts_provider setting.
        from .constants import normalize_voice_provider
        tts_engine_override = agent_config.get('tts')
        if tts_engine_override:
            config['tts']['engine'] = normalize_voice_provider(tts_engine_override)

        # Resolve voice provider: chat voice > voice_provider setting > tts_provider setting
        from distr.core.agent.services.tts.registry import tts_registry
        voice_provider_raw = chat_voice_provider or self.settings.get('voice_provider', '') or self.settings.get('tts_provider', '')
        voice_provider = normalize_voice_provider(voice_provider_raw)
        voice_model_from_chat = chat_voice_model
        from distr.core.chat import resolve_usable_voice_selection
        usable_provider, usable_model = resolve_usable_voice_selection(
            voice_provider, voice_model_from_chat, self.settings
        )
        provider_fell_back = usable_provider != voice_provider
        requested_voice_provider = voice_provider
        voice_provider = usable_provider
        voice_model_from_chat = usable_model
        if provider_fell_back:
            self.logger.warning(
                "Voice provider %s is disabled or unconfigured; using configured provider %s",
                requested_voice_provider,
                voice_provider,
            )
            if chat_voice_provider and self._initial_chat_id:
                try:
                    with get_session() as voice_session:
                        voice_chat = voice_session.get(Chat, self._initial_chat_id)
                        if voice_chat:
                            voice_chat.voice_provider = voice_provider
                            voice_chat.voice_model = voice_model_from_chat
                            voice_session.commit()
                except Exception:
                    self.logger.warning(
                        "Could not persist usable voice fallback for chat %s",
                        self._initial_chat_id,
                        exc_info=True,
                    )
        enabled_voice_providers = set(tts_registry.provider_ids())
        if voice_provider not in enabled_voice_providers:
            self.logger.warning(
                "Voice provider %s is retired or unavailable; using Kokoro",
                voice_provider,
            )
            voice_provider = 'kokoro'
        # Voice settings lookup table: provider -> (engine, voice_key, default, extra_keys)
        # Built dynamically from the TTS provider registry.
        _VOICE_SETTINGS = {d.id: d.get_voice_settings_entry() for d in tts_registry.all_providers()}
        vp_entry = _VOICE_SETTINGS.get(voice_provider, _VOICE_SETTINGS['kokoro'])
        tts_engine, voice_settings_key, voice_default, extra_keys = vp_entry
        config['tts']['engine'] = tts_engine
        resolved_voice = voice_model_from_chat or self.settings.get(voice_settings_key, voice_default)
        config['tts']['voice_id'] = resolved_voice
        config['tts']['voice_name'] = resolved_voice if tts_engine != 'elevenlabs' else None
        for cfg_key, settings_key in extra_keys.items():
            config['tts'][cfg_key] = self.settings.get(settings_key) or ''
        self.logger.debug("TTS: engine=%s voice=%s (from %s)", tts_engine, resolved_voice, "chat" if chat_voice_provider else "settings")
        # Add more TTS engines as needed
        
        # Audio device configuration
        if self.input_device:
            config['audio']['input_device'] = self.input_device
        elif self.settings.get('input_device') and self.settings.get('input_device') != 'System Default':
            config['audio']['input_device'] = self.settings.get('input_device')
        
        if self.output_device:
            config['audio']['output_device'] = self.output_device
        elif self.settings.get('output_device') and self.settings.get('output_device') != 'System Default':
            config['audio']['output_device'] = self.settings.get('output_device')
        
        # Keep hardware output at 44.1 kHz (Bluetooth/macOS native). TTS engines
        # emit at their own rates; transport resamples continuously to this rate.
        from .constants import SAMPLE_RATE_PLAYBACK
        config['audio']['output_sample_rate'] = SAMPLE_RATE_PLAYBACK
        
        return config
    
    def _get_device_index(self, device_name: Optional[str], is_input: bool) -> Optional[int]:
        """Get device index from device name."""
        from . import config_loader
        return config_loader.resolve_device_index(device_name, is_input, sd_module=sd)
    
