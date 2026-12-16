"""Wave 2 verification: sub-millisecond instant commands, browser guard, EarlyTranscriber, VAD noise escape, and PTT pre-warm."""

from __future__ import annotations

import array
import asyncio
import math
import time

import pytest

from distr.core.audio.early_transcriber import EarlyTranscriber
from distr.core.audio.vad_noise_escape import EnergyVAD
from distr.core.instant_commands import (
    InstantError,
    InstantSessionTracker,
    is_browser,
    link_error,
    match_instant,
    plan_command_lines,
)
from distr.core.turn_runtime import prewarm


def _tone_pcm(duration_ms: int, amplitude: int, freq_hz: float = 220.0, rate: int = 16_000) -> bytes:
    n = int(rate * duration_ms / 1000)
    buf = array.array(
        "h",
        (int(amplitude * math.sin(2.0 * math.pi * freq_hz * i / rate)) for i in range(n)),
    )
    return buf.tobytes()


def test_instant_commands_match_in_under_2ms_and_preserve_15s_repeat():
    clock_now = [100.0]
    tracker = InstantSessionTracker(clock=lambda: clock_now[0])

    t0 = time.perf_counter()
    for _ in range(50):
        res = tracker.match_and_plan("scroll down", width=1440, height=900, pointer=(500, 400))
    elapsed_per_call_ms = ((time.perf_counter() - t0) * 1000.0) / 50.0
    assert elapsed_per_call_ms < 2.0
    assert res is not None
    _, lines = res
    assert lines == ["scroll 500 400 0 360"]

    # Within 15s: "again" repeats 360px, "a little more" repeats half (180px)
    clock_now[0] = 104.0
    _, lines_again = tracker.match_and_plan("again", width=1440, height=900, pointer=(500, 400))
    assert lines_again == ["scroll 500 400 0 360"]

    clock_now[0] = 110.0
    _, lines_little = tracker.match_and_plan("a little more", width=1440, height=900, pointer=(500, 400))
    assert lines_little == ["scroll 500 400 0 180"]

    # After 15s expiry: "again" no longer matches locally -> goes to LLM
    clock_now[0] = 130.0
    assert tracker.match_and_plan("again", width=1440, height=900) is None


def test_browser_only_shortcuts_blocked_outside_browsers_but_undo_is_global():
    assert is_browser("Google Chrome Canary") is True
    assert is_browser("Safari") is True
    assert is_browser("Xcode") is False
    assert is_browser("Mail") is False

    for phrase in ("find on this page", "go back", "reload this page", "open a new tab"):
        assert match_instant(phrase, app="Xcode", platform="macos") is None
        assert match_instant(phrase, app="Mail", platform="macos") is None
        matched = match_instant(phrase, app="Safari", platform="macos")
        assert matched is not None and matched.kind == "press"

    # Undo is safe globally across non-browser apps
    undo_xcode = match_instant("undo that", app="Xcode", platform="macos")
    assert undo_xcode is not None and undo_xcode.keys == ("cmd", "z")


def test_tasky_requests_fall_through_to_llm_and_unsafe_links_rejected():
    assert match_instant("open Safari and search for flights") is None
    assert match_instant("type a reply to Anna about tomorrow") is None
    assert match_instant('type "see you at 5, ok"') is not None

    open_gh = match_instant("open github.com/tensology")
    assert open_gh is not None and open_gh.text == "https://github.com/tensology"

    assert link_error("javascript:alert(1)") is not None
    assert link_error("file:///etc/passwd") is not None
    assert link_error("mailto:test@example.com?bcc=leak@example.com") is not None
    assert link_error("mailto:test@example.com?subject=Hello") is None

    # Click without known pointer raises user-helpful InstantError
    click_intent = match_instant("double click")
    assert click_intent is not None
    with pytest.raises(InstantError):
        plan_command_lines(click_intent, width=1440, height=900, pointer=None)


def test_vad_noise_escape_closes_under_steady_fan_noise_without_cutting_pauses():
    vad = EnergyVAD(rate=16_000)
    chunk_ms = 30

    # 1. Room quiet (-65 dBFS) -> loud speech (amp 12000 ~ -8.7 dBFS, 450 ms) -> steady fan hum (amp 400 ~ -38 dBFS)
    events = []
    for _ in range(5):
        events.extend(vad.feed(_tone_pcm(chunk_ms, 15)))
    for _ in range(15):
        events.extend(vad.feed(_tone_pcm(chunk_ms, 12000)))
    ended_at_chunk = None
    for idx in range(40):
        ev = vad.feed(_tone_pcm(chunk_ms, 400))
        events.extend(ev)
        if any(e.kind == "end" for e in ev):
            ended_at_chunk = idx
            break

    assert any(e.kind == "start" for e in events)
    assert ended_at_chunk is not None, "Steady fan hum must trigger noise escape instead of hanging"
    # 750 ms steady noise at 30 ms chunks -> closes around chunk 24-26 (< 1.0 s)
    assert 22 <= ended_at_chunk <= 28

    # 2. Speech with 240 ms pause (< 500 ms hangover) + trailing word must NOT cut off early
    vad2 = EnergyVAD(rate=16_000)
    end_count = 0
    for _ in range(12):
        end_count += sum(1 for e in vad2.feed(_tone_pcm(chunk_ms, 10000)) if e.kind == "end")
    # 240 ms mid-sentence pause (8 chunks of silence)
    for _ in range(8):
        end_count += sum(1 for e in vad2.feed(_tone_pcm(chunk_ms, 5)) if e.kind == "end")
    assert end_count == 0, "Short mid-sentence pause must not cut utterance early"
    # Second half of sentence
    for _ in range(10):
        end_count += sum(1 for e in vad2.feed(_tone_pcm(chunk_ms, 9000)) if e.kind == "end")
    assert end_count == 0
    # Final 540 ms silence closes cleanly once
    for _ in range(18):
        end_count += sum(1 for e in vad2.feed(_tone_pcm(chunk_ms, 5)) if e.kind == "end")
    assert end_count == 1


def test_early_transcriber_finishes_during_pause_and_discards_on_soft_murmur():
    async def _scenario():
        calls: list[int] = []

        async def fake_stt(pcm: bytes, rate: int) -> str:
            calls.append(len(pcm))
            await asyncio.sleep(0.02)
            return f"early-{len(pcm)}"

        early = EarlyTranscriber(transcribe_fn=fake_stt, rate=16_000, pause_ms=250)
        buf = bytearray()

        # Quiet room -> 360 ms voiced speech -> 300 ms quiet pre-release pause
        for _ in range(4):
            c = _tone_pcm(30, 10)
            buf.extend(c)
            early.feed(c, buf)
        for _ in range(12):
            c = _tone_pcm(30, 11000)
            buf.extend(c)
            early.feed(c, buf)
        for _ in range(10):
            c = _tone_pcm(30, 10)
            buf.extend(c)
            early.feed(c, buf)

        await asyncio.sleep(0.05)
        result = await early.take()
        assert result is not None and result.startswith("early-")
        assert early.stats.started == 1
        assert early.stats.used == 1
        assert early.stats.discarded == 0

        # Now test soft trailing murmur invalidation: speech -> 300 ms pause -> soft murmur (amp 350 ~ -39 dBFS)
        buf2 = bytearray()
        for _ in range(10):
            c = _tone_pcm(30, 11000)
            buf2.extend(c)
            early.feed(c, buf2)
        for _ in range(10):
            c = _tone_pcm(30, 10)
            buf2.extend(c)
            early.feed(c, buf2)
        assert early.stats.started == 2
        # Soft trailing murmur above room noise floor invalidates the partial snapshot
        murmur = _tone_pcm(30, 350)
        buf2.extend(murmur)
        early.feed(murmur, buf2)
        assert await early.take() is None
        assert early.stats.discarded == 1

    asyncio.run(_scenario())


def test_ptt_prewarm_debounces_and_runs_cleanly(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(prewarm, "_last_prewarm_at", float("-inf"))
    summary = prewarm.prewarm_for_turn_sync(
        {"transcription_model": "Whisper.cpp (Local & Offline)", "llm_provider": "ollama"},
        refresh_desktop=False,
        warm_network=False,
    )
    assert summary["onnx_preloaded"] is False
    assert summary["desktop_refreshed"] is False

    now = [50.0]
    monkeypatch.setattr(prewarm, "prewarm_for_turn_sync", lambda *a, **k: {})
    assert prewarm.trigger_ptt_prewarm_async({"llm_provider": "ollama"}, clock=lambda: now[0], min_interval_s=4.0) is True
    now[0] = 51.0
    assert prewarm.trigger_ptt_prewarm_async({"llm_provider": "ollama"}, clock=lambda: now[0], min_interval_s=4.0) is False
    now[0] = 55.0
    assert prewarm.trigger_ptt_prewarm_async({"llm_provider": "ollama"}, clock=lambda: now[0], min_interval_s=4.0) is True
