from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier
from unittest.mock import Mock

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from distr.core.db import Base
from distr.core.db.kanban import (
    KanbanBoard, KanbanLane, KanbanTicket, KanbanTicketAuditEntry, KanbanTicketLaneHistory,
    ProjectExecutionSession,
)
from distr.core.db.projects import Project
from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun, AutoWorkflowStep
from distr.core.kanban import project_execution, project_watchdog
from distr.core.workflow import dispatcher
from distr.gui.web.routes.development.planning import register_routes


@pytest.fixture
def watchdog_http():
    app = FastAPI()
    router = APIRouter(prefix="/api")
    register_routes(router, templates=None)
    app.include_router(router)
    with TestClient(app) as client:
        yield client


@pytest.mark.parametrize("shared_step", [False, True])
def test_watchdog_releases_slot_when_ticket_scope_changes(monkeypatch, tmp_path, shared_step):
    engine = create_engine(f"sqlite:///{tmp_path / 'reassigned.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(dispatcher, "get_session", sessions)
    monkeypatch.setattr(dispatcher, "record_workflow_chat_event", Mock())
    monkeypatch.setattr(dispatcher, "emit_step_activity", Mock())
    monkeypatch.setattr(dispatcher, "build_step_preflight", lambda *_: {"ok": True})
    monkeypatch.setattr(dispatcher, "_enter_controlled_restart_recovery", lambda *_: False)
    monkeypatch.setattr(dispatcher.StepDispatcher, "_validate_before_dispatch", lambda *_: None)
    worker = Mock(return_value={"async": True})
    monkeypatch.setattr(dispatcher.StepDispatcher, "_execute", worker)
    monkeypatch.setattr(
        "distr.core.kanban.ticket_workflow_engagement.notify_ticket_workflow_step_started", Mock(),
    )
    monkeypatch.setenv("DECISIONS_EVIDENCE_DIR", str(tmp_path / "evidence"))
    with sessions.begin() as db:
        project = Project(name="Original project")
        board = KanbanBoard(name="Original board")
        other_board = KanbanBoard(name="Destination board")
        workflow = AutoWorkflow(name="Original workflow")
        db.add_all([project, board, other_board, workflow])
        db.flush()
        original = KanbanLane(board_id=board.id, name="Backlog")
        destination = KanbanLane(board_id=other_board.id, name="Backlog")
        step = AutoWorkflowStep(workflow_id=workflow.id, name="Verify", action_type="run_command")
        db.add_all([original, destination, step])
        db.flush()
        ticket = KanbanTicket(
            lane_id=destination.id, title="Reassigned ticket", linked_workflow_id=workflow.id,
            linked_project_id=project.id, workflow_status="queued",
        )
        db.add(ticket)
        db.flush()
        run = AutoWorkflowRun(
            workflow_id=workflow.id, board_id=board.id, ticket_id=ticket.id, current_step_id=step.id,
            status="running", run_data=json.dumps({
                "source_type": project_watchdog.WATCHDOG_SOURCE, "project_id": project.id,
                "watchdog_scope": {"lane_id": original.id, "max_concurrent": 3},
            }),
        )
        db.add(run)
        db.flush()
        execution = ProjectExecutionSession(
            ticket_id=ticket.id, project_id=project.id, workflow_id=workflow.id, run_id=run.id,
            status="queued",
        )
        db.add(execution)
        db.flush()
        run_id, step_id, ticket_id, destination_id = run.id, step.id, ticket.id, destination.id
        execution_id = execution.id
        assert project_watchdog.active_ticket_ids(db) == {ticket_id}
        if shared_step:
            db.add(AutoWorkflowRun(
                workflow_id=workflow.id, current_step_id=step.id, status="running",
            ))

    result = dispatcher.StepDispatcher().run_in_workflow(step_id, run_id)
    worker.assert_not_called()
    assert result["status"] == "failed"
    assert "no longer" in result["error"]
    with sessions() as db:
        finished = db.get(AutoWorkflowRun, run_id)
        assert finished.status == "failed" and finished.completed_at
        assert json.loads(finished.run_data)["terminal_warning"] == result["error"]
        assert db.get(ProjectExecutionSession, execution_id).status == "cancelled"
        assert not project_watchdog.active_ticket_ids(db)
        assert db.get(KanbanTicket, ticket_id).lane_id == destination_id
        assert db.get(AutoWorkflowStep, step_id).status == ("running" if shared_step else "pending")
        failure = db.query(KanbanTicketAuditEntry).filter_by(run_id=run_id, status="failed").one()
        assert failure.details == result["error"]
    engine.dispose()


def test_watchdog_keeps_unverified_work_out_of_qa(monkeypatch, tmp_path, watchdog_http):
    monkeypatch.setenv("DECISIONS_EVIDENCE_DIR", str(tmp_path))
    engine = create_engine(f"sqlite:///{tmp_path / 'qa.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    monkeypatch.setattr(project_watchdog, "get_session", sessions)
    with sessions.begin() as db:
        board = KanbanBoard(name="Synthetic board")
        db.add(board)
        db.flush()
        board_id = board.id
        progress = KanbanLane(board_id=board_id, name="In Progress")
        review = KanbanLane(board_id=board_id, name="Verification")
        db.add_all([KanbanLane(board_id=board_id, name="Backlog"), progress, review])
        db.flush()
        progress_id, review_id = progress.id, review.id
        unverified = KanbanTicket(lane_id=progress_id, title="Implement invoice export")
        checked = KanbanTicket(lane_id=progress_id, title="Inspect status", context_notes='{"contract": {"read_only": true}}')
        existing_review = KanbanTicket(lane_id=review_id, title="Already in review", position=7)
        db.add_all([unverified, checked, existing_review])
        db.flush()
        unverified_id, checked_id = unverified.id, checked.id
        rerun = KanbanTicket(lane_id=progress_id, title="Recheck status", context_notes='{"contract": {"read_only": true}}')
        workflow = AutoWorkflow(name="Status check")
        db.add_all([rerun, workflow])
        db.flush()
        rerun_id = rerun.id
        db.add_all([
            ProjectExecutionSession(ticket_id=unverified_id, project_id=1, status="completed"),
            ProjectExecutionSession(ticket_id=checked_id, project_id=1, status="completed"),
            ProjectExecutionSession(ticket_id=rerun_id, project_id=1, status="completed"),
            AutoWorkflowRun(ticket_id=rerun_id, workflow_id=workflow.id, status="running"),
        ])

    resource = f"/api/workflows/studio/boards/{board_id}/watchdog"
    before = watchdog_http.get(f"{resource}/status")
    assert before.status_code == 200
    assert before.json()["counts"] == {"backlog": 0, "in_progress": 3, "qa": 1}
    response = watchdog_http.post(f"{resource}/tick")
    assert response.status_code == 200
    result = response.json()
    assert [ticket["id"] for ticket in result["moved_to_qa"]] == [checked_id]
    assert [ticket["id"] for ticket in result["qa_blocked"]] == [unverified_id]
    assert result["in_progress_count"] == 2
    assert watchdog_http.post(f"{resource}/tick").json()["moved_to_qa"] == []
    assert watchdog_http.get(f"{resource}/status").json()["counts"] == {
        "backlog": 0, "in_progress": 2, "qa": 2,
    }
    with sessions() as db:
        assert db.get(KanbanTicket, unverified_id).lane_id == progress_id
        verified = db.get(KanbanTicket, checked_id)
        assert (verified.lane_id, verified.position) == (review_id, 8)
        assert db.get(KanbanTicket, rerun_id).lane_id == progress_id
        history = db.query(KanbanTicketLaneHistory).one()
        assert (history.ticket_id, history.from_lane, history.to_lane) == (
            checked_id, "In Progress", "Verification",
        )
        assert (history.actor, history.reason) == ("automation", "watchdog_verified_for_qa")
    engine.dispose()


@pytest.mark.parametrize("same_board", [True, False])
def test_concurrent_watchdog_launches_reserve_slots_per_board(monkeypatch, tmp_path, watchdog_http, same_board):
    engine = create_engine(f"sqlite:///{tmp_path / 'watchdog.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(dispatcher, "get_session", sessions)
    monkeypatch.setattr(project_watchdog, "get_session", sessions)
    monkeypatch.setattr(project_watchdog, "ticket_hold_reason", lambda _: "")
    monkeypatch.setattr("distr.core.workflow.ticket_dispatch.get_session", sessions)
    monkeypatch.setattr("distr.core.incoming.media.sync_thread_files_safely", Mock())
    monkeypatch.setattr(dispatcher, "_initializing_runs", set())
    timer = Mock()
    monkeypatch.setattr(dispatcher.threading, "Timer", timer)

    def worker_timer_count():
        return sum(
            len(call.args) > 1 and getattr(call.args[1], "__name__", "") == "_initialize_then_continue"
            for call in timer.call_args_list
        )
    monkeypatch.setattr(dispatcher, "append_ticket_audit_entry", Mock())
    monkeypatch.setattr(dispatcher, "record_workflow_chat_event", Mock())
    monkeypatch.setattr(dispatcher, "increment_kanban_updated", Mock())
    monkeypatch.setattr(dispatcher, "increment_workflow_updated", Mock())
    monkeypatch.setattr("distr.core.orchestration_events.emit_orchestration_event", Mock())
    candidates = []
    with sessions.begin() as db:
        for number in range(2):
            if number == 0 or not same_board:
                project = Project(name=f"Fixture project {number}")
                workflow = AutoWorkflow(name=f"Fixture workflow {number}")
                db.add_all([project, workflow])
                db.flush()
                board = KanbanBoard(name=f"Fixture board {number}", default_project_id=project.id,
                                    default_workflow_id=workflow.id)
                db.add(board)
                db.flush()
                backlog = KanbanLane(board_id=board.id, name="Backlog")
                db.add_all([backlog, KanbanLane(board_id=board.id, name="In Progress"),
                            KanbanLane(board_id=board.id, name="QA"), AutoWorkflowStep(
                    workflow_id=workflow.id, name="Fixture command", action_type="run_command", code="true",
                )])
                db.flush()
            if same_board and number == 1:
                workflow = AutoWorkflow(name="Second workflow on the same board")
                db.add(workflow)
                db.flush()
                db.add(AutoWorkflowStep(workflow_id=workflow.id, name="Fixture command",
                                        action_type="run_command", code="true"))
            ticket = KanbanTicket(lane_id=backlog.id, title="Fixture candidate", linked_workflow_id=workflow.id, context_notes=json.dumps({
                "source_request": {"origin": "ui", "source_turn_id": "ui:fixture",
                                   "source_request_quote": "Run the fixture command."},
            }))
            already_active = KanbanTicket(lane_id=backlog.id, title="Fixture active ticket")
            db.add_all([ticket, already_active])
            db.flush()
            active = AutoWorkflowRun(
                workflow_id=workflow.id, board_id=board.id, ticket_id=already_active.id, status="running",
            )
            db.add(active)
            db.flush()
            if number == 0:
                db.add(ProjectExecutionSession(
                    project_id=project.id, ticket_id=already_active.id, run_id=active.id, status="running",
                ))
            candidates.append((workflow.id, ticket.id, board.id, project.id, backlog.id, active.id))

    barrier = Barrier(2)

    def launch(candidate, *, wait_for_other=False):
        workflow_id, ticket_id, board_id, project_id, backlog_id, _ = candidate
        if wait_for_other:
            barrier.wait(timeout=5)
        return dispatcher.start_workflow_run(
            workflow_id, ticket_id=ticket_id, board_id=board_id, dispatch_async=True,
            run_metadata={
                "source_type": project_watchdog.WATCHDOG_SOURCE, "project_id": project_id,
                "watchdog_scope": {"lane_id": backlog_id, "max_concurrent": 3},
            },
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(launch, candidate, wait_for_other=True) for candidate in candidates]
        results = [future.result(timeout=10) for future in futures]
    if not same_board:
        assert [result["status"] for result in results] == ["started", "started"]
        assert worker_timer_count() == 2
        for _, _, board_id, _, _, _ in candidates:
            status = watchdog_http.get(f"/api/workflows/studio/boards/{board_id}/watchdog/status").json()
            assert status["active_on_board"] == 2
            assert status["active_across_boards"] == 4
            assert status["available_slots"] == 1
        engine.dispose()
        return
    assert sorted(result["status"] for result in results) == ["blocked", "started"]
    blocked_index = next(index for index, result in enumerate(results) if result["status"] == "blocked")
    assert "this board" in results[blocked_index]["error"].lower()
    assert worker_timer_count() == 1
    blocked = candidates[blocked_index]
    workflow_id, ticket_id, board_id, project_id, _, _ = blocked
    resource = f"/api/workflows/studio/boards/{board_id}/watchdog"
    full = watchdog_http.get(f"{resource}/status?max_concurrent=9").json()
    assert full["max_concurrent"] == 9 and full["available_slots"] == 6
    capped = watchdog_http.get(f"{resource}/status?max_concurrent=25").json()
    assert capped["max_concurrent"] == 12
    assert watchdog_http.post(f"{resource}/tick").json()["admitted_runs"] == []
    monkeypatch.setattr(project_execution, "get_session", sessions)
    monkeypatch.setattr(project_execution, "ensure_project_execution_tables", Mock())
    monkeypatch.setattr("distr.core.orchestrator.resolve_board_id_for_ticket", Mock(return_value=board_id))
    with sessions() as db:
        running_ticket = db.get(AutoWorkflowRun, blocked[5]).ticket_id
    execution_id = project_execution.create_execution_session(
        project_id=project_id, ticket_id=running_ticket, workflow_id=workflow_id,
        run_id=blocked[5], route_type="local", route_backend="fixture",
    )
    with sessions.begin() as db:
        assert len(project_watchdog.active_ticket_ids(db)) == 3
        assert db.get(ProjectExecutionSession, execution_id).ticket_id == running_ticket
        assert db.query(AutoWorkflowRun).filter_by(ticket_id=ticket_id).count() == 0
        assert db.query(ProjectExecutionSession).filter_by(ticket_id=ticket_id).count() == 0
        queued_id = candidates[1 - blocked_index][1]
        assert db.get(KanbanTicket, queued_id).workflow_status == "queued"
        assert db.get(KanbanTicket, queued_id).lane_id == candidates[1 - blocked_index][4]
        assert db.get(KanbanTicket, blocked[1]).lane_id == blocked[4]
        from distr.core.db.time import utc_now_naive

        finished = db.get(AutoWorkflowRun, blocked[5])
        finished.status = "waiting"
        finished.completed_at = utc_now_naive()
        finished.run_data = json.dumps({"waiting_kind": "verification_review"})
        for row in db.query(ProjectExecutionSession).filter(ProjectExecutionSession.run_id == blocked[5]):
            row.status = "completed"
        db.flush()
        assert len(project_watchdog.active_ticket_ids(db)) == 3
        finished.run_data = json.dumps({
            "waiting_kind": "verification_review",
            "terminal_receipt": {"status": "completed", "success": True, "has_completion_evidence": True,
                                 "result_packet": {"audit": {"final_verdict": "pass"}}},
        })
        db.flush()
        assert len(project_watchdog.active_ticket_ids(db)) == 2
    response = watchdog_http.post(f"{resource}/tick")
    assert response.status_code == 200
    result = response.json()
    assert [item["id"] for item in result["admitted_runs"]] == [blocked[1]], result["held_tickets"]
    assert result["promoted_to_in_progress"] == []
    assert result["active_across_boards"] == 3 and result["available_slots"] == 0
    with sessions() as db:
        run = db.get(AutoWorkflowRun, result["admitted_runs"][0]["run_id"])
        assert run.chat_id and run.ticket_id == blocked[1]
        assert json.loads(run.run_data)["skip_ticket_queue_advance"] is True
        assert len(project_watchdog.active_ticket_ids(db)) == 3
    assert worker_timer_count() == 2

    gate = Mock(return_value=True)
    worker = Mock(return_value={"async": True})
    monkeypatch.setattr(dispatcher.StepDispatcher, "_enter_requested_pre_execution_gate", gate)
    monkeypatch.setattr(dispatcher.StepDispatcher, "_validate_before_dispatch", lambda *_: None)
    monkeypatch.setattr(dispatcher.StepDispatcher, "_execute", worker)
    monkeypatch.setattr(dispatcher, "build_step_preflight", lambda *_: {"ok": True})
    monkeypatch.setattr(dispatcher, "emit_step_activity", Mock())
    monkeypatch.setattr(dispatcher, "_enter_controlled_restart_recovery", lambda *_: False)
    monkeypatch.setattr("distr.core.kanban.ticket_workflow_engagement.notify_ticket_workflow_step_started", Mock())
    monkeypatch.setattr("distr.core.kanban.ticket_chat_notify.notify_source_chat_ticket_moved", Mock())
    step_dispatcher = dispatcher.StepDispatcher()
    waiting = step_dispatcher.run_in_workflow(run.current_step_id, run.id)
    assert waiting["waiting_kind"] == "pre_execution_approval"
    worker.assert_not_called()
    with sessions() as db:
        assert db.get(KanbanTicket, blocked[1]).lane.name == "Backlog"

    gate.return_value = False
    assert step_dispatcher.run_in_workflow(run.current_step_id, run.id)["success"]
    worker.assert_called_once()
    with sessions() as db:
        ticket = db.get(KanbanTicket, blocked[1])
        assert ticket.lane.name == "In Progress" and ticket.workflow_status == "running"
    engine.dispose()


def test_watchdog_reports_missing_workflow_and_dispatch_hold_without_moving_tickets(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'holds.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(project_watchdog, "get_session", sessions)
    monkeypatch.setattr(project_watchdog, "ticket_hold_reason", lambda _: "")
    monkeypatch.setattr(project_watchdog, "build_ticket_run_item", lambda *_: {"context": "", "run_metadata": {}})
    dispatch = Mock(return_value={"status": "queued", "message": "Waiting for the owner's approval."})
    monkeypatch.setattr(project_watchdog, "dispatch_work_item", dispatch)
    with sessions.begin() as db:
        project = Project(name="Fixture project")
        workflow = AutoWorkflow(name="Fixture workflow")
        db.add_all([project, workflow])
        db.flush()
        board = KanbanBoard(name="Fixture board", default_project_id=project.id)
        db.add(board)
        db.flush()
        backlog = KanbanLane(board_id=board.id, name="Backlog")
        db.add_all([backlog, KanbanLane(board_id=board.id, name="In Progress"), KanbanLane(board_id=board.id, name="QA")])
        db.flush()
        no_route = KanbanTicket(lane_id=backlog.id, title="No route")
        gated = KanbanTicket(lane_id=backlog.id, title="Waiting for approval", linked_workflow_id=workflow.id)
        db.add_all([no_route, gated])
    status = project_watchdog.watchdog_status(board.id)
    assert status["backlog_routes"] == {"configured": 1, "missing_project": 0, "missing_workflow": 1}
    dispatch.assert_not_called()
    result = project_watchdog.watchdog_tick(board.id)
    assert result["admitted_runs"] == []
    assert result["promoted_to_in_progress"] == []
    assert result["held_tickets"] == [
        {"id": no_route.id, "reason": "No project or workflow is assigned."},
        {"id": gated.id, "reason": "Waiting for the owner's approval."},
    ]
    dispatch.assert_called_once()
    with sessions() as db:
        assert db.get(KanbanTicket, no_route.id).lane_id == backlog.id
        assert db.get(KanbanTicket, gated.id).lane_id == backlog.id
        assert not db.query(ProjectExecutionSession).count()
    with sessions.begin() as db:
        fixture_board = db.get(KanbanBoard, board.id)
        fixture_board.default_project_id = None
        fixture_board.default_workflow_id = workflow.id
        db.get(KanbanTicket, gated.id).linked_project_id = project.id
    assert project_watchdog.watchdog_status(board.id)["backlog_routes"] == {
        "configured": 1, "missing_project": 1, "missing_workflow": 0,
    }
    dispatch.assert_called_once()
    from distr.core.initiative import attention

    monkeypatch.setattr("distr.core.db.get_session", sessions)
    monkeypatch.setattr(attention, "ignored_project_ids", lambda: set())
    monkeypatch.setattr(project_watchdog, "ticket_hold_reason", attention.ticket_hold_reason)
    with sessions.begin() as db:
        db.get(KanbanTicket, gated.id).context_notes = (
            '{"automatic_dispatch_hold":{"reason":"Waiting for a replacement address."}}'
        )
        reason = project_watchdog.watchdog_dispatch_error(
            db, ticket_id=gated.id, board_id=board.id, workflow_id=workflow.id,
            project_id=project.id, scope={"lane_id": backlog.id},
        )
        assert reason == "Waiting for a replacement address."
    result = project_watchdog.watchdog_tick(board.id)
    assert {"id": gated.id, "reason": "Waiting for a replacement address."} in result["held_tickets"]
    dispatch.assert_called_once()
    engine.dispose()
