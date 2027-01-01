"""Stall patterns: dedupe after continue (run 389), cross-run step status dedupe (run 387),
and cancelled run blocking retry.
"""
from __future__ import annotations

import json
from unittest.mock import patch

from distr.core.db.kanban import KanbanTicketAuditEntry
from distr.core.db.workflow import AutoWorkflowRun
from distr.core.workflow.dispatcher import StepDispatcher, _cleanup_run, start_workflow_run
from tests.stalls.conftest import seed_workflow_graph


def test_dedupe_after_continue_from_blocked_or_needs_input(isolated_db, temp_git_repo):
    """Run 389: resuming a worktree-isolated step after blocked/needs_input must NOT be deduped."""
    sf = isolated_db["session_factory"]
    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=2, ticket_count=1)
        wf_id = seeded["workflow"].id
        step_id = seeded["steps"][0].id
        ticket_id = seeded["tickets"][0].id
        board_id = seeded["board"].id

        run = AutoWorkflowRun(
            workflow_id=wf_id,
            board_id=board_id,
            ticket_id=ticket_id,
            status="running",  # _resume_worker_needs_input sets status="running" before dispatch
            current_step_id=step_id,
            run_data=json.dumps({
                "worktree_isolated": True,
                "worktree_path": str(temp_git_repo),
            }),
        )
        db.add(run)
        db.flush()
        run_id = run.id

        db.add(KanbanTicketAuditEntry(
            ticket_id=ticket_id,
            run_id=run_id,
            step_id=step_id,
            execution_lane="workflow",
            status="running",
            details=f"Step {step_id} entered running state.",
        ))
        db.add(KanbanTicketAuditEntry(
            ticket_id=ticket_id,
            run_id=run_id,
            step_id=step_id,
            execution_lane="workflow",
            status="blocked",
            details="Worker needs input before continuing.",
        ))
        db.commit()

    dispatcher = StepDispatcher()
    # Stop cleanly right after the dedupe check via _load_step sentinel so real dedupe logic runs end-to-end.
    with patch.object(dispatcher, "_load_step", return_value={"error": "SENTINEL_PASSED_DEDUPE"}) as mock_load:
        result = dispatcher.run_in_workflow(step_id, run_id)

    assert not result.get("deduped"), (
        f"STALL REPRODUCED (run 389): resuming after status='blocked' was falsely deduped: {result}"
    )
    assert mock_load.called and result.get("error") == "SENTINEL_PASSED_DEDUPE"


def test_cross_run_step_status_dedupe(isolated_db, temp_git_repo):
    """Run 387: Run 2 reaching a shared step_id while Run 1 set step.status='running' must NOT be deduped."""
    sf = isolated_db["session_factory"]
    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=2, ticket_count=2)
        wf_id = seeded["workflow"].id
        step = seeded["steps"][0]
        step.status = "running"  # Shared AutoWorkflowStep row mutated by Run 1
        step_id = step.id
        board_id = seeded["board"].id
        t1_id, t2_id = seeded["tickets"][0].id, seeded["tickets"][1].id

        run1 = AutoWorkflowRun(
            workflow_id=wf_id,
            board_id=board_id,
            ticket_id=t1_id,
            status="running",
            current_step_id=step_id,
            run_data=json.dumps({}),
        )
        run2 = AutoWorkflowRun(
            workflow_id=wf_id,
            board_id=board_id,
            ticket_id=t2_id,
            status="running",
            current_step_id=step_id,
            run_data=json.dumps({}),
        )
        db.add_all([run1, run2])
        db.commit()
        run2_id = run2.id

    dispatcher = StepDispatcher()
    with patch.object(dispatcher, "_load_step", return_value={"error": "SENTINEL_PASSED_DEDUPE"}) as mock_load:
        result = dispatcher.run_in_workflow(step_id, run2_id)

    assert not result.get("deduped"), (
        f"STALL REPRODUCED (run 387): Run 2 was cross-run deduped by Run 1's shared step.status='running': {result}"
    )
    assert mock_load.called and result.get("error") == "SENTINEL_PASSED_DEDUPE"


def test_cancelled_run_does_not_block_retry(isolated_db, temp_git_repo):
    """A cancelled run on a ticket must not block starting a fresh retry run."""
    sf = isolated_db["session_factory"]
    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=2, ticket_count=1)
        wf_id = seeded["workflow"].id
        step_id = seeded["steps"][0].id
        ticket_id = seeded["tickets"][0].id
        board_id = seeded["board"].id

        # The fixture's step_type is CLI, but action_type defaults to agent_instruction.
        # Match the actual retry path without starting a provider, indexer or MCP watcher.
        for step in seeded["steps"]:
            step.action_type = "send_to_project_cli"
        cancelled = AutoWorkflowRun(
            workflow_id=wf_id,
            board_id=board_id,
            ticket_id=ticket_id,
            status="cancelled",
            current_step_id=step_id,
            run_data=json.dumps({"cancel_reason": "Operator cancelled stalled run"}),
        )
        db.add(cancelled)
        db.commit()

    with patch.object(StepDispatcher, "run_in_workflow", return_value={"success": True}):
        res = start_workflow_run(
            workflow_id=wf_id,
            board_id=board_id,
            ticket_id=ticket_id,
            dispatch_async=False,
        )

    try:
        assert "error" not in res, f"Cancelled run blocked retry: {res}"
        assert res.get("run_id") is not None, f"Expected fresh run_id on retry, got: {res}"
        assert res["run_id"] != cancelled.id
    finally:
        if res.get("run_id") is not None:
            _cleanup_run(res["run_id"])

