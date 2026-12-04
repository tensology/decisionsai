"""Unit tests for :meth:`ToolRetriever.route` (no embedding backends required)."""

from __future__ import annotations

from types import SimpleNamespace

from distr.core.agent.tool_retriever import ToolRetriever


def test_route_returns_all_tools_when_retrieve_returns_none(monkeypatch):
    retriever = ToolRetriever()
    tools = [
        SimpleNamespace(name="alpha"),
        SimpleNamespace(name="beta"),
    ]
    monkeypatch.setattr(retriever, "retrieve", lambda msg, model: None)
    out = retriever.route("hello", tools)
    assert [t.name for t in out] == ["alpha", "beta"]


def test_route_orders_and_filters_by_retrieve_names(monkeypatch):
    retriever = ToolRetriever()
    tools = [
        SimpleNamespace(name="a"),
        SimpleNamespace(name="b"),
        SimpleNamespace(name="c"),
    ]
    monkeypatch.setattr(retriever, "retrieve", lambda msg, model: ["c", "a"])
    out = retriever.route("hello", tools)
    assert [t.name for t in out] == ["c", "a"]


def test_route_skips_unknown_tool_names(monkeypatch):
    retriever = ToolRetriever()
    tools = [SimpleNamespace(name="only")]
    monkeypatch.setattr(retriever, "retrieve", lambda msg, model: ["missing", "only"])
    out = retriever.route("hello", tools)
    assert [t.name for t in out] == ["only"]


def test_local_drive_file_search_is_exposed_in_the_provider_tools(monkeypatch):
    from distr.core.agent.services.llm.core_mixin import LLMSharedMixin
    from distr.core.agent.services.llm.openai_compat import OpenAICompatibleLLMService
    from distr.core.agent.tool_intents import forced_tool_names_for_text
    from distr.core.agent.tools.files.file_operations import FileOperationsTool

    monkeypatch.setattr("distr.core.agent.tool_retriever.get_tool_retriever",
                        lambda: SimpleNamespace(retrieve=lambda *_: []))
    monkeypatch.setattr("distr.core.agent.services.llm.reply_context.reply_connector_names", lambda *_: [])
    monkeypatch.setattr("distr.core.ide_threads.lock.hold_ide_thread_for_message", lambda *_: False)
    tool = FileOperationsTool()
    service = SimpleNamespace(
        _tools=[tool], _tools_dict={tool.name: tool}, _model_name="synthetic",
        _cap_provider_tools=OpenAICompatibleLLMService._cap_provider_tools,
    )
    service._get_filtered_tools = LLMSharedMixin._get_filtered_tools.__get__(service)

    message = "On one of my hard drives I have a music theory book. Can you find it?"
    schemas = OpenAICompatibleLLMService._tools_list_for_message(service, message)
    function = next(schema["function"] for schema in schemas if schema["function"]["name"] == "file_operations")
    assert "filename" in function["parameters"]["properties"]
    assert "file_operations" in forced_tool_names_for_text("Find a book in my Downloads folder")
    assert "file_operations" not in forced_tool_names_for_text("Find the syllabus in Google Drive")
