"""Shared TTS pipeline helpers: queued synthesis, interrupt races, hot-swap abort."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import numpy as np

from distr.core.agent.libs import (
    AudioRawFrame,
    OutputAudioRawFrame,
    TTSStartedFrame,
    TTSStoppedFrame,
)
from distr.core.agent.services.tts.sentence_split import (
    extract_complete_sentences,
    extract_first_clause,
    is_redundant_sentence,
)

logger = logging.getLogger(__name__)

STALE_INTERRUPT_GRACE_SEC = 2.0
STALE_CANCELLED_CLEAR_SEC = 1.5
# A confirmed user barge-in must be honoured. Pipecat broadcasts the
# InterruptionFrame to all processors asynchronously, so a momentary boolean
# marker is already cleared by the time the TTS sees the frame. Keep the
# barge-in valid for a short window instead.
BARGEIN_ACCEPT_WINDOW_SEC = 1.5
# How many spoken sentences may wait ahead of playback. Providers such as
# FishAudio take a few seconds per sentence, so an unbounded queue could let a
# reply fall minutes behind and then play stale speech. The cap is a safety
# valve for a pathological backlog only: normal multi-sentence replies (and
# stories) are read in full, because dropping here silently ate whole sentences.
# A deliberate read-aloud uses SPEAK_QUEUE_MAX_READ_ALL below.
SPEAK_QUEUE_MAX = 64
# A deliberate read-aloud (About "Read about", a long document handed to
# speak_text_directly) is the opposite case: the user asked for every word, so
# the queue is given room and nothing is dropped.
SPEAK_QUEUE_MAX_READ_ALL = 512


# Stage pairs behind the human-readable turn-timing line.
_TIMING_PAIRS = {
    "transcript_to_llm": ("stt_final", "llm_first_token"),
    "llm_to_tts": ("llm_first_token", "tts_first_audio"),
    "capture_to_first_audio": ("capture", "tts_first_audio"),
}


async def _iterate_frames(frames: list):
    """Replay frames that were synthesised ahead of playback."""
    for frame in frames:
        yield frame


def apply_fade_out_pcm(
    pcm_bytes: bytes,
    *,
    sample_rate: int = 24000,
    fade_ms: int = 25,
) -> bytes:
    """Apply a smooth linear fade-out to the tail of 16-bit mono PCM audio."""
    if not pcm_bytes or len(pcm_bytes) < 4 or sample_rate <= 0 or fade_ms <= 0:
        return pcm_bytes
    aligned_len = len(pcm_bytes) - (len(pcm_bytes) % 2)
    samples = np.frombuffer(pcm_bytes[:aligned_len], dtype="<i2").astype(np.float32)
    fade_samples = min(len(samples), max(1, int(sample_rate * fade_ms / 1000.0)))
    ramp = np.linspace(1.0, 0.0, fade_samples, dtype=np.float32)
    samples[-fade_samples:] *= ramp
    return np.clip(samples, -32768.0, 32767.0).astype("<i2").tobytes()


class TTSPipelineMixin:
    """Non-blocking sentence queue + stale interrupt/cancel recovery."""

    _cancelled_since: float
    _tts_generation: int
    _speak_queue: asyncio.Queue | None
    _speak_worker_task: asyncio.Task | None
    _speak_busy: bool
    _llm_response_started_at: float
    _cancelled: bool
    _ptt_active: bool
    _text_buffer: str
    _processed_sentences: set
    _speech_volume: float

    def _init_tts_pipeline_state(self) -> None:
        self._cancelled_since = 0.0
        self._tts_generation = 0
        self._read_all_sentences = False
        self._turn_timing_logged = False
        self._prefetched_frames = None
        self._speak_queue = None
        self._speak_worker_task = None
        self._speak_busy = False
        self._bargein_at = 0.0
        self._first_chunk_flushed = False
        self._spoken_chunks_delivered: list[str] = []

    def record_spoken_chunk(self, text: str) -> None:
        """Record a chunk delivered to audio playback for barge-in cutoff context."""
        clean = (text or "").strip()
        if not clean:
            return
        chunks = getattr(self, "_spoken_chunks_delivered", None)
        if chunks is None:
            chunks = []
            self._spoken_chunks_delivered = chunks
        chunks.append(clean)
        if len(chunks) > 64:
            del chunks[:-32]

    def set_playback_speed(self, speed: float) -> None:
        """Update playback speed in real time."""
        self.playback_speed = speed
        logger.debug("%s playback speed updated to %.2fx", type(self).__name__, float(speed))

    def set_speech_volume(self, volume: int) -> None:
        """Update speech volume in real time (0-100)."""
        self._speech_volume = max(0.0, min(1.0, volume / 100.0))
        logger.debug("%s speech volume updated to %s%% (multiplier: %.2f)", type(self).__name__, volume, self._speech_volume)

    def set_hands_free(self, enabled: bool) -> None:
        """Set hands-free mode state (affects CancelFrame/InterruptionFrame handling)."""
        self._is_hands_free = bool(enabled)
        logger.debug("%s hands-free mode: %s", type(self).__name__, self._is_hands_free)

    def set_ptt_active(self, active: bool) -> None:
        """Set push-to-talk active state."""
        self._ptt_active = bool(active)
        logger.debug("%s: set_ptt_active(active=%s)", type(self).__name__, self._ptt_active)

    def _extract_complete_sentences(self, text: str):
        """Extract complete sentences from the streaming text buffer."""
        return extract_complete_sentences(text)

    def _is_duplicate_sentence(self, sentence: str) -> bool:
        """Return True when ``sentence`` is an exact or subset duplicate of an already-queued line."""
        normalized = (sentence or "").strip().lower()
        if not normalized:
            return True
        return is_redundant_sentence(normalized, self._processed_sentences)

    def _mark_sentence_processed(self, sentence: str) -> None:
        """Record ``sentence`` as processed while bounding set memory."""
        normalized = (sentence or "").strip().lower()
        if not normalized:
            return
        self._processed_sentences.add(normalized)
        if len(self._processed_sentences) > 100:
            self._processed_sentences = set(list(self._processed_sentences)[-50:])

    def _emit_tts_started_event(self, *, source: str = "direct_desktop") -> None:
        """Notify the desktop player once per active TTS session."""
        if not getattr(self, "_tts_session_active", False) or getattr(self, "_tts_started_emitted", False):
            return
        self._tts_started_emitted = True
        eq = getattr(self, "event_queue", None)
        if eq is not None:
            try:
                eq.put(("tts_started", {"source": source}), block=False)
            except Exception:
                pass

    def _build_pcm_audio_frame(
        self,
        pcm_bytes: bytes,
        sample_rate: int,
        *,
        apply_volume: bool = False,
    ):
        """Construct a Pipecat mono 16-bit PCM audio frame with monotonic ID."""
        audio = pcm_bytes
        if apply_volume and getattr(self, "_speech_volume", 1.0) != 1.0:
            samples = np.frombuffer(audio, dtype="<i2").astype(np.float32)
            samples = np.clip(samples * self._speech_volume, -32768, 32767)
            audio = samples.astype("<i2").tobytes()
        FrameClass = OutputAudioRawFrame if OutputAudioRawFrame else AudioRawFrame
        frame = FrameClass(audio=audio, sample_rate=sample_rate, num_channels=1)
        if not hasattr(frame, "id") or frame.id is None:
            frame.id = getattr(self, "_frame_id_counter", 10000)
            self._frame_id_counter = frame.id + 1
        if not hasattr(frame, "transport_destination"):
            frame.transport_destination = None
        if not hasattr(frame, "pts"):
            frame.pts = None
        return frame

    def last_spoken_cutoff(self) -> str:
        """Return the spoken text delivered so far in the current turn."""
        chunks = getattr(self, "_spoken_chunks_delivered", None) or []
        return " ".join(chunks).strip()

    def extract_streaming_chunks(self, text_buffer: str) -> tuple[list[str], str]:
        """Extract complete sentences, or flush the opening clause early for low TTFA."""
        sentences, remaining = self._extract_complete_sentences(text_buffer)
        if sentences:
            self._first_chunk_flushed = True
            return sentences, remaining
        if not getattr(self, "_first_chunk_flushed", False) and not getattr(self, "_read_all_sentences", False):
            clause, tail = extract_first_clause(text_buffer)
            if clause:
                self._first_chunk_flushed = True
                return [clause], tail
        return [], remaining

    def mark_bargein(self) -> None:
        """Record a confirmed user barge-in.

        The next InterruptionFrame (even if it arrives after this call returns)
        is then treated as authoritative and is not discarded as a stale race.
        """
        self._bargein_at = time.monotonic()

    def abort_pending_synthesis(self, *, clear_buffer: bool = True) -> None:
        """Drop queued/in-flight synthesis (hot-swap or hard interrupt)."""
        self._tts_generation += 1
        self._cancelled = True
        self._cancelled_since = time.monotonic()
        if clear_buffer:
            self._text_buffer = ""
            if hasattr(self, "_sentence_batch_hold"):
                self._sentence_batch_hold = []
            if hasattr(self, "_processed_sentences"):
                self._processed_sentences.clear()
        queue = self._speak_queue
        if queue is not None:
            while not queue.empty():
                try:
                    queue.get_nowait()
                    queue.task_done()
                except asyncio.QueueEmpty:
                    break

    def discard_pending_sentences(self) -> None:
        """Drop sentences still queued from a superseded response.

        Called when a *new* response starts. Normally the previous response has
        drained its queue by then, so this is a no-op. But when a response was
        superseded while a blocking tool ran, its sentences can still be queued;
        playing them would speak a stale reply on top of the new one.
        """
        self._tts_generation += 1
        queue = self._speak_queue
        if queue is not None:
            while not queue.empty():
                try:
                    queue.get_nowait()
                    queue.task_done()
                except asyncio.QueueEmpty:
                    break

    def is_stale_interrupt_frame(self) -> bool:
        if getattr(self, "_accept_bargein_interrupt", False):
            return False
        # Honor a recently confirmed user barge-in even though its broadcast
        # InterruptionFrame arrives asynchronously.
        bargein_at = float(getattr(self, "_bargein_at", 0.0) or 0.0)
        if bargein_at > 0.0 and (time.monotonic() - bargein_at) < BARGEIN_ACCEPT_WINDOW_SEC:
            return False
        started = float(getattr(self, "_llm_response_started_at", 0.0) or 0.0)
        if started <= 0:
            return False
        age = time.monotonic() - started
        return age < STALE_INTERRUPT_GRACE_SEC

    def maybe_clear_stale_cancelled_for_text(self) -> bool:
        """Return True when a TextFrame may be processed."""
        if not getattr(self, "_cancelled", False):
            return True
        age = time.monotonic() - float(getattr(self, "_cancelled_since", 0.0) or 0.0)
        if not getattr(self, "_ptt_active", False) and age > STALE_CANCELLED_CLEAR_SEC:
            logger.warning(
                "TTS: Auto-clearing stale _cancelled state before TextFrame (age=%.2fs)",
                age,
            )
            self._cancelled = False
            self._cancelled_since = 0.0
            return True
        return False

    def reset_tts_response_start(self) -> None:
        self._llm_response_started_at = time.monotonic()
        self._text_buffer = ""
        if hasattr(self, "_sentence_batch_hold"):
            self._sentence_batch_hold = []
        self._cancelled = False
        self._cancelled_since = 0.0
        self._turn_timing_logged = False
        self._first_chunk_flushed = False
        self._spoken_chunks_delivered = []
        if hasattr(self, "_processed_sentences"):
            self._processed_sentences.clear()

    def _log_turn_timing(self, timing: Any) -> None:
        """Log where a voice turn's seconds actually went, once per response.

        Without this the only visible number was TTS synthesis, which made the
        provider look like the whole story when the LLM wait was also long.
        """
        if getattr(self, "_turn_timing_logged", False):
            return
        self._turn_timing_logged = True
        parts = []
        for label in ("transcript_to_llm", "llm_to_tts", "capture_to_first_audio"):
            value = timing.elapsed(*_TIMING_PAIRS[label])
            if value is not None:
                parts.append(f"{label}={value:.2f}s")
        if parts:
            logger.warning("Voice turn timing: %s", " ".join(parts))

    def begin_read_all(self) -> None:
        """Mark the next speech as a complete read-aloud that must lose nothing.

        Only a flag is set. The queue object is deliberately left alone: the
        worker captured a reference to it, so swapping in a bigger queue left the
        worker draining the old one and the read-aloud produced no audio at all.
        """
        self._read_all_sentences = True

    def end_read_all(self) -> None:
        self._read_all_sentences = False

    def _ensure_speak_worker(self) -> None:
        if self._speak_queue is None:
            # Sized for a read-aloud; conversational speech is kept short by the
            # explicit drop below, not by the queue capacity.
            self._speak_queue = asyncio.Queue(maxsize=SPEAK_QUEUE_MAX_READ_ALL)
        if self._speak_worker_task is None or self._speak_worker_task.done():
            self._speak_worker_task = asyncio.create_task(self._speak_worker_loop())

    async def _speak_worker_loop(self) -> None:
        queue = self._speak_queue
        if queue is None:
            return
        # One sentence of lookahead, already synthesised and waiting to play.
        pending: Any = None
        pending_frames: list | None = None
        while True:
            if pending is not None:
                item, frames = pending, pending_frames
                pending = pending_frames = None
            else:
                item, frames = await queue.get(), None
            sentence, generation, direction = item
            lookahead: Any = None
            lookahead_task: asyncio.Task | None = None
            try:
                if generation != self._tts_generation or self._cancelled:
                    continue
                self._speak_busy = True
                # Start the next sentence now, so its synthesis overlaps with the
                # audio of this one instead of following it.
                if self._can_prefetch_synthesis() and not queue.empty():
                    try:
                        lookahead = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        lookahead = None
                    if lookahead is not None:
                        lookahead_task = asyncio.create_task(
                            self._materialize_sentence(lookahead[0])
                        )
                try:
                    self._prefetched_frames = frames
                    await self._play_queued_sentence(sentence, generation, direction)
                finally:
                    self._prefetched_frames = None
            finally:
                self._speak_busy = False
                queue.task_done()
            if lookahead is not None:
                keep = False
                try:
                    lookahead_frames = await lookahead_task  # type: ignore[arg-type]
                    keep = bool(lookahead_frames) and (
                        lookahead[1] == self._tts_generation and not self._cancelled
                    )
                except Exception:
                    logger.debug("TTS: lookahead synthesis failed", exc_info=True)
                if keep:
                    pending, pending_frames = lookahead, lookahead_frames
                else:
                    # The item was already taken from the queue; release its slot
                    # or a pending queue.join() would wait forever.
                    queue.task_done()

    async def _enqueue_sentence(self, sentence: str, direction: Any) -> None:
        from distr.core.orchestrator_user_text import should_speak_sentence

        clean = should_speak_sentence(sentence or "")
        if not clean or not await self._wait_for_startup_audio():
            return
        self._ensure_speak_worker()
        queue = self._speak_queue
        assert queue is not None
        item = (clean, self._tts_generation, direction)
        if getattr(self, "_read_all_sentences", False):
            # Wait for a slot instead of dropping: a read-aloud the user asked for
            # must be complete, and dropping here silently ate whole sentences.
            await queue.put(item)
            return
        # Speech has fallen behind. Drop the oldest pending line rather than
        # reading minutes-old sentences: a 10s-per-sentence provider turned an
        # unbounded queue into a 97s backlog of stale speech.
        dropped = 0
        try:
            while queue.qsize() >= SPEAK_QUEUE_MAX:
                _stale_sentence, _gen, _dir = queue.get_nowait()
                queue.task_done()
                dropped += 1
        except asyncio.QueueEmpty:
            pass
        if dropped:
            logger.warning(
                "TTS: dropped %d stale queued sentence(s) to keep speech current (max=%d)",
                dropped,
                SPEAK_QUEUE_MAX,
            )
        try:
            queue.put_nowait(item)
        except asyncio.QueueFull:
            # The worker is about to free a slot; losing one line is preferable
            # to blocking the response on a queue that is already behind.
            logger.warning("TTS: speak queue still full; dropping the newest sentence")

    async def _wait_for_startup_audio(self) -> bool:
        """Keep speech from talking over the splash video or About chime."""
        try:
            from distr.core.about_audio import about_audio_remaining

            remaining = about_audio_remaining()
            if remaining > 0:
                logger.info("TTS: waiting %.2fs for startup audio to finish", remaining)
            while remaining > 0:
                if getattr(self, "_cancelled", False):
                    return False
                await asyncio.sleep(min(0.1, remaining))
                remaining = about_audio_remaining()
        except Exception:
            pass
        return True

    async def _drain_speak_queue(self) -> None:
        queue = self._speak_queue
        if queue is None:
            return
        started = time.monotonic()
        queued = queue.qsize()
        await queue.join()
        while self._speak_busy:
            await asyncio.sleep(0.02)
        elapsed = time.monotonic() - started
        if elapsed >= 0.750:
            logger.warning(
                "TTS: response completion waited %.3fs for synthesis/playback queue "
                "(queued_at_start=%d)",
                elapsed,
                queued,
            )

    def _can_prefetch_synthesis(self) -> bool:
        """True when the base streaming implementation will play the audio.

        Providers that override ``_play_queued_sentence`` (Kokoro synthesises
        locally and fast) keep their own path; only the cloud-streaming providers
        pay enough synthesis latency for a lookahead to be worth it.
        """
        return type(self)._play_queued_sentence is TTSPipelineMixin._play_queued_sentence

    async def _materialize_sentence(self, sentence: str) -> list:
        """Synthesise a sentence to frames ahead of time, without pushing them.

        Synthesis is the bottleneck (Fish Audio: ~5s per sentence), so running it
        while the previous sentence is still playing turns per-sentence cost into
        overlap instead of addition.
        """
        return [frame async for frame in self.run_tts(sentence)]  # type: ignore[attr-defined]

    async def _play_queued_sentence(self, sentence: str, generation: int, direction: Any) -> None:
        """Default: stream audio frames from ``run_tts``."""
        if not hasattr(self, "run_tts"):
            logger.warning("TTS: _play_queued_sentence called but run_tts is missing")
            return
        prefetched = getattr(self, "_prefetched_frames", None)
        if prefetched:
            await self._push_sentence_frames(
                sentence, _iterate_frames(prefetched), generation, direction
            )
            return
        await self._push_sentence_frames(
            sentence, self.run_tts(sentence), generation, direction  # type: ignore[attr-defined]
        )

    async def _push_sentence_frames(
        self, sentence: str, frame_source: Any, generation: int, direction: Any
    ) -> None:
        """Push one sentence's frames to the transport, in order."""
        push_direction = self._resolve_tts_push_direction(direction)
        logger.info("TTS SENTENCE EMIT: sentence=%r", sentence[:120])
        sentence_started = time.monotonic()
        first_audio_at = None
        audio_frame_count = 0
        truncated = False
        async for audio_frame in frame_source:
            if generation != self._tts_generation or self._cancelled:
                truncated = True
                break
            if isinstance(audio_frame, (TTSStartedFrame, TTSStoppedFrame)):
                # Transport needs TTSStartedFrame to disable VAD barge-in and
                # prepare the output stream before the first audio chunk.
                try:
                    await self.push_frame(audio_frame, push_direction)  # type: ignore[attr-defined]
                except Exception as e:
                    logger.error("TTS: Error pushing lifecycle frame: %s", e, exc_info=True)
                    truncated = True
                    break
                continue
            is_audio = isinstance(audio_frame, AudioRawFrame) or (
                OutputAudioRawFrame and isinstance(audio_frame, OutputAudioRawFrame)
            )
            if not is_audio:
                continue
            try:
                self._apply_volume_to_audio_frame(audio_frame)
                await self.push_frame(audio_frame, push_direction)  # type: ignore[attr-defined]
                if first_audio_at is None:
                    first_audio_at = time.monotonic()
                    timing = getattr(self, "_audio_timing", None)
                    if timing is not None:
                        timing.mark("tts_first_audio", at=first_audio_at)
                        self._log_turn_timing(timing)
                audio_frame_count += 1
            except Exception as e:
                logger.error("TTS: Error pushing frame: %s", e, exc_info=True)
                truncated = True
                break
        if truncated and audio_frame_count > 0:
            logger.warning(
                "TTS: sentence playback truncated after %s audio frame(s) (generation/cancelled)",
                audio_frame_count,
            )
        elif audio_frame_count > 0:
            logger.debug("TTS: Pushed %s audio frames for sentence", audio_frame_count)
        elapsed = time.monotonic() - sentence_started
        first_audio_latency = (
            first_audio_at - sentence_started if first_audio_at is not None else None
        )
        if elapsed >= 1.000 or first_audio_latency is None or first_audio_latency >= 0.750:
            logger.warning(
                "TTS: sentence timing provider=%s total=%.3fs first_audio=%s frames=%d truncated=%s",
                type(self).__name__,
                elapsed,
                f"{first_audio_latency:.3f}s" if first_audio_latency is not None else "none",
                audio_frame_count,
                truncated,
            )

    def _resolve_tts_push_direction(self, direction: Any) -> Any:
        if direction is not None:
            return direction
        stored = getattr(self, "_pipeline_direction", None)
        if stored is not None:
            return stored
        try:
            from pipecat.processors.frame_processor import FrameDirection

            return FrameDirection.DOWNSTREAM
        except Exception:
            return direction

    def _apply_volume_to_audio_frame(self, audio_frame: Any) -> None:
        if getattr(self, "_volume_in_run_tts", False):
            return
        import numpy as np

        audio_array = np.frombuffer(audio_frame.audio, dtype=np.int16).astype(np.float32)
        audio_array = audio_array / 32767.0
        audio_array = audio_array * float(getattr(self, "_speech_volume", 1.0))
        audio_array = np.clip(audio_array, -1.0, 1.0)
        audio_frame.audio = (audio_array * 32767.0).astype(np.int16).tobytes()
