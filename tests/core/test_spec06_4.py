import contextlib
import json
from queue import Queue
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from distr.core.db import Base, Chat
from distr.core.db.kanban import KanbanTicket, KanbanBoard, KanbanLane
from distr.core.workflow import development_control, development_threads, work_dispatch
from distr.core.agent import command_handler
from distr.app.events import EventHandlerMixin


@pytest.fixture
def isolated(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    @contextlib.contextmanager
    def session():
        with factory() as db:
            yield db
            db.commit()
    monkeypatch.setattr("distr.core.db.get_session", session)
    monkeypatch.setattr(development_threads, "get_session", session)
    with session() as db:
        chat = Chat(title="Original conversation")
        db.add(chat)
        db.flush()
        chat_id = chat.id
    yield session, chat_id
    engine.dispose()


@pytest.mark.parametrize("reject", [False, True])
def test_remote_development_routed_or_visible_error(isolated, monkeypatch, reject):
    session, chat_id = isolated
    monkeypatch.setattr(development_threads, "is_development_thread", lambda db, chat: True)
    enqueue = Mock(side_effect=ValueError("Rejected") if reject else None, return_value={"id": 901})
    monkeypatch.setattr(development_control, "enqueue_command", enqueue)
    monkeypatch.setattr(development_control, "dispatch_command", lambda command_id: {"dispatched": True})
    agent = SimpleNamespace(event_queue=Queue(), logger=Mock())
    command_handler._cmd_process_text_input(agent, {"chat_id": chat_id, "text": "Apply this instruction", "external_surface": "remote", "external_request_id": "test-request"})
    event, payload = agent.event_queue.get_nowait()
    assert event == "input_delivery_result"
    assert bool(payload["error"]) == reject
    app = SimpleNamespace(telegram_manager=Mock())
    EventHandlerMixin._dispatch_agent_event(app, event, payload)
    message = app.telegram_manager._send_websocket_message.call_args.args[0]
    assert message["type"] == "remote_agent_response"
    assert message["data"]["text"]
    assert message["request_id"] == "test-request"


def test_ticket_workflow_preserves_normal_conversation(isolated, monkeypatch):
    session, chat_id = isolated
    with session() as db:
        board = KanbanBoard(name="Scratch board")
        db.add(board)
        db.flush()
        lane = KanbanLane(board_id=board.id, name="Backlog")
        db.add(lane)
        db.flush()
        ticket = KanbanTicket(title="Separate work", lane_id=lane.id, source_chat_id=chat_id,
                              context_notes=json.dumps({"source_request": {
                                  "source_request_quote": "Run the separate work ticket.",
                                  "source_turn_id": "conversation-fixture-turn",
                              }}))
        db.add(ticket)
        db.flush()
        ticket_id = ticket.id
    scope = dict(title="Separate work", project_id=None, board_id=None, board_provider=None, board_key=None, board_ticket_key=None, board_ticket_title=None, board_ticket_lane=None)
    monkeypatch.setattr(work_dispatch, "_resolve_scope", lambda **kw: scope)
    monkeypatch.setattr("distr.core.workflow.service.start_workflow_run", lambda *a, **kw: {"run_id": 901, "status": "running"})
    monkeypatch.setattr(development_control, "resume_thread_time", lambda *a, **kw: None)
    monkeypatch.setattr("distr.core.incoming.media.sync_thread_files_safely", lambda *a: None)
    result = work_dispatch.dispatch_work_item(workflow_id=901, ticket_id=ticket_id, _session_provider=session)
    assert result["chat_id"] != chat_id
    with session() as db:
        assert not development_threads.is_development_thread(db, chat_id)
        assert development_threads.is_development_thread(db, result["chat_id"])
        assert db.get(Chat, chat_id).title == "Original conversation"
        assert db.get(KanbanTicket, ticket_id).source_chat_id == chat_id


def test_invalid_target_returns_visible_error():
    agent = SimpleNamespace(event_queue=Queue(), logger=Mock())
    command_handler._cmd_process_text_input(agent, {"chat_id": "invalid", "text": "Instruction", "external_surface": "remote"})
    event, payload = agent.event_queue.get_nowait()
    assert event == "input_delivery_result" and payload["error"]


def test_main_chat_mark_refused_and_title_unchanged(isolated):
    session, chat_id = isolated
    with pytest.raises(development_threads.DevelopmentThreadConflict, match="main conversation"):
        development_threads.mark_development_thread(chat_id, _session_provider=session)
    with session() as db:
        ticket = KanbanTicket(id=987, title="Ticket title", source_chat_id=chat_id)
        assert development_threads.synchronize_linked_ticket_title(db, ticket) is None
        assert db.get(Chat, chat_id).title == "Original conversation"
        assert not development_threads.is_development_thread(db, db.get(Chat, chat_id))


def test_spawn_never_uses_current_chat():
    from pathlib import Path
    import ast
    tree = ast.parse(Path("distr/core/workflow/spawn_workflow.py").read_text())
    assert not any(isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "get_current_chat" for node in ast.walk(tree))
