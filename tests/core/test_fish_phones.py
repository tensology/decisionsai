import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from distr.core.agent.services.tts import fish_phones
from distr.core.agent.tts_level import TtsLevelTap
from distr.gui.oracle.lip_sync import AvatarLipSync


def test_blank_repeats_and_two_part_vowels():
    intervals = fish_phones._intervals([6, 6, 40, 6, 5, 40, 39, 41, 42], .18)
    assert [p for _, _, p in intervals] == ["b", "b", "a", "ɪ"]
    assert all(0 <= a < b <= .18 for a, b, _ in intervals)
    assert all(left[1] <= right[0] for left, right in zip(intervals, intervals[1:]))


@pytest.mark.parametrize("mode", ["phones", "disabled", "failed", "cancel"])
def test_stream_preserves_frame_order_and_partial_tail(monkeypatch, mode):
    monkeypatch.setattr(fish_phones, "_enabled", lambda: "eric" if mode != "disabled" else False)
    monkeypatch.setattr(fish_phones, "MODEL", Path(__file__))
    cancelled = False

    def recognize(pcm, rate):
        nonlocal cancelled
        if mode == "failed":
            raise RuntimeError("broken model")
        if mode == "cancel":
            cancelled = True
        return [(0., len(pcm) / (2 * rate), "u")]

    monkeypatch.setattr(fish_phones, "recognize", recognize)
    frames = [SimpleNamespace(audio=b"x" * 1764) for _ in range(94)]
    frames.extend([SimpleNamespace(audio=b"xx"), SimpleNamespace()])

    async def stream():
        for frame in frames:
            yield frame

    async def collect():
        return [frame async for frame in fish_phones.timed_frames(stream(), 44100, lambda: cancelled)]

    result = asyncio.run(collect())
    if mode == "cancel":
        assert not result
        return
    assert list(map(id, result)) == list(map(id, frames))
    stamped = [i for i, f in enumerate(result) if getattr(f, "avatar_phones", None)]
    if mode != "phones":
        assert not stamped
        return
    assert stamped == [0, 40, 80]
    assert sum(result[i].avatar_phones[-1][1] for i in stamped) == pytest.approx(94 * .02 + 1 / 44100)
    events = []
    tap = TtsLevelTap(lambda event, data: events.append((event, data)))
    tap.schedule(result[40], 22., "fish")
    assert events == [("tts_phones", dict(phones=result[40].avatar_phones, play_at=22.,
                                          playback_id="fish", skin="eric"))]


def test_fish_timing_cannot_follow_avatar_switch():
    controller = AvatarLipSync()
    controller.configure("hayley", None, "")
    controller.schedule_phones(2., [(0., .3, "u")], skin="hayley")
    assert controller._graph._phones
    controller.configure("eric", None, "")
    controller.schedule_phones(3., [(0., .3, "u")], skin="hayley")
    assert not controller._graph._phones


def test_stream_switch_flushes_pending_audio_without_retagging(monkeypatch):
    monkeypatch.setattr(fish_phones, "MODEL", Path(__file__))
    now = 0.
    monkeypatch.setattr(fish_phones, "monotonic", lambda: now)
    monkeypatch.setattr(fish_phones, "_enabled", lambda: "eric" if now < .5 else "jack")
    monkeypatch.setattr(fish_phones, "recognize", lambda pcm, rate: [(0., len(pcm) / (2*rate), "i")])
    frames = [SimpleNamespace(audio=bytes(1764)) for _ in range(70)] + [SimpleNamespace()]

    async def source():
        nonlocal now
        for i, frame in enumerate(frames):
            if i == 54:
                now = 1.
            yield frame

    async def collect():
        return [f async for f in fish_phones.timed_frames(source(), 44100, lambda: False)]

    result = asyncio.run(collect())
    assert list(map(id, result)) == list(map(id, frames))
    assert [(i, f.avatar_phone_skin) for i, f in enumerate(result)
            if hasattr(f, "avatar_phone_skin")] == [(0, "eric"), (54, "jack")]
