from contextlib import contextmanager
from datetime import datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from distr.core.db import Base
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket, KanbanTicketAuditEntry
from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun
from distr.core.workflow import service


def test_clear_history_keeps_audits_from_older_runs_with_reused_ids(monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)

    @contextmanager
    def get_session():
        with session_factory() as db:
            yield db

    monkeypatch.setattr(service, "get_session", get_session)
    start = datetime(2026, 10, 24, 12)
    with get_session() as db:
        db.add_all([
            KanbanBoard(id=1, name="Board"),
            KanbanLane(id=1, board_id=1, name="QA"),
            KanbanTicket(id=1, lane_id=1, title="Current ticket"),
            KanbanTicket(id=2, lane_id=1, title="Other ticket"),
            AutoWorkflow(id=1, name="Workflow"),
            AutoWorkflowRun(id=1, workflow_id=1, ticket_id=1, status="completed", started_at=start),
            AutoWorkflowRun(id=2, workflow_id=1, ticket_id=1, status="waiting", started_at=start),
            AutoWorkflowRun(id=3, workflow_id=1, status="completed", started_at=start),
        ])
        for entry_id, run_id, ticket_id, date in (
            (1, 1, 1, start + timedelta(minutes=1)),
            (2, 1, 1, start - timedelta(days=1)),
            (3, 1, 2, start + timedelta(minutes=1)),
            (4, 2, 1, start + timedelta(minutes=1)),
            (5, 3, 1, start + timedelta(minutes=1)),
        ):
            db.add(KanbanTicketAuditEntry(
                id=entry_id, run_id=run_id, ticket_id=ticket_id, created_date=date,
                execution_lane="workflow", status="passed",
            ))
        db.commit()

    result = service.clear_workflow_history(1)

    assert result["deleted_runs"] == 2
    assert result["deleted_ticket_audit_entries"] == 1
    with get_session() as db:
        assert [row.id for row in db.query(AutoWorkflowRun).all()] == [2]
        assert [row.id for row in db.query(KanbanTicketAuditEntry).order_by(KanbanTicketAuditEntry.id)] == [2, 3, 4, 5]


def test_clear_history_keeps_status_for_tickets_with_surviving_work(monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)

    @contextmanager
    def get_session():
        with session_factory() as db:
            yield db

    monkeypatch.setattr(service, "get_session", get_session)
    with get_session() as db:
        db.add_all([
            KanbanBoard(id=1, name="Board"),
            KanbanLane(id=1, board_id=1, name="QA"),
            AutoWorkflow(id=1, name="Old workflow"),
            AutoWorkflow(id=2, name="New workflow"),
        ])
        for ticket_id, status in enumerate(("waiting", "queued", "failed", "completed", "running"), 1):
            db.add(KanbanTicket(id=ticket_id, lane_id=1, title=f"Ticket {ticket_id}", workflow_status=status))
            db.add(AutoWorkflowRun(id=ticket_id, workflow_id=1, ticket_id=ticket_id, status="completed"))
        db.add_all([
            AutoWorkflowRun(id=6, workflow_id=1, ticket_id=1, status="waiting"),
            AutoWorkflowRun(id=7, workflow_id=1, ticket_id=2, status="queued"),
            AutoWorkflowRun(id=8, workflow_id=2, ticket_id=3, status="failed"),
        ])
        db.commit()

    result = service.clear_workflow_history(1)

    assert result["deleted_runs"] == 5
    assert result["reset_tickets"] == 1
    with get_session() as db:
        assert [row.id for row in db.query(AutoWorkflowRun).order_by(AutoWorkflowRun.id)] == [6, 7, 8]
        tickets = db.query(KanbanTicket).order_by(KanbanTicket.id)
        assert [ticket.workflow_status for ticket in tickets] == ["waiting", "queued", "failed", None, "running"]
