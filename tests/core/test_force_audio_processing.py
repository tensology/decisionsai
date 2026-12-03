"""The Echo Cancellation (AEC) switch.

Default is auto: continuous mode turns Apple's processing on, push-to-talk
leaves it off. The switch overrides the current mode until the mode changes.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from distr.core.agent.command_handler import (
    _cmd_set_hands_free,
    _cmd_set_voice_processing,
    _effective_voice_processing,
)


class _Transport:
    def __init__(self) -> None:
        self.calls: list[bool] = []

    def set_voice_processing(self, enabled: bool) -> None:
        self.calls.append(bool(enabled))


def _session(*, hands_free: bool, mode: str):
    transport = _Transport()
    session = SimpleNamespace(
        transport=transport,
        is_hands_free=hands_free,
        settings={"voice_processing_mode": mode},
        stt_service=None,
        llm_service=None,
        tts_service=None,
        s2s_service=None,
        vad_analyzer=None,
        logger=SimpleNamespace(
            info=lambda *a, **k: None,
            debug=lambda *a, **k: None,
            warning=lambda *a, **k: None,
        ),
    )
    return session, transport


# --- auto: follows the voice mode -----------------------------------------


def test_auto_is_off_in_push_to_talk():
    assert _effective_voice_processing(_session(hands_free=False, mode="auto")[0], False) is False


def test_auto_is_on_in_continuous_mode():
    assert _effective_voice_processing(_session(hands_free=True, mode="auto")[0], True) is True


def test_entering_continuous_mode_turns_it_on():
    session, transport = _session(hands_free=False, mode="auto")
    _cmd_set_hands_free(session, {"enabled": True})
    assert transport.calls[-1] is True


def test_leaving_continuous_mode_turns_it_off():
    session, transport = _session(hands_free=True, mode="auto")
    _cmd_set_hands_free(session, {"enabled": False})
    assert transport.calls[-1] is False


# --- the switch pins the opposite state -----------------------------------


def test_flipping_it_off_in_continuous_mode_turns_it_off():
    session, transport = _session(hands_free=True, mode="auto")
    _cmd_set_voice_processing(session, {"mode": "off"})
    assert transport.calls[-1] is False
    assert session.settings["voice_processing_mode"] == "off"


def test_flipping_it_on_in_push_to_talk_turns_it_on():
    session, transport = _session(hands_free=False, mode="auto")
    _cmd_set_voice_processing(session, {"mode": "on"})
    assert transport.calls[-1] is True
    assert session.settings["voice_processing_mode"] == "on"


def test_a_manual_override_clears_on_mode_change_in_both_directions():
    session, transport = _session(hands_free=False, mode="on")
    _cmd_set_hands_free(session, {"enabled": True})
    assert transport.calls[-1] is True
    assert session.settings["voice_processing_mode"] == "auto"
    _cmd_set_hands_free(session, {"enabled": False})
    assert transport.calls[-1] is False
    _cmd_set_hands_free(session, {"enabled": True})
    _cmd_set_voice_processing(session, {"mode": "off"})
    assert transport.calls[-1] is False
    _cmd_set_hands_free(session, {"enabled": False})
    _cmd_set_hands_free(session, {"enabled": True})
    assert transport.calls[-1] is True


def test_repeated_mode_updates_do_not_clear_the_current_override():
    session, transport = _session(hands_free=True, mode="off")
    _cmd_set_hands_free(session, {"enabled": True})
    assert session.settings["voice_processing_mode"] == "off"
    assert transport.calls[-1] is False


def test_dictation_mode_transition_preserves_a_manual_override():
    session, transport = _session(hands_free=True, mode="off")
    session.llm_service = SimpleNamespace(_is_hands_free=False, set_hands_free=lambda _: None)
    _cmd_set_hands_free(session, {"enabled": False, "dictation": True})
    assert session.settings["voice_processing_mode"] == "off"
    assert transport.calls[-1] is False


def test_live_switch_delivers_the_update_on_the_audio_loop():
    session, transport = _session(hands_free=True, mode="auto")
    callbacks = []
    session._main_loop = SimpleNamespace(is_running=lambda: True, call_soon_threadsafe=callbacks.append)
    _cmd_set_voice_processing(session, {"mode": "off"})
    assert not transport.calls
    callbacks.pop()()
    assert transport.calls == [False]


def test_auto_hands_the_decision_back_to_the_mode():
    session, transport = _session(hands_free=True, mode="off")
    _cmd_set_voice_processing(session, {"mode": "auto"})
    assert transport.calls[-1] is True


@pytest.mark.parametrize("mode", ["auto", "on", "off"])
def test_unknown_modes_are_rejected(mode):
    session, _ = _session(hands_free=False, mode=mode)
    _cmd_set_voice_processing(session, {"mode": "nonsense"})
    assert session.settings["voice_processing_mode"] == "auto"
