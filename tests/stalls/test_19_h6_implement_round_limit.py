"""H6: Per-step round limit defaults to 60 for implement UI slices."""
from __future__ import annotations

import json

from distr.core.db.workflow import AutoWorkflowRun
from distr.core.workflow.run_limits import (
    TOOL_ROUNDS_MAX_IMPLEMENT_UI,
    run_limits_for_scope,
)
from tests.stalls.conftest import seed_workflow_graph


def test_h6_implement_ui_slice_defaults_to_60_rounds(isolated_db, temp_git_repo):
    assert TOOL_ROUNDS_MAX_IMPLEMENT_UI == 60
    sf = isolated_db["session_factory"]
    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=2, ticket_count=1)
        run = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=seeded["board"].id,
            ticket_id=seeded["tickets"][0].id,
            status="running",
            current_step_id=seeded["steps"][0].id,
            run_data=json.dumps({
                "run_contract": {"ui_slice": True},
            }),
        )
        db.add(run)
        db.commit()

        limits = run_limits_for_scope(run_id=run.id, step_id=seeded["steps"][0].id, step_role="implement", session=db)
        assert limits.tool_rounds == 60

        # Explicit per-step override still wins over default 60
        run.run_data = json.dumps({
            "run_contract": {"ui_slice": True},
            "run_limits": {"by_role": {"implement": {"TOOL_ROUNDS_MAX_VERIFY_DEPLOY": 75, "TOOL_ROUNDS_MAX": 75}}},
        })
        db.commit()
        override_limits = run_limits_for_scope(run_id=run.id, step_id=seeded["steps"][0].id, step_role="implement", session=db)
        assert override_limits.tool_rounds == 75


def test_h6_repeated_identical_tool_calls_trigger_h1_before_60_rounds_burned(isolated_db, temp_git_repo, monkeypatch):
    """Gemini CLI loopDetectionService pattern: 5 consecutive identical tool calls trigger H1 early."""
    from datetime import timedelta
    from unittest.mock import patch

    from distr.core.db.kanban import ProjectExecutionEvent, ProjectExecutionSession
    from distr.core.db.time import utc_now_naive
    from distr.core.workflow.dispatcher import StepDispatcher
    from distr.core.workflow.run_health import check_worker_heartbeats

    monkeypatch.setenv("DECISIONS_AUTO_STALL_RECOVERY", "1")
    sf = isolated_db["session_factory"]
    now = utc_now_naive()
    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=2, ticket_count=1)
        step_id = seeded["steps"][0].id
        run = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=seeded["board"].id,
            ticket_id=seeded["tickets"][0].id,
            status="running",
            current_step_id=step_id,
            started_at=now - timedelta(seconds=20),
            run_data=json.dumps({
                "run_contract": {"ui_slice": True},
                "execution_route": {"backend": "pi", "model": "deepseek/deepseek-v4.1-flash-1214"},
            }),
        )
        db.add(run)
        db.flush()
        sess = ProjectExecutionSession(
            project_id=seeded["project"].id,
            run_id=run.id,
            step_id=step_id,
            status="running",
            route_backend="pi",
            started_at=now - timedelta(seconds=20),
        )
        db.add(sess)
        db.flush()
        # Fresh heartbeat + 5 consecutive identical tool calls (no timeout yet!)
        db.add(ProjectExecutionEvent(session_id=sess.id, event_type="heartbeat", message="alive", created_at=now))
        for i in range(5):
            db.add(ProjectExecutionEvent(
                session_id=sess.id,
                event_type="tool_call",
                message="bash: pytest tests/ui/test_overlay.py",
                payload=json.dumps({"tool": "bash", "command": "pytest tests/ui/test_overlay.py"}),
                created_at=now - timedelta(seconds=10 - i),
            ))
        db.commit()
        run_id = run.id

    dispatched = []
    with patch("distr.core.workflow.stall_recovery.stop_stuck_worker", return_value=True):
        with patch.object(StepDispatcher, "run_in_workflow", lambda self, s, r: dispatched.append((s, r))):
            check_worker_heartbeats()

    assert dispatched == [(step_id, run_id)]
    with sf() as db:
        data = json.loads(db.get(AutoWorkflowRun, run_id).run_data or "{}")
    audit = (data.get("autonomous_stall_recovery") or {}).get("audit") or []
    assert len(audit) == 1
    assert audit[0]["action"] == "retry_with_steer"
    assert audit[0]["stall_type"] == "repeated_tool_call_loop"
    steer_msg = (data.get("pending_harness_steers") or [])[-1]["message"]
    assert "pytest tests/ui/test_overlay.py" in steer_msg


def test_h6_varied_tool_calls_across_different_files_do_not_trigger_loop(isolated_db, temp_git_repo):
    """Productive cross-file reads with varying arguments must NOT be flagged as a loop."""
    from datetime import timedelta

    from distr.core.db.kanban import ProjectExecutionEvent, ProjectExecutionSession
    from distr.core.db.time import utc_now_naive
    from distr.core.workflow.run_health import run_health

    sf = isolated_db["session_factory"]
    now = utc_now_naive()
    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=2, ticket_count=1)
        step_id = seeded["steps"][0].id
        run = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=seeded["board"].id,
            ticket_id=seeded["tickets"][0].id,
            status="running",
            current_step_id=step_id,
            started_at=now - timedelta(seconds=20),
            run_data=json.dumps({}),
        )
        db.add(run)
        db.flush()
        sess = ProjectExecutionSession(
            project_id=seeded["project"].id,
            run_id=run.id,
            step_id=step_id,
            status="running",
            route_backend="pi",
            started_at=now - timedelta(seconds=20),
        )
        db.add(sess)
        db.flush()
        db.add(ProjectExecutionEvent(session_id=sess.id, event_type="heartbeat", message="alive", created_at=now))
        for i in range(6):
            db.add(ProjectExecutionEvent(
                session_id=sess.id,
                event_type="tool_call",
                message=f"read_file: distr/module_{i}.py",
                payload=json.dumps({"tool": "read_file", "path": f"distr/module_{i}.py"}),
                created_at=now - timedelta(seconds=10 - i),
            ))
        db.commit()
        report = run_health(db, run, {}, now=now, execution=sess)

    assert report["stalled"] is False
