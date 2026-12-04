from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from distr.core.speech_turn_gate import SpeechTurnGate, deliver_focused


def gate():
    now = [100.0]
    result = SpeechTurnGate(clock=lambda: now[0], schedule=lambda delay, callback: None)
    return result, now


def test_background_held_then_spoken_once_after_gap():
    subject, now = gate()
    speak = Mock()
    subject.signal("capture", True)
    subject.submit("Work is complete", speak, source="background:test")
    speak.assert_not_called()
    subject.signal("capture", False)
    now[0] += 2.49
    subject.flush()
    speak.assert_not_called()
    now[0] += .02
    subject.flush()
    subject.flush()
    speak.assert_called_once()


def test_three_duplicates_merge():
    subject, now = gate()
    speak = Mock()
    subject.signal("stream", True)
    for text in ["Work is complete.", "Work is complete", "Work is complete!"]:
        subject.submit(text, speak, source="background:test")
    assert len(subject.held) == 1
    subject.signal("stream", False)
    now[0] += 2.5
    subject.flush()
    speak.assert_called_once()


def test_user_readback_immediate_during_turn(monkeypatch):
    subject, now = gate()
    subject.signal("capture", True)
    speak = Mock()
    subject.submit("User readback", speak, source="user_requested")
    speak.assert_called_once()
    from queue import Queue
    import importlib.util
    # The core package's lazy export is a no-op stub; exercise the real queue helper.
    spec = importlib.util.spec_from_file_location("spec06_signals_fixture", Path(__file__).resolve().parents[2] / "distr/core/signals.py")
    signals = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(signals)
    queue = Queue()
    monkeypatch.setattr(signals, "_agent_event_queue", queue)
    monkeypatch.setattr(signals, "_last_speak_text", "")
    monkeypatch.setattr(signals, "_last_speak_source", "user_requested")
    signals.speak_text_directly_event_queue("Same text", source="background:test")
    signals.speak_text_directly_event_queue("Same text")
    assert queue.qsize() == 2


@pytest.mark.parametrize("surface", ["desktop", "remote"])
def test_voice_only_focused_surface(monkeypatch, surface):
    monkeypatch.setattr("distr.core.notification_routing.choose_notification_route", lambda **kw: SimpleNamespace(surface=surface))
    app = SimpleNamespace(telegram_manager=Mock(), _send_command_to_agent=Mock(), _evt_send_to_remote=Mock(), _evt_send_to_telegram=Mock())
    deliver_focused(app, {"text": "Work complete", "_turn_gate_released": True})
    assert app._send_command_to_agent.call_count == (surface == "desktop")
    assert app._evt_send_to_remote.call_count == (surface == "remote")
    app._evt_send_to_telegram.assert_not_called()


@pytest.mark.parametrize("file", ["distr/core/initiative/approval_notice.py", "distr/core/workflow/run_control.py", "distr/core/initiative/service", "distr/core/kanban/ticket_workflow_engagement.py", "distr/core/initiative/outcome_flow.py", "distr/core/automation_subagent.py", "distr/gui/web/routes/development/terminals.py", "distr/core/project_startup_terminals.py"])
def test_required_source_background_tag(file):
    path = Path(file)
    if path.is_dir():
        source = "\n".join(p.read_text() for p in sorted(path.glob("*.py")))
    else:
        source = path.read_text()
    assert "background:" + path.stem in source
    assert "signal_manager.speak_text_directly.emit(" not in source
    import ast
    calls = [node for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Name) and node.func.id == "speak_text_directly_event_queue"]
    for call in calls:
        assert any(keyword.arg == "source" and isinstance(keyword.value, ast.Constant)
                   and str(keyword.value.value).startswith("background:") for keyword in call.keywords)
    if path.stem == "run_control":
        # Stop reports require written delivery, so speech queues are unavailable.
        assert not calls and "enqueue_remote_tts_delivery" not in source
        assert "strict_presence=True" in source
    else:
        assert calls or "speech_source" in source


def test_held_voice_expires():
    subject, now = gate()
    subject.signal("capture", True)
    speak = Mock()
    subject.submit("Old notice", speak, source="background:test")
    now[0] += 601
    subject.signal("capture", False)
    subject.flush()
    assert not subject.held
    speak.assert_not_called()


def test_pending_remote_turn_holds_voice():
    subject, now = gate()
    subject.busy = lambda: True
    speak = Mock()
    subject.submit("Notice", speak, source="background:test")
    speak.assert_not_called()


def test_recent_channel_activity_uses_last_signal_gap(monkeypatch):
    from distr.core.speech_turn_gate import gate_for
    from distr.core import notification_routing
    import time
    app = SimpleNamespace()
    monkeypatch.setattr(notification_routing, "_all_activity", lambda: {"desktop": time.time() - 2.6})
    subject = gate_for(app)
    subject.schedule = lambda *a: None
    speak = Mock()
    subject.submit("Notice", speak, source="background:test")
    speak.assert_called_once()


def test_remote_presence_turn_signal_reaches_gate(monkeypatch):
    from queue import Queue
    from distr.core.integrations.telegram.remote_control import TelegramRemoteControlMixin
    from distr.core import signals
    queue = Queue()
    monkeypatch.setattr(signals, "get_agent_event_queue", lambda: queue)
    monkeypatch.setattr("distr.core.notification_routing.record_surface_activity", lambda *a, **kw: None)
    app = SimpleNamespace(remote_control_command_received=Mock(), _send_websocket_message=Mock())
    TelegramRemoteControlMixin._handle_remote_control_command(app, {"command": "remote_presence", "request_id": "test", "data": {"turn_signal": {"kind": "playback", "active": True}}})
    assert queue.get_nowait() == ("remote_turn_signal", {"kind": "playback", "active": True})
    TelegramRemoteControlMixin._handle_remote_control_command(app, {"command": "remote_presence", "request_id": "test", "data": "invalid"})
    assert queue.empty()


def test_new_turn_before_queued_release_holds_again(monkeypatch):
    from queue import Queue
    from distr.app.events import EventHandlerMixin
    from distr.core.speech_turn_gate import submit_background
    monkeypatch.setattr("distr.core.notification_routing._all_activity", lambda: {})
    app = SimpleNamespace(agent_event_queue=Queue(), _speech_turn_gate=gate()[0], _send_command_to_agent=Mock(), telegram_manager=None)
    submit_background(app, {"text": "Notice", "speech_source": "background:test"})
    event, payload = app.agent_event_queue.get_nowait()
    app._speech_turn_gate.signal("capture", True)
    EventHandlerMixin._dispatch_agent_event(app, event, payload)
    app._send_command_to_agent.assert_not_called()
    assert len(app._speech_turn_gate.held) == 1


def test_read_response_user_playback_bypasses_gate(monkeypatch):
    from distr.core import read_response, signals
    speak = Mock(return_value=True)
    monkeypatch.setattr(signals, "speak_text_directly_event_queue", speak)
    assert read_response.speak_spoken_text("Read my response")
    speak.assert_called_once_with("Read my response")


def test_chat_user_playback_has_no_background_gate():
    import ast
    chat_sources = sorted(Path("distr/gui/web/routes/chat").glob("*.py"))
    handlers = []
    for path in chat_sources:
        text = path.read_text()
        tree = ast.parse(text)
        for n in ast.walk(tree):
            if isinstance(n, ast.AsyncFunctionDef) and any(
                isinstance(c, ast.Call) and getattr(c.func, "attr", "") == "speak_spoken_text" for c in ast.walk(n)
            ):
                handlers.append((text, n))
    assert handlers
    for text, handler in handlers:
        source = ast.get_source_segment(text, handler)
        assert "background:" not in source and "speech_turn_gate" not in source
        assert "enqueue_remote_tts_delivery" in source
