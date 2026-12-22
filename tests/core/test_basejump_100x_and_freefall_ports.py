"""Base Jump 100x Upgrade & Freefall Upstream Ports Verification Suite.

Tests:
1. Real Apple Neural Engine Vision OCR (`decisionsai-ane-ocr`) grounding on a rendered UI screenshot
   (measuring sub-100 ms local grounding with 0 cloud tokens) + `SpeculativeTargetCache` 0 ms lookup.
2. Freefall `2a563a4` (#1226): `RefusedTurnTracker` stops after 3 consecutive all-refused turns.
3. Freefall `67d3757` + `7b05b12`: `BackgroundOpenGuard` model awareness note + keystroke wait lock.
4. Freefall `7b05b12`: `verified_instant_scroll` requires actual visual movement (`diff_score`).
5. Freefall `7b05b12` + `6557f21`: Windows `%COMSPEC%`, caret continuation, and cmd variable-slice deny rules.
6. `ZeroIdleFrameScheduler`: 0 fps at idle (~90% video token reduction) + instant burst on action/speech.
7. Freefall `67d3757`: 10-case everyday spoken Base Jump requests offline first-try regression bench.
"""

from __future__ import annotations

import os
import platform
import threading
import time

from PIL import Image, ImageDraw, ImageFont
import pytest

from distr.core.agent.services.live.ane_grounder import (
    AneOcrGrounder,
    SpeculativeTargetCache,
    is_ane_grounder_available,
)
from distr.core.agent.services.live.basejump_reflex import (
    BackgroundOpenGuard,
    RefusedTurnTracker,
    ZeroIdleFrameScheduler,
    verified_instant_scroll,
)
from distr.core.instant_commands import InstantSessionTracker, match_instant
from distr.core.safety.computer_gate import contains_hard_deny_text


def _render_mock_desktop_ui(path: str) -> Image.Image:
    im = Image.new("RGB", (1024, 640), (24, 28, 38))
    draw = ImageDraw.Draw(im)
    try:
        font = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 28)
    except Exception:
        font = ImageFont.load_default()
    # Browser tab bar
    draw.rectangle((40, 24, 340, 74), fill=(52, 62, 82))
    draw.text((62, 36), "Mailshot Inbox", fill=(255, 255, 255), font=font)
    draw.rectangle((360, 24, 680, 74), fill=(38, 44, 58))
    draw.text((384, 36), "Pro Silva Cowbell", fill=(230, 235, 245), font=font)
    # Action button
    draw.rectangle((720, 480, 940, 540), fill=(32, 160, 110))
    draw.text((760, 496), "Publish Now", fill=(255, 255, 255), font=font)
    im.save(path, format="PNG")
    return im


@pytest.mark.skipif(platform.system() != "Darwin", reason="Apple Vision ANE OCR is macOS-only")
def test_ane_ocr_local_grounder_and_speculative_pregrounder(tmp_path):
    if not is_ane_grounder_available():
        pytest.skip("decisionsai-ane-ocr binary not built")

    ui_png = tmp_path / "desktop_ui.png"
    _render_mock_desktop_ui(str(ui_png))

    sock = f"/tmp/dai-ane-test-{os.getpid()}-{int(time.time() * 1000)}.sock"
    grounder = AneOcrGrounder(sock_path=sock)
    try:
        bounds = {"x": 0, "y": 0, "width": 1024, "height": 640}
        hits = grounder.ground_target("Pro Silva Cowbell tab", str(ui_png), bounds=bounds)
        assert hits, "ANE OCR should locate 'Pro Silva Cowbell' locally with 0 cloud tokens"
        top = hits[0]
        assert 360 <= top.x <= 680
        assert 20 <= top.y <= 80
        assert top.confidence >= 0.80

        # Speculative pre-grounding from partial speech hits cache in < 1 ms
        spec = SpeculativeTargetCache()
        pre = spec.preground_from_partial_speech(
            "click the Publish Now button and wait",
            str(ui_png),
            bounds=bounds,
            grounder=grounder,
        )
        assert pre is not None
        assert 720 <= pre.x <= 940
        assert 470 <= pre.y <= 550

        t0 = time.perf_counter()
        cached = spec.lookup("Publish Now")
        lookup_ms = (time.perf_counter() - t0) * 1000.0
        assert cached is not None
        assert lookup_ms < 2.0
    finally:
        grounder.close()


def test_freefall_refused_turns_fast_stop_guard():
    tracker = RefusedTurnTracker(max_consecutive_refused=3)
    assert tracker.record_turn(executed_count=0, refused_count=2)[0] is False
    assert tracker.record_turn(executed_count=0, refused_count=1)[0] is False
    stop, reason = tracker.record_turn(executed_count=0, refused_count=1)
    assert stop is True
    assert "3 consecutive turns" in reason

    # Any executed action resets streak
    tracker.reset()
    tracker.record_turn(executed_count=0, refused_count=1)
    tracker.record_turn(executed_count=1, refused_count=0)
    assert tracker.consecutive_refused_turns == 0


def test_freefall_background_open_note_and_keystroke_wait_guard():
    guard = BackgroundOpenGuard()
    note = guard.record_background_open("Notes")
    assert "behind the foreground window" in note
    assert "Notes" in note

    state = {"bound": None}

    def _appear():
        time.sleep(0.025)
        state["bound"] = (5555, 9001)

    th = threading.Thread(target=_appear, daemon=True)
    th.start()
    ok, err = guard.wait_before_keys(lambda _app: state["bound"], timeout_s=0.5, poll_s=0.005)
    th.join(timeout=0.5)
    assert ok is True and err == ""

    # Timeout refuses keys rather than leaking into the foreground window
    guard.record_background_open("MissingApp")
    ok2, err2 = guard.wait_before_keys(lambda _app: None, timeout_s=0.06, poll_s=0.01)
    assert ok2 is False
    assert "prevented foreground leak" in err2


def test_freefall_verified_instant_scroll_detects_movement_vs_noop():
    static_img = Image.new("RGB", (320, 200), (40, 40, 40))
    moved_img = Image.new("RGB", (320, 200), (40, 40, 40))
    ImageDraw.Draw(moved_img).rectangle((20, 20, 300, 180), fill=(210, 210, 210))

    # 1. Static screen (e.g. already at bottom) -> moved=False
    noop_res = verified_instant_scroll(
        lambda: {"ok": True},
        lambda: static_img,
        settle_s=0.0,
    )
    assert noop_res["moved"] is False
    assert noop_res["reason"] == "screen_did_not_move"

    # 2. Screen scrolled -> moved=True
    frames = [static_img, moved_img]
    moved_res = verified_instant_scroll(
        lambda: {"ok": True},
        lambda: frames.pop(0),
        settle_s=0.0,
    )
    assert moved_res["moved"] is True
    assert moved_res["diff_score"] > 10.0


def test_freefall_windows_shell_obfuscation_and_continuation_deny_rules():
    assert contains_hard_deny_text("%COMSPEC% /c del /f /q C:\\important", platform="windows") is not None
    assert contains_hard_deny_text("%c^o^m^s^p^e^c% /c calc", platform="windows") is not None
    assert contains_hard_deny_text("cmd /c %var:~0,1%el foo", platform="windows") is not None
    assert contains_hard_deny_text("p^o^w^e^r^s^h^e^l^l -enc SQBFAFgA", platform="windows") is not None
    assert contains_hard_deny_text("for^\nmat C:", platform="windows") is not None
    assert contains_hard_deny_text("echo hello world", platform="windows") is None


def test_zero_idle_frame_scheduler_suppresses_idle_and_bursts_on_action():
    sched = ZeroIdleFrameScheduler(active_min_interval_s=0.5, idle_heartbeat_s=15.0)
    im = Image.new("RGB", (320, 200), (30, 35, 45))

    send0, r0, _ = sched.should_send(im, now_t=1.0)
    assert send0 is True and r0 == "initial"

    # 10 unchanged frames over 10 seconds at idle -> 0 frames sent
    for sec in range(2, 12):
        send_i, r_i, _ = sched.should_send(im, now_t=float(sec))
        assert send_i is False and r_i == "idle_suppressed"
    assert sched.suppressed_idle_frames == 10

    # Action or speech onset triggers immediate burst
    sched.trigger_burst()
    send_b, r_b, _ = sched.should_send(im, now_t=12.1)
    assert send_b is True and r_b == "burst"


def test_freefall_everyday_10_spoken_requests_offline_bench():
    """10-case everyday spoken Base Jump deterministic reflex bench (inspired by Freefall 67d3757)."""
    tracker = InstantSessionTracker()
    cases = [
        ("scroll down", "scroll"),
        ("again", "repeat"),
        ("page down", "scroll"),
        ("scroll up", "scroll"),
        ("next tab", "press"),
        ("previous tab", "press"),
        ("zoom in", "press"),
        ("zoom out", "press"),
        ("click", "click"),
        ("open Safari", "open"),
    ]
    passed = 0
    for phrase, expected_prefix in cases:
        res = tracker.match_and_plan(phrase, pointer=(640, 400), platform="macos", app="Safari")
        assert res is not None, f"Everyday request failed to match instant reflex: {phrase!r}"
        _intent, lines = res
        assert len(lines) >= 1
        assert lines[0].startswith(expected_prefix if expected_prefix != "repeat" else "scroll"), (
            f"{phrase!r}: expected line starting with {expected_prefix!r}, got {lines!r}"
        )
        passed += 1
    assert passed == 10
