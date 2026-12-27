"""Shared Pipecat TTS pipeline base for cloud HTTP TTS services (Fish Audio, Pixazo)."""

from __future__ import annotations

import asyncio
import logging
import time

import numpy as np

from distr.core.agent.libs import (
    AudioRawFrame,
    CancelFrame,
    EndFrame,
    ErrorFrame,
    InterruptionFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    OutputAudioRawFrame,
    StartFrame,
    TTSService,
    TTSStartedFrame,
    TTSStoppedFrame,
    TextFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
)
from distr.core.agent.services.llm.text_utils import clean_text_for_tts
from distr.core.agent.services.tts.sentence_split import (
    extract_complete_sentences,
    tts_chunk_has_enough_weight,
)
from distr.core.agent.services.tts.tts_pipeline_mixin import (
    STALE_INTERRUPT_GRACE_SEC,
    TTSPipelineMixin,
)

logger = logging.getLogger(__name__)

_CLOUD_TTS_TIMEOUT_SEC = 45.0


class CloudTTSService(TTSPipelineMixin, TTSService):
    """Generic cloud-TTS Pipecat service base. Subclasses implement ``_generate_audio``."""

    def set_playback_speed(self, speed: float):
        """Update playback speed in real-time."""
        self.playback_speed = speed
        logger.debug("Cloud TTS playback speed updated to %.1fx", speed)

    def set_speech_volume(self, volume: int):
        """Update speech volume in real-time (0-100)."""
        self._speech_volume = max(0.0, min(1.0, volume / 100.0))
        logger.debug("Cloud TTS speech volume updated to %s%% (multiplier: %.2f)", volume, self._speech_volume)

    def set_hands_free(self, enabled: bool):
        """Set hands-free mode state - affects how CancelFrame/InterruptionFrame are handled."""
        self._is_hands_free = enabled
        logger.debug("TTS hands-free mode: %s", enabled)

    def set_ptt_active(self, active: bool):
        """Set PTT state."""
        self._ptt_active = active
        logger.debug("TTS: set_ptt_active(active=%s)", active)

    def _extract_complete_sentences(self, text: str):
        """Extract complete sentences from text buffer."""
        return extract_complete_sentences(text)

    def _get_sentence_batch_size(self) -> int:
        """How many complete sentences to synthesize per API call (1 = per-sentence)."""
        return max(1, int(getattr(self, "_tts_sentence_batch_size", 1) or 1))

    def _is_duplicate_sentence(self, sentence: str) -> bool:
        normalized = (sentence or "").strip().lower()
        if not normalized:
            return True
        if normalized in self._processed_sentences:
            return True
        if len(normalized) > 20:
            for processed in self._processed_sentences:
                if len(processed) > 20 and normalized in processed:
                    return True
        return False

    def _mark_sentence_processed(self, sentence: str) -> None:
        normalized = (sentence or "").strip().lower()
        if not normalized:
            return
        self._processed_sentences.add(normalized)
        if len(self._processed_sentences) > 100:
            self._processed_sentences = set(list(self._processed_sentences)[-50:])

    async def _enqueue_new_sentences(self, sentences: list[str], direction) -> None:
        """Dedupe, optionally batch, and enqueue for synthesis."""
        batch_size = self._get_sentence_batch_size()
        hold: list[str] = getattr(self, "_sentence_batch_hold", None) or []

        for sentence in sentences:
            if self._cancelled:
                self._text_buffer = ""
                hold = []
                self._sentence_batch_hold = hold
                break
            if self._is_duplicate_sentence(sentence):
                logger.debug("TTS: Skipping duplicate sentence: %r", sentence[:50])
                continue
            self._mark_sentence_processed(sentence)
            hold.append(sentence)
            if tts_chunk_has_enough_weight(hold, max_sentences=batch_size):
                chunk = " ".join(hold)
                hold = []
                await self._enqueue_sentence(chunk, direction)

        self._sentence_batch_hold = hold

    async def _flush_sentence_batch_hold(self, direction) -> None:
        """Speak any trailing sentences fewer than batch_size (end of LLM response)."""
        hold: list[str] = getattr(self, "_sentence_batch_hold", None) or []
        if not hold:
            return
        self._sentence_batch_hold = []
        await self._enqueue_sentence(" ".join(hold), direction)

    def _generate_audio(self, text: str):
        raise NotImplementedError("Subclasses must implement _generate_audio()")

    async def run_tts(self, text: str):
        """Process text and yield audio frames."""
        if self._cancelled:
            logger.debug("TTS: run_tts() called but cancelled - returning")
            return

        yield TTSStartedFrame()

        if self._cancelled:
            return

        audio_duration_seconds = 0.0

        try:
            loop = asyncio.get_running_loop()
            audio, sample_rate = await asyncio.wait_for(
                loop.run_in_executor(None, lambda: self._generate_audio(text)),
                timeout=_CLOUD_TTS_TIMEOUT_SEC,
            )

            if self._cancelled:
                return

            if audio is not None and len(audio) > 0:
                audio_int16 = (audio * 32767).astype(np.int16)
                audio_bytes = audio_int16.tobytes()

                chunk_size = int(sample_rate * 0.02 * 2)
                chunk_size = max(chunk_size, 320)

                FrameClass = OutputAudioRawFrame if OutputAudioRawFrame else AudioRawFrame

                frames_yielded = 0
                yielded_audio_bytes = 0
                for i in range(0, len(audio_bytes), chunk_size):
                    if self._cancelled:
                        break

                    chunk = audio_bytes[i:i + chunk_size]
                    if len(chunk) > 0:
                        if frames_yielded == 0 and self._tts_session_active and not self._tts_started_emitted:
                            self._tts_started_emitted = True
                            if self.event_queue:
                                try:
                                    self.event_queue.put(
                                        ("tts_started", {"source": "direct_desktop"}),
                                        block=False,
                                    )
                                except Exception:
                                    pass

                        audio_array = np.frombuffer(chunk, dtype=np.int16).astype(np.float32)
                        audio_array = audio_array / 32767.0
                        audio_array = audio_array * self._speech_volume
                        audio_array = np.clip(audio_array, -1.0, 1.0)
                        audio_array = (audio_array * 32767.0).astype(np.int16)

                        chunk = audio_array.tobytes()

                        frame = FrameClass(
                            audio=chunk,
                            sample_rate=sample_rate,
                            num_channels=1,
                        )

                        if not hasattr(frame, "id") or frame.id is None:
                            frame.id = self._frame_id_counter
                            self._frame_id_counter += 1
                        if not hasattr(frame, "transport_destination"):
                            frame.transport_destination = None
                        if not hasattr(frame, "pts"):
                            frame.pts = None

                        yield frame
                        frames_yielded += 1
                        yielded_audio_bytes += len(chunk)

                bytes_per_second = sample_rate * 2 * 1
                audio_duration_seconds = (
                    yielded_audio_bytes / bytes_per_second if bytes_per_second > 0 else 0
                )
            else:
                audio_duration_seconds = 0
        except asyncio.TimeoutError:
            logger.error(
                "TTS: Cloud API timed out after %ss (text=%r)",
                _CLOUD_TTS_TIMEOUT_SEC,
                text[:120],
            )
            yield ErrorFrame(error=f"Cloud TTS timed out after {_CLOUD_TTS_TIMEOUT_SEC}s")
            audio_duration_seconds = 0
        except Exception as e:
            logger.error("TTS Error: %s", e, exc_info=True)
            yield ErrorFrame(error=str(e))
            audio_duration_seconds = 0
        finally:
            if audio_duration_seconds > 0:
                buffer_delay = max(0.1, min(0.5, audio_duration_seconds * 0.1))
                try:
                    await asyncio.sleep(buffer_delay)
                except Exception as e:
                    logger.warning("TTS: Could not add delay before TTSStoppedFrame: %s", e)

            yield TTSStoppedFrame()
            self._total_audio_duration += audio_duration_seconds

    async def process_frame(self, frame, direction):
        """Process TextFrame frames and generate audio."""
        if isinstance(frame, CancelFrame):
            now = time.monotonic()
            if self.is_stale_interrupt_frame():
                logger.info(
                    "TTS: Ignoring stale CancelFrame (%.0fms since LLMFullResponseStartFrame)",
                    (now - self._llm_response_started_at) * 1000,
                )
                return
            self.abort_pending_synthesis()
            if self._is_hands_free:
                await self.push_frame(frame, direction)
            return

        if isinstance(frame, InterruptionFrame):
            now = time.monotonic()
            if self.is_stale_interrupt_frame():
                logger.info(
                    "TTS: Ignoring stale InterruptionFrame (%.0fms since LLMFullResponseStartFrame; grace=%.1fs)",
                    (now - self._llm_response_started_at) * 1000,
                    STALE_INTERRUPT_GRACE_SEC,
                )
                return
            self.abort_pending_synthesis()
            if self._tts_session_active:
                self._tts_session_active = False
                self._total_audio_duration = 0.0
                self._tts_started_emitted = False
            if self.event_queue:
                try:
                    self.event_queue.put(("tts_stopped", {"duration": 0.0}), block=False)
                except Exception:
                    pass
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, UserStartedSpeakingFrame):
            if self._is_hands_free:
                await self.push_frame(frame, direction)
            return

        if isinstance(frame, UserStoppedSpeakingFrame):
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, TextFrame):
            if not self.maybe_clear_stale_cancelled_for_text():
                return
            cleaned_text = clean_text_for_tts(frame.text, strip_whitespace=False, spoken_prose=True)
            if not cleaned_text:
                return
            self._text_buffer += cleaned_text
            if self._cancelled:
                self._text_buffer = ""
                return
            sentences, remaining = self._extract_complete_sentences(self._text_buffer)
            self._text_buffer = remaining
            if sentences:
                await self._enqueue_new_sentences(sentences, direction)
            return

        if isinstance(frame, LLMFullResponseStartFrame):
            self._llm_response_started_at = time.monotonic()
            if hasattr(self, "discard_pending_sentences"):
                self.discard_pending_sentences()
            self._text_buffer = ""
            self._cancelled = False
            self._cancelled_since = 0.0
            self._processed_sentences.clear()
            self._sentence_batch_hold = []
            self._tts_session_active = True
            self._total_audio_duration = 0.0
            self._tts_started_emitted = False
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, LLMFullResponseEndFrame):
            if self._text_buffer.strip() and not self._cancelled:
                text = self._text_buffer.strip()
                self._text_buffer = ""
                sentences, remaining = self._extract_complete_sentences(text)
                if sentences:
                    new_sentences = []
                    for sentence in sentences:
                        normalized = sentence.strip().lower()
                        if normalized in self._processed_sentences:
                            continue
                        is_duplicate = any(
                            len(normalized) > 10 and len(p) > 10 and normalized in p
                            for p in self._processed_sentences
                        )
                        if is_duplicate:
                            continue
                        new_sentences.append(sentence)
                        self._processed_sentences.add(normalized)
                    if new_sentences:
                        text = " ".join(new_sentences) + (" " + remaining if remaining else "")
                    elif remaining.strip():
                        text = remaining.strip()
                    else:
                        text = ""
                if text.strip():
                    sentences, trailing = self._extract_complete_sentences(text)
                    if trailing.strip():
                        sentences = list(sentences) + [trailing.strip()]
                    await self._enqueue_new_sentences(sentences, direction)

            if not self._cancelled:
                await self._flush_sentence_batch_hold(direction)
            if not self._cancelled:
                await self._drain_speak_queue()

            if self._tts_session_active:
                total_duration = self._total_audio_duration
                self._tts_session_active = False
                self._total_audio_duration = 0.0
                if total_duration <= 0.0 and self._tts_started_emitted:
                    total_duration = 0.1
                if self.event_queue:
                    try:
                        self.event_queue.put(("tts_stopped", {"duration": total_duration}), block=False)
                    except Exception:
                        pass
            await self.push_frame(frame, direction)
            return

        if not isinstance(frame, TextFrame):
            await super().process_frame(frame, direction)
            if isinstance(frame, (StartFrame, EndFrame)):
                await self.push_frame(frame, direction)

    def get_sample_rate(self) -> int:
        """Return the default output sample rate (24kHz)."""
        return 24000
