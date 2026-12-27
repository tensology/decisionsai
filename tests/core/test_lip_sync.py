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
