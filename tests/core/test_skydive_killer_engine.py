"""Tests for the Base Jump Live Skydive-Killer architecture:
1. Predictive mid-sentence Buddy Cursor lock-on & bounded Action Trail
2. Zero-idle + instant-burst duplex video in GeminiLiveDuplexSession
3. Compiled Muscle-Memory Routines (RoutineStore.match + RoutineRecorder)
4. Semantic Shortcut Router (Voice Rewind/Undo + Routine matching)
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from PIL import Image

from distr.core.agent.services.live.scene_graph import ActionRewindStack, RewindEntry
from distr.core.agent.services.live.semantic_shortcuts import match_semantic_shortcut
from distr.core.agent.services.s2s.gemini_live_duplex import GeminiLiveDuplexSession
from distr.core.desktop_routines import RoutineRecorder, RoutineStore
from distr.gui.copilot_overlay import AgentCursorState, CopilotAnnotationState


def test_predictive_buddy_cursor_lock_and_action_trail():
    cursor = AgentCursorState()
    cursor.set_predictive_lock(420.0, 260.0, label="Settings", ttl_s=1.0, duration_s=0.1, now=100.0)
    snap = cursor.snapshot(now=100.05)
    assert snap["visible"] is True
    assert snap["predictive_lock"] is not None
    assert snap["predictive_lock"]["label"] == "Settings"

    # Expires after TTL
    snap_late = cursor.snapshot(now=101.5)
    assert snap_late["predictive_lock"] is None

    # Bounded 3-step action trail
    state = CopilotAnnotationState()
    state.record_action_step("Switched tab", via="ax", ms=12.0, ttl_s=4.0, now=10.0)
    state.record_action_step("Clicked Inbox", via="ane_ocr", ms=18.0, ttl_s=4.0, now=10.5)
    state.record_action_step("Scrolled down", via="reflex", ms=6.0, ttl_s=4.0, now=11.0)
    state.record_action_step("Opened thread", via="ax", ms=14.0, ttl_s=4.0, now=11.5)
    trail = state.recent_action_steps(now=12.0)
    assert len(trail) == 3
    assert [s["label"] for s in trail] == ["Clicked Inbox", "Scrolled down", "Opened thread"]


def test_gemini_live_duplex_zero_idle_and_instant_burst():
    class _FakeWS:
        def __init__(self):
            self.sent = []

        async def send(self, payload):
            self.sent.append(payload)

    sess = GeminiLiveDuplexSession(api_key="test-key")
    sess._ws = _FakeWS()
    sess._closed = False

    img_same = Image.new("RGB", (640, 360), color=(40, 60, 100))

    async def _run():
        # Frame 1 (initial) always sends
        sent1 = await sess.send_video_frame(img_same)
        assert sent1 is True
        # Move clock past MIN_VIDEO_INTERVAL_S with identical pixels -> suppressed!
        sess._last_video_sent_t -= 2.0
        sent2 = await sess.send_video_frame(img_same)
        assert sent2 is False
        assert sess.video_frames_suppressed_idle == 1

        # Tool result triggers instant video burst -> sends immediately even on identical pixels!
        await sess.send_tool_result("call-1", "click", {"ok": True})
        sent3 = await sess.send_video_frame(img_same)
        assert sent3 is True

    asyncio.run(_run())


def test_routine_recorder_and_deterministic_store_match(tmp_path: Path):
    store = RoutineStore(tmp_path / "routines")
    rec = RoutineRecorder(store, min_steps=2)
    rec.begin("open morning triage", app="Chrome")
    assert rec.record_step('click @"Inbox"') is True
    assert rec.record_step('click @"Unread"') is True
    # Destructive step is never recorded into auto-compiled muscle memory
    assert rec.record_step('click @"Delete All"') is False

    saved = rec.commit()
    assert saved is not None
    assert len(saved.commands) == 2

    matched = store.match("please run open morning triage", app="Chrome")
    assert matched is not None
    assert matched.slug == saved.slug

    # Unrelated utterance does not match
    assert store.match("check weather in cape town", app="Chrome") is None


def test_semantic_shortcut_router_voice_rewind_and_routine(tmp_path: Path):
    stack = ActionRewindStack()
    stack.push(
        RewindEntry(
            step_index=1,
            tool_name="click",
            target_label="Billing Email",
            pre_owner="Chrome",
            pre_title="Inbox",
            inverse_step={"verb": "click", "target_query": "Back"},
        )
    )
    store = RoutineStore(tmp_path / "routines")
    store.save("triage inbox", ['click @"Inbox"', 'click @"Unread"'], app="Chrome")

    # 1. Voice undo pops ActionRewindStack
    m1 = match_semantic_shortcut("wait undo that", rewind_stack=stack, routine_store=store, fg_app="Chrome")
    assert m1 is not None
    assert m1.kind == "rewind"
    assert m1.inverse_step == {"verb": "click", "target_query": "Back"}
    assert len(stack) == 0

    # 2. Routine match returns compiled routine
    m2 = match_semantic_shortcut("triage inbox", rewind_stack=stack, routine_store=store, fg_app="Chrome")
    assert m2 is not None
    assert m2.kind == "routine"
    assert m2.routine is not None and m2.routine.name == "triage inbox"


def test_coordination_fixes_phatic_barge_in_step_limit_phonetic_tab_and_filler_scroll():
    from distr.core.agent.services.live import browser_tabs as bt
    from distr.core.agent.services.live.diagnostic_log import DEFAULT_MAX_RUN_STEPS, resolve_run_budget_limits
    from distr.core.agent.services.s2s.desktop import (
        _is_explicit_correction_utterance,
        _should_barge_in_cancel_action,
    )
    from distr.core.agent.services.s2s.gemini_live_duplex import LiveDuplexEvent
    from distr.core.instant_commands import match_instant

    # 1. Phatic barge-in ("yes.", user_transcript_start) must NOT cancel an in-flight action
    assert _should_barge_in_cancel_action(LiveDuplexEvent("barge_in", {"source": "user_transcript_start"})) is False
    assert _should_barge_in_cancel_action(LiveDuplexEvent("barge_in", {"source": "output.interrupted"})) is False
    assert _is_explicit_correction_utterance("yes.") is False
    assert _is_explicit_correction_utterance("okay, cool") is False
    assert _is_explicit_correction_utterance("No, not that one.") is True
    assert _is_explicit_correction_utterance("stop!") is True

    # 2. Default step ceiling is no longer 20 steps
    assert DEFAULT_MAX_RUN_STEPS >= 200
    cost_lim, step_lim = resolve_run_budget_limits()
    assert step_lim >= 200
    assert cost_lim >= 1.0

    # 3. Conversational filler + punctuation ("Yeah, okay. Can you scroll down?") fires instant reflex
    intent = match_instant("Yeah, okay. Can you scroll down?", platform="macos")
    assert intent is not None
    assert intent.kind == "scroll"
    assert (intent.dy or 0) > 0

    # 4. Phonetic/fuzzy tab matching ("Mailspring" -> "Mailshot") without breaking substring rules
    tabs = [
        bt.Tab((1, 1), "YouTube - Brave", (100, 40), False),
        bt.Tab((1, 2), "Mailshot - Inbox - Brave", (240, 40), False),
    ]
    matched_tab, err = bt.resolve(tabs, "Mailspring")
    assert err == ""
    assert matched_tab is not None
    assert "Mailshot" in matched_tab.title


def test_preclick_ane_guard_rejects_kilo_when_query_is_south_coast(monkeypatch):
    from distr.core.agent.services.live.ane_grounder import AneOcrGrounder, verify_patch_matches_target

    monkeypatch.setattr("distr.core.agent.services.live.ane_grounder.is_ane_grounder_available", lambda: True)
    fake_g = AneOcrGrounder(sock_path="/tmp/unused.sock")
    monkeypatch.setattr(fake_g, "scan_image", lambda _img: ([{"text": "Kilo", "confidence": 0.98}], 4.2))
    img = Image.new("RGB", (1280, 720), color=(255, 255, 255))
    ok, seen = verify_patch_matches_target(
        "South Coast Surf Report mail",
        img,
        x=640,
        y=360,
        bounds={"x": 0, "y": 0, "width": 1280, "height": 720},
        grounder=fake_g,
    )
    assert ok is False
    assert "Kilo" in seen


def test_agent_tts_clause_streamer_and_hot_swap_single_voice_lock():
    from distr.core.agent.services.s2s.gemini_live_duplex import LiveDuplexEvent
    from distr.gui.oracle.live_runtime import LiveDesktopRuntimeBridge, _AgentTtsClauseStreamer

    # 1. Clause streamer emits sentence #1 immediately while sentence #2 is still streaming
    streamer = _AgentTtsClauseStreamer()
    assert streamer.feed("Opening Mailshot now. ") == ["Opening Mailshot now."]
    assert streamer.feed("Scrolling down to ") == []
    assert streamer.feed("the surf report.", final=True) == ["Scrolling down to the surf report."]

    # 2. Hot-swap on LiveDesktopRuntimeBridge enforces single-voice lock and streams to Agent TTS
    spoken: list[str] = []
    interrupted = {"n": 0}
    native_writes: list[bytes] = []

    class _FakeSink:
        def __init__(self):
            self.closed = False
            self.flushed = 0

        def write(self, b: bytes):
            native_writes.append(b)

        def flush(self):
            self.flushed += 1

        def close(self):
            self.closed = True

    sink = _FakeSink()
    bridge = LiveDesktopRuntimeBridge(
        speak_replies=True,
        tts_route_agent=False,
        agent_tts_speaker=spoken.append,
        agent_tts_interrupter=lambda: interrupted.__setitem__("n", interrupted["n"] + 1),
        mandatory_verifier_enabled=False,
    )
    bridge._audio_sink = sink

    # Hot-swap to Agent TTS mid-session: native sink MUST flush & close immediately (zero dual-voice)
    bridge.apply_live_settings({"live_tts_enabled": True, "live_tts_route_agent": True})
    assert bridge._tts_route_agent is True
    assert sink.flushed >= 1
    assert sink.closed is True

    # Incoming native Gemini audio chunk is dropped completely
    bridge._dispatch_event(LiveDuplexEvent("audio", {"pcm": b"\x01\x02\x03\x04"}))
    assert native_writes == []

    # Streaming transcript_model clauses route straight to Agent TTS immediately (real answers speak, chatter stays silent)
    bridge._dispatch_event(LiveDuplexEvent("transcript_model", {"text": "Found the email. ", "final": False}))
    assert spoken == ["Found the email."]
    bridge._dispatch_event(LiveDuplexEvent("transcript_model", {"text": "The swell is 2.4 meters.", "final": True}))
    assert spoken == ["Found the email.", "The swell is 2.4 meters."]

    # Barge-in interrupts Agent TTS immediately
    bridge._dispatch_event(LiveDuplexEvent("barge_in", {"source": "user_transcript_start"}))
    assert interrupted["n"] >= 1


def test_conversational_turn_after_tool_does_not_loop_speech_blocked():
    from distr.core.agent.services.s2s.gemini_live_duplex import LiveDuplexEvent
    from distr.gui.oracle.live_runtime import LiveDesktopRuntimeBridge

    spoken: list[str] = []
    bridge = LiveDesktopRuntimeBridge(
        speak_replies=True,
        tts_route_agent=True,
        agent_tts_speaker=spoken.append,
        mandatory_verifier_enabled=True,
    )
    # Turn 1 ran a tool
    bridge._dispatch_event(LiveDuplexEvent("tool_call", {"name": "click"}))
    bridge._dispatch_event(LiveDuplexEvent("action_executed", {"name": "click", "result": {"state_changed": True, "goal_verified": False}}))

    # Turn 2: user says "What?" (no tool called in Turn 2) -> model reply MUST NOT be speech_blocked!
    bridge._dispatch_event(LiveDuplexEvent("transcript_user", {"text": "What?", "final": True}))
    bridge._dispatch_event(LiveDuplexEvent("transcript_model", {"text": "Basejump Live is open and ready.", "final": True}))
    assert spoken == ["Basejump Live is open and ready."]

    # Action narration chatter ("Oh, I'm looking at the left-hand side panel...") is silenced from TTS
    spoken.clear()
    bridge._dispatch_event(
        LiveDuplexEvent("transcript_model", {"text": "Oh, I'm looking at the left-hand side panel now, let me click it.", "final": True})
    )
    assert spoken == []


def test_stop_live_desktop_builds_natural_spoken_cost_breakdown():
    from types import SimpleNamespace
    from distr.gui.oracle.menu import MenuTrayMixin

    dummy = SimpleNamespace(
        _format_spoken_usd=MenuTrayMixin._format_spoken_usd,
        _format_spoken_duration=MenuTrayMixin._format_spoken_duration,
    )
    fake_bridge = SimpleNamespace(
        cost_summary={
            "socket_open_seconds": 130.0,
            "socket_cost_usd": 0.17,
            "token_cost_usd": 0.002,
            "total_cost_usd": 0.172,
            "tool_round_trips": 6,
        }
    )
    text = MenuTrayMixin._build_live_stop_summary_speech(dummy, fake_bridge, 130.0)
    assert "Basejump Live stopped." in text
    assert "2 minutes 10 seconds" in text
    assert "6 actions" in text
    assert "17 cents" in text
    assert "under a cent for tokens" in text


def test_gallery_next_prev_reflex_and_arrow_goal_not_misclassified_as_draw():
    from distr.core.agent.services.live.diagnostic_log import RunGoal
    from distr.core.instant_commands import match_instant

    # 1. Saying "there's a big arrow" or "click on the arrow" must NEVER lock verb='draw'
    g1 = RunGoal.from_input("Can you go to the next image, please? There's a big arrow that says go right.")
    assert g1.verb != "draw"
    g2 = RunGoal.from_input("Click on the arrow, please.")
    assert g2.verb == "click"

    # 2. Gallery Next / Previous fire instant Right / Left arrow key reflexes (<20ms, 100% accurate)
    i_next = match_instant("Yes, go to the next one.", platform="macos")
    assert i_next is not None and i_next.kind == "press" and i_next.keys == ("right",)
    i_next2 = match_instant("Can you go to the next image, please?", platform="macos")
    assert i_next2 is not None and i_next2.kind == "press" and i_next2.keys == ("right",)
    i_prev = match_instant("Okay, go to the previous photo", platform="macos")
    assert i_prev is not None and i_prev.kind == "press" and i_prev.keys == ("left",)






