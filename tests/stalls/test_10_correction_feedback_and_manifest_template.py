"""Run 391 / ticket 535: a validation-correction note written for one step's retry must not
leak into later steps. Ticket 532: the Pi manifest template must say excluded inventory
items need an approved exclusion whose item equals the inventory id.
"""
from __future__ import annotations

import json

from distr.core.db.workflow import AutoWorkflowRun, AutoWorkflowStep
from distr.core.workflow.router import StepRouter
from tests.stalls.conftest import seed_workflow_graph

CORRECTION = (
    "The previous result failed deterministic validation. Preserve every valid field from "
    "the prior result, correct only this finding, and return a complete replacement report; "
    "do not repeat the repository scan: Return the missing named handoff fields"
)


def _run_with_feedback(db, temp_git_repo, feedback):
    seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=3, ticket_count=1)
    step = seeded["steps"][1]
    run = AutoWorkflowRun(
        workflow_id=seeded["workflow"].id,
        ticket_id=seeded["tickets"][0].id,
        status="running",
        current_step_id=step.id,
        run_data=json.dumps({
            "feedback": feedback,
            "step_retry_counts": {str(step.id): 1},
            "last_validation_correction": {"step_id": step.id, "attempt": 1},
        }),
    )
    db.add(run)
    db.commit()
    return run.id, step.id


def test_passing_retry_clears_validation_correction_feedback(isolated_db, temp_git_repo):
    sf = isolated_db["session_factory"]
    with sf() as db:
        run_id, step_id = _run_with_feedback(db, temp_git_repo, CORRECTION)
        run = db.get(AutoWorkflowRun, run_id)
        step = db.get(AutoWorkflowStep, step_id)
        StepRouter._bounded_validation_retry(step, run, verified_passed=True, validation_snapshot={}, result="ok")
        db.commit()
        data = json.loads(db.get(AutoWorkflowRun, run_id).run_data)
    assert "feedback" not in data, f"Stale correction feedback leaked past the corrected step: {data.get('feedback')!r}"
    assert "last_validation_correction" not in data


def test_passing_retry_keeps_human_feedback(isolated_db, temp_git_repo):
    sf = isolated_db["session_factory"]
    with sf() as db:
        run_id, step_id = _run_with_feedback(db, temp_git_repo, "Please keep the diff minimal.")
        run = db.get(AutoWorkflowRun, run_id)
        step = db.get(AutoWorkflowStep, step_id)
        StepRouter._bounded_validation_retry(step, run, verified_passed=True, validation_snapshot={}, result="ok")
        db.commit()
        data = json.loads(db.get(AutoWorkflowRun, run_id).run_data)
    assert data.get("feedback") == "Please keep the diff minimal."


def test_excluded_inventory_item_needs_reason_and_matching_approved_exclusion():
    from distr.core.completion_protocol import validate_completion_manifest

    base = {
        "objective": "Ship feature",
        "inventory": [
            {"id": "policy_fix", "status": "verified", "evidence": ["tests pass"]},
            {"id": "live_image_call_browser", "status": "excluded", "reason": "deferred to Phase 14", "evidence": ["deferred to Phase 14"]},
        ],
        "negative_space_checks": [{"passed": True, "evidence": "checked"}],
        "journeys": [{"verified": True, "evidence": "passed"}],
        "blockers": [],
        "independent_audit": {"passed": True, "reviewed_against_original": True, "findings": []},
        "verdict": "complete",
    }
    mismatched = validate_completion_manifest({**base, "exclusions": [
        {"item": "live image call and Playwright browser verification", "approved": True, "reason": "deferred"}
    ]})
    assert mismatched.valid is False
    assert any("live_image_call_browser lacks an approved exclusion" in e for e in mismatched.errors)

    matched = validate_completion_manifest({**base, "exclusions": [
        {"item": "live_image_call_browser", "approved": True, "reason": "deferred"}
    ]})
    assert matched.valid is True, matched.errors

    unapproved = validate_completion_manifest({**base, "exclusions": [
        {"item": "live_image_call_browser", "approved": False, "reason": "deferred"}
    ]})
    assert unapproved.valid is False


def test_pi_manifest_template_requires_matching_exclusion_item(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from distr.core.project_cli_backends.registry import pi_helpers

    captured = []

    class _Stdout:
        async def readline(self):
            return b""

    class _Proc:
        pid = 99999
        returncode = 0
        stdout = _Stdout()
        stderr = None
        async def wait(self):
            return 0
        def terminate(self):
            pass
        def kill(self):
            pass

    async def _fake_exec(*cmd, **kw):
        captured.extend(cmd)
        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    task = SimpleNamespace(
        project_folder="/tmp", folder="/tmp", model="auto",
        adapter_options={"expected_outputs": ["completion_manifest"]},
        origin="workflow", chat_id=None, project_id=1, run_id=1, step_id=1, ticket_id=1,
        execution_session_id=1, board_id=1, working_dir="/tmp", timeout_seconds=60, env={},
    )
    asyncio.run(pi_helpers._finalize_pi_workflow_session(pi_path="pi", task=task, on_event=None))
    prompt = captured[-1]
    assert 'whose "item" is exactly that inventory "id"' in prompt
    assert '"approved": true' in prompt
