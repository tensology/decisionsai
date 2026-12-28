"""Tests for hardened Listening switch across GUI tray, event bridge, and agent worker."""

from __future__ import annotations

import logging
from types import SimpleNamespace

from distr.core.agent.command_handler import _cmd_push_to_talk_start, _cmd_set_listening
from distr.app.events_chat_audio_mixin import EventsChatAudioMixin


class _FakeInputTransport:
    def __init__(self):
        self.events: list[str] = []

    def pause_idle_input(self):
        self.events.append("pause")

    def resume_input(self):
        self.events.append("resume")

    def get_input_health(self):
        return {
            "enabled": True,
            "stream_active": True,
            "audio_task_alive": True,
            "stream_callbacks_stale": False,
        }


class _FakeTransport:
    def __init__(self):
        self._input = _FakeInputTransport()

    def input(self):
        return self._input


class _FakeSTT:
    def __init__(self):
        self.discarded = 0
        self.ptt_calls: list[bool] = []

    def discard_voice_capture(self):
        self.discarded += 1

    def set_ptt_active(self, active: bool, **_kwargs):
        self.ptt_calls.append(active)


class _FakeLLM:
    def __init__(self):
        self.listening_history: list[bool] = []

    def set_listening(self, enabled: bool):
        self.listening_history.append(enabled)


def _make_session(*, is_listening: bool = True, is_hands_free: bool = False):
    return SimpleNamespace(
        logger=logging.getLogger("test_listening"),
        is_listening=is_listening,
        is_hands_free=is_hands_free,
        ptt_active=False,
        _ptt_for_dictation=False,
        is_dictating=False,
        _ptt_release_handle=None,
        transport=_FakeTransport(),
        stt_service=_FakeSTT(),
        llm_service=_FakeLLM(),
        runner=None,
        _main_loop=None,
    )


def test_cmd_set_listening_false_discards_capture_and_pauses_input():
    session = _make_session(is_listening=True, is_hands_free=True)
    session.ptt_active = True
    session.is_dictating = True

    _cmd_set_listening(session, {"enabled": "false"})

    assert session.is_listening is False
    assert session.ptt_active is False
    assert session.is_dictating is False
    assert session.stt_service.discarded == 1
    assert session.llm_service.listening_history == [False]
    assert session.transport.input().events == ["pause"]


def test_cmd_set_listening_true_force_resumes_hands_free_input():
    session = _make_session(is_listening=False, is_hands_free=True)

    _cmd_set_listening(session, {"enabled": True})

    assert session.is_listening is True
    assert session.llm_service.listening_history == [True]
    assert session.transport.input().events == ["resume"]


def test_cmd_push_to_talk_start_ignored_when_listening_disabled():
    session = _make_session(is_listening=False)

    _cmd_push_to_talk_start(session, {"for_dictation": True})
    _cmd_push_to_talk_start(session, {"for_dictation": False})

    assert session.ptt_active is False
    assert session.stt_service.ptt_calls == []
    assert session.transport.input().events == []


def test_tray_listening_toggle_persists_once_and_evt_avoids_feedback_loop(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6 import QtCore, QtWidgets
    from distr.gui.oracle.menu import MenuTrayMixin
    from distr.gui.oracle.skin_mixin import OracleSkinMixin
    from distr.core.signals import signal_manager

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    emitted: list[bool] = []
    signal_manager.voice_set_is_listening.connect(emitted.append)
    try:
        class _DummyOracle(QtCore.QObject, MenuTrayMixin, OracleSkinMixin):
            def __init__(self):
                super().__init__()
                self.is_hands_free = False
                self.is_listening = True
                self.is_dictating = True
                self.ptt_requested = True
                self._dictation_hotkey_active = True
                self.settings = {"accepted_eula": True}
                self.saves: list[bool] = []
                self.hooks: list[str] = []
                self._event_dispatcher = SimpleNamespace(
                    fire_hook=lambda name, **_kw: self.hooks.append(name)
                )
                self.create_menu()

            def save_listening_state(self):
                self.saves.append(self.is_listening)

            def _update_tray_icon(self):
                pass

            def _update_dictation_menu_state(self):
                pass

            def __getattr__(self, _name):
                return lambda *_a, **_kw: None

        oracle = _DummyOracle()
        oracle.toggle_listening(False)

        assert oracle.is_listening is False
        assert oracle.listen_action.isChecked() is False
        assert oracle.listen_action.text() == "Not Listening"
        assert oracle.hands_free_action.isEnabled() is False
        assert oracle.ptt_requested is False
        assert oracle.is_dictating is False
        assert oracle._dictation_hotkey_active is False
        assert oracle.saves == [False]  # saved once, not twice
        assert emitted == [False]

        # Incoming agent event should NOT echo voice_set_is_listening back
        emitted.clear()
        bridge = SimpleNamespace(oracle_window=oracle)
        EventsChatAudioMixin._evt_voice_listening(bridge, {"enabled": True})
        assert oracle.is_listening is True
        assert oracle.listen_action.isChecked() is True
        assert oracle.listen_action.text() == "Listening"
        assert oracle.hands_free_action.isEnabled() is True
        assert emitted == []
    finally:
        signal_manager.voice_set_is_listening.disconnect(emitted.append)
