"""Jupiter Pass-1 review gate fixes (before Wave 1 rerun):
1. Blocker check treats "none" / "no blockers" / "none for ticket ..." / "0 blockers" as clear.
2. Optional manifest fields (`completion_gaps`, `check_results`, `end_to_end_journeys`) do not
   fail a passing review/polish step that has `Status: completed` and `Blockers: none`.
3. Browser evidence is only required when the change touches UI files (backend-only diffs never
   trigger "Fresh browser evidence was not produced.").
4. Workflow close-out writes a signed QA evidence receipt (`verified-release-qa.json`) for
   non-canonical board tickets so G1 passes cleanly on move to QA.
"""
from __future__ import annotations

import json

from tests.stalls.conftest import seed_workflow_graph


def test_blocker_check_treats_none_and_no_blockers_variants_as_clear():
    from distr.core.workflow.router import _release_hold_findings

    for blocker_line in (
        "Blockers: none",
        "Blockers: None.",
        "Blockers: No blockers.",
        "Blockers: No ticket blockers.",
        "Blockers: none for ticket #532; pre-existing unrelated failure logged elsewhere",
        "Blockers: none (out-of-scope note only)",
        "Blockers: 0 blockers",
        "Blockers: zero blockers",
    ):
        text = f"review_findings: Pass.\nship_verdict: SHIP\nStatus: completed\n{blocker_line}\n"
        assert _release_hold_findings(text, {"step_role": "review"}) == [], blocker_line

    # Real blockers MUST still hold
    real_blocker = "review_findings: Fail.\nStatus: completed\nBlockers: Missing auth check on /api/delete.\n"
    findings = _release_hold_findings(real_blocker, {"step_role": "review"})
    assert any("blocker" in f.lower() for f in findings), findings


def test_optional_manifest_fields_do_not_fail_passing_review():
    from distr.core.workflow.router import _missing_expected_outputs

    compact_passing_review = (
        "review_findings: No ticket blockers.\n"
        "ship_verdict: PASS\n"
        "Status: completed\n"
        "Summary: All focused tests passed.\n"
        "Commands run: pytest tests/core/test_sitemap_phase1.py -q (27 passed)\n"
        "Blockers: none\n"
    )
    expected = [
        "review_findings",
        "coverage_ledger_audit",
        "negative_space_audit",
        "end_to_end_journeys",
        "end_to_end_evidence",
        "completion_gaps",
        "check_results",
        "copy_manifest_if_applicable",
        "ui_acceptance_contract_if_applicable",
        "ship_verdict",
    ]
    assert _missing_expected_outputs(compact_passing_review, expected) == []


def test_browser_evidence_only_required_when_change_touches_ui():
    from distr.core.workflow.router import _release_hold_findings

    # Backend-only diff: even if reviewer mentions "Playwright was not run", do not hold
    backend_review = (
        "review_findings: No ticket blockers.\n"
        "browser_evidence: Playwright was not run because this is backend Python only.\n"
        "ship_verdict: PASS\n"
        "Status: completed\n"
        "Blockers: none\n"
    )
    assert _release_hold_findings(
        backend_review,
        {"step_role": "review"},
        touched_files=["distr/core/planning/project_scan_sitemap.py", "tests/core/test_sitemap_phase1.py"],
    ) == []

    # UI diff: a blocked browser report MUST still hold
    ui_review = (
        "review_findings: Checked JS diff.\n"
        "browser_evidence: Playwright could not launch because the server crashed.\n"
        "Status: completed\n"
        "Blockers: none\n"
    )
    findings = _release_hold_findings(
        ui_review,
        {"step_role": "review"},
        touched_files=["distr/gui/web/static/development/planning/shot-timeline.js"],
    )
    assert "Fresh browser evidence was not produced." in findings


def test_workflow_closeout_writes_qa_evidence_packet_for_g1(isolated_db, temp_git_repo):
    from distr.core.db.kanban import ProjectExecutionSession
    from distr.core.db.time import utc_now_naive
    from distr.core.db.workflow import AutoWorkflowRun, AutoWorkflowStepResult
    from distr.core.kanban.released_evidence import read_verified_release
    from distr.core.kanban.validation import require_validation_lane
    from distr.core.workflow.dispatcher.continuations import _record_workflow_qa_evidence_packet

    with isolated_db["session_factory"]() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=2, ticket_count=1)
        ticket = seeded["tickets"][0]
        board = seeded["board"]
        project = seeded["project"]
        review_step = seeded["steps"][1]
        review_step.name = "Independently review and validate the change"
        review_step.config = json.dumps({"step_role": "review"})
        run = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=board.id,
            ticket_id=ticket.id,
            status="completed",
            current_step_id=review_step.id,
            run_data=json.dumps({
                "project_id": project.id,
                "result_packet": {"summary": "All review and polish checks passed."},
            }),
        )
        db.add(run)
        db.flush()
        now = utc_now_naive()
        db.add(ProjectExecutionSession(
            project_id=project.id,
            ticket_id=ticket.id,
            run_id=run.id,
            step_id=review_step.id,
            status="completed",
            started_at=now,
            completed_at=now,
        ))
        db.add(AutoWorkflowStepResult(
            step_id=review_step.id,
            run_id=run.id,
            status="passed",
            agent_response=(
                "review_findings: No ticket blockers.\n"
                "Tests run: pytest tests/core/test_example.py -q -> 12 passed\n"
                "ship_verdict: PASS\n"
                "Status: completed\n"
                "Blockers: none\n"
            ),
        ))
        db.commit()

        recorded = _record_workflow_qa_evidence_packet(
            db,
            ticket,
            run,
            json.loads(run.run_data),
            board_id=board.id,
            project_id=project.id,
        )
        assert recorded is not None
        notes = json.loads(ticket.context_notes)
        assert notes["workflow_qa_evidence"]["review_status"] == "passed"
        assert notes["workflow_qa_evidence"]["test_evidence"], notes["workflow_qa_evidence"]
        receipt = read_verified_release(ticket, board_id=board.id, project_id=project.id, target="qa")
        assert receipt is not None
        # G1 close-out validation to QA must now pass without raising ValidationBlocked
        assert require_validation_lane(ticket.id, "QA", board_id=board.id, project_id=project.id, ticket=ticket) is True


def test_workflow_closeout_refuses_receipt_when_tests_failed_or_review_open(isolated_db, temp_git_repo):
    import pytest
    from distr.core.db.workflow import AutoWorkflowRun, AutoWorkflowStepResult
    from distr.core.kanban.released_evidence import read_verified_release
    from distr.core.kanban.validation import ValidationBlocked, require_validation_lane
    from distr.core.workflow.dispatcher.continuations import _record_workflow_qa_evidence_packet

    # Case 1: Open / missing review (no passed review step result) -> no receipt, G1 holds
    with isolated_db["session_factory"]() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=2, ticket_count=2)
        t_open, t_failed_tests = seeded["tickets"][0], seeded["tickets"][1]
        board = seeded["board"]
        project = seeded["project"]
        review_step = seeded["steps"][1]
        review_step.name = "Independently review and validate the change"
        review_step.config = json.dumps({"step_role": "review"})

        run_open = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=board.id,
            ticket_id=t_open.id,
            status="completed",
            current_step_id=review_step.id,
            run_data=json.dumps({"project_id": project.id}),
        )
        run_fail = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=board.id,
            ticket_id=t_failed_tests.id,
            status="completed",
            current_step_id=review_step.id,
            run_data=json.dumps({"project_id": project.id}),
        )
        db.add_all([run_open, run_fail])
        db.flush()
        # Open review: latest review result is failed
        db.add(AutoWorkflowStepResult(
            step_id=review_step.id,
            run_id=run_open.id,
            status="failed",
            agent_response="review_findings: Missing validation.\nBlockers: Open bug.\n",
        ))
        # Failed tests inside ticket scope even if status says passed
        db.add(AutoWorkflowStepResult(
            step_id=review_step.id,
            run_id=run_fail.id,
            status="passed",
            agent_response=(
                "review_findings: No ticket blockers.\n"
                "Tests run: pytest tests/core/test_example.py -q -> 3 failed, 2 passed\n"
                "ship_verdict: PASS\n"
                "Status: completed\n"
                "Blockers: none\n"
            ),
        ))
        db.commit()

        assert _record_workflow_qa_evidence_packet(
            db, t_open, run_open, json.loads(run_open.run_data), board_id=board.id, project_id=project.id,
        ) is None
        assert read_verified_release(t_open, board_id=board.id, project_id=project.id, target="qa") is None
        with pytest.raises(ValidationBlocked, match="G1"):
            require_validation_lane(t_open.id, "QA", board_id=board.id, project_id=project.id, ticket=t_open)

        assert _record_workflow_qa_evidence_packet(
            db, t_failed_tests, run_fail, json.loads(run_fail.run_data), board_id=board.id, project_id=project.id,
        ) is None
        assert read_verified_release(t_failed_tests, board_id=board.id, project_id=project.id, target="qa") is None
        with pytest.raises(ValidationBlocked, match="G1"):
            require_validation_lane(t_failed_tests.id, "QA", board_id=board.id, project_id=project.id, ticket=t_failed_tests)


def test_step_dispatcher_does_not_dedupe_reentry_after_terminated_session(isolated_db, temp_git_repo, monkeypatch):
    """If an earlier attempt on step_id died (e.g. SIGKILL) leaving 'Step X entered running state.'
    as the newest audit row for (run, step), re-entering step_id must NOT be silently deduped.
    """
    from distr.core.db.kanban import KanbanTicketAuditEntry, ProjectExecutionSession
    from distr.core.db.time import utc_now_naive
    from distr.core.db.workflow import AutoWorkflowRun
    from distr.core.workflow.dispatcher.step_dispatcher import StepDispatcher

    with isolated_db["session_factory"]() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=2, ticket_count=1)
        step = seeded["steps"][1]
        run = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=seeded["board"].id,
            ticket_id=seeded["tickets"][0].id,
            status="running",
            current_step_id=step.id,
            run_data=json.dumps({}),
        )
        db.add(run)
        db.flush()
        db.add(KanbanTicketAuditEntry(
            ticket_id=seeded["tickets"][0].id,
            run_id=run.id,
            step_id=step.id,
            execution_lane="workflow",
            status="running",
            summary="Started",
            details=f"Step {step.id} entered running state.",
        ))
        now = utc_now_naive()
        db.add(ProjectExecutionSession(
            project_id=seeded["project"].id,
            ticket_id=seeded["tickets"][0].id,
            run_id=run.id,
            step_id=step.id,
            status="failed",
            error="SIGKILL",
            started_at=now,
            completed_at=now,
        ))
        db.commit()
        run_id, step_id = run.id, step.id

    disp = StepDispatcher()
    reached_load = []
    monkeypatch.setattr(disp, "_load_step", lambda sid, db=None: (reached_load.append(sid) or {"error": "stop-after-dedupe-check"}))
    res = disp.run_in_workflow(step_id, run_id)
    assert not res.get("deduped"), res
    assert reached_load == [step_id]

