"""Worked-example tests for the 1 Jan chat 2565 calendar/clipboard protocol loop.

Commits b049dd1f, c599d805, and 6d2e4ee2 already covered fast-action deferral,
list_calendars, events_file batching, and premature-promise detection. These
tests cover the remaining fragility: main-chat clipboard intake, long clipboard
payloads, remembered start dates, calendar aliases, and partial batch receipts.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from distr.core.agent.clipboard_intake import (
    CLIPBOARD_INLINE_LIMIT,
    inject_clipboard_into_turn,
)
from distr.core.agent.services.llm.tool_routing import is_premature_promise_reply
from distr.core.agent.tool_outcome import classify_tool_result_status
from distr.core.agent.tools.integrations.google_workspace_tool import (
    GoogleWorkspaceTool,
    normalize_google_workspace_action_name,
)
from distr.core.agent.user_parameter_memory import (
    extract_user_parameters,
    inject_remembered_parameters,
    merge_user_parameters,
)

PROTOCOL_HEADER = "90-day protocol. Start on the 4th of January.\n"
NINETY_DAY_PROTOCOL = PROTOCOL_HEADER + "\n".join(
    f"Day {day}: mobility {day % 7} / strength {day % 5} / notes {'x' * 40}"
    for day in range(1, 91)
)


def test_main_chat_clipboard_intake_keeps_full_protocol_when_under_inline_limit(tmp_path: Path) -> None:
    injected = inject_clipboard_into_turn(
        "It's in my clipboard.",
        "It's in my clipboard.",
        clipboard_text=NINETY_DAY_PROTOCOL,
        persist_dir=str(tmp_path),
    )
    assert "[Clipboard content:" in injected
    assert "Day 90:" in injected
    assert "Day 1:" in injected


def test_long_clipboard_protocol_is_persisted_instead_of_silently_truncated(tmp_path: Path) -> None:
    huge = NINETY_DAY_PROTOCOL + ("\nextra protocol line " + ("y" * 80)) * 200
    assert len(huge) > CLIPBOARD_INLINE_LIMIT
    injected = inject_clipboard_into_turn(
        "Create the calendar events from my clipboard",
        "Create the calendar events from my clipboard",
        clipboard_text=huge,
        persist_dir=str(tmp_path),
    )
    assert "[Clipboard file:" in injected
    files = list(tmp_path.glob("clipboard-*.txt"))
    assert len(files) == 1
    assert files[0].read_text(encoding="utf-8") == huge
    assert "full" in injected.lower()
    # The old voice path silently kept only 4000 characters.
    assert huge[5000:5100] in files[0].read_text(encoding="utf-8")


def test_clipboard_write_request_does_not_inject_clipboard() -> None:
    injected = inject_clipboard_into_turn(
        "Put that into my clipboard",
        "Put that into my clipboard",
        clipboard_text=NINETY_DAY_PROTOCOL,
    )
    assert "[Clipboard content:" not in injected


def test_start_date_already_given_is_remembered_across_turns() -> None:
    today = date(2027, 1, 1)
    first = extract_user_parameters("Well that protocol I'm going to repeat until 90 days. Start on the 4th of January.", today=today)
    assert first["start_date"] == "2027-01-04"
    owner = SimpleNamespace(_messages=[], _remembered_user_parameters={})
    pinned = inject_remembered_parameters(
        owner,
        "I told you it's the 4th of January.",
        "I told you it's the 4th of January.",
        today=today,
    )
    assert "start_date=2027-01-04" in pinned
    follow = inject_remembered_parameters(
        owner,
        "Loop it.",
        "Loop it.",
        today=today,
    )
    assert "start_date=2027-01-04" in follow
    assert "Do not re-ask" in follow


def test_iso_and_bare_start_day_merge() -> None:
    merged = merge_user_parameters({"start_day": "4"}, {"start_date": "2027-01-04"})
    assert merged == {"start_date": "2027-01-04"}


def test_calendar_action_aliases_include_list_calendar_variants() -> None:
    for alias in (
        "list_calendars",
        "get_calendars",
        "calendars",
        "list_calendar",
        "calendar_list",
        "get_calendar_list",
        "List_Calendars",
        "LIST_CALENDARS",
    ):
        assert normalize_google_workspace_action_name(alias) == "list_calendars"


def test_unknown_action_help_lists_list_calendars() -> None:
    tool = GoogleWorkspaceTool()
    mock_conn = MagicMock()
    mock_conn.is_connected.return_value = True
    mock_conn.last_error = None
    object.__setattr__(tool, "_ensure_initialized", lambda: None)
    object.__setattr__(tool, "connector", mock_conn)
    result = tool._run(action="not_a_real_action", params={})
    assert "Unknown action" in result
    assert "list_calendars" in result


def test_batch_create_one_of_n_reports_partial_requested_vs_created(tmp_path: Path) -> None:
    events = [
        {
            "summary": f"Protocol Event {i}",
            "start_time": "2027-01-04T07:00:00",
            "end_time": "2027-01-04T07:15:00",
        }
        for i in range(12)
    ]
    ev_file = tmp_path / "protocol.json"
    ev_file.write_text(json.dumps(events), encoding="utf-8")

    tool = GoogleWorkspaceTool()
    mock_conn = MagicMock()
    mock_conn.is_connected.return_value = True
    mock_conn.last_error = None

    def _fake_batch(events_chunk: list[dict]) -> list[dict]:
        first = events_chunk[0]
        return [
            {
                "index": first.get("_batch_index", 0),
                "event_id": "ev_0",
                "summary": first["summary"],
            }
        ]

    mock_conn.create_calendar_events_batch.side_effect = _fake_batch
    object.__setattr__(tool, "_ensure_initialized", lambda: None)
    object.__setattr__(tool, "connector", mock_conn)

    result = tool._run(action="create_calendar_events_batch", params={"events_file": str(ev_file)})
    assert "PARTIAL: created 1 of 12 requested event(s)." in result
    assert "created 1 event(s)" in result
    assert "input rows 12" in result
    assert classify_tool_result_status(result) == "partial"


def test_premature_promise_phrase_from_turn_7517_still_detected() -> None:
    assert is_premature_promise_reply("Batch creation works. Let me push all 13 week batches.") is True
    assert is_premature_promise_reply("Done! Created all 942 events across 13 weeks starting Jan 4.") is False
