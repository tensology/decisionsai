"""Live questions must expose a lookup tool and must not refuse before using it."""

from types import SimpleNamespace

from distr.core.agent.services.llm.action_claim_guard import (
    detect_premature_live_lookup_refusal,
    lookup_tool_available,
)
from distr.core.agent.services.llm.kv_prompt_compiler import (
    include_live_lookup_provider_tools,
    is_kv_frozen_tools_enabled,
)
from distr.core.agent.services.llm.openai_compat import (
    OpenAICompatibleLLMService,
    _provider_tool_names,
)
from distr.core.agent.tool_intents import forced_tool_names_for_text, is_live_lookup_request


OBSERVED_TELEGRAM_QUERY = (
    "Is the builder's warehouse in Tekai available? I mean is it open?"
)


def test_live_questions_force_web_search() -> None:
    live_questions = (
        OBSERVED_TELEGRAM_QUERY,
        "Is the Builders Warehouse in Tokai open?",
        "opening hours for Builders Warehouse Tokai",
        "what's the weather in Cape Town",
        "current price of petrol",
        "what's in the news today",
        "any events this weekend in Cape Town",
        "is Pick n Pay open today",
    )
    for question in live_questions:
        assert is_live_lookup_request(question), question
        assert "web_search" in forced_tool_names_for_text(question), question


def test_desktop_state_and_hypotheticals_do_not_force_live_lookup() -> None:
    assert not is_live_lookup_request("is the file open?")
    assert "web_search" not in forced_tool_names_for_text("is the file open?")
    assert not is_live_lookup_request("Are you available?")
    assert forced_tool_names_for_text(
        "If I ask you to look up weather or send an email, do you check first?"
    ) == []


def _frozen_service(*, include_web_search: bool = True):
    tools = [
        SimpleNamespace(name="call_domain_tool", description="Dispatch a domain tool."),
        SimpleNamespace(name="request_tool", description="Request a tool."),
        SimpleNamespace(name="smart_open", description="Open apps and URLs."),
        SimpleNamespace(name="system_info", description="Read system information."),
    ]
    if include_web_search:
        tools.append(SimpleNamespace(name="web_search", description="Search the web."))
    tools_dict = {tool.name: tool for tool in tools}
    service = OpenAICompatibleLLMService.__new__(OpenAICompatibleLLMService)
    service._tools = list(tools)
    service._tools_dict = tools_dict
    service._model_name = "deepseek/deepseek-v4.1-flash-1214"
    service._is_telegram_request = True
    service._get_filtered_tools = lambda _message: [
        tools_dict[name]
        for name in ("smart_open", "system_info", "request_tool", "call_domain_tool")
        if name in tools_dict
    ]
    service._cap_provider_tools = lambda tools, _message: list(tools)
    return service


def test_openrouter_frozen_turn_includes_web_search_for_live_telegram_question(monkeypatch) -> None:
    service = _frozen_service()
    monkeypatch.setattr(
        "distr.core.agent.services.llm.openai_compat.convert_tools_to_openai_format",
        lambda tools: [{"type": "function", "function": {"name": tool.name}} for tool in tools],
    )

    assert is_kv_frozen_tools_enabled(service) is True
    live_tools = service._tools_list_for_message(OBSERVED_TELEGRAM_QUERY)
    live_names = _provider_tool_names(live_tools)
    assert "web_search" in live_names
    assert "call_domain_tool" in live_names

    ordinary_tools = service._tools_list_for_message("Tell me a short joke.")
    ordinary_names = _provider_tool_names(ordinary_tools)
    assert "web_search" not in ordinary_names
    assert ordinary_names == ["call_domain_tool", "request_tool", "smart_open", "system_info"]


def test_live_lookup_is_not_invented_when_web_search_is_unconfigured(monkeypatch) -> None:
    service = _frozen_service(include_web_search=False)
    monkeypatch.setattr(
        "distr.core.agent.services.llm.openai_compat.convert_tools_to_openai_format",
        lambda tools: [{"type": "function", "function": {"name": tool.name}} for tool in tools],
    )
    names = _provider_tool_names(service._tools_list_for_message(OBSERVED_TELEGRAM_QUERY))
    assert "web_search" not in names


def test_include_live_lookup_provider_tools_is_idempotent() -> None:
    web_search = SimpleNamespace(name="web_search")
    core = [SimpleNamespace(name="call_domain_tool")]
    promoted = include_live_lookup_provider_tools(
        core, {"web_search": web_search}, OBSERVED_TELEGRAM_QUERY
    )
    again = include_live_lookup_provider_tools(
        promoted, {"web_search": web_search}, OBSERVED_TELEGRAM_QUERY
    )
    assert [tool.name for tool in again] == ["call_domain_tool", "web_search"]


def test_refuse_before_lookup_is_intercepted() -> None:
    reply = (
        "I can't check live hours from here, so take this with the appropriate grain of salt - "
        "but today's New Year's Day, so many stores may be closed or on holiday hours."
    )
    offered = [{"type": "function", "function": {"name": "web_search"}}]
    assert detect_premature_live_lookup_refusal(
        OBSERVED_TELEGRAM_QUERY, reply, available_tools=offered
    ) == "premature_live_lookup_refusal"


def test_guessing_live_hours_without_lookup_is_intercepted() -> None:
    offered = [SimpleNamespace(name="web_search")]
    assert detect_premature_live_lookup_refusal(
        "Is Builders Warehouse in Tokai open?",
        "They are usually open until five on weekdays.",
        available_tools=offered,
    ) == "premature_live_lookup_refusal"


def test_refusal_is_allowed_when_no_lookup_tool_is_configured() -> None:
    offered = [{"type": "function", "function": {"name": "call_domain_tool"}}]
    assert lookup_tool_available(offered) is False
    assert detect_premature_live_lookup_refusal(
        OBSERVED_TELEGRAM_QUERY,
        "No lookup tool is configured, so I can't check live hours.",
        available_tools=offered,
    ) == ""


def test_clarifying_question_is_not_treated_as_a_live_refusal() -> None:
    offered = [{"name": "web_search"}]
    assert detect_premature_live_lookup_refusal(
        OBSERVED_TELEGRAM_QUERY,
        "Did you mean the Builders Warehouse in Tokai?",
        available_tools=offered,
    ) == ""
