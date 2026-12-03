from __future__ import annotations

import contextlib
import json

import pytest
import distr.core.db.kanban  # noqa: F401
import distr.core.db.projects  # noqa: F401
import distr.core.db.workflow  # noqa: F401
from distr.core.db import Base
from distr.core.db.kanban import ProjectExecutionEvent, ProjectExecutionSession
from distr.core.db.projects import Project
from distr.core.kanban.project_execution import (
    cancel_execution_session,
    complete_execution_session,
    create_execution_session,
    execution_activity_message,
    format_execution_session_outcome,
)
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool


def test_failed_session_message_explains_quota_and_next_step():
    text = format_execution_session_outcome(
        "failed",
        "Error code: 402 - {'error': {'message': 'Insufficient credits. Add credits or subscribe.', 'code': 402}}",
    )
    assert "Project execution session failed." not in text
    assert "quota or billing" in text.lower() or "credits" in text.lower()
    assert "Settings" in text


def test_failed_session_message_without_error_still_says_what_to_do():
    text = format_execution_session_outcome("failed", "")
    assert "Project execution session failed." not in text
    assert "retry" in text.lower()
    assert "Settings" in text


def test_failed_session_message_explains_missing_folder():
    text = format_execution_session_outcome("failed", "The linked project folder is unavailable.")
    assert "Relink the project folder" in text
    assert "Project execution session failed." not in text


def test_legacy_generic_activity_is_replaced_with_the_real_error():
    text = execution_activity_message(
        "Project execution session failed.",
        "failed",
        "Error code: 402 - {'error': {'message': 'Insufficient credits', 'code': 402}}",
    )
    assert "Project execution session failed." not in text
    assert "quota or billing" in text.lower() or "credits" in text.lower()


def _factory():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


@contextlib.contextmanager
def _session_ctx(factory):
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def test_complete_execution_session_stores_plain_failure_on_the_event(monkeypatch, tmp_path):
    factory = _factory()
    monkeypatch.setattr("distr.core.orchestrator.get_session", lambda: _session_ctx(factory))
    monkeypatch.setattr("distr.core.kanban.project_execution.get_session", lambda: _session_ctx(factory))

    with _session_ctx(factory) as session:
        project = Project(name="Plain failure", folder_location=str(tmp_path), coding_backend="pi")
        session.add(project)
        session.flush()
        project_id = project.id

    session_id = create_execution_session(project_id=project_id, route_backend="pi", run_id=77, step_id=9)
    complete_execution_session(
        session_id,
        success=False,
        error="Error code: 402 - {'error': {'message': 'Insufficient credits', 'code': 402}}",
    )

    with _session_ctx(factory) as session:
        row = session.query(ProjectExecutionSession).filter_by(id=session_id).one()
        event = session.query(ProjectExecutionEvent).filter_by(session_id=session_id, event_type="session_failed").one()
        assert row.status == "failed"
        assert "Project execution session failed." not in event.message
        assert "quota or billing" in event.message.lower() or "credits" in event.message.lower()
        assert "Settings" in event.message


@pytest.mark.parametrize(
    ("route", "origin", "outcome", "other_owner", "expected"),
    [
        ("project_cli", "kanban_ticket", "completed", None, "completed"),
        ("project_cli", "kanban_ticket", "failed", None, "failed"),
        ("project_cli", "kanban_ticket", "blocked", None, "failed"),
        ("project_cli", "kanban_ticket", "cancelled", None, "cancelled"),
        ("project_cli", "workflow", "completed", None, "running"),
        ("ide_bridge", "kanban_ticket", "completed", None, "running"),
        ("project_cli", "kanban_ticket", "completed", "sibling", "running"),
        ("project_cli", "kanban_ticket", "completed", "other_ticket", "running"),
    ],
)
def test_execution_only_settles_matching_direct_cli_dispatch_before_timer(
    monkeypatch, route, origin, outcome, other_owner, expected,
):
    from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun, AutoWorkflowStep
    from distr.core.kanban import project_execution
    from distr.core.kanban.ticket_cli_memory import create_ticket_cli_dispatch_run

    factory = _factory()
    monkeypatch.setattr(project_execution, "get_session", lambda: _session_ctx(factory))
    monkeypatch.setattr(project_execution, "ensure_project_execution_tables", lambda: None)
    monkeypatch.setattr(project_execution, "_record_ticket_outcome", lambda *_: None)
    monkeypatch.setattr(project_execution, "_record_direct_stop", lambda *_: None)
    monkeypatch.setattr("distr.core.orchestration_events.emit_orchestration_event", lambda **_: None)
    monkeypatch.setattr("distr.core.kanban.canonical_packet.finish_packet", lambda *_: None)
    monkeypatch.setattr("distr.gui.web.workflow_events.increment_workflow_updated", lambda: None)

    with _session_ctx(factory) as session:
        workflow = AutoWorkflow(name="Fixture dispatch", workflow_type="project_cli", status="in_progress")
        session.add(workflow)
        session.flush()
        step = AutoWorkflowStep(workflow_id=workflow.id, status="running")
        session.add(step)
        session.flush()
        run_id = create_ticket_cli_dispatch_run(
            session, audit_workflow_id=workflow.id, step_id=step.id, ticket_id=77,
            project_id=7, board_id=None, ide_mode=False, backend_id="pi",
        )
        execution = ProjectExecutionSession(
            ticket_id=78 if other_owner == "other_ticket" else 77, project_id=7, run_id=run_id, workflow_id=workflow.id,
            step_id=step.id, route_type=route, origin=origin, status="running",
        )
        session.add(execution)
        if other_owner == "sibling":
            session.add(ProjectExecutionSession(
                ticket_id=77, project_id=7, run_id=run_id, workflow_id=workflow.id,
                step_id=step.id, route_type=route, origin=origin, status="running",
            ))
        session.flush()
        identity, step_id = execution.id, step.id

    observations = []

    def inspect_before_timer(session_id, finished_at):
        with _session_ctx(factory) as session:
            run = session.get(AutoWorkflowRun, run_id)
            step = session.get(AutoWorkflowStep, step_id)
            execution = session.get(ProjectExecutionSession, session_id)
            observations.append((execution.status, run.status, step.status, run.completed_at))
            if expected != "running":
                assert run.completed_at == finished_at
                assert json.loads(run.run_data)["worker_status"] == outcome

    monkeypatch.setattr(project_execution, "_settle_thread_timer", inspect_before_timer)
    if outcome == "cancelled":
        cancel_execution_session(identity)
    else:
        complete_execution_session(identity, success=outcome == "completed", status=outcome)
    assert len(observations) == 1
    assert observations[0][:3] == (outcome, expected, expected)
