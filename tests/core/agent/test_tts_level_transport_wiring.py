"""The TTS level tap must fire from the real output transports' write path.

These tests drive the actual writer classes the pipeline uses, with a stub
transport, so they catch wiring mistakes (tap not fed, wrong sample rate, no
flush) that a unit test on the tap alone would miss.
"""

from __future__ import annotations

import asyncio
import math

import numpy as np
import pytest

pytest.importorskip("pipecat")

from distr.core.agent.libs import AudioRawFrame
from distr.core.agent.sd_apm_transport import SdApmOutputTransport, _OutputBuffer
from distr.core.agent.macos_vpio_transport import MacOsVpioOutputTransport, VPIO_SAMPLE_RATE


def _sine_pcm(seconds: float, sr: int, amplitude: float = 0.3) -> bytes:
    total = int(seconds * sr)
    samples = [
        amplitude * math.sin(2.0 * math.pi * 220.0 * i / sr)
        for i in range(total)
    ]
    return (np.array(samples, dtype=np.float32) * 32767.0).astype(np.int16).tobytes()


class _Events:
    def __init__(self) -> None:
        self.captured: list[tuple[str, dict]] = []

    def put(self, item, block: bool = True) -> None:  # mimics multiprocessing.Queue
        self.captured.append(item)

    def tts_levels(self) -> list[float]:
        levels: list[float] = []
        for event, payload in self.captured:
            if event == "tts_level":
                levels.extend(payload.get("levels") or [])
        return levels


class _VpioTransport:
    def __init__(self) -> None:
        self._output_sample_rate = 16000
        self._playback_id = "pb-test"
        self._ref_buf = None
        self._event_queue = _Events()
        self.sent: list[bytes] = []

    def new_playback_id(self) -> None:
        self._playback_id = "pb-test"

    async def _ensure_helper_started(self) -> None:
        return None

    def _send_volume_sync(self, volume: float) -> None:
        return None

    async def _send_audio(self, pcm: bytes) -> None:
        self.sent.append(pcm)


class _SdApmTransport:
    def __init__(self) -> None:
        self._output_sample_rate = 16000
        self._actual_output_rate = 16000
        self._playback_id = "pb-test"
        self._ref_buf = None
        self._out_buf = _OutputBuffer()
        self._event_queue = _Events()

    def new_playback_id(self) -> None:
        self._playback_id = "pb-test"


def test_vpio_output_transport_emits_tts_levels():
    transport = _VpioTransport()
    writer = MacOsVpioOutputTransport(transport)
    events = transport._event_queue

    audio = _sine_pcm(0.5, 16000, amplitude=0.3)
    frame = AudioRawFrame(audio=audio, sample_rate=16000, num_channels=1)
    asyncio.get_event_loop_policy().new_event_loop().run_until_complete(writer._write(frame))
    writer._level_tap.flush()

    levels = events.tts_levels()
    assert levels, "vpio write path produced no tts_level events"
    assert events.captured[0][0] == "tts_started"
    expected = min(1.0, 0.3 / math.sqrt(2.0) * 3.6)
    assert any(abs(value - expected) < 0.08 for value in levels), levels[:6]
    assert transport.sent, "audio should still reach the output"


def test_sdapm_output_transport_emits_tts_levels():
    transport = _SdApmTransport()
    writer = SdApmOutputTransport(transport)

    audio = _sine_pcm(0.5, 16000, amplitude=0.25)
    frame = AudioRawFrame(audio=audio, sample_rate=16000, num_channels=1)
    writer._write(frame)
    writer._level_tap.flush()

    levels = [v for e, p in transport._event_queue.captured if e == "tts_level" for v in p["levels"]]
    assert levels, "sdapm write path produced no tts_level events"
    expected = min(1.0, 0.25 / math.sqrt(2.0) * 3.6)
    assert any(abs(value - expected) < 0.08 for value in levels), levels[:6]


def test_transports_report_vpio_rate_for_the_tap():
    """The tap must be told the rate of the samples it is given, not the frame's."""
    transport = _VpioTransport()
    transport._output_sample_rate = 24000   # frame rate differs from the VPIO rate
    writer = MacOsVpioOutputTransport(transport)

    assert VPIO_SAMPLE_RATE != transport._output_sample_rate
    seen: list[tuple[int, int]] = []
    writer._level_tap.feed = lambda data, rate: seen.append((len(data), rate))

    audio = _sine_pcm(0.25, 16000, amplitude=0.2)
    frame = AudioRawFrame(audio=audio, sample_rate=16000, num_channels=1)
    asyncio.get_event_loop_policy().new_event_loop().run_until_complete(writer._write(frame))

    assert seen, "tap was never fed"
    assert seen[0][1] == VPIO_SAMPLE_RATE


def test_elevenlabs_pcm_drives_avatar_levels_without_phone_timing():
    from types import SimpleNamespace
    from distr.core.agent.services.tts.elevenlabs import ElevenLabsTTSService
    from distr.gui.oracle.lip_sync import MouthMotionGraph

    service = SimpleNamespace(_speech_volume=1.0, _frame_id_counter=0)
    frame = ElevenLabsTTSService._pcm_frame(service, _sine_pcm(.3, 24000))
    transport = _VpioTransport()
    writer = MacOsVpioOutputTransport(transport)
    asyncio.run(writer._write(frame))
    writer._level_tap.flush()
    events = transport._event_queue.captured
    assert not any(name == "tts_phones" for name, _ in events)
    batches = [payload for name, payload in events if name == "tts_level"]
    now = batches[0]["play_at"]
    graph = MouthMotionGraph(clock=lambda: now)
    for batch in batches:
        graph.push_levels(batch["levels"], bands=batch.get("bands"),
                          hop_ms=batch["hop_ms"], play_at=batch["play_at"])
    apertures = []
    for _ in range(20):
        now += .01
        apertures.append(graph.advance().openness)
    assert max(apertures) > .1
