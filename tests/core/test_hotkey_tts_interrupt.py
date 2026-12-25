"""Voice hotkeys must silence a playing reply immediately.

Waiting for the agent's own barge-in leaves the reply talking over the user while
the hotkey press travels to the agent, which is what the old path did.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")


class _Signal:
    def __init__(self) -> None:
        self.emitted = 0

    def emit(self, *args, **kwargs) -> None:
        self.emitted += 1

    def connect(self, *args, **kwargs) -> None:
        return None

    def disconnect(self, *args, **kwargs) -> None:
        return None


@pytest.fixture()
def bridge(monkeypatch):
    import distr.app.signals as app_signals

    interrupt = _Signal()
    monkeypatch.setattr(
        app_signals,
        "signal_manager",
        SimpleNamespace(interrupt_tts=interrupt),
    )

    class _App(app_signals.SignalBridgeMixin):
        def __init__(self, sessions=0, visible=False, on_screen=False):
            self._tts_active_sessions = sessions
            self.player_window = SimpleNamespace(isVisible=lambda: visible)
            self._on_screen = on_screen

        def _player_is_on_screen(self):
            return self._on_screen

    return _App, interrupt


def test_idle_hotkey_press_does_not_interrupt(bridge):
    app_cls, interrupt = bridge
    assert app_cls(sessions=0, visible=False)._interrupt_tts_for_hotkey("ptt") is False
    assert interrupt.emitted == 0


def test_hotkey_interrupts_while_tts_is_active(bridge):
    app_cls, interrupt = bridge
    assert app_cls(sessions=1, visible=False)._interrupt_tts_for_hotkey("ptt") is True
    assert interrupt.emitted == 1


def test_hotkey_interrupts_while_the_player_is_visible(bridge):
    app_cls, interrupt = bridge
    assert app_cls(sessions=0, visible=True)._interrupt_tts_for_hotkey("dictation") is True
    assert interrupt.emitted == 1


def test_hotkey_interrupts_when_player_is_mid_fade(bridge):
    app_cls, interrupt = bridge
    assert app_cls(sessions=0, visible=False, on_screen=True)._interrupt_tts_for_hotkey("ptt") is True
    assert interrupt.emitted == 1
