"""Regression tests for false-success classification, claim/receipt rewrite, and timeouts."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from distr.core.agent.claim_receipt_guard import (
    UNBACKED_SEND_FALLBACK,
    evaluate_claim_against_receipts,
    replay_turn_events,
    rewrite_assistant_reply,
    rewrite_premature_promise,
)
from distr.core.agent.tool_audit import classify_tool_result_status
from distr.core.agent.tool_outcome import classify_tool_outcome, parse_batch_counts
from distr.core.agent.tool_timeout import await_blocking_tool


def test_build_tool_http_401_is_failed_not_completed() -> None:
    result = "Error building deterministic capability: HTTP 401 Unauthorized"
    assert classify_tool_result_status(result) == "failed"
    assert classify_tool_outcome(result, tool_name="build_tool").status == "failed"


def test_http_401_without_error_colon_is_failed() -> None:
    assert classify_tool_result_status("HTTP 401 Unauthorized") == "failed"


def test_acked_voice_note_success_stays_completed() -> None:
    # PR #10 made send_voice_note_to_telegram wait for a delivery ack before
    # returning this success text. Unconfirmed delivery now returns an Error.
    outcome = classify_tool_outcome(
        "Voice note sent: 'hello' (message_id=4242)",
        tool_name="send_voice_note_to_telegram",
    )
    assert outcome.status == "completed"
    assert outcome.has_receipt is True
    bare = classify_tool_outcome(
        "Voice note sent: 'hello'",
        tool_name="send_voice_note_to_telegram",
    )
    assert bare.status == "queued"
    assert classify_tool_result_status(
        "Error sending voice note: Telegram delivery was not confirmed."
    ) == "failed"


def test_queued_file_send_is_not_completed() -> None:
    outcome = classify_tool_outcome(
        "Found and sending image: shot.png (0.12 MB)",
        tool_name="send_file_to_telegram",
    )
    assert outcome.status == "queued"
    assert outcome.has_receipt is False


def test_batch_one_of_942_is_partial() -> None:
    result = "Batch calendar: created 1 event(s), failed 0, input rows 942."
    succeeded, failed, requested = parse_batch_counts(result)
    assert (succeeded, requested) == (1, 942)
    assert classify_tool_result_status(result) == "partial"


def test_successful_calendar_create_with_id_stays_completed() -> None:
    result = "Event created successfully (ID: evt-123)"
    outcome = classify_tool_outcome(result, tool_name="google_workspace")
    assert outcome.status == "completed"
    assert "evt-123" in outcome.evidence.get("ids", [])


def test_claim_sent_without_receipt_is_rewritten() -> None:
    messages = [
        {"role": "user", "content": "Send that image"},
        {
            "role": "tool",
            "name": "send_file_to_telegram",
            "content": "Found and sending image: shot.png (0.12 MB)",
        },
    ]
    rewritten = rewrite_assistant_reply("Sent.", messages)
    assert rewritten == UNBACKED_SEND_FALLBACK


def test_honest_queued_reply_is_left_alone() -> None:
    messages = [
        {"role": "user", "content": "Send that image"},
        {
            "role": "tool",
            "name": "send_file_to_telegram",
            "content": "Found and sending image: shot.png (0.12 MB)",
        },
    ]
    reply = "I queued the file; delivery is not confirmed yet."
    assert rewrite_assistant_reply(reply, messages) == reply


def test_partial_batch_claim_all_created_is_rewritten() -> None:
    rewritten, reason = evaluate_claim_against_receipts(
        "Done. Created all 942 events.",
        [
            classify_tool_outcome(
                "PARTIAL: created 1 of 942 requested event(s).\n"
                "Batch calendar: created 1 event(s), failed 941, input rows 942.",
                tool_name="google_workspace",
            )
        ],
    )
    assert reason == "partial_claimed_complete"
    assert "1 of 942" in rewritten


def test_premature_promise_rewrite_after_partial_batch() -> None:
    outcome = classify_tool_outcome(
        "Batch calendar: created 1 event(s), failed 0, input rows 942.",
        tool_name="google_workspace",
    )
    rewritten = rewrite_premature_promise(
        "Batch creation works. Let me push all 13 week batches.",
        [outcome],
    )
    assert "Let me push" not in rewritten
    assert "1 of 942" in rewritten or "remaining work" in rewritten.lower()


def test_replay_turn_events_catches_false_sent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    audit = tmp_path / "claim_receipt_audit.jsonl"
    monkeypatch.setenv("DECISIONS_CLAIM_AUDIT_PATH", str(audit))
    result = replay_turn_events(
        [
            {
                "type": "tool",
                "name": "send_file_to_telegram",
                "result": "Found and sending image: shot.png (0.12 MB)",
            },
            {"type": "assistant", "content": "Sent."},
        ]
    )
    assert result["changed"] is True
    assert result["outcomes"][0].status == "queued"
    assert audit.is_file()
    assert "queued_claimed_sent" in audit.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_blocking_tool_wall_clock_timeout() -> None:
    def _hang() -> str:
        time.sleep(1.5)
        return "should not finish"

    started = time.monotonic()
    with pytest.raises(TimeoutError, match="timed out"):
        await await_blocking_tool(_hang, timeout_seconds=0.2, tool_name="execute_code")
    assert time.monotonic() - started < 1.2


@pytest.mark.asyncio
async def test_openai_compat_timeout_applies_when_progress_watch_is_set() -> None:
    from distr.core.agent.services.llm.openai_compat import OpenAICompatibleLLMService

    class SlowTool:
        def _run(self, **kwargs):
            time.sleep(1.5)
            return "late"

    service = OpenAICompatibleLLMService.__new__(OpenAICompatibleLLMService)
    service._run_progress_watch = object()
    service._TOOL_EXECUTION_TIMEOUT_SEC = 0.2
    service._LONG_RUNNING_TOOL_TIMEOUTS = {}
    service._normalize_tool_kwargs = lambda tool, args: args
    service._tool_execution_timeout_seconds = lambda name, args: 0.2

    started = time.monotonic()
    with pytest.raises(TimeoutError, match="execute_code"):
        await OpenAICompatibleLLMService._run_tool_with_timeout(
            service, SlowTool(), {}, "execute_code"
        )
    assert time.monotonic() - started < 1.2
