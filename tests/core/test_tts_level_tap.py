"""TTS output level tap: the bridge that makes the player react to real audio."""

from __future__ import annotations

import math

import pytest

from distr.core.agent.tts_level import BATCH_SEC, DEFAULT_GAIN, WINDOW_SEC, TtsLevelTap, rms_to_levels

SR = 24000


def _sine(seconds: float, amplitude: float, freq: float = 440.0, sr: int = SR) -> list[float]:
    total = int(seconds * sr)
    return [
        amplitude * math.sin(2.0 * math.pi * freq * i / sr)
        for i in range(total)
    ]


def test_levels_track_signal_amplitude():
    # RMS of a sine at amplitude A is A/sqrt(2).
    levels = rms_to_levels(_sine(0.2, 0.30), SR)
    assert levels, "tap produced no windows"
    expected = min(1.0, 0.30 / math.sqrt(2.0) * DEFAULT_GAIN)
    assert all(abs(value - expected) < 0.05 for value in levels), levels


def test_quiet_and_silent_windows_stay_low():
    quiet = rms_to_levels(_sine(0.1, 0.01), SR)
    assert max(quiet) < 0.08
    silent = rms_to_levels([0.0] * (SR // 10), SR)
    assert max(silent) == pytest.approx(0.0, abs=1e-6)


@pytest.mark.parametrize(("frequency", "active_band"), [(200, 0), (850, 1), (3100, 2)])
def test_frequency_levels_separate_low_mid_and_high_tones(frequency, active_band):
    emitted = []
    tap = TtsLevelTap(lambda _, payload: emitted.append(payload))
    tap.feed(_sine(0.12, 0.15, frequency), SR)
    tap.flush()

    for event in emitted:
        assert len(event["bands"]) == len(event["levels"])
        for sample in event["bands"]:
            assert sample[active_band] > 0.3
            assert sum(level for band, level in enumerate(sample) if band != active_band) < 0.025


def test_batches_are_emitted_at_the_configured_rate():
    emitted: list[dict] = []

    tap = TtsLevelTap(lambda event, payload: emitted.append(payload))
    tap.feed(_sine(1.0, 0.25), SR)
    tap.flush()

    per_batch = int(round(BATCH_SEC / WINDOW_SEC))
    assert len(emitted) >= 1
    for payload in emitted[:-1]:
        assert len(payload["levels"]) == per_batch
    assert emitted[0]["hop_ms"] == int(round(WINDOW_SEC * 1000))
    assert 0.0 <= emitted[0]["levels"][0] <= 1.0


def test_flush_emits_partial_window_and_batch():
    emitted: list[dict] = []
    tap = TtsLevelTap(lambda event, payload: emitted.append(payload))
    # Shorter than one batch: nothing yet, then a flush pushes it out.
    tap.feed(_sine(BATCH_SEC * 0.75, 0.2), SR)
    assert not emitted
    tap.flush()
    assert emitted and emitted[0]["levels"]


def test_malformed_audio_never_breaks_playback():
    emitted: list[dict] = []
    tap = TtsLevelTap(lambda event, payload: emitted.append(payload))
    tap.feed(None, SR)
    tap.feed([0.1, 0.2], 0)
    tap.feed([0.1, "x", 0.2], SR)   # garbage sample: dropped, not raised
    tap.flush()


def test_level_event_shape_matches_gui_handler():
    captured: list[tuple[str, dict]] = []
    tap = TtsLevelTap(lambda event, payload: captured.append((event, payload)))
    tap.feed(_sine(0.25, 0.4), SR)
    tap.flush()
    event, payload = captured[0]
    assert event == "tts_level"
    assert set(payload) >= {"levels", "hop_ms"}
    assert isinstance(payload["levels"], list)
