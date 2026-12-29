"""A ticket whose last workflow run was cancelled can be retried by an explicit relaunch."""

from __future__ import annotations

import contextlib
import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from distr.core.db import Base
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket, ProjectExecutionSession
from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun, AutoWorkflowStep
from distr.core.work_intake.service import record_ticket_request


try:
    from distr.core.db.time import utc_now_naive
except ImportError:  # pragma: no cover
    from datetime import datetime as _dt

    def utc_now_naive():
        return _dt.utcnow()


@pytest.fixture
def store(monkeypatch, tmp_path):
    monkeypatch.setenv("DECISIONS_DB_DIR", str(tmp_path))
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    @contextlib.contextmanager
    def session():
        with factory() as db:
            yield db
            db.commit()

    monkeypatch.setattr("distr.core.db.get_session", session)
    with session() as db:
        board = KanbanBoard(name="Retry board")
        db.add(board)
        db.flush()
        lane = KanbanLane(board_id=board.id, name="In Progress")
        db.add(lane)
        db.flush()
        ticket = KanbanTicket(title="Plan phase", lane_id=lane.id)
        record_ticket_request(ticket, "Run the plan phase", "turn-1")
        db.add(ticket)
        db.flush()
        workflow = AutoWorkflow(name="Development")
        db.add(workflow)
        db.flush()
        step = AutoWorkflowStep(workflow_id=workflow.id, position=0, name="Understand")
        db.add(step)
        db.flush()
        ids = (ticket.id, workflow.id, step.id, board.id)
    yield session, ids
    engine.dispose()


def _cancelled_run(db, ids, *, owner=True, run_status="cancelled"):
    tid, wid, sid, bid = ids
    run = AutoWorkflowRun(
        workflow_id=wid, ticket_id=tid, board_id=bid, current_step_id=sid,
        status=run_status, completed_at=utc_now_naive(),
        run_data=json.dumps({"cancel_source": "operator", "waiting_kind": "step_review"}),
    )
    db.add(run)
    db.flush()
    worker = ProjectExecutionSession(
        ticket_id=tid, project_id=9, origin="workflow", workflow_id=wid, step_id=sid,
        run_id=run.id, status="failed", completed_at=utc_now_naive(),
    )
    db.add(worker)
    ticket = db.get(KanbanTicket, tid)
    ticket.workflow_status = "cancelled"
    if owner:
        ticket.context_notes = json.dumps({
            "source_request": json.loads(ticket.context_notes or "{}").get("source_request"),
            "dispatch": {"key": f"pi-write-dispatch-{tid}", "owner": f"workflow:{run.id}"},
        })
    db.flush()
    return run.id, worker.id


def test_cancelled_ticket_is_refused_without_explicit_relaunch(store):
    from distr.core.work_intake.service import ticket_execution_precondition_error

    session, ids = store
    with session() as db:
        _cancelled_run(db, ids)
    with session() as db:
        assert "marked cancelled" in ticket_execution_precondition_error(db, ids[0])


def test_explicit_relaunch_releases_cancelled_ticket_and_keeps_history(store):
    from distr.core.work_intake.service import (
        prepare_cancelled_ticket_retry,
        ticket_execution_precondition_error,
    )

    session, ids = store
    tid = ids[0]
    with session() as db:
        run_id, worker_id = _cancelled_run(db, ids)
    with session() as db:
        assert prepare_cancelled_ticket_retry(db, tid, run_id) is True
    with session() as db:
        ticket = db.get(KanbanTicket, tid)
        assert ticket.workflow_status is None
        assert "dispatch" not in json.loads(ticket.context_notes or "{}")
        assert ticket_execution_precondition_error(db, tid) is None
        # The fresh run's worker can claim the ticket.
        assert ticket_execution_precondition_error(
            db, tid, claim=True, dispatch_owner="workflow:999999"
        ) is None
    with session() as db:
        assert db.get(AutoWorkflowRun, run_id).status == "cancelled"
        assert db.get(ProjectExecutionSession, worker_id).status == "failed"
        assert db.get(KanbanTicket, tid).lane.name == "In Progress"


def test_relaunch_does_not_release_when_previous_run_is_not_the_cancelled_latest(store):
    from distr.core.work_intake.service import prepare_cancelled_ticket_retry

    session, ids = store
    tid, wid, sid, bid = ids
    with session() as db:
        run_id, _ = _cancelled_run(db, ids)
        newer = AutoWorkflowRun(workflow_id=wid, ticket_id=tid, board_id=bid, status="failed",
                                completed_at=utc_now_naive(), run_data="{}")
        db.add(newer)
        db.flush()
    with session() as db:
        assert prepare_cancelled_ticket_retry(db, tid, run_id) is False
        assert db.get(KanbanTicket, tid).workflow_status == "cancelled"


def test_relaunch_keeps_a_dispatch_claim_owned_by_someone_else(store):
    from distr.core.work_intake.service import prepare_cancelled_ticket_retry

    session, ids = store
    tid = ids[0]
    with session() as db:
        run_id, _ = _cancelled_run(db, ids)
        ticket = db.get(KanbanTicket, tid)
        notes = json.loads(ticket.context_notes)
        notes["dispatch"]["owner"] = "session:424242"
        ticket.context_notes = json.dumps(notes)
    with session() as db:
        assert prepare_cancelled_ticket_retry(db, tid, run_id) is False
        assert db.get(KanbanTicket, tid).workflow_status == "cancelled"


def test_relaunch_does_not_reopen_a_closed_lane(store):
    from distr.core.work_intake.service import prepare_cancelled_ticket_retry

    session, ids = store
    tid = ids[0]
    with session() as db:
        run_id, _ = _cancelled_run(db, ids)
        db.get(KanbanLane, db.get(KanbanTicket, tid).lane_id).name = "Complete"
    with session() as db:
        assert prepare_cancelled_ticket_retry(db, tid, run_id) is False
        assert db.get(KanbanTicket, tid).workflow_status == "cancelled"


def test_failed_ticket_is_not_touched_by_cancelled_retry(store):
    from distr.core.work_intake.service import prepare_cancelled_ticket_retry

    session, ids = store
    tid = ids[0]
    with session() as db:
        run_id, _ = _cancelled_run(db, ids)
        db.get(KanbanTicket, tid).workflow_status = "failed"
    with session() as db:
        assert prepare_cancelled_ticket_retry(db, tid, run_id) is False
        assert db.get(KanbanTicket, tid).workflow_status == "failed"


def test_explicit_relaunch_drops_auto_selected_route_but_keeps_manual_thread_route(monkeypatch):
    from distr.core.workflow import relaunch_guard

    auto_route = {"backend": "pi", "model_provider": "ollama", "model": "qwen4:latest",
                  "source": "workflow_policy_free_local", "auto_detected": True}
    monkeypatch.setattr(relaunch_guard, "latest_thread_run", lambda c, w: {
        "id": 379, "status": "cancelled", "run_data": {"execution_route": auto_route},
    })
    resumed = relaunch_guard.relaunch_decision(6751, 436, "Retry ticket #522")
    assert resumed["allow"] is True and resumed["previous_run_id"] == 379
    assert "execution_route" not in resumed["inherit"]

    manual = {"route_mode": "manual", "backend": "pi", "provider": "openrouter",
              "model_name": "deepseek/deepseek-v4.1-flash-1214"}
    monkeypatch.setattr(relaunch_guard, "latest_thread_run", lambda c, w: {
        "id": 380, "status": "cancelled",
        "run_data": {"execution_route": auto_route, "model_route": manual},
    })
    kept = relaunch_guard.relaunch_decision(6751, 436, "resume")
    assert kept["inherit"]["execution_route"] == auto_route
    assert kept["inherit"]["model_route"] == manual
