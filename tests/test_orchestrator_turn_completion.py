"""Regression tests for orchestrator turn completion, truthful pre-tool speech,
mid-turn Oracle thinking guard, ambient/dictation interruption immunity during
active tool/background chains, and fast multi-display screenshot checks.

Reproduces the live conversational defects observed in chat 3426 (turns 5385-5391).
"""

from __future__ import annotations

import asyncio
import queue
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest


def test_pre_tool_acknowledgment_separates_screenshot_browser_and_queued_delegations() -> None:
    from distr.core.agent.services.llm.openai_compat import (
        _pending_ack_work,
        _pre_tool_acknowledgment_text,
    )
    from distr.core.agent.tool_intents import forced_tool_names_for_text
    from distr.core.chat_turns import _ack_text

    screenshot_tc = [{"function": {"name": "screenshot_analyzer", "arguments": "{}"}}]
    vision_tc = [{"function": {"name": "vision_analyzer", "arguments": "{}"}}]
    browser_tc = [{"function": {"name": "playwright_browser", "arguments": "{}"}}]
    pi_tc = [{"function": {"name": "pi_agent", "arguments": "{}"}}]
    wf_tc = [{"function": {"name": "run_workflow", "arguments": "{}"}}]

    # Screenshot checks must NEVER claim "Queued" or "open the browser and check"
    ack_screen = _pre_tool_acknowledgment_text(screenshot_tc)
    assert ack_screen == "Checking your screen now."
    assert "browser" not in ack_screen.lower()
    assert "queued" not in ack_screen.lower()
    assert "browser" not in _pending_ack_work(screenshot_tc).lower()
    assert _ack_text("screenshot_analyzer") == "Checking your screen now."

    # Image vision check
    ack_vision = _pre_tool_acknowledgment_text(vision_tc)
    assert ack_vision == "Checking that image now."
    assert "queued" not in ack_vision.lower()

    # Inline browser check says browser, without claiming it is sitting in a queue
    ack_browser = _pre_tool_acknowledgment_text(browser_tc)
    assert ack_browser == "Checking that in the browser now."
    assert "queued" not in ack_browser.lower()

    # True async background delegations keep honest "Queued: ..." phrasing
    assert _pre_tool_acknowledgment_text(pi_tc) == "Queued: hand that to Pi."
    assert _pre_tool_acknowledgment_text(wf_tc) == "Queued: start the workflow."

    # Conversational "we're both looking at the same thing..." pins screenshot_analyzer
    intents = forced_tool_names_for_text(
        'We\'re both looking at the same thing with Decisions AI Live Setup, where it says "audit current actuator"'
    )
    assert "screenshot_analyzer" in intents


def test_player_close_preserves_thinking_while_agent_turn_active_and_resets_when_finished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from distr.app import events_chat_audio_mixin
    from distr.app.events_chat_audio_mixin import EventsChatAudioMixin

    class _DummySignals:
        chat_stream_started = MagicMock()
        chat_stream_finished = MagicMock()
        typing_indicator_changed = MagicMock()
        player_stop = MagicMock()
        emit_hide_player_window = MagicMock()

    monkeypatch.setattr(events_chat_audio_mixin, "signal_manager", _DummySignals())

    class _App(EventsChatAudioMixin):
        pass

    app = _App()
    app._event_dedup_cache = {}
    app._tts_active_sessions = 0
    app.player_window = None
    dispatcher = MagicMock()
    dispatcher.get_current_hook.return_value = "thinking"
    app.oracle_window = MagicMock(
        oracle_visible=True,
        _event_dispatcher=dispatcher,
        _chat_bubble=MagicMock(),
    )

    # Turn begins (typing indicator ON); pre-tool ack finishes playing while tool is still running
    app._evt_chat_stream("typing_indicator_changed", {"show": True})
    assert app._agent_turn_active is True

    app._close_player_if_tts_complete("playback_finished")
    dispatcher.force_idle.assert_not_called()

    # Turn finishes (chat_stream_finished); stale thinking after final playback now resets to idle
    app._evt_chat_stream("chat_stream_finished", {"chat_id": 3426, "response_text": "All checked."})
    assert app._agent_turn_active is False

    app._close_player_if_tts_complete("playback_finished")
    dispatcher.force_idle.assert_called_once_with("events:player_close_thinking_guard")


@pytest.mark.asyncio
async def test_inflight_tool_and_background_chain_survive_unsolicited_vad_and_dictation_interrupts() -> None:
    from distr.core.agent import command_handler
    from distr.core.agent.libs import InterruptionFrame, UserStartedSpeakingFrame
    from distr.core.agent.services.llm.mixins.context_prompt import ContextPromptMixin
    from distr.core.agent.services.llm.mixins.turn_activation import TurnActivationMixin

    class _DummyBase:
        async def process_frame(self, frame: Any, direction: Any) -> None:
            pass

    class _FakeLLM(TurnActivationMixin, ContextPromptMixin, _DummyBase):
        def __init__(self) -> None:
            self._is_hands_free = True
            self._is_dictating = False
            self._one_shot_dictation_armed = False
            self._dictation_release_pending = False
            self._ptt_active = False
            self._cancelled = False
            self._tool_execution_in_progress = True
            self._background_chain = None
            self.chat_manager = None
            self.event_queue = None
            self.pushed: list[Any] = []
            self._generation_task: asyncio.Task[Any] | None = None

        async def push_frame(self, frame: Any, direction: Any = None) -> None:
            self.pushed.append(frame)

    llm = _FakeLLM()
    completed: list[str] = []

    async def _slow_tool_turn() -> str:
        await asyncio.sleep(0.08)
        completed.append("tool_turn_finished")
        return "done"

    llm._generation_task = asyncio.create_task(_slow_tool_turn())

    # 1) Unsolicited hands-free VAD UserStartedSpeakingFrame + InterruptionFrame during tool run:
    #    frames forward downstream to quiet TTS, but MUST NOT cancel _generation_task!
    await llm.process_frame(UserStartedSpeakingFrame(), "down")
    await llm.process_frame(InterruptionFrame(), "down")
    assert not llm._generation_task.cancelled()
    assert llm._cancelled is False
    await llm._generation_task
    assert completed == ["tool_turn_finished"]

    # 2) BackgroundChainRunner in flight + Dictation hotkey pressed:
    #    dictation must NOT arm agent PTT on llm_service and must NOT cancel background chain!
    bg_done: list[str] = []

    async def _bg_work() -> None:
        await asyncio.sleep(0.08)
        bg_done.append("bg_finished")

    bg_task = asyncio.create_task(_bg_work())
    bg_cancel_called = {"v": False}
    llm._tool_execution_in_progress = False
    llm._background_chain = SimpleNamespace(
        task=bg_task,
        cancelled=False,
        cancel=lambda: (bg_cancel_called.__setitem__("v", True), bg_task.cancel()),
    )
    llm._is_dictating = True

    fake_session = SimpleNamespace(
        logger=MagicMock(),
        ptt_active=False,
        is_hands_free=True,
        is_dictating=True,
        llm_service=llm,
        tts_service=SimpleNamespace(_cancelled=False, _text_buffer="", set_ptt_active=MagicMock()),
        stt_service=SimpleNamespace(set_ptt_active=MagicMock(), set_dictating=MagicMock()),
        s2s_service=None,
        runner=None,
        transport=SimpleNamespace(input=lambda: SimpleNamespace(get_input_health=lambda: {})),
    )
    orig_set_audio = command_handler._set_audio_input_active
    command_handler._set_audio_input_active = lambda *_a, **_k: None
    try:
        command_handler._cmd_push_to_talk_start(fake_session, {"for_dictation": True})
    finally:
        command_handler._set_audio_input_active = orig_set_audio

    assert llm._ptt_active is False
    assert llm._cancelled is False

    await llm.process_frame(InterruptionFrame(), "down")
    assert bg_cancel_called["v"] is False
    await bg_task
    assert bg_done == ["bg_finished"]

    # 3) Explicit user Stop / Agent PTT sets _cancelled=True beforehand -> InterruptionFrame MUST cancel!
    llm._is_dictating = False
    llm._tool_execution_in_progress = True
    long_task = asyncio.create_task(asyncio.sleep(10.0))
    llm._generation_task = long_task
    llm._cancelled = True
    await llm.process_frame(InterruptionFrame(), "down")
    await asyncio.sleep(0)
    assert long_task.cancelled()


@pytest.mark.asyncio
async def test_background_chain_delivers_via_event_queue_and_cleanup_does_not_close_stream_early() -> None:
    from distr.core.agent.services.llm.background_chain import BackgroundChainRunner
    from distr.core.agent.services.llm.openai_compat import OpenAICompatibleLLMService

    ev_q: queue.Queue[Any] = queue.Queue()
    added_msgs: list[tuple[int, str]] = []
    stream_finishes: list[tuple[str, str]] = []

    fake_chat_mgr = SimpleNamespace(
        get_current_chat=lambda: 3426,
        add_assistant_message=lambda cid, txt: (added_msgs.append((cid, txt)) or 5401),
    )

    bg_task = asyncio.create_task(asyncio.sleep(5.0))
    try:
        fake_svc = SimpleNamespace(
            SERVICE_NAME="TestOpenRouter",
            event_queue=ev_q,
            chat_manager=fake_chat_mgr,
            _speaker_enabled=False,
            _is_telegram_request=False,
            _messages=[],
            _active_chat_stream_id=3426,
            _chat_stream_terminal_emitted=False,
            _background_chain=SimpleNamespace(task=bg_task, cancelled=False),
            _cleanup_telegram_flags=lambda: None,
            _mark_chat_stream_started=lambda cid: None,
            _emit_chat_stream_finished=lambda txt, status="completed": (stream_finishes.append((txt, status)) or True),
        )

        # While background chain is still running, _cleanup_generation MUST NOT close stream or typing indicator
        OpenAICompatibleLLMService._cleanup_generation(fake_svc, True, "", "")
        assert ev_q.empty()
        assert stream_finishes == []

        # When BackgroundChainRunner finishes, it emits chat_message_added, chat_updated,
        # typing_indicator_changed(False), and finalizes stream across event_queue
        runner = BackgroundChainRunner(
            service=fake_svc,
            messages_snapshot=[],
            tools_list=[],
            chat_id=3426,
            event_queue=ev_q,
        )
        await runner._announce_result("Checked all three screens: step 2 is in progress.")
    finally:
        bg_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await bg_task

    assert added_msgs == [(3426, "Checked all three screens: step 2 is in progress.")]
    assert stream_finishes == [("Checked all three screens: step 2 is in progress.", "completed")]
    queued_events = []
    while not ev_q.empty():
        queued_events.append(ev_q.get_nowait())
    event_names = [e[0] for e in queued_events]
    assert "chat_message_added" in event_names
    assert "chat_updated" in event_names
    assert ("typing_indicator_changed", {"show": False}) in queued_events


def test_screenshot_analyzer_low_reasoning_on_attempt_1_and_all_screens_for_readonly_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PIL import Image
    import requests

    from distr.core.agent.tools.vision import screenshot_analyzer as sa_mod
    from distr.core.agent.tools.vision.screenshot_analyzer import ScreenshotAnalyzerTool

    img1 = tmp_path / "screen_1.png"
    img2 = tmp_path / "screen_2.png"
    Image.new("RGB", (320, 200), (30, 40, 60)).save(img1)
    Image.new("RGB", (320, 200), (50, 70, 90)).save(img2)

    captured_regions: list[str] = []
    posted_payloads: list[dict[str, Any]] = []

    def _fake_capture(self_tool: Any, region: str, tdir: str):
        captured_regions.append(region)
        p1 = Path(tdir) / "screen_1.png"
        p2 = Path(tdir) / "screen_2.png"
        p1.write_bytes(img1.read_bytes())
        p2.write_bytes(img2.read_bytes())
        return [str(p1), str(p2)], {str(p1): 1, str(p2): 2}, None

    class _FakeResp:
        status_code = 200
        text = ""

        @staticmethod
        def json() -> dict[str, Any]:
            return {
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": "Screen 1 shows Brave; Screen 2 shows Antigravity checklist."},
                    }
                ]
            }

    def _fake_post(_url: str, *, headers: Any = None, json: Any = None, timeout: Any = None):
        posted_payloads.append(dict(json or {}))
        return _FakeResp()

    monkeypatch.setattr(ScreenshotAnalyzerTool, "_capture_screenshots", _fake_capture)
    monkeypatch.setattr(
        sa_mod,
        "load_settings_from_db",
        lambda: {"openrouter_key": "test-key"},
        raising=False,
    )
    monkeypatch.setattr(
        "distr.core.settings.load_settings_from_db",
        lambda: {"openrouter_key": "test-key"},
    )
    monkeypatch.setattr(
        sa_mod,
        "resolve_vision_llm_config",
        lambda _s: ("openrouter", "deepseek/deepseek-v4.1-flash-1214"),
    )
    monkeypatch.setattr(requests, "post", _fake_post)

    tool = ScreenshotAnalyzerTool()
    out = tool._run(
        prompt="Check the Antigravity checklist progress",
        execute_action=False,
        last_user_message="Take a screenshot and see what is being done on the checklist.",
    )
    assert "Antigravity checklist" in out
    assert "[ACTION REQUIRED" not in out
    # 1) Read-only multi-display inspection upgrades omitted region to "all"
    assert captured_regions == ["all"]
    # 2) Attempt 1 (first HTTP call) already constrains OpenRouter reasoning effort="low"
    assert len(posted_payloads) == 1
    assert posted_payloads[0].get("reasoning") == {"effort": "low"}
