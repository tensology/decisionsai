"""Regression tests for TTS lip-sync continuity across continuous-mode barge-in turns."""

from __future__ import annotations

from types import SimpleNamespace

from PySide6.QtCore import QObject
from PySide6.QtWidgets import QApplication

from distr.app.events_chat_audio_mixin import EventsChatAudioMixin


class _FakeApp(QObject, EventsChatAudioMixin):
    def __init__(self):
        super().__init__()
        self._tts_active_sessions = 0
        self._tts_pending_non_interrupt_closes = 0
        self._tts_current_playback_id = None
        self._tts_current_playback_source = None
        self._tts_interrupt_barrier_until = 0.0
        self._tts_player_generation = 0
        self._event_dedup_cache = {}
        self.last_tts_start_time = 0.0
        self.talking_states: list[tuple[bool, str]] = []
        self.pushed_levels: list[list[float]] = []

        self._lip_sync = SimpleNamespace(is_active=False)
        self.oracle_window = SimpleNamespace(
            _lip_sync=self._lip_sync,
            push_tts_levels=lambda levels, bands=None, hop_ms=20, play_at=None: self.pushed_levels.append(list(levels)),
            isVisible=lambda: True,
        )
        self.player_window = None

    def _set_oracle_talking(self, active: bool, reason: str) -> None:
        self.talking_states.append((active, reason))
        self._lip_sync.is_active = bool(active)

    def _close_player_if_tts_complete(self, reason: str) -> None:
        if self._tts_active_sessions <= 0:
            self._set_oracle_talking(False, reason)


def test_second_response_after_bargein_keeps_lip_sync_animating(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    QApplication.instance() or QApplication([])
    app = _FakeApp()

    # Turn 1 starts speaking
    app._evt_tts_player("tts_started", {"source": "transport", "playback_id": "turn-1"})
    app._evt_tts_level({"playback_id": "turn-1", "levels": [0.25, 0.30]})
    assert app._lip_sync.is_active is True
    assert len(app.pushed_levels) == 1

    # User barges in during continuous mode -> Turn 1 interrupted
    app._evt_tts_player("tts_stopped", {"interrupted": True, "duration": 0.0, "playback_id": "turn-1"})
    assert app._lip_sync.is_active is False

    # Stray level from interrupted turn-1 must be ignored
    app._evt_tts_level({"playback_id": "turn-1", "levels": [0.40]})
    assert len(app.pushed_levels) == 1
    assert app._lip_sync.is_active is False

    # Turn 2 starts immediately (within the 0.5s barrier) with a new playback_id
    app._evt_tts_player("tts_started", {"source": "transport", "playback_id": "turn-2"})
    app._evt_tts_level({"playback_id": "turn-2", "levels": [0.35, 0.45]})
    assert app._tts_current_playback_id == "turn-2"
    assert app._lip_sync.is_active is True
    assert len(app.pushed_levels) == 2


def test_audible_tts_level_self_heals_if_second_response_tts_started_was_missed(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    QApplication.instance() or QApplication([])
    app = _FakeApp()

    app._evt_tts_player("tts_started", {"source": "transport", "playback_id": "turn-1"})
    app._evt_tts_player("tts_stopped", {"interrupted": True, "duration": 0.0, "playback_id": "turn-1"})
    assert app._tts_active_sessions == 0
    assert app._lip_sync.is_active is False

    # Even if tts_started for turn-2 raced/dropped, audible levels for a new playback_id
    # must recover talking + lip-sync instead of freezing the mouth closed.
    app._evt_tts_level({"playback_id": "turn-2", "levels": [0.28, 0.32]})
    assert app._tts_active_sessions == 1
    assert app._tts_current_playback_id == "turn-2"
    assert app._lip_sync.is_active is True
    assert len(app.pushed_levels) == 1
