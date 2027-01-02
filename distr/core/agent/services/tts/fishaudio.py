"""Fish Audio cloud TTS — live PCM stream, shared cloud TTS pipeline framing."""

from __future__ import annotations

import asyncio
import io
import logging
from contextlib import aclosing
from time import monotonic
from unicodedata import east_asian_width

import numpy as np

from distr.core.agent.libs import (
    PIPECAT_AVAILABLE,
    PYDUB_AVAILABLE,
    SOUNDFILE_AVAILABLE,
    AudioRawFrame,
    ErrorFrame,
    OutputAudioRawFrame,
    TTSService,
    TTSStartedFrame,
    TTSStoppedFrame,
    UserStoppedSpeakingFrame,
    sf,
)
from distr.core.agent.services.tts.fishaudio_config import resolve_fishaudio_tts_model
from distr.core.agent.services.tts.cloud_tts_base import CloudTTSService
from distr.core.agent.services.tts.sentence_split import spoken_word_count
from distr.core.orchestrator_user_text import should_speak_sentence

logger = logging.getLogger(__name__)

_FISH_PCM_RATE = 44100
_FISH_PCM_FRAME_BYTES = 1764  # 20 ms, mono s16le at 44.1 kHz
_FISH_PCM_BYTES_PER_SECOND = _FISH_PCM_RATE * 2


class _ReplyPlaybackBuffer:
    """Estimate how long the PCM handed to the speaker will last."""

    def __init__(self) -> None:
        self.first_arrival: float | None = None
        self.last_arrival: float | None = None
        self.longest_gap = 0.0
        self.received_bytes = 0
        self.queued_until: float | None = None

    def receive(self, size: int, now: float) -> None:
        if self.last_arrival is None:
            self.first_arrival = now
        else:
            self.longest_gap = max(self.longest_gap, now - self.last_arrival)
        self.last_arrival = now
        self.received_bytes += size

    def can_release(self, size: int, expected_seconds: float | None, now: float) -> bool:
        if self.queued_until is not None and now < self.queued_until:
            return True
        if self.first_arrival is None:
            return False
        elapsed = now - self.first_arrival
        received_seconds = self.received_bytes / _FISH_PCM_BYTES_PER_SECOND
        buffered_seconds = size / _FISH_PCM_BYTES_PER_SECOND
        # A sustained fast start can play sooner. Slow starts and recovery after
        # an underrun still need the larger buffer below.
        if (
            self.queued_until is None
            and elapsed >= 0.30
            and buffered_seconds >= max(1.0, self.longest_gap + 0.15)
            and received_seconds >= 1.21 * (elapsed + 0.35)
        ):
            return True
        if elapsed < 0.75:
            return False
        # Discount bursts and leave enough audio to survive another observed gap.
        incoming_rate = 0.9 * received_seconds / (elapsed + 0.5)
        if expected_seconds is None and incoming_rate < 1.1:
            return False
        remaining_seconds = max(0.0, (expected_seconds or received_seconds) - received_seconds)
        shortfall = remaining_seconds * max(0.0, 1.0 / incoming_rate - 1.0)
        cushion = max(1.25, self.longest_gap + 0.2, shortfall + 0.6)
        return buffered_seconds >= cushion

    def release(self, size: int, now: float) -> None:
        self.queued_until = max(now, self.queued_until or now) + size / _FISH_PCM_BYTES_PER_SECOND


class _ReplyText:
    def __init__(self):
        self.chunks: asyncio.Queue[str | None] = asyncio.Queue()
        self.sentences: list[str] = []
        self.finished = asyncio.Event()

    def append(self, sentence: str) -> None:
        self.sentences.append(sentence)
        self.chunks.put_nowait(sentence + " ")

    def finish(self) -> None:
        self.chunks.put_nowait(None)
        self.finished.set()

    async def __aiter__(self):
        while (chunk := await self.chunks.get()) is not None:
            yield chunk


class FishAudioTTSService(CloudTTSService):
    """Fish Audio S2 TTS with one synthesis stream per conversational reply."""

    # Fish Audio synthesises at the requested speed (speed= is sent with the
    # request), so the transport must NOT time-stretch it as well or the setting
    # is applied twice.
    applies_own_playback_speed = True

    def __init__(
        self,
        api_key: str,
        voice_id: str,
        voice_name: str | None = None,
        stt_service=None,
        playback_speed: float = 1.0,
        event_queue=None,
        speech_volume: int = 100,
        model: str | None = None,
        fallback_tts_service=None,
        **kwargs,
    ):
        if not PIPECAT_AVAILABLE:
            raise ImportError("Pipecat is required for FishAudioTTSService")
        if not SOUNDFILE_AVAILABLE and not PYDUB_AVAILABLE:
            raise ImportError("soundfile or pydub is required for FishAudioTTSService")

        TTSService.__init__(self, **kwargs)
        self._fishaudio_api_key = api_key
        self.voice_id = voice_id
        self.voice_name = voice_name or voice_id
        self.model = resolve_fishaudio_tts_model(model)
        self.playback_speed = playback_speed
        self._text_buffer = ""
        self._frame_id_counter = 10000
        self._stt_service = stt_service
        self._cancelled = False
        self._volume_in_run_tts = True
        self._init_tts_pipeline_state()
        self._is_hands_free = False
        self._ptt_active = False
        self.event_queue = event_queue
        self._tts_session_active = False
        self._total_audio_duration = 0.0
        self._tts_started_emitted = False
        self._processed_sentences = set()
        self._tts_sentence_batch_size = 1
        self._sentence_batch_hold: list[str] = []
        self._reply: _ReplyText | None = None
        self._reply_task: asyncio.Task | None = None
        self._prepared_socket: asyncio.Task | None = None
        self._prepared_socket_timeout: asyncio.TimerHandle | None = None
        self._last_processed_text_hash = None
        self._llm_response_started_at = 0.0
        self._speech_volume = max(0.0, min(1.0, speech_volume / 100.0))
        self._fallback_tts_service = fallback_tts_service
        logger.info(
            "FishAudioTTSService initialized voice=%s model=%s",
            self.voice_name,
            self.model,
        )

    def get_sample_rate(self) -> int:
        return _FISH_PCM_RATE

    def _prepare_tts_text(self, text: str) -> str:
        from distr.core.agent.services.tts.prosody import render_for_fishaudio

        return render_for_fishaudio(text)

    def prepare_reply_connection(self) -> None:
        if self._prepared_socket is not None or self._reply_task is not None or not self._fishaudio_api_key:
            return
        from distr.core.agent.services.tts.fishaudio_client import open_live_reply_socket

        loop = asyncio.get_running_loop()
        self._prepared_socket = loop.create_task(open_live_reply_socket(self._fishaudio_api_key, self.model))
        self._prepared_socket_timeout = loop.call_later(10.0, self._discard_prepared_socket)

    def _take_prepared_socket(self) -> asyncio.Task | None:
        task, self._prepared_socket = self._prepared_socket, None
        if self._prepared_socket_timeout is not None:
            self._prepared_socket_timeout.cancel()
            self._prepared_socket_timeout = None
        return task

    def _discard_prepared_socket(self):
        task = self._take_prepared_socket()
        if task is None or task.cancelled():
            return None
        if not task.done():
            task.cancel()
            return task
        if task.exception() is None:
            return asyncio.create_task(task.result().close())
        return None

    async def process_frame(self, frame, direction):
        if isinstance(frame, UserStoppedSpeakingFrame):
            self.prepare_reply_connection()
        await super().process_frame(frame, direction)

    async def _enqueue_sentence(self, sentence: str, direction) -> None:
        if not self._tts_session_active:
            await super()._enqueue_sentence(sentence, direction)
            return
        clean = should_speak_sentence(sentence)
        if not clean or self._cancelled:
            return
        if self._reply is None:
            self._reply = _ReplyText()
            self._reply_task = asyncio.create_task(
                self._play_live_reply(self._reply, self._tts_generation, direction)
            )
        self._reply.append(clean)

    async def _play_live_reply(self, reply: _ReplyText, generation: int, direction) -> None:
        async with aclosing(self.run_tts(reply)) as frames:
            await self._push_sentence_frames("Fish Audio reply", frames, generation, direction)

    async def _drain_speak_queue(self) -> None:
        reply, task = self._reply, self._reply_task
        if reply is not None and task is not None:
            reply.finish()
            try:
                result, = await asyncio.gather(task, return_exceptions=True)
                if isinstance(result, Exception):
                    logger.error("Fish Audio reply playback failed", exc_info=result)
            finally:
                if self._reply_task is task:
                    self._reply = self._reply_task = None
        await super()._drain_speak_queue()

    def _cancel_reply(self) -> None:
        if self._reply_task is not None:
            self._reply_task.cancel()
        self._reply = self._reply_task = None

    def abort_pending_synthesis(self, *, clear_buffer: bool = True) -> None:
        super().abort_pending_synthesis(clear_buffer=clear_buffer)
        self._discard_prepared_socket()
        self._cancel_reply()

    def discard_pending_sentences(self) -> None:
        super().discard_pending_sentences()
        self._cancel_reply()

    async def cleanup(self) -> None:
        task = self._reply_task
        prepared = self._discard_prepared_socket()
        self._cancel_reply()
        await asyncio.gather(*(item for item in (task, prepared) if item is not None), return_exceptions=True)
        try:
            from distr.core.agent.services.tts.fishaudio_client import drop_warm_pcm_socket

            await drop_warm_pcm_socket()
        except Exception:
            logger.debug("Fish Audio warm socket cleanup failed", exc_info=True)
        await super().cleanup()

    def _pcm_frame(self, audio: bytes):
        return self._build_pcm_audio_frame(audio, _FISH_PCM_RATE, apply_volume=True)

    def _generate_audio(self, text: str):
        from distr.core.agent.services.tts.fishaudio_client import synthesize_audio
        from distr.core.agent.services.tts.fishaudio_descriptor import FishAudioDescriptor

        vid = FishAudioDescriptor().resolve_reference_id(self.voice_id)
        audio_bytes = synthesize_audio(
            self._fishaudio_api_key,
            text,
            reference_id=vid,
            model=self.model,
            speed=self.playback_speed,
            audio_format="wav",
            sample_rate=_FISH_PCM_RATE,
            latency="balanced",
        )
        if not SOUNDFILE_AVAILABLE:
            raise ImportError("soundfile is required for Fish Audio WAV decode")
        audio_data, sample_rate = sf.read(io.BytesIO(audio_bytes), dtype="float32")
        if audio_data.ndim > 1:
            audio_data = np.mean(audio_data, axis=1)
        return audio_data.astype(np.float32), int(sample_rate)

    async def _buffered_pcm(self, text: str):
        audio_data, sample_rate = await asyncio.to_thread(self._generate_audio, text)
        if sample_rate != _FISH_PCM_RATE:
            from distr.core.audio.tts_handler import _resample_audio

            audio_data, sample_rate = _resample_audio(audio_data, sample_rate, _FISH_PCM_RATE)
        pcm = (np.clip(audio_data, -1.0, 1.0) * 32767).astype("<i2").tobytes()
        for offset in range(0, len(pcm), _FISH_PCM_FRAME_BYTES):
            yield pcm[offset:offset + _FISH_PCM_FRAME_BYTES]

    async def _live_reply_pcm(self, reply: _ReplyText):
        from distr.core.agent.services.tts.fishaudio_client import iter_pcm_audio
        from distr.core.agent.services.tts.fishaudio_descriptor import FishAudioDescriptor

        pcm = bytearray()
        playback = _ReplyPlaybackBuffer()
        expected_seconds = None
        connection = None
        prepared = self._take_prepared_socket()
        if prepared is not None:
            try:
                connection = await prepared
                if connection.close_code is not None:
                    connection = None
            except Exception:
                logger.debug("Fish Audio connection warm-up failed", exc_info=True)
        try:
            stream = iter_pcm_audio(
                self._fishaudio_api_key,
                reply,
                reference_id=FishAudioDescriptor().resolve_reference_id(self.voice_id),
                model=self.model,
                speed=self.playback_speed,
                sample_rate=_FISH_PCM_RATE,
                latency="low",
                connection=connection,
            )
            async with aclosing(stream):
                async for chunk in self._iter_with_first_audio_budget(stream):
                    pcm.extend(chunk)
                    now = monotonic()
                    playback.receive(len(chunk), now)
                    if expected_seconds is None and reply.finished.is_set():
                        # Estimate the remaining speech once the final text is known.
                        # Wide characters often encode more speech than Latin letters.
                        text = " ".join(reply.sentences)
                        width = sum(3 if east_asian_width(char) in {"W", "F"} else 1 for char in text)
                        speed = max(0.5, min(2.0, float(self.playback_speed)))
                        expected_seconds = max(spoken_word_count(text) / 3.3, width / 15.5) / speed
                    ready_bytes = len(pcm) - len(pcm) % _FISH_PCM_FRAME_BYTES
                    if not ready_bytes or not playback.can_release(ready_bytes, expected_seconds, now):
                        continue
                    if playback.queued_until is None and not await self._wait_for_startup_audio():
                        return
                    ready_audio = bytes(pcm[:ready_bytes])
                    del pcm[:ready_bytes]
                    playback.release(ready_bytes, monotonic())
                    yield ready_audio
            if not playback.received_bytes or len(pcm) % 2:
                raise ValueError("Fish Audio returned incomplete PCM")
        except Exception as exc:
            # Once the speaker has audio, a full HTTP retry would repeat it.
            if playback.queued_until is not None:
                raise
            logger.warning("Fish Audio live reply failed; using fallback synthesis: %s", exc)
            await reply.finished.wait()
            if not await self._wait_for_startup_audio():
                return
            async with aclosing(self._fallback_pcm(" ".join(reply.sentences))) as fallback:
                async for chunk in fallback:
                    yield chunk
            return

        if pcm and (playback.queued_until is not None or await self._wait_for_startup_audio()):
            yield bytes(pcm)

    async def _iter_with_first_audio_budget(self, stream):
        """Yield PCM, raising TimeoutError if the first chunk misses the budget."""
        from distr.core.agent.services.tts.fishaudio_client import _FIRST_AUDIO_BUDGET

        started = monotonic()
        first = True
        iterator = stream.__aiter__()
        while True:
            try:
                if first:
                    remaining = max(0.01, float(_FIRST_AUDIO_BUDGET) - (monotonic() - started))
                    chunk = await asyncio.wait_for(iterator.__anext__(), timeout=remaining)
                    logger.info(
                        "Fish Audio service first audio in %.0fms (budget %.1fs)",
                        (monotonic() - started) * 1000.0,
                        float(_FIRST_AUDIO_BUDGET),
                    )
                else:
                    chunk = await iterator.__anext__()
            except StopAsyncIteration:
                return
            except (TimeoutError, asyncio.TimeoutError):
                logger.warning(
                    "Fish Audio first audio exceeded %.1fs budget (elapsed %.0fms)",
                    float(_FIRST_AUDIO_BUDGET),
                    (monotonic() - started) * 1000.0,
                )
                raise TimeoutError("Fish Audio first audio exceeded budget")
            first = False
            yield chunk

    async def _fallback_pcm(self, text: str):
        """Speak with local/backup TTS, then buffered Fish Audio if needed."""
        fallback = getattr(self, "_fallback_tts_service", None)
        spoken = (text or "").strip()
        if fallback is not None and spoken and hasattr(fallback, "run_tts"):
            logger.warning("Fish Audio first audio exceeded budget; using local/backup TTS")
            try:
                if hasattr(fallback, "set_hands_free"):
                    fallback.set_hands_free(getattr(self, "_is_hands_free", False))
                if hasattr(fallback, "set_ptt_active"):
                    fallback.set_ptt_active(getattr(self, "_ptt_active", False))
                fallback._tts_session_active = bool(getattr(self, "_tts_session_active", True))
                fallback._tts_started_emitted = False
                async for frame in fallback.run_tts(spoken):
                    audio = getattr(frame, "audio", None)
                    if audio:
                        yield audio
                return
            except Exception:
                logger.warning("Local/backup TTS fallback failed; trying buffered Fish Audio", exc_info=True)
        async with aclosing(self._buffered_pcm(spoken or text)) as buffered:
            async for chunk in buffered:
                yield chunk

    async def run_tts(self, text: str | _ReplyText):
        from .fish_phones import timed_frames

        async with aclosing(self._stream_tts(text)) as stream:
            async for frame in timed_frames(stream, _FISH_PCM_RATE, lambda: self._cancelled):
                yield frame

    async def _stream_tts(self, text: str | _ReplyText):
        if self._cancelled:
            logger.debug("TTS: run_tts() called but cancelled - returning")
            return

        yield TTSStartedFrame()
        if self._cancelled:
            return

        from distr.core.agent.services.tts.fishaudio_client import iter_pcm_audio
        from distr.core.agent.services.tts.fishaudio_descriptor import FishAudioDescriptor

        live_reply = isinstance(text, _ReplyText)
        pending = bytearray()
        yielded_audio_bytes = 0
        try:
            if live_reply:
                stream = self._live_reply_pcm(text)
            else:
                vid = FishAudioDescriptor().resolve_reference_id(self.voice_id)
                stream = iter_pcm_audio(
                    self._fishaudio_api_key,
                    text,
                    reference_id=vid,
                    model=self.model,
                    speed=self.playback_speed,
                    sample_rate=_FISH_PCM_RATE,
                    latency="low",
                )
            async with aclosing(stream):
                async for chunk in self._iter_with_first_audio_budget(stream):
                    if self._cancelled:
                        break
                    pending.extend(chunk)
                    frame_end = len(pending) - len(pending) % _FISH_PCM_FRAME_BYTES
                    for offset in range(0, frame_end, _FISH_PCM_FRAME_BYTES):
                        frame_bytes = bytes(pending[offset:offset + _FISH_PCM_FRAME_BYTES])
                        self._emit_tts_started_event()
                        yielded_audio_bytes += len(frame_bytes)
                        yield self._pcm_frame(frame_bytes)
                        if self._cancelled:
                            break
                    del pending[:frame_end]
            if not self._cancelled and pending:
                aligned = bytes(pending[: len(pending) - (len(pending) % 2)])
                if aligned:
                    self._emit_tts_started_event()
                    yielded_audio_bytes += len(aligned)
                    yield self._pcm_frame(aligned)
            if not yielded_audio_bytes and not self._cancelled:
                raise ValueError("Fish Audio returned no PCM")
        except Exception as e:
            if not live_reply and yielded_audio_bytes == 0 and not self._cancelled:
                try:
                    logger.warning("Fish Audio streaming failed; using fallback synthesis: %s", e)
                    async with aclosing(self._fallback_pcm(text)) as fallback:
                        async for frame_bytes in fallback:
                            if self._cancelled:
                                break
                            self._emit_tts_started_event()
                            yielded_audio_bytes += len(frame_bytes)
                            yield self._pcm_frame(frame_bytes)
                except Exception as fallback_error:
                    logger.error("Fish Audio synthesis failed: %s", fallback_error, exc_info=True)
                    yield ErrorFrame(error=str(fallback_error))
            else:
                logger.error("Fish Audio synthesis failed: %s", e, exc_info=True)
                yield ErrorFrame(error=str(e))
        yield TTSStoppedFrame()
        self._total_audio_duration += yielded_audio_bytes / 2 / _FISH_PCM_RATE
