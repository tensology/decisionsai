"""AgentSession Pipecat pipeline creation, execution loop, and lifecycle."""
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


class SessionPipelineMixin:
    # Backends: 'auto', 'vpio', 'sdapm', 'portaudio',
    # 'mediadevices' (env-only, unsupported: native SIGABRT).

    def _create_pipeline(self):
        """Create the Pipecat pipeline"""
        # Clean up old pipeline if it exists
        if hasattr(self, 'pipeline') and self.pipeline is not None:
            self.logger.info("Cleaning up old pipeline before creating new one")
            try:
                # Stop the old pipeline if it's running
                if hasattr(self.pipeline, 'cancel'):
                    self.pipeline.cancel()
                if hasattr(self, 'pipeline_task') and self.pipeline_task:
                    if hasattr(self.pipeline_task, 'cancel'):
                        self.pipeline_task.cancel()
            except Exception as e:
                self.logger.debug(f"Error cleaning up old pipeline: {e}")
            self.pipeline = None
            self.pipeline_task = None
        
        # Create services (this will clean up old STT service)
        self._create_services()
        
        # Always create VAD if enabled in config
        # VAD is always enabled - InterruptionFrames from VAD are filtered in services based on hands-free mode
        # This allows VAD to still detect speech for STT even in PTT mode, but interruptions only apply in hands-free mode
        self.vad_analyzer = None
        if self.config['vad']['enabled']:
            self.vad_analyzer = SileroVADAnalyzer()
            
            # DEBUG: Inspect VAD params to fix "unexpected keyword argument" error
            try:
                import inspect
                sig = inspect.signature(self.vad_analyzer.set_params)
                self.logger.debug(f"DEBUG: SileroVADAnalyzer.set_params signature: {sig}")
                self.logger.debug(f"DEBUG: SileroVADAnalyzer dir: {dir(self.vad_analyzer)}")
            except Exception as e:
                self.logger.error(f"DEBUG: Failed to inspect VAD: {e}")

            # Adjust VAD to trigger quickly for first word detection
            try:
                # Load threshold from settings (default 50 -> 0.5 confidence)
                vad_threshold = self.settings.get('vad_threshold', VAD_DEFAULT_THRESHOLD)
                confidence = max(VAD_CONFIDENCE_MIN, min(VAD_CONFIDENCE_MAX, vad_threshold / 100.0))
                if VADParams:
                    from distr.core.agent.vad_params import build_vad_params
                    params = build_vad_params(vad_threshold, hands_free=self.is_hands_free)
                    confidence = params.confidence
                    self.vad_analyzer.set_params(params)
                else:
                    self.vad_analyzer.set_params(start_secs=VAD_START_SECS, confidence=confidence)
                self.logger.debug(f"VAD analyzer initialized with confidence {confidence:.2f}")
                
                # Initialize transport's base confidence (will be done after transport creation, but we can save it here if needed)
                # Actually, transport isn't created yet. We'll set it after transport creation.
            except Exception as e:
                self.logger.debug(f"VAD set_params failed: {e}")
            self.logger.info(f"VAD analyzer created (always enabled - interruptions filtered by hands_free={self.is_hands_free})")
        else:
            self.logger.info(f"VAD disabled in config")
            confidence = 0.5 # Default for later use if needed
        
        # Get device indices
        input_device_idx = self._get_device_index(
            self.config['audio']['input_device'],
            is_input=True
        )
        output_device_idx = self._get_device_index(
            self.config['audio']['output_device'],
            is_input=False
        )
        
        # Verify audio devices are accessible and log them clearly
        try:
            if sd:
                devices = sd.query_devices()
                
                # Log INPUT device
                if input_device_idx is not None:
                    if input_device_idx < len(devices):
                        input_device = devices[input_device_idx]
                        self.logger.debug(f"🎤 INPUT device: {input_device['name']}, max_input_channels={input_device.get('max_input_channels', 0)}")
                        self.logger.info(f"AUDIO INPUT: {input_device['name']}")
                        if input_device.get('max_input_channels', 0) == 0:
                            self.logger.warning("Input device has no input channels!")
                            self.logger.warning("Input device has no input channels!")
                    else:
                        self.logger.warning(f"Input device index {input_device_idx} is out of range!")
                else:
                    default_input = sd.query_devices(kind='input')
                    self.logger.debug(f"🎤 Using default INPUT device: {default_input['name'] if default_input else 'None'}")
                    self.logger.info(f"AUDIO INPUT (default): {default_input['name'] if default_input else 'None'}")
                
                # Log OUTPUT device
                if output_device_idx is not None:
                    if output_device_idx < len(devices):
                        output_device = devices[output_device_idx]
                        self.logger.debug(f"🔊 OUTPUT device: {output_device['name']}, max_output_channels={output_device.get('max_output_channels', 0)}")
                        self.logger.info(f"AUDIO OUTPUT: {output_device['name']}")
                        if output_device.get('max_output_channels', 0) == 0:
                            self.logger.warning("Output device has no output channels!")
                    else:
                        self.logger.warning(f"Output device index {output_device_idx} is out of range!")
                else:
                    default_output = sd.query_devices(kind='output')
                    self.logger.debug(f"🔊 Using default OUTPUT device: {default_output['name'] if default_output else 'None'}")
                    self.logger.info(f"AUDIO OUTPUT (default): {default_output['name'] if default_output else 'None'}")
            else:
                self.logger.warning("sounddevice not available, cannot verify audio devices")
        except Exception as e:
            self.logger.warning(f"Could not verify audio devices: {e}")
        
        # Create transport
        audio_config = self.config['audio']
        
        # Log device configuration for debugging
        self.logger.info(f"Audio config: input_sample_rate={audio_config['input_sample_rate']}, output_sample_rate={audio_config['output_sample_rate']}")
        self.logger.debug(f"Device indices: input={input_device_idx}, output={output_device_idx}")
        
        # Set pipecat logging to WARNING to reduce console noise
        pipecat_logger = logging.getLogger("pipecat")
        pipecat_logger.setLevel(logging.WARNING)
        self.logger.debug("Set pipecat logging to WARNING level")
        
        # Create AEC (Acoustic Echo Cancellation) filter and shared reference buffer.
        # The reference buffer carries the speaker output signal; WebRTC AEC3
        # subtracts it from the mic input before the VAD ever sees it.
        aec_ref_buf = ReferenceBuffer(
            max_duration_secs=2.0,
            sample_rate=audio_config['output_sample_rate'],
        )
        aec_delay_ms = resolve_aec_reference_delay_ms(
            audio_config.get('aec_reference_delay_ms', 95.0)
        )

        def _persist_aec_delay(delay_ms: float) -> None:
            # Sweep tools can call filter.set_reference_delay_ms(..., persist=True).
            try:
                from distr.core.services.settings_service import update_setting
                update_setting('aec_reference_delay_ms', float(delay_ms))
            except Exception as exc:
                self.logger.debug("Could not persist aec_reference_delay_ms: %s", exc)
            audio_config['aec_reference_delay_ms'] = float(delay_ms)

        audio_backend = self._resolve_audio_backend()
        aec_filter = None
        self.transport = None

        if audio_backend == 'vpio':
            try:
                from distr.core.agent.macos_vpio_transport import MacOsVpioAudioTransport

                self.transport = MacOsVpioAudioTransport(
                    input_device_name=audio_config.get('input_device'),
                    output_device_name=audio_config.get('output_device'),
                    pipeline_sample_rate=audio_config['input_sample_rate'],
                    output_sample_rate=audio_config['output_sample_rate'],
                    vad_analyzer=self.vad_analyzer,
                    event_queue=self.event_queue,
                    aec_reference_buffer=aec_ref_buf,
                )
                aec_filter = self.transport.aec_metrics
                self.logger.info(
                    "Audio backend: macOS Core Audio (standard/VoiceProcessingIO hot swap, pipe_sr=%s out_sr=%s)",
                    audio_config['input_sample_rate'],
                    audio_config['output_sample_rate'],
                )
            except Exception as exc:
                self.logger.warning(
                    "macOS VoiceProcessingIO backend unavailable (%s) — falling back to sdapm",
                    exc,
                )
                audio_backend = 'sdapm'

        if self.transport is None and audio_backend == 'sdapm':
            try:
                from distr.core.agent.sd_apm_transport import SdApmAudioTransport

                self.transport = SdApmAudioTransport(
                    input_device=input_device_idx,
                    output_device=output_device_idx,
                    input_sample_rate=audio_config['input_sample_rate'],
                    output_sample_rate=audio_config['output_sample_rate'],
                    pipeline_sample_rate=audio_config['input_sample_rate'],
                    vad_analyzer=self.vad_analyzer,
                    event_queue=self.event_queue,
                    aec_reference_buffer=aec_ref_buf,
                )
                aec_filter = self.transport.aec_metrics
                self.logger.info(
                    "Audio backend: sdapm (sounddevice + LiveKit WebRTC APM, in_sr=%s out_sr=%s, aec=True)",
                    audio_config['input_sample_rate'],
                    audio_config['output_sample_rate'],
                )
            except Exception as exc:
                self.logger.warning(
                    "sdapm backend unavailable (%s) — falling back to portaudio",
                    exc,
                )
                audio_backend = 'portaudio'

        if self.transport is None and audio_backend == 'mediadevices':
            from distr.core.agent.mediadevices_transport import MediaDevicesAudioTransport

            self.transport = MediaDevicesAudioTransport(
                input_device=input_device_idx,
                output_device=output_device_idx,
                input_sample_rate=audio_config['input_sample_rate'],
                output_sample_rate=audio_config['output_sample_rate'],
                vad_analyzer=self.vad_analyzer,
                event_queue=self.event_queue,
                aec_reference_buffer=aec_ref_buf,
            )
            self.logger.info(
                "Audio backend: mediadevices (rtc.MediaDevices APM, in_sr=%s out_sr=%s, aec=True)",
                audio_config['input_sample_rate'],
                audio_config['output_sample_rate'],
            )

        if self.transport is None:
            aec_engine = self._resolve_aec_engine()
            if aec_engine == 'livekit':
                try:
                    from distr.core.audio.livekit_aec import LiveKitAECFilter

                    aec_filter = LiveKitAECFilter(
                        input_sample_rate=audio_config['input_sample_rate'],
                        output_sample_rate=audio_config['output_sample_rate'],
                        reference_delay_ms=aec_delay_ms,
                        reference_buffer=aec_ref_buf,
                        persist_delay_callback=_persist_aec_delay,
                    )
                    self.logger.info(
                        "AEC engine: livekit (rtc.AudioProcessingModule, delay_ms=%.1f, output_sr=%s)",
                        aec_delay_ms,
                        audio_config['output_sample_rate'],
                    )
                except Exception as exc:
                    self.logger.warning(
                        "LiveKit AEC engine unavailable (%s) — falling back to the WebRTC ring-buffer engine",
                        exc,
                    )
                    aec_filter = None
            if aec_filter is None:
                aec_filter = WebRTCAECFilter(
                    reference_buffer=aec_ref_buf,
                    output_sample_rate=audio_config['output_sample_rate'],
                    reference_delay_ms=aec_delay_ms,
                    persist_delay_callback=_persist_aec_delay,
                )
                self.logger.info(
                    "AEC engine: pywebrtc (delay_ms=%.1f, output_sr=%s)",
                    aec_delay_ms,
                    audio_config['output_sample_rate'],
                )

            self.transport = HotSwappableLocalAudioTransport(
                LocalAudioTransportParams(
                    sample_rate=audio_config['input_sample_rate'],
                    audio_out_sample_rate=audio_config['output_sample_rate'],  # Use audio_out_sample_rate (correct attribute name)
                    audio_in_enabled=True,
                    audio_out_enabled=True,
                    vad_analyzer=self.vad_analyzer,
                    input_device_index=input_device_idx,
                    output_device_index=output_device_idx,
                    audio_in_filter=aec_filter,
                ),
                event_queue=self.event_queue,
                aec_reference_buffer=aec_ref_buf,
                output_device_name=audio_config.get('output_device') or 'System Default',
                aec_filter=aec_filter,
            )
        
        from .command_handler import _effective_voice_processing, _set_voice_processing

        _set_voice_processing(self, _effective_voice_processing(self, self.is_hands_free))

        # Give the STT service access to the AEC reference buffer so it knows
        # when TTS is playing (continuous re-interrupt / metrics).
        audio_timing = AudioTiming()
        if self.stt_service is not None:
            self.stt_service._aec_ref_buf = aec_ref_buf
            self.stt_service._aec_filter = aec_filter
            self.stt_service._audio_output_transport = self.transport.output()
            self.stt_service._tts_service = self.tts_service
            self.stt_service._audio_timing = audio_timing
            # Provide a callback so the echo gate can cancel the welcome task
            # on barge-in without needing a direct session reference.
            def _cancel_welcome():
                if self._welcome_task and not self._welcome_task.done():
                    self._welcome_task.cancel()
            self.stt_service._cancel_welcome_callback = _cancel_welcome
        self.transport._audio_timing = audio_timing
        if self.llm_service is not None:
            self.llm_service._audio_timing = audio_timing
        if self.tts_service is not None:
            self.tts_service._audio_timing = audio_timing
        
        # Initialize base VAD confidence in transport for ducking logic
        if self.config['vad']['enabled']:
            try:
                vad_threshold = self.settings.get('vad_threshold', VAD_DEFAULT_THRESHOLD)
                confidence = max(VAD_CONFIDENCE_MIN, min(VAD_CONFIDENCE_MAX, vad_threshold / 100.0))
                self.transport.output().set_base_vad_confidence(confidence)
                self.logger.debug(f"Initialized transport base VAD confidence to {confidence:.2f}")
            except Exception as e:
                self.logger.warning(f"Failed to set initial transport base VAD confidence: {e}")
        
        # Set initial volume and speed from settings
        initial_volume = self.settings.get('speech_volume', 100) / 100.0
        initial_speed = self.settings.get('playback_speed', 1.0)
        # A provider that synthesises at the target speed already applied it; the
        # transport stretching it again would double the setting.
        transport_speed = 1.0 if getattr(
            self.tts_service, 'applies_own_playback_speed', False
        ) else initial_speed
        self.transport.output().set_volume(initial_volume)
        self.transport.output().set_speed(transport_speed)
        
        self.logger.info(
            f"Transport created: audio_in={True}, audio_out={True}, "
            f"volume={initial_volume:.2f}, speed={initial_speed:.2f}x "
            f"(transport={transport_speed:.2f}x)"
        )
        
        # Ensure S2S bridge exists (passthrough when inactive)
        if self.s2s_service is None:
            self._create_s2s_service()
        if self.s2s_service is not None:
            self.s2s_service.set_audio_out(self.transport.output())

        # Capture-aware gate between LLM and TTS: holds response frames while
        # dictating/PTT and replays them after release; explicit Stop cancels.
        try:
            from .speech_gate_processor import TurnSpeechGateProcessor

            self.speech_gate_processor = TurnSpeechGateProcessor(self)
        except Exception as exc:
            self.logger.warning("Speech gate processor unavailable: %s", exc)
            self.speech_gate_processor = None

        # Create pipeline — S2S sits before STT so agent talk can skip the STT chain
        processors = [self.transport.input()]
        if self.s2s_service is not None:
            processors.append(self.s2s_service)
        processors.extend([self.stt_service, self.llm_service])
        if self.speech_gate_processor is not None:
            processors.append(self.speech_gate_processor)
        processors.extend([self.tts_service, self.transport.output()])
        self.pipeline = Pipeline(processors)
        self.llm_service._audio_transport_output = self.transport.output()
        
        # Create task — disable idle timeout since this is a persistent desktop assistant,
        # not a temporary call session. Pipecat's default (300s) kills the pipeline.
        self.task = PipelineTask(
            self.pipeline,
            idle_timeout_secs=None,
        )
        pipeline_ready_event = getattr(self, "_pipeline_ready_event", None)
        if pipeline_ready_event is not None:
            @self.task.event_handler("on_pipeline_started")
            async def _mark_pipeline_ready(_task, _frame):
                from .command_handler import _audio_input_should_be_active, _sync_audio_input_power

                if _audio_input_should_be_active(self):
                    _sync_audio_input_power(self, "pipeline_ready")
                pipeline_ready_event.set()
                self._emit_agent_ready()
        
        # Create runner (will use current running event loop)
        self.runner = PipelineRunner()
        
        self.logger.info("Pipeline created successfully")
    
    async def _run_pipeline(self):
        """Run the pipeline in async context"""
        try:
            # Set event loop immediately so interrupt_tts / send_text_input can schedule work
            # even during _create_pipeline() (e.g. while whisper is loading).
            self._main_loop = asyncio.get_running_loop()
            self.running = True
            self._pipeline_ready_event = asyncio.Event()

            # Create pipeline (no loop needed - will use current running loop)
            self._create_pipeline()
            try:
                from .command_handler import _schedule_audio_input_idle_pause

                # LocalAudioTransportParams starts with audio input enabled. Let
                # Pipecat consume its StartFrame and create the input queue/task
                # before applying the idle PTT power policy. Otherwise the first
                # PTT capture after launch must lazily initialize that task and
                # can lose the opening audio. Dictation appeared to "unlock" PTT
                # only because its activation performed the missing warm-up.
                _schedule_audio_input_idle_pause(
                    self,
                    "pipeline_start_warmup",
                    delay=0.75,
                )
            except Exception as e:
                self.logger.debug("Initial audio input power sync failed: %s", e)

            self._emit_stt_ready("pipeline_start")

            # Flush any process_text_input that arrived before the loop was ready (e.g. from web send-to-agent)
            pending = getattr(self, '_pending_text_inputs', None)
            if pending:
                self._pending_text_inputs = []
                for item in pending:
                    if isinstance(item, dict):
                        from .command_handler import _cmd_process_text_input

                        _cmd_process_text_input(self, item)
                        continue
                    if len(item) == 5:
                        text, is_telegram, uploaded_image_path, speaker_override, telegram_input_type = item
                    else:
                        text, is_telegram, uploaded_image_path, speaker_override = item
                        telegram_input_type = None
                    if text and hasattr(self, 'llm_service') and self.llm_service:
                        self.logger.debug("Processing pending text input: '%s...'", (text or "")[:50])
                        asyncio.create_task(self.llm_service.process_chat_input(text, is_telegram=is_telegram, uploaded_image_path=uploaded_image_path or None, speaker_enabled=speaker_override, telegram_input_type=telegram_input_type))
            
            # Handle SIGTERM for clean exit
            try:
                def handle_sigterm(*args):
                    raise KeyboardInterrupt()
                signal.signal(signal.SIGTERM, handle_sigterm)
            except (ValueError, RuntimeError):
                # Signal handlers may not work in all contexts
                pass
            
            # Run pipeline
            self.logger.info("Starting pipeline...")
            
            # Create a task to send welcome message after pipeline starts (only if enabled)
            async def send_welcome_after_start():
                # Check if welcome should be skipped (e.g., during reload)
                if self.skip_welcome:
                    self.logger.debug("Skipping welcome message (reload detected)")
                    return
                
                # Check if welcome/greet is enabled in settings (defaults to True)
                welcome_enabled = self.settings.get('welcome_greet_me', True)
                if not welcome_enabled:
                    self.logger.info("Welcome/Greet Me is disabled in settings - skipping welcome message")
                    return
                
                # Wait for StartFrame to reach the end of the pipeline. A fixed
                # delay races slow provider startup and sends TTS frames before
                # the service is ready.
                try:
                    await asyncio.wait_for(
                        self._pipeline_ready_event.wait(), timeout=20.0
                    )
                except asyncio.CancelledError:
                    self.logger.debug("Welcome message task cancelled during initialization wait")
                    raise  # Re-raise to properly handle cancellation
                except asyncio.TimeoutError:
                    self.logger.warning(
                        "Welcome message skipped because pipeline did not become ready"
                    )
                    return
                
                # Send welcome message directly to TTS, bypassing the pipeline frame queue.
                # Pushing frames from the LLM via push_frame() from a concurrent asyncio task
                # doesn't reliably flow through Pipecat's internal processor queues.
                # Instead, we call the LLM's send_welcome_message but redirect frame
                # delivery to the TTS's process_frame directly.
                try:
                    self.logger.info("Sending welcome message (pipeline ready)")
                    
                    if not self.llm_service or not self.tts_service:
                        self.logger.warning("Welcome message skipped - LLM or TTS service not available")
                        return
                    
                    from pipecat.frames.frames import TextFrame, LLMFullResponseStartFrame, LLMFullResponseEndFrame
                    from pipecat.processors.frame_processor import FrameDirection
                    
                    tts = self.tts_service
                    direction = FrameDirection.DOWNSTREAM
                    
                    # Use the LLM's _build_welcome_sentences which loads chat history
                    # and generates a conversation summary via the provider's API.
                    # We route frames directly to TTS (pipeline frame queue is unreliable
                    # for concurrent tasks).
                    welcome_sentences = await self.llm_service._build_welcome_sentences(
                        self.agent_name or "Heart"
                    )

                    # Wait for the startup splash video (or About chime) to finish before
                    # speaking the welcome greeting; if the user skips/closes the splash
                    # early, clear_about_audio() releases this loop immediately.
                    try:
                        from distr.core.about_audio import about_audio_remaining

                        rem = about_audio_remaining()
                        if rem > 0:
                            self.logger.info(
                                "Welcome greeting waiting %.2fs for startup splash audio to finish",
                                rem,
                            )
                        while rem > 0:
                            await asyncio.sleep(min(0.15, rem))
                            rem = about_audio_remaining()
                    except Exception:
                        pass

                    full_message = " ".join(welcome_sentences)
                    self.logger.info("AGENT_WELCOME_TTS_TEXT: %s", full_message)

                    # Same as _cmd_speak_text_directly: ensure Kokoro pushes audio to desktop even if
                    # another thread left telegram_request=True (welcome runs concurrently with pipeline).
                    cur = threading.current_thread()
                    prev_force_desktop = bool(getattr(cur, 'force_desktop_tts', False))
                    prev_tts_force = bool(getattr(tts, '_force_desktop_tts', False))
                    cur.force_desktop_tts = True
                    tts._force_desktop_tts = True
                    try:
                        await tts.process_frame(LLMFullResponseStartFrame(), direction)
                        if not (
                            getattr(self, '_welcome_task', None) and self._welcome_task.cancelled()
                        ) and not (hasattr(tts, '_cancelled') and tts._cancelled):
                            self.logger.info("AGENT_WELCOME_TTS_OUT: %s", full_message)
                            await tts.process_frame(TextFrame(text=full_message), direction)

                        await tts.process_frame(LLMFullResponseEndFrame(), direction)
                        if hasattr(tts, "_drain_speak_queue"):
                            await tts._drain_speak_queue()
                    finally:
                        cur.force_desktop_tts = prev_force_desktop
                        tts._force_desktop_tts = prev_tts_force
                    
                    # Persist clean text (without inline prosody tags) to LLM message history
                    # AND to the active orchestrator chat thread so the greeting is logged.
                    from distr.core.agent.services.tts.prosody import strip_prosody_tags

                    clean_greeting = strip_prosody_tags(full_message).strip()
                    if clean_greeting and hasattr(self.llm_service, '_messages'):
                        self.llm_service._messages.append(
                            {"role": "assistant", "content": clean_greeting}
                        )
                    if clean_greeting and getattr(self, 'chat_manager', None):
                        try:
                            greeting_chat_id = self.chat_manager.get_current_chat()
                            if greeting_chat_id:
                                row_id = self.chat_manager.add_assistant_message(
                                    int(greeting_chat_id),
                                    clean_greeting,
                                    is_final=False,
                                    as_standalone=True,
                                )
                                if getattr(self, 'event_queue', None):
                                    self.event_queue.put(
                                        (
                                            'chat_message_added',
                                            {
                                                'chat_id': int(greeting_chat_id),
                                                'role': 'assistant',
                                                'content': clean_greeting,
                                                'chat_row_id': row_id,
                                            },
                                        ),
                                        block=False,
                                    )
                        except Exception:
                            self.logger.debug("Could not persist startup greeting to chat history", exc_info=True)
                    
                    self.logger.info("Welcome message sent via direct TTS routing")
                    
                except asyncio.CancelledError:
                    # Task was cancelled (e.g., by process_text_input) — clean up TTS state
                    self.logger.info("Welcome message cancelled — sending LLMFullResponseEndFrame and tts_stopped")
                    try:
                        await tts.process_frame(LLMFullResponseEndFrame(), direction)
                    except Exception:
                        pass
                    # Ensure tts_stopped fires so the player window closes
                    if hasattr(self, 'event_queue') and self.event_queue:
                        try:
                            self.event_queue.put(('tts_stopped', {'duration': 0.0}), block=False)
                        except Exception:
                            pass
                    # Reset TTS cancelled flag so the next generation works
                    if hasattr(tts, "abort_pending_synthesis"):
                        tts.abort_pending_synthesis()
                    elif hasattr(tts, '_cancelled'):
                        tts._cancelled = False
                    if hasattr(tts, '_tts_session_active'):
                        tts._tts_session_active = False
                    if hasattr(tts, '_current_telegram_request'):
                        tts._current_telegram_request = False
                    raise  # Re-raise to properly handle cancellation
                except Exception as e:
                    self.logger.error(f"Error sending welcome message: {e}", exc_info=True)
            
            # Start welcome message task (runs concurrently with pipeline)
            self._welcome_task = asyncio.create_task(send_welcome_after_start())
            
            try:
                # Run pipeline (this blocks until pipeline stops)
                await self.runner.run(self.task)
            except (KeyboardInterrupt, asyncio.CancelledError):
                self.logger.info("Pipeline interrupted")
            except Exception as e:
                # Suppress RuntimeError about closed event loop during shutdown
                if "Event loop is closed" not in str(e) and "coroutine" not in str(e).lower():
                    self.logger.error(f"Pipeline error: {e}", exc_info=True)
            finally:
                self.running = False
                # Clean shutdown - stop transport first, then runner
                try:
                    if hasattr(self, 'transport') and self.transport:
                        # Stop the transport to close audio streams
                        if hasattr(self.transport, 'cleanup'):
                            try:
                                await self.transport.cleanup()
                            except (RuntimeError, asyncio.CancelledError):
                                # Suppress errors during shutdown
                                pass
                except (RuntimeError, asyncio.CancelledError, Exception) as e:
                    # Suppress errors during shutdown
                    if "Event loop is closed" not in str(e):
                        self.logger.debug(f"Error cleaning up transport: {e}")
                
                try:
                    if hasattr(self, 'runner') and self.runner:
                        try:
                            await self.runner.stop()
                        except (RuntimeError, asyncio.CancelledError):
                            # Suppress errors during shutdown
                            pass
                except (RuntimeError, asyncio.CancelledError, Exception) as e:
                    # Suppress errors during shutdown
                    if "Event loop is closed" not in str(e):
                        self.logger.debug(f"Error stopping runner: {e}")

                # Clean up STT service to prevent Metal crashes on exit
                try:
                    if hasattr(self, 'stt_service') and self.stt_service:
                        self.logger.debug("Cleaning up STT service on shutdown")
                        if hasattr(self.stt_service, 'cleanup'):
                            try:
                                self.stt_service.cleanup()
                            except Exception as cleanup_error:
                                # Log but don't crash - Metal cleanup may fail
                                self.logger.warning(f"STT cleanup error on shutdown (non-fatal): {cleanup_error}")
                        self.stt_service = None
                except Exception as e:
                    # Suppress all STT cleanup errors during shutdown
                    self.logger.debug(f"Error during STT cleanup on shutdown: {e}")

                # Cancel welcome task if still running
                try:
                    if self._welcome_task and not self._welcome_task.done():
                        self._welcome_task.cancel()
                        try:
                            await self._welcome_task
                        except (asyncio.CancelledError, RuntimeError):
                            pass
                except (RuntimeError, Exception):
                    pass
        except Exception as e:
            self.logger.error(f"Error in pipeline: {e}", exc_info=True)
            self.running = False
    
    def _command_worker(self):
        """Worker thread that processes commands from the main process"""
        while not self._stop_event.is_set():
            try:
                if self.command_queue:
                    try:
                        command, params = self.command_queue.get(timeout=COMMAND_POLL_TIMEOUT)
                        
                        # CRITICAL: Clear thread-local flags to prevent state leakage from previous commands
                        # This thread (Thread-1) is reused, so flags set in one command persist to the next if not cleared
                        try:
                            if hasattr(threading.current_thread(), 'telegram_request'):
                                del threading.current_thread().telegram_request
                            if hasattr(threading.current_thread(), 'telegram_file_sent'):
                                del threading.current_thread().telegram_file_sent
                        except Exception as e:
                            self.logger.error(f"Error clearing thread flags: {e}")
                            
                        self.logger.debug(f"[COMMAND WORKER] Received command: {command} with params: {params}")
                        if command == 'update_stt_model':
                            self.logger.debug(f"🎤 [COMMAND WORKER] Processing update_stt_model command: {params.get('transcription_model')}")
                        self._handle_command(command, params)
                    except Empty:
                        continue
                else:
                    time.sleep(0.1)
            except Exception as e:
                self.logger.error(f"Error processing command: {e}", exc_info=True)
    
    def _handle_command(self, command: str, params: Dict[str, Any]):
        """Handle commands from the main process."""
        from . import command_handler
        if not command_handler.dispatch(self, command, params):
            self.logger.warning(f"Unknown command: {command}")
    
    def _emit_agent_ready(self):
        """Send a one-shot 'agent_ready' event to the main process (best effort)."""
        if getattr(self, '_agent_ready_emitted', False):
            return
        queue = getattr(self, "event_queue", None)
        if not queue:
            return
        try:
            import os as _os
            import time as _time
            queue.put(("agent_ready", {"pid": _os.getpid(), "timestamp": _time.time()}), block=False)
            self._agent_ready_emitted = True
        except Exception:
            self.logger.debug("Could not emit agent_ready event", exc_info=True)

    def start(self):
        """Start the agent session"""
        if self.running:
            self.logger.warning("Session already running")
            return

        self.logger.debug("Starting agent session...")

        # Start command processing thread
        if self.command_queue:
            self._command_thread = threading.Thread(target=self._command_worker, daemon=True)
            self._command_thread.start()

        # Run pipeline in async context (like test_pipecat.py)
        try:
            asyncio.run(self._run_pipeline())
        except KeyboardInterrupt:
            self.logger.debug("Agent session interrupted")
        except Exception as e:
            self.logger.error(f"Error running agent session: {e}", exc_info=True)
        finally:
            self.running = False
            self.stop()

        self.logger.debug("Agent session started")
    
    def stop(self):
        """Stop the agent session and clean up resources"""
        # Prevent infinite recursion
        if hasattr(self, '_stopping') and self._stopping:
            return
        self._stopping = True
        
        self.logger.debug("Stopping agent session...")
        self.running = False
        
        # Signal stop event
        if hasattr(self, '_stop_event'):
            self._stop_event.set()
        
        # Stop transport to prevent audio callbacks from using closed event loop
        try:
            if hasattr(self, 'transport') and self.transport:
                # Transport cleanup will be handled in _run_pipeline finally block
                pass
        except Exception as e:
            self.logger.debug(f"Error stopping transport: {e}")
        
        # Join command thread
        if hasattr(self, '_command_thread') and self._command_thread and self._command_thread.is_alive():
            try:
                self._command_thread.join(timeout=1.0)
            except Exception as e:
                self.logger.debug(f"Error joining command thread: {e}")
        
        self.logger.debug("Agent session stopped")
    
    def reload(self):
        """Reload configuration from settings"""
        if self.command_queue:
            self.command_queue.put(('reload', {}))
        else:
            self.config = self._load_config()
            self._reload_event.set()
