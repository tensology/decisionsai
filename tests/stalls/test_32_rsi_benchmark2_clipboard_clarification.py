"""RSI Benchmark #2 regression tests: Chat 2565 turns 7510-7515 meltdown fixes.

Verifies all 4 root causes from the 2027-01-01 18:07-18:09 calendar/clipboard loop:
1. "It's in my clipboard." during an active tool workflow (calendar/protocol/loop)
   is deferred from the tool-less fast-action path to the full tool-enabled LLM.
2. Short clarification replies ("I told you it's the 4th of January.") after an
   assistant question stay on the tool-enabled 'instruction' route, never 'conversational'.
3. google_workspace(action="list_calendars") returns calendars instead of Unknown action.
4. system_prompt.txt explicitly guards against re-asking questions embedded in
   CLIPBOARD CONTENT when already answered in conversation history.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_clipboard_location_reply_defers_fast_action_during_active_workflow() -> None:
    from distr.core.agent.anaphora import referent_hint, should_defer_clipboard_read

    history = [
        "Well that protocol I'm going to repeat until 90 days. Start on the 4th.",
        "Loop it.",
    ]
    ref = should_defer_clipboard_read("It's in my clipboard.", history, agent_names=[])
    assert ref, "Expected active-task deferral for 'It's in my clipboard.' during calendar protocol setup"
    hint = referent_hint(ref)
    assert "full toolset" in hint.lower() or "tool" in hint.lower()

    # Standalone "It's in my clipboard." with no active task should NOT be deferred
    assert should_defer_clipboard_read("It's in my clipboard.", ["hello"], agent_names=[]) == ""


def test_clarification_reply_keeps_tools_enabled_in_tool_routing() -> None:
    from distr.core.agent.services.llm.tool_routing import detect_request_type, is_clarification_reply

    prev = [
        {"role": "user", "content": "It's in my clipboard."},
        {"role": "assistant", "content": "One thing before I create the events: what date should Day 1 start (YYYY-MM-DD)?"},
    ]
    assert is_clarification_reply("I told you it's the 4th of January.", prev) is True
    assert detect_request_type("I told you it's the 4th of January.", previous_messages=prev) == "instruction"
    assert detect_request_type("2027-01-04", previous_messages=prev) == "instruction"

    # Pure gratitude/farewell after a non-question assistant turn stays conversational
    prev_done = [{"role": "assistant", "content": "All 28 days are scheduled in your calendar."}]
    assert is_clarification_reply("thanks", prev_done) is False
    assert detect_request_type("thanks", previous_messages=prev_done) == "conversational"


def test_google_workspace_list_calendars_works_without_unknown_action() -> None:
    from distr.core.agent.tools.integrations.google_workspace_tool import GoogleWorkspaceTool

    tool = GoogleWorkspaceTool()
    mock_conn = MagicMock()
    mock_conn.is_connected.return_value = True
    mock_conn.last_error = None
    mock_conn.list_calendars.return_value = [
        {"id": "primary", "summary": "Paul Primary", "primary": True, "accessRole": "owner"},
        {"id": "cal_decisions", "summary": "Decisions", "primary": False, "accessRole": "owner"},
    ]
    object.__setattr__(tool, "_ensure_initialized", lambda: None)
    object.__setattr__(tool, "connector", mock_conn)

    res = tool._run(action="list_calendars", params={})
    assert "Unknown action" not in res
    assert "Paul Primary" in res
    assert "cal_decisions" in res

    res_alias = tool._run(action="get_calendars", params={})
    assert "Unknown action" not in res_alias
    assert "Decisions" in res_alias


def test_system_prompt_guards_against_clipboard_reask_and_clock_confusion() -> None:
    prompt_text = (
        REPO_ROOT / "distr" / "core" / "agent" / "services" / "llm" / "system_prompt.txt"
    ).read_text(encoding="utf-8")
    lower = prompt_text.lower()
    assert "clipboard content" in lower
    assert "already answered" in lower
    assert "system clock" in lower
