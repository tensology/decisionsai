"""Unit and integration tests for zero-fade contiguous Motion-Graph lip-sync."""

from __future__ import annotations

import json

import numpy as np
import pytest

from distr.core.skin_config import parse, to_json, validate
from distr.gui.oracle.lip_sync import (
    AvatarLipSync,
    FaceAnchorTracker,
    MouthMotionGraph,
    audio_to_mouth_target,
)


def _minimal_avatar_json(**extra) -> str:
    data = {
        "type": "avatar",
        "name": "Test Avatar",
        "rendering": {
            "shape": "square",
            "border": False,
            "shadow": False,
            "glow_on_hold": False,
        },
        "events": {
            "idle": {"animation": "idle.webm"},
            "talking": {"animation": "talking.webm"},
            "tts_response": {"animation": "tts-response.webm"},
        },
        "transitions": {},
    }
    data.update(extra)
    return json.dumps(data)


class TestLipSyncConfigSchema:
    def test_parse_without_lip_sync_stays_backward_compatible(self):
        cfg = parse(_minimal_avatar_json())
        assert cfg.lip_sync is None
        assert validate(cfg) == []
        dumped = json.loads(to_json(cfg))
        assert "lip_sync" not in dumped

    def test_roundtrip_and_validation_with_lip_sync(self):
        raw = _minimal_avatar_json(
            lip_sync={
                "enabled": True,
                "anchor_x": 0.502,
                "anchor_y": 0.354,
                "width": 0.14,
                "height": 0.098,
                "base_animation": "idle.webm",
                "hooks": ["talking", "tts_response"],
                "sprites": {},
                "track_face": True,
            }
        )
        cfg = parse(raw)
        assert validate(cfg) == []
        assert cfg.lip_sync is not None and cfg.lip_sync.enabled is True
        assert parse(to_json(cfg)).lip_sync == cfg.lip_sync


class TestMouthMotionGraph:
    def test_audio_to_mouth_target_distinguishes_silence_oh_ah_ee(self):
        assert audio_to_mouth_target(0.01, (0.01, 0.01, 0.01)) == (0.0, 0.0)
        o_oh, w_oh = audio_to_mouth_target(0.45, (0.50, 0.25, 0.12))
        o_ah, w_ah = audio_to_mouth_target(0.58, (0.25, 0.70, 0.30))
        o_ee, w_ee = audio_to_mouth_target(0.42, (0.08, 0.45, 0.85))
        assert o_ah > 0.70
        assert w_oh < w_ah < w_ee

    def test_strict_one_step_continuity_and_no_mid_open_track_flash(self):
        now = [0.0]
        graph = MouthMotionGraph(clock=lambda: now[0])
        graph.set_track_lengths({"ah": 8, "oh": 8, "ee": 6})
        # Feed loud AH followed abruptly by loud OH -> must NEVER skip >1 step or flash tracks mid-open!
        graph.push_levels(
            [0.65] * 10 + [0.65] * 10,
            bands=[(0.25, 0.70, 0.20)] * 10 + [(0.60, 0.20, 0.05)] * 10,
            hop_ms=20,
        )
        prev = graph.state
        max_step_reached = 0
        for _ in range(30):
            now[0] += 1.0 / 24.0
            st = graph.advance()
            assert abs(st.step_index - prev.step_index) <= 1
            if st.track != prev.track:
                assert prev.step_index <= 1
            max_step_reached = max(max_step_reached, st.step_index)
            prev = st
        assert max_step_reached >= 5

        # Silence drains smoothly 1 step at a time back to 0
        for _ in range(25):
            now[0] += 1.0 / 24.0
            st = graph.advance()
            assert abs(st.step_index - prev.step_index) <= 1
            prev = st
        assert prev.step_index == 0


class TestFaceAnchorTracker:
    def test_tracks_translation_and_caches(self):
        rng = np.random.default_rng(7)
        base = rng.integers(30, 220, size=(256, 256), dtype=np.uint8)
        shifted = np.roll(np.roll(base, 3, axis=1), -2, axis=0)
        tracker = FaceAnchorTracker()
        assert tracker.offset_for_frame(base, 1, 0.5, 0.35) == (0.0, 0.0)
        dx, dy = tracker.offset_for_frame(shifted, 2, 0.5, 0.35)
        assert dx == pytest.approx(3 / 256.0, abs=1 / 256.0)
        assert dy == pytest.approx(-2 / 256.0, abs=1 / 256.0)


class TestHayleyMotionGraphIntegration:
    def test_hayley_loads_contiguous_kling_tracks(self):
        from PySide6.QtGui import QColor, QGuiApplication, QPixmap
        from distr.core.skin_discovery import get_skin_by_name

        app = QGuiApplication.instance() or QGuiApplication([])
        assert app is not None
        _, cfg = get_skin_by_name("assets/avatars", "hayley")
        assert cfg.lip_sync is not None and cfg.lip_sync.enabled

        ctrl = AvatarLipSync()
        ctrl.configure("hayley", cfg.lip_sync, "assets/avatars")
        assert set(ctrl._tracks.keys()) == {"ah", "oh", "ee"}
        assert len(ctrl._tracks["ah"]) == 8
        assert len(ctrl._tracks["oh"]) == 8
        assert len(ctrl._tracks["ee"]) == 6

        pm = QPixmap(256, 256)
        pm.fill(QColor(235, 205, 190))
        ctrl.set_active_hook("idle")
        assert ctrl.composite_frame(pm) is pm


@pytest.mark.parametrize("dpr", [1, 2])
def test_skin_tracks_isolated_and_painted_at_physical_anchor(dpr):
    from PySide6.QtGui import QColor, QGuiApplication, QPixmap
    from distr.core.skin_discovery import get_skin_by_name

    app = QGuiApplication.instance() or QGuiApplication([])
    assert app
    ctrl = AvatarLipSync()
    base = QPixmap(512, 512)
    base.setDevicePixelRatio(dpr)
    marker = QColor(0, 255, 0)
    base.fill(marker)
    for name in ("hayley", "kung-fu-fighter", "superhero", "ninja", "anime-heroine",
                 "eric", "rusty", "headphone-llama", "tarzan", "layla", "potato"):
        _, config = get_skin_by_name("assets/avatars", name)
        rig = config.lip_sync
        ctrl.configure(name, rig, "assets/avatars")
        assert not ctrl.is_active
        assert set(ctrl._tracks) == ({"ah"} if name == "ninja" else {"ah", "oh", "ee"})
        for hook in ("talking", "tts_response"):
            ctrl.set_active_hook(hook)
            assert ctrl.effective_animation(hook, "fallback") == "idle.webm"
            ctrl.push_levels([.65] * 5)
            ctrl._on_tick()
            assert ctrl.state.step_index == 1
            before = ctrl.state
            pm = ctrl.composite_frame(base)
            assert ctrl.state == before
            assert pm.devicePixelRatio() == dpr
            assert pm.toImage().pixelColor(round(512*rig.anchor_x), round(512*rig.anchor_y)) != marker
            assert pm.toImage().pixelColor(10, 10) == marker
            ctrl.reset()
        ctrl.configure("oracle", None, "assets/avatars")
        assert not ctrl.enabled and not ctrl.is_active and not ctrl._tracks
        assert ctrl.composite_frame(base) is base


def test_late_batch_does_not_force_immediate_closure():
    now = [0.0]
    graph = MouthMotionGraph(clock=lambda: now[0])
    graph.push_levels([.45, .5])
    steps = []
    for i in range(1, 5):
        now[0] = i*.016
        steps.append(graph.advance().step_index)
    assert steps[2] >= steps[1] > 0
    for i in range(5, 25):
        now[0] = i*.016
        graph.advance()
    assert graph.state.step_index == 0


def test_even_speech_does_not_flutter_between_gui_batches():
    now = [0.0]
    graph = MouthMotionGraph(clock=lambda: now[0])
    graph.set_track_lengths({"ah": 7})
    steps = []
    for tick in range(50):
        now[0] = tick / 100
        if tick % 5 == 0:
            graph.push_levels([.6, .6])
        steps.append(graph.advance().step_index)
    assert min(steps[10:]) == 6
    for tick in range(50, 70):
        now[0] = tick / 100
        if tick % 5 == 0:
            graph.push_levels([0, 0])
        state = graph.advance()
    assert state.step_index == 0


def test_hayley_coarticulation_follows_audio_clock_without_false_closures():
    phones = [(0., .15, "a"), (.15, .25, "ɪ"), (.25, .35, "u"),
              (.35, .375, "b"), (.375, .5, "ɑ")]

    def sample(times):
        graph = MouthMotionGraph()
        graph.soft_speech = True
        graph.schedule_phones(10., phones)
        return [graph.advance(10. + t) for t in times]

    times = [.10, .13, .15, .18, .23, .25, .28, .35, .36, .38, .41, .46]
    states = sample(times)
    assert states == [sample([t])[0] for t in times]
    assert all(s.openness > .3 for s in states[:7])
    assert 0 < states[1].width < states[3].width
    assert states[6].width < -.5
    assert states[7].openness == states[8].openness == 0.
    assert 0 < states[9].openness < states[10].openness < states[11].openness


def test_hayley_consonant_details_and_timing_reset():
    graph = MouthMotionGraph()
    graph.soft_speech = True
    graph.schedule_phones(1., [(0., .12, "f"), (.12, .24, "s"), (.24, .4, "ə")])
    dental, narrow, soft = [graph.advance(t) for t in (1.06, 1.18, 1.32)]
    assert [s.accent for s in (dental, narrow, soft)] == ["dental", "narrow", "soft"]
    assert all(s.strength > .9 and s.track != "oh" for s in (dental, narrow, soft))
    graph.reset()
    assert graph.advance(1.36).openness == 0.
    assert not graph.state.accent


def test_hayley_sustained_silence_releases_overlong_phone():
    graph = MouthMotionGraph()
    graph.soft_speech = True
    graph.schedule_phones(1., [(0., .45, "z")])
    graph.push_levels([.2] * 3 + [.002] * 12 + [.2] * 4, play_at=1.)
    assert graph.advance(1.08).openness > .1
    assert graph.advance(1.21).openness == 0.
    assert graph.advance(1.33).openness > .1
    graph.reset()
    assert graph.advance(1.39).openness == 0.


def test_hayley_meter_leaves_headroom_and_smooths_loud_attacks():
    graph = MouthMotionGraph()
    graph.soft_speech = True
    graph.push_levels([0.] * 4 + [.5] * 10 + [.95] * 10, play_at=1.)
    levels = [graph.advance(1. + i / 100).openness for i in range(44)]
    assert max(np.diff(levels)) < .12
    assert .4 < levels[22] < levels[-1] < .67


def test_hayley_next_vowel_can_start_during_quiet_tail():
    graph = MouthMotionGraph()
    graph.soft_speech = True
    graph.schedule_phones(1., [(0., .3, "z"), (.3, .45, "i")])
    graph.push_levels([.2] * 3 + [.001] * 12, play_at=1.)
    assert graph.advance(1.21).openness == 0.
    assert 0. < graph.advance(1.28).openness < graph.advance(1.30).openness


def test_hayley_tracking_ignores_blink_and_original_smile():
    from distr.core.skin_discovery import get_skin_by_name
    from PySide6.QtGui import QGuiApplication

    app = QGuiApplication.instance() or QGuiApplication([])
    assert app
    controller = AvatarLipSync()
    for name in ("hayley", "eric"):
        _, cfg = get_skin_by_name("assets/avatars", name)
        controller.configure(name, cfg.lip_sync, "assets/avatars")
        assert controller._tracker.nose_only == (name == "hayley")
        if name == "hayley":
            for size in (224, 512):
                frame = np.zeros((size, size), np.uint8)
                controller._tracker.offset_for_frame(frame, size, .502, .352)
                top = controller._tracker._ref_origin[1]
                assert top >= .24 * size
                assert top + controller._tracker._ref_patch.shape[0] < .325 * size


def test_hayley_prosody_laughter_animates_mouth_during_non_phoneme_gap():
    """Chuckles/laughter produce '.' pause phones in fish_phones; live audible
    audio levels must still animate the jaw and lip spread while true silence
    stays closed."""
    graph = MouthMotionGraph()
    graph.soft_speech = True
    # 0.0..0.5s: chuckle/laugh span marked "." by phoneme recognizer, then speech "a"
    graph.schedule_phones(1.0, [(0.0, 0.5, "."), (0.5, 0.7, "a")])
    # First 0.20s true silence, next 0.30s audible chuckle pulses
    graph.push_levels([0.002] * 10 + [0.45] * 15, play_at=1.0, hop_ms=20)
    silent_state = graph.advance(1.10)
    assert silent_state.openness == 0.0
    # Advance through the chuckle span
    laugh_states = [graph.advance(1.22 + i * 0.04) for i in range(6)]
    assert max(s.openness for s in laugh_states) > 0.15
    assert max(s.step_index for s in laugh_states) > 0


def test_hayley_overlapping_open_vowels_do_not_overdrop_jaw():
    """Consecutive open vowels / diphthongs overlap in the 100ms anticipation window;
    jaw openness must blend smoothly and never sum past the natural speaking ceiling."""
    graph = MouthMotionGraph()
    graph.soft_speech = True
    graph.schedule_phones(
        5.0,
        [(0.0, 0.08, "a"), (0.08, 0.16, "ɑ"), (0.16, 0.24, "o"), (0.24, 0.32, "æ")],
    )
    samples = [graph.advance(5.0 + i * 0.01) for i in range(36)]
    assert max(s.openness for s in samples) <= 0.72
    assert max(s.openness for s in samples) >= 0.50


def test_update_size_mid_talking_keeps_lip_sync_base_animation(monkeypatch):
    """Resizing or switching skins mid-talking must pass lip_sync.effective_animation
    to _play_animation so talking.webm never plays underneath the lip-sync mouth patch."""
    from types import SimpleNamespace
    from distr.core.skin_discovery import get_skin_by_name
    from distr.gui.oracle.hotkey_position_mixin import OracleHotkeyPositionMixin

    _, cfg = get_skin_by_name("assets/avatars", "hayley")
    lip = AvatarLipSync()
    lip.configure("hayley", cfg.lip_sync, "assets/avatars")
    lip.set_active_hook("talking")

    played = []

    class DummyOracle(OracleHotkeyPositionMixin):
        def __init__(self):
            self.content_size = 280
            self._skin_folder = "hayley"
            self._skin_config = cfg
            self._lip_sync = lip
            self._event_dispatcher = SimpleNamespace(get_current_hook=lambda: "talking")
            self.player_window = None

        def _apply_skin_geometry(self):
            pass

        def _play_animation(self, response, animation_override=None):
            played.append((response.animation, animation_override))

        def update(self):
            pass

        def isVisible(self):
            return False

    monkeypatch.setattr("distr.gui.oracle.hotkey_position_mixin.load_settings_from_db", lambda: {})
    monkeypatch.setattr("distr.gui.oracle.hotkey_position_mixin.save_settings_to_db", lambda s: None)

    oracle = DummyOracle()
    oracle.update_size(300)
    assert played == [("talking.webm", "idle.webm")]


def test_tts_level_resync_skipped_when_skin_has_no_lip_sync():
    """Skins without lip-sync (3D Character, Mist, Oracle) must not trigger
    tts_level_resync on every 40 ms audio batch."""
    from types import SimpleNamespace
    from distr.app.events_chat_audio_mixin import EventsChatAudioMixin

    resync_calls = []
    pushed = []

    class DummyApp(EventsChatAudioMixin):
        def __init__(self):
            self._tts_active_sessions = 1
            self._tts_current_playback_id = "pid-1"
            self.oracle_window = SimpleNamespace(
                _lip_sync=SimpleNamespace(enabled=False, is_active=False),
                push_tts_levels=lambda levels, **kw: pushed.append(levels),
            )
            self.player_window = None

        def _set_oracle_talking(self, active, trigger):
            resync_calls.append((active, trigger))

    app = DummyApp()
    app._evt_tts_level({"playback_id": "pid-1", "levels": [0.5, 0.6], "hop_ms": 20})
    assert resync_calls == []
    assert pushed == [[0.5, 0.6]]





@pytest.mark.parametrize("size", [112, 256])
def test_jack_subpixel_motion_preserves_mouth_coverage(size, monkeypatch):
    from PySide6.QtGui import QColor, QGuiApplication, QImage, QPixmap
    from distr.core.skin_discovery import get_skin_by_name
    from distr.gui.oracle.lip_sync import LipSyncState

    app = QGuiApplication.instance() or QGuiApplication([])
    assert app
    _, config = get_skin_by_name("assets/avatars", "jack")
    ctrl = AvatarLipSync()
    ctrl.configure("jack", config.lip_sync, "assets/avatars")
    base = QPixmap(size, size)
    base.fill(QColor(0, 0, 0, 0))
    for hook in ("talking", "tts_response"):
        ctrl.set_active_hook(hook)
        assert ctrl.effective_animation(hook, "gesture.webm") == "gesture.webm"
        ctrl._graph._state = LipSyncState(openness=.51, width=.25)
        coverage = []
        for step in range(5):
            monkeypatch.setattr(ctrl._tracker, "offset_for_pixmap",
                                lambda *args: (0, step / (4 * size)))
            im = ctrl.composite_frame(base).toImage().convertToFormat(QImage.Format.Format_RGBA8888)
            alpha = np.frombuffer(im.constBits(), np.uint8).reshape(size, size, 4)[:, :, 3]
            y, x = np.nonzero(alpha)
            assert abs(x.mean() / size - config.lip_sync.anchor_x) < .012
            assert abs(y.mean() / size - config.lip_sync.anchor_y) < .016
            coverage.append(int(alpha.sum()))
        assert min(coverage) > .94 * max(coverage)
    ctrl.set_active_hook("idle")
    assert ctrl.composite_frame(base) is base


def test_jack_reanchors_to_active_gesture_and_ignores_preloads():
    from PySide6.QtGui import QGuiApplication
    from distr.core.skin_discovery import get_skin_by_name
    from distr.gui.oracle.webm_player import WebMPlayer

    app = QGuiApplication.instance() or QGuiApplication([])
    assert app
    _, cfg = get_skin_by_name("assets/avatars", "jack")
    ctrl = AvatarLipSync()
    ctrl.configure("jack", cfg.lip_sync, "assets/avatars")
    path = "assets/avatars/jack/talking.webm"
    player = WebMPlayer()
    player.set_size(256, 256)
    player.load(path, playback="loop", chroma_key=(0, 255, 0))
    ctrl.reset_tracking(path)
    nod = player._frames[38]
    ctrl.prime_tracking(nod)
    ctrl.bind_clip_frames(path, player._frames)
    ctrl.bind_clip_frames("assets/avatars/jack/thinking.webm", [nod])
    dx, dy = ctrl._tracker.offset_for_pixmap(nod, cfg.lip_sync.anchor_x, cfg.lip_sync.anchor_y)
    assert abs(dx * 256) < 1
    assert 4 < dy * 256 < 7


@pytest.mark.parametrize("skin", [
    "anime-heroine", "eric", "hayley", "headphone-llama", "jack", "kung-fu-fighter",
    "layla", "ninja", "potato", "rusty", "superhero", "tarzan",
])
def test_reuses_source_pixels_without_mutating_or_leaking_them(skin):
    from PySide6.QtGui import QGuiApplication
    from distr.core.skin_discovery import get_skin_by_name
    from distr.gui.oracle.lip_sync import LipSyncState

    app = QGuiApplication.instance() or QGuiApplication([])
    assert app
    _, cfg = get_skin_by_name("assets/avatars", skin)
    ctrl = AvatarLipSync()
    ctrl.configure(skin, cfg.lip_sync, "assets/avatars")
    pose = LipSyncState(openness=.51, width=.25)
    expected = ctrl._mouth_pixmap(pose).toImage()
    sources = dict(ctrl._blend_pixels)
    assert sources
    ctrl._mouth_pixmap(LipSyncState(openness=.51, width=.5))
    ctrl._blends.clear()
    assert ctrl._mouth_pixmap(pose).toImage() == expected
    assert all(ctrl._blend_pixels[k] is original for k, original in sources.items())
    ctrl.configure("oracle", None, "assets/avatars")
    assert not ctrl._blend_pixels
