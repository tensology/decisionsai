"""Regression tests for Telegram voice-note delivery and honest tool results."""
from __future__ import annotations

import queue
import threading
from pathlib import Path
from types import SimpleNamespace

from distr.app.events import EventHandlerMixin


class ImmediateThread:
    def __init__(self, target, daemon=None, name=None):
        self.target = target

    def start(self):
        self.target()


class DummyTelegramManager:
    def __init__(self, connected=True):
        self.connected = connected
        self.sent = []

    def is_connected(self):
        return self.connected

    def send_to_telegram(self, *args, **kwargs):
        self.sent.append((args, kwargs))
        return True

    def _start_typing_loop(self, _action):
        pass


class DummyApp(EventHandlerMixin):
    def __init__(self, telegram_manager):
        self.telegram_manager = telegram_manager
        self.worker_calls = []

    def _send_to_telegram_worker(self, data):
        self.worker_calls.append(data)


class WorkerApp(EventHandlerMixin):
    def __init__(self, telegram_manager):
        self.telegram_manager = telegram_manager

    def _try_route_integration_text_reply(self, text_to_send, data):
        return False

    def _telegram_generate_tts(self, text):
        return None

    def _telegram_cleanup_temp_files(self, audio_file, screenshot_file, analyzed_image_path):
        pass

    def _convert_wav_to_ogg(self, wav_path):
        return wav_path


def _install_fake_voice_note_tts(monkeypatch):
    descriptor = SimpleNamespace(
        name="FakeTTS",
        default_voice="voice",
        get_telegram_voice_id=lambda _settings: "voice",
        generate_audio=lambda _text, _voice, _speed, out_file: Path(out_file).write_bytes(b"RIFFfakeaudio"),
    )
    monkeypatch.setattr(
        "distr.core.settings.load_settings_from_db",
        lambda: {"tts_provider": "kokoro"},
    )
    monkeypatch.setattr(
        "distr.core.agent.services.tts.registry.tts_registry.get",
        lambda _provider: descriptor,
    )
    monkeypatch.setattr(
        "distr.core.agent.constants.normalize_voice_provider",
        lambda provider: provider,
    )


def test_explicit_voice_note_with_pending_remote_context_reaches_telegram_worker(monkeypatch, tmp_path):
    audio_path = tmp_path / "voice.wav"
    audio_path.write_bytes(b"RIFFfake")
    app = DummyApp(DummyTelegramManager(connected=True))
    remote_calls = []
    monkeypatch.setattr("distr.app.events_telegram_mixin.threading.Thread", ImmediateThread)
    monkeypatch.setattr(
        "distr.core.integrations.telegram.remote_tts_delivery.resolve_remote_delivery_context",
        lambda manager, data, consume_pending=False: {
            "request_id": "remote-pending",
            "source_command": "notification",
            "mode": "proactive",
        },
    )
    monkeypatch.setattr(
        app,
        "_send_to_remote_worker",
        lambda data, remote_ctx: remote_calls.append((data, remote_ctx)),
    )

    event = {
        "text": "",
        "audio_file_path": str(audio_path),
        "is_done": False,
        "provider": "tool",
        "is_voice_note": True,
        "voice_note_message": "Short spoken summary.",
        "explicit_notification_intent": True,
    }
    app._evt_send_to_telegram(event)

    assert remote_calls == []
    assert app.worker_calls == [event]


def test_remote_worker_delivers_empty_text_voice_note_instead_of_dropping(monkeypatch, tmp_path):
    import distr.app.events_telegram_mixin as events
    from distr.core.human_engagement import reset_engagement_ledger
    from distr.core.notification_routing import reset_notification_activity

    reset_engagement_ledger()
    reset_notification_activity()
    audio_path = tmp_path / "voice.wav"
    audio_path.write_bytes(b"RIFFfake")
    manager = DummyTelegramManager(connected=True)
    app = WorkerApp(manager)
    monkeypatch.setattr(events, "load_settings_from_db", lambda: {})
    monkeypatch.setattr(events, "load_response_format_settings", lambda _settings: (False, True))

    delivered = app._send_to_remote_worker(
        {
            "text": "",
            "audio_file_path": str(audio_path),
            "is_done": False,
            "provider": "tool",
            "is_voice_note": True,
            "voice_note_message": "Short spoken summary.",
            "explicit_notification_intent": True,
        },
        {"request_id": "remote-empty-voice", "mode": "proactive"},
    )

    assert delivered is True
    assert manager.sent
    _args, kwargs = manager.sent[0]
    assert kwargs["audio_file_path"] == str(audio_path)


def test_voice_note_tool_does_not_report_success_without_delivery_ack(monkeypatch):
    from distr.core.agent.tools.integrations.send_voice_note_to_telegram import (
        SendVoiceNoteToTelegramTool,
    )

    _install_fake_voice_note_tts(monkeypatch)
    queued = queue.Queue()
    monkeypatch.setattr(
        "distr.core.actions.ipc_ack.wait_for_ack",
        lambda *_args, **_kwargs: None,
    )

    result = SendVoiceNoteToTelegramTool(event_queue=queued)._run("Hello from the summary")

    assert result.startswith("Error sending voice note:")
    assert "not confirmed" in result
    event, payload = queued.get_nowait()
    assert event == "send_to_telegram"
    assert payload["is_voice_note"] is True
    assert payload["text"] == ""
    Path(payload["audio_file_path"]).unlink(missing_ok=True)


def test_voice_note_tool_reports_delivery_failure_honestly(monkeypatch):
    from distr.core.actions.ipc_ack import write_ack
    from distr.core.agent.tools.integrations.send_voice_note_to_telegram import (
        SendVoiceNoteToTelegramTool,
    )

    _install_fake_voice_note_tts(monkeypatch)
    queued = queue.Queue()

    def responder():
        _event, payload = queued.get(timeout=2)
        write_ack(payload.get("ack_id"), {"ok": False, "message": "Telegram rejected the outbound payload"})

    thread = threading.Thread(target=responder, daemon=True)
    thread.start()
    result = SendVoiceNoteToTelegramTool(event_queue=queued)._run("Hello from the summary")
    thread.join(timeout=2)

    assert result.startswith("Error sending voice note:")
    assert "rejected" in result
    assert "Voice note sent" not in result


def test_voice_note_tool_reports_success_only_after_delivery_ack(monkeypatch):
    from distr.core.actions.ipc_ack import write_ack
    from distr.core.agent.tools.integrations.send_voice_note_to_telegram import (
        SendVoiceNoteToTelegramTool,
    )

    _install_fake_voice_note_tts(monkeypatch)
    queued = queue.Queue()

    def responder():
        _event, payload = queued.get(timeout=2)
        write_ack(
            payload.get("ack_id"),
            {"ok": True, "message": "Telegram delivery succeeded", "message_id": "4242"},
        )

    thread = threading.Thread(target=responder, daemon=True)
    thread.start()
    result = SendVoiceNoteToTelegramTool(event_queue=queued)._run("Hello from the summary")
    thread.join(timeout=2)

    assert result == "Voice note sent: 'Hello from the summary' (message_id=4242)"
