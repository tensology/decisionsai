"""Behavior tests for orchestrator coordination remediations.

Each test drives a real entry point: start_workflow_run, continue_waiting_step,
complete_run, startup recovery, intake ingest, automation finalize/reconcile,
heartbeat health, and suggestion store actions.
"""

from __future__ import annotations

import json
import time
from datetime import timedelta
from unittest.mock import patch

from distr.core.db.automation import Automation, AutomationRun
from distr.core.db.kanban import KanbanTicket, ProjectExecutionSession
from distr.core.db.time import utc_now_naive
from distr.core.db.workflow import AutoWorkflowRun, AutoWorkflowStepResult
from distr.core.work_intake import WorkIntake, WorkIntakeAction
from distr.core.work_intake.service import OrchestratorIntakeService
from distr.core.workflow.dispatcher import continue_waiting_step, start_workflow_run
from distr.core.workflow.dispatcher.continuations import complete_run
from distr.core.workflow.dispatcher.recovery import (
    _cleanup_orphaned_runs_on_startup,
    live_workflow_workers_present,
)
from tests.stalls.conftest import seed_workflow_graph


def _add_briefing_card(run_id: int, step_id: int) -> None:
    from sqlalchemy import text
    from distr.core.workflow.interactions import _ensure_table, engine

    _ensure_table()
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO workflow_interactions "
                "(token, workflow_id, run_id, step_id, kind, allowed_actions, status, created_at, expires_at) "
                "VALUES (:t, (SELECT workflow_id FROM auto_workflow_runs WHERE id=:r), :r, :s, "
                "'run_briefing', '[\"approve\"]', 'pending', :now, :exp)"
            ),
            {
                "t": f"tok-{run_id}",
                "r": run_id,
                "s": step_id,
                "now": time.time(),
                "exp": time.time() + 86400,
            },
        )


def test_start_workflow_run_waits_for_briefing_and_does_not_dispatch(
    isolated_db, temp_git_repo, monkeypatch
):
    from distr.core.workflow import dispatcher

    dispatched = []
    monkeypatch.setattr(
        dispatcher,
        "_dispatch_workflow_step",
        lambda *a, **k: dispatched.append(a) or {"started": True},
    )
    monkeypatch.setattr(
        "distr.core.workflow.run_briefing.routine_checkpoint_skip_enabled",
        lambda: False,
    )
    with isolated_db["session_factory"]() as db:
        seeded = seed_workflow_graph(
            db,
            project_folder=str(temp_git_repo),
            human_checkpoints=True,
            step_count=2,
        )
        workflow_id = seeded["workflow"].id
        ticket_id = seeded["tickets"][0].id
        board_id = seeded["board"].id

    result = start_workflow_run(
        workflow_id,
        board_id=board_id,
        ticket_id=ticket_id,
        run_metadata={"run_settings": {"human_checkpoints": True}, "routine_low_risk": False},
        dispatch_async=False,
    )
    assert result.get("waiting_kind") == "run_briefing", result
    assert dispatched == []
    with isolated_db["session_factory"]() as db:
        run = db.get(AutoWorkflowRun, result["run_id"])
        data = json.loads(run.run_data or "{}")
    assert run.status == "waiting"
    assert data.get("waiting_kind") == "run_briefing"


def test_briefing_gate_failure_does_not_start_first_step(isolated_db, temp_git_repo, monkeypatch):
    from distr.core.workflow import dispatcher
    from distr.core.workflow import run_briefing

    dispatched = []
    monkeypatch.setattr(
        dispatcher,
        "_dispatch_workflow_step",
        lambda *a, **k: dispatched.append(a) or {"started": True},
    )
    monkeypatch.setattr(
        run_briefing,
        "enter_run_briefing_wait",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("briefing store down")),
    )
    monkeypatch.setattr(run_briefing, "routine_checkpoint_skip_enabled", lambda: False)
    with isolated_db["session_factory"]() as db:
        seeded = seed_workflow_graph(
            db,
            project_folder=str(temp_git_repo),
            human_checkpoints=True,
        )
        workflow_id = seeded["workflow"].id
        ticket_id = seeded["tickets"][0].id
        board_id = seeded["board"].id

    result = start_workflow_run(
        workflow_id,
        board_id=board_id,
        ticket_id=ticket_id,
        run_metadata={"run_settings": {"human_checkpoints": True}, "routine_low_risk": False},
        dispatch_async=False,
    )
    assert dispatched == []
    assert result.get("waiting_kind") == "run_briefing", result
    assert "briefing" in str(result.get("error") or "").lower()


def test_continue_refuses_start_when_approval_card_missing(isolated_db, temp_git_repo, monkeypatch):
    from distr.core.workflow import dispatcher
    from distr.core.workflow.dispatcher import continuations

    monkeypatch.setattr(
        __import__("distr.core.workflow.interactions", fromlist=["engine"]),
        "engine",
        isolated_db["engine"],
    )
    dispatched = []
    monkeypatch.setattr(dispatcher, "_dispatch_workflow_step", lambda *a, **k: dispatched.append(a) or {"started": True})
    monkeypatch.setattr(continuations._d(), "_dispatch_workflow_step", lambda *a, **k: dispatched.append(a) or {"started": True})

    with isolated_db["session_factory"]() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), human_checkpoints=True)
        step = seeded["steps"][0]
        run = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=seeded["board"].id,
            ticket_id=seeded["tickets"][0].id,
            status="waiting",
            current_step_id=step.id,
            run_data=json.dumps({"waiting_kind": "run_briefing", "pending_first_step_id": step.id}),
        )
        db.add(run)
        db.commit()
        run_id = run.id

    result = continue_waiting_step(run_id)
    assert result.get("status_code") == 409
    assert dispatched == []


def test_complete_run_report_pass_then_g1_fails_canonical_ticket(isolated_db, temp_git_repo):
    with isolated_db["session_factory"]() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=2)
        ticket = seeded["tickets"][0]
        in_progress = next(lane for lane in [seeded.get("in_progress")] if lane) if seeded.get("in_progress") else None
        from distr.core.db.kanban import KanbanLane
        in_progress = (
            db.query(KanbanLane)
            .filter(KanbanLane.board_id == seeded["board"].id, KanbanLane.name == "In Progress")
            .one()
        )
        ticket.lane_id = in_progress.id
        ticket.context_notes = json.dumps({
            "contract": {"defect": True, "visual": False, "high_risk": False, "read_only": False},
        })
        review = seeded["steps"][1]
        review.name = "Independently review and validate the change"
        review.config = json.dumps({"step_role": "review"})
        run = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=seeded["board"].id,
            ticket_id=ticket.id,
            status="running",
            current_step_id=review.id,
            run_data=json.dumps({"project_id": seeded["project"].id}),
        )
        db.add(run)
        db.flush()
        db.add(AutoWorkflowStepResult(
            step_id=review.id,
            run_id=run.id,
            status="passed",
            agent_response="review_findings: ok\nStatus: completed\nBlockers: none\n3 passed\n",
        ))
        db.commit()
        run_id = run.id
        ticket_id = ticket.id

    complete_run(run_id, "completed")
    with isolated_db["session_factory"]() as db:
        run = db.get(AutoWorkflowRun, run_id)
        ticket = db.get(KanbanTicket, ticket_id)
        data = json.loads(run.run_data or "{}")
    assert run.status == "failed"
    assert "G1" in str(data.get("terminal_warning") or "")
    assert ticket.workflow_status != "completed"


def test_startup_recovery_notice_is_idempotent_and_uses_ticket_title(isolated_db, temp_git_repo):
    published = []
    with isolated_db["session_factory"]() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo))
        ticket = seeded["tickets"][0]
        ticket.title = "Quote page checkout"
        run = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=seeded["board"].id,
            ticket_id=ticket.id,
            status="running",
            current_step_id=seeded["steps"][0].id,
            run_data=json.dumps({
                "ticket_title": "Quote page checkout",
                "project_name": "RelightSA",
            }),
        )
        db.add(run)
        db.commit()
        run_id = run.id

    with patch("distr.core.workflow.run_control.publish_incomplete", side_effect=lambda report: published.append(report)):
        _cleanup_orphaned_runs_on_startup()
        first = len(published)
        _cleanup_orphaned_runs_on_startup()
    with isolated_db["session_factory"]() as db:
        run = db.get(AutoWorkflowRun, run_id)
        data = json.loads(run.run_data or "{}")
    assert run.status == "waiting"
    assert data.get("waiting_kind") == "restart_recovery"
    assert first >= 1
    assert published[0].get("ticket_title") == "Quote page checkout"
    # Second cleanup sees waiting, not running, so it must not emit another interrupt.
    assert len(published) == first


def test_live_worker_heartbeat_is_detected(isolated_db, temp_git_repo):
    from distr.core.db.kanban import ProjectExecutionEvent

    with isolated_db["session_factory"]() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo))
        run = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=seeded["board"].id,
            ticket_id=seeded["tickets"][0].id,
            status="running",
            current_step_id=seeded["steps"][0].id,
            run_data="{}",
        )
        db.add(run)
        db.flush()
        sess = ProjectExecutionSession(
            project_id=seeded["project"].id,
            run_id=run.id,
            step_id=seeded["steps"][0].id,
            ticket_id=seeded["tickets"][0].id,
            status="running",
            route_backend="pi",
            started_at=utc_now_naive(),
        )
        db.add(sess)
        db.flush()
        db.add(ProjectExecutionEvent(
            session_id=sess.id,
            event_type="heartbeat",
            message="alive",
            created_at=utc_now_naive(),
        ))
        db.commit()
    assert live_workflow_workers_present() is True


def _ensure_automation_tables(isolated_db):
    from distr.core.db import Base
    import distr.core.db.automation  # noqa: F401

    Base.metadata.create_all(isolated_db["engine"])


def test_stale_automation_reconciler_fails_old_running_rows(isolated_db):
    from distr.core.automation.store import reconcile_stale_automation_runs

    _ensure_automation_tables(isolated_db)

    with isolated_db["session_factory"]() as db:
        auto = Automation(name="RelightSA quote health", status="active")
        db.add(auto)
        db.flush()
        row = AutomationRun(
            automation_id=auto.id,
            status="running",
            started_at=utc_now_naive() - timedelta(hours=5),
            run_data="{}",
        )
        db.add(row)
        db.commit()
        run_id = row.id

    reconciled = reconcile_stale_automation_runs(max_age_minutes=120)
    assert run_id in reconciled
    with isolated_db["session_factory"]() as db:
        row = db.get(AutomationRun, run_id)
        data = json.loads(row.run_data or "{}")
    assert row.status == "failed"
    assert "stale automation reconciliation" in str(data.get("error") or data.get("summary") or "")


def test_finalize_automation_marks_run_failed(isolated_db):
    from distr.core.automation_subagent import finalize_automation_subagent_from_agent

    _ensure_automation_tables(isolated_db)

    with isolated_db["session_factory"]() as db:
        auto = Automation(name="RelightSA", status="active")
        db.add(auto)
        db.flush()
        row = AutomationRun(automation_id=auto.id, status="running", run_data="{}")
        db.add(row)
        db.commit()
        run_id = row.id

    finalize_automation_subagent_from_agent(
        run_id,
        automation_name="RelightSA",
        success=False,
        summary="Automation thread died.",
    )
    with isolated_db["session_factory"]() as db:
        row = db.get(AutomationRun, run_id)
    assert row.status == "failed"
    assert row.completed_at is not None


def test_intake_do_it_resumes_pending_project_request_after_ask():
    service = OrchestratorIntakeService()
    first = service.ingest(
        WorkIntake(
            source="telegram",
            user_text="Fix it",
            source_thread_id="tg-1",
            source_user_id="paul",
            project_hint="RelightSA",
        ),
        execute=False,
    )
    assert first.action == WorkIntakeAction.ASK_MISSING_INFO
    second = service.ingest(
        WorkIntake(
            source="telegram",
            user_text="Do it",
            source_thread_id="tg-1",
            source_user_id="paul",
            project_hint="RelightSA",
            conversation_context="Change the quote page checkout button to black.",
        ),
        execute=False,
    )
    assert second.action in {WorkIntakeAction.CREATE_TICKET, WorkIntakeAction.RUN_WORKFLOW}


def test_unknown_touched_files_do_not_require_browser_evidence():
    from distr.core.workflow.router import _release_hold_findings

    review = (
        "review_findings: No ticket blockers.\n"
        "browser_evidence: Playwright was not run.\n"
        "ship_verdict: PASS\n"
        "Status: completed\n"
        "Blockers: none\n"
    )
    assert _release_hold_findings(review, {"step_role": "review"}, touched_files=None) == []


def test_health_check_instruction_is_audit_only_and_drops_browser_requirement():
    from distr.core.turn_runtime.verification import VerificationReceipts
    from distr.core.workflow.development_harness.git_changes import _audit_only_request

    prompt = "Run the RelightSA daily quote health check and verify the quote page."
    assert _audit_only_request(prompt) is True
    receipts = VerificationReceipts(prompt)
    assert "browser" not in receipts.required


def test_h1_default_off_and_soak_required_before_env_retry(tmp_path, monkeypatch):
    from distr.core.workflow.stall_recovery import (
        auto_stall_recovery_enabled,
        record_stall_soak_observation,
        soak_complete,
    )

    monkeypatch.setenv("DECISIONS_H1_SOAK_PATH", str(tmp_path / "soak.json"))
    monkeypatch.delenv("DECISIONS_AUTO_STALL_RECOVERY", raising=False)
    monkeypatch.delenv("DECISIONS_AUTO_STALL_RECOVERY_FORCE", raising=False)
    assert auto_stall_recovery_enabled() is False
    monkeypatch.setenv("DECISIONS_AUTO_STALL_RECOVERY", "1")
    assert auto_stall_recovery_enabled() is False
    for i in range(5):
        record_stall_soak_observation(run_id=i + 1)
    assert soak_complete() is True
    assert auto_stall_recovery_enabled() is True


def test_suggestion_action_and_budget(tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    from distr.core.initiative import suggestion_store

    engine = create_engine(f"sqlite:///{tmp_path / 'init.db'}")
    monkeypatch.setattr(suggestion_store, "engine", engine)
    suggestion_store.ensure_tables()
    sid = suggestion_store.add(kind="health", text="Quote page is down", confidence=0.9)
    assert sid
    assert suggestion_store.action(sid) is True
    rows = suggestion_store.recent(include_dismissed=True)
    assert any(row["id"] == sid and row["status"] == "actioned" for row in rows)
    monkeypatch.setattr(suggestion_store, "count_since", lambda *_a, **_k: 10**9)
    assert suggestion_store.can_record_suggestion({"initiative_suggestion_budget_per_day": 6}) is False
