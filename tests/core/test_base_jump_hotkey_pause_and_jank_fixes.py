"""Tests for Base Jump Live quick-pause on dictation/agent PTT and 14:26-14:29 live log jank fixes."""

from __future__ import annotations

import logging
import types
from typing import Any

import pytest

from distr.core.agent.command_handler import _cmd_push_to_talk_start, _cmd_push_to_talk_stop
from distr.core.agent.services.live.diagnostic_log import RunGoal, is_phatic_non_goal_utterance
from distr.gui.oracle.live_runtime import LiveDesktopRuntimeBridge


class _FakeTransport:
    def __init__(self) -> None:
        self.resumed_calls: list[bool] = []
        self.audio_active: list[bool] = []

    async def resume_after_live(self, restart: bool = False) -> None:
        self.resumed_calls.append(bool(restart))

    def input(self):
        parent = self

        class _In:
            def set_audio_input_active(self, active: bool) -> None:
                parent.audio_active.append(bool(active))

            def get_input_health(self) -> dict[str, Any]:
                return {"active": True}

        return _In()


class _FakeSTT:
    def __init__(self) -> None:
        self.ptt_calls: list[tuple[bool, bool]] = []

    def set_ptt_active(self, active: bool, queue_interruption: bool = True) -> None:
        self.ptt_calls.append((bool(active), bool(queue_interruption)))

    def discard_voice_capture(self) -> None:
        pass


def _make_suspended_session():
    s = types.SimpleNamespace()
    s.logger = logging.getLogger("test_ptt_live_wake")
    s._live_suspend_state = {"is_listening": True, "helper_was_running": True}
    s.is_listening = False
    s.ptt_active = False
    s._ptt_for_dictation = False
    s._ptt_release_handle = None
    s.transport = _FakeTransport()
    s.stt_service = _FakeSTT()
    s.llm_service = None
    s.tts_service = None
    s.s2s_service = None
    s.runner = None
    s._main_loop = None
    return s


@pytest.mark.parametrize("for_dictation", [False, True])
def test_cmd_push_to_talk_wakes_main_voice_from_live_suspend(for_dictation: bool) -> None:
    """Both Agent PTT and Dictation PTT wake the suspended audio helper instead of dropping or capturing empty audio."""
    s = _make_suspended_session()
    _cmd_push_to_talk_start(s, {"for_dictation": for_dictation})
    assert s._live_suspend_state is None
    assert s.ptt_active is True
    assert s._ptt_for_dictation is for_dictation
    assert len(s.stt_service.ptt_calls) == 1
    assert s.stt_service.ptt_calls[0][0] is True

    _cmd_push_to_talk_stop(s, {})


@pytest.mark.asyncio
async def test_live_runtime_pause_gated_mic_suppresses_audio_while_paused_and_resumes() -> None:
    """Base Jump Live mic forwarding mutes immediately during pause_for_hotkey and resumes cleanly."""
    bridge = LiveDesktopRuntimeBridge(
        speak_replies=False,
        allow_network_llm_gates=False,
    )

    async def _raw_chunks():
        for i in range(4):
            if i == 1:
                bridge.pause_for_hotkey("dictation_hotkey_pressed")
            elif i == 3:
                bridge.resume_after_hotkey()
            yield f"chunk-{i}".encode()

    out = [c async for c in bridge._wrap_pause_gated_mic(_raw_chunks())]
    # chunk-0 (before pause) and chunk-3 (after resume) pass; chunk-1 and chunk-2 are suppressed!
    assert out == [b"chunk-0", b"chunk-3"]
    assert bridge._paused_for_hotkey.is_set() is False


def test_multi_turn_goal_parses_followup_requests_without_phatic_rejection() -> None:
    """Substantive follow-up asks in Base Jump Live parse to non-phatic RunGoals with updated targets."""
    g1 = RunGoal.from_input("Open the top email in the inbox", allow_desktop_control=True)
    g2 = RunGoal.from_input("Go back to my inbox", allow_desktop_control=True)
    assert not is_phatic_non_goal_utterance("Open the top email in the inbox")
    assert not is_phatic_non_goal_utterance("Go back to my inbox")
    assert "email" in g1.target.lower()
    assert "inbox" in g2.target.lower()


def test_structured_caption_points_and_target_anchoring() -> None:
    """Structured screen explanations parse into title + bullets and anchor beside the target without clipping."""
    from distr.gui.copilot_overlay import compute_anchored_caption_rect, format_live_caption_points

    # 1) Explicit title + bullet points
    title, bullets = format_live_caption_points(
        "South Coast Surf Report\n- Sender: demoowner@gmail.com\n- Forecast: 22 to 23 Dec\n- 2 linked YouTube videos"
    )
    assert title == "South Coast Surf Report"
    assert len(bullets) == 3
    assert bullets[0] == "Sender: demoowner@gmail.com"

    # 2) Inline ordinal prose -> structured points
    t2, b2 = format_live_caption_points(
        "First, the header is clipped. Second, the primary button is off-center. Third, the font is too small."
    )
    assert len(b2) == 3

    # 3) Short conversational reply stays in compact pill mode (no forced bullets)
    t3, b3 = format_live_caption_points("Done. Opening Mailshot now.")
    assert t3 == "" and b3 == []

    # 4) Target-anchored placement: prefers right of target, flips left near right edge
    x_r, y_r, side_r = compute_anchored_caption_rect(
        anchor_rect=(200, 300, 180, 48),
        card_size=(340, 140),
        screen_rect=(0, 0, 1920, 1080),
    )
    assert side_r == "right"
    assert x_r >= 200 + 180 + 14

    x_l, y_l, side_l = compute_anchored_caption_rect(
        anchor_rect=(1650, 300, 200, 48),
        card_size=(340, 140),
        screen_rect=(0, 0, 1920, 1080),
    )
    assert side_l == "left"
    assert x_l + 340 <= 1650 - 14


def test_on_demand_product_knowledge_zero_bloat_and_full_coverage() -> None:
    """Product knowledge injects 0 tokens on normal turns and retrieves targeted cards on DecisionsAI questions."""
    from distr.core.agent.product_knowledge import PRODUCT_KNOWLEDGE_CARDS, retrieve_product_knowledge

    # 1) Zero bloat on ordinary non-product turns
    assert retrieve_product_knowledge("Refactor the login middleware in auth.py") == ""
    assert retrieve_product_knowledge("What is the weather in Cape Town today?") == ""

    # 2) Targeted retrieval across all key product areas
    k_overview = retrieve_product_knowledge("What can you do?")
    assert "Decisions AI" in k_overview and "Basejump Live" in k_overview

    k_bj = retrieve_product_knowledge("How does Base Jump Live work? Do I need push to talk?")
    assert "do NOT need to press Push-to-Talk" in k_bj
    assert "quick-pauses" in k_bj

    k_aec = retrieve_product_knowledge("How does echo cancellation and AEC work with my mic?")
    assert "VPIO" in k_aec and "Acoustic Echo Cancellation" in k_aec

    k_msg = retrieve_product_knowledge("How do I connect Telegram, WhatsApp, and Incoming Triage?")
    assert "Telegram" in k_msg and "WhatsApp" in k_msg and "Incoming Triage" in k_msg

    k_mcp = retrieve_product_knowledge("How do I connect MCP servers and set API keys or endpoints in settings?")
    assert "MCP" in k_mcp and "API keys" in k_mcp

    k_dev = retrieve_product_knowledge("Explain the Development area, Snippets, Calendar, and Startup Terminals")
    assert "Kanban" in k_dev and "Snippets" in k_dev and "Terminals" in k_dev

    assert len(PRODUCT_KNOWLEDGE_CARDS) == 10


@pytest.mark.asyncio
async def test_quick_fire_instant_reflex_scroll_and_duplicate_suppression() -> None:
    """Polite spoken commands like 'Can you please scroll down?' fire immediately without double-scrolling."""
    import asyncio
    import time
    from distr.core.instant_commands import match_instant

    # 1) Polite question-mark phrasings and common browser/scroll shortcuts match in <1ms
    i_down = match_instant("Can you please scroll down?", platform="macos", app="Brave Browser")
    assert i_down is not None and i_down.kind == "scroll" and i_down.dy > 0

    i_top = match_instant("Could you scroll to the top of the page?", platform="macos", app="Brave Browser")
    assert i_top is not None and i_top.kind == "press" and i_top.keys == ("cmd", "up")

    i_bot = match_instant("Go to the bottom", platform="macos", app="Brave Browser")
    assert i_bot is not None and i_bot.kind == "press" and i_bot.keys == ("cmd", "down")

    i_tab = match_instant("Can you go to the next tab?", platform="macos", app="Brave Browser")
    assert i_tab is not None and i_tab.kind == "press" and i_tab.keys == ("control", "tab")

    i_close = match_instant("Close this tab?", platform="macos", app="Brave Browser")
    assert i_close is not None and i_close.kind == "press" and i_close.keys == ("cmd", "w")

    i_back = match_instant("Could you go back?", platform="macos", app="Brave Browser")
    assert i_back is not None and i_back.kind == "press" and i_back.keys == ("cmd", "[")

    # 2) LiveDesktopRuntimeBridge fires quick-fire reflex directly and suppresses duplicate LLM scroll
    dispatched: list[tuple[str, dict[str, Any]]] = []
    bridge = LiveDesktopRuntimeBridge(speak_replies=False, allow_network_llm_gates=False)

    async def _fake_exec(tool: str, args: dict[str, Any]) -> dict[str, Any]:
        dispatched.append((tool, dict(args)))
        return {"ok": True, "state_changed": True, "goal_verified": True}

    bridge._pinned_executor = _fake_exec
    bridge._loop = asyncio.get_running_loop()

    fired = bridge._try_fire_instant_reflex("Can you please scroll down?")
    assert fired is True
    await asyncio.sleep(0.05)
    assert len(dispatched) == 1
    assert dispatched[0][0] == "scroll"
    assert dispatched[0][1]["direction"] == "down"

    # Follow-up "more?" repeats scroll within 15s
    fired_more = bridge._try_fire_instant_reflex("more?")
    assert fired_more is True
    await asyncio.sleep(0.05)
    assert len(dispatched) == 2
    assert dispatched[1][1]["direction"] == "down"

    # Duplicate Gemini Live scroll within 3.5s is suppressed by _recent_instant_reflex
    assert bridge._recent_instant_reflex is not None
    assert bridge._recent_instant_reflex[0] == "scroll"
    assert (time.monotonic() - bridge._recent_instant_reflex[1]) < 3.5


def test_oracle_speaks_live_desktop_credit_and_error_notices_cleanly() -> None:
    """Depleted credits or API errors open the provider billing URL (with cooldown) and speak a humanized notice."""
    import queue as _q
    from distr.core.provider_alerts import notify_provider_issue, reset_provider_alert_cooldowns
    from distr.gui.oracle.menu import MenuTrayMixin

    reset_provider_alert_cooldowns()
    opened_urls: list[str] = []
    spoken_lines: list[str] = []

    # 1) Gemini depleted credits -> opens https://aistudio.google.com/spend + humanized speech
    a_gem = notify_provider_issue(
        provider="gemini",
        error_text="Your prepayment credits are depleted. Please go to AI Studio at https://aistudio.google.com/projects",
        role="base_jump_live",
        speak_fn=spoken_lines.append,
        browser_opener=lambda u: opened_urls.append(u) or True,
        cooldown_s=60.0,
    )
    assert a_gem.kind == "billing_depleted"
    assert a_gem.billing_url == "https://aistudio.google.com/spend"
    assert a_gem.opened_browser is True
    assert opened_urls == ["https://aistudio.google.com/spend"]
    assert "gemini" in a_gem.spoken_text.lower() and "https://" not in a_gem.spoken_text

    # 2) Cooldown prevents spamming duplicate tabs on immediate retry
    a_gem2 = notify_provider_issue(
        provider="gemini",
        error_text="Your prepayment credits are depleted.",
        role="base_jump_live",
        browser_opener=lambda u: opened_urls.append(u) or True,
        cooldown_s=60.0,
    )
    assert a_gem2.opened_browser is False
    assert len(opened_urls) == 1

    # 3) OpenRouter 402 cap hit -> opens https://openrouter.ai/settings/credits
    a_or = notify_provider_issue(
        provider="openrouter",
        error_text="Error code: 402 - insufficient credits / usage cap reached",
        role="llm",
        browser_opener=lambda u: opened_urls.append(u) or True,
        cooldown_s=60.0,
    )
    assert a_or.billing_url == "https://openrouter.ai/settings/credits"
    assert a_or.opened_browser is True

    # 4) ElevenLabs TTS fallback to Kokoro -> opens subscription page + mentions Kokoro
    a_tts = notify_provider_issue(
        provider="elevenlabs",
        error_text="ElevenLabs quota exceeded",
        role="tts",
        fallback_to="Kokoro",
        browser_opener=lambda u: opened_urls.append(u) or True,
        cooldown_s=60.0,
    )
    assert a_tts.billing_url == "https://elevenlabs.io/app/subscription"
    assert a_tts.opened_browser is True
    assert "kokoro" in a_tts.spoken_text.lower()

    # 5) MenuTrayMixin queues speak_text_directly cleanly
    reset_provider_alert_cooldowns()
    cmd_q: _q.Queue = _q.Queue()

    class _DummyMenu(MenuTrayMixin):
        def _live_agent_command_queue(self):
            return cmd_q

    m = _DummyMenu()
    ok = m._speak_live_desktop_notice("Base Jump Live stopped: Your prepayment credits are depleted.")
    assert ok is True
    cmd, payload = cmd_q.get_nowait()
    assert cmd == "speak_text_directly"
    assert "credits" in payload["text"].lower() and "https://" not in payload["text"]


def test_basejump_live_suppresses_routine_action_chatter_and_keeps_real_answers() -> None:
    """Routine actions (scroll down, click, done, verification recaps) produce zero caption chatter."""
    from distr.core.agent.services.live.gemini_live_desktop import LIVE_DESKTOP_SYSTEM_INSTRUCTION
    from distr.gui.oracle.live_runtime import LiveDesktopRuntimeBridge

    assert "ACTION FIRST, ZERO ACTION CHATTER" in LIVE_DESKTOP_SYSTEM_INSTRUCTION
    assert "completely silent" in LIVE_DESKTOP_SYSTEM_INSTRUCTION.lower()

    # Must suppress routine action chatter, pre-action process narration, and verification recaps
    suppressed = [
        "Done.",
        "Scrolled down.",
        "Scrolling down now.",
        "I've scrolled down and checked that it succeeded.",
        "I verified that the scroll worked successfully.",
        "Clicked Inbox.",
        "Opening Mailshot.",
        "All set!",
        "Sure, let's get that tab open... I'm going",
        "Oh, right here... I'll scroll down on the Guitar Tricks page.",
        "Okay, I'll open that tab for you now.",
        "Let me click that button.",
    ]
    for sample in suppressed:
        assert LiveDesktopRuntimeBridge._is_routine_action_chatter(sample) is True, sample

    # Exact 15:57 spoken scroll variants must all match <1ms instant reflexes
    from distr.core.instant_commands import match_instant

    now = 100.0
    m1 = match_instant("Okay, can you scroll down?", platform="macos", app="Brave Browser")
    assert m1 is not None and m1.kind == "scroll" and m1.dy > 0

    m2 = match_instant("Okay, can you scroll down a little bit more?", platform="macos", app="Brave Browser")
    assert m2 is not None and m2.kind == "scroll" and m2.dy > 0

    m3 = match_instant("Scroll some more.", platform="macos", last_scroll=(now - 5.0, 0, 360), now=now, app="Brave Browser")
    assert m3 is not None and m3.kind == "repeat" and m3.dy > 0

    m4 = match_instant("Do it again.", platform="macos", last_scroll=(now - 10.0, 0, 360), now=now, app="Brave Browser")
    assert m4 is not None and m4.kind == "repeat" and m4.dy > 0

    # Must preserve real answers, questions, blockers, and structured screen breakdowns
    kept = [
        "The top email is from the owner about the invoice.",
        "Which of the two Inbox buttons did you mean?",
        "I couldn't find a Submit button on this page.",
        "Surf Report\n- 1.8m swell\n- Offshore wind at 12 knots",
    ]
    for sample in kept:
        assert LiveDesktopRuntimeBridge._is_routine_action_chatter(sample) is False, sample


def test_basejump_settings_sidebar_placement_and_api_endpoints(monkeypatch) -> None:
    """Base Jump Live sits directly before Initiative in Settings, has no duplicate in LLMs, and exposes live status/save APIs."""
    from pathlib import Path
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from distr.gui.web.routes.settings import create_routes

    root = Path(__file__).resolve().parents[2]
    settings_html = (root / "distr/gui/web/templates/settings/settings.html").read_text(encoding="utf-8")
    llms_html = (root / "distr/gui/web/templates/settings/sections/llms.html").read_text(encoding="utf-8")
    basejump_html = (root / "distr/gui/web/templates/settings/sections/basejump.html").read_text(encoding="utf-8")

    bj_idx = settings_html.index('data-tab="basejump"')
    init_idx = settings_html.index('data-tab="initiative"')
    assert bj_idx < init_idx
    assert 'id="tab-basejump"' in settings_html
    assert 'id="llms_live_section"' not in llms_html
    assert 'id="live_provider"' in basejump_html
    assert 'id="live_tts_enabled"' in basejump_html
    assert 'https://aistudio.google.com/apikey' in basejump_html
    assert 'https://aistudio.google.com/spend' in basejump_html

    fake_db = {
        "gemini_key": "test-key",
        "gemini_enabled": True,
        "live_provider": "gemini",
        "live_model": "gemini-2.5-flash-native-audio-preview-12-2025",
        "live_tts_enabled": False,
    }
    monkeypatch.setattr("distr.core.settings.load_settings_from_db", lambda: dict(fake_db))
    monkeypatch.setattr("distr.core.settings.save_settings_to_db", lambda data: fake_db.update(data))

    app = FastAPI()
    templates_dir = root / "distr/gui/web/templates"
    app.include_router(create_routes(templates_dir), prefix="/api")
    client = TestClient(app)

    resp = client.get("/api/basejump-status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["configured"] is True
    assert body["effective_provider"] == "gemini"
    assert body["billing_url"] == "https://aistudio.google.com/spend"
    assert body["live_tts_enabled"] is False
    assert "pricing" in body and "socket_per_min_usd" in body["pricing"]
    assert "doctor" in body and isinstance(body["doctor"].get("checks"), list)

    save_resp = client.post(
        "/api/basejump-settings",
        json={"live_provider": "gemini", "live_model": "gemini-2.5-flash-native-audio-preview-12-2025", "live_tts_enabled": True},
    )
    assert save_resp.status_code == 200
    assert save_resp.json()["live_tts_enabled"] is True
    assert fake_db["live_tts_enabled"] is True





