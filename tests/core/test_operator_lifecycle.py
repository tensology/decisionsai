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
    monkeypatch.setenv("DECISIONS_EVIDENCE_DIR", str(tmp_path / "evidence"))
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
        ticket = KanbanTicket(title="Inspect scratch state", lane_id=lane.id,
                              context_notes=json.dumps({"contract": {"read_only": True}, "run_contract": {"read_only": True}}))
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


def test_pause_resume_and_finish_clear_active(operator_app, monkeypatch):
    client, headers, session, (chat_id, turn_id, ticket_id, workflow_id, run_id, step_id) = operator_app
    route = f"/workflows/{workflow_id}/runs/{run_id}/control"
    thread = f"/workflows/studio/tasks/{chat_id}/lifecycle"
    notices = []
    monkeypatch.setattr(run_control, "publish_incomplete", lambda report: notices.append(report))
    assert client.post(thread, headers=headers, json={"action": "active", "reason": "Started the scratch run"}).json()["state"] == "active"
    assert client.post(route, headers=headers, json={"action": "pause", "reason": "Read the checkpoint"}).json()["status"] == "pause_requested"
    assert client.get(route, headers=headers).json()["status"] == "running"
    with session() as db:
        db.add(AutoWorkflowStepResult(step_id=step_id, run_id=run_id, status="passed"))
        for sequence, name, meta in [
            (1, "File edit", {"tool_name": "apply_patch", "files": ["scratch.txt"]}),
            (2, "Test command", {"tool_name": "run_command", "command": "pytest", "exit_code": 0}),
        ]:
            db.add(ChatTurnEvent(chat_id=chat_id, turn_id=turn_id, sequence=sequence,
                                event_id=f"scratch-{sequence}", event_type="tool_completed",
                                status="completed", title=name, summary="", detail="", metadata_json=json.dumps(meta)))
    paused = dispatcher.StepDispatcher().run_in_workflow(step_id, run_id)
    assert paused["status"] == "paused"
    report = paused["report"]
    assert report["outcome"] == "INCOMPLETE"
    assert report["checkpoint_step_id"] == step_id
    assert report["last_file"]["path"] == "scratch.txt"
    assert report["last_tool"]["name"] == "run_command"
    assert "arguments" in report["last_tool"] and "started_at" in report["last_tool"]
    assert report["last_test"]["status"] == "completed"
    assert report["last_test"]["name"] == "pytest" and report["last_test"]["timestamp"]
    assert report["elapsed_seconds"] >= 0
    assert notices == [report]
    with session() as db:
        assert db.get(KanbanTicket, ticket_id).workflow_status == "paused"

    calls = []

    def complete_scratch_work(resumed_run_id, resumed_step_id):
        calls.append((resumed_run_id, resumed_step_id))
        with session() as db:
            run = db.get(AutoWorkflowRun, resumed_run_id)
            run.status = "completed"
            run.completed_at = utc_now_naive()
        thread_lifecycle.sweep_thread_states()

    monkeypatch.setattr(dispatcher, "_dispatch_workflow_step", complete_scratch_work)
    result = client.post(route, headers=headers, json={"action": "resume", "reason": "Checkpoint reviewed"}).json()
    assert calls == [(run_id, step_id)]
    assert result["status"] == "completed"
    assert [entry["action"] for entry in result["audit"]] == ["pause_requested", "paused", "resumed"]
    assert client.get(thread, headers=headers).json()["state"] == "idle"


def test_clear_requires_confirmation_and_preserves_failed_turn(operator_app):
    client, headers, session, (chat_id, turn_id, _, _, run_id, _) = operator_app
    route = f"/workflows/studio/tasks/{chat_id}/lifecycle"
    with session() as db:
        db.get(AutoWorkflowRun, run_id).status = "failed"
        root = db.get(Chat, chat_id)
        root.params = json.dumps({
            "active_turn_chat_row_id": turn_id,
            "development": {"execution": {"status": "running", "turn_id": turn_id}},
        })
        db.add(ChatTurnEvent(chat_id=chat_id, turn_id=turn_id, sequence=1, event_id="failed",
                            event_type="turn_failed", status="failed", title="Request failed",
                            summary="", detail="", metadata_json="{}"))
    request = {"action": "idle", "reason": "Clear confirmed stale flag"}
    assert client.post(route, headers=headers, json=request).status_code == 409
    assert client.post(route, json={**request, "confirmed": True}).status_code == 401
    result = client.post(route, headers=headers, json={**request, "confirmed": True}).json()
    assert result["state"] == "idle"
    assert result["audit_entry"]["actor"] == "local operator"
    assert result["audit_entry"]["reason"] == request["reason"]
    with session() as db:
        params = json.loads(db.get(Chat, chat_id).params)
        assert "active_turn_chat_row_id" not in params
        assert params["development"]["execution"]["status"] == "failed"
        assert db.query(ChatTurnEvent).filter_by(event_type="turn_failed").count() == 1


def test_cancel_and_crash_save_incomplete_reports(operator_app, monkeypatch):
    client, headers, session, (_, _, ticket_id, workflow_id, run_id, _) = operator_app
    route = f"/workflows/{workflow_id}/runs/{run_id}/control"
    delivered = []
    monkeypatch.setattr(run_control, "publish_incomplete", lambda report: delivered.append(report))
    monkeypatch.setattr(dispatcher, "record_workflow_chat_event", lambda *args, **kwargs: None)
    monkeypatch.setattr(dispatcher, "_finalize_terminal_run", lambda rid, wid, state: run_control.finalize_run_control(rid, state))
    assert client.post(route, headers=headers, json={"action": "cancel", "reason": "Stop"}).status_code == 409
    dispatcher._cleanup_orphaned_runs_on_startup()
    interrupted = client.get(route, headers=headers).json()
    assert interrupted["status"] == "waiting"
    assert interrupted["report"]["outcome"] == "INCOMPLETE"
    assert interrupted["report"]["state"] == "interrupted"
    assert delivered == [interrupted["report"]]
    cancelled = client.post(route, headers=headers, json={
        "action": "cancel", "reason": "Close interrupted scratch run", "confirmed": True,
    }).json()
    assert cancelled["status"] == "cancelled"
    assert cancelled["report"]["outcome"] == "INCOMPLETE"
    assert cancelled["report"]["reason"] == "Close interrupted scratch run"
    assert cancelled["audit"][-1]["actor"] == "local operator"
    assert delivered[-1] == cancelled["report"]
    with session() as db:
        assert db.get(KanbanTicket, ticket_id).workflow_status == "cancelled"


def test_resume_dispatches_the_saved_command(operator_app, monkeypatch, tmp_path):
    client, headers, session, (_, _, _, workflow_id, run_id, step_id) = operator_app
    route = f"/workflows/{workflow_id}/runs/{run_id}/control"
    log = tmp_path / "scratch-output.txt"
    from distr.core.workflow import post_execution, router, step_executor

    for module in (post_execution, router, step_executor):
        monkeypatch.setattr(module, "get_session", session)
    monkeypatch.setattr(run_control, "publish_incomplete", lambda report: None)
    with session() as db:
        step = db.get(AutoWorkflowStep, step_id)
        step.action_type = "run_command"
        step.config = json.dumps({"command": f"echo resumed > '{log}'"})
    assert client.post(route, headers=headers, json={"action": "pause", "reason": "Checkpoint before the scratch command"}).status_code == 200
    assert dispatcher.StepDispatcher().run_in_workflow(step_id, run_id)["status"] == "paused"
    assert not log.exists()
    result = client.post(route, headers=headers, json={"action": "resume", "reason": "Run the saved scratch command"})
    assert result.status_code == 200
    assert log.read_text().strip() == "resumed"
    assert result.json()["status"] == "completed"


def test_lane_move_records_the_operator_reason(operator_app, monkeypatch):
    client, _, session, (_, _, ticket_id, _, _, _) = operator_app
    from distr.core.kanban.lane_history import list_lane_history
    from distr.gui.web.routes import kanban

    monkeypatch.setattr(kanban, "get_session", session)
    monkeypatch.setattr("distr.core.kanban.ticket_work_thread.apply_ticket_lane_time", lambda *args: None)
    monkeypatch.setattr("distr.core.kanban.ticket_chat_notify.notify_source_chat_ticket_moved", lambda *args, **kwargs: None)
    monkeypatch.setattr("distr.core.workspace_memory.lifecycle.hook_ensure_workspace", lambda *args, **kwargs: None)
    client.app.include_router(kanban.create_routes())
    with session() as db:
        ticket = db.get(KanbanTicket, ticket_id)
        ticket.context_notes = json.dumps({"contract": {"read_only": True}, "run_contract": {"read_only": True}})
        lane = KanbanLane(board_id=ticket.lane.board_id, name="QA", position=1)
        db.add(lane)
        db.flush()
        lane_id = lane.id
    response = client.put(f"/tickets/tickets/{ticket_id}/move", json={
        "lane_id": lane_id, "position": 0, "reason": "Scratch run verified",
    })
    assert response.status_code == 200
    with session() as db:
        entry = list_lane_history(db, ticket_id)[0]
        assert (entry["from_lane"], entry["to_lane"], entry["reason"]) == ("In Progress", "QA", "Scratch run verified")


def test_stop_report_uses_configured_owner_and_board(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    sender, board, feed = Mock(), Mock(), Mock()
    monkeypatch.setattr("distr.core.kanban.ticket_workflow_engagement._telegram_manager_from_app",
                        lambda: SimpleNamespace(telegram_user_id=123, send_to_telegram=sender))
    monkeypatch.setattr("distr.core.kanban.realtime.publish_kanban_changed", board)
    monkeypatch.setattr("distr.core.orchestration_events.emit_orchestration_event", feed)
    monkeypatch.setattr("distr.core.notification_routing.choose_notification_route", lambda **kwargs: None)
    monkeypatch.setattr(run_control, "persist_stop_packet", lambda report: None)
    monkeypatch.setattr("distr.core.telegram_run_record.record_run_update", record := Mock(return_value=True))
    report = dict(run_id=1, ticket_id=2, board_id=3, workflow_id=4, state="cancelled", reason="Operator stop",
                  checkpoint_step_id=5, elapsed_seconds=15, last_tool=None, last_file=None, last_test=None)
    run_control.publish_incomplete(report)
    sender.assert_not_called()
    record.assert_called_once_with(run_id=1, execution_session_id=None, event_type="failed", status="cancelled",
                                   summary="Operator stop", stop_receipt_id=None)
    board.assert_called_once_with(ticket_id=2, event="workflow_run_incomplete")
    assert feed.call_args.kwargs["payload"] == {**report, "source": "background:run_control", "delivery": {
        "channel": "telegram", "state": "queued", "failures": ["no active presence route"],
    }}


@pytest.mark.parametrize("state", ["stale", "wedged_tool", "run_cap"])
@pytest.mark.parametrize("channel", ["telegram", None])
def test_watchdog_stop_keeps_report_and_board_visible(operator_app, monkeypatch, state, channel):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from distr.core.kanban import project_execution

    _, _, session, (chat_id, turn_id, ticket_id, _, _, _) = operator_app
    monkeypatch.setattr(project_execution, "get_session", session)
    monkeypatch.setattr(project_execution, "ensure_project_execution_tables", lambda: None)
    telegram, board = Mock(return_value=channel == "telegram"), Mock()

    def shared_record(**kwargs):
        if not kwargs.get("stop_receipt_id"):
            return True
        from distr.core.telegram_run_record import _telegram_summary

        return telegram(text=_telegram_summary(kwargs["summary"], "failure", title="Watchdog job"),
                        interaction_token=kwargs["stop_receipt_id"])

    monkeypatch.setattr("distr.core.telegram_run_record.record_run_update", record := Mock(side_effect=shared_record))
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
    remote.assert_not_called()
    assert telegram.call_count == (channel != "remote")
    stop_calls = [call.kwargs for call in record.call_args_list if call.kwargs.get("stop_receipt_id")]
    assert len(stop_calls) == 1
    assert stop_calls[0]["execution_session_id"] == session_id
    assert stop_calls[0]["run_id"] is None
    assert stop_calls[0]["event_type"] == "failed"
    assert stop_calls[0]["status"] == state
    assert "Last tool:" not in stop_calls[0]["summary"]
    for forbidden in ("INCOMPLETE", "Last tool:", "Last file:", "Last test:", "[REDACTED]", "plain-fixture"):
        assert forbidden not in telegram.call_args.kwargs["text"]
    board.assert_called_once()
    with session() as db:
        ticket = db.get(KanbanTicket, ticket_id)
        row = db.get(ProjectExecutionSession, session_id)
        assert row.status == "failed"
        assert ticket.workflow_status == ("INCOMPLETE" if channel is None else "failed")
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
        assert stop_calls[0]["stop_receipt_id"] == token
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
        assert db.get(KanbanTicket, ticket_id).workflow_status == "INCOMPLETE"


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
        assert row.status == state
        assert db.get(KanbanTicket, ticket_id).workflow_status == "INCOMPLETE"
        report = json.loads(row.output_packet)["incomplete_report"]
        assert report["outcome"] == "INCOMPLETE"
        assert report["delivery"]["failures"] == ["Telegram send failed"]


@pytest.mark.parametrize("newer_run", [False, True])
def test_relay_error_marks_workflow_notice_failed_without_erasing_board_evidence(operator_app, monkeypatch, newer_run):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from distr.core.integrations.telegram.manager import TelegramWebSocketManager

    _, _, session, (_, _, ticket_id, _, run_id, _) = operator_app
    sender = Mock(return_value=True)

    def shared_record(**kwargs):
        if not kwargs.get("stop_receipt_id"):
            return True
        from distr.core.telegram_run_record import _telegram_summary
        return sender(text=_telegram_summary(kwargs["summary"], "failure"),
                      interaction_token=kwargs["stop_receipt_id"])

    monkeypatch.setattr("distr.core.telegram_run_record.record_run_update", Mock(side_effect=shared_record))
    monkeypatch.setattr("distr.core.kanban.ticket_workflow_engagement._telegram_manager_from_app",
                        lambda: SimpleNamespace(telegram_user_id=123, send_to_telegram=sender))
    monkeypatch.setattr("distr.core.notification_routing.choose_notification_route", lambda **kwargs: None)
    monkeypatch.setattr("distr.core.kanban.realtime.publish_kanban_changed", lambda **kwargs: None)
    monkeypatch.setattr("distr.core.orchestration_events.emit_orchestration_event", lambda **kwargs: None)
    with session() as db:
        db.get(AutoWorkflowRun, run_id).status = "failed"
    run_control.finalize_run_control(run_id, "failed")
    if newer_run:
        with session() as db:
            previous = db.get(AutoWorkflowRun, run_id)
            db.add(AutoWorkflowRun(workflow_id=previous.workflow_id, ticket_id=ticket_id, status="completed"))
            db.get(KanbanTicket, ticket_id).workflow_status = "completed"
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
        assert db.get(KanbanTicket, ticket_id).workflow_status == ("completed" if newer_run else "INCOMPLETE")


def test_direct_ticket_moves_only_after_worker_activity_and_advancing_timer(operator_app, monkeypatch):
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
            input_packet=json.dumps({"chat_id": chat_id, "turn_id": turn_id, "board_id": backlog.board_id}),
        )
        db.add(worker)
        db.flush()
        worker_id = worker.id
    project_execution.append_execution_event(worker_id, "executor_start", status="running")
    with session() as db:
        assert db.get(KanbanTicket, ticket_id).lane.name == "Backlog"
        assert db.query(DevelopmentWorkItem).filter_by(chat_id=chat_id).one().time_paused
    project_execution.append_execution_event(worker_id, "turn_start", status="running")
    project_execution.append_execution_event(worker_id, "message_start", status="running")
    with session() as db:
        assert db.get(KanbanTicket, ticket_id).lane.name == "In Progress"
        assert not db.query(DevelopmentWorkItem).filter_by(chat_id=chat_id).one().time_paused
        history = list_lane_history(db, ticket_id)
        assert len(history) == 1
        assert "worker started and its timer is running" in history[0]["reason"]


def test_read_only_worker_promotes_while_running_and_accepts_only_runtime_log_growth(operator_app, tmp_path, monkeypatch):
    import asyncio
    import subprocess
    from types import SimpleNamespace

    from distr.core.kanban import project_execution
    from distr.core.kanban.lane_history import list_lane_history
    from distr.core.planning import prerequisites
    from distr.core.project_cli_backends import registry
    from distr.core.project_cli_backends.base import BackendTaskResult
    from distr.core.workflow import development_control

    _, _, session, (chat_id, turn_id, ticket_id, _, run_id, _) = operator_app
    monkeypatch.setattr("distr.core.db.get_session", session)
    for module in (project_execution, development_control, prerequisites):
        monkeypatch.setattr(module, "get_session", session)
    monkeypatch.setattr(project_execution, "ensure_project_execution_tables", lambda: None)
    monkeypatch.setattr("distr.core.orchestration_events.emit_orchestration_event", lambda **kwargs: None)
    monkeypatch.setattr("distr.core.orchestrator.record_backend_handoff", lambda **kwargs: None)
    monkeypatch.setattr("distr.core.project_cli_backends.live_sessions.any_live_session_running", lambda *args, **kwargs: False)
    monkeypatch.setattr("distr.core.initiative.job_progress.report", lambda *args, **kwargs: None)

    checkout = tmp_path / "checkout"
    checkout.mkdir()
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    (checkout / ".gitignore").write_text("logs/\n")
    (checkout / "logs").mkdir()
    runtime_log = checkout / "logs" / "django.log"
    runtime_log.write_text("before\n")
    request = "Inspect the fixture without editing the checkout."
    with session() as db:
        db.get(AutoWorkflowRun, run_id).status = "completed"
        ticket = db.get(KanbanTicket, ticket_id)
        from distr.core.work_intake.service import record_ticket_request
        db.get(Chat, turn_id).input = request
        record_ticket_request(ticket, request, turn_id)
        board_id = ticket.lane.board_id
        backlog = KanbanLane(board_id=board_id, name="Backlog", position=2)
        db.add(backlog)
        db.flush()
        ticket.lane_id = backlog.id
        item = db.query(DevelopmentWorkItem).filter_by(chat_id=chat_id).one()
        item.project_id = 1
        item.local_ticket_id = ticket_id

    class FixtureBackend:
        name = "Fixture Pi"

        def setup_status(self):
            return SimpleNamespace(ready=True)

        async def send_task(self, task, on_event):
            with session() as db:
                assert db.get(KanbanTicket, ticket_id).lane.name == "Backlog"
                assert db.query(DevelopmentWorkItem).filter_by(chat_id=chat_id).one().time_paused
            await registry._confirm_spawned_execution(task, SimpleNamespace(pid=101, returncode=None), on_event)
            on_event({"type": "turn_start"})
            runtime_log.write_text("before\nfixture test activity\n")
            with session() as db:
                assert db.get(KanbanTicket, ticket_id).lane.name == "In Progress"
                assert not db.query(DevelopmentWorkItem).filter_by(chat_id=chat_id).one().time_paused
            return BackendTaskResult(True, "pi", "pi", output="The read-only fixture check passed.")

    monkeypatch.setattr(registry, "get_backend", lambda *args: FixtureBackend())
    project = SimpleNamespace(id=1, name="Scratch project", folder_location=str(checkout))
    result = asyncio.run(registry.run_project_task(
        project, request,
        chat_id=chat_id, turn_id=turn_id, ticket_id=ticket_id, board_id_override=board_id,
        origin="development", backend_id_override="pi", model_override="fixture-model",
        adapter_options={"read_only_expected": True, "provider_preflight_override": True},
    ))
    assert result.success, result.error
    with session() as db:
        worker = db.get(ProjectExecutionSession, result.execution_session_id)
        assert worker.status == "completed"
        assert json.loads(worker.output_packet)["workspace_state_delta"]["changed"] is False
        assert db.query(DevelopmentWorkItem).filter_by(chat_id=chat_id).one().time_paused
        assert [entry["to_lane"] for entry in list_lane_history(db, ticket_id)] == ["In Progress"]
