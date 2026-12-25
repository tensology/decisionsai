"""The voice player pill is opt-in per skin.

Only skins whose ``events.tts_response.show_player`` is true show the pill while
they speak; every other skin stays quiet by default.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")

from distr.core.skin_config import EventResponse, SkinConfig  # noqa: E402


def _app(show_player: bool | None):
    """Minimal stand-in exposing the mixin's gate."""
    from distr.app.events import EventHandlerMixin

    class _App(EventHandlerMixin):
        pass

    app = _App()
    if show_player is None:
        app.oracle_window = None
    else:
        events = {"tts_response": EventResponse(animation="0.webm", show_player=show_player)}
        config = SkinConfig(
            type="oracle",
            name="Test",
            rendering=SimpleNamespace(),
            events=events,
        )
        app.oracle_window = SimpleNamespace(_skin_config=config)
    return app


def test_skin_with_switch_on_shows_the_player():
    assert _app(True)._skin_wants_voice_player() is True


def test_skin_with_switch_off_keeps_the_player_hidden():
    assert _app(False)._skin_wants_voice_player() is False


def test_no_skin_loaded_does_not_lose_the_player():
    assert _app(None)._skin_wants_voice_player() is True


def test_tts_response_absent_defaults_to_off():
    from distr.app.events import EventHandlerMixin

    class _App(EventHandlerMixin):
        pass

    app = _App()
    config = SkinConfig(
        type="oracle",
        name="Test",
        rendering=SimpleNamespace(),
        events={"idle": EventResponse(animation="0.webm")},
    )
    app.oracle_window = SimpleNamespace(_skin_config=config)
    assert app._skin_wants_voice_player() is False


def test_shipped_skins_are_opt_in_only():
    """Oracle, Madame Patate and Clippy ask for the pill; nothing else does."""
    import pathlib

    from distr.core.skin_config import parse

    root = pathlib.Path(__file__).resolve().parents[2] / "assets" / "avatars"
    enabled = set()
    for skin_json in root.glob("*/skin.json"):
        config = parse(skin_json.read_text())
        response = config.events.get("tts_response")
        if response is not None and response.show_player:
            enabled.add(skin_json.parent.name)
    assert enabled == {"oracle", "madame-patate", "clippy"}, enabled

from distr.app.events import EventHandlerMixin  # noqa: E402


class _LiveApp(EventHandlerMixin):
    """Exercises the mid-utterance decision without touching real windows."""

    is_shown = False
    shown = 0
    hidden = 0

    def _player_is_on_screen(self):
        return self.is_shown

    def _show_player_now(self, reason):
        self.shown += 1
        self.is_shown = True

    def _hide_player_window_immediate(self, reason):
        self.hidden += 1
        self.is_shown = False


def _live_app(show_player: bool | None, active_sessions: int, is_shown: bool):
    app = _LiveApp()
    app.oracle_window = _app(show_player).oracle_window
    app._tts_active_sessions = active_sessions
    app.is_shown = is_shown
    return app


def test_switching_on_mid_utterance_opens_the_player():
    app = _live_app(True, active_sessions=1, is_shown=False)
    app._on_skin_config_updated_live("oracle")
    assert app.shown == 1 and app.hidden == 0


def test_switching_off_mid_utterance_closes_it():
    app = _live_app(False, active_sessions=1, is_shown=True)
    app._on_skin_config_updated_live("oracle")
    assert app.hidden == 1 and app.shown == 0


def test_toggling_while_silent_does_nothing():
    off = _live_app(True, active_sessions=0, is_shown=False)
    off._on_skin_config_updated_live("oracle")
    assert off.shown == 0 and off.hidden == 0

    on_but_hidden = _live_app(False, active_sessions=0, is_shown=True)
    on_but_hidden._on_skin_config_updated_live("oracle")
    assert on_but_hidden.hidden == 0


def test_switch_on_while_already_visible_does_not_restart_the_wave():
    app = _live_app(True, active_sessions=1, is_shown=True)
    app._on_skin_config_updated_live("oracle")
    assert app.shown == 0 and app.hidden == 0
