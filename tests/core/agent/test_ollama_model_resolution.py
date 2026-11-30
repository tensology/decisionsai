"""Regression coverage for Ollama provider/model mismatch handling."""

import asyncio
from queue import Queue
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from distr.core.agent.tool_retriever import ToolRetriever
from distr.core.agent.services.llm.providers.ollama import OllamaLLMService


class _ChatManager:
    current_model = "gpt-5.5"

    def get_current_chat(self):
        return None


def test_ollama_resolver_preserves_cloud_model_for_mismatch_hot_swap(monkeypatch):
    """Cloud model IDs must not be replaced before provider mismatch detection runs."""
    service = OllamaLLMService.__new__(OllamaLLMService)
    service._model_name = "deepseek-v4-pro:cloud"
    service.chat_manager = _ChatManager()

    def fail_if_ollama_validation_runs():
        raise AssertionError("Ollama model validation should not run for OpenAI model IDs")

    monkeypatch.setitem(__import__("sys").modules, "ollama", fail_if_ollama_validation_runs)

    assert service._resolve_current_model() == "gpt-5.5"


@pytest.mark.parametrize("tier", ["small", "large"])
@pytest.mark.parametrize("interrupted", [False, True])
def test_ollama_stream_lifecycle_crosses_the_agent_event_queue(monkeypatch, tier, interrupted):
    service = OllamaLLMService.__new__(OllamaLLMService)
    service.event_queue = Queue()
    service.chat_manager = SimpleNamespace(get_current_chat=lambda: 42, add_assistant_message=Mock())
    service._messages = [{"role": "user", "content": "Hello"}]
    service._prepare_messages_and_prompt = lambda: (42, False, "Hello")
    service._speaker_enabled = False
    service.push_frame = AsyncMock()
    for name in ("_strip_tool_hint", "_check_fast_actions",
                 "_check_provider_mismatch",
                 "_build_tool_hint_block", "_normalize_messages_arguments_inplace",
                 "_emit_telegram_response", "_cleanup_telegram_flags"):
        setattr(service, name, Mock(return_value=None))
    service._convert_tools_to_ollama_format = lambda _: []
    service._get_filtered_tools = lambda _: []
    service._resolve_current_model = lambda: "test-model"
    service._process_stream = AsyncMock(return_value=("Hello back", [], False))
    monkeypatch.setattr(ToolRetriever, "classify_model_tier", lambda _: tier)
    monkeypatch.setattr("distr.core.chat_turns.latest_active_turn_id", lambda _: None)

    async def chat(**kwargs):
        assert service.event_queue.get_nowait() == ("chat_stream_started", {"chat_id": 42})
        if interrupted:
            raise asyncio.CancelledError
        return object()

    service._ollama_client = SimpleNamespace(chat=chat)
    asyncio.run(service._generate_response())

    terminal = []
    while not service.event_queue.empty():
        name, data = service.event_queue.get_nowait()
        if name == "chat_stream_finished":
            terminal.append(data)
    assert terminal == [{
        "chat_id": 42,
        "response_text": "" if interrupted else "Hello back",
        **({"status": "cancelled"} if interrupted else {}),
    }]
