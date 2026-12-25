"""Player waveform driven by the TTS output tap instead of the synthesiser."""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from distr.gui.voice_wave import COLUMNS, VoiceWaveDisplay  # noqa: E402


@pytest.fixture(scope="module")
def app():
    instance = QApplication.instance() or QApplication([])
    return instance


def test_default_voice_note_keeps_levels_that_arrive_before_play(app):
    wave = VoiceWaveDisplay()
    assert wave.style_key == "voice_note"
    wave.push_levels([0.8] * 5)
    wave.start()
    wave.advance(0.08)
    assert len(wave._pending_real) == 1
    assert wave._history[0][-1] > 0.6
    wave.stop()


def test_new_player_restores_the_last_clicked_style(app, monkeypatch):
    """The chosen visualisation is remembered across player windows."""
    from distr.core import appearance
    from distr.gui.player import PlayerWindow

    monkeypatch.setattr(appearance, "player_style", lambda: "silk")
    monkeypatch.setattr(appearance, "player_rotation", lambda: False)

    player = PlayerWindow()
    assert player.voice_wave.style_key == "silk"
    assert player.voice_wave.is_rotating is False


def test_measured_speech_does_not_restart_synthetic_motion_during_a_gap(app):
    wave = VoiceWaveDisplay()
    wave.push_levels([0.9] * 5)
    wave.advance(0.10)
    assert wave._history[0][-1] > 0.8
    for _ in range(40):
        wave.advance(0.02)
    assert max(list(wave._history[0])[-10:]) < 0.001


def test_history_scrolls_between_audio_hops(app):
    wave = VoiceWaveDisplay()
    wave._hop_accum = 0.005
    assert wave._sample_history([0.0, 0.0, 0.8], 0) == pytest.approx(0.2)
    wave._hop_accum = 0.015
    assert wave._sample_history([0.0, 0.0, 0.8], 0) == pytest.approx(0.6)


def test_voice_note_axis_centres_on_full_pill(app):
    wave = VoiceWaveDisplay()
    wave.setFixedSize(300, 60)
    image = wave.grab().toImage()
    weights = [image.pixelColor(x, image.height() // 2).alpha() for x in range(image.width())]
    centre = sum(x * weight for x, weight in enumerate(weights)) / sum(weights)
    assert centre == pytest.approx(image.width() / 2, abs=2)


def test_voice_note_layers_follow_their_own_frequency_levels(app):
    wave = VoiceWaveDisplay()
    wave.push_levels([0.8] * 5, [(0.2, 0.9, 0.0)] * 5)
    wave.advance(0.1)
    blue, crimson, mint = (history[-1] for history in wave._history)
    assert blue == 0.0
    assert 0.15 < crimson < 0.2
    assert mint > 0.8


def test_real_levels_reach_the_wave_history(app):
    wave = VoiceWaveDisplay(style_index=1)
    wave.setFixedSize(300, 60)
    wave.start()

    wave.push_levels([0.8, 0.9, 0.85, 0.7, 0.6])
    # Levels are queued and released a few per tick, so the ribbon steps
    # smoothly instead of being shoved sideways by a whole 100 ms batch.
    assert wave._real_level == pytest.approx(0.6)
    for _ in range(6):
        wave.advance(1 / 30)

    tail = list(wave._history[0])[-6:]
    assert max(tail) > 0.3, tail
    assert not wave._pending_real
    wave.stop()


def test_synthesiser_steps_aside_while_real_levels_arrive(app):
    wave = VoiceWaveDisplay(style_index=1)
    wave.setFixedSize(300, 60)
    wave.start()

    wave.push_levels([0.0] * 10)
    before = list(wave._history[0])
    for _ in range(4):
        wave.advance(1 / 30)
    # Keep the real levels fresh, as the 10 Hz batches do.
    wave.push_levels([0.0] * 3)
    for _ in range(4):
        wave.advance(1 / 30)
    after = list(wave._history[0])
    # No synthetic syllables should have leaked in behind the measured silence.
    assert max(after) < 0.05, max(after)
    assert len(before) == len(after) == COLUMNS
    wave.stop()


def test_silent_tap_collapses_the_wave(app):
    wave = VoiceWaveDisplay(style_index=1)
    wave.setFixedSize(300, 60)
    wave.start()
    wave.push_levels([0.9] * 20)
    for _ in range(20):
        wave.advance(1 / 30)
    assert max(list(wave._history[0])[-6:]) > 0.3

    # Measured silence keeps arriving while the reply finishes playing.
    for _ in range(60):
        wave.push_levels([0.0, 0.0])
        wave.advance(1 / 30)

    tail = list(wave._history[0])[-10:]
    assert max(tail) < 0.05, tail
    wave.stop()


def test_bad_levels_are_ignored(app):
    wave = VoiceWaveDisplay(style_index=1)
    wave.setFixedSize(300, 60)
    wave.push_levels([0.5, "nope", None, 2.0])
    assert max(wave._history[0]) <= 1.0

def test_click_during_morph_pins_the_chosen_style(app):
    """A click is a decision: it must stop the auto-morph and stay put."""
    wave = VoiceWaveDisplay(style_index=3)   # mutating
    wave.setFixedSize(300, 60)
    wave.start()

    wave._cycle_time = 0.0
    wave._morph_t = 0.4        # land mid-cross-fade
    wave.cycle_style()

    picked = wave._style.key
    assert wave._pinned is True

    for _ in range(300):        # ten seconds of frames
        wave.advance(1 / 30)

    assert wave._style.key == picked
    assert wave.active_style().key == picked
    wave.stop()


def test_morph_never_moves_the_carrier_geometry(app):
    """Morphing may change body and colour, never crest positions: lerping the
    spatial frequency is what made the trace crawl and shake."""
    from distr.gui.voice_wave import MORPH_FREQUENCIES, STYLES_BY_KEY

    for key in ("silk", "serpent", "smoke"):
        assert STYLES_BY_KEY[key].weave_k == MORPH_FREQUENCIES


def test_wave_has_no_hover_tooltip(app):
    wave = VoiceWaveDisplay(style_index=1)
    assert wave.toolTip() == ""


@pytest.fixture(autouse=True)
def _isolated_player_signals(monkeypatch):
    """PlayerWindow connects to the Qt signal singleton at construction.

    Another GUI module can have torn the real singleton down first, so give it a
    stub with the same surface.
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

    monkeypatch.setattr(
        player_module,
        "signal_manager",
        SimpleNamespace(
            show_player_window=_Signal(),
            hide_player_window=_Signal(),
            reset_player_window=_Signal(),
            player_play=_Signal(),
            player_pause=_Signal(),
            player_stop=_Signal(),
        ),
    )


def test_click_cycles_and_double_click_restores_rotation(app):
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtTest import QTest

    from distr.gui.voice_wave import ROTATION_KEY, STYLES

    picked = []
    wave = VoiceWaveDisplay(style_index=[s.key for s in STYLES].index(ROTATION_KEY))
    wave.setFixedSize(300, 60)
    wave.style_changed.connect(picked.append)

    QTest.mouseClick(wave, Qt.MouseButton.LeftButton, pos=QPoint(60, 20))
    QTest.qWait(app.doubleClickInterval() + 50)
    assert wave.style_key != ROTATION_KEY
    assert picked and picked[-1] == wave.style_key

    QTest.mouseDClick(wave, Qt.MouseButton.LeftButton, pos=QPoint(60, 20))
    assert wave.style_key == ROTATION_KEY
    assert wave._pinned is False
    assert picked[-1] == ROTATION_KEY


def test_double_click_blends_from_voice_note_without_a_single_click(app):
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtTest import QTest

    wave = VoiceWaveDisplay()
    wave.setFixedSize(300, 60)
    wave.push_levels([0.7] * 60, [(0.6, 0.7, 0.45)] * 60)
    wave.advance(0.6)
    current = wave.grab().toImage()
    pos = QPoint(60, 20)
    QTest.mouseClick(wave, Qt.MouseButton.LeftButton, pos=pos)
    QTest.mouseDClick(wave, Qt.MouseButton.LeftButton, pos=pos)
    assert wave.active_style().key == "voice_note"
    assert not wave._click_timer.isActive()
    assert wave.grab().toImage() == current
    wave.advance(0.4)
    assert 0 < wave._morph_t < 0.5
    wave.restore_rotation()
    assert wave._cycle_time == pytest.approx(0.4)


def test_rotation_wraps_through_every_effect_and_restarts_after_stop(app):
    wave = VoiceWaveDisplay()
    wave.restore_rotation()
    assert wave.active_style().key == "voice_note"
    cycle = wave._style.morph_cycle
    dwell = wave._style.morph_seconds
    for key in (*cycle[1:], cycle[0], cycle[1]):
        wave.advance(dwell * 0.22)
        assert wave.active_style().key == key
        wave.advance(dwell * 0.78)

    wave.stop()
    assert wave.active_style().key == "voice_note"


def test_stopping_cancels_an_unresolved_click(app):
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtTest import QTest

    wave = VoiceWaveDisplay()
    wave.setFixedSize(300, 60)
    QTest.mouseClick(wave, Qt.MouseButton.LeftButton, pos=QPoint(60, 20))
    assert wave._click_timer.isActive()
    wave.stop()
    assert not wave._click_timer.isActive()
    assert wave.style_key == "voice_note"


def test_click_blends_between_weave_styles(app):
    """A click interpolates between styles painted by the weave renderer."""
    from distr.gui.voice_wave import CLICK_MORPH_SECONDS, STYLES

    silk = next(index for index, style in enumerate(STYLES) if style.key == "silk")
    wave = VoiceWaveDisplay(style_index=silk)
    wave.setFixedSize(300, 60)
    wave.start()

    target = wave.cycle_style()
    # The choice switches at once (so it is remembered and pinned)...
    assert wave.style_key == target
    assert wave._pinned is True
    # ...while what is drawn is still the previous look, easing across.
    assert wave._click_morph is not None
    assert wave.active_style().key != target

    wave.advance(CLICK_MORPH_SECONDS / 2)
    midway = wave.active_style()
    assert wave._click_morph is not None
    assert midway.key != target

    for _ in range(int(CLICK_MORPH_SECONDS * 30) + 2):
        wave.advance(1 / 30)
    assert wave._click_morph is None
    assert wave.active_style().key == target
    wave.stop()


def test_click_between_renderers_paints_speech_without_an_error(app, caplog):
    wave = VoiceWaveDisplay()
    wave.setFixedSize(300, 60)
    wave.push_levels([0.8] * 32, [(0.6, 0.8, 0.5)] * 32)
    wave.advance(0.3)

    assert wave.cycle_style() == "silk"
    # Geometry is never empty mid-blend, which is what crashed the paint before.
    assert wave.active_style().weave_k
    # Crossing renderers now dissolves instead of cutting.
    assert wave._click_morph is not None
    assert not wave.grab().isNull()

    # Paint both directions all the way through the blend.
    for _ in range(40):
        wave.advance(1 / 30)
        assert not wave.grab().isNull()

    assert wave.cycle_style(-1) == "voice_note"
    assert wave._click_morph is not None
    for _ in range(40):
        wave.advance(1 / 30)
        assert not wave.grab().isNull()
    assert "[VoiceWave] paint failed" not in caplog.text
    wave.stop()


def test_repeated_clicks_step_through_the_list_while_blending(app):
    from distr.gui.voice_wave import CLICK_MORPH_SECONDS, PICKER_KEYS

    wave = VoiceWaveDisplay()
    wave.setFixedSize(300, 60)
    wave.start()
    wave.set_style_by_key("silk")

    start = wave.style_key
    position = PICKER_KEYS.index(start)
    for step in range(1, 4):
        target = wave.cycle_style()
        assert target == PICKER_KEYS[(position + step) % len(PICKER_KEYS)]
        wave.advance(CLICK_MORPH_SECONDS / 3)   # click again mid-blend
    wave.advance(CLICK_MORPH_SECONDS * 2)
    assert wave.style_key == PICKER_KEYS[(position + 3) % len(PICKER_KEYS)]
    wave.stop()


def test_clicking_through_every_style_paints_without_error(app):
    """Regression: blending into a style with no carrier geometry crashed the
    paint event and took the whole application down with it."""
    from distr.gui.voice_wave import CLICK_MORPH_SECONDS, PICKER_KEYS

    wave = VoiceWaveDisplay()
    wave.setFixedSize(300, 60)
    wave.start()

    for _ in range(len(PICKER_KEYS) + 2):
        wave.cycle_style()
        for _ in range(int(CLICK_MORPH_SECONDS * 10) + 2):
            wave.advance(1 / 30)
            wave.grab()          # this is the call that used to raise
    wave.stop()


def test_morph_never_carries_empty_carrier_geometry(app):
    from distr.gui.voice_wave import CLICK_MORPH_SECONDS, MORPH_FREQUENCIES, PICKER_KEYS

    wave = VoiceWaveDisplay()
    wave.setFixedSize(300, 60)
    wave.start()

    for _ in range(len(PICKER_KEYS)):
        wave.cycle_style()
        for _ in range(int(CLICK_MORPH_SECONDS * 30)):
            wave.advance(1 / 30)
            painted = wave.active_style()
            if painted.shape == "weave":
                assert painted.weave_k, painted.key
    wave.stop()
