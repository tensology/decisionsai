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
    monkeypatch.setenv("DECISIONS_AUTO_STALL_RECOVERY_FORCE", "1")
    sf = isolated_db["session_factory"]
    run_id, step_id, sess1_id, project_id = _seed_stalled_run(sf, temp_git_repo)

    dispatched = []
    stopped_workers = []

    def _fake_dispatch(self, s_id, r_id):
        dispatched.append((s_id, r_id))
        return {"success": True}

    def _fake_stop(run_id_arg, project_id_arg, backend_id_arg, session_ids, **_kwargs):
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
    monkeypatch.setenv("DECISIONS_AUTO_STALL_RECOVERY_FORCE", "1")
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


def test_h1_retry_steer_includes_last_activity_and_stall_type(isolated_db, temp_git_repo, monkeypatch):
    """VNX worker_heartbeat pattern: feed last activity + stall type into retry steer."""
    monkeypatch.setenv("DECISIONS_AUTO_STALL_RECOVERY", "1")
    monkeypatch.setenv("DECISIONS_AUTO_STALL_RECOVERY_FORCE", "1")
    sf = isolated_db["session_factory"]
    run_id, step_id, sess_id, _ = _seed_stalled_run(sf, temp_git_repo, age_seconds=420)
    stale_ts = utc_now_naive() - timedelta(seconds=420)
    with sf() as db:
        db.add(ProjectExecutionEvent(
            session_id=sess_id,
            event_type="tool_call",
            message="Running bash: find /Users/paul -name '*.py'",
            created_at=stale_ts,
        ))
        db.commit()

    dispatched = []
    with patch("distr.core.workflow.stall_recovery.stop_stuck_worker", return_value=True):
        with patch.object(StepDispatcher, "run_in_workflow", lambda self, s, r: dispatched.append((s, r))):
            check_worker_heartbeats()

    assert dispatched == [(step_id, run_id)]
    with sf() as db:
        run = db.get(AutoWorkflowRun, run_id)
        data = json.loads(run.run_data or "{}")
    steer_msg = (data.get("pending_harness_steers") or [])[-1]["message"]
    assert "find /Users/paul" in steer_msg
    audit = data["autonomous_stall_recovery"]["audit"][-1]
    assert audit.get("stall_type") in {"heartbeat_timeout", "no_output_timeout", "activity_timeout"}
    assert "find /Users/paul" in (audit.get("last_activity") or "")
    assert audit.get("incident_class") == "worker_stall"


def test_h1_incident_classification_routes_h5_and_h9_outside_retry_ladder(isolated_db, temp_git_repo, monkeypatch):
    """VNX workflow_supervisor pattern: H5 missing handoff and H9 402 bypass H1 retry ladder."""
    from distr.core.workflow.stall_recovery import classify_incident, handle_failed_step

    monkeypatch.setenv("DECISIONS_AUTO_STALL_RECOVERY", "1")
    monkeypatch.setenv("DECISIONS_AUTO_STALL_RECOVERY_FORCE", "1")

    h5 = classify_incident("Step rejected: missing required handoff field completion_manifest")
    assert h5["incident_class"] == "missing_handoff_field"
    assert h5["route"] == "handoff_repair_h5"

    h9 = classify_incident("OpenRouter API error: HTTP 402 Payment Required - insufficient credits")
    assert h9["incident_class"] == "provider_credits_exhausted"
    assert h9["route"] == "pause_queue_h9"

    crash = classify_incident("Worker process exited unexpectedly with code 137")
    assert crash["incident_class"] == "worker_crash"
    assert crash["route"] == "h1_ladder"

    # Verify handle_failed_step pauses queue on 402 without consuming H1 retry budget
    sf = isolated_db["session_factory"]
    run_id, step_id, _, _ = _seed_stalled_run(sf, temp_git_repo, age_seconds=5)
    with sf() as db:
        run = db.get(AutoWorkflowRun, run_id)
        data = json.loads(run.run_data or "{}")
        outcome = handle_failed_step(
            db,
            run,
            data,
            step_id=step_id,
            error_text="OpenRouter 402 Payment Required: insufficient credits",
            now_dt=utc_now_naive(),
        )
        db.commit()
        data = json.loads(run.run_data or "{}")
        assert outcome["action"] == "pause_queue_h9"
        assert outcome["dispatch"] is None
        assert run.status == "waiting"
        assert data.get("waiting_kind") == "provider_credits_exhausted"
        assert (data.get("autonomous_stall_recovery") or {}).get("total_attempts", 0) == 0

    # Verify handle_failed_step does not burn H1 retry ladder on missing handoff field
    run_id2, step_id2, _, _ = _seed_stalled_run(sf, temp_git_repo, age_seconds=5)
    with sf() as db:
        run2 = db.get(AutoWorkflowRun, run_id2)
        data2 = json.loads(run2.run_data or "{}")
        outcome2 = handle_failed_step(
            db,
            run2,
            data2,
            step_id=step_id2,
            error_text="Missing expected outputs: completion_manifest, check_results",
            now_dt=utc_now_naive(),
        )
        db.commit()
        data2 = json.loads(run2.run_data or "{}")
        assert outcome2["action"] == "handoff_repair_h5"
        assert outcome2["dispatch"] is None
        assert (data2.get("autonomous_stall_recovery") or {}).get("total_attempts", 0) == 0


def test_h1_failed_step_uses_retry_then_reslice_then_escalate(isolated_db, temp_git_repo, monkeypatch):
    """H1 covers failed steps (crashes) with the same 1st retry -> 2nd reslice -> 3rd escalate ladder."""
    from distr.core.workflow.stall_recovery import handle_failed_step

    monkeypatch.setenv("DECISIONS_AUTO_STALL_RECOVERY", "1")
    monkeypatch.setenv("DECISIONS_AUTO_STALL_RECOVERY_FORCE", "1")
    sf = isolated_db["session_factory"]
    run_id, step_id, _, _ = _seed_stalled_run(sf, temp_git_repo, age_seconds=5)

    with patch("distr.core.workflow.stall_recovery.stop_stuck_worker", return_value=True):
        with sf() as db:
            run = db.get(AutoWorkflowRun, run_id)
            data = json.loads(run.run_data or "{}")
            out1 = handle_failed_step(
                db, run, data, step_id=step_id,
                error_text="Worker exited with status 1 (attempt 1)",
                now_dt=utc_now_naive(),
                failure_token="fail-1",
            )
            db.commit()
        assert out1["action"] == "retry_with_steer"
        assert out1["dispatch"] == (step_id, run_id)

        # Idempotent for same failure_token
        with sf() as db:
            run = db.get(AutoWorkflowRun, run_id)
            data = json.loads(run.run_data or "{}")
            out1_dup = handle_failed_step(
                db, run, data, step_id=step_id,
                error_text="Worker exited with status 1 (attempt 1)",
                now_dt=utc_now_naive(),
                failure_token="fail-1",
            )
        assert out1_dup["action"] == "already_handled"

        # 2nd distinct failure -> reslice
        with sf() as db:
            run = db.get(AutoWorkflowRun, run_id)
            data = json.loads(run.run_data or "{}")
            out2 = handle_failed_step(
                db, run, data, step_id=step_id,
                error_text="Worker exited with status 1 (attempt 2)",
                now_dt=utc_now_naive(),
                failure_token="fail-2",
            )
            db.commit()
        assert out2["action"] == "reslice"
        assert out2["dispatch"] == (step_id, run_id)

        # 3rd distinct failure -> escalate
        with sf() as db:
            run = db.get(AutoWorkflowRun, run_id)
            data = json.loads(run.run_data or "{}")
            out3 = handle_failed_step(
                db, run, data, step_id=step_id,
                error_text="Worker exited with status 1 (attempt 3)",
                now_dt=utc_now_naive(),
                failure_token="fail-3",
            )
            db.commit()
            assert run.status == "waiting"
        assert out3["action"] == "escalate"
        assert out3["dispatch"] is None


def test_h1_process_group_reap_kills_stuck_worker_group_and_guards_pid_reuse():
    """VNX dispatch_process_registry pattern: kill recorded worker PGID and ignore reused/gone PIDs."""
    import os
    import subprocess
    import sys
    import time

    from distr.core.project_cli_backends.registry.process_registry import (
        clear_worker_process_group,
        reap_worker_process_groups,
        record_worker_process_group,
    )

    # Spawn a real isolated child process group that spawns a grandchild, so both share PGID.
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
    )
    try:
        pgid = os.getpgid(proc.pid)
        record_worker_process_group(run_id=999001, pgid=pgid, member_pids=[proc.pid], session_id=777001)
        reaped = reap_worker_process_groups(run_id=999001, session_ids=[777001], grace_seconds=0.1)
        assert reaped is True
        proc.wait(timeout=3.0)
        assert proc.poll() is not None

        # PID/PGID reuse guard: a bogus member PID that does not carry the recorded PGID must NOT be killed.
        record_worker_process_group(
            run_id=999002,
            pgid=os.getpgid(os.getpid()),
            member_pids=[999999999],
            session_id=777002,
        )
        with patch("os.killpg") as mock_killpg:
            reaped_bogus = reap_worker_process_groups(run_id=999002, session_ids=[777002], grace_seconds=0.05)
        assert reaped_bogus is False
        mock_killpg.assert_not_called()
    finally:
        clear_worker_process_group(run_id=999001, session_id=777001)
        clear_worker_process_group(run_id=999002, session_id=777002)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2.0)
