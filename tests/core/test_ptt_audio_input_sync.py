"""Regression tests for PTT / dictation mic resume after idle pause."""

import asyncio
import inspect
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

from distr.core.agent import command_handler
from distr.core.agent.session import AgentSession


def _session_with_input_transport(input_transport):
    session = SimpleNamespace(
        transport=SimpleNamespace(input=lambda: input_transport),
        runner=SimpleNamespace(_loop=None),
        _main_loop=None,
        logger=MagicMock(),
    )
    return session


def test_pipeline_start_keeps_input_enabled_until_transport_is_warm():
    source = inspect.getsource(AgentSession._run_pipeline)

    assert '_schedule_audio_input_idle_pause(' in source
    assert '"pipeline_start_warmup"' in source
    assert '_sync_audio_input_power(self, "pipeline_start")' not in source


def test_set_audio_input_active_skips_resume_when_healthy():
    input_transport = MagicMock()
    input_transport.get_input_health.return_value = {
        "enabled": True,
        "stream_active": True,
        "audio_task_alive": True,
        "stream_callbacks_stale": False,
    }

    command_handler._set_audio_input_active(
        _session_with_input_transport(input_transport),
        True,
        "test",
    )

    input_transport.resume_input.assert_not_called()


def test_set_audio_input_active_resumes_when_callbacks_stale():
    input_transport = MagicMock()
    input_transport.get_input_health.return_value = {
        "enabled": True,
        "stream_active": True,
        "audio_task_alive": True,
        "stream_callbacks_stale": True,
    }

    command_handler._set_audio_input_active(
        _session_with_input_transport(input_transport),
        True,
        "test",
    )

    input_transport.resume_input.assert_called_once()


def test_set_audio_input_active_runs_async_resume_on_the_agent_loop():
    async def scenario():
        resumed = asyncio.Event()

        async def resume_input():
            resumed.set()

        session = _session_with_input_transport(SimpleNamespace(resume_input=resume_input))
        session._main_loop = asyncio.get_running_loop()
        command_handler._set_audio_input_active(session, True, "pipeline_ready")
        await asyncio.wait_for(resumed.wait(), timeout=1)

    asyncio.run(scenario())


def test_resume_after_wake_reopens_mic_and_hands_free_socket():
    input_transport = MagicMock()
    input_transport.get_input_health.return_value = {
        "enabled": True,
        "stream_active": True,
        "audio_task_alive": True,
        "stream_callbacks_stale": False,
    }
    stt = MagicMock()
    s2s = MagicMock()
    s2s._enabled = True
    session = _session_with_input_transport(input_transport)
    session.is_listening = True
    session.is_hands_free = True
    session.ptt_active = False
    session.is_dictating = False
    session.stt_service = stt
    session.s2s_service = s2s

    command_handler._cmd_resume_after_wake(session, {})

    input_transport.resume_input.assert_called_once()
    stt.request_realtime_reconnect.assert_called_once()
    s2s._schedule_coro.assert_called_once()


def test_set_audio_input_active_force_resumes_even_when_healthy():
    input_transport = MagicMock()
    input_transport.get_input_health.return_value = {
        "enabled": True,
        "stream_active": True,
        "audio_task_alive": True,
        "stream_callbacks_stale": False,
    }

    command_handler._set_audio_input_active(
        _session_with_input_transport(input_transport),
        True,
        "push_to_talk_start",
        force=True,
    )

    input_transport.resume_input.assert_called_once()


def test_ptt_start_forces_mic_resume_before_stt_arms():
    input_transport = MagicMock()
    input_transport.get_input_health.return_value = {
        "enabled": True,
        "stream_active": True,
        "audio_task_alive": True,
        "stream_callbacks_stale": False,
    }
    stt_service = MagicMock()
    stt_service._FrameProcessor__started = True
    calls = []

    def _set_ptt(active, *, queue_interruption=False):
        calls.append(("set_ptt", active, queue_interruption))

    stt_service.set_ptt_active.side_effect = _set_ptt

    session = SimpleNamespace(
        transport=SimpleNamespace(input=lambda: input_transport),
        runner=SimpleNamespace(_loop=None),
        _main_loop=None,
        logger=MagicMock(),
        ptt_active=False,
        tts_service=None,
        stt_service=stt_service,
        llm_service=None,
    )

    command_handler._cmd_push_to_talk_start(session, {})

    input_transport.resume_input.assert_called_once()
    assert calls == [("set_ptt", True, True)]
    assert session.ptt_active is True


def test_ptt_start_with_running_loop_does_not_break_asyncio_scope():
    """Regression: inner `import asyncio` made module asyncio unbound on the success path."""
    input_transport = MagicMock()
    input_transport.get_input_health.return_value = {
        "enabled": True,
        "stream_active": True,
        "audio_task_alive": True,
        "stream_callbacks_stale": False,
    }
    loop = MagicMock()
    loop.is_running.return_value = True
    loop.call_later = MagicMock()
    loop.call_soon_threadsafe.side_effect = lambda cb, *args: cb(*args) if callable(cb) else None

    stt_service = MagicMock()
    stt_service._FrameProcessor__started = True
    stt_service.push_interruption_task_frame_and_wait = MagicMock(return_value=None)

    session = SimpleNamespace(
        transport=SimpleNamespace(input=lambda: input_transport),
        runner=SimpleNamespace(_loop=loop),
        _main_loop=None,
        logger=MagicMock(),
        ptt_active=False,
        tts_service=None,
        stt_service=stt_service,
        llm_service=None,
    )

    command_handler._cmd_push_to_talk_start(session, {})

    loop.call_soon_threadsafe.assert_called()
    assert session.ptt_active is True


def test_dictation_ptt_start_skips_agent_interrupt_path():
    input_transport = MagicMock()
    stt_service = MagicMock()
    stt_service._FrameProcessor__started = True
    llm_service = SimpleNamespace(_one_shot_dictation_armed=True, _cancelled=False)
    session = SimpleNamespace(
        transport=SimpleNamespace(input=lambda: input_transport),
        runner=SimpleNamespace(_loop=MagicMock()),
        _main_loop=None,
        logger=MagicMock(),
        ptt_active=False,
        tts_service=None,
        stt_service=stt_service,
        llm_service=llm_service,
    )

    command_handler._cmd_push_to_talk_start(session, {"for_dictation": True})

    stt_service.set_ptt_active.assert_called_once_with(True, queue_interruption=False)
    assert session.ptt_active is True
    assert llm_service._cancelled is False


def test_agent_ptt_invalidates_queued_synthesis_before_new_response():
    from distr.core.agent.services.tts.tts_pipeline_mixin import TTSPipelineMixin

    tts = TTSPipelineMixin()
    tts._init_tts_pipeline_state()
    tts._cancelled = False
    tts._text_buffer = "Old speech"
    session = _session_with_input_transport(MagicMock())
    session.tts_service = tts
    session.llm_service = None
    session.stt_service = None
    generation = tts._tts_generation

    command_handler._cmd_push_to_talk_start(session, {})
    tts.reset_tts_response_start()

    assert tts._tts_generation > generation
    assert tts._text_buffer == ""
