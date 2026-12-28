"""Tests for StreamingPttTranscriber and WhisperSTTService streaming PTT integration."""

from __future__ import annotations

import asyncio
import math
import struct
import time
from types import SimpleNamespace

from distr.core.audio.streaming_ptt_transcriber import StreamingPttTranscriber
from distr.core.agent.services.stt.whisper import WhisperSTTService


def _tone_pcm(duration_ms: int, amplitude: int = 8000, rate: int = 16_000, freq: float = 440.0) -> bytes:
    n_samples = int(rate * duration_ms / 1000)
    samples = [
        int(amplitude * math.sin(2.0 * math.pi * freq * i / rate))
        for i in range(n_samples)
    ]
    return struct.pack(f"<{n_samples}h", *samples)


def _quiet_pcm(duration_ms: int, rate: int = 16_000) -> bytes:
    n_samples = int(rate * duration_ms / 1000)
    return b"\x00\x00" * n_samples


def _feed_in_chunks(transcriber: StreamingPttTranscriber, pcm: bytes, chunk_ms: int = 60, rate: int = 16_000) -> None:
    step = int(rate * chunk_ms / 1000) * 2
    for i in range(0, len(pcm), step):
        transcriber.feed(pcm[i : i + step])


def test_multi_clause_dictation_commits_during_hold_and_chains_prompt():
    async def run():
        calls: list[tuple[int, str]] = []
        replies = iter(["First sentence.", "Second sentence."])

        async def fake_stt(pcm: bytes, rate: int, prompt: str) -> str:
            calls.append((len(pcm), prompt))
            await asyncio.sleep(0.01)
            return next(replies)

        tr = StreamingPttTranscriber(
            transcribe_fn=fake_stt,
            rate=16_000,
            commit_pause_ms=350,
            min_commit_ms=2_200,
            early_pause_ms=220,
        )

        # Clause 1: 2.5s speech + 420ms pause -> commits while still holding key
        _feed_in_chunks(tr, _tone_pcm(2500))
        _feed_in_chunks(tr, _quiet_pcm(420))
        await asyncio.sleep(0.05)

        assert tr.stats.clauses_committed == 1
        assert len(calls) == 1
        assert calls[0][1] == ""

        # Clause 2: 2.5s speech + 420ms pause -> commits with Clause 1 as prompt
        _feed_in_chunks(tr, _tone_pcm(2500))
        _feed_in_chunks(tr, _quiet_pcm(420))
        await asyncio.sleep(0.05)

        assert tr.stats.clauses_committed == 2
        assert len(calls) == 2
        assert calls[1][1] == "First sentence."

        # Release: remaining tail is pure silence -> 0 extra STT calls!
        t0 = time.perf_counter()
        result = await tr.finalize()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        assert result == "First sentence. Second sentence."
        assert len(calls) == 2
        assert tr.stats.silent_tail_skipped == 1
        assert tr.stats.tail_transcribed == 0
        assert elapsed_ms < 50.0

    asyncio.run(run())


def test_early_tail_is_promoted_to_clause_commit_without_duplicate_work():
    async def run():
        call_count = 0

        async def fake_stt(pcm: bytes, rate: int, prompt: str) -> str:
            nonlocal call_count
            call_count += 1
            await asyncio.sleep(0.02)
            return "Promoted clause."

        tr = StreamingPttTranscriber(
            transcribe_fn=fake_stt,
            rate=16_000,
            commit_pause_ms=360,
            min_commit_ms=2_200,
            early_pause_ms=210,
        )

        # 2.4s speech + 240ms quiet triggers speculative early tail
        _feed_in_chunks(tr, _tone_pcm(2400))
        _feed_in_chunks(tr, _quiet_pcm(240))
        assert tr.stats.early_tail_started == 1
        assert tr.stats.clauses_committed == 0

        # Another 150ms quiet crosses commit_pause_ms -> promotes early task!
        _feed_in_chunks(tr, _quiet_pcm(150))
        await asyncio.sleep(0.05)

        assert tr.stats.clauses_committed == 1
        assert tr.stats.early_tail_promoted == 1
        assert call_count == 1

        result = await tr.finalize()
        assert result == "Promoted clause."
        assert call_count == 1

    asyncio.run(run())


def test_short_utterance_uses_speculative_early_tail_on_release():
    async def run():
        calls = 0

        async def fake_stt(pcm: bytes, rate: int, prompt: str) -> str:
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.01)
            return "Continue."

        tr = StreamingPttTranscriber(
            transcribe_fn=fake_stt,
            rate=16_000,
            commit_pause_ms=350,
            min_commit_ms=2_200,
            early_pause_ms=210,
        )

        # Short 900ms speech + 240ms quiet before release
        _feed_in_chunks(tr, _tone_pcm(900))
        _feed_in_chunks(tr, _quiet_pcm(240))
        await asyncio.sleep(0.03)
        # Add 60ms more quiet (still below commit_pause_ms) before releasing
        _feed_in_chunks(tr, _quiet_pcm(60))

        result = await tr.finalize()
        assert result == "Continue."
        assert calls == 1
        assert tr.stats.early_tail_used == 1

    asyncio.run(run())


def test_soft_trailing_speech_invalidates_early_tail_and_retranscribes():
    async def run():
        seen_lengths: list[int] = []

        async def fake_stt(pcm: bytes, rate: int, prompt: str) -> str:
            seen_lengths.append(len(pcm))
            await asyncio.sleep(0.01)
            return "open it" if len(seen_lengths) == 1 else "open it and close it"

        tr = StreamingPttTranscriber(
            transcribe_fn=fake_stt,
            rate=16_000,
            commit_pause_ms=350,
            min_commit_ms=2_200,
            early_pause_ms=210,
        )

        _feed_in_chunks(tr, _tone_pcm(900))
        _feed_in_chunks(tr, _quiet_pcm(240))
        await asyncio.sleep(0.03)
        assert tr.stats.early_tail_started == 1

        # Soft trailing speech (amplitude ~500 => ~-36 dBFS, above after_min_db)
        _feed_in_chunks(tr, _tone_pcm(300, amplitude=500))
        assert tr.stats.early_tail_discarded == 1

        result = await tr.finalize()
        assert result == "open it and close it"
        assert len(seen_lengths) == 2
        assert seen_lengths[1] > seen_lengths[0]

    asyncio.run(run())


def test_continuous_monologue_forces_low_energy_split():
    async def run():
        calls: list[int] = []

        async def fake_stt(pcm: bytes, rate: int, prompt: str) -> str:
            calls.append(len(pcm))
            await asyncio.sleep(0.005)
            return f"part-{len(calls)}"

        tr = StreamingPttTranscriber(
            transcribe_fn=fake_stt,
            rate=16_000,
            commit_pause_ms=350,
            min_commit_ms=2_000,
            max_segment_ms=5_000,
            early_pause_ms=220,
        )

        # 4.2s continuous speech, 120ms dip (too short for pause commit), then 1.2s more speech
        _feed_in_chunks(tr, _tone_pcm(4200, amplitude=9000))
        _feed_in_chunks(tr, _tone_pcm(120, amplitude=400))
        _feed_in_chunks(tr, _tone_pcm(1200, amplitude=9000))
        await asyncio.sleep(0.04)

        assert tr.stats.forced_splits == 1
        assert tr.stats.clauses_committed == 1
        assert len(calls) == 1

        result = await tr.finalize()
        assert result == "part-1 part-2"
        assert len(calls) == 2

    asyncio.run(run())


def test_whisper_stt_service_uses_streaming_ptt_end_to_end():
    async def run():
        prompts_seen: list[str] = []
        replies = iter(["Hello team.", "Let's ship this."])

        class _FakeModel:
            def transcribe(self, _audio_np, **kwargs):
                prompts_seen.append(kwargs.get("initial_prompt", ""))
                return [SimpleNamespace(text=next(replies))]

        service = object.__new__(WhisperSTTService)
        service.model = _FakeModel()
        service.model_path = "large-v3-turbo-q5_0"
        service._stt_cancelled = False
        service._min_audio_duration_ms = 1000
        service._is_hands_free = False
        service._is_dictating = False
        service._audio_artifacts = set()
        service._filler_words = set()
        service._ptt_active = True
        service._ptt_capture = {"valid": True}
        service._ptt_buffer_accumulator = []
        service._streaming_ptt_enabled = True
        service._streaming_ptt = None
        service._streaming_ptt_capture = None
        service._init_streaming_ptt()

        pushed = []

        async def fake_push(frame, direction=None):
            pushed.append(frame)

        service.push_frame = fake_push

        # Simulate streaming PTT capture: two clauses separated by natural pauses
        service._streaming_ptt_capture = service._ptt_capture
        chunk1 = _tone_pcm(3200) + _quiet_pcm(620)
        chunk2 = _tone_pcm(3200) + _quiet_pcm(620)
        for blob in (chunk1, chunk2):
            step = 16000 * 2 * 60 // 1000
            for i in range(0, len(blob), step):
                part = blob[i : i + step]
                service._ptt_buffer_accumulator.append(part)
                service._streaming_ptt.feed(part)
            await asyncio.sleep(0.05)

        await service._process_ptt_buffer_immediate(direction="downstream")

        transcripts = [getattr(f, "text", None) for f in pushed if hasattr(f, "text")]
        assert transcripts == ["Hello team. Let's ship this."]
        assert prompts_seen == ["", "Hello team."]

    asyncio.run(run())


def test_interruption_frame_during_active_agent_ptt_does_not_wipe_streaming_buffer():
    from pipecat.frames.frames import InputAudioRawFrame, InterruptionFrame
    from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

    async def run():
        svc = object.__new__(WhisperSTTService)
        FrameProcessor.__init__(svc)
        svc._ptt_active = True
        svc._ptt_capture = {"valid": True}
        svc._ptt_buffer_accumulator = []
        svc._is_hands_free = False
        svc._is_dictating = False
        svc._streaming_ptt_enabled = True
        svc._streaming_ptt_capture = None
        svc._record_echo_frame_metrics = lambda: None
        svc._event_loop = None
        svc._pipeline_direction = None
        svc._is_muted = False
        svc._stt_cancelled = False
        svc._pending_interruption = False
        svc._pending_ptt_process = False
        svc._user_speaking = False
        svc._audio_buffer = []
        svc._pre_buffer = []

        async def fake_transcribe(pcm: bytes, rate: int, prompt: str) -> str:
            return f"bytes={len(pcm)}"

        svc._streaming_ptt = StreamingPttTranscriber(transcribe_fn=fake_transcribe)

        async def fake_push(frame, direction=None):
            return None

        svc.push_frame = fake_push

        first_half = _tone_pcm(1200)
        second_half = _tone_pcm(1200)
        await svc.process_frame(InputAudioRawFrame(audio=first_half, sample_rate=16000, num_channels=1), FrameDirection.DOWNSTREAM)
        # Agent PTT sends an InterruptionFrame mid-capture to stop TTS — must NOT wipe streaming buffer!
        await svc.process_frame(InterruptionFrame(), FrameDirection.DOWNSTREAM)
        await svc.process_frame(InputAudioRawFrame(audio=second_half, sample_rate=16000, num_channels=1), FrameDirection.DOWNSTREAM)

        assert svc._streaming_ptt_capture is svc._ptt_capture
        assert svc._streaming_ptt.buffered_bytes == len(first_half) + len(second_half)

    asyncio.run(run())
