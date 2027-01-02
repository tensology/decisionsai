"""Regression tests for PTT/dictation opening-word preservation and trailing-audio drain."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

from distr.core.agent import command_handler
from distr.core.agent.libs import InputAudioRawFrame
from distr.core.agent.services.stt.whisper import WhisperSTTService
from distr.core.audio.streaming_ptt_transcriber import StreamingPttTranscriber


def _bare_whisper_stt(transcribe_fn) -> WhisperSTTService:
    stt = WhisperSTTService.__new__(WhisperSTTService)
    stt._audio_buffer = []
    stt._ptt_buffer_accumulator = []
    from collections import deque
    stt._pre_buffer = deque(maxlen=15)
    stt._user_speaking = False
    stt._ptt_active = False
    stt._is_hands_free = False
    stt._is_dictating = False
    stt._stt_cancelled = False
    stt._pending_interruption = False
    stt._pending_ptt_process = False
    stt._ptt_flush_scheduled = False
    stt._ptt_capture = {"valid": True}
    stt._continuous_capture_epoch = 0
    stt._aec_ref_buf = None
    stt._aec_filter = None
    stt._audio_timing = None
    stt._echo_dominance_history = deque(maxlen=15)
    stt._recent_residual_rms = deque(maxlen=10)
    stt._pipeline_direction = None
    stt._event_loop = None
    stt._current_stt_task = None
    stt.event_queue = MagicMock()
    stt._min_audio_duration_ms = 1000
    stt._streaming_ptt_enabled = True
    stt._streaming_ptt = StreamingPttTranscriber(transcribe_fn=transcribe_fn, rate=16000)
    stt._streaming_ptt_capture = None
    stt._should_filter_interruption = lambda _frame: False
    async def _noop(*_args, **_kwargs):
        return False
    stt._handle_pending_interruption = _noop
    stt._store_pipeline_context = lambda _dir: None
    stt._handle_speaking_started = _noop
    stt._handle_speaking_stopped = _noop
    stt._record_echo_frame_metrics = lambda: None
    return stt


def test_agent_ptt_clears_stt_cancelled_on_first_chunk_so_opening_clause_transcribes():
    """Agent PTT sets _stt_cancelled=True on start to abort prior turns; first live
    audio chunk of the new turn MUST clear it so StreamingPttTranscriber does not
    silently drop opening clauses as empty strings."""
    async def run():
        seen_cancelled = []

        async def fake_transcribe(pcm, rate=16000, initial_prompt=""):
            seen_cancelled.append(stt._stt_cancelled)
            return "" if stt._stt_cancelled else "opening words"

        stt = _bare_whisper_stt(fake_transcribe)
        stt.set_ptt_active(True, queue_interruption=True)
        assert stt._stt_cancelled is True

        chunk = b"\x01\x02" * 320
        await stt.process_frame(InputAudioRawFrame(audio=chunk, sample_rate=16000, num_channels=1), None)

        assert stt._stt_cancelled is False
        assert stt._streaming_ptt.buffered_bytes == len(chunk)
        result = await fake_transcribe(chunk)
        assert result == "opening words"
        assert seen_cancelled == [False]

    asyncio.run(run())


def test_idle_pre_buffer_prepends_chronologically_before_first_ptt_chunk():
    async def run():
        async def fake_transcribe(pcm, rate=16000, initial_prompt=""):
            return "hello"

        stt = _bare_whisper_stt(fake_transcribe)
        pre1 = b"\x11\x00" * 160
        pre2 = b"\x22\x00" * 160
        first_ptt = b"\x33\x00" * 160

        # Idle PTT mode still feeds _pre_buffer
        await stt.process_frame(InputAudioRawFrame(audio=pre1, sample_rate=16000, num_channels=1), None)
        await stt.process_frame(InputAudioRawFrame(audio=pre2, sample_rate=16000, num_channels=1), None)
        assert list(stt._pre_buffer) == [pre1, pre2]

        stt.set_ptt_active(True, queue_interruption=True)
        await stt.process_frame(InputAudioRawFrame(audio=first_ptt, sample_rate=16000, num_channels=1), None)

        assert stt._ptt_buffer_accumulator == [pre1, pre2, first_ptt]
        assert stt._streaming_ptt.buffered_bytes == len(pre1) + len(pre2) + len(first_ptt)
        assert len(stt._pre_buffer) == 0

    asyncio.run(run())


def test_ptt_stop_defers_for_trailing_audio_drain_even_when_audio_present():
    loop = MagicMock()
    loop.is_running.return_value = True
    handle = MagicMock()
    loop.call_later.return_value = handle
    loop.call_soon_threadsafe.side_effect = lambda cb, *args: cb(*args)

    stt = SimpleNamespace(_ptt_buffer_accumulator=[b"\x01\x02" * 320])
    session = SimpleNamespace(
        ptt_active=True,
        _ptt_for_dictation=False,
        is_hands_free=False,
        _ptt_started_at=time.monotonic() - 3.0,
        _ptt_release_handle=None,
        stt_service=stt,
        runner=SimpleNamespace(_loop=loop),
        _main_loop=None,
        logger=MagicMock(),
    )

    command_handler._cmd_push_to_talk_stop(session, {})

    loop.call_later.assert_called_once_with(
        command_handler._PTT_RELEASE_TAIL_SECONDS,
        command_handler._finish_ptt_stop,
        session,
    )
    assert session._ptt_release_handle is handle
    assert session.ptt_active is True
