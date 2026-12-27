"""Deterministic checks for buffered speech and the original idle footage."""
from types import SimpleNamespace

import numpy as np
import pytest

from distr.core.agent.services.tts.kokoro_timing import phone_intervals, synthesize
from distr.core.agent.tts_level import TtsLevelTap
from distr.gui.oracle.lip_sync import AvatarLipSync, MouthMotionGraph


def test_padding_stress_length_trim_and_batch_offset():
    assert phone_intervals("pˈiː", [1, 1, 1, 2, 1, 1], 700, [150, 550], 200, 100) == [
        (2, 2.5, "p"), (2.5, 6, "i")
    ]
    assert phone_intervals("abc", [1], 700, [150, 550], 200, 100) == []


def test_unsupported_model_keeps_synthesis():
    engine = SimpleNamespace(create=lambda *a, **kw: (b"original", 24000))
    assert synthesize(engine, "ok", "voice", 1, "en-us") == (b"original", 24000, [])


def test_transport_stamps_first_sample_in_each_batch():
    emitted = []
    tap = TtsLevelTap(lambda event, data: emitted.append((event, data)), batch_sec=.04)
    for i in range(4):
        frame = SimpleNamespace(avatar_phones=[(0., .08, "a")] if not i else [])
        tap.schedule(frame, 42 + i*.02, "id")
        tap.feed(np.ones(480), 24000)
    assert [event for event, _ in emitted] == ["tts_phones", "tts_level", "tts_level"]
    assert [data["play_at"] for _, data in emitted] == pytest.approx([42, 42, 42.04])
    assert all(data["playback_id"] == "id" for _, data in emitted)


def test_future_audio_is_not_played_at_enqueue_or_dropped():
    graph = MouthMotionGraph()
    for i in range(60):
        graph.push_levels([0.8 if 40 <= i < 50 else 0.0], play_at=10 + .02*i)
    assert graph.advance(10.2).step_index == 0
    for t in np.arange(10.8, 10.94, .01):
        graph.advance(t)
    assert graph.state.step_index > 1
    graph.reset()
    assert graph.advance(10.95).step_index == 0


def test_phone_track_change_and_reset_during_playback():
    graph = MouthMotionGraph()
    graph.schedule_phones(20., [(0., .2, "u"), (.2, .35, "m"), (.35, .6, "i")])
    for t in np.arange(20, 20.14, .01):
        graph.advance(t)
    assert graph.state.track == "oh" and graph.state.step_index > 1
    for t in np.arange(20.14, 20.28, .01):
        graph.advance(t)
    assert graph.state.step_index == 0
    graph.reset(keep_timing=True)
    graph.set_track_lengths({"ah": 7})
    for t in np.arange(20.34, 20.45, .01):
        graph.advance(t)
    assert graph.state.track == "ah" and graph.state.step_index > 0
    graph.reset()
    assert graph.advance(20.48).step_index == 0


@pytest.mark.parametrize("name,index,end", [("hayley", 14, 30), ("ninja", 62, 77),
                                             ("anime-heroine", 17, 22), ("eric", 102, 104)])
def test_blink_only_retimes_matching_idle(name, index, end):
    lip = AvatarLipSync()
    lip._skin_folder = name
    lip.reset_tracking(f"{name}/thinking.webm")
    assert lip.step_frame(index, 121) == index + 1
    lip.reset_tracking(f"{name}/idle.webm")
    assert lip.step_frame(index, 120) == index + 1
    assert lip.step_frame(index, 121) == end
    assert lip.step_frame(index - 1, 121, 2) == end
    assert lip.step_frame(120, 121) == 0


def test_full_active_clip_prevents_background_decode():
    from distr.gui.oracle.animation_player import AnimationPlayer

    player = AnimationPlayer()
    player._webm_player = SimpleNamespace(memory_bytes=player._webm_cache_bytes_limit)
    player.preload("unused.webm")
    assert not player._webm_cache


def test_late_phone_event_cannot_drive_next_utterance():
    from unittest.mock import Mock
    from distr.app.events import EventHandlerMixin

    app = EventHandlerMixin()
    app._tts_active_sessions = 1
    app._tts_current_playback_id = "new"
    app.oracle_window = Mock()
    event = dict(play_at=10., phones=[(0., .1, "p")], playback_id="old")
    app._dispatch_agent_event("tts_phones", event)
    app.oracle_window._lip_sync.schedule_phones.assert_not_called()
    event.update(playback_id="new")
    app._dispatch_agent_event("tts_phones", event)
    app.oracle_window._lip_sync.schedule_phones.assert_called_once_with(10., event["phones"])


def test_bass_alone_never_puckers_but_explicit_u_does():
    graph = MouthMotionGraph()
    graph.soft_speech = True
    graph.push_levels([.65] * 12, bands=[(.6, .2, .05)] * 12, play_at=1.)
    states = [graph.advance(t) for t in np.arange(1., 1.18, .01)]
    assert all(st.track != "oh" for st in states)
    assert max(st.step_index for st in states) >= 3
    graph.reset()
    graph.schedule_phones(2., [(0., .2, "u")])
    assert graph.advance(2.).track == "oh"


def test_small_skin_shading_and_hayley_inbetweens():
    from PySide6.QtGui import QGuiApplication, QImage
    from distr.core.skin_discovery import get_skin_by_name
    from distr.gui.oracle.lip_sync import LipSyncState

    app = QGuiApplication.instance() or QGuiApplication([])
    assert app
    lip = AvatarLipSync()

    def rgba(pm):
        im = pm.toImage().convertToFormat(QImage.Format.Format_RGBA8888_Premultiplied)
        return np.frombuffer(im.constBits(), np.uint8).reshape(im.height(), im.width(), 4).copy()

    for name in ("hayley", "headphone-llama", "kung-fu-fighter", "superhero", "ninja",
                 "anime-heroine", "eric", "tarzan", "layla", "rusty", "potato"):
        _, cfg = get_skin_by_name("assets/avatars", name)
        lip.configure(name, cfg.lip_sync, "assets/avatars")
        assert not lip._blends
        if name != "hayley":
            assert not lip._accents
        base = rgba(lip._tracks["ah"][0])
        for pm in [p for track in lip._tracks.values() for p in track] + list(lip._accents.values()):
            pixels = rgba(pm)
            assert np.array_equal(pixels[:, :, 3], base[:, :, 3])
            assert not pixels[:pixels.shape[0] // 6, :, 3].any()
            assert not pixels[:, :pixels.shape[1] // 16, 3].any()
        if name == "hayley":
            assert set(lip._accents) == {"dental", "narrow", "parted", "soft"}
            first, second = map(rgba, lip._tracks["ah"][3:5])
            mid = rgba(lip._mouth_pixmap(LipSyncState(.5, 0., "ah", 3)))
            # Intermediate colours must stay between the two drawings, even
            # on pale skin where additive blending originally flashed white.
            assert np.all(mid >= np.minimum(first, second))
            assert np.all(mid <= np.maximum(first, second))
            assert not np.array_equal(first, mid) and not np.array_equal(second, mid)


def test_zuck_idle_preserves_turn_and_neutral_muzzle(tmp_path):
    from distr.gui.oracle.webm_player import (
        _idle_muzzle_filter, _extract_frames_cv2, _ZUCK_MUZZLE_OFFSETS,
    )

    path = "assets/avatars/headphone-llama/idle.webm"
    frames, fps = _extract_frames_cv2(path, prepare_frame=lambda image: image.scaledToWidth(112))
    assert len(frames) == 84 and fps == pytest.approx(24)
    # VP9 introduces small rounding differences even on the static tail.
    pixels = np.stack([np.frombuffer(f.constBits(), np.uint8) for f in frames]).astype(np.int16)
    seam = np.abs(pixels[0] - pixels[-1])
    assert seam.mean() < .01 and seam.max() < 8
    assert np.abs(pixels[40] - pixels[0]).mean() > 10
    replacement = tmp_path / "headphone-llama" / "idle.webm"
    replacement.parent.mkdir()
    replacement.write_bytes(b"new clip")
    assert _idle_muzzle_filter(replacement) is None
    assert _idle_muzzle_filter("assets/avatars/hayley/idle.webm") is None

    neutralize = _idle_muzzle_filter(path)
    rest = np.full((1080, 1080, 3), 20, np.uint8)
    neutralize(0, rest)
    assert len(_ZUCK_MUZZLE_OFFSETS) == 45
    for i, (dx, dy) in enumerate(_ZUCK_MUZZLE_OFFSETS, 19):
        source = np.full_like(rest, 190)
        result = neutralize(i, source)
        assert np.all(result[565+dy:590+dy, 530+dx:570+dx] == 20)
        assert np.all(result[:500] == 190)
        assert np.all(result[750:] == 190)


@pytest.mark.parametrize("pose", ["hands-free-listening", "ptt-active", "idle"])
def test_eric_enclosed_matte_is_scoped_to_hair_and_raised_hand(pose):
    from PySide6.QtGui import QImage
    from distr.gui.oracle.avatar_matte import clear_avatar_matte

    frame = QImage(512, 512, QImage.Format_ARGB32)
    frame.fill(0xFFFFFFFF)
    frame.setPixel(190, 155, 0xFFF1AF82)  # hand
    frame.setPixel(240, 33, 0xFF372421)  # curl
    result = clear_avatar_matte(frame, f"assets/avatars/eric/{pose}.webm")
    assert result.pixelColor(250, 28).alpha() == 0
    assert result.pixelColor(198, 159).alpha() == (255 if pose == "idle" else 0)
    assert result.pixelColor(205, 186).alpha() == (255 if pose == "idle" else 0)
    for x, y in [(190, 155), (240, 33), (230, 115), (256, 155), (255, 240), (300, 370)]:
        assert result.pixel(x, y) == frame.pixel(x, y)
    assert clear_avatar_matte(frame, f"assets/avatars/rusty/{pose}.webm") == frame


@pytest.mark.parametrize("skin,pose,x,y", [
    ("anime-heroine", "dictation", 156, 100),
    ("anime-heroine", "hands-free-listening", 191, 210),
    ("kung-fu-fighter", "hands-free-listening", 193, 213),
    ("kung-fu-fighter", "ptt-active", 198, 189),
    ("layla", "ptt-active", 171, 243),
    ("ninja", "snippet-copied", 109, 239),
    ("ninja", "talking", 87, 296),
    ("potato", "hands-free-listening", 167, 193),
    ("potato", "ptt-active", 151, 211),
    ("superhero", "ticket-dictation", 359, 387),
    ("superhero", "ptt-active", 199, 207),
    ("tarzan", "snippet-copied", 165, 251),
    ("tarzan", "thinking", 312, 239),
])
def test_installed_avatar_gap(skin, pose, x, y):
    from pathlib import Path
    from PySide6.QtGui import QImage
    from distr.gui.oracle.avatar_matte import clear_avatar_matte

    cv2 = pytest.importorskip("cv2")
    path = Path(__file__).resolve().parents[2] / "assets" / "avatars" / skin / f"{pose}.webm"
    capture = cv2.VideoCapture(str(path))
    try:
        ok, frame = capture.read()
        assert ok
    finally:
        capture.release()
    h, w = frame.shape[:2]
    image = QImage(frame.data, w, h, frame.strides[0], QImage.Format_BGR888)
    result = clear_avatar_matte(image, str(path))
    # The centre of a narrow moving gap can be on a finger in frame zero.
    assert any(result.pixelColor(i, j).alpha() == 0
               for i in range(x - 5, x + 6) for j in range(y - 5, y + 6))


def test_cream_fur_and_white_props_remain_opaque():
    from PySide6.QtGui import QImage
    from distr.gui.oracle.avatar_matte import clear_avatar_matte

    image = QImage(512, 512, QImage.Format_ARGB32)
    image.fill(0xFFF6E6CF)
    image.setPixel(165, 251, 0xFFFFFFFF)
    image.setPixel(110, 230, 0xFFFFFFFF)  # white check mark
    result = clear_avatar_matte(image, "assets/avatars/tarzan/snippet-copied.webm")
    assert result.pixelColor(165, 251).alpha() == 0
    assert result.pixel(138, 258) == image.pixel(138, 258)
    assert result.pixel(110, 230) == image.pixel(110, 230)
    assert clear_avatar_matte(image, "assets/avatars/tarzan/idle.webm") == image
