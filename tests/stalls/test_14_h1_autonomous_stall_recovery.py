"""H1: Autonomous orchestrator intervention on worker_stalled / failed step.

Verifies:
1. Env flag off preserves read-only stall flagging (no autonomous retry).
2. On first stall with DECISIONS_AUTO_STALL_RECOVERY=1: stops stuck worker, retries
   once with a steer explaining the stall, audits intervention, and re-dispatches.
3. Idempotent across repeated heartbeat ticks / restarts (same stall_key not re-dispatched).
4. On second stall on the same step: re-slices and re-dispatches.
5. On third stall (cap reached): escalates to human decision (waiting / needs_human_input).
6. Never auto-approves start approvals or pending_route_approval gates.
"""
from __future__ import annotations

import json
from datetime import timedelta
from unittest.mock import patch

from distr.core.db.kanban import ProjectExecutionEvent, ProjectExecutionSession
from distr.core.db.time import utc_now_naive
from distr.core.db.workflow import AutoWorkflowRun
from distr.core.workflow.dispatcher import StepDispatcher
from distr.core.workflow.run_health import check_worker_heartbeats
from tests.stalls.conftest import seed_workflow_graph


def _seed_stalled_run(sf, temp_git_repo, *, run_data_extra=None, age_seconds=420):
    now = utc_now_naive()
    stale_ts = now - timedelta(seconds=age_seconds)
    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=2, ticket_count=1)
        step_id = seeded["steps"][0].id
        base_data = {
            "execution_route": {"backend": "pi", "model": "deepseek/deepseek-v4.1-flash-1214"},
        }
        if run_data_extra:
            base_data.update(run_data_extra)
        run = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=seeded["board"].id,
            ticket_id=seeded["tickets"][0].id,
            status="running",
            current_step_id=step_id,
            started_at=stale_ts,
            run_data=json.dumps(base_data),
        )
        db.add(run)
        db.flush()
        sess = ProjectExecutionSession(
            project_id=seeded["project"].id,
            run_id=run.id,
            step_id=step_id,
            ticket_id=seeded["tickets"][0].id,
            status="running",
            route_backend="pi",
            selected_model="deepseek/deepseek-v4.1-flash-1214",
            started_at=stale_ts,
        )
        db.add(sess)
        db.flush()
        db.add(ProjectExecutionEvent(
            session_id=sess.id,
            event_type="heartbeat",
            message="alive",
            created_at=stale_ts,
        ))
        db.commit()
        return run.id, step_id, sess.id, seeded["project"].id


def _add_fresh_stalled_session(sf, *, run_id, step_id, project_id, age_seconds=420):
    stale_ts = utc_now_naive() - timedelta(seconds=age_seconds)
    with sf() as db:
        sess = ProjectExecutionSession(
            project_id=project_id,
            run_id=run_id,
            step_id=step_id,
            status="running",
            route_backend="pi",
            selected_model="deepseek/deepseek-v4.1-flash-1214",
            started_at=stale_ts,
        )
        db.add(sess)
        db.flush()
        db.add(ProjectExecutionEvent(
            session_id=sess.id,
            event_type="heartbeat",
            message="alive",
            created_at=stale_ts,
        ))
        db.commit()
        return sess.id


def test_h1_env_flag_off_keeps_readonly_stall_behavior(isolated_db, temp_git_repo, monkeypatch):
    monkeypatch.delenv("DECISIONS_AUTO_STALL_RECOVERY", raising=False)
    sf = isolated_db["session_factory"]
    run_id, _, _, _ = _seed_stalled_run(sf, temp_git_repo)
    dispatched = []

    with patch.object(StepDispatcher, "run_in_workflow", lambda self, s, r: dispatched.append((s, r))):
        check_worker_heartbeats()

    with sf() as db:
        run = db.get(AutoWorkflowRun, run_id)
        data = json.loads(run.run_data or "{}")
    assert run.status == "waiting"
    assert data.get("waiting_kind") == "worker_stalled"
    assert dispatched == []


def test_h1_autonomous_stall_retry_idempotency_reslice_and_escalation(isolated_db, temp_git_repo, monkeypatch):
    monkeypatch.setenv("DECISIONS_AUTO_STALL_RECOVERY", "1")
    sf = isolated_db["session_factory"]
    run_id, step_id, sess1_id, project_id = _seed_stalled_run(sf, temp_git_repo)

    dispatched = []
    stopped_workers = []

    def _fake_dispatch(self, s_id, r_id):
        dispatched.append((s_id, r_id))
        return {"success": True}

    def _fake_stop(run_id_arg, project_id_arg, backend_id_arg, session_ids):
        stopped_workers.append((run_id_arg, project_id_arg, backend_id_arg, tuple(session_ids)))
        return True

    with patch("distr.core.workflow.stall_recovery.stop_stuck_worker", side_effect=_fake_stop):
        with patch.object(StepDispatcher, "run_in_workflow", _fake_dispatch):
            # 1st stall -> stop worker, retry once with stall steer, re-dispatch
            check_worker_heartbeats()

            # Repeated tick with same session -> idempotent no-op
            check_worker_heartbeats()

    assert len(dispatched) == 1, f"Expected 1 retry dispatch on first stall, got {dispatched}"
    assert dispatched[0] == (step_id, run_id)
    assert len(stopped_workers) == 1
    assert sess1_id in stopped_workers[0][3]

    with sf() as db:
        run = db.get(AutoWorkflowRun, run_id)
        data = json.loads(run.run_data or "{}")
        sess1 = db.get(ProjectExecutionSession, sess1_id)
    assert run.status == "running"
    assert sess1.status == "failed"
    assert data.get("waiting_kind") is None
    steers = data.get("pending_harness_steers") or []
    assert steers and "stalled" in steers[-1]["message"].lower()
    recovery = data.get("autonomous_stall_recovery") or {}
    assert len(recovery.get("audit") or []) == 1
    assert recovery["audit"][0]["action"] == "retry_with_steer"

    # 2nd stall on the same step -> re-slice
    _add_fresh_stalled_session(sf, run_id=run_id, step_id=step_id, project_id=project_id)
    with patch("distr.core.workflow.stall_recovery.stop_stuck_worker", side_effect=_fake_stop):
        with patch.object(StepDispatcher, "run_in_workflow", _fake_dispatch):
            check_worker_heartbeats()

    assert len(dispatched) == 2
    with sf() as db:
        run = db.get(AutoWorkflowRun, run_id)
        data = json.loads(run.run_data or "{}")
    assert run.status == "running"
    assert data.get("autonomous_reslice_active") is True
    assert data["autonomous_stall_recovery"]["audit"][-1]["action"] == "reslice"

    # 3rd stall on the same step -> loop cap hit, escalate to human decision
    _add_fresh_stalled_session(sf, run_id=run_id, step_id=step_id, project_id=project_id)
    with patch("distr.core.workflow.stall_recovery.stop_stuck_worker", side_effect=_fake_stop):
        with patch.object(StepDispatcher, "run_in_workflow", _fake_dispatch):
            check_worker_heartbeats()

    assert len(dispatched) == 2, "Must not dispatch again after escalation cap is reached"
    with sf() as db:
        run = db.get(AutoWorkflowRun, run_id)
        data = json.loads(run.run_data or "{}")
    assert run.status == "waiting"
    assert data.get("waiting_kind") == "worker_stalled"
    assert data.get("human_intervention_state") == "needs_human_input"
    assert data["autonomous_stall_recovery"]["audit"][-1]["action"] == "escalate"


def test_h1_never_auto_approves_start_or_route_approval(isolated_db, temp_git_repo, monkeypatch):
    monkeypatch.setenv("DECISIONS_AUTO_STALL_RECOVERY", "1")
    sf = isolated_db["session_factory"]
    run_id, _, _, _ = _seed_stalled_run(
        sf,
        temp_git_repo,
        run_data_extra={"pending_route_approval": {"backend": "pi", "model": "deepseek/deepseek-v4.1-flash-1214"}},
    )
    dispatched = []
    with patch.object(StepDispatcher, "run_in_workflow", lambda self, s, r: dispatched.append((s, r))):
        check_worker_heartbeats()

    with sf() as db:
        run = db.get(AutoWorkflowRun, run_id)
        data = json.loads(run.run_data or "{}")
    assert dispatched == []
    assert data.get("pending_route_approval")
    assert not (data.get("autonomous_stall_recovery") or {}).get("audit")
