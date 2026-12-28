"""Streaming incremental PTT & dictation transcriber.

Eliminates post-release transcription stalls on long push-to-talk and dictation
utterances by transcribing completed clauses in the background *while the user
is still holding the hotkey*, plus speculatively transcribing the final tail
during the brief pre-release pause.

Three-tier pipeline on incoming 16 kHz PCM16 audio:
1. Natural clause commit: after >= `min_commit_ms` of uncommitted audio
   containing speech followed by `commit_pause_ms` of room-quiet audio,
   commit and transcribe that clause in the background (promoting an already-
   running speculative tail task when possible to avoid duplicate work).
2. Forced low-energy split: if the user speaks continuously without pausing
   past `max_segment_ms` (e.g. 15 s, well below Whisper's 30 s window), split
   at the quietest 30 ms frame in the trailing window and commit in the
   background.
3. Speculative early tail: after `early_pause_ms` of quiet following speech on
   the remaining tail, speculatively start transcribing the tail so key-up
   returns with near-zero wait. Invalidated if softer trailing speech arrives.

Previous committed text is passed as `initial_prompt` to subsequent segments so
punctuation, capitalization, and domain terms stay coherent across boundaries.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import logging
import time

from distr.core.audio.vad_noise_escape import rms_dbfs

logger = logging.getLogger(__name__)

WINDOW_MS = 30
SILENCE_DBFS = -50.0
PROMPT_TAIL_CHARS = 180


@dataclass
class StreamingPttStats:
    clauses_committed: int = 0
    forced_splits: int = 0
    early_tail_started: int = 0
    early_tail_promoted: int = 0
    early_tail_used: int = 0
    early_tail_discarded: int = 0
    tail_transcribed: int = 0
    silent_tail_skipped: int = 0
    finalize_wait_ms: float = 0.0


def _join_transcript_parts(parts: list[str]) -> str:
    cleaned = [p.strip() for p in parts if p and p.strip()]
    if not cleaned:
        return ""
    return " ".join(cleaned)


def _cancel_task_safe(task: asyncio.Task | None) -> None:
    if task is None:
        return
    if task.done():
        if not task.cancelled():
            try:
                task.exception()
            except Exception:
                pass
        return
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    task_loop = task.get_loop()
    if running is task_loop:
        task.cancel()
    elif task_loop.is_running():
        try:
            task_loop.call_soon_threadsafe(task.cancel)
        except RuntimeError:
            pass


@dataclass
class _CommitJob:
    pcm: bytes
    generation: int
    existing_task: asyncio.Task[str] | None = None


@dataclass
class StreamingPttTranscriber:
    """Incrementally transcribes long PTT/dictation audio as it is spoken."""

    transcribe_fn: Callable[[bytes, int, str], Awaitable[str]]
    rate: int = 16_000
    commit_pause_ms: int = 550
    min_commit_ms: int = 3_000
    max_segment_ms: int = 15_000
    early_pause_ms: int = 320
    tail_margin_ms: int = 200
    margin_db: float = 12.0
    min_db: float = -45.0
    after_margin_db: float = 6.0
    after_min_db: float = SILENCE_DBFS + 3.0
    noise_db: float = -60.0
    stats: StreamingPttStats = field(default_factory=StreamingPttStats)

    _audio: bytearray = field(default_factory=bytearray)
    _committed_offset: int = 0
    _committed_texts: list[str] = field(default_factory=list)
    _tail_heard: bool = False
    _silent_samples: int = 0
    _last_voice_byte: int = 0
    _rest: bytes = b""
    _scanned_bytes: int = 0
    _recent_windows: deque[tuple[int, float]] = field(
        default_factory=lambda: deque(maxlen=100)
    )

    _generation: int = 0
    _commit_queue: deque[_CommitJob] = field(default_factory=deque)
    _commit_worker_task: asyncio.Task[None] | None = None

    _early_task: asyncio.Task[str] | None = None
    _early_start: int = 0
    _early_end: int = 0
    _early_valid: bool = False

    @property
    def buffered_bytes(self) -> int:
        return len(self._audio)

    @property
    def _window_bytes(self) -> int:
        return max(2, int(self.rate * WINDOW_MS / 1000) * 2)

    @property
    def _bytes_per_ms(self) -> float:
        return (self.rate * 2) / 1000.0

    def _prompt_tail(self) -> str:
        joined = _join_transcript_parts(self._committed_texts)
        if len(joined) <= PROMPT_TAIL_CHARS:
            return joined
        return joined[-PROMPT_TAIL_CHARS:].lstrip()

    def _has_busy_commit(self) -> bool:
        return bool(
            self._commit_queue
            or (self._commit_worker_task is not None and not self._commit_worker_task.done())
        )

    def reset(self) -> None:
        self.cancel()
        self._audio.clear()
        self._committed_offset = 0
        self._committed_texts.clear()
        self._tail_heard = False
        self._silent_samples = 0
        self._last_voice_byte = 0
        self._rest = b""
        self._scanned_bytes = 0
        self._recent_windows.clear()

    def cancel(self) -> None:
        self._generation += 1
        self._commit_queue.clear()
        _cancel_task_safe(self._commit_worker_task)
        self._commit_worker_task = None
        _cancel_task_safe(self._early_task)
        self._early_task = None
        self._early_start = 0
        self._early_end = 0
        self._early_valid = False

    def _classify_window(self, window: bytes) -> tuple[str, float]:
        db = rms_dbfs(window)
        if db > max(self.min_db, self.noise_db + self.margin_db):
            return "voice", db
        sound = db > max(self.after_min_db, self.noise_db + self.after_margin_db)
        if not self._tail_heard or not sound:
            self.noise_db = 0.95 * self.noise_db + 0.05 * db
        return ("sound" if sound else "quiet"), db

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        self._audio.extend(chunk)
        data = self._rest + chunk
        step = self._window_bytes
        whole = len(data) - (len(data) % step)
        self._rest = data[whole:]

        for idx in range(0, whole, step):
            window = data[idx : idx + step]
            self._scanned_bytes += step
            level, db = self._classify_window(window)
            self._recent_windows.append((self._scanned_bytes, db))

            if level == "quiet" or (level == "sound" and not self._tail_heard):
                self._silent_samples += step // 2
                continue

            if level == "voice":
                self._tail_heard = True
            self._silent_samples = 0
            self._last_voice_byte = self._scanned_bytes
            if self._early_valid:
                self._early_valid = False
                self.stats.early_tail_discarded += 1

        self._maybe_schedule_background_work()

    def _maybe_schedule_background_work(self) -> None:
        if not self._tail_heard:
            return

        total_bytes = len(self._audio)
        uncommitted_bytes = total_bytes - self._committed_offset
        if uncommitted_bytes <= 0:
            return
        uncommitted_ms = uncommitted_bytes / self._bytes_per_ms
        silent_ms = (self._silent_samples / self.rate) * 1000.0

        # Tier 1: Natural clause pause commit.
        if uncommitted_ms >= self.min_commit_ms and silent_ms >= self.commit_pause_ms:
            margin_bytes = int(self.tail_margin_ms * self._bytes_per_ms)
            margin_bytes -= margin_bytes % 2
            split_byte = min(total_bytes, max(self._committed_offset, self._last_voice_byte + margin_bytes))
            split_byte -= split_byte % 2
            if split_byte > self._committed_offset:
                promoted_task: asyncio.Task[str] | None = None
                if (
                    self._early_task is not None
                    and self._early_valid
                    and self._early_start == self._committed_offset
                    and self._early_end >= self._last_voice_byte
                ):
                    promoted_task = self._early_task
                    self._early_task = None
                    self._early_valid = False
                    self.stats.early_tail_promoted += 1
                else:
                    _cancel_task_safe(self._early_task)
                    self._early_task = None
                    self._early_valid = False

                pcm_slice = bytes(self._audio[self._committed_offset : split_byte])
                self._committed_offset = split_byte
                self._tail_heard = False
                self._silent_samples = 0
                self.stats.clauses_committed += 1
                self._enqueue_commit(pcm_slice, existing_task=promoted_task)
                return

        # Tier 2: Forced split on continuous monologue without pauses.
        if uncommitted_ms >= self.max_segment_ms:
            min_split = self._committed_offset + int(self.min_commit_ms * self._bytes_per_ms)
            search_start = max(min_split, total_bytes - int(2500 * self._bytes_per_ms))
            candidates = [
                (pos, db)
                for pos, db in self._recent_windows
                if search_start <= pos <= total_bytes
            ]
            if candidates:
                split_byte = min(candidates, key=lambda item: item[1])[0]
            else:
                split_byte = total_bytes
            split_byte -= split_byte % 2
            if split_byte > self._committed_offset:
                _cancel_task_safe(self._early_task)
                self._early_task = None
                self._early_valid = False
                pcm_slice = bytes(self._audio[self._committed_offset : split_byte])
                self._committed_offset = split_byte
                self._tail_heard = self._last_voice_byte > split_byte
                self._silent_samples = 0
                self.stats.clauses_committed += 1
                self.stats.forced_splits += 1
                self._enqueue_commit(pcm_slice)
                return

        # Tier 3: Speculative early tail transcription during pre-release pause.
        if (
            silent_ms >= self.early_pause_ms
            and not self._early_valid
            and (self._early_task is None or self._early_task.done())
            and not self._has_busy_commit()
        ):
            self._start_early_tail()

    def _enqueue_commit(
        self,
        pcm: bytes,
        *,
        existing_task: asyncio.Task[str] | None = None,
    ) -> None:
        if not pcm and existing_task is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._commit_queue.append(
            _CommitJob(pcm=pcm, generation=self._generation, existing_task=existing_task)
        )
        if self._commit_worker_task is None or self._commit_worker_task.done():
            self._commit_worker_task = loop.create_task(self._run_commit_worker())

    async def _run_commit_worker(self) -> None:
        while self._commit_queue:
            job = self._commit_queue.popleft()
            if job.generation != self._generation:
                _cancel_task_safe(job.existing_task)
                continue
            try:
                if job.existing_task is not None:
                    text = await job.existing_task
                else:
                    text = await self.transcribe_fn(job.pcm, self.rate, self._prompt_tail())
            except asyncio.CancelledError:
                _cancel_task_safe(job.existing_task)
                raise
            except Exception as exc:
                logger.warning("StreamingPttTranscriber: clause transcription failed: %s", exc)
                continue
            if job.generation != self._generation:
                continue
            cleaned = (text or "").strip()
            if cleaned:
                self._committed_texts.append(cleaned)

    def _start_early_tail(self) -> None:
        pcm = bytes(self._audio[self._committed_offset :])
        if not pcm:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._early_start = self._committed_offset
        self._early_end = len(self._audio)
        self._early_valid = True
        self.stats.early_tail_started += 1
        prompt = self._prompt_tail()
        self._early_task = loop.create_task(self.transcribe_fn(pcm, self.rate, prompt))

    async def finalize(self, full_audio: bytes | None = None) -> str:
        """Finish any in-flight commits, transcribe only the remaining tail, and join."""
        t0 = time.perf_counter()
        gen = self._generation

        # Snapshot tail state before awaiting commits so nothing mutates it.
        worker = self._commit_worker_task
        early_task = self._early_task
        early_valid = self._early_valid
        early_start = self._early_start
        early_end = self._early_end
        committed_offset = self._committed_offset
        tail_heard = self._tail_heard
        last_voice_byte = self._last_voice_byte

        audio_source = bytes(self._audio)
        if full_audio is not None and len(full_audio) > len(audio_source):
            # Capture any extra bytes merged right on release (e.g. pre-buffer).
            extra = full_audio[len(audio_source) :]
            if extra and rms_dbfs(extra) > max(self.after_min_db, self.noise_db + self.after_margin_db):
                early_valid = False
                tail_heard = True
                last_voice_byte = len(full_audio)
            audio_source = full_audio

        tail_pcm = audio_source[committed_offset:]

        if worker is not None and not worker.done():
            try:
                await worker
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("StreamingPttTranscriber: commit worker error on finalize: %s", exc)

        if gen != self._generation:
            return ""

        committed_parts = list(self._committed_texts)
        tail_text = ""

        if early_task is not None and early_valid and early_start == committed_offset and early_end >= last_voice_byte:
            try:
                tail_text = (await early_task or "").strip()
                if tail_text:
                    self.stats.early_tail_used += 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("StreamingPttTranscriber: early tail failed, falling back: %s", exc)
                tail_text = ""
        else:
            if early_task is not None:
                _cancel_task_safe(early_task)
                try:
                    await asyncio.gather(early_task, return_exceptions=True)
                except Exception:
                    pass

            has_committed = bool(committed_parts)
            if has_committed and not tail_heard:
                # Remaining tail after last committed clause is pure silence.
                self.stats.silent_tail_skipped += 1
            elif tail_pcm:
                prompt = _join_transcript_parts(committed_parts)[-PROMPT_TAIL_CHARS:].lstrip()
                try:
                    tail_text = (await self.transcribe_fn(tail_pcm, self.rate, prompt) or "").strip()
                    self.stats.tail_transcribed += 1
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("StreamingPttTranscriber: tail transcription failed: %s", exc)
                    tail_text = ""

        result = _join_transcript_parts([*committed_parts, tail_text])
        self.stats.finalize_wait_ms = (time.perf_counter() - t0) * 1000.0
        self.reset()
        return result
