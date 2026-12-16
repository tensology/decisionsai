"""Regression tests for read/list ticket routing vs stray ticket creation (turns 4719-4724)."""
from __future__ import annotations

from types import SimpleNamespace

from distr.core.agent.services.llm.mixins.tool_wiring import ToolWiringMixin
from distr.core.agent.services.llm.tool_execution_policy import tool_execution_block_reason
from distr.core.agent.ticket_intent import (
    has_explicit_ticket_creation_intent,
    is_readonly_ticket_payload,
)
from distr.core.agent.tool_intents import forced_tool_names_for_text, is_workflow_follow_up
from distr.core.agent.tool_relevance import intent_tool_names
from distr.core.agent.tools.integrations.kanban_ticket import KanbanTicketTool
from distr.core.agent.tools.request_tool import RequestToolTool
from distr.core.agent.tools.system.project_tools import (
    CreateProjectTicketTool,
    CreateTicketAndOpenProjectTool,
)


def _owner(*history: tuple[str, str]):
    return SimpleNamespace(
        chat_manager=None,
        _messages=[{"role": role, "content": content} for role, content in history],
    )


def test_list_ticket_requests_force_create_ticket_and_pin_intent() -> None:
    assert "create_ticket" in forced_tool_names_for_text(
        "List all the tickets though. Their descriptions only as a changelog"
    )
    assert "create_ticket" in forced_tool_names_for_text("list player1sport jira tickets")
    assert "create_ticket" in intent_tool_names(
        "I thought you were talking about the 74 or whatever player 1 tickets"
    )
    assert is_workflow_follow_up("Ya so do that")


def test_request_tool_exposes_create_ticket_for_jira_and_list_queries() -> None:
    class _Session(ToolWiringMixin):
        def __init__(self) -> None:
            self._model_name = "gpt-5.4-mini"
            self._messages = [
                {"role": "user", "content": "I thought you were talking about the 74 or whatever player 1 tickets"},
                {"role": "assistant", "content": "I haven't read any of them to you."},
                {"role": "user", "content": "Ya so do that"},
            ]
            rtt = RequestToolTool()
            kt = KanbanTicketTool()
            self._tools = [rtt, kt]
            self._tools_dict = {rtt.name: rtt, kt.name: kt}
            self._sticky_tool_names = set()
            self._wire_request_tool_callback()

    session = _Session()
    callback = session._tools_dict["request_tool"]._on_tool_requested
    for query in ("list jira tickets", "jira tickets", "list boards", "read tickets"):
        ok, msg, _ = callback(query)
        assert ok is True
        assert "create_ticket" in msg
        assert "create_ticket" in session._sticky_tool_names


def test_policy_blocks_stray_ticket_creation_on_list_turns_and_ya_followup() -> None:
    owner = _owner(
        ("user", "List all the tickets though. Their descriptions only as a changelog"),
        ("assistant", "That's the Merrypak board."),
        ("user", "I thought you were talking about the 74 or whatever player 1 tickets"),
        ("assistant", "No, that was Merrypak. I haven't read any of them to you."),
        ("user", "Ya so do that"),
    )
    stray_args = {
        "title": "List player1sport jira ticket descriptions",
        "instruction": "List the fetched Player1Sport Jira tickets with their descriptions, as a changelog. Read-only listing.",
    }

    for tool_name in ("create_project_ticket", "create_cursor_ticket", "create_ticket_and_open_project"):
        assert tool_execution_block_reason(owner, tool_name, stray_args, "Ya so do that").startswith("Blocked")
        assert tool_execution_block_reason(owner, tool_name, {}, "Ya so do that").startswith("Blocked")

    assert tool_execution_block_reason(
        owner,
        "create_ticket",
        {"action": "create_ticket", "title": "List player1sport jira tickets"},
        "Ya so do that",
    ).startswith("Blocked")

    # Even without the telling title, "Ya so do that" after a read/list turn must NOT create a ticket.
    assert tool_execution_block_reason(
        owner,
        "create_project_ticket",
        {"instruction": "Player1Sport Jira backlog"},
        "Ya so do that",
    ).startswith("Blocked")

    # Read-only listing actions remain allowed.
    assert tool_execution_block_reason(
        owner,
        "create_ticket",
        {"action": "list_jira_tickets", "board_name": "Player1Sport"},
        "Ya so do that",
    ) == ""


def test_policy_allows_explicit_ticket_creation_and_direct_confirmations() -> None:
    create_owner = _owner(("user", "Create a ticket for fixing login"))
    assert tool_execution_block_reason(
        create_owner,
        "create_ticket",
        {"action": "create_ticket", "title": "Fix login bug", "board_name": "Decisions"},
        "Create a ticket for fixing login",
    ) == ""

    confirm_owner = _owner(
        ("user", "There is an unhanded exception on checkout."),
        ("assistant", "Shall I create a ticket for this on Merrypak?"),
        ("user", "Yes"),
    )
    assert tool_execution_block_reason(
        confirm_owner,
        "create_ticket",
        {"action": "create_ticket", "title": "Fix checkout exception", "board_name": "Merrypak"},
        "Yes",
    ) == ""

    assert has_explicit_ticket_creation_intent("Please run create project ticket now.")
    assert has_explicit_ticket_creation_intent("Tell cursor to fix the header styling")
    assert not has_explicit_ticket_creation_intent("List open tickets on Jira")
    assert not has_explicit_ticket_creation_intent("What new tickets came in?")
    assert is_readonly_ticket_payload(
        title="List player1sport jira ticket descriptions",
        instruction="List fetched tickets",
    )


def test_ticket_tools_block_readonly_payloads_and_autoroute_list_actions(monkeypatch) -> None:
    tool = CreateProjectTicketTool()
    res = tool._run(
        title="List player1sport jira ticket descriptions",
        instruction="List the fetched Player1Sport Jira tickets with their descriptions. Read-only listing.",
    )
    assert res.startswith("Blocked:")

    combo = CreateTicketAndOpenProjectTool()
    res2 = combo._run(
        title="Show all Jira tickets",
        instruction="Show all Jira tickets for Player1Sport",
    )
    assert res2.startswith("Blocked:")

    kt = KanbanTicketTool()
    res3 = kt._run(action="create_ticket", title="List player1sport jira tickets", text="List player1sport jira tickets")
    assert res3.startswith("Blocked:")

    routed: list[str] = []
    monkeypatch.setattr(
        kt,
        "_action_list_tickets",
        lambda board_id=None, board_name=None, lane_name=None: routed.append("list_tickets") or "Listed",
    )
    out = kt._run(action="create_ticket", text="List all the tickets")
    assert out == "Listed"
    assert routed == ["list_tickets"]
