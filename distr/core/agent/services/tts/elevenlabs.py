import asyncio
import logging
import re
import numpy as np
import io
import time

from distr.core.agent.libs import (
    PIPECAT_AVAILABLE, TTSService,
    TextFrame, LLMFullResponseStartFrame, LLMFullResponseEndFrame, TTSStartedFrame, TTSStoppedFrame, ErrorFrame, StartFrame, EndFrame, CancelFrame, InterruptionFrame, UserStartedSpeakingFrame, UserStoppedSpeakingFrame, AudioRawFrame, OutputAudioRawFrame,
    ElevenLabs, ELEVENLABS_AVAILABLE,
    sf, SOUNDFILE_AVAILABLE,
    AudioSegment, PYDUB_AVAILABLE
)
from distr.core.agent.services.llm.text_utils import clean_text_for_tts
from distr.core.agent.services.tts.elevenlabs_config import (
    ELEVENLABS_DIALOGUE_MODELS,
    is_elevenlabs_v3_compatibility_error,
    resolve_elevenlabs_tts_model,
)
from distr.core.agent.services.tts.sentence_split import (
    extract_complete_sentences,
    tts_chunk_has_enough_weight,
)
from distr.core.agent.services.tts.tts_pipeline_mixin import TTSPipelineMixin

logger = logging.getLogger(__name__)

_STREAM_EOF = object()
_ELEVENLABS_PCM_SAMPLE_RATE = 24000
_ELEVENLABS_PCM_FRAME_BYTES = 960  # 20 ms, mono signed 16-bit PCM at 24 kHz
_ELEVENLABS_STREAM_FALLBACK_MODEL = "eleven_flash_v2_5"
_ELEVENLABS_STREAM_TIMEOUT_SECONDS = 15


def _next_stream_chunk(stream):
    """Advance a blocking SDK iterator without leaking StopIteration to asyncio."""
    try:
        return next(stream)
    except StopIteration:
        return _STREAM_EOF


def _v3_stability(value: float) -> float:
    """Map the continuous UI control to Eleven v3's supported stability modes."""
    return min((0.0, 0.5, 1.0), key=lambda candidate: abs(candidate - value))


def _elevenlabs_clean_error(error):
    """Return (kind, message) without provider headers or trace dumps."""
    error_str = str(error)
    error_lower = error_str.lower()
    body = getattr(error, "body", None)
    status_code = getattr(error, "status_code", None)
    detail = body.get("detail") if isinstance(body, dict) else None
    provider_status = detail.get("status") if isinstance(detail, dict) else None
    provider_message = detail.get("message") if isinstance(detail, dict) else None

    if provider_status == "quota_exceeded" or "quota_exceeded" in error_lower or ("quota" in error_lower and "exceeded" in error_lower):
        return (
            "quota_exceeded",
            provider_message or "ElevenLabs quota exceeded. Switch to another TTS provider or add ElevenLabs credits.",
        )
    if status_code == 429 or "rate limit" in error_lower or "too many requests" in error_lower:
        return (
            "rate_limited",
            "ElevenLabs is rate limiting requests. Please wait a moment or switch to another TTS provider.",
        )
    if status_code in (401, 403) or "unauthorized" in error_lower or "forbidden" in error_lower:
        return (
            "auth_failed",
            "ElevenLabs rejected the request. Check the ElevenLabs API key and billing status.",
        )
    return ("unknown", "ElevenLabs TTS failed. Please try again or switch to another TTS provider.")


class ElevenLabsTTSService(TTSPipelineMixin, TTSService):
    """ElevenLabs-based TTS service using Pipecat"""
    
    def __init__(self, api_key: str, voice_id: str, voice_name: str = None, stt_service=None, playback_speed: float = 1.0, event_queue=None, speech_volume: int = 100, stability: float = 0.5, similarity_boost: float = 0.6, style: float = 0.25, use_speaker_boost: bool = True, on_quota_exceeded=None, model_id: str = None, **kwargs):
        if not PIPECAT_AVAILABLE:
            raise ImportError("Pipecat is required for ElevenLabsTTSService")
        if not ELEVENLABS_AVAILABLE:
            raise ImportError("elevenlabs library is required for ElevenLabsTTSService")
        if not SOUNDFILE_AVAILABLE and not PYDUB_AVAILABLE:
            raise ImportError("soundfile or pydub is required for ElevenLabsTTSService")
        
        # Initialize TTSService
        super().__init__(**kwargs)
        
        self._on_quota_exceeded = on_quota_exceeded  # Callback returning fallback TTS (e.g. Kokoro) when quota exceeded
        self.client = ElevenLabs(api_key=api_key)
        self.voice_id = voice_id
        self.voice_name = voice_name or voice_id
        self.model_id = resolve_elevenlabs_tts_model(model_id)
        self.playback_speed = playback_speed
        self._text_buffer = ""
        self._frame_id_counter = 10000
        self._stt_service = stt_service
        self._cancelled = False
        self._volume_in_run_tts = True
        self._init_tts_pipeline_state()
        self._is_hands_free = False  # Track hands-free mode state
        self._ptt_active = False  # Track PTT state
        self.event_queue = event_queue  # Queue to send events back to main process
        self._tts_session_active = False  # Track if we're in an active TTS session (between LLMFullResponseStartFrame and LLMFullResponseEndFrame)
        self._llm_response_started_at = 0  # Timestamp of last LLMFullResponseStartFrame; used to ignore stale InterruptionFrames
        self._total_audio_duration = 0.0
        self._tts_started_emitted = False  # Track if we've emitted tts_started for this session  # Accumulate total audio duration for the entire response
        self._processed_sentences = set()  # Track processed sentences (normalized text) to prevent duplicates
        self._sentence_batch_hold = []
        # Convert speech_volume (0-100) to multiplier (0.0-1.0)
        self._speech_volume = max(0.0, min(1.0, speech_volume / 100.0))
        # ElevenLabs voice_settings (0-1; updated live via set_elevenlabs_voice_settings)
        self._stability = max(0.0, min(1.0, stability))
        self._similarity_boost = max(0.0, min(1.0, similarity_boost))
        self._style = max(0.0, min(1.0, style))
        self._use_speaker_boost = bool(use_speaker_boost)
        
        logger.info(f"ElevenLabsTTSService initialized with voice: {self.voice_name} (ID: {self.voice_id}), volume: {speech_volume}%, stability: {self._stability}, similarity: {self._similarity_boost}, style: {self._style}, speaker_boost: {self._use_speaker_boost}")
    
    def set_playback_speed(self, speed: float):
        """Update playback speed in real-time"""
        self.playback_speed = speed
        logger.debug(f"ElevenLabs TTS playback speed updated to {speed:.1f}x")
    
    def set_speech_volume(self, volume: int):
        """Update speech volume in real-time (0-100)"""
        # Convert volume (0-100) to multiplier (0.0-1.0)
        self._speech_volume = max(0.0, min(1.0, volume / 100.0))
        logger.debug(f"ElevenLabs TTS speech volume updated to {volume}% (multiplier: {self._speech_volume:.2f})")
    
    def set_hands_free(self, enabled: bool):
        """Set hands-free mode state - affects how CancelFrame/InterruptionFrame are handled"""
        self._is_hands_free = enabled
        logger.debug(f"TTS hands-free mode: {enabled}")
    
    def set_ptt_active(self, active: bool):
        """
        Set PTT state.
        """
        self._ptt_active = active
        logger.debug(f"TTS: set_ptt_active(active={active})")

    def set_elevenlabs_voice_settings(self, stability: float = None, similarity_boost: float = None, style: float = None, use_speaker_boost: bool = None):
        """Update ElevenLabs voice_settings in real time (0-1 for floats). Omitted args are left unchanged."""
        if stability is not None:
            self._stability = max(0.0, min(1.0, stability))
        if similarity_boost is not None:
            self._similarity_boost = max(0.0, min(1.0, similarity_boost))
        if style is not None:
            self._style = max(0.0, min(1.0, style))
        if use_speaker_boost is not None:
            self._use_speaker_boost = bool(use_speaker_boost)
        logger.debug(f"ElevenLabs voice_settings updated: stability={self._stability}, similarity_boost={self._similarity_boost}, style={self._style}, use_speaker_boost={self._use_speaker_boost}")

    def _extract_complete_sentences(self, text: str):
        """Extract complete sentences from text buffer."""
        return extract_complete_sentences(text)

    @staticmethod
    def _sanitize_for_elevenlabs(text: str) -> str:
        """Final sanitization pass before sending text to the ElevenLabs API.

        ElevenLabs interprets ``<`` / ``>`` as SSML markup even in plain-text
        mode, and bare ``&`` triggers HTML-entity parsing.  Either can produce
        the characteristic elongated "aaaaahhhhh" artifact when the model
        encounters a malformed tag or entity.  Strip horizontal rules and
        ensure there is at least one speakable character.
        """
        if not text:
            return ""
        text = clean_text_for_tts(text, strip_whitespace=False, spoken_prose=True)
        # Replace angle brackets that could be parsed as SSML
        text = text.replace("<", "(").replace(">", ")")
        # Avoid HTML entity mis-parsing
        text = re.sub(r"&(?=[a-zA-Z#])", "and ", text)
        # Strip markdown horizontal rules (---/===/~~~) that survive earlier cleaning
        text = re.sub(r"^[\-=~]{2,}\s*$", "", text, flags=re.MULTILINE)
        # Collapse excess whitespace left by the above replacements
        text = re.sub(r"\n{3,}", "\n\n", text)
        text = text.strip()
        return text

    def _generate_audio(self, text: str):
        """Generate audio from text using ElevenLabs API with retry logic for transient errors"""
        text = self._sanitize_for_elevenlabs(text)
        # Skip the API call entirely if there's nothing speakable left.
        if not text or not re.search(r"[a-zA-Z0-9]", text):
            return None, 0
        # Avoid synthesizing tiny low-signal fragments ("g.", "...", single token leftovers)
        # which are a common source of elongated/glitchy artifacts.
        alnum_chars = re.sub(r"[^a-zA-Z0-9]", "", text)
        if len(alnum_chars) < 3:
            return None, 0
        max_retries = 2
        retry_delay = 0.5
        
        for attempt in range(max_retries + 1):
            try:
                # Keep provider synthesis neutral; playback speed is applied once
                # in the transport so we do not time-stretch already-sped audio.
                # Generate audio using text_to_speech.convert
                api_speed = 1.0
                audio_stream = self.client.text_to_speech.convert(
                    text=text,
                    voice_id=self.voice_id,
                    model_id=resolve_elevenlabs_tts_model(
                        getattr(self, "model_id", None)
                    ),
                    output_format="mp3_44100_128",
                    voice_settings={
                        "stability": self._stability,
                        "similarity_boost": self._similarity_boost,
                        "style": self._style,
                        "use_speaker_boost": self._use_speaker_boost,
                        "speed": api_speed
                    }
                )
                
                # Collect all audio chunks into bytes
                audio_bytes = b""
                for chunk in audio_stream:
                    audio_bytes += chunk
                
                # Convert MP3 bytes to numpy array
                # Prefer pydub for MP3 files as soundfile doesn't support MP3 properly
                if PYDUB_AVAILABLE:
                    # Use pydub to read from bytes (better MP3 support)
                    audio_segment = AudioSegment.from_mp3(io.BytesIO(audio_bytes))
                    # Convert to mono if stereo
                    if audio_segment.channels > 1:
                        audio_segment = audio_segment.set_channels(1)
                    # Get sample rate
                    sample_rate = audio_segment.frame_rate
                    # Convert to numpy array and normalize to [-1, 1]
                    audio_data = np.array(audio_segment.get_array_of_samples(), dtype=np.float32)
                    audio_data = audio_data / 32768.0  # Normalize from int16 range
                elif SOUNDFILE_AVAILABLE:
                    # Try soundfile as fallback (may not work for MP3)
                    try:
                        # Don't specify format parameter - let soundfile auto-detect
                        # But this will likely fail for MP3
                        audio_data, sample_rate = sf.read(io.BytesIO(audio_bytes))
                    except (TypeError, RuntimeError, Exception) as e:
                        logger.error(f"soundfile cannot read MP3: {e}. Please install pydub for MP3 support.")
                        raise ImportError("soundfile cannot read MP3 files. Please install pydub: pip install pydub")
                else:
                    raise ImportError("Neither soundfile nor pydub is available. Please install pydub: pip install pydub")
                
                # Convert to mono if stereo
                if audio_data.ndim > 1:
                    audio_data = np.mean(audio_data, axis=1)
                
                # Ensure float32 and normalize to [-1, 1] range
                if audio_data.dtype != np.float32:
                    if audio_data.dtype == np.int16:
                        audio_data = audio_data.astype(np.float32) / 32768.0
                    elif audio_data.dtype == np.int32:
                        audio_data = audio_data.astype(np.float32) / 2147483648.0
                    else:
                        audio_data = audio_data.astype(np.float32)
                
                return audio_data, sample_rate
                
            except Exception as e:
                error_kind, user_message = _elevenlabs_clean_error(e)

                if error_kind == "quota_exceeded":
                    logger.warning("ElevenLabs quota exceeded: %s", user_message)
                    # Emit user-friendly error message via event queue
                    if self.event_queue:
                        try:
                            self.event_queue.put(('tts_error', {
                                'provider': 'ElevenLabs',
                                'error_type': 'quota_exceeded',
                                'message': user_message
                            }), block=False)
                        except Exception:
                            pass
                    # Raise a more specific exception - don't retry quota errors
                    raise ValueError(user_message)

                if error_kind in ("rate_limited", "auth_failed"):
                    logger.warning("ElevenLabs TTS unavailable: %s", user_message)
                    if self.event_queue:
                        try:
                            self.event_queue.put(('tts_error', {
                                'provider': 'ElevenLabs',
                                'error_type': error_kind,
                                'message': user_message,
                            }), block=False)
                        except Exception:
                            pass
                    raise ValueError(user_message)
                
                # Check if this is a retryable error (transient network/API issues)
                is_retryable = False
                error_str = str(e)
                error_str_lower = error_str.lower()
                
                # Retry on: network errors, rate limits (429), server errors (5xx), timeout errors
                if any(keyword in error_str_lower for keyword in ['timeout', 'connection', 'network', 'rate limit', '429', '500', '502', '503', '504']):
                    is_retryable = True
                elif hasattr(e, 'status_code'):
                    # Retry on 429 (rate limit) and 5xx (server errors)
                    if e.status_code == 429 or (500 <= e.status_code < 600):
                        is_retryable = True
                
                if is_retryable and attempt < max_retries:
                    logger.warning(f"ElevenLabs API error (attempt {attempt + 1}/{max_retries + 1}): {e}. Retrying in {retry_delay}s...")
                    time.sleep(retry_delay)
                    retry_delay *= 2  # Exponential backoff
                    continue
                else:
                    # Not retryable or out of retries
                    logger.error(f"Error generating ElevenLabs audio (attempt {attempt + 1}/{max_retries + 1}): {e}", exc_info=True)
                    raise

    def _open_pcm_stream(self, text: str, model_id: str):
        """Open the provider's blocking PCM stream for one utterance."""
        if model_id in ELEVENLABS_DIALOGUE_MODELS:
            try:
                from elevenlabs.types import DialogueInput, ModelSettingsResponseModel

                inputs = [DialogueInput(text=text, voice_id=self.voice_id)]
                settings = ModelSettingsResponseModel(
                    stability=_v3_stability(self._stability)
                )
            except ImportError:
                # Keeps the optional-dependency test path lightweight. The installed
                # ElevenLabs SDK uses the typed objects above in production.
                inputs = [{"text": text, "voice_id": self.voice_id}]
                settings = {"stability": _v3_stability(self._stability)}

            return self.client.text_to_dialogue.stream(
                inputs=inputs,
                model_id=model_id,
                output_format="pcm_24000",
                settings=settings,
                request_options={
                    "timeout_in_seconds": _ELEVENLABS_STREAM_TIMEOUT_SECONDS,
                    "max_retries": 0,
                },
            )

        stream_kwargs = {
            "text": text,
            "voice_id": self.voice_id,
            "model_id": model_id,
            "output_format": "pcm_24000",
            "voice_settings": {
                "stability": self._stability,
                "similarity_boost": self._similarity_boost,
                "style": self._style,
                "use_speaker_boost": self._use_speaker_boost,
                "speed": 1.0,
            },
            "request_options": {
                "timeout_in_seconds": _ELEVENLABS_STREAM_TIMEOUT_SECONDS,
                "max_retries": 0,
            },
        }
        try:
            from distr.core.agent.language_detect import get_active_turn_language

            turn_lang = get_active_turn_language()
            if turn_lang and model_id in ("eleven_flash_v2_5", "eleven_turbo_v2_5"):
                stream_kwargs["language_code"] = turn_lang
        except Exception:
            pass
        return self.client.text_to_speech.stream(**stream_kwargs)

    def _pcm_frame(self, audio: bytes):
        """Apply the configured volume once and wrap provider PCM for Pipecat."""
        if self._speech_volume != 1.0:
            samples = np.frombuffer(audio, dtype="<i2").astype(np.float32)
            samples = np.clip(samples * self._speech_volume, -32768, 32767)
            audio = samples.astype("<i2").tobytes()

        FrameClass = OutputAudioRawFrame if OutputAudioRawFrame else AudioRawFrame
        frame = FrameClass(
            audio=audio,
            sample_rate=_ELEVENLABS_PCM_SAMPLE_RATE,
            num_channels=1,
        )
        if not hasattr(frame, "id") or frame.id is None:
            frame.id = self._frame_id_counter
            self._frame_id_counter += 1
        if not hasattr(frame, "transport_destination"):
            frame.transport_destination = None
        if not hasattr(frame, "pts"):
            frame.pts = None
        return frame

    def _emit_tts_started_event(self):
        if not self._tts_session_active or self._tts_started_emitted:
            return
        self._tts_started_emitted = True
        if self.event_queue:
            try:
                self.event_queue.put(
                    ("tts_started", {"source": "direct_desktop"}), block=False
                )
            except Exception:
                pass

    async def run_tts(self, text: str):
        """Stream provider PCM into the audio pipeline as it arrives."""
        if self._cancelled:
            logger.debug("TTS: run_tts() called but cancelled - returning")
            return

        # Delegate to Kokoro when quota fallback is active (pipeline swap may fail, so we delegate in-process)
        fallback = getattr(self, '_fallback_tts', None)
        if fallback and fallback is not self:
            logger.debug("TTS: Delegating to Kokoro fallback (quota exceeded)")
            if hasattr(fallback, '_cancelled'):
                fallback._cancelled = self._cancelled
            if hasattr(fallback, '_is_hands_free'):
                fallback._is_hands_free = self._is_hands_free
            yield TTSStartedFrame()
            async for frame in fallback.run_tts(text):
                if isinstance(frame, TTSStartedFrame):
                    continue
                yield frame
            return

        yield TTSStartedFrame()
        
        # Check again after yielding start frame
        if self._cancelled:
            return
        
        audio_duration_seconds = 0.0
        stream = None
        emitted_audio = False
        received_audio = False
        generated_audio_bytes = 0
        loop = None

        try:
            text = self._sanitize_for_elevenlabs(text)
            if not text or len(re.sub(r"[^a-zA-Z0-9]", "", text)) < 3:
                yield TTSStoppedFrame()
                return

            loop = asyncio.get_running_loop()
            requested_model = resolve_elevenlabs_tts_model(
                getattr(self, "model_id", None)
            )
            active_model = requested_model
            did_fallback = False
            pending = b""

            while not self._cancelled:
                try:
                    if stream is None:
                        stream = await loop.run_in_executor(
                            None, lambda: self._open_pcm_stream(text, active_model)
                        )
                    chunk = await loop.run_in_executor(
                        None, _next_stream_chunk, stream
                    )
                except Exception as exc:
                    error_kind, user_message = _elevenlabs_clean_error(exc)
                    can_fallback = (
                        requested_model in ELEVENLABS_DIALOGUE_MODELS
                        and not emitted_audio
                        and not received_audio
                        and not did_fallback
                        and is_elevenlabs_v3_compatibility_error(exc)
                    )
                    if not can_fallback:
                        if error_kind != "unknown":
                            if self.event_queue:
                                try:
                                    self.event_queue.put(
                                        (
                                            "tts_error",
                                            {
                                                "provider": "ElevenLabs",
                                                "error_type": error_kind,
                                                "message": user_message,
                                            },
                                        ),
                                        block=False,
                                    )
                                except Exception:
                                    pass
                            raise ValueError(user_message) from None
                        raise
                    logger.warning(
                        "ElevenLabs %s stream was unavailable before audio; "
                        "retrying this utterance with %s",
                        requested_model,
                        _ELEVENLABS_STREAM_FALLBACK_MODEL,
                    )
                    close = getattr(stream, "close", None)
                    if close:
                        await loop.run_in_executor(None, close)
                    stream = None
                    active_model = _ELEVENLABS_STREAM_FALLBACK_MODEL
                    did_fallback = True
                    pending = b""
                    continue

                if chunk is _STREAM_EOF:
                    break
                if self._cancelled:
                    break
                if not chunk:
                    continue

                received_audio = True
                pending += bytes(chunk)
                while len(pending) >= _ELEVENLABS_PCM_FRAME_BYTES:
                    frame_bytes = pending[:_ELEVENLABS_PCM_FRAME_BYTES]
                    pending = pending[_ELEVENLABS_PCM_FRAME_BYTES:]
                    self._emit_tts_started_event()
                    emitted_audio = True
                    generated_audio_bytes += len(frame_bytes)
                    yield self._pcm_frame(frame_bytes)
                    if self._cancelled:
                        break

            # PCM samples are two bytes. Emit a final partial frame only when it
            # contains complete samples; retain/drop a provider's odd trailing byte.
            if not self._cancelled and pending:
                aligned = pending[: len(pending) - (len(pending) % 2)]
                if aligned:
                    self._emit_tts_started_event()
                    emitted_audio = True
                    generated_audio_bytes += len(aligned)
                    yield self._pcm_frame(aligned)

            audio_duration_seconds = (
                generated_audio_bytes / 2 / _ELEVENLABS_PCM_SAMPLE_RATE
            )
        except ValueError as e:
            # Handle quota exceeded and other user-friendly errors
            error_str = str(e)
            if 'quota exceeded' in error_str.lower():
                logger.warning("ElevenLabs TTS quota exceeded: %s", error_str)
                # Fallback to Kokoro when callback is provided (avoids looping on repeated failures)
                if self._on_quota_exceeded:
                    try:
                        fallback_tts = self._on_quota_exceeded()
                        if fallback_tts and fallback_tts is not self:
                            logger.debug("ElevenLabs quota exceeded: falling back to Kokoro for this text")
                            spoken_prefix = ""
                            try:
                                from distr.core.provider_alerts import notify_provider_issue

                                alert = notify_provider_issue(
                                    provider="elevenlabs",
                                    error_text=error_str,
                                    role="tts",
                                    fallback_to="Kokoro",
                                )
                                spoken_prefix = f"{alert.spoken_text} " if alert.spoken_text else ""
                            except Exception:
                                pass
                            # Set delegation so subsequent sentences use Kokoro without re-calling ElevenLabs
                            self._fallback_tts = fallback_tts
                            # Propagate cancellation/hands-free state to fallback
                            if hasattr(fallback_tts, '_cancelled'):
                                fallback_tts._cancelled = self._cancelled
                            if hasattr(fallback_tts, '_is_hands_free'):
                                fallback_tts._is_hands_free = self._is_hands_free
                            async for frame in fallback_tts.run_tts(f"{spoken_prefix}{text}"):
                                if isinstance(frame, TTSStartedFrame):
                                    continue  # Already yielded at start of run_tts
                                yield frame
                            return
                    except Exception as fb_err:
                        logger.warning(f"Quota fallback to Kokoro failed: {fb_err}")
            yield ErrorFrame(error=error_str)
            audio_duration_seconds = 0
        except Exception as e:
            _, user_message = _elevenlabs_clean_error(e)
            logger.error("ElevenLabs streaming failed: %s", user_message)
            yield ErrorFrame(error=user_message)
            audio_duration_seconds = 0
        finally:
            close = getattr(stream, "close", None)
            if close:
                try:
                    if loop is not None:
                        await loop.run_in_executor(None, close)
                    else:
                        close()
                except Exception:
                    pass

        yield TTSStoppedFrame()
        self._total_audio_duration += audio_duration_seconds

    async def process_frame(self, frame, direction):
        """Process TextFrame frames and generate audio"""
        
        frame_type = type(frame).__name__
        if frame_type == 'TextFrame':
            logger.debug(f"TTS: TextFrame: '{frame.text[:60]}' (buf={len(self._text_buffer)}, cancelled={self._cancelled})")
        elif frame_type == 'InterruptionFrame':
            logger.debug(f"TTS: InterruptionFrame (hands_free={self._is_hands_free})")
        elif frame_type not in ['AudioRawFrame', 'InputAudioRawFrame', 'UserSpeakingFrame']:
            logger.debug(f"TTS: Frame: {frame_type}")
        
        if isinstance(frame, StartFrame):
            logger.debug(f"TTS: StartFrame received")
        
        # CancelFrame handling:
        # - Hands-free mode: Pass through (needed for proper interruption)
        # - Push-to-talk mode: STOP here (transport breaks if it receives these)
        if isinstance(frame, CancelFrame):
            if self.is_stale_interrupt_frame():
                logger.debug("TTS: Ignoring stale CancelFrame (from pre-send interrupt)")
                return
            self.abort_pending_synthesis()
            logger.warning(f"TTS: CancelFrame received - cancelling TTS (hands_free={self._is_hands_free}, ptt_active={self._ptt_active})")
            
            # Only pass CancelFrame through in hands-free mode
            if self._is_hands_free:
                logger.debug("TTS: Passing CancelFrame through (hands-free mode)")
                await self.push_frame(frame, direction)
            return
        
        # Handle InterruptionFrame - KILLS AUDIO IMMEDIATELY
        # InterruptionFrame always interrupts, regardless of mode.
        if isinstance(frame, InterruptionFrame):
            if self.is_stale_interrupt_frame():
                logger.debug(
                    "TTS: Ignoring stale InterruptionFrame (%.0fms since LLMFullResponseStartFrame - from pre-send interrupt)",
                    (time.monotonic() - self._llm_response_started_at) * 1000,
                )
                return
            logger.debug("TTS: InterruptionFrame received - stopping playback")
            self.abort_pending_synthesis()
            
            # Emit tts_stopped on interrupt to close player
            if self._tts_session_active:
                self._tts_session_active = False
                self._total_audio_duration = 0.0
                self._tts_started_emitted = False
            
            if self.event_queue:
                try:
                    self.event_queue.put(('tts_stopped', {'duration': 0.0}), block=False)
                except Exception as e:
                    logger.debug(f"Could not emit tts_stopped event (non-blocking): {e}")
            
            # Pass InterruptionFrame through to transport
            await self.push_frame(frame, direction)
            return
        
        # Only pass it through in hands-free mode
        if isinstance(frame, UserStartedSpeakingFrame):
            if self._is_hands_free:
                await self.push_frame(frame, direction)
            return

        if isinstance(frame, UserStoppedSpeakingFrame):
            # NOTE: Do NOT reset _cancelled here - only reset on LLMFullResponseStartFrame
            logger.debug("TTS: User stopped speaking - NOT resetting cancelled state (will reset on new LLM response)")
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, TextFrame):
            logger.debug(f"TTS: Received TextFrame: '{frame.text[:100]}...' (buffer_len={len(self._text_buffer)}, cancelled={self._cancelled}, ptt_active={self._ptt_active})")
            
            # CRITICAL: If cancelled (e.g., by CancelFrame from PTT), DROP all TextFrames
            # Do NOT reset cancelled state - only LLMFullResponseStartFrame should do that
            if not self.maybe_clear_stale_cancelled_for_text():
                logger.debug("TTS: TextFrame dropped - TTS is cancelled, not processing")
                return
            
            # Accumulate cleaned text and process incrementally. Live deltas can
            # arrive with partial markdown/XML/tool residue; ElevenLabs is
            # especially sensitive to SSML-like fragments and filler such as
            # "ahhhh", which can become elongated vocal artifacts.
            cleaned_text = clean_text_for_tts(frame.text, strip_whitespace=False, spoken_prose=True)
            if not cleaned_text:
                logger.debug("TTS: TextFrame dropped after ElevenLabs live cleaning")
                return
            self._text_buffer += cleaned_text
            
            # CRITICAL: Check cancellation before extracting sentences
            # This prevents processing new sentences if we're already cancelled
            if self._cancelled:
                logger.warning("TTS: Cancelled before extracting sentences - clearing buffer and dropping TextFrame")
                self._text_buffer = ""
                return
            
            # Extract complete sentences and process them immediately
            sentences, remaining = self._extract_complete_sentences(self._text_buffer)
            self._text_buffer = remaining
            
            if sentences:
                logger.debug(f"TTS: Processing {len(sentences)} sentence(s) from TextFrame")
                for sentence in sentences:
                    # CRITICAL: Check cancellation before processing each sentence
                    # This ensures we stop immediately if cancelled during sentence processing
                    if self._cancelled:
                        logger.warning(f"TTS: Cancelled before processing sentence '{sentence[:50]}...' - stopping sentence loop")
                        # Clear remaining buffer since we're cancelling
                        self._text_buffer = ""
                        break
                    
                    # CRITICAL: Prevent duplicate processing of the same sentence
                    normalized_sentence = sentence.strip().lower()
                    if normalized_sentence in self._processed_sentences:
                        logger.debug(f"TTS: Skipping duplicate sentence: '{sentence[:30]}...'")
                        continue
                    
                    # Only skip when current is SUBSET of processed (redundant). Do NOT skip when
                    # processed is subset of current - that drops longer sentences (streaming).
                    is_duplicate = False
                    if len(normalized_sentence) > 20:
                        for processed in self._processed_sentences:
                            if len(processed) > 20:
                                if normalized_sentence in processed:
                                    logger.debug(f"TTS: Skipping duplicate (subset): '{sentence[:30]}...'")
                                    is_duplicate = True
                                    break
                    
                    if is_duplicate:
                        continue
                    
                    # Mark sentence as processed and limit set size to prevent memory growth
                    self._processed_sentences.add(normalized_sentence)
                    if len(self._processed_sentences) > 100:
                        self._processed_sentences = set(list(self._processed_sentences)[-50:])
                    
                    hold = getattr(self, "_sentence_batch_hold", []) or []
                    hold.append(sentence)
                    if tts_chunk_has_enough_weight(hold):
                        chunk = " ".join(hold)
                        self._sentence_batch_hold = []
                        logger.debug(f"TTS: Synthesizing chunk: '{chunk[:60]}'")
                        await self._enqueue_sentence(chunk, direction)
                    else:
                        self._sentence_batch_hold = hold
            else:
                logger.debug(f"TTS: No complete sentences yet, buffering (buffer: '{self._text_buffer[:50]}...')")
            
            # CRITICAL: Do NOT push TextFrame through - TTS services consume TextFrames and generate audio
            # Pushing TextFrames through would cause them to be processed again downstream, leading to repetition
            # TextFrames are consumed here and converted to AudioRawFrames, which are what get pushed downstream
            return
        
        if isinstance(frame, LLMFullResponseStartFrame):
            logger.debug("TTS: LLMFullResponseStartFrame - resetting TTS state for new response")
            self._llm_response_started_at = time.monotonic()
            self.reset_tts_response_start()
            
            # Start new TTS session - reset duration accumulator and mark session as active
            self._tts_session_active = True
            self._total_audio_duration = 0.0
            self._tts_started_emitted = False  # Reset flag - will emit when first audio frame is yielded
            
            # DON'T emit tts_started here - wait until we actually start playing audio
            # This prevents opening the player before audio actually plays
            
            await self.push_frame(frame, direction)
            return
            
        elif isinstance(frame, LLMFullResponseEndFrame):
            self._llm_response_started_at = 0  # Reset so future InterruptionFrames are not treated as stale
            logger.debug(f"TTS: LLMFullResponseEndFrame received - processing remaining buffer: '{self._text_buffer[:50]}...'")
            # Process any remaining text
            if self._text_buffer.strip() and not self._cancelled:
                text = self._text_buffer.strip()
                self._text_buffer = ""
                hold = getattr(self, "_sentence_batch_hold", []) or []
                if hold:
                    text = " ".join(hold + [text])
                    self._sentence_batch_hold = []
                logger.debug(f"TTS: Enqueueing remaining text: '{text[:50]}...'")
                await self._enqueue_sentence(text, direction)
            elif getattr(self, "_sentence_batch_hold", None) and not self._cancelled:
                hold = getattr(self, "_sentence_batch_hold", []) or []
                self._sentence_batch_hold = []
                logger.debug("TTS: Enqueueing held short sentence chunk: '%s...'", " ".join(hold)[:50])
                await self._enqueue_sentence(" ".join(hold), direction)
            else:
                logger.debug("TTS: No remaining text to process (buffer empty or cancelled)")

            if not self._cancelled:
                await self._drain_speak_queue()
            
            # End TTS session - emit stop event with total accumulated duration
            if self._tts_session_active:
                total_duration = self._total_audio_duration
                self._tts_session_active = False
                self._total_audio_duration = 0.0
                
                # Emit TTS stopped event to main process with total audio duration
                # The GUI will wait for this duration before hiding the player window
                if self.event_queue:
                    try:
                        self.event_queue.put(('tts_stopped', {'duration': total_duration}), block=False)
                        logger.debug(f"TTS: Sent tts_stopped event to main process (total duration: {total_duration:.2f}s)")
                    except Exception as e:
                        logger.debug(f"Could not emit tts_stopped event (non-blocking): {e}")
            
            await self.push_frame(frame, direction)
            return
        
        # Pass through any other frames
        # IMPORTANT: We must NOT pass TextFrame to super() if we handled it, 
        # otherwise base TTSService might also try to process it (causing double speech).
        # But we MUST pass other frames (like StartFrame, EndFrame) so FrameProcessor logic works.
        
        if not isinstance(frame, TextFrame):
            await super().process_frame(frame, direction)
            
            # Propagate system frames
            # NOTE: CancelFrame and InterruptionFrame are handled above with context-aware logic
            # (passed through in hands-free mode, stopped in push-to-talk mode)
            if isinstance(frame, (StartFrame, EndFrame)):
                if isinstance(frame, StartFrame):
                    logger.debug(f"TTS: Processed StartFrame (super called). New _started={getattr(self, '_FrameProcessor__started', 'UNKNOWN')}")
                    logger.debug(f"TTS: Pushing StartFrame downstream. Direction: {direction}")
                await self.push_frame(frame, direction)
    
    def get_sample_rate(self) -> int:
        """Return the native sample rate used by the ElevenLabs PCM stream."""
        return _ELEVENLABS_PCM_SAMPLE_RATE
