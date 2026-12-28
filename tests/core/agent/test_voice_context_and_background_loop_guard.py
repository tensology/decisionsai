"""Regression tests for voice context budget starvation, execute_code loop guard, and step labels."""

from __future__ import annotations

import asyncio
import json

from distr.core.agent.loop_guard import ReadLoopGuard, is_read_call
from distr.core.agent.services.llm.background_chain import BackgroundChainRunner
from distr.core.agent.services.llm.openai_compat import OpenAICompatibleLLMService
from distr.core.agent.tool_audit import _chat_title, _effective_instruction_hint


def test_voice_turn_preserves_recent_history_when_system_prompt_is_large(monkeypatch):
    monkeypatch.setattr(
        "distr.core.agent.services.llm.kv_prompt_compiler.is_kv_static_system_enabled",
        lambda: False,
    )
    monkeypatch.setattr(
        "distr.core.services.context_window.context_window_for_model",
        lambda provider, model: 128000,
    )

    svc = OpenAICompatibleLLMService.__new__(OpenAICompatibleLLMService)
    svc._speaker_enabled = True
    svc._is_telegram_request = False
    svc._model_name = "deepseek/deepseek-v4.1-flash-1214"
    svc._pending_domain_tool_hints = ""
    svc._get_provider_name = lambda: "openrouter"
    svc._validate_messages = lambda msgs: msgs

    # ~36k chars (~12k estimated tokens) previously starved out ALL prior turns under the 12k cap.
    large_system = "S" * 36000
    svc._messages = [
        {"role": "system", "content": large_system},
        {"role": "user", "content": "Write the 100x ambitious plan with four axes."},
        {"role": "assistant", "content": "Prompt is on your clipboard with all four axes."},
        {"role": "user", "content": "Did you mention the four axes in that prompt?"},
    ]

    prepared = svc._prepare_api_messages()
    roles_and_contents = [(m["role"], m.get("content", "")) for m in prepared]
    assert any("100x ambitious plan" in c for _, c in roles_and_contents)
    assert any("Prompt is on your clipboard" in c for _, c in roles_and_contents)
    assert roles_and_contents[-1] == ("user", "Did you mention the four axes in that prompt?")


def test_is_read_call_detects_readonly_execute_code_and_ignores_writes():
    assert is_read_call(
        "execute_code",
        {
            "description": "Grep docs for self-improving planning engine",
            "code": "import subprocess; subprocess.run(['grep', '-rl', 'axes', 'docs/'])",
        },
    ) is True
    assert is_read_call(
        "execute_code",
        {
            "description": "Spotlight search for write-up files",
            "code": "import subprocess; subprocess.run(['mdfind', '100x'])",
        },
    ) is True
    assert is_read_call(
        "execute_code",
        {
            "description": "Write updated plan to disk",
            "code": "open('plan.md', 'w').write('hello')",
        },
    ) is False
    assert is_read_call(
        "execute_code",
        {
            "description": "Copy prompt to clipboard",
            "code": "import subprocess; subprocess.run(['pbcopy'], input=b'hi')",
        },
    ) is False


def test_execute_code_title_uses_description_from_metadata():
    meta = {"arguments": {"description": "Spotlight search for write-up files", "code": "..."}}
    hint = _effective_instruction_hint("execute_code", None, meta)
    assert hint == "Spotlight search for write-up files"
    assert _chat_title("execute_code", "Output: ok", hint) == "Spotlight search for write-up files"

    # Falls back cleanly when no description is provided.
    assert _chat_title("execute_code", "Output: ok", _effective_instruction_hint("execute_code", None, {})) == "Ran helper code"


def test_background_chain_enforces_read_loop_guard_and_stops_thrashing():
    class _DummyWatch:
        def __init__(self):
            from types import SimpleNamespace
            self.limits = SimpleNamespace(tool_rounds=40)
            self.rounds = 0

        async def wait(self, coro, **kwargs):
            return await coro

    class _DummyService:
        _tools_dict = {}
        _is_telegram_request = False

    messages = [{"role": "user", "content": "Where is the four axes write-up?"}]
    guard = ReadLoopGuard(nudge_at=2, stop_at=3, repeat_stop_at=3)
    runner = BackgroundChainRunner(
        service=_DummyService(),
        messages_snapshot=messages,
        tools_list=[{"type": "function", "function": {"name": "execute_code"}}],
        chat_id=None,
        max_tool_rounds=40,
        progress_watch=_DummyWatch(),
        read_guard=guard,
    )

    call_count = {"n": 0}
    announced = []

    async def fake_follow_up():
        call_count["n"] += 1
        if runner.tools_list is None:
            return "I stopped searching because I was going in circles.", []
        idx = call_count["n"]
        return "", [
            {
                "id": f"tc-{idx}",
                "type": "function",
                "function": {
                    "name": "execute_code",
                    "arguments": json.dumps({
                        "description": f"Search docs attempt {idx}",
                        "code": "import subprocess; subprocess.run(['grep', '-rl', 'axes', '.'])",
                    }),
                },
            }
        ]

    async def fake_execute(tool_calls, full_content):
        for tc in tool_calls:
            runner.messages.append({
                "tool_call_id": tc["id"],
                "role": "tool",
                "name": "execute_code",
                "content": "Output: nothing found",
            })
        return ["Output: nothing found"]

    async def fake_announce(text):
        announced.append(text)

    runner._process_follow_up = fake_follow_up
    runner._execute_tools = fake_execute
    runner._announce_result = fake_announce

    asyncio.run(runner._run("", []))

    assert runner.tools_list is None
    assert guard.tripped is True
    assert call_count["n"] == 4  # 3 read rounds + 1 final answer with tools withheld
    assert any("[LOOP GUARD]" in str(m.get("content") or "") for m in runner.messages)
    assert announced == ["I stopped searching because I was going in circles."]
