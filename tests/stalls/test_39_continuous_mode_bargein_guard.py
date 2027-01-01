"""Regression tests for continuous-mode TTS interruption / barge-in echo guard.

Verifies:
- In hands-free (continuous) mode while TTS is playing, raw VAD InterruptionFrames
  whose measured post-AEC residual RMS is below the echo floor are swallowed
  instead of killing TTS playback.
- When bargein_mode == 'off', raw InterruptionFrames during TTS are swallowed.
- Genuine human speech clearing the echo floor (or intentional _push_bargein_interruption)
  still interrupts TTS immediately.
"""

from __future__ import annotations

from collections import deque
from types import SimpleNamespace


def _make_dummy_stt():
    from distr.core.agent.services.stt.base import BaseSTTService

    class _DummySTT(BaseSTTService):
        async def run_stt(self, audio):
            if False:
                yield audio

    return _DummySTT.__new__(_DummySTT)


def test_hands_free_swallows_echo_only_interruption_during_tts() -> None:
    from distr.core.agent.libs import InterruptionFrame

    svc = _make_dummy_stt()
    svc._is_hands_free = True
    svc._is_dictating = False
    svc._ptt_active = False
    svc._bargein_mode = "smart"
    svc._tts_interrupted = False
    svc._aec_ref_buf = SimpleNamespace(is_active=True)
    svc._echo_floor_rms = 0.035
    svc._echo_floor_multiplier = 1.8
    svc._echo_floor_min = 0.04
    svc._recent_residual_rms = deque([0.015, 0.018, 0.020, 0.016, 0.017], maxlen=5)
    events: list = []
    svc.event_queue = SimpleNamespace(put=lambda item, block=False: events.append(item))

    # Echo-only residual (mean ~0.017 < threshold 0.063) -> MUST be swallowed, TTS NOT stopped
    assert svc._should_filter_interruption(InterruptionFrame()) is True
    assert events == []

    # Real speech residual (mean 0.14 >= threshold 0.063) -> MUST pass through and notify stop
    svc._recent_residual_rms = deque([0.14, 0.15, 0.13, 0.14, 0.14], maxlen=5)
    assert svc._should_filter_interruption(InterruptionFrame()) is False
    assert len(events) == 1 and events[0][0] == "tts_stopped"


def test_bargein_mode_off_swallows_interruption_during_tts() -> None:
    from distr.core.agent.libs import InterruptionFrame

    svc = _make_dummy_stt()
    svc._is_hands_free = True
    svc._is_dictating = False
    svc._ptt_active = False
    svc._bargein_mode = "off"
    svc._tts_interrupted = False
    svc._aec_ref_buf = SimpleNamespace(is_active=True)
    events: list = []
    svc.event_queue = SimpleNamespace(put=lambda item, block=False: events.append(item))

    assert svc._should_filter_interruption(InterruptionFrame()) is True
    assert events == []
