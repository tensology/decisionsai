"""Wave 1 stall tests:
- .hypothesis cache ignored by read-only workspace snapshot (run 396 / #532)
- _release_hold_findings false positives on passing reviews (run 393 / #522)
- read_only_exec allows `node --check` (run 395 / #535)
- read-only review prompt includes exact test command and prevents browser needs_input deadlock (run 395 / #535)
- resume_from_feedback tolerates shared AutoWorkflowStep.status overwritten by parallel run (steer race / run 394)
- per-step TOOL_ROUNDS_MAX override and review-role default (80 rounds) in run_limits
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from tests.stalls.conftest import seed_workflow_graph


def test_read_only_snapshot_ignores_hypothesis_cache(tmp_path):
    from distr.core.project_cli_backends.registry.pi_helpers import (
        _workspace_state_delta,
        _workspace_state_snapshot,
    )

    (tmp_path / "app.py").write_text("x = 1\n")
    before = _workspace_state_snapshot(str(tmp_path))
    hyp = tmp_path / ".hypothesis" / "constants"
    hyp.mkdir(parents=True)
    (hyp / "006e7d5a6220ae1a").write_text("cache\n")
    after = _workspace_state_snapshot(str(tmp_path))
    delta = _workspace_state_delta(before, after)
    assert delta["changed"] is False, delta


def test_release_hold_findings_allows_no_ticket_blockers_completion_gaps():
    from distr.core.workflow.router import _release_hold_findings

    passing_review = (
        "review_findings: Pass with non-blocking notes.\n"
        "completion_gaps: No ticket blockers. Notes/design-link remap is not implemented as a persisted migration.\n"
        "browser_evidence: N/A — backend sitemap builder only.\n"
        "ship_verdict: PASS for ticket #522\n"
        "Status: completed\n"
        "Blockers: none\n"
    )
    assert _release_hold_findings(passing_review, {"step_role": "review"}) == []

    passing_final_polish = (
        "final_fixes: N/A — no release-blocking defects.\n"
        "completion_gaps: None for ticket #532. Out-of-scope note: replace nothing not covered.\n"
        "ship_verdict: SHIP\n"
        "Status: completed\n"
        "Blockers: none for ticket scope; note pre-existing unrelated failure elsewhere\n"
    )
    assert _release_hold_findings(passing_final_polish, {"step_role": "final_polish"}) == []

    failing_review = (
        "review_findings: Missing required endpoint validation.\n"
        "completion_gaps: Endpoint validation is not implemented.\n"
        "Status: completed\n"
        "Blockers: none\n"
    )
    findings = _release_hold_findings(failing_review, {"step_role": "review"})
    assert any("completion gaps" in f.lower() for f in findings), findings


def test_release_hold_findings_allows_na_browser_evidence_and_no_crossline_match():
    from distr.core.workflow.router import _release_hold_findings

    passing_non_ui = (
        "completion_gaps: None blocking. Non-blocking coverage note: full repository suite was not run.\n"
        "browser_evidence: N/A — no UI/JavaScript/CSS files changed; Playwright was not run.\n"
        "visual_claim_verdicts: N/A — no visual claims.\n"
        "ship_verdict: SHIP ticket #522\n"
        "Status: completed\n"
        "Blockers: none\n"
    )
    assert _release_hold_findings(passing_non_ui, {"step_role": "review"}) == []

    blocked_ui = (
        "browser_evidence: Playwright could not launch because the server crashed.\n"
        "Status: completed\n"
        "Blockers: none\n"
    )
    findings = _release_hold_findings(
        blocked_ui,
        {"step_role": "review"},
        touched_files=["distr/gui/web/static/app.js"],
    )
    assert "Fresh browser evidence was not produced." in findings
    # Unknown touched files are not treated as a UI change.
    assert _release_hold_findings(blocked_ui, {"step_role": "review"}) == []


def test_read_only_exec_allows_node_check():
    root = Path(__file__).resolve().parents[2]
    src = (root / "distr/core/project_cli_backends/pi_extensions/read_only_exec.ts").read_text()
    # Extract the node SAFE_COMMANDS regex and verify --check is permitted
    match = re.search(r"(/\^node\\s\+.*?\$/),", src)
    assert match is not None, "Could not find node SAFE_COMMANDS regex in read_only_exec.ts"
    pattern = match.group(1)
    assert "--check" in pattern, f"node --check must be allowlisted in read_only_exec.ts: {pattern}"


def test_read_only_pi_prompt_includes_test_cmd_and_no_browser_deadlock(tmp_path):
    from distr.core.project_cli_backends.base import ProjectTask
    from distr.core.project_cli_backends.registry.pi_helpers import _pi_print_command

    task = ProjectTask(
        project_id=9,
        project_name="DecisionsAI",
        folder=str(tmp_path),
        instruction="Review the diff.",
        origin="workflow",
        adapter_options={"read_only_expected": True, "step_role": "review"},
    )
    cmd = _pi_print_command("/usr/local/bin/pi", task)
    sys_idx = cmd.index("--append-system-prompt")
    sys_prompt = cmd[sys_idx + 1]
    assert "Never search /Users" in sys_prompt
    assert "needs_input" in sys_prompt and "Playwright" in sys_prompt


def test_resume_from_feedback_survives_shared_step_status_race(isolated_db, temp_git_repo, monkeypatch):
    from distr.core.db.workflow import AutoWorkflowRun
    from distr.core.workflow.router import StepRouter

    with isolated_db["session_factory"]() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=2, ticket_count=2)
        step = seeded["steps"][0]
        # Parallel run B overwrote the shared AutoWorkflowStep.status to "running"
        step.status = "running"
        run_a = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=seeded["board"].id,
            ticket_id=seeded["tickets"][0].id,
            status="waiting",
            current_step_id=step.id,
            run_data=json.dumps({
                "waiting_kind": "step_review",
                "waiting_result": "prior output",
                "waiting_passed": False,
            }),
        )
        db.add(run_a)
        db.commit()
        run_a_id = run_a.id
        step_id = step.id

    router = StepRouter()
    monkeypatch.setattr(router, "route", lambda *a, **k: {"action": "next_step", "step_id": step_id})
    decision = router.resume_from_feedback(step_id, run_a_id, "Proceed with slice T1.")
    assert decision.get("action") == "next_step", decision


def test_run_limits_supports_per_step_override_and_review_default(isolated_db, temp_git_repo):
    from distr.core.db.workflow import AutoWorkflowRun
    from distr.core.workflow.run_limits import (
        TOOL_ROUNDS_MAX_VERIFY_DEPLOY,
        resolve_run_limits,
        run_limits_for_scope,
    )

    direct = resolve_run_limits(
        ticket={"TOOL_ROUNDS_MAX": 45},
        run={"TOOL_ROUNDS_MAX": 55},
        step={"TOOL_ROUNDS_MAX": 70},
    )
    assert direct.tool_rounds == 70
    assert direct.sources["TOOL_ROUNDS_MAX"] == "step"

    with isolated_db["session_factory"]() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=2, ticket_count=1)
        step0, step1 = seeded["steps"][0], seeded["steps"][1]
        run = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=seeded["board"].id,
            ticket_id=seeded["tickets"][0].id,
            status="running",
            current_step_id=step0.id,
            run_data=json.dumps({
                "run_limits": {
                    "TOOL_ROUNDS_MAX": 50,
                    "steps": {str(step0.id): {"TOOL_ROUNDS_MAX": 65}},
                }
            }),
        )
        db.add(run)
        db.commit()

        step_override = run_limits_for_scope(run_id=run.id, step_id=step0.id, session=db)
        assert step_override.tool_rounds == 65

        review_default = run_limits_for_scope(run_id=run.id, step_id=step1.id, step_role="review", session=db)
        assert review_default.tool_rounds == TOOL_ROUNDS_MAX_VERIFY_DEPLOY


def test_resume_worker_needs_input_survives_shared_step_status_race(isolated_db, temp_git_repo, monkeypatch):
    from distr.core.db.workflow import AutoWorkflowRun
    from distr.core.workflow.dispatcher import continuations

    with isolated_db["session_factory"]() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=2, ticket_count=2)
        step = seeded["steps"][0]
        # Another parallel run overwrote the shared AutoWorkflowStep.status to "running"
        step.status = "running"
        run_a = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=seeded["board"].id,
            ticket_id=seeded["tickets"][0].id,
            status="waiting",
            current_step_id=step.id,
            run_data=json.dumps({
                "waiting_kind": "worker_needs_input",
                "worker_question": "Need clarification.",
            }),
        )
        db.add(run_a)
        db.commit()
        run_a_id = run_a.id
        step_id = step.id

    dispatched = []

    class _FakeDispatcher:
        def run_in_workflow(self, s_id, r_id):
            dispatched.append((s_id, r_id))
            return {"started": True}

    monkeypatch.setattr(continuations._d(), "StepDispatcher", _FakeDispatcher)
    res = continuations._resume_worker_needs_input(run_a_id, "Proceed with slice T1.")
    assert res.get("success") is True, res
    assert dispatched == [(step_id, run_a_id)]


def test_expected_output_aliases_accept_commands_run_and_blockers():
    from distr.core.workflow.router import _missing_expected_outputs

    review = (
        "review_findings: No ticket blockers.\n"
        "coverage_ledger_audit: Verified.\n"
        "negative_space_audit: Checked.\n"
        "end_to_end_evidence: Verified.\n"
        "project_release_findings: None.\n"
        "security_audit: None.\n"
        "browser_evidence: N/A.\n"
        "visual_claim_verdicts: N/A.\n"
        "ship_verdict: PASS.\n"
        "Commands run: pytest -q (27 passed)\n"
        "Blockers: none\n"
    )
    expected = [
        "review_findings",
        "coverage_ledger_audit",
        "negative_space_audit",
        "end_to_end_evidence",
        "completion_gaps",
        "project_release_findings",
        "check_results",
        "security_audit",
        "browser_evidence",
        "visual_claim_verdicts",
        "ship_verdict",
    ]
    assert _missing_expected_outputs(review, expected) == []


def test_routine_internal_defect_correction_does_not_nag_human(isolated_db, temp_git_repo, monkeypatch):
    from distr.core.db.workflow import AutoWorkflowRun
    from distr.core.workflow import run_briefing

    monkeypatch.setattr(run_briefing, "enter_step_review_wait", lambda **kw: "paused")
    with isolated_db["session_factory"]() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=3, ticket_count=1)
        s_review, s_correct, s_other = seeded["steps"][0], seeded["steps"][1], seeded["steps"][2]
        s_review.name = "Independently review and validate the change"
        s_correct.name = "Correct defects found by validation"
        s_other.name = "Final polish"
        run = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=seeded["board"].id,
            ticket_id=seeded["tickets"][0].id,
            status="running",
            current_step_id=s_review.id,
            run_data=json.dumps({
                "run_settings": {"human_checkpoints": True},
                "consecutive_step_failures": 1,
            }),
        )
        db.add(run)
        db.commit()
        run_id, s_rev_id, s_cor_id, s_oth_id = run.id, s_review.id, s_correct.id, s_other.id

    # Routine review -> Correct defects auto-continues without nagging
    assert run_briefing.maybe_pause_before_next_step(
        run_id=run_id, completed_step_id=s_rev_id, passed=False, result_text="Found 1 blocker.", next_step_id=s_cor_id
    ) is False

    # Failed step advancing to a non-correction step STILL pauses
    assert run_briefing.maybe_pause_before_next_step(
        run_id=run_id, completed_step_id=s_rev_id, passed=False, result_text="Found 1 blocker.", next_step_id=s_oth_id
    ) is True

    # Repeated consecutive failures (>=2) STILL escalate to human
    with isolated_db["session_factory"]() as db:
        run = db.get(AutoWorkflowRun, run_id)
        run.run_data = json.dumps({
            "run_settings": {"human_checkpoints": True},
            "consecutive_step_failures": 2,
        })
        db.commit()
    assert run_briefing.maybe_pause_before_next_step(
        run_id=run_id, completed_step_id=s_rev_id, passed=False, result_text="Still failing.", next_step_id=s_cor_id
    ) is True



