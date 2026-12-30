"""Stall patterns: checkpoint waits with no approver/timeout, and step_review approved with no next dispatch."""
from __future__ import annotations

import json
from unittest.mock import patch

from distr.core.db.workflow import AutoWorkflowRun
from distr.core.workflow import run_briefing
from distr.core.workflow.dispatcher import StepDispatcher
from distr.core.workflow.dispatcher.continuations import _handle_step_review_response
from tests.stalls.conftest import seed_workflow_graph


def test_checkpoint_wait_has_auto_approve_or_bounded_timeout(isolated_db, temp_git_repo):
    """Routine passing step_review must auto-approve OR set an explicit timeout/expiry, never hang forever."""
    sf = isolated_db["session_factory"]
    with sf() as db:
        seeded = seed_workflow_graph(
            db,
            project_folder=str(temp_git_repo),
            human_checkpoints=True,
            step_count=2,
            ticket_count=1,
        )
        wf_id = seeded["workflow"].id
        s1, s2 = seeded["steps"][0], seeded["steps"][1]
        run = AutoWorkflowRun(
            workflow_id=wf_id,
            board_id=seeded["board"].id,
            ticket_id=seeded["tickets"][0].id,
            status="running",
            current_step_id=s1.id,
            run_data=json.dumps({"human_checkpoints": True}),
        )
        db.add(run)
        db.commit()
        run_id, s1_id, s2_id = run.id, s1.id, s2.id

    paused = run_briefing.maybe_pause_before_next_step(
        run_id=run_id,
        completed_step_id=s1_id,
        passed=True,
        result_text="Step 1 passed cleanly with all checks green.",
        next_step_id=s2_id,
    )
    if paused is False:
        return  # Routine checkpoint auto-approved — no stall!

    with sf() as db:
        run = db.get(AutoWorkflowRun, run_id)
        data = json.loads(run.run_data or "{}")
        has_timeout = any(
            k in data for k in ("checkpoint_timeout_at", "wait_timeout_seconds", "expires_at", "auto_approve_at")
        )
        assert run.status != "waiting" or has_timeout, (
            "STALL REPRODUCED: routine passing step_review paused indefinitely in status='waiting' "
            "with no auto-approve and no timeout/expiry metadata!"
        )


def test_step_review_approved_always_dispatches_next_step(isolated_db, temp_git_repo):
    """Approving a step_review wait must leave 'waiting' and actually dispatch the next step."""
    sf = isolated_db["session_factory"]
    with sf() as db:
        seeded = seed_workflow_graph(
            db,
            project_folder=str(temp_git_repo),
            human_checkpoints=True,
            step_count=2,
            ticket_count=1,
        )
        wf_id = seeded["workflow"].id
        s1_id, s2_id = seeded["steps"][0].id, seeded["steps"][1].id
        run = AutoWorkflowRun(
            workflow_id=wf_id,
            board_id=seeded["board"].id,
            ticket_id=seeded["tickets"][0].id,
            status="running",
            current_step_id=s1_id,
            run_data=json.dumps({"human_checkpoints": True}),
        )
        db.add(run)
        db.commit()
        run_id = run.id

    # Put the run into a real step_review wait using Decisions' own enter_step_review_wait.
    run_briefing.enter_step_review_wait(
        run_id=run_id,
        step_id=s1_id,
        passed=True,
        result_text="Step 1 done cleanly.",
        next_step_id=s2_id,
        next_step_name="Step 2",
    )

    dispatched = []

    def _fake_run_in_workflow(self, step_id, r_id):
        dispatched.append((step_id, r_id))
        return {"success": True}

    with patch.object(StepDispatcher, "run_in_workflow", _fake_run_in_workflow):
        res = _handle_step_review_response(run_id, "approve")

    with sf() as db:
        run = db.get(AutoWorkflowRun, run_id)
        final_status = run.status

    assert final_status != "waiting", f"STALL REPRODUCED: Run stayed stuck in waiting after step_review approval: {res}"
    assert dispatched, (
        f"STALL REPRODUCED: step_review approved (status={final_status}) but next step {s2_id} was never dispatched: res={res}"
    )

