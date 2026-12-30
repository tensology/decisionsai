"""Stall patterns: deadlock between steps, infinite correction/bounce loop (2196<->2195 like run 390),
and context truncation mid-step losing the instruction.
"""
from __future__ import annotations

import json

from distr.core.db.workflow import AutoWorkflowRun
from distr.core.workflow.context_limits import truncate_step_result
from distr.core.workflow.router import StepRouter
from tests.stalls.conftest import seed_workflow_graph


def test_deadlock_between_steps_waiting_on_each_other(isolated_db, temp_git_repo):
    """A cyclic dependency graph (step A -> B -> A) must be detected and rejected, never deadlocking."""
    from distr.core.workflow import durable_scheduler

    # Check if durable_scheduler detects cycles in wave/step dependencies.
    if hasattr(durable_scheduler, "build_waves") or hasattr(durable_scheduler, "schedule_waves"):
        fn = getattr(durable_scheduler, "build_waves", None) or getattr(durable_scheduler, "schedule_waves")
        cyclic = [
            {"id": "A", "depends_on": ["B"]},
            {"id": "B", "depends_on": ["A"]},
        ]
        try:
            res = fn(cyclic)
        except Exception:
            return  # Clean cycle rejection
        assert isinstance(res, dict) and (res.get("cycle") or res.get("error") or res.get("deadlock")), (
            f"Cycle was not flagged as error/deadlock: {res}"
        )
        return

    # Also test StepRouter with a direct 2-step passing cycle A -> B -> A.
    sf = isolated_db["session_factory"]
    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=2, ticket_count=1)
        s1, s2 = seeded["steps"][0], seeded["steps"][1]
        s1.on_pass_goto = s2.id
        s2.on_pass_goto = s1.id  # Direct mutual cycle A <-> B
        run = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=seeded["board"].id,
            ticket_id=seeded["tickets"][0].id,
            status="running",
            current_step_id=s1.id,
            run_data=json.dumps({}),
        )
        db.add(run)
        db.commit()
        run_id, s1_id, s2_id = run.id, s1.id, s2.id

    router = StepRouter()
    ended = False
    cur = s1_id
    for _ in range(12):
        dec = router.route(cur, "passed cleanly", True, run_id, skip_wait=True)
        if dec.get("action") == "end_run":
            ended = True
            break
        cur = dec.get("step_id")
    assert ended, (
        "STALL/DEADLOCK REPRODUCED: 2-step cycle A -> B -> A routed 12 times without cycle/deadlock termination!"
    )


def test_infinite_correction_bounce_loop_has_max_cap(isolated_db, temp_git_repo):
    """Run 390: 2196 (fail) -> 2195 (pass) -> 2196 (fail) bouncing must hit a max loop cap and terminate."""
    sf = isolated_db["session_factory"]
    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=2, ticket_count=1)
        fix_step, verify_step = seeded["steps"][0], seeded["steps"][1]
        fix_step.name = "Fix Defects"
        verify_step.name = "Verify"
        fix_step.on_pass_goto = verify_step.id
        verify_step.on_fail_goto = fix_step.id
        verify_step.on_pass_goto = -1

        run = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=seeded["board"].id,
            ticket_id=seeded["tickets"][0].id,
            status="running",
            current_step_id=verify_step.id,
            run_data=json.dumps({}),
        )
        db.add(run)
        db.commit()
        run_id, fix_id, verify_id = run.id, fix_step.id, verify_step.id

    router = StepRouter()
    ended = False
    cur = verify_id
    bounces = 0
    for _ in range(16):
        if cur == verify_id:
            dec = router.route(verify_id, "Verification failed: test still red.", False, run_id, skip_wait=True)
        else:
            dec = router.route(fix_id, "Applied fix.", True, run_id, skip_wait=True)
            bounces += 1
        if dec.get("action") == "end_run" or dec.get("action") == "wait":
            ended = True
            break
        cur = dec.get("step_id")

    assert ended, (
        f"STALL/INFINITE-LOOP REPRODUCED (run 390): Verify<->Fix bounced {bounces} times without hitting a max loop cap!"
    )


def test_context_truncation_preserves_step_instruction():
    """Mid-step context truncation of huge output must preserve key tail/instruction markers rather than silently dropping them."""
    marker = "CRITICAL_STEP_INSTRUCTION_DO_NOT_DROP_9941"
    huge_payload = ("A" * 80_000) + "\n" + marker
    truncated = truncate_step_result(huge_payload)
    assert len(truncated) < len(huge_payload), "Expected truncation on 80KB payload"
    assert marker in truncated, (
        "STALL/TRUNCATION REPRODUCED: truncate_step_result head-clipped the payload and silently dropped "
        "the trailing critical instruction/error marker!"
    )

