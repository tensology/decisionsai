"""Pre-release Early Transcription: begin local STT during the end-of-speech pause.

Adapted from Freefall's `audio/early.py` (MIT):
- Speakers pause ~250-350 ms before letting go of a push-to-talk hotkey, and VAD
  waits `hangover_ms` (500 ms) of silence before closing hands-free speech.
- `EarlyTranscriber` starts local STT as soon as `pause_ms` (250 ms) of room-quiet
  audio follows speech. If only quiet audio arrives before key-up / utterance end,
  `take()` returns the already-finished transcript with near-zero post-release wait.
- Invalidation uses a stricter quiet threshold (`after_margin_db = 6.0 dB` above
  noise floor vs `12.0 dB` for voice onset) so a softly spoken trailing word
  (e.g. "...and close it") discards the partial snapshot and re-transcribes full audio.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import time

from distr.core.audio.vad_noise_escape import rms_dbfs

WINDOW_MS = 30
SILENCE_DBFS = -50.0


@dataclass
class EarlyStats:
    started: int = 0
    used: int = 0
    discarded: int = 0
    wait_ms: float = 0.0


@dataclass
class EarlyTranscriber:
    transcribe_fn: Callable[[bytes, int], Awaitable[str]]
    rate: int = 16_000
    pause_ms: int = 250
    margin_db: float = 12.0
    min_db: float = -45.0
    after_margin_db: float = 6.0
    after_min_db: float = SILENCE_DBFS + 3.0
    noise_db: float = -60.0
    stats: EarlyStats = field(default_factory=EarlyStats)
    _heard: bool = False
    _silent_samples: int = 0
    _snap_len: int | None = None
    _valid: bool = False
    _task: asyncio.Task[str] | None = None
    _rest: bytes = b""

    @property
    def _window_bytes(self) -> int:
        return max(2, int(self.rate * WINDOW_MS / 1000) * 2)

    def reset(self) -> None:
        self.cancel()
        self._heard = False
        self._silent_samples = 0
        self._rest = b""

    def _classify_window(self, window: bytes) -> str:
        db = rms_dbfs(window)
        if db > max(self.min_db, self.noise_db + self.margin_db):
            return "voice"
        sound = db > max(self.after_min_db, self.noise_db + self.after_margin_db)
        if not self._heard or not sound:
            self.noise_db = 0.95 * self.noise_db + 0.05 * db
        return "sound" if sound else "quiet"

    def feed(self, chunk: bytes, full_audio: bytes | bytearray | Callable[[], bytes]) -> None:
        data = self._rest + chunk
        step = self._window_bytes
        whole = len(data) - (len(data) % step)
        self._rest = data[whole:]
        for idx in range(0, whole, step):
            level = self._classify_window(data[idx : idx + step])
            if level == "quiet" or (level == "sound" and not self._heard):
                self._silent_samples += step // 2
                continue
            if level == "voice":
                self._heard = True
            self._silent_samples = 0
            if self._snap_len is not None and self._valid:
                self._valid = False
                self.stats.discarded += 1

        if (
            self._heard
            and self._silent_samples * 1000 >= self.pause_ms * self.rate
            and not self._valid
            and (self._task is None or self._task.done())
        ):
            pcm = full_audio() if callable(full_audio) else bytes(full_audio)
            self._start_early_task(pcm)

    def _start_early_task(self, pcm: bytes) -> None:
        if not pcm:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._snap_len = len(pcm)
        self._valid = True
        self.stats.started += 1
        self._task = loop.create_task(self.transcribe_fn(pcm, self.rate))

    async def take(self) -> str | None:
        task, valid = self._task, self._valid
        self._task, self._valid, self._snap_len = None, False, None
        self._heard = False
        self._silent_samples = 0
        self._rest = b""
        if task is None:
            return None
        if not valid:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            return None
        t0 = time.perf_counter()
        try:
            text = await task
        except asyncio.CancelledError:
            raise
        except Exception:
            return None
        cleaned = (text or "").strip()
        if not cleaned:
            return None
        self.stats.used += 1
        self.stats.wait_ms = (time.perf_counter() - t0) * 1000.0
        return cleaned

    def cancel(self) -> None:
        task = self._task
        if task is not None:
            if task.done():
                if not task.cancelled():
                    try:
                        task.exception()
                    except Exception:
                        pass
            else:
                task.cancel()
        self._task, self._valid, self._snap_len = None, False, None
