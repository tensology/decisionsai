"""Edge-case defenses: exact file send, stage receipts, cancel, killable exec."""

from __future__ import annotations

import queue
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from distr.core.agent.claim_receipt_guard import rewrite_assistant_reply
from distr.core.agent.tool_outcome import classify_tool_outcome
from distr.core.agent.tools.integrations.send_file_to_telegram import SendFileToTelegramTool
from distr.core.agent.tools.system.execute_code import ExecuteCodeTool
from distr.core.agent.tools.system.execute_code_runner import run_code_in_subprocess
from distr.core.kanban.jira_intake import build_stage_receipt, format_stage_receipt


def test_send_file_refuses_a_different_resolved_file(tmp_path, monkeypatch):
    requested = tmp_path / "requested.png"
    other = tmp_path / "other.png"
    requested.write_bytes(b"\x89PNG\r\n\x1a\nreq")
    other.write_bytes(b"\x89PNG\r\n\x1a\noth")
    events = queue.Queue()
    tool = SendFileToTelegramTool(event_queue=events)
    monkeypatch.setattr(tool, "_search_file", lambda _name: str(other))
    out = tool._run(
        file_name="requested.png",
        last_user_message="send requested.png to telegram",
        is_telegram_request=True,
    )
    assert out.startswith("Error:")
    assert events.empty()


def test_send_file_success_requires_delivery_ack(tmp_path, monkeypatch):
    sample = tmp_path / "chart.png"
    sample.write_bytes(b"\x89PNG\r\n\x1a\nchart")
    events = queue.Queue()
    tool = SendFileToTelegramTool(event_queue=events)
    monkeypatch.setattr("distr.core.actions.ipc_ack.wait_for_ack", lambda *_a, **_k: None)
    out = tool._run(
        file_path=str(sample),
        last_user_message="send this png to telegram",
        is_telegram_request=True,
    )
    assert out.startswith("Error sending file:")
    assert "not confirmed" in out


def test_send_file_success_includes_message_id(tmp_path, monkeypatch):
    sample = tmp_path / "chart.png"
    sample.write_bytes(b"\x89PNG\r\n\x1a\nchart")
    events = queue.Queue()
    tool = SendFileToTelegramTool(event_queue=events)
    monkeypatch.setattr(
        "distr.core.actions.ipc_ack.wait_for_ack",
        lambda *_a, **_k: {
            "ok": True,
            "message_id": "555",
            "file_path": str(sample.resolve()),
        },
    )
    out = tool._run(
        file_path=str(sample),
        last_user_message="send this png to telegram",
        is_telegram_request=True,
    )
    assert "File sent:" in out
    assert "message_id=555" in out
    assert str(sample.resolve()) in out
    outcome = classify_tool_outcome(out, tool_name="send_file_to_telegram")
    assert outcome.status == "completed"
    assert outcome.has_receipt is True


def test_stage_receipt_required_before_staged_claim():
    empty = build_stage_receipt([])
    assert empty["staged"] is False
    text = format_stage_receipt(empty)
    assert "staged=false" in text
    outcome = classify_tool_outcome(text, tool_name="jira_intake")
    assert outcome.status == "failed"

    created = [{"id": 10, "external_id": "STK-10", "key": "STK-10"}]
    receipt = format_stage_receipt(build_stage_receipt(created))
    messages = [
        {"role": "user", "content": "Stage the Jira tickets"},
        {"role": "tool", "name": "jira_intake", "content": "I'll stage STK-10 now"},
    ]
    rewritten = rewrite_assistant_reply("STK-10 is staged.", messages)
    assert "cannot say it was staged" in rewritten

    backed = [
        {"role": "user", "content": "Stage the Jira tickets"},
        {"role": "tool", "name": "jira_intake", "content": receipt},
    ]
    assert rewrite_assistant_reply("STK-10 is staged.", backed) == "STK-10 is staged."


def test_cancelled_telegram_emit_does_not_send_fallback():
    from distr.core.agent.services.llm.mixins.telegram import TelegramMixin

    events = queue.Queue()
    service = TelegramMixin()
    service._cancelled = True
    service._is_telegram_request = True
    service.event_queue = events
    service._telegram_fallback_text = "unrelated fallback"
    service._emit_telegram_response("", "")
    assert events.empty()
    assert service._telegram_fallback_text is None


def test_execute_code_timeout_kills_subprocess():
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        run_code_in_subprocess("import time\ntime.sleep(30)\n", timeout_s=0.4)
    assert time.monotonic() - started < 5


def test_execute_code_tool_reports_timeout(monkeypatch):
    tool = ExecuteCodeTool()

    def boom(*_a, **_k):
        raise TimeoutError("Tool 'execute_code' timed out after 60 seconds")

    monkeypatch.setattr(
        "distr.core.agent.tools.system.execute_code_runner.run_code_in_subprocess",
        boom,
    )
    # Safety interceptor may block; use a harmless print.
    out = tool._run(code="print('ok')", description="timeout probe")
    assert "timed out" in out.lower() or out.startswith("Error")


def test_structured_send_receipt_backs_claim():
    messages = [
        {"role": "user", "content": "Send the file"},
        {
            "role": "tool",
            "name": "send_file_to_telegram",
            "content": "File sent: chart.png (path=/tmp/chart.png; message_id=555; file_id=555)",
        },
    ]
    assert rewrite_assistant_reply("Sent.", messages) == "Sent."
