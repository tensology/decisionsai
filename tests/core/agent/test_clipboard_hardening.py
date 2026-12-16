"""Regression tests for clipboard write hardening and premature update_steps stalls."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from distr.core.agent.services.llm.action_claim_guard import detect_unverified_action_claim
from distr.core.agent.services.llm.openai_compat import OpenAICompatibleLLMService
from distr.core.agent.services.llm.oracle_context import RAG_HEADER, USER_REQUEST_MARKER
from distr.core.agent.services.llm.tool_execution_policy import _latest_user_instruction
from distr.core.agent.services.llm.tool_routing import should_inject_clipboard
from distr.core.agent.tools.chat.update_steps import UpdateStepsTool
from distr.core.agent.tools.clipboard.clipboard_actions import ClipboardActionTool


@pytest.mark.parametrize(
    "prompt",
    [
        "Can you put that into a prompt in my clipboard?",
        "No, but put it into my clipboard.",
        "Write a ticket for Anti-Gravity and put it in my clipboard.",
        "Set clipboard to hello world",
    ],
)
def test_should_inject_clipboard_skips_pure_write_requests(prompt: str) -> None:
    assert should_inject_clipboard(prompt) is False


@pytest.mark.parametrize(
    "prompt",
    [
        "and just from my clipboard and just give me an update on what's going on.",
        "In just my clipboard, let's talk about what's happening with ChatGPT.",
        "What's in my clipboard right now?",
        "Read the clipboard and explain this",
    ],
)
def test_should_inject_clipboard_keeps_read_and_discuss_requests(prompt: str) -> None:
    assert should_inject_clipboard(prompt) is True


def test_latest_user_instruction_strips_clipboard_rag_remote_and_plan_wrappers() -> None:
    wrapped = (
        f"{RAG_HEADER}\n[proj/topic] why did timing fail?\n"
        f"{USER_REQUEST_MARKER}"
        "[Conversation reference]\nsurface=telegram\n[/Conversation reference]\n"
        "Put that into a prompt in my clipboard\n\n"
        "[Clipboard content:\nWhy does audio drift across frames?]\n\n"
        "[PLAN FIRST] This request has several steps."
    )
    assert _latest_user_instruction(wrapped) == "Put that into a prompt in my clipboard"


def test_action_claim_guard_catches_zero_tool_clipboard_write_claim() -> None:
    reason = detect_unverified_action_claim(
        "Can you put that into a prompt in my clipboard?",
        "Done. The prompt is in your clipboard now.",
        available_tools=[SimpleNamespace(name="clipboard_action")],
    )
    assert reason == "unverified_action_claim"


def test_needs_unfinished_steps_continuation_detects_bookkeeping_only_stall() -> None:
    service = OpenAICompatibleLLMService.__new__(OpenAICompatibleLLMService)
    service._messages = [
        {"role": "user", "content": "Write a ticket and put it in my clipboard"},
        {
            "role": "tool",
            "name": "update_steps",
            "content": json.dumps(
                {
                    "ok": True,
                    "steps": [
                        {"id": "step-1", "title": "Shape ticket", "status": "in_progress"},
                        {"id": "step-2", "title": "Copy to clipboard", "status": "pending"},
                    ],
                }
            ),
        },
    ]
    assert OpenAICompatibleLLMService._needs_unfinished_steps_continuation(service) is True

    # Completed checklist should not trigger continuation
    service._messages[-1]["content"] = json.dumps(
        {
            "ok": True,
            "steps": [
                {"id": "step-1", "title": "Shape ticket", "status": "done"},
                {"id": "step-2", "title": "Copy to clipboard", "status": "done"},
            ],
        }
    )
    assert OpenAICompatibleLLMService._needs_unfinished_steps_continuation(service) is False


def test_needs_unfinished_steps_continuation_allows_async_delegation() -> None:
    service = OpenAICompatibleLLMService.__new__(OpenAICompatibleLLMService)
    service._messages = [
        {"role": "user", "content": "Fan out audits"},
        {
            "role": "tool",
            "name": "update_steps",
            "content": json.dumps(
                {
                    "ok": True,
                    "steps": [{"id": "step-1", "title": "Audit screens", "status": "in_progress"}],
                }
            ),
        },
        {"role": "tool", "name": "dispatch_workstreams", "content": '{"ok": true}'},
    ]
    assert OpenAICompatibleLLMService._needs_unfinished_steps_continuation(service) is False


@pytest.mark.asyncio
async def test_generate_response_forces_continuation_when_model_stalls_after_update_steps(
    monkeypatch,
) -> None:
    """Turn 4550 regression: update_steps + 'Give me a second' must not end turn without writing clipboard."""
    service = OpenAICompatibleLLMService.__new__(OpenAICompatibleLLMService)
    service.SERVICE_NAME = "TestOpenAI"
    service._speaker_enabled = False
    service._is_telegram_request = False
    service._cancelled = False
    service._response_generation = 0
    service.event_queue = None
    service.chat_manager = None
    service._messages = [
        {
            "role": "user",
            "content": "Write up a ticket for Anti-Gravity and put it into my clipboard.",
        }
    ]
    service._tools_dict = {
        "update_steps": UpdateStepsTool(),
        "clipboard_action": ClipboardActionTool(),
    }

    service._propagate_telegram_flags = lambda: None
    service._refresh_system_prompt_for_generation = AsyncMock()
    service._check_fast_actions = lambda: None
    service.push_frame = AsyncMock()
    service._resolve_stream_chat_id = lambda: None
    service._prepare_api_messages = lambda: list(service._messages)
    service._tools_list_for_message = lambda _msg: [
        {"type": "function", "function": {"name": "update_steps"}},
        {"type": "function", "function": {"name": "clipboard_action"}},
    ]
    service._iter_stream_with_retry = lambda *a, **kw: None
    service._sanitize_tool_calls = lambda tcs: tcs
    service._rewrite_tool_for_intent = lambda name, args, _msg: (name, args)
    service._tool_intent_block_reason = lambda *a, **kw: None
    service._normalize_tool_kwargs = lambda _tool, args: dict(args)
    service._auto_send_file_to_telegram = AsyncMock(return_value=False)
    service._should_dispatch_to_background = lambda _tcs: False
    service._speak_clear_read_request = AsyncMock(return_value=False)
    service._save_assistant_message = lambda text: service._messages.append(
        {"role": "assistant", "content": text}
    )

    update_steps_tc = {
        "id": "call-steps",
        "type": "function",
        "function": {
            "name": "update_steps",
            "arguments": json.dumps(
                {
                    "steps": [
                        {"title": "Shape ticket", "status": "in_progress"},
                        {"title": "Write clipboard", "status": "pending"},
                    ]
                }
            ),
        },
    }
    clipboard_tc = {
        "id": "call-clip",
        "type": "function",
        "function": {
            "name": "clipboard_action",
            "arguments": json.dumps(
                {
                    "action": "set",
                    "content": "Ticket: Add Cut Room self-check timing loop.",
                }
            ),
        },
    }
    service._consume_stream = AsyncMock(return_value=("", [update_steps_tc]))

    follow_up_replies = [
        ("Give me a second and I'll shape it cleanly.", []),
        ("", [clipboard_tc]),
        ("Ticket is in your clipboard.", []),
    ]

    async def fake_follow_up(tools_list=None, *, suppress_chat_stream: bool = False):
        return follow_up_replies.pop(0)

    service._process_follow_up = fake_follow_up

    class _FakeWatch:
        async def wait(self, coro, **_kw):
            return await coro

        async def record_stop(self, *_a, **_kw):
            return None

    monkeypatch.setattr(
        "distr.core.workflow.run_limits.run_limits_for_chat",
        lambda _cid: SimpleNamespace(tool_rounds=10),
    )
    monkeypatch.setattr(
        "distr.core.project_cli_backends.progress_watch.ProgressWatch.for_chat",
        lambda _limits, _cid: _FakeWatch(),
    )
    monkeypatch.setattr("distr.core.agent.tool_audit.record_tool_start", lambda *a, **kw: None)
    monkeypatch.setattr("distr.core.agent.tool_audit.record_tool_execution", lambda *a, **kw: None)

    with patch(
        "distr.core.agent.tools.clipboard.clipboard_actions.set_clipboard_content",
        return_value=True,
    ) as set_clipboard:
        await OpenAICompatibleLLMService._generate_response(service)

    set_clipboard.assert_called_once_with("Ticket: Add Cut Room self-check timing loop.")
    assert follow_up_replies == []
    assert service._messages[-1] == {
        "role": "assistant",
        "content": "Ticket is in your clipboard.",
    }
