"""Real Qt event-loop regressions for responsive voice-state transitions."""
import os
import time
from threading import Event
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QThread, QTimer
from PySide6.QtGui import QColor, QGuiApplication, QImage

from distr.gui.oracle import webm_player as webm
from distr.gui.oracle.animation_player import AnimationPlayer


@pytest.fixture(scope="module")
def app():
    return QGuiApplication.instance() or QGuiApplication([])


def wait_for(app, predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.001)
    assert predicate()


def image(color="red"):
    result = QImage(20, 20, QImage.Format.Format_ARGB32)
    result.fill(QColor(color))
    return result


def test_first_frame_and_event_loop_do_not_wait_for_full_decode(app, monkeypatch):
    release, entered = Event(), Event()
    threads, frames, ticks = [], [], []

    def decode(path, prepare_frame):
        threads.append(QThread.currentThread())
        first = prepare_frame(image())
        entered.set()
        assert release.wait(3)
        return [first, prepare_frame(image("blue"))], 24

    monkeypatch.setattr(webm, "_extract_frames_imageio", decode)
    player = AnimationPlayer()
    player.frame_ready.connect(lambda frame: frames.append(frame))
    timer = QTimer()
    timer.timeout.connect(lambda: ticks.append(True))
    timer.start(1)
    try:
        player.load("dictation.webm")
        player.play()
        wait_for(app, lambda: entered.is_set() and frames and ticks)
        assert threads[0] != app.thread()
        assert len(player._webm_player._frames) == 1
        assert player._webm_player._decode_task is not None
    finally:
        release.set()
        timer.stop()
        webm._decode_pool.waitForDone(3000)
        app.processEvents()
    assert len(player._webm_player._frames) == 2
    player.stop()


def test_switch_cancels_inflight_clip_and_drops_stale_frames(app, monkeypatch):
    release, entered = Event(), Event()
    frames = []

    def decode(path, prepare_frame):
        if path == "old.webm":
            entered.set()
            assert release.wait(3)
        return [prepare_frame(image("red" if path == "old.webm" else "blue"))], 24

    monkeypatch.setattr(webm, "_extract_frames_imageio", decode)
    player = AnimationPlayer()
    player.frame_ready.connect(lambda frame: frames.append(frame.toImage().pixelColor(0, 0).name()))
    try:
        player.load("old.webm")
        player.play()
        wait_for(app, entered.is_set)
        old = player._webm_player
        task = old._decode_task
        player.load("new.webm")
        player.play()
        assert task.cancelled.is_set()
        release.set()
        wait_for(app, lambda: frames and player._webm_player._decode_task is None)
        assert set(frames) == {"#0000ff"}
    finally:
        release.set()
        webm._decode_pool.waitForDone(3000)
        player.stop()
        app.processEvents()


def test_async_completion_enforces_cache_budget(app, monkeypatch):
    monkeypatch.setattr(webm, "_extract_frames_imageio",
                        lambda path, prepare_frame: ([prepare_frame(image())], 24))
    player = AnimationPlayer()
    player._webm_cache_bytes_limit = 1
    player.preload("preload.webm")
    wait_for(app, lambda: not player._webm_cache)
    player.load("active.webm")
    player.play()
    wait_for(app, lambda: player._webm_player._decode_task is None)
    assert len(player._webm_cache) == 1
    assert player._webm_player.memory_bytes == 20 * 20 * 4
    player.stop()


def test_preload_never_emits_visible_frames_and_is_reused(app, monkeypatch):
    calls, frames = [], []

    def decode(path, prepare_frame):
        calls.append(path)
        return [prepare_frame(image())], 24

    monkeypatch.setattr(webm, "_extract_frames_imageio", decode)
    player = AnimationPlayer()
    player.frame_ready.connect(lambda frame: frames.append(frame))
    player.preload("ready.webm")
    cached = next(iter(player._webm_cache.values()))
    wait_for(app, lambda: cached._decode_task is None)
    assert not frames
    player.load("ready.webm")
    player.play()
    assert frames
    assert calls == ["ready.webm"]
    player.stop()


def test_async_falls_back_to_cv2_on_decode_error(app, monkeypatch):
    def fail(*args, **kwargs):
        raise ValueError("unsupported codec")

    monkeypatch.setattr(webm, "_extract_frames_imageio", fail)
    monkeypatch.setattr(webm, "_extract_frames_cv2",
                        lambda path, prepare_frame: ([prepare_frame(image())], 24))
    player = webm.WebMPlayer()
    player.load_async("fallback.webm")
    player.play()
    wait_for(app, lambda: player._decode_task is None)
    assert len(player._frames) == 1
    assert player._timer.isActive()
    player.stop()


def test_motion_starts_before_decode_finishes_and_waits_at_buffer_end(app, monkeypatch):
    release = Event()
    frames = []

    def decode(path, prepare_frame):
        images = [prepare_frame(image()), prepare_frame(image("blue"))]
        assert release.wait(3)
        images.append(prepare_frame(image("green")))
        return images, 24

    monkeypatch.setattr(webm, "_extract_frames_imageio", decode)
    player = webm.WebMPlayer()
    player.frame_ready.connect(lambda frame: frames.append(frame.toImage().pixelColor(0, 0).name()))
    try:
        player.load_async("dictation.webm")
        player.play()
        wait_for(app, lambda: "#0000ff" in frames)
        assert player._decode_task is not None
        assert len(player._frames) == 2
        for _ in range(4):
            player._advance()
            assert player._current_index == 1
            assert player._forward
        release.set()
        wait_for(app, lambda: player._decode_task is None)
        assert len(player._frames) == 3
        now = player._last_advance_at
        monkeypatch.setattr(webm, "time", SimpleNamespace(monotonic=lambda: now))
        now += 0.045
        player._advance()
        assert player._current_index == 2
        now += 0.041
        player._advance()
        assert player._current_index == 1
        assert not player._forward
    finally:
        release.set()
        webm._decode_pool.waitForDone(3000)
        player.stop()
        app.processEvents()


@pytest.mark.parametrize(
    ("fps", "playback", "late_index"),
    [(25, "loop", 5), (25, "pingpong", 3),
     (24000 / 1001, "loop", 4), (24000 / 1001, "pingpong", 4)],
)
def test_webm_presents_each_source_frame_until_the_gui_stalls(
    app, monkeypatch, fps, playback, late_index
):
    monkeypatch.setattr(
        webm, "_extract_frames_imageio",
        lambda path, prepare_frame: ([prepare_frame(image()) for _ in range(10)], fps),
    )
    now = 0.0
    monkeypatch.setattr(webm, "time", SimpleNamespace(monotonic=lambda: now))
    player = webm.WebMPlayer()
    player.load_async("oracle.webm", playback=playback)
    wait_for(app, lambda: player._decode_task is None)
    try:
        player.play()
        for expected_index in [*range(1, 10), 0 if playback == "loop" else 8]:
            assert 39 <= player._timer.interval() <= 42
            now += player._timer.interval() / 1000
            player._advance()
            assert player._current_index == expected_index
        assert now == pytest.approx(10 / fps, abs=0.0011)
        now = 0.419  # The next source frame isn't due yet.
        player._advance()
        assert player._current_index == expected_index
        now = 0.625  # A late callback catches up to the source clock.
        player._advance()
        assert player._current_index == late_index
    finally:
        player.stop()


@pytest.mark.parametrize("index,endpoint", [(22, 0), (36, 0), (50, 72)])
def test_speech_gesture_settles_once_and_can_be_interrupted(app, monkeypatch, index, endpoint):
    from PySide6.QtGui import QPixmap

    now = 0.
    monkeypatch.setattr(webm, "time", SimpleNamespace(monotonic=lambda: now))
    player = webm.WebMPlayer()
    player._frames = [QPixmap.fromImage(image())] * 73
    player._current_index = index
    finished = []
    player.play()
    assert player.settle_to_rest(lambda: finished.append("stale"))
    player.stop()
    player.play()
    now += .05
    player._advance()
    assert player._current_index == index + 1
    player._current_index = index
    assert player.settle_to_rest(lambda: finished.append(player._current_index))
    for _ in range(13):
        now += .05
        player._advance()
    assert finished == [endpoint]
    assert not player._timer.isActive()


def test_idle_cache_retains_native_size_after_resize_round_trip(app, monkeypatch, tmp_path):
    from distr.gui.oracle import skin_mixin

    monkeypatch.setattr(skin_mixin, "AVATARS_DIR", str(tmp_path))
    (tmp_path / "idle.webm").touch()
    monkeypatch.setattr(webm, "_extract_frames_imageio",
                        lambda path, prepare_frame: ([prepare_frame(image())], 24))
    player = AnimationPlayer()
    window = SimpleNamespace(
        _skin_config=SimpleNamespace(type="avatar", rendering=None),
        _skin_folder="", _webm_view=None, _animation_player=player,
        gif_label=SimpleNamespace(show=lambda: None), _stop_legacy_movie=lambda: None,
        devicePixelRatioF=lambda: 1.0,
    )
    try:
        for size in (240, 112, 240):
            window.content_size = size
            skin_mixin.OracleSkinMixin._play_animation(
                window, SimpleNamespace(animation="idle.webm", playback="loop")
            )
            wait_for(app, lambda: player._webm_player._decode_task is None)
            assert player._webm_player._frames[0].width() == size
    finally:
        player.stop()
