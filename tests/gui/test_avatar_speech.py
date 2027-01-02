"""Exercise the shipped rigs with the same playback clock."""
from pathlib import Path

import cv2
import numpy as np
import pytest
from PySide6.QtWidgets import QApplication

from distr.core.agent.services.tts import fish_phones
from distr.core.skin_discovery import get_skin_by_name
from distr.gui.oracle.webm_player import WebMPlayer
from distr.gui.oracle.character_3d_widget import Character3DWidget
from distr.gui.oracle.lip_sync import AvatarLipSync

ROOT = Path(__file__).resolve().parents[2] / "assets" / "avatars"
SPEAKERS = ("anime-heroine", "eric", "hayley", "headphone-llama", "jack",
            "kung-fu-fighter", "layla", "ninja", "potato", "rusty", "superhero", "tarzan")
PHONES = [(0., .2, "m"), (.2, .4, "ɑ"), (.4, .6, "i"), (.6, .8, "u")]


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.mark.parametrize("name", SPEAKERS + ("mist", "oracle", "3d-character"))
def test_fish_targets_only_speaking_skins(monkeypatch, name):
    monkeypatch.setattr(fish_phones, "MODEL", Path(__file__))
    monkeypatch.setattr("distr.core.paths.AVATARS_DIR", str(ROOT))
    monkeypatch.setattr("distr.core.settings.load_settings_from_db", lambda: {"selected_oracle": name})
    assert fish_phones._enabled() == (False if name in ("mist", "oracle") else name)


@pytest.mark.parametrize("name", SPEAKERS)
def test_same_clock_individual_drawings(app, name):
    cfg = get_skin_by_name(ROOT, name)[1]
    controller = AvatarLipSync()
    controller.configure(name, cfg.lip_sync, str(ROOT))
    controller.set_active_hook("talking")
    controller.schedule_phones(10., PHONES, skin=name)
    assert controller.is_active and controller._graph.soft_speech
    clip = controller.effective_animation("talking", cfg.events["talking"].animation)
    assert (ROOT / name / clip).is_file()
    images = [controller._mouth_pixmap(controller._graph.advance(t)).toImage()
              for t in (10.08, 10.3, 10.5, 10.7)]
    assert images[0] != images[1]
    if name != "ninja":
        assert images[2] != images[3]
    controller.configure("oracle", None, str(ROOT))
    assert not controller._tracks and not controller._graph._phones


def test_jack_uses_tracked_gestures_during_speech(app):
    cfg = get_skin_by_name(ROOT, "jack")[1]
    controller = AvatarLipSync()
    controller.configure("jack", cfg.lip_sync, str(ROOT))
    assert cfg.lip_sync.track_face
    for hook in ("talking", "tts_response"):
        clip = cfg.events[hook].animation
        assert controller.effective_animation(hook, clip) == clip
        player = WebMPlayer()
        player.set_size(112, 112)
        player.load(str(ROOT / "jack" / clip), chroma_key=(0, 255, 0))
        frames = player._frames
        assert frames[0].toImage().pixelColor(0, 0).alpha() == 0
        controller.set_active_hook(hook)
        controller.reset_tracking(clip)
        controller.prime_tracking(frames[0])
        controller.schedule_phones(10., PHONES, skin="jack")
        controller._graph.advance(10.3)
        for frame in (frames[0], frames[len(frames)//2]):
            assert controller.composite_frame(frame).toImage() != frame.toImage()
        controller.reset()


def test_jack_performs_each_action_outside_the_face_and_pin():
    """Reject the old blinking portrait with a changing shirt pin."""
    cfg = get_skin_by_name(ROOT, "jack")[1]
    for hook, event in cfg.events.items():
        video = cv2.VideoCapture(str(ROOT / "jack" / event.animation))
        try:
            assert video.get(cv2.CAP_PROP_FPS) == pytest.approx(24.)
            samples = []
            for index in range(int(video.get(cv2.CAP_PROP_FRAME_COUNT))):
                ok, frame = video.read()
                assert ok, (hook, index)
                if index % 6 == 0:
                    samples.append(cv2.resize(frame, (112, 112), interpolation=cv2.INTER_AREA))
            assert len(samples) >= 12, hook
            body = np.stack(samples)[:, 52:104].astype(np.int16)
            body[:, 3:24, 62:87] = 0  # Exclude the old pin location.
            change = np.abs(body - body[0]).mean(axis=3)
            moving = (change > 20).mean(axis=(1, 2))
            assert moving.max() > (.015 if hook == "idle" else .08), hook
        finally:
            video.release()


def test_native_model_uses_phone_clock_even_without_levels(app):
    if not isinstance(app, QApplication):
        # Other suites create a QGuiApplication. Qt cannot upgrade that
        # singleton to a QWidget-capable application in the same process.
        import subprocess
        import sys
        subprocess.run([sys.executable, "-c",
                        "import runpy, sys; m = runpy.run_path(sys.argv[1]); "
                        "m['_check_widget'](m['QApplication']([]))", __file__],
                       check=True, timeout=60)
        return
    _check_widget(app)


def _check_widget(app):
    widget = Character3DWidget()
    widget.load_model(str(ROOT / "3d-character" / "character.glb"))
    try:
        assert widget._parts
        assert any(part.rigid_joint is not None for part in widget._parts)
        assert any(part.rigid_joint is None for part in widget._parts)
        widget.set_hook_state("talking")
        assert widget._timer.interval() == 20
        widget.schedule_phones(10., PHONES)
        weights = [widget._compute_morph_weights(t, .033) for t in (10.08, 10.3, 10.5, 10.7)]
        assert weights[0].get("jawOpen", 0.) == 0.
        assert weights[1]["viseme_aa"] > .35
        assert weights[2]["viseme_E"] > .15
        assert weights[3]["mouthPucker"] > .1
        widget.reset_audio()
        assert not widget._speech._phones
        assert widget.render_rgba_array(112, 11.)[:, :, 3].any()
        widget.set_hook_state("idle")
        assert widget._timer.interval() == 33
    finally:
        widget.stop()
