from contextlib import contextmanager
from datetime import datetime, timedelta
import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from distr.core.db import Base, Chat
from distr.core.db.kanban import (
    KanbanBoard, KanbanLane, KanbanTicket, KanbanTicketLaneHistory, ProjectExecutionSession,
)
from distr.core.db.projects import Project
from distr.core.db.workflow import DevelopmentCalendarSegment, DevelopmentTimeEntry, DevelopmentWorkItem
from distr.core.kanban import lane_history, local_verification, project_execution
from distr.core.reports import ticket_calendar


@pytest.fixture()
def pilot(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'pilot.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)

    @contextmanager
    def session():
        with factory() as db:
            yield db

    for module in (local_verification, project_execution, ticket_calendar):
        monkeypatch.setattr(module, "get_session", session)
    monkeypatch.setattr(project_execution, "ensure_project_execution_tables", lambda: None)
    monkeypatch.setattr("distr.core.orchestration_events.emit_orchestration_event", lambda **_: None)
    monkeypatch.setattr("distr.core.orchestrator.resolve_board_id_for_ticket", lambda ticket_id: None)
    monkeypatch.setattr("distr.gui.web.workflow_events.increment_workflow_updated", lambda **_: None)
    monkeypatch.setattr("distr.core.kanban.ticket_chat_notify.queue_source_chat_ticket_notice", lambda *_, **__: None)
    monkeypatch.setenv("DECISIONS_EVIDENCE_DIR", str(tmp_path / "evidence"))

    clock = [datetime(2026, 11, 30, 12, 0)]
    monkeypatch.setattr(local_verification, "utc_now_naive", lambda: clock[0])
    monkeypatch.setattr(lane_history, "utc_now_naive", lambda: clock[0])
    with session() as db:
        project = Project(name="Plan My Charter", folder_location=str(tmp_path))
        board = KanbanBoard(name="Plan My Charter", source="database")
        chat = Chat(title="Local QA")
        db.add_all((project, board, chat))
        db.flush()
        lanes = {name: KanbanLane(board_id=board.id, name=name, position=position)
                 for position, name in enumerate(("Backlog", "In Progress", "QA", "Complete"))}
        db.add_all(lanes.values())
        db.flush()
        ticket = KanbanTicket(lane_id=lanes["In Progress"].id, title="Local example",
                              linked_project_id=project.id, workflow_status="blocked")
        db.add(ticket)
        db.flush()
        db.add(DevelopmentWorkItem(chat_id=chat.id, local_ticket_id=ticket.id, project_id=project.id,
                                   identity_key="local-qa", time_paused=True))
        db.add(KanbanTicketLaneHistory(ticket_id=ticket.id, from_lane="QA", to_lane="In Progress",
                                      source="http_move", reason=local_verification.LEGACY_PILOT_REASON))
        ids = dict(ticket_id=ticket.id, board_id=board.id, chat_id=chat.id, project_id=project.id)
        db.commit()
    path = tmp_path / "evidence" / str(ids["ticket_id"]) / "validation.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"state":"historical build packet"}')
    with local_verification.worker_lease(tmp_path / "worker.lock") as lease:
        yield session, clock, {**ids, "lease": lease}, path
    engine.dispose()


def test_scoped_local_run_repairs_retry_and_syncs_non_billable_time(pilot, monkeypatch):
    session, clock, ids, path = pilot
    calls = []

    class Client:
        def post(self, endpoint, body, *, idempotency_key):
            calls.append((endpoint, body, idempotency_key))
            return {"id": 88}

    monkeypatch.setattr(ticket_calendar, "_client", Client)
    monkeypatch.setattr(ticket_calendar, "_projects", lambda client: {192: {"decisions_project_id": ids["project_id"]}})
    monkeypatch.setattr(ticket_calendar, "load_review", lambda: {})
    monkeypatch.setattr(ticket_calendar, "_record_local_write", lambda *a: None)
    monkeypatch.setattr(ticket_calendar, "notify_time_entry_changed", lambda **_: None)
    session_id = local_verification.reserve(**ids, owner_request_ref="codex:owner:recorded-turn")
    with pytest.raises(ValueError, match="already has an active execution"):
        local_verification.reserve(**ids, owner_request_ref="codex:owner:recorded-turn")
    with session() as db:
        row = db.get(ProjectExecutionSession, session_id)
        row.started_at = clock[0] - timedelta(seconds=1)
        db.commit()
    launch = local_verification.start(session_id, worker_pid=1729)
    clock[0] += timedelta(minutes=18, seconds=4)
    result = local_verification.finish(session_id, report={"cases": 12})

    assert result["error"] == ""
    assert result["scope"] == "local_verification" and result["build_acceptance"] == "open"
    assert result["launch"]["in_progress_moves"] == 1
    assert result["launch"]["lane_history_id"] == launch["lane_history_id"]
    assert result["launch"]["seconds"] == 1084
    entry_id = result["launch"]["timer_entry_id"]
    assert path.read_text() == '{"state":"historical build packet"}'
    with session() as db:
        moves = db.query(KanbanTicketLaneHistory).order_by(KanbanTicketLaneHistory.id).all()[1:]
        assert [(row.from_lane, row.to_lane) for row in moves] == [
            ("In Progress", "QA"), ("QA", "In Progress"), ("In Progress", "QA"),
        ]
        ticket = db.get(KanbanTicket, ids["ticket_id"])
        assert (ticket.lane.name, ticket.workflow_status) == ("QA", "blocked")
        timer = db.query(DevelopmentWorkItem).filter_by(local_ticket_id=ticket.id).one()
        assert timer.time_paused and timer.time_started_at is None
        entry = db.get(DevelopmentTimeEntry, entry_id)
        segment = db.get(DevelopmentCalendarSegment, entry_id)
        assert ticket_calendar._verified_entry(db, segment, entry)

    assert ticket_calendar.sync_ticket_calendar(entry_id=entry_id) == 0
    assert len(calls) == 1
    endpoint, body, key = calls[0]
    assert endpoint == "time-entries" and body["project_id"] == 192 and body["billable"] is False
    assert "build acceptance open" in body["title"]
    assert key == f"development-timer:{ids['ticket_id']}:entry:{entry_id}"


def test_declines_to_repair_unrelated_in_progress_move(pilot):
    session, _, ids, _ = pilot
    with session() as db:
        db.query(KanbanTicketLaneHistory).one().reason = "Unrelated operator move"
        db.commit()
    session_id = local_verification.reserve(**ids, owner_request_ref="codex:owner:recorded-turn")
    with pytest.raises(ValueError, match="not from the interrupted local pilot"):
        local_verification.start(session_id, worker_pid=1729)
    result = local_verification.finish(session_id, error="No start")
    assert result["error"] == "No start"
    with session() as db:
        item = db.query(DevelopmentWorkItem).one()
        assert item.time_paused
        assert db.query(KanbanTicketLaneHistory).count() == 1


def test_restart_preserves_living_local_worker(pilot):
    from distr.core.workflow.dispatcher import _reconcile_terminal_execution_sessions

    session, _, ids, _ = pilot
    session_id = local_verification.reserve(**ids, owner_request_ref="codex:owner:recorded-turn")
    with session() as db:
        row = db.get(ProjectExecutionSession, session_id)
        assert local_verification.owned_worker_active(row)
        assert _reconcile_terminal_execution_sessions(db) == []
        assert row.status == "queued"
    local_verification.finish(session_id, error="No browser was started in this test")


def test_retry_repairs_the_cancelled_runs_own_lane_and_timer(pilot):
    session, clock, ids, _ = pilot
    first_id = local_verification.reserve(**ids, owner_request_ref="codex:owner:recorded-turn")
    local_verification.start(first_id, worker_pid=1729)
    clock[0] += timedelta(seconds=41)
    with session() as db:
        first = db.get(ProjectExecutionSession, first_id)
        first.status = "cancelled"
        first.completed_at = clock[0]
        db.commit()
    clock[0] += timedelta(minutes=3)
    retry = local_verification.reserve(**ids, owner_request_ref="codex:owner:retry-turn")
    launch = local_verification.start(retry, worker_pid=1730)
    assert launch["started_at"] == clock[0].isoformat()
    with session() as db:
        abandoned = db.query(DevelopmentTimeEntry).one()
        segment = db.get(DevelopmentCalendarSegment, abandoned.id)
        assert (abandoned.source, abandoned.seconds) == ("local_verification_interrupted", 41)
        assert not ticket_calendar._verified_entry(db, segment, abandoned)
    local_verification.finish(retry, error="No browser report in this test")
