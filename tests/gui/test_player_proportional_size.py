"""The player pill sises from the avatar, with a user-set proportion and lock."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from distr.gui.player import (  # noqa: E402
    BASE_HEIGHT,
    BASE_WIDTH,
    DEFAULT_PROPORTION,
    MAX_PILL_PX,
    MIN_PILL_PX,
    PlayerWindow,
    pill_scale_for_avatar,
    pill_scale_for_width,
    pill_width_for_avatar,
)


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _isolated_signals(monkeypatch):
    """PlayerWindow connects to the Qt signal singleton at construction.

    Across a test session the real singleton can already be destroyed by an
    earlier module, so give it a stub with the same surface.
    """
    from types import SimpleNamespace

    import distr.gui.player as player_module

    class _Signal:
        def connect(self, *args, **kwargs):
            return None

        def disconnect(self, *args, **kwargs):
            return None

        def emit(self, *args, **kwargs):
            return None

    stub = SimpleNamespace(
        show_player_window=_Signal(),
        hide_player_window=_Signal(),
        reset_player_window=_Signal(),
        player_play=_Signal(),
        player_pause=_Signal(),
        player_stop=_Signal(),
    )
    monkeypatch.setattr(player_module, "signal_manager", stub)


def test_locked_width_tracks_the_avatar_at_the_proportion():
    assert pill_width_for_avatar(180, 1.9, True) == 342
    assert pill_width_for_avatar(240, 1.9, True) == 456
    assert pill_width_for_avatar(320, 1.9, True) == 608


def test_unlocked_width_ignores_the_avatar():
    assert pill_width_for_avatar(180, 1.9, False, 250) == 250
    assert pill_width_for_avatar(400, 1.9, False, 250) == 250


def test_unlocked_without_a_size_falls_back_to_the_proportion():
    assert pill_width_for_avatar(180, 1.9, False, 0) == 342


def test_width_is_clamped_so_the_pill_stays_usable():
    assert pill_width_for_avatar(20, 1.9, True) == MIN_PILL_PX
    assert pill_width_for_avatar(900, 1.9, True) == MAX_PILL_PX


def test_default_proportion_is_meaningfully_larger_than_a_thumbnail():
    # 1.6x the avatar, and above the absolute floor for a small avatar.
    assert DEFAULT_PROPORTION >= 1.8
    assert pill_width_for_avatar(180, DEFAULT_PROPORTION, True) >= 320


def test_fresh_profile_matches_the_default_oracle_skin_and_locks_player_size(tmp_path):
    # Import in a clean process because the database initializes at import time.
    code = """
from distr.core.appearance import player_prefs
from distr.core.db.skin_sizes import get_skin_size
from distr.core.paths import AVATARS_DIR
from distr.core.skin_discovery import get_skin_by_name
from distr.core.settings import load_settings_from_db, save_settings_to_db

settings = load_settings_from_db()
_, oracle = get_skin_by_name(AVATARS_DIR, "oracle")
prefs = player_prefs(settings)
assert get_skin_size("oracle", oracle.rendering.default_size_px) == prefs["avatar_px"] == 100
assert prefs["proportion"] == 2.4
assert prefs["px"] == prefs["player_px"] == 240
assert prefs["locked"] is True
assert player_prefs({**settings, "sphere_size": 120})["player_px"] == 288
assert player_prefs({**settings, "sphere_size": 80})["player_px"] == 192

save_settings_to_db({"sphere_size": 140, "voice_player_px": 260, "voice_player_locked": False})
from distr.core.db import init_db
init_db()
saved = player_prefs()
assert (saved["avatar_px"], saved["player_px"], saved["locked"]) == (140, 260, False)
"""
    subprocess.run(
        [sys.executable, "-c", code],
        cwd=Path(__file__).resolve().parents[2],
        env={
            **os.environ,
            "DECISIONS_DATA_DIR": str(tmp_path),
            "DECISIONS_DB_DIR": str(tmp_path / "db"),
            "DECISIONS_TEST_MODE": "1",
        },
        check=True,
        timeout=45,
    )


def test_locking_preserves_the_size_the_user_chose():
    """Lock at 1.6 with a 180 px avatar, then grow the avatar: the pill keeps
    the same proportion rather than snapping back to a default."""
    locked_width = pill_width_for_avatar(180, 1.9, True)
    grown = pill_width_for_avatar(300, 1.9, True)
    assert grown == round(300 * (locked_width / 180))


def test_scale_matches_the_width_and_the_aspect_ratio(app):
    for width in (180, 342, 608, 760):
        player = PlayerWindow()
        player.set_ui_scale(pill_scale_for_width(width))
        assert player.width() == width
        ratio = player.width() / player.height()
        assert abs(ratio / (BASE_WIDTH / BASE_HEIGHT) - 1.0) < 0.035


def test_avatar_helper_matches_the_width_helper():
    assert pill_scale_for_avatar(180, 1.9, True) == pill_scale_for_width(342)


# ---------------------------------------------------------------------------
# Menu gating: the size arrows only work when the player is switched on
# ---------------------------------------------------------------------------


@pytest.fixture()
def menu_stub(app, monkeypatch):
    from PySide6.QtGui import QAction
    from distr.gui.oracle.menu import MenuTrayMixin

    class _Stub(MenuTrayMixin):
        pass

    stub = _Stub()
    stub.voice_player_action = QAction("Voice Player")
    stub.voice_player_action.setCheckable(True)
    stub.voice_player_increase_action = QAction("Increase Size")
    stub.voice_player_decrease_action = QAction("Decrease Size")
    return stub, monkeypatch


def test_menu_size_actions_follow_the_player_switch(menu_stub):
    from distr.core import appearance

    stub, monkeypatch = menu_stub

    monkeypatch.setattr(appearance, "player_enabled_for_skin", lambda *a, **k: True)
    monkeypatch.setattr(appearance, "player_prefs", lambda *a, **k: {"player_px": 300})
    stub._refresh_voice_player_menu_state()
    assert stub.voice_player_action.isChecked() is True
    assert stub.voice_player_increase_action.isEnabled() is True
    assert stub.voice_player_decrease_action.isEnabled() is True
    # Same wording as the avatar size entries: no pixel count in the label.
    assert stub.voice_player_increase_action.text() == "Increase Size"
    assert stub.voice_player_decrease_action.text() == "Decrease Size"
    assert "300" not in stub.voice_player_increase_action.text()

    monkeypatch.setattr(appearance, "player_enabled_for_skin", lambda *a, **k: False)
    stub._refresh_voice_player_menu_state()
    assert stub.voice_player_action.isChecked() is False
    assert stub.voice_player_increase_action.isEnabled() is False
    assert stub.voice_player_decrease_action.isEnabled() is False


def test_player_restores_the_saved_visualisation_and_mode(app, monkeypatch):
    """Clicking a look and double clicking for the rotation are both remembered.

    The settings store is stubbed: what matters here is that the player reads the
    saved mode on open and writes the mode back on every change.
    """
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtTest import QTest

    from distr.core import appearance

    saved = {"key": "mutating", "rotating": True}
    recorded: list[tuple[str, bool | None]] = []
    monkeypatch.setattr(appearance, "player_style", lambda: saved["key"])
    monkeypatch.setattr(appearance, "player_rotation", lambda: saved["rotating"])
    monkeypatch.setattr(
        appearance, "set_player_style",
        lambda key, rotating=None: recorded.append((key, rotating)) or key,
    )

    player = PlayerWindow()
    assert player.voice_wave.is_rotating is True

    QTest.mouseClick(player.voice_wave, Qt.MouseButton.LeftButton, pos=QPoint(60, 20))
    QTest.qWait(app.doubleClickInterval() + 50)
    picked = player.voice_wave.style_key
    assert picked != "mutating"
    assert recorded[-1] == (picked, False)

    saved.update(key=picked, rotating=False)
    reopened = PlayerWindow()
    assert reopened.voice_wave.style_key == picked
    assert reopened.voice_wave.is_rotating is False

    QTest.mouseDClick(player.voice_wave, Qt.MouseButton.LeftButton, pos=QPoint(60, 20))
    QTest.qWait(150)
    assert player.voice_wave.is_rotating is True
    assert recorded[-1] == ("mutating", True)

    saved.update(key="mutating", rotating=True)
    assert PlayerWindow().voice_wave.is_rotating is True


def test_a_held_rotation_style_is_not_the_rotation(app, monkeypatch):
    """Landing on the rotation style by clicking holds it, so the next start must
    not come back rotating."""
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtTest import QTest

    from distr.core import appearance

    saved = {"key": "flip", "rotating": False}
    recorded: list[tuple[str, bool | None]] = []
    monkeypatch.setattr(appearance, "player_style", lambda: saved["key"])
    monkeypatch.setattr(appearance, "player_rotation", lambda: saved["rotating"])
    monkeypatch.setattr(
        appearance, "set_player_style",
        lambda key, rotating=None: recorded.append((key, rotating)) or key,
    )

    player = PlayerWindow()
    for _ in range(8):
        if player.voice_wave.style_key == "mutating":
            break
        QTest.mouseClick(player.voice_wave, Qt.MouseButton.LeftButton, pos=QPoint(60, 20))
        QTest.qWait(app.doubleClickInterval() + 50)

    assert player.voice_wave.style_key == "mutating"
    assert player.voice_wave.is_rotating is False
    assert recorded[-1] == ("mutating", False)

    saved.update(key="mutating", rotating=False)
    assert PlayerWindow().voice_wave.is_rotating is False
