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
