from contextvars import copy_context
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from distr.core.agent import command_handler


@pytest.mark.parametrize(
    ("current_chat", "stream_chat", "task_turn", "active_turn", "stopped"),
    [
        (7, 7, (7, 41), None, True),
        (7, None, (7, 41), None, True),
        (7, 7, None, None, True),
        (8, 8, (8, 41), None, False),
        (7, 8, (7, 41), None, False),
        (7, None, (8, 41), None, False),
        (7, 7, (7, 42), None, False),
        (7, None, None, None, False),
        (7, 7, (7, 41), 42, False),
    ],
)
def test_chat_cancel_checks_pipeline_ownership(
    monkeypatch, current_chat, stream_chat, task_turn, active_turn, stopped
):
    from distr.core import chat_turns
    from distr.core.chat_manager import bind_active_chat_turn

    interrupt = MagicMock()
    monkeypatch.setattr(command_handler, "_cmd_interrupt_tts", interrupt)
    monkeypatch.setattr(chat_turns, "latest_active_turn_id", lambda chat_id: active_turn)
    context = copy_context()
    if task_turn:
        context.run(bind_active_chat_turn, *task_turn)
    session = SimpleNamespace(
        chat_manager=SimpleNamespace(get_current_chat=lambda: current_chat),
        llm_service=SimpleNamespace(
            _active_chat_stream_id=stream_chat,
            _active_chat_stream_turn_id=41 if stream_chat else None,
            _generation_task=SimpleNamespace(
                done=lambda: task_turn is None,
                get_context=lambda: context,
            ),
        ),
    )

    assert command_handler.dispatch(session, "cancel_chat_turn", {"chat_id": 7, "turn_id": 41})

    if stopped:
        interrupt.assert_called_once_with(session, {})
    else:
        interrupt.assert_not_called()


def test_delayed_ptt_resume_is_ignored_after_key_release(monkeypatch):
    scheduled = []
    loop = MagicMock()
    loop.is_running.return_value = True
    loop.call_later.side_effect = lambda _delay, callback: scheduled.append(callback)
    set_audio = MagicMock()
    monkeypatch.setattr(command_handler, "_set_audio_input_active", set_audio)
    session = SimpleNamespace(
        is_listening=True,
        is_hands_free=False,
        is_dictating=False,
        ptt_active=False,
        stt_service=None,
        llm_service=None,
        tts_service=None,
        runner=SimpleNamespace(_loop=loop),
        _main_loop=None,
        logger=MagicMock(),
    )

    command_handler._cmd_push_to_talk_start(session, {})
    assert len(scheduled) == 1
    set_audio.reset_mock()

    session.ptt_active = False
    scheduled[0]()

    set_audio.assert_not_called()


def test_duplicate_ptt_stop_does_not_authorize_a_transcript(monkeypatch):
    monkeypatch.setattr(command_handler, "_schedule_audio_input_idle_pause", MagicMock())
    llm = MagicMock()
    session = SimpleNamespace(
        is_dictating=False,
        ptt_active=False,
        stt_service=None,
        llm_service=llm,
        tts_service=None,
        transport=None,
        logger=MagicMock(),
    )

    command_handler._cmd_push_to_talk_stop(session, {})

    llm.set_ptt_active.assert_called_once_with(False, expect_transcript=False)


def test_short_ptt_release_waits_for_audio_warmup_before_flushing(monkeypatch):
    scheduled = []
    loop = MagicMock()
    loop.is_running.return_value = True
    loop.call_later.side_effect = lambda delay, callback, *args: scheduled.append((delay, callback, args))
    clock = iter((100.0, 100.1))
    monkeypatch.setattr(command_handler.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(command_handler, "_schedule_audio_input_idle_pause", MagicMock())

    stt = MagicMock()
    llm = MagicMock()
    session = SimpleNamespace(
        is_dictating=False,
        ptt_active=False,
        stt_service=stt,
        llm_service=llm,
        tts_service=None,
        transport=None,
        runner=SimpleNamespace(_loop=loop),
        _main_loop=None,
        logger=MagicMock(),
    )

    command_handler._cmd_push_to_talk_start(session, {})
    command_handler._cmd_push_to_talk_stop(session, {})

    assert session.ptt_active is True
    assert stt.set_ptt_active.call_count == 1
    release = scheduled[-1]
    assert release[0] == pytest.approx(0.15)
    release[1](*release[2])
    assert session.ptt_active is False
    assert stt.set_ptt_active.call_args_list[-1].args == (False,)
    assert stt.set_ptt_active.call_args_list[-1].kwargs == {}
    assert llm.set_ptt_active.call_args_list[-1].kwargs == {"expect_transcript": True}


def test_hands_free_mode_does_not_use_ptt_release_debounce(monkeypatch):
    monkeypatch.setattr(command_handler, "_schedule_audio_input_idle_pause", MagicMock())
    monkeypatch.setattr(command_handler.time, "monotonic", lambda: 100.1)
    loop = MagicMock()
    loop.is_running.return_value = True
    loop.call_later = MagicMock()
    stt = MagicMock()
    session = SimpleNamespace(
        is_dictating=False,
        is_hands_free=True,
        ptt_active=True,
        _ptt_started_at=100.0,
        stt_service=stt,
        llm_service=None,
        tts_service=None,
        transport=None,
        runner=SimpleNamespace(_loop=loop),
        _main_loop=None,
        logger=MagicMock(),
    )

    command_handler._cmd_push_to_talk_stop(session, {})

    assert session.ptt_active is False
    loop.call_later.assert_not_called()


def test_agent_ptt_authorization_does_not_depend_on_stale_dictation_state(monkeypatch):
    """A completed dictation must not make the next agent PTT transcript invalid."""
    monkeypatch.setattr(command_handler, "_set_audio_input_active", MagicMock())
    monkeypatch.setattr(command_handler, "_schedule_audio_input_idle_pause", MagicMock())
    llm = MagicMock()
    session = SimpleNamespace(
        is_listening=True,
        is_hands_free=False,
        is_dictating=True,
        ptt_active=False,
        stt_service=None,
        llm_service=llm,
        tts_service=None,
        transport=None,
        runner=SimpleNamespace(_loop=None),
        _main_loop=None,
        logger=MagicMock(),
    )

    command_handler._cmd_push_to_talk_start(session, {})
    command_handler._cmd_push_to_talk_stop(session, {})

    assert session._ptt_for_dictation is False
    assert llm.set_ptt_active.call_args_list[-1].kwargs == {"expect_transcript": True}


def test_dictation_ptt_release_does_not_authorize_agent_transcript(monkeypatch):
    monkeypatch.setattr(command_handler, "_set_audio_input_active", MagicMock())
    monkeypatch.setattr(command_handler, "_schedule_audio_input_idle_pause", MagicMock())
    llm = MagicMock()
    session = SimpleNamespace(
        is_listening=True,
        is_hands_free=False,
        is_dictating=True,
        ptt_active=False,
        stt_service=None,
        llm_service=llm,
        tts_service=None,
        transport=None,
        runner=SimpleNamespace(_loop=None),
        _main_loop=None,
        logger=MagicMock(),
    )

    command_handler._cmd_push_to_talk_start(session, {"for_dictation": True})
    command_handler._cmd_push_to_talk_stop(session, {})

    assert llm.set_ptt_active.call_args_list[-1].kwargs == {"expect_transcript": False}


def test_dictation_hotkey_release_stops_worker_capture_without_waiting_for_ui(monkeypatch):
    monkeypatch.setattr(command_handler, "_schedule_audio_input_idle_pause", MagicMock())
    llm = MagicMock()
    stt = MagicMock()
    session = SimpleNamespace(
        is_dictating=True,
        ptt_active=True,
        stt_service=stt,
        llm_service=llm,
        tts_service=None,
        transport=None,
        logger=MagicMock(),
    )

    command_handler._cmd_dictation_hotkey_released(session, {})

    assert session.is_dictating is False
    stt.set_ptt_active.assert_called_once_with(False)
    stt.set_dictating.assert_called_once_with(False)
    llm._finish_dictation_after_pending_transcript.assert_called_once_with()


def test_explicit_hands_free_disable_clears_worker_dictation_restore():
    llm_service = MagicMock()
    llm_service._hands_free_before_dictation = True
    session = SimpleNamespace(
        is_hands_free=True,
        stt_service=MagicMock(),
        llm_service=llm_service,
        tts_service=MagicMock(),
        logger=MagicMock(),
    )

    command_handler._cmd_set_hands_free(
        session,
        {"enabled": False, "clear_pending_restore": True},
    )

    assert session.is_hands_free is False
    assert llm_service._hands_free_before_dictation is False
    session.stt_service.set_hands_free.assert_called_once_with(False)
    llm_service.set_hands_free.assert_called_once_with(False)
    session.tts_service.set_hands_free.assert_called_once_with(False)


def test_explicit_mode_changes_during_dictation_update_the_restore_preference():
    llm_service = MagicMock()
    llm_service._is_dictating = True
    llm_service._is_hands_free = False
    session = SimpleNamespace(
        is_hands_free=False, llm_service=llm_service, stt_service=MagicMock(), logger=MagicMock(),
    )

    command_handler._cmd_set_hands_free(session, {"enabled": True})
    assert llm_service._hands_free_before_dictation is True
    command_handler._cmd_set_hands_free(session, {"enabled": False, "clear_pending_restore": True})
    assert llm_service._hands_free_before_dictation is False
    session.stt_service.set_hands_free.assert_not_called()


def test_stale_dictation_mode_event_does_not_change_worker_capture():
    session = SimpleNamespace(
        is_hands_free=True,
        llm_service=SimpleNamespace(_is_hands_free=True),
        stt_service=MagicMock(),
        logger=MagicMock(),
    )

    command_handler._cmd_set_hands_free(session, {"enabled": False, "dictation": True})

    assert session.is_hands_free is True
    session.stt_service.set_hands_free.assert_not_called()


def test_process_text_input_hot_swaps_requested_chat_before_appending(monkeypatch):
    monkeypatch.setattr(command_handler, "_route_development_input", lambda session, params: False)
    monkeypatch.setattr(command_handler, "_chat_id_exists_for_input", lambda chat_id: True)
    hot_swap = MagicMock()
    monkeypatch.setattr(command_handler, "_cmd_current_chat_changed", hot_swap)
    chat_manager = MagicMock()
    llm_service = MagicMock()
    llm_service._speaker_enabled = True
    session = SimpleNamespace(
        _welcome_task=None,
        tts_service=None,
        llm_service=llm_service,
        chat_manager=chat_manager,
        runner=None,
        _main_loop=None,
        logger=MagicMock(),
    )

    command_handler._cmd_process_text_input(session, {
        "text": "[Workflow Report]\nDone",
        "chat_id": 77,
        "speak": False,
    })

    assert session._agent_current_chat_id_from_signal == 77
    hot_swap.assert_called_once_with(session, {"chat_id": 77})
    assert session._pending_text_inputs[0] == {
        "text": "[Workflow Report]\nDone",
        "chat_id": 77,
        "speak": False,
    }


def test_process_text_input_ignores_stale_requested_chat(monkeypatch):
    monkeypatch.setattr(command_handler, "_chat_id_exists_for_input", lambda chat_id: False)
    chat_manager = MagicMock()
    llm_service = MagicMock()
    llm_service._speaker_enabled = True
    session = SimpleNamespace(
        _welcome_task=None,
        event_queue=MagicMock(),
        tts_service=None,
        llm_service=llm_service,
        chat_manager=chat_manager,
        runner=None,
        _main_loop=None,
        logger=MagicMock(),
    )

    command_handler._cmd_process_text_input(session, {
        "text": "[Workflow Report]\nDone",
        "chat_id": 404,
        "speak": False,
    })

    assert session.event_queue.put.call_args.args[0][0] == "input_delivery_result"
    assert session.event_queue.put.call_args.args[0][1]["error"]
    assert not hasattr(session, "_agent_current_chat_id_from_signal")
    chat_manager.set_current_chat.assert_not_called()
    llm_service.on_chat_changed.assert_not_called()


def test_process_text_input_preserves_full_request_until_loop_is_ready(monkeypatch):
    monkeypatch.setattr(command_handler, "_route_development_input", lambda session, params: False)
    monkeypatch.setattr(command_handler, "_chat_id_exists_for_input", lambda _chat_id: True)
    hot_swap = MagicMock()
    monkeypatch.setattr(command_handler, "_cmd_current_chat_changed", hot_swap)
    chat_manager = MagicMock()
    llm_service = MagicMock()
    llm_service._speaker_enabled = True
    session = SimpleNamespace(
        _welcome_task=None,
        tts_service=None,
        llm_service=llm_service,
        chat_manager=chat_manager,
        runner=None,
        _main_loop=None,
        logger=MagicMock(),
    )
    params = {
        "text": "Research this without speaking.",
        "chat_id": 77,
        "speak": False,
        "skip_user_persist": True,
        "work_intake_uid": "intake-77",
    }

    command_handler._cmd_process_text_input(session, params)

    hot_swap.assert_called_once_with(session, {"chat_id": 77})
    assert session._pending_text_inputs == [params]
