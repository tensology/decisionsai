"""Pure-Python Energy VAD with adaptive room noise floor and steady-noise escape.

Adapted from Freefall's `audio/vad.py` (MIT):
- Closes an utterance after `hangover_ms` (500 ms) of silence.
- Steady background fan/AC hum is louder than silence and would otherwise keep a
  naive energy VAD open forever. **Noise escape** ends the utterance once
  post-speech sound stays at least `noise_escape_db` (10 dB) below peak speech
  and within `noise_steady_db` (6 dB) spread for `noise_escape_ms` (750 ms),
  updating `noise_db` so steady noise alone cannot re-trigger a new turn.
"""

from __future__ import annotations

import array
from dataclasses import dataclass, field
import math


def rms_dbfs(pcm: bytes) -> float:
    if not pcm:
        return -120.0
    from distr.core.native_bridge import get_native

    native = get_native()
    if native is not None:
        return float(native.rms_dbfs_pcm16(pcm))
    samples = array.array("h")
    samples.frombytes(pcm[: (len(pcm) // 2) * 2])
    if not samples:
        return -120.0
    acc = sum(x * x for x in samples) / len(samples)
    if acc <= 0:
        return -120.0
    return 20.0 * math.log10(math.sqrt(acc) / 32768.0)


@dataclass
class VADEvent:
    kind: str  # "start" | "speech" | "end"
    pcm: bytes = b""
    t: float = 0.0


@dataclass
class EnergyVAD:
    rate: int = 16_000
    margin_db: float = 12.0
    min_db: float = -45.0
    start_ms: int = 90
    hangover_ms: int = 500
    noise_escape_ms: int = 750
    noise_escape_db: float = 10.0
    noise_steady_db: float = 6.0
    max_utterance_s: float = 20.0
    noise_db: float = -60.0
    _voiced_samples: int = 0
    _silent_samples: int = 0
    _steady_samples: int = 0
    _steady_lo: float = 0.0
    _steady_hi: float = 0.0
    _peak_db: float = -120.0
    _active: bool = False
    _buf: bytearray = field(default_factory=bytearray)
    _pre: list[bytes] = field(default_factory=list)
    _total_samples: int = 0

    @property
    def elapsed_s(self) -> float:
        return self._total_samples / self.rate

    def feed(self, pcm: bytes, *, emit_speech: bool = True) -> list[VADEvent]:
        if not pcm:
            return []
        samples = len(pcm) // 2
        if samples <= 0:
            return []
        self._total_samples += samples
        db = rms_dbfs(pcm)
        voiced = db > max(self.min_db, self.noise_db + self.margin_db)
        if not voiced and not self._active:
            self.noise_db = 0.95 * self.noise_db + 0.05 * db

        out: list[VADEvent] = []
        if not self._active:
            self._pre = (self._pre + [pcm])[-10:]
            self._voiced_samples = self._voiced_samples + samples if voiced else 0
            self._peak_db = max(self._peak_db, db) if voiced else -120.0
            if self._voiced_samples * 1000 >= self.start_ms * self.rate:
                self._active = True
                self._silent_samples = 0
                self._steady_samples = 0
                self._buf = bytearray(b"".join(self._pre))
                out.append(VADEvent("start", t=self.elapsed_s))
            return out

        self._buf.extend(pcm)
        if voiced:
            self._peak_db = max(self._peak_db, db)
        self._silent_samples = 0 if voiced else self._silent_samples + samples
        self._track_steady_noise(db, voiced, samples)
        if emit_speech:
            out.append(VADEvent("speech", bytes(self._buf), self.elapsed_s))

        escaped = (
            self.noise_escape_ms > 0
            and self._steady_samples * 1000 >= self.noise_escape_ms * self.rate
        )
        if escaped:
            self.noise_db = max(self.noise_db, self._steady_hi)

        if (
            self._silent_samples * 1000 >= self.hangover_ms * self.rate
            or escaped
            or (len(self._buf) / 2 / self.rate) >= self.max_utterance_s
        ):
            out.append(VADEvent("end", bytes(self._buf), self.elapsed_s))
            self._active = False
            self._voiced_samples = 0
            self._peak_db = -120.0
            self._buf = bytearray()
            self._pre = []
        return out

    def _track_steady_noise(self, db: float, voiced: bool, samples: int) -> None:
        if not voiced:
            return
        if db > self._peak_db - self.noise_escape_db:
            self._steady_samples = 0
            return
        lo = min(self._steady_lo, db)
        hi = max(self._steady_hi, db)
        if self._steady_samples and (hi - lo) <= self.noise_steady_db:
            self._steady_lo, self._steady_hi = lo, hi
            self._steady_samples += samples
        else:
            self._steady_lo = self._steady_hi = db
            self._steady_samples = samples

    def utterance(self) -> bytes:
        return bytes(self._buf) if self._active else b""

    def flush(self) -> list[VADEvent]:
        if self._active and self._buf:
            self._active = False
            pcm, self._buf = bytes(self._buf), bytearray()
            return [VADEvent("end", pcm, self.elapsed_s)]
        return []
