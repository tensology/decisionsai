"""Pipecat-compatible local ONNX STT service (`parakeet:v3`, `canary:180m-flash`, `whisper:small`, `whisper:turbo`)."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from pathlib import Path
from typing import Optional

import numpy as np

from distr.core.agent.libs import (
    PIPECAT_AVAILABLE,
    AudioRawFrame,
    CancelFrame,
    EndFrame,
    ErrorFrame,
    InputAudioRawFrame,
    InterruptionFrame,
    StartFrame,
    TranscriptionFrame,
    UserStoppedSpeakingFrame,
)
from distr.core.agent.services.stt.base import BaseSTTService
from distr.core.agent.services.stt.whisper import WhisperSTTService
from distr.core.audio.onnx_local_speech import (
    DEFAULT_ONNX_SPEC,
    RATE,
    normalize_onnx_spec,
    problem,
    transcribe_sync,
)

logger = logging.getLogger(__name__)


class OnnxLocalSTTService(BaseSTTService):
    """High-speed on-device CPU speech recognition via onnx-asr + ONNX Runtime."""

    def __init__(
        self,
        model_spec: str = DEFAULT_ONNX_SPEC,
        *,
        models_root: Path | None = None,
        language_hint: str = "",
        early_transcribe: bool = True,
        event_queue=None,
        is_hands_free: bool = False,
        **kwargs,
    ):
        if not PIPECAT_AVAILABLE:
            raise ImportError("Pipecat is required for OnnxLocalSTTService")

        canonical = normalize_onnx_spec(model_spec) or DEFAULT_ONNX_SPEC
        err = problem(canonical, root=models_root)
        if err:
            raise RuntimeError(err)

        super().__init__(event_queue=event_queue, is_hands_free=is_hands_free, **kwargs)
        self.model_spec = canonical
        self.models_root = models_root
        self.language_hint = language_hint
        self._transcribe_lock = asyncio.Lock()
        self._warmup_started = False
        self._warmup_complete = False
        self._early_enabled = bool(early_transcribe)
        self._early_transcriber = None
        self._streaming_ptt = None
        self._streaming_ptt_capture = None
        self._init_early_transcriber()
        logger.info(
            "OnnxLocalSTTService initialized (spec=%s, hands_free=%s, early=%s)",
            self.model_spec,
            is_hands_free,
            self._early_enabled,
        )

    def _init_early_transcriber(self) -> None:
        if not self._early_enabled:
            self._early_transcriber = None
            self._streaming_ptt = None
            return
        try:
            from distr.core.audio.early_transcriber import EarlyTranscriber

            self._early_transcriber = EarlyTranscriber(
                transcribe_fn=self._transcribe_pcm_async,
                rate=RATE,
            )
        except ImportError:
            self._early_transcriber = None
        try:
            from distr.core.audio.streaming_ptt_transcriber import StreamingPttTranscriber

            self._streaming_ptt = StreamingPttTranscriber(
                transcribe_fn=self._transcribe_pcm_streaming,
                rate=RATE,
            )
        except ImportError:
            self._streaming_ptt = None

    async def _transcribe_pcm_streaming(
        self,
        pcm: bytes,
        rate: int = RATE,
        _initial_prompt: str = "",
    ) -> str:
        if not pcm or self._stt_cancelled:
            return ""
        audio_np = np.frombuffer(pcm[: (len(pcm) // 2) * 2], dtype=np.int16).astype(np.float32) / 32768.0
        trimmed = WhisperSTTService._trim_silence_for_stt(audio_np, sample_rate=rate)
        trimmed_pcm = (np.clip(trimmed, -1.0, 1.0) * 32767.0).astype(np.int16).tobytes()
        return await self._transcribe_pcm_async(trimmed_pcm, rate)

    async def _transcribe_pcm_async(self, pcm: bytes, rate: int = RATE) -> str:
        async with self._transcribe_lock:
            return await asyncio.to_thread(
                transcribe_sync,
                self.model_spec,
                pcm,
                rate=rate,
                language_hint=self.language_hint,
                root=self.models_root,
            )

    def _warm_up_model(self) -> None:
        started_at = time.time()
        try:
            transcribe_sync(self.model_spec, None, root=self.models_root)
            self._warmup_complete = True
            logger.info(
                "STT: ONNX %s warm-up complete in %.0fms",
                self.model_spec,
                (time.time() - started_at) * 1000,
            )
        except Exception as exc:
            logger.warning("STT: ONNX %s warm-up failed: %s", self.model_spec, exc)

    def warm_up_async(self) -> None:
        if self._warmup_started or self._warmup_complete:
            return
        self._warmup_started = True
        threading.Thread(
            target=self._warm_up_model,
            name=f"onnx-stt-warmup-{self.model_spec}",
            daemon=True,
        ).start()

    def discard_voice_capture(self):
        if self._early_transcriber is not None:
            self._early_transcriber.cancel()
        if self._streaming_ptt is not None:
            self._streaming_ptt.cancel()
        self._streaming_ptt_capture = None
        super().discard_voice_capture()

    def cleanup(self) -> None:
        if self._early_transcriber is not None:
            self._early_transcriber.cancel()
        if self._streaming_ptt is not None:
            self._streaming_ptt.cancel()
        self._streaming_ptt_capture = None

    async def _emit_text_if_valid(self, text: str):
        cleaned = (text or "").strip()
        if not cleaned:
            return
        logger.info("[STT] PICKED UP (%s): %s", self.model_spec, cleaned)
        text_lower = cleaned.lower()
        is_change_mode = any(
            pattern in text_lower
            for pattern in (
                "change mode",
                "switch mode",
                "toggle mode",
                "ptt mode",
                "continuous mode",
                "hands free mode",
            )
        )
        if not self._is_hands_free:
            if not is_change_mode and not self._is_meaningful_text(cleaned):
                logger.debug("STT: Rejected artifact in PTT mode: '%s'", cleaned)
                return
            yield TranscriptionFrame(text=cleaned, user_id="", timestamp=time.time())
        elif is_change_mode or self._is_meaningful_text(cleaned):
            yield TranscriptionFrame(text=cleaned, user_id="", timestamp=time.time())
        else:
            logger.debug("STT: Rejected artifact/filler in hands-free mode: '%s'", cleaned)

    async def run_stt(self, audio: bytes):
        self._stt_cancelled = False
        if not audio:
            return
        if self._stt_cancelled:
            return

        # Trim dead leading/trailing silence when long enough
        audio_np = np.frombuffer(audio[: (len(audio) // 2) * 2], dtype=np.int16).astype(np.float32) / 32768.0
        trimmed = WhisperSTTService._trim_silence_for_stt(audio_np, sample_rate=RATE)
        pcm = (np.clip(trimmed, -1.0, 1.0) * 32767.0).astype(np.int16).tobytes()

        try:
            text = await self._transcribe_pcm_async(pcm, RATE)
            if self._stt_cancelled:
                return
            async for frame in self._emit_text_if_valid(text):
                yield frame
        except Exception as exc:
            logger.error("ONNX local transcription error: %s", exc)
            yield ErrorFrame(error=str(exc))

    async def _process_ptt_buffer_immediate(self, direction):
        if not self._ptt_buffer_accumulator:
            return

        self._prewarm_tts_on_ptt_release()
        total_bytes = sum(len(chunk) for chunk in self._ptt_buffer_accumulator)
        audio_bytes, _duration_ms = self._collect_and_pad_ptt_audio(min_duration_ms=0)
        if not audio_bytes:
            return

        try:
            await self.push_frame(UserStoppedSpeakingFrame(), direction)
        except Exception as exc:
            logger.error("STT: Error sending UserStoppedSpeakingFrame: %s", exc)

        # Prefer incremental streaming PTT transcriber when active and byte-complete
        use_streaming = (
            self._streaming_ptt is not None
            and self._streaming_ptt_capture is self._ptt_capture
            and self._streaming_ptt.buffered_bytes == total_bytes
            and total_bytes > 0
        )
        if self._streaming_ptt is not None and not use_streaming and self._streaming_ptt_capture is self._ptt_capture:
            logger.warning(
                "STT: ONNX Streaming PTT byte mismatch (streamed=%d, captured=%d); falling back to full run_stt()",
                self._streaming_ptt.buffered_bytes,
                total_bytes,
            )
            self._streaming_ptt.cancel()
        self._streaming_ptt_capture = None

        emitted = 0
        try:
            if use_streaming:
                self._stt_cancelled = False
                streamed_text = await self._streaming_ptt.finalize()
                st = self._streaming_ptt.stats
                logger.info(
                    "STT: ONNX Streaming PTT finalized in %.0fms "
                    "(clauses=%d, forced=%d, early_used=%d, silent_tail_skipped=%d, tail=%d)",
                    st.finalize_wait_ms,
                    st.clauses_committed,
                    st.forced_splits,
                    st.early_tail_used,
                    st.silent_tail_skipped,
                    st.tail_transcribed,
                )
                async for result_frame in self._emit_text_if_valid(streamed_text):
                    if self._stt_cancelled:
                        break
                    emitted += 1
                    await self.push_frame(result_frame, direction)
            else:
                early_text: str | None = None
                if self._early_transcriber is not None:
                    early_text = await self._early_transcriber.take()
                if early_text is not None:
                    async for result_frame in self._emit_text_if_valid(early_text):
                        if self._stt_cancelled:
                            break
                        emitted += 1
                        await self.push_frame(result_frame, direction)
                else:
                    async for result_frame in self.run_stt(audio_bytes):
                        if self._stt_cancelled:
                            break
                        emitted += 1
                        await self.push_frame(result_frame, direction)

            if emitted == 0 and not self._is_hands_free:
                await self.push_frame(
                    TranscriptionFrame(text="", user_id="", timestamp=time.time()),
                    direction,
                )
        except Exception as exc:
            logger.error("STT: Error processing ONNX PTT buffer: %s", exc, exc_info=True)
            await self._emit_empty_ptt_transcription(direction)

    async def _on_speaking_stopped(self, frame, direction):
        if not self._audio_buffer:
            return
        prepare_reply = getattr(getattr(self, "_tts_service", None), "prepare_reply_connection", None)
        if not self._is_dictating and callable(prepare_reply):
            prepare_reply()
        capture_epoch = self._continuous_capture_epoch
        audio_bytes = b"".join(self._audio_buffer)
        self._audio_buffer = []

        early_text: str | None = None
        if self._early_transcriber is not None:
            early_text = await self._early_transcriber.take()

        frames_iter = (
            self._emit_text_if_valid(early_text)
            if early_text is not None
            else self.run_stt(audio_bytes)
        )
        async for result_frame in frames_iter:
            if (
                capture_epoch != self._continuous_capture_epoch
                or not (self._is_hands_free or self._is_dictating)
            ):
                break
            if self._stt_cancelled:
                break
            await self.push_frame(result_frame, direction)

    async def process_frame(self, frame, direction):
        if self._should_filter_interruption(frame):
            return
        await self._handle_pending_interruption(direction)
        self._store_pipeline_context(direction)

        if (
            self._pending_ptt_process
            and self._ptt_buffer_accumulator
            and not getattr(self, "_ptt_flush_scheduled", False)
        ):
            self._pending_ptt_process = False
            await self._flush_ptt_capture(direction, self._ptt_capture)

        if await self._handle_speaking_started(frame, direction):
            if self._early_transcriber is not None:
                self._early_transcriber.reset()
            return
        if await self._handle_speaking_stopped(frame, direction):
            return

        if isinstance(frame, (AudioRawFrame, InputAudioRawFrame)):
            self._record_echo_frame_metrics()
            if self._ptt_active:
                self._ptt_buffer_accumulator.append(frame.audio)
                if self._streaming_ptt is not None:
                    if self._streaming_ptt_capture is not self._ptt_capture:
                        self._streaming_ptt.reset()
                        self._streaming_ptt_capture = self._ptt_capture
                    self._streaming_ptt.feed(frame.audio)
                elif self._early_transcriber is not None:
                    self._early_transcriber.feed(
                        frame.audio, lambda: b"".join(self._ptt_buffer_accumulator)
                    )
            elif not self._ptt_active and self._ptt_buffer_accumulator:
                await self._flush_ptt_capture(direction, self._ptt_capture)
            elif (self._is_hands_free or self._is_dictating) and self._user_speaking:
                self._audio_buffer.append(frame.audio)
                if self._early_transcriber is not None:
                    self._early_transcriber.feed(
                        frame.audio, lambda: b"".join(self._audio_buffer)
                    )
                await self._check_continuous_speech_interruption(frame.audio, direction)
            elif self._is_hands_free or self._is_dictating:
                self._pre_buffer.append(frame.audio)
                await self._check_pending_bargein(frame.audio, direction)
            return

        await super().process_frame(frame, direction)
        if isinstance(frame, (StartFrame, EndFrame, CancelFrame, InterruptionFrame)):
            if isinstance(frame, CancelFrame) or (isinstance(frame, InterruptionFrame) and not self._ptt_active):
                if self._early_transcriber is not None:
                    self._early_transcriber.cancel()
                if self._streaming_ptt is not None:
                    self._streaming_ptt.cancel()
                    self._streaming_ptt_capture = None
            await self.push_frame(frame, direction)
        elif isinstance(frame, TranscriptionFrame):
            await self.push_frame(frame, direction)

    def get_sample_rate(self) -> int:
        return RATE

    def transcribe_file(self, audio_file_path: str) -> Optional[str]:
        """Transcribe an audio file using pure-NumPy resampling (no scipy required)."""
        try:
            import soundfile as sf

            data, sample_rate = sf.read(audio_file_path, dtype="float32")
            if data.ndim > 1:
                data = np.mean(data, axis=1)
            pcm = (np.clip(data, -1.0, 1.0) * 32767.0).astype(np.int16).tobytes()
            text = transcribe_sync(
                self.model_spec,
                pcm,
                rate=int(sample_rate),
                language_hint=self.language_hint,
                root=self.models_root,
            )
            return text or None
        except Exception as exc:
            logger.error("OnnxLocalSTTService: Error transcribing file %s: %s", audio_file_path, exc)
            return None
