"""Rerunning a ticket must finalize the same way when earlier evidence files exist.

A previous run's verified-release receipt or validation packet cannot make the
next run fail with FileExistsError. Post-step bookkeeping crashes after every
step passed must not mark the run failed or say the workflow could not finish.
"""
from __future__ import annotations

import json
from subprocess import check_output

from hypothesis import HealthCheck, given, settings as hyp_settings
from hypothesis import strategies as st
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from distr.core.db import Base
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
from distr.core.db.projects import Project
from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun, AutoWorkflowStep, AutoWorkflowStepResult
from distr.core.kanban.released_evidence import record_verified_release
from distr.core.kanban.run_evidence import build_canonical_evidence_packet
from distr.core.kanban.ticket_workflow_engagement import build_run_done_message
from distr.core.kanban.validation import ticket_evidence_dir
from distr.core.workflow.post_execution import finalize_routing_bookkeeping_error

_HYP = dict(
    max_examples=12,
    deadline=None,
    database=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)


def review_nonce():
    import uuid

    return uuid.uuid4().hex


def _git(repo, *args):
    return check_output(["git", "-C", str(repo), *args]).decode().strip()


def _release_fixture(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_EVIDENCE_DIR", str(tmp_path / "evidence"))
    monkeypatch.setenv("DECISIONSAI_INTERNAL_API_TOKEN", "local-fixture-token-not-for-deployment")
    repo = tmp_path / f"repo-{id(tmp_path)}-{review_nonce()}"
    repo.mkdir()
    _git(repo, "init", "--initial-branch=main")
    _git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
         "commit", "--allow-empty", "-m", "Fixture release")
    revision = _git(repo, "rev-parse", "HEAD")
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    project = Project(name="Fixture", folder_location=str(repo))
    board = KanbanBoard(name="Fixture board")
    lane = KanbanLane(name="QA", board=board)
    ticket = KanbanTicket(title="Released correction", lane=lane, context_notes='{"check":"Passed"}')
    db.add_all((project, board, ticket))
    db.flush()
    ticket.linked_project_id = project.id
    review = {
        "board_id": board.id,
        "revision": revision,
        "note_keys": ["check"],
        "review": "Verified the deployed fixture and its test.",
        "owner_request": "Move verified work.",
    }
    return db, ticket, project, review


@hyp_settings(**_HYP)
@given(reruns=st.integers(min_value=1, max_value=4))
def test_rerunning_ticket_with_existing_evidence_finalizes_like_first_run(tmp_path, monkeypatch, reruns):
    db, ticket, project, review = _release_fixture(tmp_path, monkeypatch)
    try:
        first = record_verified_release(ticket, project, target="qa", **review)
        receipt = ticket_evidence_dir(ticket.id) / "verified-release-qa.json"
        assert receipt.is_file()
        packet = build_canonical_evidence_packet(
            ticket.id,
            board_id=review["board_id"],
            project_id=project.id,
            evidence={
                "tests_executed": True,
                "tests_passed": True,
                "tests_failed": False,
                "exit_codes_recorded": True,
                "diff_present": True,
                "checks": [{"name": "pytest", "passed": True, "exit_code": 0}],
                "run_status": "completed",
            },
        )
        assert packet is not None
        for _ in range(reruns):
            again = record_verified_release(ticket, project, target="qa", **review)
            assert again["target"] == first["target"]
            assert again["revision"] == first["revision"]
            rebuilt = build_canonical_evidence_packet(
                ticket.id,
                board_id=review["board_id"],
                project_id=project.id,
                evidence={
                    "tests_executed": True,
                    "tests_passed": True,
                    "tests_failed": False,
                    "exit_codes_recorded": True,
                    "diff_present": True,
                    "checks": [{"name": "pytest", "passed": True, "exit_code": 0}],
                    "run_status": "completed",
                },
            )
            assert rebuilt is not None
            assert receipt.is_file()
    finally:
        db.close()


def test_post_step_routing_crash_after_passed_steps_is_not_failed(monkeypatch):
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    def session_factory():
        return Session()

    monkeypatch.setattr("distr.core.workflow.post_execution.get_session", session_factory)
    completed = {}

    def fake_complete(run_id, status="completed", **_kwargs):
        completed["status"] = status
        with Session() as db:
            run = db.get(AutoWorkflowRun, run_id)
            run.status = status
            db.commit()
        return True

    monkeypatch.setattr("distr.core.workflow.dispatcher.complete_run", fake_complete)

    with Session() as db:
        workflow = AutoWorkflow(name="QA rerun")
        db.add(workflow)
        db.flush()
        steps = []
        for index in range(6):
            step = AutoWorkflowStep(workflow_id=workflow.id, position=index, name=f"Step {index}")
            db.add(step)
            steps.append(step)
        db.flush()
        run = AutoWorkflowRun(workflow_id=workflow.id, status="running", run_data="{}")
        db.add(run)
        db.flush()
        for step in steps:
            db.add(AutoWorkflowStepResult(step_id=step.id, run_id=run.id, status="passed", agent_response="ok"))
        db.commit()
        run_id = run.id
        last_step = steps[-1].id

    finalize_routing_bookkeeping_error(run_id, last_step, FileExistsError("verified-release-qa.json"))
    assert completed["status"] == "blocked"
    with Session() as db:
        run = db.get(AutoWorkflowRun, run_id)
        data = json.loads(run.run_data or "{}")
        assert run.status != "failed"
        assert "bookkeeping_error" in data["terminal_warning"]
    message = build_run_done_message(
        ticket_title="H2H",
        status="blocked",
        warning=data["terminal_warning"],
    )
    assert "couldn't finish" not in message.lower()
    assert "passed" in message.lower()
