"""Tests for cross-platform full-duplex audio transports and turn-taking.

Covers:
- Automatic selection (macOS Core Audio helper, other platforms sounddevice)
- macOS VoiceProcessingIO transport protocol, instant FLUSH on barge-in, post-cut silence guard
- Cross-platform SdApmAudioTransport exact 10 ms reverse-stream framing at 44.1/48 kHz,
  lagged correlation metrics, and instant interruption flush
- LiveKitAECFilter idle cursor drift fix + lagged correlation
- BaseSTTService turn-taking with hardware VPIO AEC metrics
"""

from __future__ import annotations

import asyncio
import queue
import struct
import sys
from types import SimpleNamespace

import numpy as np
import pytest

from distr.core.agent.libs import (
    AudioRawFrame,
    InputAudioRawFrame,
    InterruptionFrame,
    LLMFullResponseStartFrame,
    StartFrame,
    TTSStartedFrame,
)
from distr.core.agent.macos_vpio_transport import (
    MacOsVpioAudioTransport,
    VpioAecMetrics,
    ensure_vpio_helper_binary,
)
from distr.core.agent.sd_apm_transport import (
    SdApmAecMetrics,
    SdApmAudioTransport,
)
from distr.core.agent.session import AgentSession
from distr.core.agent.transport import AudioPlaybackState
from distr.core.audio.echo_canceller import ReferenceBuffer, WebRTCAECFilter
from distr.core.audio.livekit_aec import LiveKitAECFilter


def test_resolve_audio_backend_cross_platform(monkeypatch):
    monkeypatch.delenv("DECISIONS_AUDIO_BACKEND", raising=False)
    sess = object.__new__(AgentSession)

    # macOS auto + legacy 'mediadevices' load the Core Audio path-switching helper.
    monkeypatch.setattr(sys, "platform", "darwin")
    sess.settings = {"audio_backend": "auto"}
    assert sess._resolve_audio_backend() == "vpio"
    sess.settings = {"audio_backend": "mediadevices"}
    assert sess._resolve_audio_backend() == "vpio"

    # Windows auto + legacy 'mediadevices' -> sdapm
    monkeypatch.setattr(sys, "platform", "win32")
    sess.settings = {"audio_backend": "auto"}
    assert sess._resolve_audio_backend() == "sdapm"
    sess.settings = {"audio_backend": "mediadevices"}
    assert sess._resolve_audio_backend() == "sdapm"

    # Linux / Unix -> sdapm
    monkeypatch.setattr(sys, "platform", "linux")
    sess.settings = {"audio_backend": "auto"}
    assert sess._resolve_audio_backend() == "sdapm"

    # Explicit env override wins everywhere
    monkeypatch.setenv("DECISIONS_AUDIO_BACKEND", "portaudio")
    assert sess._resolve_audio_backend() == "portaudio"


def test_sdapm_echo_switch_bypasses_input_and_resumes_processing(monkeypatch):
    transport = SdApmAudioTransport(vad_enabled=False)
    calls = []
    monkeypatch.setattr(transport, "_apm", SimpleNamespace(process_stream=calls.append))
    pcm = np.arange(160, dtype=np.int16)

    transport.set_voice_processing(False)
    assert transport._apm_process_near(pcm) == pcm.tobytes()
    assert calls == []
    transport.set_voice_processing(True)
    transport._apm_process_near(pcm)
    assert len(calls) == 1


@pytest.mark.parametrize("backend", ["livekit", "webrtc"])
def test_portaudio_echo_filters_bypass_and_resume_input(backend):
    ref = ReferenceBuffer(sample_rate=16000)
    ref.set_active(True)
    if backend == "livekit":
        aec = LiveKitAECFilter(reference_buffer=ref, output_sample_rate=16000)
    else:
        aec = WebRTCAECFilter(ref, output_sample_rate=16000, auto_calibrate=False)
    pcm = np.arange(320, dtype=np.int16).tobytes()

    aec.set_voice_processing(False)
    assert asyncio.run(aec.filter(pcm)) == pcm
    assert not aec.last_metrics
    aec.set_voice_processing(True)
    assert len(asyncio.run(aec.filter(pcm))) == len(pcm)
    assert aec.last_metrics


def test_sdapm_reverse_stream_feeds_exact_10ms_16k_frames_from_44100hz():
    """Regression: 44.1 kHz output must downsample BEFORE slicing 160-sample APM frames."""
    ref_buf = ReferenceBuffer(max_duration_secs=1.0, sample_rate=44100)
    transport = SdApmAudioTransport(
        input_sample_rate=16000,
        output_sample_rate=44100,
        vad_enabled=False,
        aec_reference_buffer=ref_buf,
    )
    recorded_frames = []

    class SpyApm:
        def process_reverse_stream(self, frame):
            recorded_frames.append((frame.sample_rate, frame.samples_per_channel, frame.data.nbytes))

        def process_stream(self, frame):
            pass

        def set_stream_delay_ms(self, ms):
            pass

    transport._apm = SpyApm()
    transport._actual_output_rate = 44100
    transport._reverse_down.configure(44100, 16000)

    # Feed 50 ms of 44.1 kHz audio (2205 samples -> ~800 samples @ 16 kHz = 5 x 10 ms frames)
    t = np.arange(2205, dtype=np.float32) / 44100.0
    sine = (np.sin(2 * np.pi * 440.0 * t) * 10000.0).astype(np.int16)
    transport._feed_reverse_16k(sine)

    assert len(recorded_frames) >= 4
    for sr, spc, byte_len in recorded_frames:
        assert sr == 16000
        assert spc == 160
        assert byte_len == 320


def test_sdapm_metrics_lagged_correlation_detects_delayed_echo():
    """Echo delayed by 80 ms must still show strong correlation for smart barge-in."""
    metrics = SdApmAecMetrics()
    rng = np.random.default_rng(42)
    # Build 200 ms of speech-like broadband signal in 10 ms frames @ 16 kHz
    frames = [(rng.normal(0, 0.2, size=160) * 32767).astype(np.int16) for _ in range(20)]
    for f in frames:
        metrics.record_reference(f)

    # Near-end mic picks up frames[10:12] (80 ms behind the newest frame!)
    delayed_echo = np.concatenate(frames[10:12])
    cleaned = np.zeros_like(delayed_echo)
    metrics.record_near(delayed_echo, cleaned)

    last = metrics.last_metrics
    assert last["reference_correlation"] > 0.80
    assert last["erle_db"] > 20.0


def test_sdapm_output_instant_flush_on_interruption():
    evq = queue.Queue()
    ref_buf = ReferenceBuffer(max_duration_secs=1.0, sample_rate=44100)
    transport = SdApmAudioTransport(
        input_sample_rate=16000,
        output_sample_rate=44100,
        vad_enabled=False,
        event_queue=evq,
        aec_reference_buffer=ref_buf,
    )
    out = transport.output()
    out._started = True  # skip opening real PortAudio output stream in unit test

    async def scenario():
        pushed = []

        async def capture_push(frame, direction=None):
            pushed.append(frame)

        out.push_frame = capture_push

        await out.process_frame(LLMFullResponseStartFrame(), None)
        assert out._state == AudioPlaybackState.SYNTHESIZING

        chunk = (np.ones(4410, dtype=np.int16) * 5000).tobytes()
        await out.process_frame(AudioRawFrame(audio=chunk, sample_rate=44100, num_channels=1), None)
        assert out._state == AudioPlaybackState.PLAYING
        assert ref_buf.is_active is True
        assert len(transport._out_buf) > 0

        # User interrupts!
        await out.process_frame(InterruptionFrame(), None)
        assert out._state == AudioPlaybackState.IDLE
        assert out._force_silence is True
        assert ref_buf.is_active is False
        assert len(transport._out_buf) == 0

        # Trailing TTS chunks from the cancelled stream must be dropped.
        await out.process_frame(AudioRawFrame(audio=chunk, sample_rate=44100, num_channels=1), None)
        assert len(transport._out_buf) == 0

        # Next LLM response clears _force_silence and plays cleanly.
        await out.process_frame(LLMFullResponseStartFrame(), None)
        assert out._force_silence is False
        await out.process_frame(AudioRawFrame(audio=chunk, sample_rate=44100, num_channels=1), None)
        assert len(transport._out_buf) > 0

    asyncio.run(scenario())


def test_macos_vpio_output_protocol_and_instant_flush(tmp_path):
    fake_bin = tmp_path / "fake_vpio"
    fake_bin.write_text("#!/bin/sh\nexit 0\n")
    fake_bin.chmod(0o755)

    evq = queue.Queue()
    ref_buf = ReferenceBuffer(max_duration_secs=1.0, sample_rate=44100)
    transport = MacOsVpioAudioTransport(
        pipeline_sample_rate=16000,
        output_sample_rate=44100,
        vad_enabled=False,
        event_queue=evq,
        aec_reference_buffer=ref_buf,
        helper_binary=str(fake_bin),
    )

    sent_packets = []

    class FakeStdin:
        def write(self, data: bytes):
            mtype, mlen = struct.unpack("<BI", data[:5])
            sent_packets.append((mtype, data[5 : 5 + mlen]))

        async def drain(self):
            pass

    transport._proc = SimpleNamespace(stdin=FakeStdin(), stdout=None, returncode=None, pid=9999)
    out = transport.output()
    out._started = True

    async def scenario():
        async def noop_push(frame, direction=None):
            pass

        out.push_frame = noop_push

        await out.process_frame(LLMFullResponseStartFrame(), None)
        await out.process_frame(TTSStartedFrame(), None)
        # Send 100 ms of 44.1 kHz TTS. Standard and AEC paths both use 48 kHz packets.
        chunk = (np.ones(4410, dtype=np.int16) * 4000).tobytes()
        await out.process_frame(AudioRawFrame(audio=chunk, sample_rate=44100, num_channels=1), None)
        assert out._state == AudioPlaybackState.PLAYING
        assert ref_buf.is_active is True
        assert any(t == 0x01 and abs(len(p) - 9600) <= 4 for t, p in sent_packets)
        assert all(kind != 0x05 for kind, _ in sent_packets)

        playback_id = transport._playback_id
        transport.set_voice_processing(True)
        transport.set_voice_processing(False)
        assert sent_packets[-2:] == [(0x05, b"\x01"), (0x05, b"\x00")]
        assert transport._playback_id == playback_id
        assert out._state == AudioPlaybackState.PLAYING

        # Barge-in InterruptionFrame must send FLUSH (0x02) immediately!
        await out.process_frame(InterruptionFrame(), None)
        assert out._state == AudioPlaybackState.IDLE
        assert out._force_silence is True
        assert ref_buf.is_active is False
        assert any(t == 0x02 and p == b"" for t, p in sent_packets)

        # Trailing TTS audio after barge-in is silently dropped (no new SPK packets).
        before_count = len(sent_packets)
        await out.process_frame(AudioRawFrame(audio=chunk, sample_rate=44100, num_channels=1), None)
        assert len(sent_packets) == before_count

    asyncio.run(scenario())


def test_macos_vpio_reapplies_continuous_mode_when_the_helper_starts(monkeypatch):
    sent = []
    launched = []
    helper = SimpleNamespace(
        stdin=SimpleNamespace(write=sent.append), stderr=None, returncode=None, pid=198,
    )

    async def start_helper(*args, **kwargs):
        launched.append(args)
        return helper

    monkeypatch.setattr(asyncio, "create_subprocess_exec", start_helper)
    transport = MacOsVpioAudioTransport(vad_enabled=False, helper_binary="test-vpio")
    transport.set_voice_processing(True)
    assert sent == []

    async def scenario():
        await transport._ensure_helper_started()
        await transport._stderr_task

    asyncio.run(scenario())

    assert launched == [("test-vpio", "--voice-processing")]
    assert struct.pack("<BI", 0x05, 1) + b"\x01" in sent


def test_custom_transports_configure_vad_sample_rate():
    """Regression: custom FrameProcessor transports must set the VAD sample rate.

    Pipecat's BaseInputTransport.start() normally calls set_sample_rate(); the
    bespoke VPIO/sdapm transports do not inherit it, so the VAD silently returned
    0 confidence and continuous mode went deaf (PTT still worked).
    """
    from pipecat.audio.vad.silero import SileroVADAnalyzer

    from distr.core.agent.macos_vpio_transport import MacOsVpioInputTransport
    from distr.core.agent.mediadevices_transport import MediaDevicesInputTransport
    from distr.core.agent.sd_apm_transport import SdApmInputTransport

    class _Stub:
        _pipeline_sample_rate = 16000
        _input_sample_rate = 16000
        _vad_analyzer = None

    for factory in (MacOsVpioInputTransport, SdApmInputTransport, MediaDevicesInputTransport):
        vad = SileroVADAnalyzer()
        assert vad.sample_rate == 0
        inp = factory(_Stub())
        inp._vad = vad
        inp._configure_vad()
        assert vad.sample_rate == 16000

        # The VAD must now accept real frames without the sample-rate error.
        frame = np.zeros(512, dtype=np.int16).tobytes()
        confidence = float(np.asarray(vad.voice_confidence(frame)).reshape(-1)[0])
        assert np.isfinite(confidence)
        assert 0.0 <= confidence <= 1.0


def test_macos_vpio_input_emits_frames_and_configured_vad(tmp_path):
    """End-to-end: helper subprocess -> 16 kHz frames -> VAD at 16 kHz."""
    fake_bin = tmp_path / "fake_vpio"
    fake_bin.write_text("#!/bin/sh\nexit 0\n")
    fake_bin.chmod(0o755)

    from pipecat.audio.vad.silero import SileroVADAnalyzer

    vad = SileroVADAnalyzer()
    transport = MacOsVpioAudioTransport(
        pipeline_sample_rate=16000,
        output_sample_rate=44100,
        vad_enabled=True,
        vad_analyzer=vad,
        helper_binary=str(fake_bin),
    )
    captured = []

    class FakeStdout:
        def __init__(self):
            self._chunks = []
            body = np.zeros(320, dtype=np.int16).tobytes()
            self._chunks.append(struct.pack("<BI", 0x01, len(body)) + body)

        async def readexactly(self, n):
            if not self._chunks:
                raise asyncio.IncompleteReadError(b"", n)
            chunk = self._chunks[0]
            if len(chunk) >= n:
                out, self._chunks[0] = chunk[:n], chunk[n:]
                if not self._chunks[0]:
                    self._chunks.pop(0)
                return out
            raise asyncio.IncompleteReadError(chunk, n)

    transport._proc = SimpleNamespace(
        stdin=None, stdout=FakeStdout(), stderr=None, returncode=None, pid=1234
    )
    inp = transport.input()
    inp._started = True

    async def scenario():
        async def capture(frame, direction=None):
            captured.append(frame)

        inp.push_frame = capture
        inp._configure_vad()
        assert vad.sample_rate == 16000
        task = asyncio.create_task(inp._pump())
        await asyncio.sleep(0.1)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(scenario())
    audio_frames = [f for f in captured if isinstance(f, InputAudioRawFrame)]
    assert audio_frames
    assert audio_frames[0].sample_rate == 16000
    assert audio_frames[0].num_channels == 1


def test_output_transports_emit_transport_tts_started_for_player():
    """Regression: the GUI player only opens for source='transport'.

    The desktop event queue ignores any other tts_started source, so the new
    transports emitting 'macos_vpio'/'sdapm' left audio playing with no player.
    """
    import queue as _queue

    from distr.core.agent.libs import AudioRawFrame, LLMFullResponseStartFrame
    from distr.core.agent.macos_vpio_transport import MacOsVpioAudioTransport
    from distr.core.agent.sd_apm_transport import SdApmAudioTransport
    from distr.core.audio.echo_canceller import ReferenceBuffer

    def _drain_source(evq):
        sources = []
        while True:
            try:
                ev, data = evq.get_nowait()
            except _queue.Empty:
                break
            if ev == "tts_started" and isinstance(data, dict):
                sources.append(data.get("source"))
        return sources

    # sdapm (Windows/Unix path)
    evq = _queue.Queue()
    sd = SdApmAudioTransport(
        input_sample_rate=16000, output_sample_rate=44100, vad_enabled=False,
        event_queue=evq, aec_reference_buffer=ReferenceBuffer(max_duration_secs=1.0, sample_rate=44100),
    )
    out = sd.output()
    out._started = True

    async def run_sd():
        async def noop(frame, direction=None):
            pass

        out.push_frame = noop
        await out.process_frame(LLMFullResponseStartFrame(), None)
        await out.process_frame(AudioRawFrame(audio=b"\x10\x00" * 4410, sample_rate=44100, num_channels=1), None)

    asyncio.run(run_sd())
    assert _drain_source(evq) == ["transport"]

    # macos_vpio
    evq2 = _queue.Queue()
    import struct as _struct

    vp = MacOsVpioAudioTransport(
        pipeline_sample_rate=16000, output_sample_rate=44100, vad_enabled=False,
        event_queue=evq2, aec_reference_buffer=ReferenceBuffer(max_duration_secs=1.0, sample_rate=44100),
        helper_binary="/usr/bin/true",
    )

    class _FakeStdin:
        def write(self, data):
            pass

        async def drain(self):
            pass

    vp._proc = SimpleNamespace(stdin=_FakeStdin(), stdout=None, returncode=None, pid=1)
    vout = vp.output()
    vout._started = True

    async def run_vp():
        async def noop(frame, direction=None):
            pass

        vout.push_frame = noop
        await vout.process_frame(LLMFullResponseStartFrame(), None)
        await vout.process_frame(AudioRawFrame(audio=b"\x10\x00" * 4410, sample_rate=44100, num_channels=1), None)

    asyncio.run(run_vp())
    assert _drain_source(evq2) == ["transport"]


def test_livekit_aec_cursor_does_not_drift_during_silence():
    ref_buf = ReferenceBuffer(max_duration_secs=1.0, sample_rate=44100)
    aec = LiveKitAECFilter(input_sample_rate=16000, output_sample_rate=44100, reference_buffer=ref_buf)

    # While TTS is inactive, _pull_far must return None and keep _far_read reset.
    ref_buf.set_active(False)
    for _ in range(50):
        assert aec._pull_far(160) is None
    assert aec._far_read is None

    # When TTS starts, _pull_far locks onto write_pos cleanly.
    ref_buf.set_active(True)
    ref_buf.push(np.ones(4410, dtype=np.float32) * 0.25)
    far = aec._pull_far(160)
    assert far is not None
    assert far.size == 160
    assert float(np.mean(np.abs(far))) > 0.2

    # When TTS stops again, cursor resets so it never drifts ahead.
    ref_buf.set_active(False)
    assert aec._pull_far(160) is None
    assert aec._far_read is None


def test_stt_smart_bargein_with_hardware_vpio_aec():
    from distr.core.agent.services.stt.base import BaseSTTService

    class DummySTT(BaseSTTService):
        async def run_stt(self, audio: bytes):
            if False:
                yield audio

    stt = DummySTT(is_hands_free=True)
    vpio_metrics = VpioAecMetrics()
    stt._aec_filter = vpio_metrics
    stt._bargein_mode = "smart"

    # Quiet post-VPIO noise floor while TTS speaks -> hold (never self-cut!)
    vpio_metrics.update(in_rms=0.001, out_rms=0.15)
    assert stt._should_hold_bargein() is True

    # Real user voice clearing VPIO -> allow immediate barge-in!
    vpio_metrics.update(in_rms=0.045, out_rms=0.15)
    assert stt._should_hold_bargein() is False

    # Explicit bargein_mode='off' -> always hold.
    stt._bargein_mode = "off"
    assert stt._should_hold_bargein() is True


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS VoiceProcessingIO helper binary build")
def test_macos_vpio_helper_builds_cleanly():
    binary = ensure_vpio_helper_binary()
    assert binary
