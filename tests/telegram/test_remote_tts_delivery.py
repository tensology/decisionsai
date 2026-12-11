"""Tests for remote TTS delivery helpers."""

from __future__ import annotations

import time
from pathlib import Path
from unittest.mock import MagicMock

from distr.core.integrations.telegram.remote_tts_delivery import (
    build_synthetic_remote_context,
    deliver_remote_tts,
    is_remote_delivery_available,
    resolve_remote_delivery_context,
)
from distr.core.notification_routing import record_surface_activity, reset_notification_activity


class DummyManager:
    def __init__(self, *, connected=True):
        self.connected = connected
        self.sent = []
        self._pending_remote_agent_response = None
        self._pending_remote_agent_responses = []
        self._cancelled_remote_audio_requests = set()
        self.pressed = []

    def is_connected(self):
        return self.connected

    def _send_websocket_message(self, message):
        self.sent.append(message)
        return True

    def _press_key(self, key, *, take_screenshot=False):
        self.pressed.append((key, take_screenshot))
        return True


def test_is_remote_delivery_available_when_recent_remote_activity():
    reset_notification_activity()
    manager = DummyManager()
    record_surface_activity("remote", at=1000.0)
    assert is_remote_delivery_available(manager, now=1100.0, window_s=300.0)


def test_resolve_remote_delivery_context_uses_synthetic_for_proactive():
    reset_notification_activity()
    manager = DummyManager()
    now = time.time()
    manager._pending_remote_agent_response = {
        "request_id": "agent-1",
        "created_at": now,
        "source_command": "instruction",
        "mode": "command",
    }
    record_surface_activity("remote", at=now)

    ctx = resolve_remote_delivery_context(
        manager,
        {"mode": "proactive", "engagement_source": "workflow"},
        consume_pending=False,
    )

    assert ctx is not None
    assert ctx.get("synthetic") is True
    assert ctx.get("request_id") != "agent-1"
    assert manager._pending_remote_agent_response["request_id"] == "agent-1"


def test_resolve_remote_delivery_context_consumes_fifo_queue():
    manager = DummyManager()
    now = time.time()
    manager._pending_remote_agent_responses = [
        {
            "request_id": "agent-1",
            "created_at": now,
            "source_command": "instruction",
            "mode": "command",
        },
        {
            "request_id": "agent-2",
            "created_at": now + 1,
            "source_command": "voice_text_input",
            "mode": "command",
        },
    ]
    manager._pending_remote_agent_response = manager._pending_remote_agent_responses[-1]

    ctx = resolve_remote_delivery_context(manager, consume_pending=True)

    assert ctx is not None
    assert ctx["request_id"] == "agent-1"
    assert [item["request_id"] for item in manager._pending_remote_agent_responses] == ["agent-2"]
    assert manager._pending_remote_agent_response["request_id"] == "agent-2"


def test_resolve_remote_delivery_context_matches_exact_request_id():
    manager = DummyManager()
    now = time.time()
    manager._pending_remote_agent_responses = [
        {"request_id": "agent-1", "created_at": now, "mode": "command"},
        {"request_id": "agent-2", "created_at": now, "mode": "command"},
    ]
    manager._pending_remote_agent_response = manager._pending_remote_agent_responses[-1]

    ctx = resolve_remote_delivery_context(
        manager,
        {"origin_surface": "remote", "origin_request_id": "agent-2"},
        consume_pending=True,
    )

    assert ctx is not None
    assert ctx["request_id"] == "agent-2"
    assert [item["request_id"] for item in manager._pending_remote_agent_responses] == [
        "agent-1"
    ]


def test_remote_response_does_not_fall_back_to_unrelated_pending_request():
    manager = DummyManager()
    manager._pending_remote_agent_responses = [
        {"request_id": "other", "created_at": time.time(), "mode": "command"}
    ]
    manager._pending_remote_agent_response = manager._pending_remote_agent_responses[-1]

    for request_id in ("missing", ""):
        assert resolve_remote_delivery_context(
            manager,
            {"origin_surface": "remote", "origin_request_id": request_id},
            consume_pending=True,
        ) is None
    assert manager._pending_remote_agent_response["request_id"] == "other"


def test_resolve_remote_delivery_context_drops_stale_command_routes():
    manager = DummyManager()
    manager._pending_remote_agent_responses = [
        {
            "request_id": "stale-command",
            "created_at": time.time() - 600,
            "source_command": "instruction",
            "mode": "command",
        }
    ]
    manager._pending_remote_agent_response = manager._pending_remote_agent_responses[-1]

    ctx = resolve_remote_delivery_context(manager, consume_pending=True)

    assert ctx is None
    assert manager._pending_remote_agent_responses == []
    assert manager._pending_remote_agent_response is None


def test_late_exact_remote_reply_survives_an_untagged_message(monkeypatch):
    from distr.core.integrations.telegram.remote_control import TelegramRemoteControlMixin

    manager = DummyManager()
    monkeypatch.setattr(time, "time", lambda: 1000.0)
    TelegramRemoteControlMixin._mark_remote_agent_response_context(manager, "late", "transcribe_file")
    monkeypatch.setattr(time, "time", lambda: 2810.0)

    assert resolve_remote_delivery_context(manager, {"origin_surface": "telegram"}, consume_pending=True) is None
    assert resolve_remote_delivery_context(
        manager, {"origin_surface": "remote", "origin_request_id": "mismatch"},
    ) is None
    reply = resolve_remote_delivery_context(
        manager, {"origin_surface": "remote", "origin_request_id": "late"}, consume_pending=True,
    )
    assert reply["request_id"] == "late"
    assert not manager._pending_remote_agent_responses


def test_only_current_remote_request_can_use_the_extended_window(monkeypatch):
    from distr.core.integrations.telegram.remote_control import TelegramRemoteControlMixin
    from distr.core.integrations.telegram.remote_tts_delivery import REMOTE_EXACT_REPLY_MAX_AGE_S

    manager = DummyManager()
    mark = TelegramRemoteControlMixin._mark_remote_agent_response_context
    monkeypatch.setattr(time, "time", lambda: 1000.0)
    mark(manager, "superseded", "transcribe_file")
    mark(manager, "current", "transcribe_file")
    monkeypatch.setattr(time, "time", lambda: 2810.0)
    assert resolve_remote_delivery_context(
        manager, {"origin_surface": "remote", "origin_request_id": "superseded"},
    ) is None
    monkeypatch.setattr(time, "time", lambda: 1001.0 + REMOTE_EXACT_REPLY_MAX_AGE_S)
    assert resolve_remote_delivery_context(
        manager, {"origin_surface": "remote", "origin_request_id": "current"},
    ) is None
    assert not manager._pending_remote_agent_responses


def test_remote_command_that_presses_enter_keeps_the_short_window(monkeypatch):
    from distr.core.integrations.telegram.remote_control import TelegramRemoteControlMixin

    manager = DummyManager()
    monkeypatch.setattr(time, "time", lambda: 1000.0)
    TelegramRemoteControlMixin._mark_remote_agent_response_context(
        manager, "approval", "transcribe_file", press_enter=True,
    )
    monkeypatch.setattr(time, "time", lambda: 1200.0)
    assert resolve_remote_delivery_context(
        manager, {"origin_surface": "remote", "origin_request_id": "approval"},
    ) is None


def test_recent_remote_presence_does_not_steal_ordinary_telegram_response():
    reset_notification_activity()
    manager = DummyManager()
    record_surface_activity("remote", at=time.time())

    ctx = resolve_remote_delivery_context(
        manager,
        {"text": "ordinary Telegram answer", "input_type": "text"},
        consume_pending=True,
    )

    assert ctx is None


def test_deliver_remote_tts_sends_text_before_audio(tmp_path):
    manager = DummyManager()
    ogg_path = tmp_path / "voice.ogg"
    ogg_path.write_bytes(b"OggS" + b"\x00" * 20)

    def generate_tts(_text):
        return ogg_path

    def convert_wav_to_ogg(path):
        return path

    cleanup = MagicMock()

    ok = deliver_remote_tts(
        manager,
        "Workflow paused.",
        build_synthetic_remote_context({"mode": "proactive"}),
        generate_tts=generate_tts,
        convert_wav_to_ogg=convert_wav_to_ogg,
        cleanup_files=cleanup,
        send_text_first=True,
    )

    assert ok is True
    response_messages = [msg for msg in manager.sent if msg.get("type") == "remote_agent_response"]
    assert response_messages
    first = response_messages[0]["data"]
    assert first["text"] == "Workflow paused."
    assert first["audio_pending"] is True
    assert first["audio_streamed"] is True
    assert any(msg.get("type") == "remote_agent_audio_start" for msg in manager.sent)
    cleanup.assert_called()


def test_deliver_remote_tts_keeps_text_when_audio_generation_fails():
    manager = DummyManager()

    ok = deliver_remote_tts(
        manager,
        "The text response must survive.",
        build_synthetic_remote_context({"mode": "proactive"}),
        generate_tts=lambda _text: None,
        convert_wav_to_ogg=lambda path: path,
        cleanup_files=lambda *_args: None,
        send_text_first=True,
    )

    assert ok is True
    responses = [
        message["data"]
        for message in manager.sent
        if message.get("type") == "remote_agent_response"
    ]
    assert responses[0]["text"] == "The text response must survive."
    assert responses[0]["audio_pending"] is True
    assert responses[-1]["text"] == "The text response must survive."
    assert responses[-1]["audio_pending"] is False
    assert responses[-1]["audio_streamed"] is False


def test_deliver_remote_tts_presses_enter_only_when_requested(tmp_path):
    manager = DummyManager()
    ogg_path = tmp_path / "voice.ogg"
    ogg_path.write_bytes(b"OggS" + b"\x00" * 20)
    context = build_synthetic_remote_context({"mode": "command"})
    context["press_enter"] = True

    ok = deliver_remote_tts(
        manager,
        "Done.",
        context,
        generate_tts=lambda _text: ogg_path,
        convert_wav_to_ogg=lambda path: path,
        cleanup_files=lambda *_args: None,
        send_text_first=True,
    )

    assert ok is True
    assert manager.pressed == [("enter", False)]
