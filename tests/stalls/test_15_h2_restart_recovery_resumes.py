"""H2: Restart recovery that actually resumes on the same step with worktree intact.

Verifies:
1. A mid-step run with an intact per-ticket worktree (even after executor_start)
   recovers with restart_recovery.available == True instead of hitting the
   available=False dead end.
2. continue_waiting_step() resumes on the exact same step with the worktree path
   preserved and dispatches the step cleanly.
3. Genuinely blocked restart_recovery runs (e.g. no worktree after executor_start,
   or unconfirmed start approval) are rejected synchronously instead of returning
   HTTP 200 resume_queued and silently 409ing in background_tasks.
"""
from __future__ import annotations

import json
from unittest.mock import patch

from distr.core.db.kanban import ProjectExecutionEvent, ProjectExecutionSession
from distr.core.db.time import utc_now_naive
from distr.core.db.workflow import AutoWorkflowRun
from distr.core.workflow.dispatcher import StepDispatcher, continue_waiting_step
from distr.core.workflow.dispatcher.recovery import _cleanup_orphaned_runs_on_startup
from tests.stalls.conftest import seed_workflow_graph


def test_h2_mid_step_restart_with_intact_worktree_resumes_same_step(isolated_db, temp_git_repo):
    sf = isolated_db["session_factory"]
    wt_dir = temp_git_repo / ".worktrees" / "run-h2-ticket-1"
    wt_dir.mkdir(parents=True)
    (wt_dir / "partial_edit.txt").write_text("in-progress work\n", encoding="utf-8")

    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=2, ticket_count=1)
        step_id = seeded["steps"][0].id
        run = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=seeded["board"].id,
            ticket_id=seeded["tickets"][0].id,
            status="running",
            current_step_id=step_id,
            started_at=utc_now_naive(),
            run_data=json.dumps({
                "worktree_path": str(wt_dir),
                "execution_route": {"backend": "pi", "model": "deepseek/deepseek-v4.1-flash-1214"},
            }),
        )
        db.add(run)
        db.flush()
        sess = ProjectExecutionSession(
            project_id=seeded["project"].id,
            workflow_id=seeded["workflow"].id,
            run_id=run.id,
            step_id=step_id,
            ticket_id=seeded["tickets"][0].id,
            status="running",
            route_backend="pi",
            selected_model="deepseek/deepseek-v4.1-flash-1214",
            started_at=utc_now_naive(),
        )
        db.add(sess)
        db.flush()
        # Simulate worker already mid-step before DecisionsAI restarted.
        db.add(ProjectExecutionEvent(
            session_id=sess.id,
            event_type="executor_start",
            message="started step",
            created_at=utc_now_naive(),
        ))
        db.commit()
        run_id = run.id

    # Simulate DecisionsAI restart recovery
    _cleanup_orphaned_runs_on_startup()

    with sf() as db:
        run = db.get(AutoWorkflowRun, run_id)
        data = json.loads(run.run_data or "{}")
    recovery = data.get("restart_recovery") or {}
    assert run.status == "waiting"
    assert data.get("waiting_kind") == "restart_recovery"
    assert recovery.get("available") is True, (
        f"H2 REPRODUCED: mid-step restart with intact worktree set available={recovery.get('available')!r} "
        f"(blocked_reason={recovery.get('blocked_reason')!r})"
    )

    dispatched = []
    with patch.object(StepDispatcher, "run_in_workflow", lambda self, s, r: dispatched.append((s, r)) or {"success": True}):
        res = continue_waiting_step(run_id)

    assert res.get("success") is True, f"continue_waiting_step failed: {res}"
    assert dispatched == [(step_id, run_id)]
    assert (wt_dir / "partial_edit.txt").read_text(encoding="utf-8") == "in-progress work\n"
    with sf() as db:
        run = db.get(AutoWorkflowRun, run_id)
        data = json.loads(run.run_data or "{}")
    assert run.status == "running"
    assert run.current_step_id == step_id
    assert data.get("worktree_path") == str(wt_dir)
    assert data.get("restart_recovery", {}).get("resumed") is True


def test_h2_continue_precheck_rejects_genuinely_blocked_restart_synchronously(isolated_db, temp_git_repo):
    from distr.core.workflow.dispatcher.continuations import validate_continue_waiting_precheck

    sf = isolated_db["session_factory"]
    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=2, ticket_count=1)
        step_id = seeded["steps"][0].id
        run = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=seeded["board"].id,
            ticket_id=seeded["tickets"][0].id,
            status="running",
            current_step_id=step_id,
            started_at=utc_now_naive(),
            run_data=json.dumps({}),
        )
        db.add(run)
        db.flush()
        sess = ProjectExecutionSession(
            project_id=seeded["project"].id,
            workflow_id=seeded["workflow"].id,
            run_id=run.id,
            step_id=step_id,
            status="running",
            started_at=utc_now_naive(),
        )
        db.add(sess)
        db.flush()
        db.add(ProjectExecutionEvent(session_id=sess.id, event_type="executor_start", created_at=utc_now_naive()))
        db.commit()
        run_id = run.id

    _cleanup_orphaned_runs_on_startup()

    with sf() as db:
        run = db.get(AutoWorkflowRun, run_id)
        err = validate_continue_waiting_precheck(db, run)
    assert err is not None
    assert "already started" in err.lower()


def test_h2_missing_worktree_blocks_resume_with_readable_error_and_precheck_409(isolated_db, temp_git_repo):
    """VNX conversation_resume pattern: missing or mismatched worktree blocks resume up front."""
    from distr.core.workflow.dispatcher.continuations import validate_continue_waiting_precheck

    sf = isolated_db["session_factory"]
    missing_wt = temp_git_repo / ".worktrees" / "run-deleted-wt"
    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=2, ticket_count=1)
        step_id = seeded["steps"][0].id
        run = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=seeded["board"].id,
            ticket_id=seeded["tickets"][0].id,
            status="running",
            current_step_id=step_id,
            started_at=utc_now_naive(),
            run_data=json.dumps({
                "worktree_path": str(missing_wt),
                "execution_route": {"backend": "pi", "model": "deepseek/deepseek-v4.1-flash-1214"},
            }),
        )
        db.add(run)
        db.commit()
        run_id = run.id

    _cleanup_orphaned_runs_on_startup()

    with sf() as db:
        run = db.get(AutoWorkflowRun, run_id)
        data = json.loads(run.run_data or "{}")
        err = validate_continue_waiting_precheck(db, run)
    recovery = data.get("restart_recovery") or {}
    assert recovery.get("available") is False
    assert "worktree" in (recovery.get("blocked_reason") or "").lower()
    assert err is not None and "worktree" in err.lower()


def test_h2_unresumable_conversation_history_resets_session_preserving_worktree_and_transient_keeps_session(
    isolated_db, temp_git_repo
):
    """Multica taskfailure/resume pattern: narrow broken-history errors reset only that session."""
    from distr.core.workflow.dispatcher.recovery import is_unresumable_conversation_error

    assert is_unresumable_conversation_error("AgentLoopResponse: invalid conversation history received") is True
    assert is_unresumable_conversation_error(
        "provider.api_error: 400 the message at position 43 with role 'assistant' must not be empty"
    ) is True
    assert is_unresumable_conversation_error("messages[12].content: content must not be empty") is True
    assert is_unresumable_conversation_error("SDK error: could not resolve authentication method") is True

    # Narrow guard: transient or unrelated errors must NOT discard a healthy session pointer
    assert is_unresumable_conversation_error("HTTP 503 Service Unavailable") is False
    assert is_unresumable_conversation_error("git error: commit message must not be empty") is False
    assert is_unresumable_conversation_error("diff touched messages[3] cleanly") is False

    sf = isolated_db["session_factory"]
    wt_dir = temp_git_repo / ".worktrees" / "run-h2-poison"
    wt_dir.mkdir(parents=True)
    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=2, ticket_count=2)
        step_id = seeded["steps"][0].id
        run_poison = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=seeded["board"].id,
            ticket_id=seeded["tickets"][0].id,
            status="running",
            current_step_id=step_id,
            started_at=utc_now_naive(),
            run_data=json.dumps({
                "worktree_path": str(wt_dir),
                "cli_session_id": "sess-poisoned-1",
                "last_error": "messages[37].content: content must not be empty",
                "execution_route": {"backend": "pi", "model": "deepseek/deepseek-v4.1-flash-1214"},
            }),
        )
        run_transient = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=seeded["board"].id,
            ticket_id=seeded["tickets"][1].id,
            status="running",
            current_step_id=step_id,
            started_at=utc_now_naive(),
            run_data=json.dumps({
                "worktree_path": str(wt_dir),
                "cli_session_id": "sess-healthy-2",
                "last_error": "HTTP 503 temporary upstream error",
                "execution_route": {"backend": "pi", "model": "deepseek/deepseek-v4.1-flash-1214"},
            }),
        )
        db.add_all([run_poison, run_transient])
        db.commit()
        poison_id, transient_id = run_poison.id, run_transient.id

    _cleanup_orphaned_runs_on_startup()

    with patch.object(StepDispatcher, "run_in_workflow", lambda self, s, r: {"success": True}):
        res_p = continue_waiting_step(poison_id)
        res_t = continue_waiting_step(transient_id)

    assert res_p.get("success") is True
    assert res_t.get("success") is True
    with sf() as db:
        dp = json.loads(db.get(AutoWorkflowRun, poison_id).run_data or "{}")
        dt = json.loads(db.get(AutoWorkflowRun, transient_id).run_data or "{}")
    assert dp.get("cli_session_id") is None
    assert dp.get("restart_recovery", {}).get("reset_conversation_session") is True
    assert dp.get("worktree_path") == str(wt_dir)
    assert dt.get("cli_session_id") == "sess-healthy-2"
    assert not dt.get("restart_recovery", {}).get("reset_conversation_session")


def test_h2_restart_recovery_issues_new_generation_fence_rejecting_stale_worker(isolated_db, temp_git_repo):
    """VNX lease_manager pattern: restart recovery bumps generation fence so pre-restart workers cannot overwrite."""
    from distr.core.workflow.dispatcher.continuations import workflow_accepts_worker_result

    sf = isolated_db["session_factory"]
    wt_dir = temp_git_repo / ".worktrees" / "run-h2-fence"
    wt_dir.mkdir(parents=True)
    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=2, ticket_count=1)
        step_id = seeded["steps"][0].id
        run = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=seeded["board"].id,
            ticket_id=seeded["tickets"][0].id,
            status="running",
            current_step_id=step_id,
            started_at=utc_now_naive(),
            run_data=json.dumps({
                "worktree_path": str(wt_dir),
                "recovery_generation": 0,
                "execution_route": {"backend": "pi", "model": "deepseek/deepseek-v4.1-flash-1214"},
            }),
        )
        db.add(run)
        db.commit()
        run_id = run.id

    _cleanup_orphaned_runs_on_startup()
    with patch.object(StepDispatcher, "run_in_workflow", lambda self, s, r: {"success": True}):
        res = continue_waiting_step(run_id)
    assert res.get("success") is True

    with sf() as db:
        run = db.get(AutoWorkflowRun, run_id)
        data = json.loads(run.run_data or "{}")
        assert data.get("recovery_generation") == 1
        assert data.get("active_attempt_fence") == f"run:{run_id}:step:{step_id}:gen:1"
        assert workflow_accepts_worker_result(db, run, step_id, attempt_generation=0) is False
        assert workflow_accepts_worker_result(db, run, step_id, attempt_generation=1) is True
