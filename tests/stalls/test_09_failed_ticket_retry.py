"""Failed/cancelled workflow-backed tickets must be releasable for an explicit retry
(thread 'Retry ticket #<id>' or run-ticket-group), while still-active runs stay guarded.
"""
from __future__ import annotations

import json

import pytest

from distr.core.db.kanban import KanbanTicket, ProjectExecutionSession
from distr.core.db.workflow import AutoWorkflowRun
from distr.core.work_intake.service import (
    latest_stopped_ticket_run_id,
    prepare_cancelled_ticket_retry,
    ticket_execution_precondition_error,
)
from tests.stalls.conftest import seed_workflow_graph


def _seed(db, temp_git_repo, *, run_status, ticket_status):
    seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=2, ticket_count=1)
    ticket = seeded["tickets"][0]
    ticket.workflow_status = ticket_status
    ticket.context_notes = json.dumps({"dispatch": {"key": f"pi-write-dispatch-{ticket.id}", "owner": "workflow:0"}})
    run = AutoWorkflowRun(
        workflow_id=seeded["workflow"].id,
        board_id=seeded["board"].id,
        ticket_id=ticket.id,
        status=run_status,
        current_step_id=seeded["steps"][0].id,
        run_data=json.dumps({}),
    )
    db.add(run)
    db.flush()
    notes = json.loads(ticket.context_notes)
    notes["dispatch"]["owner"] = f"workflow:{run.id}"
    ticket.context_notes = json.dumps(notes)
    db.commit()
    return ticket.id, run.id


@pytest.mark.parametrize("status", ["failed", "cancelled"])
def test_explicit_retry_releases_failed_or_cancelled_ticket(isolated_db, temp_git_repo, status):
    sf = isolated_db["session_factory"]
    with sf() as db:
        ticket_id, run_id = _seed(db, temp_git_repo, run_status=status, ticket_status=status)
        before = ticket_execution_precondition_error(db, ticket_id)
        assert isinstance(before, str) and "Review its result before retrying" in before

        assert latest_stopped_ticket_run_id(db, ticket_id) == run_id
        assert prepare_cancelled_ticket_retry(db, ticket_id, run_id) is True
        db.commit()

        ticket = db.get(KanbanTicket, ticket_id)
        assert ticket.workflow_status is None
        assert "dispatch" not in json.loads(ticket.context_notes or "{}")
        after = ticket_execution_precondition_error(db, ticket_id)
        assert not (isinstance(after, str) and "Review its result before retrying" in after), after
        # Prior run history is untouched.
        assert db.get(AutoWorkflowRun, run_id).status == status


def test_retry_release_refuses_when_ticket_has_active_run(isolated_db, temp_git_repo):
    sf = isolated_db["session_factory"]
    with sf() as db:
        ticket_id, run_id = _seed(db, temp_git_repo, run_status="failed", ticket_status="failed")
        db.add(AutoWorkflowRun(
            workflow_id=db.get(AutoWorkflowRun, run_id).workflow_id,
            ticket_id=ticket_id,
            status="running",
            run_data=json.dumps({}),
        ))
        db.commit()
        assert prepare_cancelled_ticket_retry(db, ticket_id, run_id) is False
        assert db.get(KanbanTicket, ticket_id).workflow_status == "failed"


def test_retry_release_refuses_when_worker_session_still_open(isolated_db, temp_git_repo):
    sf = isolated_db["session_factory"]
    with sf() as db:
        ticket_id, run_id = _seed(db, temp_git_repo, run_status="failed", ticket_status="failed")
        db.add(ProjectExecutionSession(project_id=1, ticket_id=ticket_id, run_id=run_id, status="running"))
        db.commit()
        assert prepare_cancelled_ticket_retry(db, ticket_id, run_id) is False


def test_latest_stopped_ticket_run_id_ignores_active_latest_run(isolated_db, temp_git_repo):
    sf = isolated_db["session_factory"]
    with sf() as db:
        ticket_id, run_id = _seed(db, temp_git_repo, run_status="failed", ticket_status="failed")
        db.add(AutoWorkflowRun(workflow_id=db.get(AutoWorkflowRun, run_id).workflow_id, ticket_id=ticket_id, status="waiting", run_data=json.dumps({})))
        db.commit()
        assert latest_stopped_ticket_run_id(db, ticket_id) is None


def test_ticket_group_dispatch_releases_failed_ticket(isolated_db, temp_git_repo, monkeypatch):
    """run-ticket-group on a ticket whose last run failed must get past the failed-ticket guard."""
    from distr.core.workflow import work_dispatch

    sf = isolated_db["session_factory"]
    with sf() as db:
        ticket_id, run_id = _seed(db, temp_git_repo, run_status="failed", ticket_status="failed")

    seen = {}

    def _stop_after_precondition(**kwargs):
        with sf() as db:
            seen["workflow_status"] = db.get(KanbanTicket, ticket_id).workflow_status
        raise _Sentinel()

    class _Sentinel(Exception):
        pass

    monkeypatch.setattr(work_dispatch, "_resolve_scope", _stop_after_precondition)
    try:
        result = work_dispatch.dispatch_work_item(
            workflow_id=1,
            ticket_id=ticket_id,
            source_type="ticket_group",
            run_metadata={},
            dispatch_async=False,
            _session_provider=isolated_db["get_session"],
        )
    except _Sentinel:
        result = {"passed_guard": True}
    with sf() as db:
        status = db.get(KanbanTicket, ticket_id).workflow_status
    assert result.get("passed_guard") or "Review its result before retrying" not in str(result.get("error") or ""), result
    assert status is None, f"ticket-group retry did not release failed ticket: {status!r} result={result}"
