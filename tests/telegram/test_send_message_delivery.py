"""send_message_to_telegram must wait for a delivery ACK before claiming success."""
from __future__ import annotations

import queue

from hypothesis import given, strategies as st

from distr.core.agent.tool_outcome import classify_tool_outcome
from distr.core.agent.tools.integrations.send_message_to_telegram import SendMessageToTelegramTool


def test_send_message_does_not_report_success_without_ack(monkeypatch):
    queued = queue.Queue()
    monkeypatch.setattr("distr.core.actions.ipc_ack.wait_for_ack", lambda *_a, **_k: None)
    result = SendMessageToTelegramTool(event_queue=queued)._run("running late")
    assert result.startswith("Error sending Telegram message:")
    assert "not confirmed" in result
    event, payload = queued.get_nowait()
    assert event == "send_to_telegram"
    assert payload["ack_id"]
    assert payload["text"] == "running late"


def test_send_message_reports_drop_honestly(monkeypatch):
    queued = queue.Queue()
    monkeypatch.setattr(
        "distr.core.actions.ipc_ack.wait_for_ack",
        lambda *_a, **_k: {"ok": False, "message": "Telegram delivery dropped"},
    )
    result = SendMessageToTelegramTool(event_queue=queued)._run("running late")
    assert result.startswith("Error sending Telegram message:")
    assert "dropped" in result.lower()
    outcome = classify_tool_outcome(result, tool_name="send_message_to_telegram")
    assert outcome.status == "failed"


def test_send_message_success_requires_message_id(monkeypatch):
    queued = queue.Queue()
    monkeypatch.setattr(
        "distr.core.actions.ipc_ack.wait_for_ack",
        lambda *_a, **_k: {"ok": True, "message_id": ""},
    )
    result = SendMessageToTelegramTool(event_queue=queued)._run("hello")
    assert "no message_id" in result


def test_send_message_success_includes_message_id(monkeypatch):
    queued = queue.Queue()
    monkeypatch.setattr(
        "distr.core.actions.ipc_ack.wait_for_ack",
        lambda *_a, **_k: {"ok": True, "message_id": "tg-99"},
    )
    result = SendMessageToTelegramTool(event_queue=queued)._run("hello")
    assert result.startswith("Message sent:")
    assert "message_id=tg-99" in result
    outcome = classify_tool_outcome(result, tool_name="send_message_to_telegram")
    assert outcome.status == "completed"
    assert outcome.has_receipt is True


@given(text=st.text(min_size=1, max_size=40).filter(lambda value: value.strip()))
def test_send_message_success_text_always_carries_receipt(text):
    result = f"Message sent: {text.strip()} (message_id=abc123)"
    outcome = classify_tool_outcome(result, tool_name="send_message_to_telegram")
    assert outcome.status == "completed"
    assert "abc123" in outcome.evidence.get("ids", [])
