import contextlib
import json
import secrets
import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from distr.core.db import Base, Chat, ChatTurnEvent
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket, ProjectExecutionEvent, ProjectExecutionSession
from distr.core.db.time import utc_now_naive
from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun, AutoWorkflowStep, AutoWorkflowStepResult, DevelopmentWorkItem
from distr.core.workflow import dispatcher, run_control, thread_lifecycle
from distr.gui.web.routes.development import threads, workflow_execution
from distr.gui.web.security import INTERNAL_AUTH_HEADER


@pytest.fixture
def operator_app(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'operator-lifecycle.sqlite'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)

    @contextlib.contextmanager
    def session():
        with factory() as db:
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

    for module in (dispatcher, run_control, thread_lifecycle):
        monkeypatch.setattr(module, "get_session", session)
    token = secrets.token_urlsafe()
    monkeypatch.setattr("distr.gui.web.security.get_internal_api_token", lambda: token)
    router = APIRouter()
    threads.register_routes(router, None)
    workflow_execution.register_routes(router, None)
    app = FastAPI()
    app.include_router(router)
    with session() as db:
        chat = Chat(title="Scratch thread")
        board = KanbanBoard(name="Scratch board")
        db.add(board)
        db.flush()
        lane = KanbanLane(board_id=board.id, name="In Progress", position=0)
        db.add(lane)
        db.flush()
        ticket = KanbanTicket(title="Scratch ticket", lane_id=lane.id)
        workflow = AutoWorkflow(name="Scratch workflow")
        db.add_all([chat, workflow, ticket])
        db.flush()
        turn = Chat(parent_id=chat.id)
        db.add(turn)
        db.flush()
        step = AutoWorkflowStep(workflow_id=workflow.id, name="Checkpoint", position=1, action_type="tool", status="queued")
        db.add(step)
        db.flush()
        run = AutoWorkflowRun(
            workflow_id=workflow.id, chat_id=chat.id, ticket_id=ticket.id, board_id=board.id, status="running",
            current_step_id=step.id, run_data=json.dumps({"development_turn_id": turn.id}),
        )
        db.add_all([run, DevelopmentWorkItem(chat_id=chat.id, identity_key="scratch")])
        db.flush()
        ids = (chat.id, turn.id, ticket.id, workflow.id, run.id, step.id)
    with TestClient(app) as client:
        yield client, {INTERNAL_AUTH_HEADER: token}, session, ids
    engine.dispose()


@pytest.mark.parametrize("state", ["stale", "wedged_tool", "run_cap"])
@pytest.mark.parametrize("channel", ["remote", "telegram", None])
def test_watchdog_stop_keeps_report_and_board_visible(operator_app, monkeypatch, state, channel):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from distr.core.kanban import project_execution

    _, _, session, (chat_id, turn_id, ticket_id, _, _, _) = operator_app
    monkeypatch.setattr(project_execution, "get_session", session)
    monkeypatch.setattr(project_execution, "ensure_project_execution_tables", lambda: None)
    telegram, board = Mock(return_value=channel == "telegram"), Mock()
    monkeypatch.setattr("distr.core.kanban.realtime.publish_kanban_changed", board)
    monkeypatch.setattr("distr.core.kanban.ticket_workflow_engagement._telegram_manager_from_app",
                        lambda: SimpleNamespace(telegram_user_id=123, send_to_telegram=telegram))
    monkeypatch.setattr("distr.core.notification_routing.choose_notification_route",
                        lambda **kwargs: SimpleNamespace(surface="remote"))
    monkeypatch.setattr("distr.core.integrations.telegram.remote_tts_delivery.enqueue_remote_tts_delivery",
                        remote := Mock(return_value=channel == "remote"))
    monkeypatch.setattr("distr.core.orchestration_events.emit_orchestration_event", feed := Mock())
    with session() as db:
        row = ProjectExecutionSession(
            project_id=1, ticket_id=ticket_id, origin="development", status="running",
            input_packet=json.dumps({"chat_id": chat_id, "turn_id": turn_id}),
        )
        db.add(row)
        db.flush()
        session_id = row.id
    watchdog = {
        "run_status": state, "elapsed_seconds": 323, "round_count": {"used": None, "max": 40},
        "last_tool": {"name": "shell", "arguments": {"Authorization": "plain-fixture"}},
        "last_file": {"path": "scratch.txt", "mtime_ns": 10},
        "last_test": {"name": "pytest", "status": "failed", "timestamp": "now"},
    }
    for _ in range(2):
        project_execution.complete_execution_session(
            session_id, success=False, status="failed", error="GET https://example.invalid/?signature=plain-fixture",
            output_packet={"diagnostics": {"incomplete_report": watchdog}},
        )
    remote.assert_called_once()
    assert telegram.call_count == (channel != "remote")
    board.assert_called_once()
    with session() as db:
        ticket = db.get(KanbanTicket, ticket_id)
        row = db.get(ProjectExecutionSession, session_id)
        assert ticket.workflow_status == row.status == "failed"
        report = json.loads(row.output_packet)["incomplete_report"]
        assert report["outcome"] == "INCOMPLETE"
        assert report["state"] == state
        assert report["elapsed_seconds"] == 323
        assert report["last_file"]["path"] == "scratch.txt"
        assert report["last_test"]["status"] == "failed"
        assert report["delivery"]["channel"] == channel
        assert report["delivery"]["state"] == ("queued" if channel else "unrouted")
        assert "plain-fixture" not in row.output_packet
        assert "plain-fixture" not in repr(feed.call_args_list)
    if channel is None:
        assert report["delivery"]["failures"] == ["remote unavailable", "Telegram did not accept the notice"]
    elif channel == "telegram":
        from distr.core.integrations.telegram.manager import TelegramWebSocketManager

        receiver = SimpleNamespace(_mark_socket_heartbeat_seen=lambda: None)
        token = telegram.call_args.kwargs["interaction_token"]
        assert token == report["delivery"]["receipt_id"]
        receipt = {"type": "message_sent", "client_message_id": token, "chat_id": 456, "telegram_message_id": 78}
        TelegramWebSocketManager._on_message(receiver, json.dumps(receipt))
        with session() as db:
            queued = json.loads(db.get(ProjectExecutionSession, session_id).output_packet)["incomplete_report"]
            assert queued["delivery"]["state"] == "queued"
        TelegramWebSocketManager._on_message(receiver, json.dumps({**receipt, "chat_id": 123}))
        TelegramWebSocketManager._on_message(receiver, json.dumps({"type": "error", "client_message_id": token}))
        with session() as db:
            delivered = json.loads(db.get(ProjectExecutionSession, session_id).output_packet)["incomplete_report"]
            assert delivered["delivery"]["state"] == "delivered"
            assert delivered["delivery"]["telegram_message_id"] == 78
            assert db.get(KanbanTicket, ticket_id).workflow_status == "failed"


def test_workflow_stop_uses_worker_evidence_and_records_routing(operator_app, monkeypatch):
    _, _, session, (_, _, ticket_id, _, run_id, step_id) = operator_app
    delivery = {"channel": None, "state": "unrouted", "failures": ["presence routing failed"]}
    monkeypatch.setattr(run_control, "_route_stop_notice", lambda message, **kwargs: delivery)
    monkeypatch.setattr("distr.core.kanban.realtime.publish_kanban_changed", lambda **kwargs: None)
    monkeypatch.setattr("distr.core.orchestration_events.emit_orchestration_event", lambda **kwargs: None)
    with session() as db:
        run = db.get(AutoWorkflowRun, run_id)
        run.status = "failed"
        run.completed_at = utc_now_naive()
        worker = ProjectExecutionSession(project_id=1, run_id=run_id, step_id=step_id, status="failed")
        db.add(worker)
        db.flush()
        db.add(ProjectExecutionEvent(
            session_id=worker.id, event_type="backend_run_incomplete", status="failed",
            payload=json.dumps({
                "run_status": "wedged_tool", "last_tool": {"name": "shell", "duration_seconds": 1800},
                "last_file": {"path": "changed.txt"}, "last_test": {"name": "pytest", "status": "passed"},
            }),
        ))
    run_control.finalize_run_control(run_id, "failed")
    with session() as db:
        report = json.loads(db.get(AutoWorkflowRun, run_id).run_data)["incomplete_report"]
        assert report["state"] == "wedged_tool"
        assert report["last_tool"]["duration_seconds"] == 1800
        assert report["last_file"]["path"] == "changed.txt"
        assert report["delivery"] == delivery
        assert db.get(KanbanTicket, ticket_id).workflow_status == "failed"


@pytest.mark.parametrize("state", ["interrupted", "cancelled"])
def test_standalone_crash_and_cancel_save_visible_stop(operator_app, monkeypatch, state):
    from distr.core.kanban import project_execution

    _, _, session, (chat_id, turn_id, ticket_id, _, run_id, _) = operator_app
    monkeypatch.setattr(project_execution, "get_session", session)
    monkeypatch.setattr(project_execution, "ensure_project_execution_tables", lambda: None)
    notices = []

    def fail_delivery(message, **kwargs):
        notices.append(message)
        return {"channel": None, "state": "unrouted", "failures": ["Telegram send failed"]}

    monkeypatch.setattr(run_control, "_route_stop_notice", fail_delivery)
    monkeypatch.setattr("distr.core.kanban.realtime.publish_kanban_changed", lambda **kwargs: None)
    monkeypatch.setattr("distr.core.orchestration_events.emit_orchestration_event", lambda **kwargs: None)
    with session() as db:
        db.get(AutoWorkflowRun, run_id).status = "completed"
        ticket = db.get(KanbanTicket, ticket_id)
        ticket.workflow_status = "running"
        row = ProjectExecutionSession(
            project_id=1, ticket_id=ticket_id, route_type="native_turn", origin="development", status="running",
            input_packet=json.dumps({"chat_id": chat_id, "turn_id": turn_id}),
        )
        db.add(row)
        db.flush()
        session_id = row.id
    for _ in range(2):
        if state == "interrupted":
            dispatcher._cleanup_orphaned_runs_on_startup()
        else:
            project_execution.cancel_execution_session(session_id, reason="Stop on request")
    assert len(notices) == 1
    assert f"INCOMPLETE ({state})" in notices[0]
    with session() as db:
        row = db.get(ProjectExecutionSession, session_id)
        assert row.status == db.get(KanbanTicket, ticket_id).workflow_status == state
        report = json.loads(row.output_packet)["incomplete_report"]
        assert report["outcome"] == "INCOMPLETE"
        assert report["delivery"]["failures"] == ["Telegram send failed"]


def test_relay_error_marks_workflow_notice_failed_without_erasing_board_evidence(operator_app, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from distr.core.integrations.telegram.manager import TelegramWebSocketManager

    _, _, session, (_, _, ticket_id, _, run_id, _) = operator_app
    sender = Mock(return_value=True)
    monkeypatch.setattr("distr.core.kanban.ticket_workflow_engagement._telegram_manager_from_app",
                        lambda: SimpleNamespace(telegram_user_id=123, send_to_telegram=sender))
    monkeypatch.setattr("distr.core.notification_routing.choose_notification_route", lambda **kwargs: None)
    monkeypatch.setattr("distr.core.kanban.realtime.publish_kanban_changed", lambda **kwargs: None)
    monkeypatch.setattr("distr.core.orchestration_events.emit_orchestration_event", lambda **kwargs: None)
    with session() as db:
        db.get(AutoWorkflowRun, run_id).status = "failed"
    run_control.finalize_run_control(run_id, "failed")
    receiver = SimpleNamespace(_mark_socket_heartbeat_seen=lambda: None)
    token = sender.call_args.kwargs["interaction_token"]
    TelegramWebSocketManager._on_message(receiver, json.dumps({
        "type": "error", "client_message_id": token, "message": "Avoid reporting raw transport errors",
    }))
    with session() as db:
        report = json.loads(db.get(AutoWorkflowRun, run_id).run_data)["incomplete_report"]
        assert report["delivery"]["state"] == "failed"
        assert report["delivery"]["failures"] == [
            "no active presence route", "Telegram relay reported a delivery failure",
        ]
        assert report["outcome"] == "INCOMPLETE"
        assert db.get(KanbanTicket, ticket_id).workflow_status == "failed"


def test_direct_ticket_moves_only_after_worker_activity_and_advancing_timer(operator_app, monkeypatch):
    from datetime import timedelta

    from distr.core.kanban import project_execution
    from distr.core.kanban.lane_history import list_lane_history

    _, _, session, (chat_id, turn_id, ticket_id, _, _, _) = operator_app
    monkeypatch.setattr(project_execution, "get_session", session)
    monkeypatch.setattr(project_execution, "ensure_project_execution_tables", lambda: None)
    monkeypatch.setattr("distr.core.orchestration_events.emit_orchestration_event", lambda **kwargs: None)
    with session() as db:
        ticket = db.get(KanbanTicket, ticket_id)
        backlog = KanbanLane(board_id=ticket.lane.board_id, name="Backlog", position=2)
        db.add(backlog)
        db.flush()
        ticket.lane_id = backlog.id
        item = db.query(DevelopmentWorkItem).filter_by(chat_id=chat_id).one()
        item.project_id = 1
        item.local_ticket_id = ticket_id
        worker = ProjectExecutionSession(
            project_id=1, ticket_id=ticket_id, origin="development", status="queued",
            input_packet=json.dumps({"chat_id": chat_id, "turn_id": turn_id}),
        )
        db.add(worker)
        db.flush()
        worker_id = worker.id
    project_execution.append_execution_event(worker_id, "tool_execution_start", status="running")
    with session() as db:
        assert db.get(KanbanTicket, ticket_id).lane.name == "Backlog"
        item = db.query(DevelopmentWorkItem).filter_by(chat_id=chat_id).one()
        item.time_paused = False
        item.time_started_at = utc_now_naive() - timedelta(seconds=2)
    project_execution.append_execution_event(worker_id, "executor_start", status="running")
    with session() as db:
        assert db.get(KanbanTicket, ticket_id).lane.name == "Backlog"
    project_execution.append_execution_event(worker_id, "turn_start", status="running")
    project_execution.append_execution_event(worker_id, "message_start", status="running")
    with session() as db:
        assert db.get(KanbanTicket, ticket_id).lane.name == "In Progress"
        history = list_lane_history(db, ticket_id)
        assert len(history) == 1
        assert "worker started and its timer is running" in history[0]["reason"]
