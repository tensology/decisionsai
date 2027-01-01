"""RSI Benchmark #3 regression tests: Batch calendar events_file + premature-promise guard.

Verifies both fixes for chat 2565 turn 7517 ("only did one event but said it's going to do all 13"):
1. google_workspace(action="create_calendar_events_batch", events_file=...) loads a
   JSON array (or list of weekly batch arrays) from disk, chunks >500 events automatically
   (e.g. 942 events in 1 tool call), and returns a compact summary without bloating context.
2. is_premature_promise_reply detects mid-task promise stops like
   "Batch creation works. Let me push all 13 week batches." while NOT triggering on
   completed summaries or clarifying questions.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock


def test_create_calendar_events_batch_supports_events_file_over_500_and_nested_batches(tmp_path: Path) -> None:
    from distr.core.agent.tools.integrations.google_workspace_tool import GoogleWorkspaceTool

    # Build 620 events nested as 2 weekly batches (proving >500 auto-chunking + list-of-lists)
    batch_1 = [
        {
            "summary": f"Protocol Event {i}",
            "start_time": "2027-01-04T07:00:00",
            "end_time": "2027-01-04T07:15:00",
        }
        for i in range(310)
    ]
    batch_2 = [
        {
            "summary": f"Protocol Event {310 + i}",
            "start_time": "2027-01-11T07:00:00",
            "end_time": "2027-01-11T07:15:00",
        }
        for i in range(310)
    ]
    ev_file = tmp_path / "protocol_batches.json"
    ev_file.write_text(json.dumps([batch_1, batch_2]), encoding="utf-8")

    tool = GoogleWorkspaceTool()
    mock_conn = MagicMock()
    mock_conn.is_connected.return_value = True
    mock_conn.last_error = None
    chunk_sizes: list[int] = []

    def _fake_batch(events_chunk: list[dict]) -> list[dict]:
        chunk_sizes.append(len(events_chunk))
        return [
            {"index": ev.get("_batch_index", i), "event_id": f"ev_{ev.get('_batch_index', i)}", "summary": ev["summary"]}
            for i, ev in enumerate(events_chunk)
        ]

    mock_conn.create_calendar_events_batch.side_effect = _fake_batch
    object.__setattr__(tool, "_ensure_initialized", lambda: None)
    object.__setattr__(tool, "connector", mock_conn)

    res = tool._run(action="create_calendar_events_batch", params={"events_file": str(ev_file)})
    assert "created 620 event(s), failed 0" in res
    assert chunk_sizes == [500, 120]
    # Compact output: must not dump 620 lines into LLM context
    assert len(res.splitlines()) <= 30


def test_is_premature_promise_reply_catches_mid_task_stops_without_false_positives() -> None:
    from distr.core.agent.services.llm.tool_routing import is_premature_promise_reply

    assert is_premature_promise_reply("Batch creation works. Let me push all 13 week batches.") is True
    assert is_premature_promise_reply("Great, now I'll create the remaining 12 batches.") is True
    assert is_premature_promise_reply("Next I will schedule the rest of the protocol events.") is True

    # Must NOT fire on actual completed replies or genuine questions
    assert is_premature_promise_reply("Done! Created all 942 events across 13 weeks starting Jan 4.") is False
    assert is_premature_promise_reply("Should I push all 13 week batches to your primary calendar?") is False
    assert is_premature_promise_reply("") is False
