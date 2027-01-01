"""H7: QA receipt integrity, gate-version stamping, and dry-run stale-evidence audit."""
from __future__ import annotations

import json
import subprocess

from distr.core.db.kanban import ProjectExecutionSession
from distr.core.db.time import utc_now_naive
from distr.core.db.workflow import AutoWorkflowRun, AutoWorkflowStepResult
from tests.stalls.conftest import seed_workflow_graph


def test_h7_new_qa_receipt_stamps_gate_version_and_checked_commit(isolated_db, temp_git_repo, tmp_path, monkeypatch):
    """VNX ledger_schema_version pattern: new receipts carry gate_version and checked_commit."""
    monkeypatch.setenv("DECISIONS_EVIDENCE_DIR", str(tmp_path / "evidence"))
    from distr.core.workflow.dispatcher.continuations import (
        QA_RECEIPT_GATE_VERSION,
        _record_workflow_qa_evidence_packet,
    )

    head = subprocess.check_output(
        ["git", "-C", str(temp_git_repo), "rev-parse", "HEAD"], text=True
    ).strip()

    sf = isolated_db["session_factory"]
    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=2, ticket_count=1)
        review_step = seeded["steps"][1]
        review_step.name = "Independently Review and Validate"
        review_step.config = json.dumps({"step_role": "review"})
        ticket = seeded["tickets"][0]
        run = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=seeded["board"].id,
            ticket_id=ticket.id,
            status="completed",
            current_step_id=review_step.id,
            started_at=utc_now_naive(),
            run_data=json.dumps({"project_id": seeded["project"].id}),
        )
        db.add(run)
        db.flush()
        db.add(ProjectExecutionSession(
            project_id=seeded["project"].id,
            workflow_id=seeded["workflow"].id,
            run_id=run.id,
            step_id=review_step.id,
            ticket_id=ticket.id,
            status="completed",
            started_at=utc_now_naive(),
            completed_at=utc_now_naive(),
        ))
        db.add(AutoWorkflowStepResult(
            run_id=run.id,
            step_id=review_step.id,
            status="passed",
            agent_response="Status: completed\nBlockers: none\n12 passed in 1.2s\nSHIP",
        ))
        db.commit()

        receipt = _record_workflow_qa_evidence_packet(
            db,
            ticket,
            run,
            {"project_id": seeded["project"].id},
            board_id=seeded["board"].id,
            project_id=seeded["project"].id,
        )
        assert receipt is not None
        notes = json.loads(ticket.context_notes or "{}")
        ev = notes["workflow_qa_evidence"]
        assert ev.get("gate_version") == QA_RECEIPT_GATE_VERSION
        assert ev.get("checked_commit") == head


def test_h7_dry_run_audit_rechecks_unstamped_receipts_flags_stale_and_isolates_unreadable(
    isolated_db, temp_git_repo
):
    """VNX gate_obligation_reopen_stale_evidence pattern: dry-run by default, isolates unreadable."""
    from distr.core.workflow.dispatcher.continuations import audit_ticket_qa_receipts

    sf = isolated_db["session_factory"]
    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=2, ticket_count=3)
        review_step = seeded["steps"][1]
        review_step.name = "Independently Review and Validate"
        review_step.config = json.dumps({"step_role": "review"})
        t_good, t_stale, t_corrupt = seeded["tickets"][0], seeded["tickets"][1], seeded["tickets"][2]

        # Ticket 1: old unstamped receipt whose underlying run DOES pass the tightened gate
        run_good = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=seeded["board"].id,
            ticket_id=t_good.id,
            status="completed",
            current_step_id=review_step.id,
            started_at=utc_now_naive(),
            run_data=json.dumps({}),
        )
        db.add(run_good)
        db.flush()
        db.add(AutoWorkflowStepResult(
            run_id=run_good.id,
            step_id=review_step.id,
            status="passed",
            agent_response="Status: completed\nBlockers: none\n8 passed in 0.8s\nSHIP",
        ))
        t_good.context_notes = json.dumps({
            "workflow_qa_evidence": {"run_id": run_good.id, "review_status": "passed"}
        })

        # Ticket 2: old unstamped receipt whose underlying run FAILS the tightened gate (tests failed)
        run_stale = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=seeded["board"].id,
            ticket_id=t_stale.id,
            status="completed",
            current_step_id=review_step.id,
            started_at=utc_now_naive(),
            run_data=json.dumps({}),
        )
        db.add(run_stale)
        db.flush()
        db.add(AutoWorkflowStepResult(
            run_id=run_stale.id,
            step_id=review_step.id,
            status="passed",
            agent_response="Status: completed\n2 failed, 3 passed\nBlockers: none",
        ))
        orig_stale_notes = json.dumps({
            "workflow_qa_evidence": {"run_id": run_stale.id, "review_status": "passed"}
        })
        t_stale.context_notes = orig_stale_notes

        # Ticket 3: unreadable/corrupt context_notes
        t_corrupt.context_notes = "{not valid json"
        db.commit()

        report = audit_ticket_qa_receipts(db, [t_good.id, t_stale.id, t_corrupt.id])
        assert report["dry_run"] is True
        by_id = {row["ticket_id"]: row for row in report["tickets"]}

        assert by_id[t_good.id]["status"] == "passed"
        assert by_id[t_good.id]["rechecked"] is True
        assert by_id[t_good.id]["unstamped"] is True

        assert by_id[t_stale.id]["status"] == "stale_failed"
        assert by_id[t_stale.id]["needs_rerun"] is True
        # Dry run must not mutate the ticket
        assert t_stale.context_notes == orig_stale_notes

        assert by_id[t_corrupt.id]["status"] == "unreadable"
        assert report["summary"]["unreadable"] == 1
        assert report["summary"]["stale_failed"] == 1
        assert report["summary"]["passed"] == 1
