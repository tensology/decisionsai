from __future__ import annotations

import contextlib
import json
from queue import Queue
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from distr.core.db import Base, Chat, ChatTurnEvent
from distr.core import chat_turns
from distr.core import chat_manager as chat_manager_module
from distr.core.chat_manager import ChatManagerCore
from distr.gui.web.routes import chat as chat_routes


def _factory():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return engine, sessionmaker(bind=engine, expire_on_commit=False)


@contextlib.contextmanager
def _ctx(factory):
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _chat(factory) -> tuple[int, int]:
    with factory() as session:
        root = Chat(title="Lifecycle", provider="Ollama", model_name="ornith:test")
        session.add(root)
        session.commit()
        turn = Chat(parent_id=root.id, input="Please inspect this", response="")
        session.add(turn)
        session.commit()
        root.params = f'{{"active_turn_chat_row_id": {turn.id}}}'
        session.commit()
        return int(root.id), int(turn.id)


def test_schema_and_ordered_start_to_terminal_update(monkeypatch):
    engine, factory = _factory()
    assert "chat_turn_events" in inspect(engine).get_table_names()
    root_id, turn_id = _chat(factory)
    monkeypatch.setattr(chat_turns, "get_session", lambda: _ctx(factory))
    monkeypatch.setattr(chat_turns, "_broadcast", lambda payload: None)

    started = chat_turns.ensure_turn_started(root_id, turn_id)
    event_id, created_ack, _ = chat_turns.start_tool(root_id, "file_operations")
    assert started and started["sequence"] == 1
    assert created_ack is True
    assert event_id

    completed = chat_turns.finish_tool(
        event_id,
        success=True,
        summary="Inspected the files",
        detail="No issue found",
    )
    assert completed["event_id"] == event_id
    assert completed["sequence"] == 3
    assert completed["event_type"] == "tool_completed"

    second_id, second_ack, _ = chat_turns.start_tool(root_id, "browser_search")
    assert second_id and second_ack is False
    chat_turns.finish_tool(second_id, success=False, summary="Provider failed")
    chat_turns.begin_synthesis(root_id)

    active = chat_turns.get_turns(root_id)["active_turn"]
    assert active["turn_id"] == turn_id
    assert [event["sequence"] for event in active["events"]] == list(
        range(1, len(active["events"]) + 1)
    )
    assert len([e for e in active["events"] if e["event_type"] == "acknowledgment"]) == 1

    chat_turns.complete_turn(
        root_id,
        display_text="The files are ready.",
        speech_text="The files are ready.",
    )
    state = chat_turns.get_turns(root_id)
    assert state["active_turn"] is None
    assert state["turns"][0]["status"] == "completed"


def test_remote_tool_progress_crosses_agent_queue_and_preserves_terminal_audit(monkeypatch):
    from distr.app.events import EventHandlerMixin
    from distr.core import signals
    from distr.core.initiative import job_progress

    _, factory = _factory()
    root_id, turn_id = _chat(factory)
    with _ctx(factory) as session:
        session.get(Chat, turn_id).params = '{"source_platform": "remote"}'
    monkeypatch.setattr(chat_turns, "get_session", lambda: _ctx(factory))
    monkeypatch.setattr(chat_turns, "_broadcast", lambda payload: None)
    events = Queue()
    monkeypatch.setattr(signals, "get_agent_event_queue", lambda: events)
    monkeypatch.setattr(job_progress, "enabled", lambda: True)
    monkeypatch.setattr(job_progress, "_remote_active", lambda: True)
    monkeypatch.setattr(job_progress, "_log_delivery", Mock())
    push = Mock(return_value=True)
    send = Mock()
    monkeypatch.setattr(job_progress, "_remote_push", push)
    monkeypatch.setattr(job_progress, "_telegram_send", send)
    monkeypatch.setattr(job_progress, "_schedule", job_progress.flush)
    monkeypatch.setattr("distr.core.telegram_run_record.has_run_notice", lambda keys: False)
    job_progress.reset_for_tests()
    try:
        chat_turns.start_tool(root_id, "execute_code", title="Private file details")
        push.assert_not_called()
        dispatcher = EventHandlerMixin()
        dispatcher._dispatch_agent_event(*events.get_nowait())
        status = push.call_args.args[0]
        assert status["topic"] == "job_status"
        assert status["job"] == f"remote-turn:{root_id}:{turn_id}"
        assert status["latest"] == "Working on your request."
        assert "Private file details" not in json.dumps(status)

        failure = chat_turns.terminal_turn(root_id, "turn_failed", summary="Synthetic stop")
        dispatcher._dispatch_agent_event(*events.get_nowait())
        assert events.empty()
        assert push.call_args.args[0]["state"] == "failed"
        assert failure["status"] == "failed"
        send.assert_not_called()
    finally:
        job_progress.reset_for_tests()


def test_active_turn_row_identity_is_resolved_for_root_and_child(monkeypatch):
    _, factory = _factory()
    root_id, turn_id = _chat(factory)
    monkeypatch.setattr(chat_turns, "get_session", lambda: _ctx(factory))

    assert chat_turns.resolve_active_chat_turn_row_id(root_id) == turn_id
    assert chat_turns.resolve_active_chat_turn_row_id(turn_id) == turn_id


def test_assistant_persistence_returns_exact_row_after_active_pointer_is_cleared(monkeypatch):
    _, factory = _factory()
    root_id, turn_id = _chat(factory)
    monkeypatch.setattr(chat_manager_module, "get_session", lambda: factory())
    monkeypatch.setattr(chat_manager_module, "record_chat_audit_event", lambda **kwargs: None)
    monkeypatch.setattr(chat_turns, "get_session", lambda: _ctx(factory))
    monkeypatch.setattr(chat_turns, "_broadcast", lambda payload: None)
    manager = ChatManagerCore()
    manager.chat_histories[root_id] = [{"role": "user", "content": "Please inspect this"}]
    manager.emit = lambda *args, **kwargs: None

    persisted_row_id = manager.add_assistant_message(root_id, "Done.")

    assert persisted_row_id == turn_id
    assert chat_turns.resolve_active_chat_turn_row_id(root_id) is None


def test_assistant_persistence_stays_bound_to_originating_turn(monkeypatch):
    _, factory = _factory()
    root_id, first_turn_id = _chat(factory)
    with factory() as session:
        root = session.get(Chat, root_id)
        second = Chat(parent_id=root_id, input="A newer request", response="")
        session.add(second)
        session.flush()
        second_turn_id = int(second.id)
        root.params = f'{{"active_turn_chat_row_id": {second_turn_id}}}'
        session.commit()
    monkeypatch.setattr(chat_manager_module, "get_session", lambda: factory())
    monkeypatch.setattr(chat_manager_module, "record_chat_audit_event", lambda **kwargs: None)
    monkeypatch.setattr(chat_turns, "get_session", lambda: _ctx(factory))
    monkeypatch.setattr(chat_turns, "_broadcast", lambda payload: None)
    manager = ChatManagerCore()
    manager.chat_histories[root_id] = [{"role": "user", "content": "Please inspect this"}]
    manager.emit = lambda *args, **kwargs: None
    chat_manager_module.bind_active_chat_turn(root_id, first_turn_id)

    persisted_row_id = manager.add_assistant_message(root_id, "First turn answer")

    assert persisted_row_id == first_turn_id
    with factory() as session:
        assert session.get(Chat, first_turn_id).response == "First turn answer"
        assert session.get(Chat, second_turn_id).response == ""
        assert str(second_turn_id) in str(session.get(Chat, root_id).params)


def test_identical_telegram_requests_keep_separate_turn_provenance(monkeypatch, tmp_path):
    from distr.core.integrations.bus import IntegrationMessageBus

    _, factory = _factory()
    root_id, _ = _chat(factory)
    monkeypatch.setattr(chat_manager_module, "get_session", factory)
    monkeypatch.setattr(chat_manager_module, "record_chat_audit_event", lambda **kwargs: None)
    monkeypatch.setattr(chat_turns, "get_session", lambda: _ctx(factory))
    monkeypatch.setattr(chat_turns, "_broadcast", lambda payload: None)
    manager = ChatManagerCore()
    manager.chat_histories[root_id] = []
    manager.emit = lambda *args, **kwargs: None
    bus = IntegrationMessageBus(mapping_path=tmp_path / "mapping.json")
    monkeypatch.setattr(bus, "_with_recent_reply_context", lambda text, *args, **kwargs: text)
    bus.set_chat_id_provider(lambda: root_id)
    saved = []

    def persist(text, is_telegram, image, metadata):
        assert is_telegram and metadata["chat_id"] == root_id
        token = chat_manager_module.activate_work_intake_context("", telegram_source=metadata["telegram_source"])
        try:
            saved.append(manager.add_user_message(root_id, text, source_platform="telegram"))
        finally:
            chat_manager_module.reset_work_intake_context(token)

    bus.set_text_sink(persist)
    for message_id in ("201", "201", "202"):
        assert bus.deliver_telegram_user_input(
            text="What does that mean?", telegram_chat_id=77, telegram_source={
                "thread_id": "77", "batch_id": message_id, "message_ids": [message_id],
                "intake_uid": "fixture-" + message_id,
            },
        )
    assert len(saved) == 3 and saved[0] == saved[1] and saved[1] != saved[2]
    with factory() as session:
        for turn_id, message_id in ((saved[0], "201"), (saved[2], "202")):
            params = json.loads(session.get(Chat, turn_id).params)
            assert params["telegram_source"]["message_ids"] == [message_id]
            assert params["telegram_source"]["intake_uid"] == "fixture-" + message_id


def test_saved_surface_exchanges_are_scoped_to_the_current_conversation(monkeypatch):
    _, factory = _factory()
    root_id, _ = _chat(factory)
    other_root_id, _ = _chat(factory)
    monkeypatch.setattr(chat_manager_module, "get_session", factory)
    with factory() as session:
        def add(chat_id, surface, reply, **kwargs):
            session.add(Chat(parent_id=chat_id, input="A question", response=reply,
                             params=json.dumps({"source_platform": surface}), **kwargs))

        add(root_id, "telegram", "Telegram answer")
        add(root_id, "remote", "Remote answer")
        add(root_id, "telegram", "Hidden answer", is_hidden=True)
        add(other_root_id, "telegram", "Unrelated answer")
        session.commit()

    manager = ChatManagerCore()
    assert manager.recent_surface_exchanges(root_id, "telegram") == [
        {"request": "A question", "reply": "Telegram answer"},
    ]
    assert manager.recent_surface_exchanges(root_id, "remote") == [
        {"request": "A question", "reply": "Remote answer"},
    ]


def test_redaction_and_bounded_metadata(monkeypatch):
    _, factory = _factory()
    root_id, turn_id = _chat(factory)
    monkeypatch.setattr(chat_turns, "get_session", lambda: _ctx(factory))
    monkeypatch.setattr(chat_turns, "_broadcast", lambda payload: None)

    event = chat_turns.create_event(
        root_id,
        "tool_started",
        turn_id=turn_id,
        title="Calling API",
        detail="Authorization: Bearer abcdefghijklmnop /Users/paul/private/file.txt",
        metadata={
            "api_key": "sk-super-secret-value",
            "arguments": {"password": "hunter2"},
            "safe": "/tmp/output.json",
        },
    )
    serialized = str(event)
    assert "abcdefghijklmnop" not in serialized
    assert "sk-super-secret-value" not in serialized
    assert "hunter2" not in serialized
    assert "/Users/paul" not in serialized
    assert "/tmp/output.json" not in serialized
    assert "[redacted]" in serialized


def test_steer_endpoint_persists_guidance_without_cancelling(monkeypatch):
    _, factory = _factory()
    root_id, turn_id = _chat(factory)
    monkeypatch.setattr(chat_turns, "get_session", lambda: _ctx(factory))
    monkeypatch.setattr(chat_turns, "_broadcast", lambda payload: None)
    monkeypatch.setattr(chat_routes, "get_session", lambda: _ctx(factory))
    chat_turns.ensure_turn_started(root_id, turn_id)

    app = FastAPI()
    app.include_router(chat_routes.create_routes(Path(__file__).parent), prefix="/api")
    response = TestClient(app).post(
        f"/api/chats/{root_id}/turns/{turn_id}/steer",
        json={"message": "Keep the final answer concise."},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["accepted"] is True
    assert payload["event"]["event_type"] == "turn_steered"
    assert payload["event"]["status"] == "completed"
    pending = chat_turns.pending_steering(root_id, turn_id)
    assert [item["summary"] for item in pending] == ["Keep the final answer concise."]


def test_chat_cancel_only_dispatches_for_an_active_turn(monkeypatch):
    from distr.core import signals

    _, factory = _factory()
    root_id, turn_id = _chat(factory)
    idle_id, idle_turn_id = _chat(factory)
    monkeypatch.setattr(chat_turns, "get_session", lambda: _ctx(factory))
    monkeypatch.setattr(chat_turns, "_broadcast", lambda payload: None)
    monkeypatch.setattr(chat_routes, "get_session", lambda: _ctx(factory))
    chat_turns.complete_turn(idle_id, turn_id=idle_turn_id)
    chat_turns.ensure_turn_started(root_id, turn_id)
    scoped_interrupt = Mock()
    global_interrupt = Mock()
    monkeypatch.setattr(
        signals,
        "signal_manager",
        SimpleNamespace(
            chat_cancel_requested=scoped_interrupt,
            interrupt_tts=global_interrupt,
        ),
    )

    app = FastAPI()
    app.include_router(chat_routes.create_routes(Path(__file__).parent), prefix="/api")
    with TestClient(app) as client:
        assert client.post(f"/api/chats/{idle_id}/cancel").status_code == 200
        global_interrupt.emit.assert_not_called()
        scoped_interrupt.emit.assert_not_called()
        assert chat_turns.latest_active_turn_id(root_id) == turn_id

        assert client.post(f"/api/chats/{root_id}/cancel?turn_id={idle_turn_id}").status_code == 200
        assert chat_turns.latest_active_turn_id(root_id) == turn_id
        scoped_interrupt.emit.assert_not_called()
        assert client.post(f"/api/chats/{root_id}/cancel?turn_id={turn_id}").status_code == 200
        assert client.post(f"/api/chats/{root_id}/cancel").status_code == 200
        scoped_interrupt.emit.assert_called_once_with(root_id, turn_id)
        global_interrupt.emit.assert_not_called()
        assert chat_turns.get_turns(root_id)["turns"][-1]["status"] == "cancelled"

        assert client.post("/api/tts/stop").status_code == 200
        global_interrupt.emit.assert_called_once_with()


def test_get_chat_turns_are_durable_not_params_json(monkeypatch):
    _, factory = _factory()
    root_id, turn_id = _chat(factory)
    monkeypatch.setattr(chat_turns, "get_session", lambda: _ctx(factory))
    monkeypatch.setattr(chat_turns, "_broadcast", lambda payload: None)
    chat_turns.ensure_turn_started(root_id, turn_id)
    event_id, _, _ = chat_turns.start_tool(root_id, "execute_code")

    with factory() as session:
        assert session.query(ChatTurnEvent).count() == 3
        root = session.get(Chat, root_id)
        assert "tool_events" not in (root.params or "")
    assert chat_turns.get_turns(root_id)["active_turn"]["last_sequence"] == 3
    assert event_id


def test_ten_tool_rounds_share_one_ack_and_one_terminal_state(monkeypatch):
    _, factory = _factory()
    root_id, turn_id = _chat(factory)
    monkeypatch.setattr(chat_turns, "get_session", lambda: _ctx(factory))
    monkeypatch.setattr(chat_turns, "_broadcast", lambda payload: None)

    event_ids = []
    for index in range(10):
        event_id, _, _ = chat_turns.start_tool(root_id, f"tool_{index}")
        event_ids.append(event_id)
        chat_turns.finish_tool(
            event_id,
            success=True,
            summary=f"Round {index + 1} complete",
        )

    before_terminal = chat_turns.get_turns(root_id)["active_turn"]
    assert len({event_id for event_id in event_ids if event_id}) == 10
    assert len([e for e in before_terminal["events"] if e["event_type"] == "acknowledgment"]) == 1
    assert len([e for e in before_terminal["events"] if e["event_type"] == "tool_completed"]) == 10
    assert [e["sequence"] for e in before_terminal["events"]] == list(range(1, 13))

    failed = chat_turns.terminal_turn(root_id, "turn_failed", summary="The provider timed out")
    late_completion = chat_turns.complete_turn(root_id, turn_id=turn_id, display_text="Late answer")
    assert failed["event_type"] == "turn_failed"
    assert late_completion["event_id"] == failed["event_id"]
    assert chat_turns.get_turns(root_id)["active_turn"] is None


def test_pending_steering_is_injected_once_at_safe_boundary(monkeypatch):
    _, factory = _factory()
    root_id, turn_id = _chat(factory)
    monkeypatch.setattr(chat_turns, "get_session", lambda: _ctx(factory))
    monkeypatch.setattr(chat_turns, "_broadcast", lambda payload: None)
    chat_turns.ensure_turn_started(root_id, turn_id)
    chat_turns.steer_turn(root_id, turn_id, "Focus on the regression and keep the answer concise.")

    service = type("Service", (), {"_messages": []})()
    first = chat_turns.apply_pending_steering_to_messages(service, root_id)
    second = chat_turns.apply_pending_steering_to_messages(service, root_id)

    assert "Focus on the regression" in first
    assert second == ""
    assert len(service._messages) == 1
    assert chat_turns.pending_steering(root_id, turn_id) == []


def test_late_workflow_completion_leaves_newer_turn_active(monkeypatch):
    import json
    from unittest.mock import Mock
    from distr.core.workflow.dispatcher import _finalize_development_chat_turn

    engine, factory = _factory()
    root_id, launch_turn = _chat(factory)
    with factory.begin() as session:
        later = Chat(parent_id=root_id, input="A separate request", response="")
        session.add(later)
        session.flush()
        newer_turn = later.id
        session.get(Chat, root_id).params = json.dumps({"active_turn_chat_row_id": newer_turn})
    monkeypatch.setattr(chat_turns, "get_session", lambda: _ctx(factory))
    monkeypatch.setattr(chat_turns, "_broadcast", lambda payload: None)
    monkeypatch.setattr("distr.core.chat.record_chat_audit_event", Mock())
    chat_turns.ensure_turn_started(root_id, launch_turn)
    chat_turns.ensure_turn_started(root_id, newer_turn)

    for _ in range(2):
        _finalize_development_chat_turn(root_id, "completed", {"success": True}, turn_id=launch_turn)

    state = chat_turns.get_turns(root_id)
    assert state["active_turn"]["turn_id"] == newer_turn
    assert {turn["turn_id"]: turn["status"] for turn in state["turns"]} == {
        launch_turn: "completed", newer_turn: "running"
    }
    with factory() as session:
        assert session.query(Chat).filter_by(parent_id=root_id, input=None).filter(Chat.response.is_not(None)).count() == 1
    engine.dispose()
