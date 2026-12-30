"""Stall pattern: run 393 / ticket 522. Continuing from the run_briefing checkpoint
before the first step ever ran must NOT be deduped by the run-start / worktree-created
lifecycle audits (status 'running') logged against the first step.
"""
from __future__ import annotations

import json
from unittest.mock import patch

from distr.core.db.kanban import KanbanTicketAuditEntry, ProjectExecutionSession
from distr.core.db.workflow import AutoWorkflowRun
from distr.core.workflow.dispatcher import StepDispatcher
from tests.stalls.conftest import seed_workflow_graph


def _seed_briefing_run(db, temp_git_repo):
    seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=2, ticket_count=1)
    step_id = seeded["steps"][0].id
    ticket_id = seeded["tickets"][0].id
    run = AutoWorkflowRun(
        workflow_id=seeded["workflow"].id,
        board_id=seeded["board"].id,
        ticket_id=ticket_id,
        # continue_run sets status back to "running" before dispatching the first step
        status="running",
        current_step_id=step_id,
        run_data=json.dumps({
            "worktree_isolated": True,
            "worktree_path": str(temp_git_repo),
            "last_checkpoint_gate": "run_briefing",
        }),
    )
    db.add(run)
    db.flush()
    for summary, details in (
        ("Run started (workflow)", f"Workflow run {run.id} started."),
        (f"Isolated worktree created: {temp_git_repo}", f"Detached worktree {temp_git_repo} created."),
    ):
        db.add(KanbanTicketAuditEntry(
            ticket_id=ticket_id,
            run_id=run.id,
            step_id=step_id,
            execution_lane="workflow",
            status="running",
            summary=summary,
            details=details,
        ))
    db.commit()
    return run.id, step_id, ticket_id, seeded["project"].id


def _dispatch(step_id, run_id):
    dispatcher = StepDispatcher()
    with patch.object(dispatcher, "_load_step", return_value={"error": "SENTINEL_PASSED_DEDUPE"}) as mock_load:
        result = dispatcher.run_in_workflow(step_id, run_id)
    return result, mock_load


def test_continue_from_run_briefing_before_first_step_is_not_deduped(isolated_db, temp_git_repo):
    with isolated_db["session_factory"]() as db:
        run_id, step_id, _, _ = _seed_briefing_run(db, temp_git_repo)

    result, mock_load = _dispatch(step_id, run_id)

    assert not result.get("deduped"), (
        f"STALL REPRODUCED (run 393): continue from run_briefing was deduped before the first step ran: {result}"
    )
    assert mock_load.called and result.get("error") == "SENTINEL_PASSED_DEDUPE"


def test_continue_from_run_briefing_still_dedupes_when_step_session_active(isolated_db, temp_git_repo):
    """Guard: if the first step really is executing (active session), a duplicate dispatch is still deduped."""
    with isolated_db["session_factory"]() as db:
        run_id, step_id, ticket_id, project_id = _seed_briefing_run(db, temp_git_repo)
        db.add(ProjectExecutionSession(
            project_id=project_id,
            ticket_id=ticket_id,
            run_id=run_id,
            step_id=step_id,
            status="running",
        ))
        db.commit()

    result, _ = _dispatch(step_id, run_id)
    assert result.get("deduped") is True, f"Active session for the step must still dedupe: {result}"


def test_step_entered_running_audit_still_dedupes(isolated_db, temp_git_repo):
    """Guard: a real 'Step N entered running state.' audit on a running run still dedupes."""
    with isolated_db["session_factory"]() as db:
        run_id, step_id, ticket_id, _ = _seed_briefing_run(db, temp_git_repo)
        db.add(KanbanTicketAuditEntry(
            ticket_id=ticket_id,
            run_id=run_id,
            step_id=step_id,
            execution_lane="workflow",
            status="running",
            details=f"Step {step_id} entered running state.",
        ))
        db.commit()

    result, _ = _dispatch(step_id, run_id)
    assert result.get("deduped") is True, f"Step-start audit on a running run must still dedupe: {result}"
