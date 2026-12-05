"""Tests for Phase 1 + Phase 2 daily-trust fixes:
- Silent empty-turn elimination across all surfaces
- Zero-tool-call action hallucination guard
- Retired Workflow Builder tool pruning
- Complete OpenAI tool parameter schemas (zero empty schemas for parameter-taking tools + Pydantic v2 anyOf fix)
"""

from __future__ import annotations

import asyncio
import inspect
import queue
from types import SimpleNamespace
from typing import Optional
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import BaseModel, Field

from distr.core.agent.services.llm.action_claim_guard import (
    EMPTY_RESPONSE_FALLBACK,
    UNVERIFIED_ACTION_FALLBACK,
    detect_unverified_action_claim,
    is_actionable_user_request,
)
from distr.core.agent.services.llm.openai_compat import OpenAICompatibleLLMService
from distr.core.agent.services.llm.tool_format import convert_tools_to_openai_format
from distr.core.agent.tools.loader import load_tools


@pytest.mark.parametrize(
    "user_msg,reply",
    [
        ("Play Spotify", "Playing Spotify now."),
        ("Set volume to 50%", "I've set the volume to 50%."),
        ("Check my Gmail for emails from Roland", "I checked your Gmail and you have no new emails from Roland."),
        ("Send an email to Roland", "I've sent the email to Roland."),
        ("Turn off Bluetooth", "Bluetooth is now off."),
        ("Open Chrome", "I've opened Chrome for you."),
        ("Pause the music", "Done."),
        ("Create a ticket for the login bug", "I created the ticket for the login bug."),
    ],
)
def test_action_claim_guard_catches_zero_tool_hallucinations(user_msg: str, reply: str):
    reason = detect_unverified_action_claim(user_msg, reply, available_tools=[{"name": "media_control"}])
    assert reason == "unverified_action_claim"


@pytest.mark.parametrize(
    "user_msg,reply",
    [
        ("Check my Gmail", "I couldn't check your Gmail because the mail tool is unavailable."),
        ("Play Spotify", "Which playlist or song would you like me to play?"),
        ("How do I mute Spotify on Mac?", "You can mute Spotify using the volume slider or Command+Down."),
        ("What is the capital of France?", "The capital of France is Paris."),
        ("Send an email to Roland", "Please confirm the subject and body before I send it."),
        ("Turn off Wi-Fi", "I can't turn off Wi-Fi without running a machine control tool."),
    ],
)
def test_action_claim_guard_allows_honest_replies_and_normal_chat(user_msg: str, reply: str):
    assert detect_unverified_action_claim(user_msg, reply, available_tools=[{"name": "media_control"}]) == ""


def test_action_claim_guard_noop_when_no_tools_available():
    assert detect_unverified_action_claim("Play Spotify", "Playing Spotify now.", available_tools=[]) == ""
    assert is_actionable_user_request("Play Spotify") is True
    assert is_actionable_user_request("Explain what Spotify is") is False


def _make_stub_openai_service(*, is_telegram: bool = False, speaker_enabled: bool = True):
    svc = object.__new__(OpenAICompatibleLLMService)
    svc.SERVICE_NAME = "OpenRouterLLMService"
    svc._speaker_enabled = speaker_enabled
    svc._is_telegram_request = is_telegram
    svc._messages = [{"role": "user", "content": "Hello"}]
    svc._telegram_fallback_text = None
    svc._last_empty_fallback = ""
    svc.event_queue = queue.Queue()
    svc.chat_manager = MagicMock()
    svc.chat_manager.get_current_chat.return_value = 99
    svc.pushed_frames = []
    svc.saved_messages = []

    async def fake_push(frame):
        svc.pushed_frames.append(frame)

    svc._push_pipeline_frame = fake_push
    svc._save_assistant_message = lambda text: svc.saved_messages.append(text)
    return svc


def test_handle_empty_response_emits_honest_fallback_for_desktop_and_telegram():
    desktop = _make_stub_openai_service(is_telegram=False, speaker_enabled=True)
    end_sent = asyncio.run(desktop._handle_empty_response())
    assert end_sent is True
    assert desktop.saved_messages == [EMPTY_RESPONSE_FALLBACK]
    assert desktop._telegram_fallback_text == EMPTY_RESPONSE_FALLBACK
    assert any(getattr(f, "text", None) == EMPTY_RESPONSE_FALLBACK for f in desktop.pushed_frames)
    ev_type, ev_payload = desktop.event_queue.get_nowait()
    assert ev_type == "chat_stream_token"
    assert ev_payload["token"] == EMPTY_RESPONSE_FALLBACK

    tg = _make_stub_openai_service(is_telegram=True, speaker_enabled=True)
    end_sent_tg = asyncio.run(tg._handle_empty_response())
    assert end_sent_tg is True
    assert tg.saved_messages == [EMPTY_RESPONSE_FALLBACK]
    assert tg._telegram_fallback_text == EMPTY_RESPONSE_FALLBACK
    assert not any(getattr(f, "text", None) for f in tg.pushed_frames)


def test_retired_workflow_builder_tools_pruned_from_active_load_tools():
    tools = load_tools()
    names = {t.name for t in tools}

    retired = {
        "list_workflows",
        "get_workflow",
        "run_workflow",
        "cancel_workflow_run",
        "get_active_workflow_runs",
        "add_workflow_step",
        "update_workflow_step",
        "generate_workflow",
        "spawn_ticket_workflow",
        "create_step_runner",
        "reset_workflow",
        "clear_workflow_history",
        "continue_workflow",
    }
    assert names.isdisjoint(retired), f"Retired workflow tools still loaded: {names & retired}"

    # Active tools retained
    for keep in ("get_project_status", "scheduled_action", "visual_baseline", "delegated_workflow", "machine_control", "media_control"):
        assert keep in names


def test_zero_empty_schemas_for_parameter_taking_tools_and_pydantic_v2_anyof():
    tools = load_tools()
    formatted = convert_tools_to_openai_format(tools)
    by_name = {t.name: t for t in tools}

    ignored = {"self", "cls", "run_manager", "last_user_message", "is_telegram_request"}
    missing_schemas = []
    for entry in formatted:
        fn = entry["function"]
        name = fn["name"]
        props = (fn.get("parameters") or {}).get("properties") or {}
        tool = by_name[name]
        sig = inspect.signature(tool._run)
        real_params = [
            p_name
            for p_name, p in sig.parameters.items()
            if p_name not in ignored
            and p.kind not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
        ]
        if real_params and not props:
            missing_schemas.append((name, real_params))

    assert missing_schemas == [], f"Tools with _run params still have empty schemas: {missing_schemas}"

    # Verify Pydantic v2 Optional[int] (anyOf) and enum preservation
    class SampleInput(BaseModel):
        count: Optional[int] = Field(default=None, description="Optional item count")
        mode: str = Field(default="fast", description="Run mode")

    class CustomSigTool:
        name = "custom_sig_tool"
        description = "Test fallback signature inference"

        def _run(self, query: str, limit: int = 5, verbose: bool = False, **kwargs) -> str:
            return query

    class CustomPydanticTool:
        name = "custom_pydantic_tool"
        description = "Test Pydantic v2 anyOf handling"
        args_schema = SampleInput

        def _run(self, count: Optional[int] = None, mode: str = "fast") -> str:
            return mode

    schemas = {
        e["function"]["name"]: e["function"]["parameters"]
        for e in convert_tools_to_openai_format([CustomSigTool(), CustomPydanticTool()])
    }
    assert schemas["custom_sig_tool"]["properties"]["query"]["type"] == "string"
    assert schemas["custom_sig_tool"]["properties"]["limit"]["type"] == "integer"
    assert schemas["custom_sig_tool"]["properties"]["verbose"]["type"] == "boolean"
    assert schemas["custom_sig_tool"]["required"] == ["query"]
    assert schemas["custom_pydantic_tool"]["properties"]["count"]["type"] == "integer"


def _make_runnable_openai_service(user_msg: str, stream_outcomes: list[tuple[str, list]]):
    """Build a minimal OpenAICompatibleLLMService harness to test _generate_response end-to-end."""
    svc = _make_stub_openai_service(is_telegram=False, speaker_enabled=True)
    svc._model_name = "deepseek/deepseek-v4.1-flash"
    svc._response_generation = 1
    svc._cancelled = False
    svc._messages = [{"role": "user", "content": user_msg}]
    svc._tools_dict = {}
    svc._active_chat_stream_id = None
    svc._chat_stream_terminal_emitted = False
    svc._interruption_cleanup_key = None

    async def noop_async(*args, **kwargs):
        return None

    svc._propagate_telegram_flags = lambda: None
    svc._refresh_system_prompt_for_generation = noop_async
    svc._check_fast_actions = lambda: None
    svc._resolve_stream_chat_id = lambda: 99
    svc._mark_chat_stream_started = lambda cid: None
    svc._prepare_api_messages = lambda: list(svc._messages)
    svc._tools_list_for_message = lambda msg: [{"type": "function", "function": {"name": "media_control"}}]
    svc._cleanup_telegram_flags = lambda: None
    svc._emit_telegram_response = lambda *a, **kw: None
    svc._emit_chat_stream_finished = lambda text: None
    svc._iter_stream_with_retry = lambda messages, tools_list=None, max_retries=3: (messages, tools_list)

    outcomes = iter(stream_outcomes)
    svc.consume_calls = []

    async def fake_consume(stream, my_generation=0):
        svc.consume_calls.append(stream)
        return next(outcomes)

    svc._consume_stream = fake_consume
    return svc


def test_generate_response_retries_empty_round0_and_never_ends_silently():
    # Both initial call and retry return empty -> emits honest fallback (never silent!)
    svc = _make_runnable_openai_service("What time is it?", [("", []), ("", [])])
    asyncio.run(svc._generate_response())
    assert len(svc.consume_calls) == 2
    assert svc.saved_messages == [EMPTY_RESPONSE_FALLBACK]
    assert any(getattr(f, "text", None) == EMPTY_RESPONSE_FALLBACK for f in svc.pushed_frames)


def test_generate_response_blocks_zero_tool_action_hallucination():
    # Model claims "Playing Spotify now." with 0 tool calls, and STILL hallucinates on retry -> honest fallback!
    svc = _make_runnable_openai_service(
        "Play Spotify",
        [("Playing Spotify now.", []), ("Spotify is now playing.", [])],
    )
    asyncio.run(svc._generate_response())
    assert len(svc.consume_calls) == 2
    # Retry prompt received the system correction message
    retry_messages = svc.consume_calls[1][0]
    assert any("did not call any tool" in str(m.get("content", "")) for m in retry_messages)
    assert svc.saved_messages == [UNVERIFIED_ACTION_FALLBACK]
    assert "Playing Spotify now." not in svc.saved_messages

