import asyncio
import logging
import time
import numpy as np
import sys
import os
import threading
from contextlib import contextmanager
from typing import Optional

from distr.core.agent.libs import (
    PIPECAT_AVAILABLE,
    AudioRawFrame, InputAudioRawFrame, TranscriptionFrame, ErrorFrame, UserStoppedSpeakingFrame,
    StartFrame, EndFrame, CancelFrame, InterruptionFrame,
    pwc, WHISPER_AVAILABLE
)
from distr.core.agent.services.stt.base import BaseSTTService
from distr.core.paths import WHISPER_MODEL_SIZE

try:
    from queue import Full
except ImportError:
    # multiprocessing.Queue doesn't use queue.Full
    Full = Exception

logger = logging.getLogger(__name__)

_LATIN_STT_LANGS = frozenset({
    "en", "af", "de", "fr", "es", "pt", "it", "nl", "sv", "no", "da", "fi", "pl", "cs", "ro", "tr",
})
_ICELANDIC_CHARS = frozenset("þðÞÐ")


def is_suspicious_stt_hallucination(text: str, expected_lang: str = "en") -> bool:
    """Detect common Whisper auto-detect hallucinations (e.g. Icelandic 'það það' or CJK on English)."""
    clean = (text or "").strip()
    if not clean:
        return False
    lang_code = (expected_lang or "en").strip().lower().split("-")[0]
    if lang_code in _LATIN_STT_LANGS and lang_code != "is":
        if any(ch in _ICELANDIC_CHARS for ch in clean):
            return True
        letters = [ch for ch in clean if ch.isalpha()]
        if letters:
            non_latin = sum(1 for ch in letters if ord(ch) > 0x024F)
            if (non_latin / len(letters)) >= 0.4:
                return True
    words = [w.strip(".,!?;:\"'").lower() for w in clean.split() if w.strip(".,!?;:\"'")]
    if len(words) >= 4:
        run = 1
        for i in range(1, len(words)):
            if words[i] == words[i - 1]:
                run += 1
                if run >= 4:
                    return True
            else:
                run = 1
    return False


def _segments_to_text(segments) -> str:
    parts = []
    for seg in segments or []:
        t = getattr(seg, "text", None)
        if t is None and isinstance(seg, dict):
            t = seg.get("text", "")
        if t:
            parts.append(str(t).strip())
    return " ".join(p for p in parts if p).strip()

@contextmanager
def suppress_stderr():
    """Context manager to suppress stderr output from C libraries (whisper.cpp).

    Redirects the actual file descriptor (fd 2) so C-level writes to stderr
    are also captured, not just Python's sys.stderr.
    """
    devnull_fd = os.open(os.devnull, os.O_WRONLY)
    old_stderr_fd = os.dup(2)
    os.dup2(devnull_fd, 2)
    old_py_stderr = sys.stderr
    sys.stderr = open(os.devnull, 'w')
    try:
        yield
    finally:
        sys.stderr.close()
        sys.stderr = old_py_stderr
        os.dup2(old_stderr_fd, 2)
        os.close(old_stderr_fd)
        os.close(devnull_fd)


class WhisperSTTService(BaseSTTService):
    """Whisper-based STT service using Pipecat"""

    def __init__(
        self,
        model_path: str = WHISPER_MODEL_SIZE,
        event_queue=None,
        is_hands_free=False,
        streaming_ptt: bool = True,
        **kwargs,
    ):
        if not PIPECAT_AVAILABLE:
            raise ImportError("Pipecat is required for WhisperSTTService")
        if not WHISPER_AVAILABLE:
            raise ImportError("pywhispercpp is required for WhisperSTTService")

        super().__init__(event_queue=event_queue, is_hands_free=is_hands_free, **kwargs)
        self.model_path = model_path
        self.model = None
        self._transcribe_lock = asyncio.Lock()
        self._model_transcribe_lock = threading.RLock()
        self._owner_thread_id = threading.get_ident()
        self._native_free_count = 0
        self._whisper_shutdown = False
        self._warmup_started = False
        self._warmup_complete = False
        self._warmup_thread = None
        self._streaming_ptt_enabled = bool(streaming_ptt)
        self._streaming_ptt = None
        self._streaming_ptt_capture = None
        self._init_streaming_ptt()

        # Suppress whisper C library verbose output during initialization
        try:
            with suppress_stderr():
                logger.debug(f"Initializing Whisper model (Metal GPU auto-detected if available)")
                self.model = pwc.Model(model_path, print_progress=False, redirect_whispercpp_logs_to=os.devnull)
        except Exception as e:
            logger.error(f"Failed to initialize Whisper model: {e}")
            raise RuntimeError(f"Could not initialize Whisper model: {e}") from e

        self._reaper_key = f"whisper_stt:{id(self)}"
        try:
            from distr.core.ml_lifecycle import get_idle_model_reaper

            get_idle_model_reaper().register(self._reaper_key, self._unload_idle_model)
        except Exception:
            pass

        logger.info(f"WhisperSTTService initialized with model: {model_path}, is_hands_free={is_hands_free}")

    def _free_native_model_locked(self) -> None:
        """Free the whisper.cpp context exactly once while the model lock is held."""
        model = getattr(self, "model", None)
        self.model = None
        if model is None:
            return
        self._native_free_count = getattr(self, "_native_free_count", 0) + 1
        closer = getattr(model, "close", None)
        if not callable(closer):
            closer = getattr(model, "free", None)
        try:
            if callable(closer):
                closer()
            else:
                del model
        except Exception as exc:
            logger.warning("Error during Whisper model cleanup (Metal backend): %s", exc)

    def _unload_idle_model(self) -> None:
        """Unload Whisper weights after idle timeout; reloads lazily on next speech."""
        if getattr(self, "_whisper_shutdown", False):
            return
        with self._get_model_transcribe_lock():
            if getattr(self, "model", None) is not None:
                self._free_native_model_locked()

    def _ensure_model_loaded(self) -> None:
        if getattr(self, "model", None) is not None:
            return
        if getattr(self, "_whisper_shutdown", False):
            return
        with suppress_stderr():
            self.model = pwc.Model(
                self.model_path,
                print_progress=False,
                redirect_whispercpp_logs_to=os.devnull,
            )
        self._owner_thread_id = threading.get_ident()
        logger.info("WhisperSTTService lazily reloaded model after idle unload: %s", self.model_path)

    def _get_transcribe_lock(self) -> asyncio.Lock:
        lock = getattr(self, "_transcribe_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._transcribe_lock = lock
        return lock

    def _get_model_transcribe_lock(self) -> threading.RLock:
        lock = getattr(self, "_model_transcribe_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._model_transcribe_lock = lock
        return lock

    def _init_streaming_ptt(self) -> None:
        if not getattr(self, "_streaming_ptt_enabled", False):
            self._streaming_ptt = None
            return
        try:
            from distr.core.audio.streaming_ptt_transcriber import StreamingPttTranscriber

            self._streaming_ptt = StreamingPttTranscriber(
                transcribe_fn=self._transcribe_pcm_segment,
                rate=16000,
            )
        except ImportError:
            self._streaming_ptt = None

    def _transcribe_audio_np(self, audio_np: np.ndarray, initial_prompt: str = ""):
        with self._get_model_transcribe_lock():
            self._ensure_model_loaded()
            try:
                from distr.core.ml_lifecycle import get_idle_model_reaper

                reaper_key = getattr(self, "_reaper_key", None)
                if reaper_key:
                    get_idle_model_reaper().touch(reaper_key)
            except Exception:
                pass
            lang = ""
            preferred_lang = "en"
            try:
                from distr.core.agent.language_detect import should_auto_detect_stt
                from distr.core.i18n import get_stt_language_code

                preferred_lang = get_stt_language_code() or "en"
                if not should_auto_detect_stt():
                    lang = preferred_lang
            except Exception:
                logger.debug("Could not load the preferred transcription language", exc_info=True)
            kwargs = {"language": lang, "translate": False}
            if initial_prompt:
                kwargs["initial_prompt"] = initial_prompt
            try:
                # The binding keeps decode options between calls. Set auto
                # explicitly when leaving a pinned language.
                segments = self.model.transcribe(audio_np, **kwargs)
            except TypeError:
                if "initial_prompt" in kwargs:
                    kwargs.pop("initial_prompt", None)
                    try:
                        segments = self.model.transcribe(audio_np, **kwargs)
                    except TypeError:
                        segments = self.model.transcribe(audio_np)
                else:
                    segments = self.model.transcribe(audio_np)
            if not lang and preferred_lang:
                raw_text = _segments_to_text(segments)
                if is_suspicious_stt_hallucination(raw_text, expected_lang=preferred_lang):
                    logger.warning(
                        "STT: Auto-detect produced suspicious hallucination (%r); retrying pinned language=%s",
                        raw_text[:80],
                        preferred_lang,
                    )
                    retry_kwargs = {"language": preferred_lang, "translate": False}
                    if initial_prompt:
                        retry_kwargs["initial_prompt"] = initial_prompt
                    try:
                        segments = self.model.transcribe(audio_np, **retry_kwargs)
                    except TypeError:
                        retry_kwargs.pop("initial_prompt", None)
                        try:
                            segments = self.model.transcribe(audio_np, **retry_kwargs)
                        except TypeError:
                            pass
            return segments

    async def _transcribe_pcm_segment(
        self,
        pcm: bytes,
        rate: int = 16000,
        initial_prompt: str = "",
    ) -> str:
        if not pcm or self._stt_cancelled:
            return ""
        bytes_per_second = rate * 2
        duration_ms = (len(pcm) / bytes_per_second) * 1000.0
        min_ms = getattr(self, "_min_audio_duration_ms", 1000)
        if duration_ms < min_ms:
            silence_bytes = int(((min_ms - duration_ms) / 1000.0) * bytes_per_second)
            silence_bytes -= silence_bytes % 2
            if silence_bytes > 0:
                pcm = pcm + (b"\x00" * silence_bytes)
        usable = pcm[: (len(pcm) // 2) * 2]
        if not usable:
            return ""
        audio_np = np.frombuffer(usable, dtype=np.int16).astype(np.float32) / 32768.0
        audio_np = self._trim_silence_for_stt(audio_np, sample_rate=rate)
        loop = asyncio.get_running_loop()
        async with self._get_transcribe_lock():
            if self._stt_cancelled:
                return ""
            segments = await loop.run_in_executor(
                None,
                lambda: self._transcribe_audio_np(audio_np, initial_prompt=initial_prompt),
            )
        if self._stt_cancelled:
            return ""
        return " ".join(seg.text for seg in segments).strip()

    def _warm_up_model(self):
        if getattr(self, "model", None) is None:
            return
        started_at = time.time()
        try:
            silence = np.zeros(16000, dtype=np.float32)
            with suppress_stderr():
                self._transcribe_audio_np(silence)
            self._warmup_complete = True
            logger.info("STT: Whisper warm-up complete in %.0fms", (time.time() - started_at) * 1000)
        except Exception as e:
            logger.warning("STT: Whisper warm-up failed: %s", e)

    def warm_up_async(self):
        if getattr(self, "_warmup_started", False) or getattr(self, "_warmup_complete", False):
            return
        self._warmup_started = True
        thread = threading.Thread(target=self._warm_up_model, name="whisper-stt-warmup", daemon=True)
        self._warmup_thread = thread
        thread.start()

    def __del__(self):
        """Skip native free during GC/interpreter teardown.

        whisper.cpp / Metal abort if the context is destroyed after the Metal
        backend is gone, or if a finalizer races an explicit cleanup. Explicit
        ``cleanup()`` is the only path that frees the native context.
        """
        return

    def discard_voice_capture(self):
        streaming = getattr(self, "_streaming_ptt", None)
        if streaming is not None:
            streaming.cancel()
        self._streaming_ptt_capture = None
        super().discard_voice_capture()

    def cleanup(self):
        """Stop in-flight transcription and free the whisper context exactly once."""
        if getattr(self, "_whisper_shutdown", False) and getattr(self, "model", None) is None:
            return
        self._stt_cancelled = True
        streaming = getattr(self, "_streaming_ptt", None)
        if streaming is not None:
            streaming.cancel()
        self._streaming_ptt_capture = None
        warmup = getattr(self, "_warmup_thread", None)
        if warmup is not None and warmup.is_alive() and warmup is not threading.current_thread():
            warmup.join(timeout=2.0)
        try:
            reaper_key = getattr(self, "_reaper_key", None)
            if reaper_key:
                from distr.core.ml_lifecycle import get_idle_model_reaper

                get_idle_model_reaper().unregister(reaper_key)
        except Exception:
            pass
        owner = getattr(self, "_owner_thread_id", None)
        if owner is not None and threading.get_ident() != owner:
            logger.debug(
                "Whisper cleanup requested off the owner thread (%s != %s); freeing under the model lock",
                threading.get_ident(),
                owner,
            )
        try:
            with self._get_model_transcribe_lock():
                logger.debug("Cleaning up Whisper model resources")
                self._free_native_model_locked()
                self._whisper_shutdown = True
                logger.debug("Whisper model cleanup complete")
        except Exception as e:
            logger.warning(f"Error during WhisperSTTService cleanup: {e}")
            self._whisper_shutdown = True
            self.model = None

    async def _process_ptt_buffer_immediate(self, direction):
        """Process PTT buffer immediately when PTT is released - processes FULL accumulated audio"""
        chunk_count = len(self._ptt_buffer_accumulator)
        total_bytes = sum(len(chunk) for chunk in self._ptt_buffer_accumulator) if self._ptt_buffer_accumulator else 0
        pre_duration_ms = (total_bytes / (16000 * 2)) * 1000 if total_bytes > 0 else 0
        logger.info(f"STT: Processing PTT buffer ({chunk_count} chunks, ~{pre_duration_ms:.0f}ms)")
        
        if not self._ptt_buffer_accumulator:
            logger.warning("STT: _process_ptt_buffer_immediate() called but buffer is empty")
            return

        self._prewarm_tts_on_ptt_release()
        audio_bytes, duration_ms = self._collect_and_pad_ptt_audio(min_duration_ms=1000)

        if len(audio_bytes) > 0:
            logger.debug(f"STT: Processing FULL PTT buffer: {duration_ms:.0f}ms ({len(audio_bytes)} bytes)")
            
            # Send UserStoppedSpeakingFrame to reset TTS cancelled state
            try:
                stop_frame = UserStoppedSpeakingFrame()
                logger.debug("STT: Sending UserStoppedSpeakingFrame to reset TTS cancelled state")
                await self.push_frame(stop_frame, direction)
            except Exception as e:
                logger.error(f"STT: Error sending UserStoppedSpeakingFrame: {e}")
            
            # Process the FULL transcription (preferring incremental streaming PTT when active and byte-complete)
            streaming = getattr(self, "_streaming_ptt", None)
            use_streaming = (
                streaming is not None
                and getattr(self, "_streaming_ptt_capture", None) is self._ptt_capture
                and streaming.buffered_bytes == total_bytes
                and total_bytes > 0
            )
            if (
                streaming is not None
                and not use_streaming
                and getattr(self, "_streaming_ptt_capture", None) is self._ptt_capture
            ):
                logger.warning(
                    "STT: Streaming PTT byte mismatch (streamed=%d, captured=%d); falling back to full run_stt()",
                    streaming.buffered_bytes,
                    total_bytes,
                )
                streaming.cancel()
            self._streaming_ptt_capture = None
            logger.debug(
                f"STT: Starting {'streaming finalize' if use_streaming else 'run_stt()'} "
                f"for PTT audio ({len(audio_bytes)} bytes)"
            )
            frame_count = 0
            try:
                if use_streaming:
                    self._stt_cancelled = False
                    streamed_text = await streaming.finalize()
                    st = streaming.stats
                    logger.info(
                        "STT: Streaming PTT finalized in %.0fms "
                        "(clauses=%d, forced=%d, early_used=%d, silent_tail_skipped=%d, tail=%d)",
                        st.finalize_wait_ms,
                        st.clauses_committed,
                        st.forced_splits,
                        st.early_tail_used,
                        st.silent_tail_skipped,
                        st.tail_transcribed,
                    )
                    frames_iter = self._emit_text_if_valid(streamed_text)
                else:
                    frames_iter = self.run_stt(audio_bytes)

                async for result_frame in frames_iter:
                    # Check if cancelled during processing
                    if self._stt_cancelled:
                        logger.debug("STT: Transcription cancelled during processing - stopping")
                        break
                    frame_count += 1
                    logger.debug(f"STT: run_stt() yielded frame #{frame_count}: {type(result_frame).__name__}")
                    if isinstance(result_frame, TranscriptionFrame):
                        logger.info(f"STT: PTT transcription: '{result_frame.text}'")
                    try:
                        await self.push_frame(result_frame, direction)
                        if isinstance(result_frame, TranscriptionFrame):
                            logger.info(f"STT: Pushed TranscriptionFrame to LLM pipeline")
                    except Exception as e:
                        logger.error(f"STT: Error pushing frame: {e}", exc_info=True)
                if frame_count == 0:
                    if not self._is_hands_free:
                        logger.debug("STT: run_stt() yielded no frames in PTT mode (likely silence/artifact)")
                    else:
                        logger.warning("STT: run_stt() did not yield any frames!")
                    # CRITICAL: Even if STT produces no frames, we should still try to send an empty TranscriptionFrame
                    # This allows the LLM to check for "change mode" even if transcription fails
                    # Only do this in PTT mode to allow mode switching
                    if not self._is_hands_free:
                        logger.debug("STT: No transcription frames in PTT mode - sending empty TranscriptionFrame to allow 'change mode' check")
                        try:
                            # Send empty TranscriptionFrame so LLM can check for "change mode" command
                            empty_frame = TranscriptionFrame(text="", user_id="", timestamp=time.time())
                            await self.push_frame(empty_frame, direction)
                            logger.debug("STT: Sent empty TranscriptionFrame for 'change mode' check in PTT mode")
                        except Exception as e:
                            logger.error(f"STT: Error sending empty TranscriptionFrame: {e}", exc_info=True)
                else:
                    logger.debug(f"STT: Finished processing FULL PTT transcription ({frame_count} frames)")
            except Exception as e:
                logger.error(f"STT: Error in run_stt() loop: {e}", exc_info=True)
                await self._emit_empty_ptt_transcription(direction)
        else:
            logger.error("STT: audio_bytes is empty after extraction!")
    
    @staticmethod
    def _trim_silence_for_stt(audio_np: np.ndarray, sample_rate: int = 16000) -> np.ndarray:
        """Trim dead leading/trailing silence while preserving 150ms speech margins and >=1s floor."""
        if audio_np is None or len(audio_np) <= sample_rate:
            return audio_np
        # Fast 20ms frame peak scan (pure NumPy, <0.2ms on 10s audio).
        frame_len = max(1, int(sample_rate * 0.02))
        n_frames = len(audio_np) // frame_len
        if n_frames <= 60:
            return audio_np
        trimmed = audio_np[: n_frames * frame_len].reshape(n_frames, frame_len)
        peaks = np.max(np.abs(trimmed), axis=1)
        active = np.flatnonzero(peaks >= 0.008)
        if active.size == 0:
            return audio_np
        pad_frames = 8  # ~160ms safety margin on each side
        start_idx = max(0, int(active[0]) - pad_frames) * frame_len
        end_idx = min(len(audio_np), (int(active[-1]) + 1 + pad_frames) * frame_len)
        sliced = audio_np[start_idx:end_idx]
        if len(sliced) < sample_rate:
            # Keep at least 1.0s so Whisper never sees a tiny clipped slice.
            return audio_np
        # Only trim when we actually save >= 300ms of dead air.
        if len(audio_np) - len(sliced) < int(sample_rate * 0.3):
            return audio_np
        return sliced

    async def _emit_text_if_valid(self, text: str):
        text = (text or "").strip()
        if not text:
            logger.warning("STT: run_stt() produced empty text")
            return
        logger.info("[STT] PICKED UP: %s", text)
        logger.debug(f"TRANSCRIPTION [Whisper.cpp {self.model_path}]: '{text}'")

        text_lower = text.lower()
        is_change_mode_command = any(
            pattern in text_lower
            for pattern in [
                "change mode",
                "switch mode",
                "toggle mode",
                "ptt mode",
                "continuous mode",
                "hands free mode",
            ]
        )

        if not self._is_hands_free:
            if not is_change_mode_command and not self._is_meaningful_text(text):
                logger.debug(f"STT: Rejected audio artifact in PTT mode: '{text}'")
            else:
                logger.debug(f"STT: PTT mode - sending transcription to LLM: '{text}'")
                yield TranscriptionFrame(text=text, user_id="", timestamp=time.time())
        elif is_change_mode_command or self._is_meaningful_text(text):
            yield TranscriptionFrame(text=text, user_id="", timestamp=time.time())
        else:
            logger.warning(f"🚫 STT Rejected (artifact/filler): '{text}'")

    async def run_stt(self, audio: bytes):
        """Process audio bytes and yield transcription frames"""
        # Reset cancellation flag for new transcription
        self._stt_cancelled = False
        if self._stt_cancelled:
            logger.debug("STT: Transcription cancelled before starting")
            return

        try:
            text = await self._transcribe_pcm_segment(audio, rate=16000)
            if self._stt_cancelled:
                logger.debug("STT: Transcription cancelled after completion - discarding result")
                return
            async for frame in self._emit_text_if_valid(text):
                yield frame
        except Exception as e:
            logger.error(f"Transcription error: {e}")
            yield ErrorFrame(error=str(e))

    async def _on_speaking_stopped(self, frame, direction):
        """Process accumulated audio when user stops speaking."""
        if not self._audio_buffer:
            return
        prepare_reply = getattr(getattr(self, "_tts_service", None), "prepare_reply_connection", None)
        if not self._is_dictating and callable(prepare_reply):
            prepare_reply()
        capture_epoch = self._continuous_capture_epoch
        audio_bytes = b"".join(self._audio_buffer)
        self._audio_buffer = []
        duration_ms = (len(audio_bytes) / (16000 * 2)) * 1000
        logger.debug(f"STT: Processing hands-free audio: {duration_ms:.0f}ms ({len(audio_bytes)} bytes)")
        async for result_frame in self.run_stt(audio_bytes):
            if (
                capture_epoch != self._continuous_capture_epoch
                or not (self._is_hands_free or self._is_dictating)
            ):
                logger.info("STT: Discarding transcript from disabled continuous capture")
                break
            if self._stt_cancelled:
                break
            if isinstance(result_frame, TranscriptionFrame):
                logger.debug(f"STT: Transcription: '{result_frame.text}'")
            await self.push_frame(result_frame, direction)

    async def process_frame(self, frame, direction):
        """Process frames from the transport"""
        # --- Common preamble (base class helpers) ---
        if self._should_filter_interruption(frame):
            return
        await self._handle_pending_interruption(direction)
        self._store_pipeline_context(direction)

        # Backup flush if immediate schedule from set_ptt_active(False) could not run
        if (
            self._pending_ptt_process
            and self._ptt_buffer_accumulator
            and not getattr(self, "_ptt_flush_scheduled", False)
        ):
            self._pending_ptt_process = False
            await self._flush_ptt_capture(direction, self._ptt_capture)

        # --- SpeakingStarted / Stopped (delegated to base) ---
        if await self._handle_speaking_started(frame, direction):
            return
        if await self._handle_speaking_stopped(frame, direction):
            return

        # --- Audio frames ---
        # Transport emits InputAudioRawFrame; both must be handled for PTT capture
        if isinstance(frame, (AudioRawFrame, InputAudioRawFrame)):
            self._record_echo_frame_metrics()
            if self._ptt_active:
                is_first_chunk = len(self._ptt_buffer_accumulator) == 0
                if is_first_chunk:
                    # Live mic audio is arriving for this new PTT capture: clear
                    # _stt_cancelled (which was set on Agent PTT activation only to
                    # abort a *prior* utterance) so StreamingPttTranscriber's
                    # background clause commits do not silently return "".
                    self._stt_cancelled = False
                    logger.debug("STT: PTT receiving audio (first chunk)")
                streaming = getattr(self, "_streaming_ptt", None)
                if streaming is not None and getattr(self, "_streaming_ptt_capture", None) is not self._ptt_capture:
                    streaming.reset()
                    self._streaming_ptt_capture = self._ptt_capture
                if is_first_chunk and self._pre_buffer:
                    # Prepend rolling ~300ms pre-roll chronologically before the
                    # first PTT frame so fast starts never clip the opening word.
                    pre_chunks = list(self._pre_buffer)
                    self._pre_buffer.clear()
                    self._ptt_buffer_accumulator.extend(pre_chunks)
                    if streaming is not None:
                        for pre_chunk in pre_chunks:
                            streaming.feed(pre_chunk)
                self._ptt_buffer_accumulator.append(frame.audio)
                if streaming is not None:
                    streaming.feed(frame.audio)
            elif not self._ptt_active and self._ptt_buffer_accumulator:
                logger.warning("STT: PTT buffer exists but PTT inactive - processing as fallback")
                await self._flush_ptt_capture(direction, self._ptt_capture)
            elif (self._is_hands_free or self._is_dictating) and self._user_speaking:
                self._audio_buffer.append(frame.audio)
                # Check if TTS started playing again while user is still talking.
                # VAD won't fire a new SpeakingStartedFrame because the user never
                # stopped, so we need to re-interrupt from the audio frame path.
                await self._check_continuous_speech_interruption(frame.audio, direction)
            elif self._is_hands_free or self._is_dictating:
                self._pre_buffer.append(frame.audio)
                # Deferred barge-in path (rarely set after energy-gate removal).
                await self._check_pending_bargein(frame.audio, direction)
            else:
                # Keep rolling ~300ms pre-roll warm while the mic is active in
                # idle PTT mode so pressing the hotkey captures the opening syllable.
                self._pre_buffer.append(frame.audio)
            return

        # Handle system frames (StartFrame, EndFrame, etc.)
        await super().process_frame(frame, direction)
        
        # FrameProcessor consumes StartFrame and InterruptionFrame but doesn't push them.
        # We must push them manually to propagate them downstream.
        # NOTE: InterruptionFrames are already filtered at the top of this method
        if isinstance(frame, (StartFrame, EndFrame, CancelFrame, InterruptionFrame)):
            if isinstance(frame, CancelFrame) or (isinstance(frame, InterruptionFrame) and not self._ptt_active):
                streaming = getattr(self, "_streaming_ptt", None)
                if streaming is not None:
                    streaming.cancel()
                    self._streaming_ptt_capture = None
            # InterruptionFrames were already filtered at the top - if we reach here, it's hands-free mode or PTT-generated
            if isinstance(frame, InterruptionFrame):
                # This should only happen in hands-free mode (VAD-generated) or from PTT (explicit)
                logger.debug(f"STT: Pushing InterruptionFrame downstream (hands_free={self._is_hands_free}, ptt_active={self._ptt_active})")
            
            if isinstance(frame, StartFrame):
                logger.debug(f"STT: Pushing StartFrame downstream. Direction: {direction}")
                logger.debug(f"STT: self._next processor: {self._next}")
            await self.push_frame(frame, direction)
        elif isinstance(frame, TranscriptionFrame):
            # Pass through TranscriptionFrames (e.g., from tests or other sources)
            logger.debug(f"STT: Passing through TranscriptionFrame: '{frame.text}'")
            await self.push_frame(frame, direction)
    
    def get_sample_rate(self) -> int:
        """Return the required sample rate for Whisper (16kHz)"""
        return 16000
    
    def transcribe_file(self, audio_file_path: str) -> Optional[str]:
        """Transcribe an audio file using the already-loaded Whisper model.
        
        Args:
            audio_file_path: Path to the audio file to transcribe
            
        Returns:
            Transcribed text or None if transcription fails
        """
        try:
            import numpy as np
            import soundfile as sf
            
            logger.info(f"WhisperSTTService: Transcribing file {audio_file_path} using already-loaded model {self.model_path}")
            
            # Load audio file and convert to 16kHz mono
            data, sample_rate = sf.read(audio_file_path)
            
            # Convert to mono if stereo
            if len(data.shape) > 1:
                data = np.mean(data, axis=1)
            
            # Resample to 16kHz if needed
            if sample_rate != 16000:
                from scipy import signal
                num_samples = int(len(data) * 16000 / sample_rate)
                data = signal.resample(data, num_samples)
                sample_rate = 16000
            
            # Convert to float32 in range [-1, 1]
            if data.dtype != np.float32:
                if data.dtype == np.int16:
                    data = data.astype(np.float32) / 32768.0
                elif data.dtype == np.int32:
                    data = data.astype(np.float32) / 2147483648.0
                else:
                    data = data.astype(np.float32)
                    if data.max() > 1.0:
                        data = data / data.max()
            
            # Transcribe via _transcribe_audio_np so an idle-unloaded model is
            # lazily reloaded under the model lock instead of failing with NoneType.
            segments = self._transcribe_audio_np(data)
            
            # Extract text from segments
            if isinstance(segments, list):
                text = " ".join([seg.text for seg in segments if hasattr(seg, 'text')]).strip()
            elif isinstance(segments, dict):
                text = segments.get('text', '').strip()
            else:
                text = str(segments).strip()
            
            logger.debug(f"WhisperSTTService: File transcription completed ({len(text)} chars)")
            return text if text else None
            
        except ImportError as e:
            logger.error(f"WhisperSTTService: Missing dependency for file transcription: {e}")
            return None
        except Exception as e:
            logger.error(f"WhisperSTTService: Error transcribing file: {e}", exc_info=True)
            return None
