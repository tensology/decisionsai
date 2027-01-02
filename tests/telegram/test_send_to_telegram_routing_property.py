"""Property tests for send_to_telegram routing and voice-note delivery honesty.

These stay small and deterministic so they can run in the pre-push suite.
"""
from __future__ import annotations

import os
import queue
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from hypothesis import example, given, settings as hyp_settings
from hypothesis import strategies as st

from distr.app.events import EventHandlerMixin
from distr.core.integrations.telegram.remote_tts_delivery import (
    DEFAULT_REMOTE_CONTEXT_MAX_AGE_S,
)
from distr.core.notification_routing import reset_notification_activity


class ImmediateThread:
    def __init__(self, target, daemon=None, name=None):
        self.target = target

    def start(self):
        self.target()


class DummyTelegramManager:
    def __init__(self, connected=True):
        self.connected = connected
        self.sent = []
        self._pending_remote_agent_response = None
        self._pending_remote_agent_responses = []

    def is_connected(self):
        return self.connected

    def send_to_telegram(self, *args, **kwargs):
        self.sent.append((args, kwargs))
        return True

    def _start_typing_loop(self, _action):
        pass


class RoutingApp(EventHandlerMixin):
    def __init__(self, telegram_manager):
        self.telegram_manager = telegram_manager
        self.telegram_calls = []
        self.remote_calls = []

    def _send_to_telegram_worker(self, data):
        self.telegram_calls.append(data)
        ack_id = data.get("ack_id")
        if ack_id:
            from distr.core.actions.ipc_ack import write_ack

            write_ack(ack_id, {"ok": True, "message": "Telegram delivery succeeded"})
        return True

    def _send_to_remote_worker(self, data, remote_ctx):
        self.remote_calls.append((data, remote_ctx))
        ack_id = data.get("ack_id")
        if ack_id:
            from distr.core.actions.ipc_ack import write_ack

            write_ack(ack_id, {"ok": True, "message": "Remote delivery succeeded"})
        return True


_TEXT = st.sampled_from(["", "   ", "Here is the spoken summary."])
_PROVIDER = st.sampled_from(["tool", "kokoro", "fishaudio", "discord", ""])
_INPUT_TYPE = st.sampled_from([None, "voice", "text", "automation"])
_ORIGIN = st.sampled_from(["", "telegram", "remote", "whatsapp"])
_REMOTE_STATE = st.sampled_from(["absent", "present", "stale"])
_AUDIO_STATE = st.sampled_from(["present", "missing", "nonexistent"])


def _audio_path(tmp_dir: str, audio_state: str) -> str | None:
    if audio_state == "missing":
        return None
    if audio_state == "nonexistent":
        return str(Path(tmp_dir) / "missing-voice.wav")
    path = Path(tmp_dir) / "voice.wav"
    path.write_bytes(b"RIFFfake")
    return str(path)


def _install_remote_context(manager: DummyTelegramManager, remote_state: str) -> None:
    if remote_state == "absent":
        manager._pending_remote_agent_response = None
        manager._pending_remote_agent_responses = []
        return
    created_at = time.time()
    if remote_state == "stale":
        created_at -= DEFAULT_REMOTE_CONTEXT_MAX_AGE_S + 30
    ctx = {
        "request_id": "remote-prop",
        "created_at": created_at,
        "source_command": "notification",
        "mode": "command",
    }
    manager._pending_remote_agent_response = ctx
    manager._pending_remote_agent_responses = [ctx]


def _read_ack(ack_id: str | None):
    if not ack_id:
        return None
    from distr.core.actions.ipc_ack import wait_for_ack

    return wait_for_ack(ack_id, timeout_s=0.2, poll_s=0.01)


@hyp_settings(max_examples=40, deadline=None, derandomize=True)
@example(
    text="",
    is_voice_note=True,
    audio_state="present",
    provider="tool",
    input_type=None,
    origin_surface="",
    remote_state="present",
)
@given(
    text=_TEXT,
    is_voice_note=st.booleans(),
    audio_state=_AUDIO_STATE,
    provider=_PROVIDER,
    input_type=_INPUT_TYPE,
    origin_surface=_ORIGIN,
    remote_state=_REMOTE_STATE,
)
def test_explicit_voice_note_with_audio_is_never_silently_dropped(
    text,
    is_voice_note,
    audio_state,
    provider,
    input_type,
    origin_surface,
    remote_state,
):
    reset_notification_activity()
    with tempfile.TemporaryDirectory() as tmp_dir, patch(
        "distr.app.events_telegram_mixin.threading.Thread", ImmediateThread
    ):
        manager = DummyTelegramManager(connected=True)
        _install_remote_context(manager, remote_state)
        app = RoutingApp(manager)
        audio_file_path = _audio_path(tmp_dir, audio_state)
        ack_id = f"voice{os.getpid()}{time.time_ns()}"
        event = {
            "text": text,
            "is_done": False,
            "provider": provider,
            "is_voice_note": is_voice_note,
            "explicit_notification_intent": True,
            "ack_id": ack_id,
        }
        if audio_file_path is not None:
            event["audio_file_path"] = audio_file_path
        if input_type is not None:
            event["input_type"] = input_type
        if origin_surface:
            event["origin_surface"] = origin_surface

        app._evt_send_to_telegram(event)

        delivered = bool(app.telegram_calls or app.remote_calls)
        ack = _read_ack(ack_id)
        explicit_failure = bool(ack) and ack.get("ok") is False
        if is_voice_note and audio_state == "present":
            assert delivered or explicit_failure
            assert not (app.telegram_calls and app.remote_calls)


def _fake_tts_descriptor():
    return type(
        "FakeTTS",
        (),
        {
            "name": "FakeTTS",
            "default_voice": "voice",
            "get_telegram_voice_id": staticmethod(lambda _settings: "voice"),
            "generate_audio": staticmethod(
                lambda _text, _voice, _speed, out_file: Path(out_file).write_bytes(b"RIFFfakeaudio")
            ),
        },
    )()


@hyp_settings(max_examples=20, deadline=None, derandomize=True)
@given(
    ack_ok=st.sampled_from([True, False, None]),
    message=st.sampled_from(["Hello", "Short spoken summary."]),
)
def test_voice_note_tool_never_reports_success_unless_delivery_succeeded(ack_ok, message):
    from distr.core.agent.tools.integrations.send_voice_note_to_telegram import (
        SendVoiceNoteToTelegramTool,
    )

    queued = queue.Queue()
    descriptor = _fake_tts_descriptor()

    def wait_for_ack(ack_id, timeout_s=45.0, poll_s=0.03):
        if ack_ok is None:
            return None
        _event, payload = queued.get(timeout=1)
        assert payload.get("ack_id") == ack_id
        return {"ok": ack_ok, "message": "delivery result", "message_id": "4242"}

    with patch("distr.core.settings.load_settings_from_db", lambda: {"tts_provider": "kokoro"}), patch(
        "distr.core.agent.services.tts.registry.tts_registry.get", lambda _provider: descriptor
    ), patch(
        "distr.core.agent.constants.normalize_voice_provider", lambda provider: provider
    ), patch("distr.core.actions.ipc_ack.wait_for_ack", wait_for_ack):
        result = SendVoiceNoteToTelegramTool(event_queue=queued)._run(message)

    reported_success = result.startswith("Voice note sent:")
    if ack_ok is True:
        assert reported_success
    else:
        assert not reported_success
        assert result.startswith("Error sending voice note:")
    if not queued.empty():
        _event, payload = queued.get_nowait()
        Path(payload["audio_file_path"]).unlink(missing_ok=True)


@hyp_settings(max_examples=40, deadline=None, derandomize=True)
@example(
    text="Here is the spoken summary.",
    provider="kokoro",
    input_type="text",
    origin_surface="",
    remote_state="present",
)
@given(
    text=st.sampled_from(["Here is the spoken summary.", "Normal assistant reply."]),
    provider=_PROVIDER,
    input_type=_INPUT_TYPE,
    origin_surface=_ORIGIN,
    remote_state=_REMOTE_STATE,
)
def test_normal_text_reply_is_never_sent_twice(
    text,
    provider,
    input_type,
    origin_surface,
    remote_state,
):
    reset_notification_activity()
    with patch("distr.app.events_telegram_mixin.threading.Thread", ImmediateThread):
        manager = DummyTelegramManager(connected=True)
        _install_remote_context(manager, remote_state)
        app = RoutingApp(manager)
        event = {
            "text": text,
            "is_done": False,
            "provider": provider,
            "explicit_notification_intent": False,
        }
        if input_type is not None:
            event["input_type"] = input_type
        if origin_surface:
            event["origin_surface"] = origin_surface

        app._evt_send_to_telegram(event)

        assert len(app.telegram_calls) + len(app.remote_calls) <= 1
