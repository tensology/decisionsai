"""Watcher-reported stall patterns:
(a) Run 390 step 2196: completion-manifest exclusion-contract mismatch failing passing work (24 passed tests).
(b) Runs 385 & 386: queued orchestrator_correction_attempts never draining or surviving after run failed.
(c) Run 391: saving a steering note on a waiting run leaves run.status='waiting' without re-dispatching.
"""
from __future__ import annotations

import json
from unittest.mock import patch

from distr.core.completion_protocol import validate_completion_manifest
from distr.core.db.orchestrator import OrchestratorCorrectionAttempt, OrchestratorValidationRecord
from distr.core.db.workflow import AutoWorkflowRun
from distr.core.orchestrator import create_correction_attempt, list_correction_attempts
from distr.core.workflow.dispatcher import StepDispatcher, complete_run
from distr.core.workflow.run_steer_and_active import apply_run_harness_steer
from tests.stalls.conftest import seed_workflow_graph


def test_completion_manifest_deferred_exclusion_does_not_fail_passing_work():
    """Run 390 step 2196: passing work (24 tests green) with an explicit deferred-by-ticket exclusion
    (live-image-and-playwright) must NOT fail the completion manifest and bounce back to correction.
    """
    manifest = {
        "objective": "Plan 30 Phase 13 — Fix false block on image tool policy",
        "verdict": "complete",
        "inventory": [
            {
                "id": "policy-unit-and-property-tests",
                "status": "verified",
                "evidence": ["pytest: 24 passed; git diff --check clean"],
            },
            {
                "id": "live-image-and-playwright",
                "status": "excluded",
                "reason": "Ticket explicitly defers Playwright/controlled live-image verification to later phase.",
            },
        ],
        "negative_space_checks": [
            {"check": "secret scan & scope diff", "passed": True, "evidence": "0 secrets, 3 scoped files only"}
        ],
        "journeys": [
            {"name": "policy evaluation", "verified": True, "evidence": "24 passed"}
        ],
        "independent_audit": {"passed": True, "reviewed_against_original": True, "findings": []},
        "exclusions": ["live-image-and-playwright"],
    }
    # Strict rule: plain-string exclusion WITHOUT contract approval MUST still be rejected
    rejected = validate_completion_manifest(manifest)
    assert not rejected.valid
    # With explicit ticket/step contract approved_deferred, it normalises and passes
    res = validate_completion_manifest(manifest, approved_deferred={"live-image-and-playwright"})
    assert res.valid and res.complete, (
        f"Completion manifest rejected contract-approved deferred exclusion: errors={res.errors}"
    )


def test_queued_correction_attempts_drain_or_cancel_when_run_fails(isolated_db, temp_git_repo):
    """Runs 385 & 386: queued OrchestratorCorrectionAttempt rows must NOT sit in status='queued' after the run fails."""
    sf = isolated_db["session_factory"]
    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=2, ticket_count=1)
        run = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=seeded["board"].id,
            ticket_id=seeded["tickets"][0].id,
            status="running",
            current_step_id=seeded["steps"][0].id,
            run_data=json.dumps({}),
        )
        db.add(run)
        db.flush()
        vr = OrchestratorValidationRecord(
            workflow_id=seeded["workflow"].id,
            run_id=run.id,
            step_id=seeded["steps"][0].id,
            ticket_id=seeded["tickets"][0].id,
            board_id=seeded["board"].id,
            project_id=seeded["project"].id,
            validation_type="llm_judgment",
            verdict="fail",
            caller_passed=False,
            verified_passed=False,
        )
        db.add(vr)
        db.commit()
        run_id, vr_id = run.id, vr.id

    attempt_id = create_correction_attempt(
        validation_record_id=vr_id,
        target_backend="pi",
        target_model="deepseek/deepseek-v4.1-flash-1214",
        correction_packet={"reason": "step failed"},
        status="queued",
    )
    assert attempt_id is not None

    # Now terminalize the run as failed (as happened to runs 385 & 386).
    complete_run(run_id, "failed")

    queued = list_correction_attempts(run_id=run_id, status="queued")
    assert queued == [], (
        f"STALL REPRODUCED (runs 385/386): {len(queued)} OrchestratorCorrectionAttempt row(s) still sitting "
        f"in status='queued' after run {run_id} already failed!"
    )


def test_saved_steering_note_resumes_and_redispatches_waiting_run(isolated_db, temp_git_repo):
    """Run 391: saving a steering note on a waiting run must transition it out of 'waiting' and re-dispatch."""
    sf = isolated_db["session_factory"]
    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=2, ticket_count=1)
        step_id = seeded["steps"][0].id
        run = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=seeded["board"].id,
            ticket_id=seeded["tickets"][0].id,
            status="waiting",
            current_step_id=step_id,
            run_data=json.dumps({
                "waiting_kind": "control_interrupt",
                "waiting_prompt": "The step has failed twice. Should I change approach, change worker, or stop?",
                "execution_route": {"backend": "pi", "model": "deepseek/deepseek-v4.1-flash-1214"},
            }),
        )
        db.add(run)
        db.commit()
        run_id = run.id

    dispatched = []

    def _fake_dispatch(self, s_id, r_id):
        dispatched.append((s_id, r_id))
        return {"success": True}

    with patch("distr.core.project_cli_backends.harness.steer_harness", return_value={"success": True, "delivered": False, "method": "queued", "backend_id": "pi"}):
        with patch.object(StepDispatcher, "run_in_workflow", _fake_dispatch):
            res = apply_run_harness_steer(
                run_id,
                "Change approach. Keep pi / deepseek-v4.1-flash-1214. Worktree is clean.",
                source="control_interrupt",
            )

    with sf() as db:
        run = db.get(AutoWorkflowRun, run_id)
        final_status = run.status

    assert final_status != "waiting" or dispatched, (
        f"STALL REPRODUCED (run 391): apply_run_harness_steer saved steering note (res={res}) "
        f"but left run.status={final_status!r} and never re-dispatched the waiting run!"
    )

