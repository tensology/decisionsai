"""Push-to-talk from a non-loop thread must schedule onto the stored pipeline loop."""
from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

from distr.core.agent import command_handler
from distr.core.agent.services.stt.base import BaseSTTService
from distr.core.agent.transport import HotSwappableLocalAudioInputTransport


class _DummySTT(BaseSTTService):
    async def run_stt(self, audio_bytes):
        if False:
            yield None


def test_ptt_from_non_loop_thread_does_not_raise_no_running_loop():
    loop = asyncio.new_event_loop()
    started = threading.Event()
    errors: list[BaseException] = []

    def _run_loop():
        asyncio.set_event_loop(loop)
        started.set()
        loop.run_forever()

    thread = threading.Thread(target=_run_loop, name="pipeline-loop", daemon=True)
    thread.start()
    assert started.wait(timeout=2)
    deadline = time.monotonic() + 2
    while not loop.is_running() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert loop.is_running()

    resumed = threading.Event()

    def resume_input():
        try:
            asyncio.get_running_loop()
        except RuntimeError as exc:
            errors.append(exc)
        resumed.set()

    input_transport = SimpleNamespace(
        resume_input=resume_input,
        get_input_health=lambda: {
            "enabled": False,
            "stream_active": False,
            "audio_task_alive": False,
            "stream_callbacks_stale": True,
        },
    )
    stt = _DummySTT(event_queue=MagicMock())
    session = SimpleNamespace(
        transport=SimpleNamespace(input=lambda: input_transport),
        runner=SimpleNamespace(_loop=loop),
        _main_loop=loop,
        logger=MagicMock(),
        ptt_active=False,
        tts_service=None,
        stt_service=stt,
        llm_service=None,
        s2s_service=None,
        is_listening=True,
        is_hands_free=False,
        is_dictating=False,
        _welcome_task=None,
    )

    caller_errors: list[BaseException] = []

    def _press():
        try:
            command_handler._cmd_push_to_talk_start(session, {})
        except BaseException as exc:
            caller_errors.append(exc)

    press = threading.Thread(target=_press, name="qt-hotkey", daemon=True)
    press.start()
    press.join(timeout=2)
    assert not press.is_alive()
    assert caller_errors == []
    assert resumed.wait(timeout=2)
    assert errors == []
    assert stt._event_loop is loop
    assert session.ptt_active is True

    loop.call_soon_threadsafe(loop.stop)
    thread.join(timeout=2)
    loop.close()


def test_audio_task_create_from_non_loop_thread_schedules_onto_stored_loop():
    transport = HotSwappableLocalAudioInputTransport.__new__(HotSwappableLocalAudioInputTransport)
    transport._params = SimpleNamespace(audio_in_enabled=True)
    transport._audio_task = None
    transport._audio_in_queue = None
    transport._paused = False
    created = threading.Event()

    def _create():
        transport._audio_task = object()
        created.set()

    transport._create_audio_task = _create  # type: ignore[method-assign]

    loop = asyncio.new_event_loop()
    ready = threading.Event()

    def _run_loop():
        asyncio.set_event_loop(loop)
        ready.set()
        loop.run_forever()

    thread = threading.Thread(target=_run_loop, daemon=True)
    thread.start()
    assert ready.wait(timeout=2)
    transport._task_manager = SimpleNamespace(get_event_loop=lambda: loop, _loop=loop)

    errors: list[BaseException] = []

    def _off_loop():
        try:
            transport._ensure_audio_task_ready()
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=_off_loop, name="command-worker")
    worker.start()
    worker.join(timeout=2)
    assert errors == []
    assert created.wait(timeout=2)

    loop.call_soon_threadsafe(loop.stop)
    thread.join(timeout=2)
    loop.close()
