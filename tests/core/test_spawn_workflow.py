"""Tests for dynamic ticket workflow spawning."""

from __future__ import annotations

import json

import distr.core.db.workflow  # noqa: F401
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from distr.core.db import Base
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
from distr.core.db.projects import Project
from distr.core.db.workflow import AutoWorkflow, AutoWorkflowStep
from distr.core.workflow.spawn_workflow import spawn_workflow_for_ticket


@pytest.fixture()
def db_factory(tmp_path, monkeypatch):
    # Load dispatch dependencies before replacing the canonical provider, so
    # import-time aliases cannot retain this fixture's discarded database.
    import distr.core.workflow.development_threads
    import distr.core.workflow.work_dispatch
    import distr.core.workflow.development_harness
    import distr.core.workflow.development_control
    import distr.core.incoming.media

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    def _get_session():
        from contextlib import contextmanager

        @contextmanager
        def ctx():
            session = factory()
            try:
                yield session
                session.commit()
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()

        return ctx()

    monkeypatch.setattr("distr.core.workflow.spawn_workflow.get_session", _get_session)
    monkeypatch.setattr("distr.core.workflow.service.get_session", _get_session)
    monkeypatch.setattr("distr.core.workflow.import_export.get_session", _get_session)
    monkeypatch.setattr("distr.core.workflow.loop_presets.get_session", _get_session)
    monkeypatch.setattr("distr.core.db.get_session", _get_session)
    return factory


def test_spawn_workflow_for_ticket_creates_steps_and_links(db_factory, monkeypatch):
    session = db_factory()
    try:
        project = Project(name="Spawn test project", folder_location="/tmp/spawn-test")
        session.add(project)
        board = KanbanBoard(name="Spawn board", default_project_id=None)
        session.add(board)
        session.flush()
        lane = KanbanLane(board_id=board.id, name="Ready", position=0)
        session.add(lane)
        session.flush()
        ticket = KanbanTicket(
            lane_id=lane.id,
            title="Spawn me a workflow",
            description="Acceptance: green marker file exists",
            linked_project_id=project.id,
        )
        session.add(ticket)
        session.commit()
        ticket_id = ticket.id
    finally:
        session.close()

    marker_cmd = "echo spawned-ok"

    dispatched: list[dict] = []

    def fake_start(workflow_id, **kwargs):
        dispatched.append({"workflow_id": workflow_id, **kwargs})
        return {"run_id": 999, "status": "running"}

    monkeypatch.setattr(
        "distr.core.workflow.service.start_workflow_run",
        fake_start,
    )

    result = spawn_workflow_for_ticket(
        ticket_id,
        steps=[
            {
                "position": 0,
                "name": "Spawn smoke",
                "action_type": "run_command",
                "instruction": "Echo ok",
                "config": {"command": marker_cmd, "timeout_seconds": 5},
            }
        ],
        workflow_input={"slug": "spawn-e2e-smoke", "skip_human_checkpoints": True},
        start_run=True,
        skip_human_checkpoints=True,
    )

    assert result["success"] is True
    assert result["reused"] is False
    # Spec 01 P0a (line 18): a source-less ticket waits until the owner's go/UI start.
    assert result["run_id"] is None
    assert result["status"] == "queued" and result["waiting_for"] == "owner_go"
    assert not dispatched
    from distr.core.work_intake.service import record_ui_ticket_request
    with db_factory() as db:
        record_ui_ticket_request(db.get(KanbanTicket, ticket_id), "/tickets/tickets/{ticket_id}/spawn-workflow")
        db.commit()
    from distr.core.workflow.spawn_workflow import _start_ticket_run
    result.update(_start_ticket_run(result["workflow_id"], ticket_id=ticket_id, board_id=None,
                                   skip_human_checkpoints=True, run_metadata=None, dispatch_async=False))
    assert result["run_id"] == 999
    assert result["step_count"] == 1
    assert dispatched

    session = db_factory()
    try:
        linked = session.query(KanbanTicket).filter(KanbanTicket.id == ticket_id).first()
        assert linked.linked_workflow_id == result["workflow_id"]
        steps = (
            session.query(AutoWorkflowStep)
            .filter(AutoWorkflowStep.workflow_id == result["workflow_id"])
            .all()
        )
        assert len(steps) == 1
        assert steps[0].name == "Spawn smoke"
        wf = session.query(AutoWorkflow).filter(AutoWorkflow.id == result["workflow_id"]).first()
        data = json.loads(wf.workflow_input or "{}")
        assert data.get("spawned_for_ticket_id") == ticket_id
    finally:
        session.close()


def test_spawn_reuses_existing_linked_workflow(db_factory, monkeypatch):
    session = db_factory()
    try:
        wf = AutoWorkflow(name="UI Development", workflow_input="{}")
        session.add(wf)
        session.flush()
        board = KanbanBoard(name="Reuse board")
        session.add(board)
        session.flush()
        lane = KanbanLane(board_id=board.id, name="Ready", position=0)
        session.add(lane)
        session.flush()
        ticket = KanbanTicket(lane_id=lane.id, title="Fix UI button colour", linked_workflow_id=wf.id)
        session.add(ticket)
        session.commit()
        ticket_id = ticket.id
        workflow_id = wf.id
    finally:
        session.close()

    from distr.core.workflow.loop_presets import apply_loop_preset

    assert apply_loop_preset(workflow_id, "Development", mode="replace")["success"] is True

    monkeypatch.setattr(
        "distr.core.workflow.service.start_workflow_run",
        lambda *a, **k: {"run_id": 42, "status": "running"},
    )

    result = spawn_workflow_for_ticket(ticket_id, start_run=True)
    assert result["success"] is True
    assert result["reused"] is True
    assert result["workflow_id"] == workflow_id
    # Spec 01 P0a (line 18): source-less existing tickets need a human start.
    assert result["run_id"] is None
    assert result["status"] == "queued" and result["waiting_for"] == "owner_go"
    from distr.core.work_intake.service import record_ui_ticket_request
    with db_factory() as db:
        record_ui_ticket_request(db.get(KanbanTicket, ticket_id), "/tickets/tickets/{ticket_id}/spawn-workflow")
        db.commit()
    result = spawn_workflow_for_ticket(ticket_id, start_run=True)
    assert result["run_id"] == 42
