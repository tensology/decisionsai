"""TTS output level tap.

The desktop player's waveform has to react to the voice that is actually being
played, but the audio never touches the GUI process: TTS PCM is written into the
agent's sounddevice/CoreAudio output buffer. This tap sits in that write path,
measures short-window RMS, and hands a small batch of levels to the agent's
event queue about 25 times a second.

Why batch instead of one event per sample: the GUI drains the agent event queue
on a 50 ms timer, so a sample-rate stream of events would swamp it. A 40 ms
batch of 20 ms windows costs one event per batch. The player samples the
buffered levels at their audio cadence and interpolates between windows.

Levels are normalised per window (0..1) with a fixed gain, so a quiet reply still
moves the wave and a loud one does not pin it flat.
"""

from __future__ import annotations

import logging
import time
from functools import lru_cache
from typing import Any, Callable, Optional

import numpy as np

logger = logging.getLogger(__name__)

# RMS of ordinary TTS speech sits well under 1.0; this lifts it into 0..1 where
# the player's gain curve expects it.
DEFAULT_GAIN = 3.6
# One level per 20 ms window is the visualiser's own sampling rate.
WINDOW_SEC = 0.020
# Emit one event per this much audio.
BATCH_SEC = 0.040


@lru_cache(maxsize=12)
def _band_window(count: int, rate: int):
    window = np.hanning(count)
    frequencies = np.fft.rfftfreq(count, 1.0 / rate)
    low, high = np.searchsorted(frequencies, [450, 1600])
    scale = 2.0 / (count * np.dot(window, window))
    return window, int(low), int(high), scale


class TtsLevelTap:
    """Accumulates RMS of the TTS output and emits ``tts_level`` batches."""

    def __init__(
        self,
        emit: Callable[[str, dict], None],
        gain: float = DEFAULT_GAIN,
        window_sec: float = WINDOW_SEC,
        batch_sec: float = BATCH_SEC,
    ) -> None:
        self._emit = emit
        self._gain = float(gain)
        self._window_sec = float(window_sec)
        self._batch_sec = float(batch_sec)
        self._pending: list[float] = []
        self._pending_bands: list[tuple[float, float, float]] = []
        self._window_samples: list[float] = []
        self._sample_rate = 0
        self._samples_in_window = 0
        self._square_sum = 0.0
        self._hop_ms = int(round(window_sec * 1000))
        self._announced = False
        self._play_at = None
        self._playback_id = None

    def schedule(self, frame, start, playback_id):
        """Timestamp the first unreported window in the transport's monotonic clock."""
        if not self._pending and not self._samples_in_window:
            self._play_at = start
        self._playback_id = playback_id
        phones = getattr(frame, "avatar_phones", None)
        if phones:
            try:
                timing = dict(phones=phones, play_at=start, playback_id=playback_id)
                skin = getattr(frame, "avatar_phone_skin", None)
                if skin:
                    timing["skin"] = skin
                self._emit("tts_phones", timing)
            except Exception:
                logger.debug("Could not publish speech timing", exc_info=True)

    # -- public ------------------------------------------------------------
    def feed(self, data: Any, sample_rate: int) -> None:
        """Feed mono float32 samples (-1..1) at ``sample_rate``."""
        if data is None or sample_rate <= 0:
            return
        try:
            if self._sample_rate != sample_rate:
                self.reset_window()
                self._sample_rate = sample_rate
            window = max(1, int(self._window_sec * sample_rate))
            for value in data:
                sample = float(value)
                self._square_sum += sample * sample
                self._window_samples.append(sample)
                self._samples_in_window += 1
                if self._samples_in_window >= window:
                    self._close_window()
            # Do not sit on a partial window: push the next feed through it.
        except Exception as error:  # never break playback for a visualiser
            logger.debug("TTS level tap: dropping malformed audio (%s)", error)
            self.reset_window()

    def flush(self) -> None:
        """Emit whatever is batched (called when playback finishes)."""
        if self._samples_in_window:
            self._close_window()
        self._publish()
        self._announced = False

    def reset_window(self) -> None:
        self._samples_in_window = 0
        self._square_sum = 0.0
        self._window_samples.clear()

    def discard(self) -> None:
        """Drop measurements for audio that was interrupted."""
        self.reset_window()
        self._pending.clear()
        self._pending_bands.clear()
        self._announced = False

    # -- internals ---------------------------------------------------------
    def _close_window(self) -> None:
        count = max(1, self._samples_in_window)
        rms = (self._square_sum / count) ** 0.5
        level = min(1.0, rms * self._gain)
        self._pending.append(round(level, 4))
        self._pending_bands.append(self._frequency_levels(count))
        self.reset_window()
        if len(self._pending) >= max(1, int(round(self._batch_sec / self._window_sec))):
            self._publish()

    def _frequency_levels(self, count: int) -> tuple[float, float, float]:
        if count < 8 or self._square_sum == 0:
            return 0.0, 0.0, 0.0
        window, low, high, scale = _band_window(count, self._sample_rate)
        spectrum = np.abs(np.fft.rfft(np.asarray(self._window_samples) * window)) ** 2
        # Mid and high bands carry less energy in ordinary speech.
        low_level = min(1.0, (spectrum[1:low].sum() * scale) ** 0.5 * self._gain)
        mid_level = min(1.0, (spectrum[low:high].sum() * scale) ** 0.5 * self._gain * 1.9)
        high_level = min(1.0, (spectrum[high:].sum() * scale) ** 0.5 * self._gain * 3.0)
        return round(float(low_level), 4), round(float(mid_level), 4), round(float(high_level), 4)

    def _publish(self) -> None:
        if not self._pending:
            return
        levels = self._pending
        self._pending = []
        bands = self._pending_bands
        self._pending_bands = []
        if not self._announced:
            # One line per utterance: confirms the player waveform is being fed
            # real output levels, without logging ten times a second.
            self._announced = True
            logger.info(
                "TTS level tap: driving the player waveform (%d ms windows, %d per batch)",
                self._hop_ms,
                max(1, int(round(self._batch_sec / self._window_sec))),
            )
        timing = {}
        if self._play_at is not None:
            timing = dict(play_at=self._play_at, playback_id=self._playback_id)
            self._play_at += len(levels) * self._window_sec
        try:
            self._emit(
                "tts_level",
                {"levels": levels, "bands": bands, "hop_ms": self._hop_ms, "at": time.time(), **timing},
            )
        except Exception as error:
            logger.debug("TTS level tap: emit failed (%s)", error)


def rms_to_levels(data: Any, sample_rate: int, gain: float = DEFAULT_GAIN,
                  window_sec: float = WINDOW_SEC) -> list[float]:
    """Convenience helper (tests and tooling): whole-buffer RMS windows."""
    collected: list[float] = []

    def _collect(_event: str, payload: dict) -> None:
        collected.extend(payload.get("levels") or [])

    tap = TtsLevelTap(_collect, gain=gain, window_sec=window_sec, batch_sec=window_sec)
    tap.feed(data, sample_rate)
    tap.flush()
    return collected
