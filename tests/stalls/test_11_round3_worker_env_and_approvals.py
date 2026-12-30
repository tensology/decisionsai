"""Round 3 stall tests: worker venv/PATH, bash timeout default, idle-output stall,
start-approval recording, restart recovery vs unanswered briefing, thread retry of failed runs.
"""
from __future__ import annotations

import json
import os
import time
from datetime import timedelta
from pathlib import Path

import pytest

from tests.stalls.conftest import seed_workflow_graph


def test_worker_env_gets_project_venv_on_path(tmp_path, monkeypatch):
    from distr.core.project_cli_backends.registry import mcp_and_env as m

    venv = tmp_path / "proj" / ".venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
    folder = tmp_path / "proj" / "sub"
    folder.mkdir()
    env = {"PATH": "/usr/bin"}
    m.apply_project_venv(env, str(folder))
    assert env["VIRTUAL_ENV"] == str(venv.resolve()) or env["VIRTUAL_ENV"] == str(venv)
    assert env["PATH"].split(os.pathsep)[0].endswith(".venv/bin")
    assert m.worker_test_command(str(folder)).endswith(".venv/bin/python -m pytest")


def test_worker_env_falls_back_to_decisions_venv_for_worktree(tmp_path):
    from distr.core.project_cli_backends.registry import mcp_and_env as m

    worktree = tmp_path / "run-1-ticket-1"
    worktree.mkdir()
    (worktree / ".git").write_text("gitdir: x\n")
    venv = m.project_venv_for_worker(str(worktree))
    assert venv is not None and (venv / "bin" / "python").exists()
    assert "pytest" in m.worker_test_command(str(worktree))


def test_pi_prompt_states_exact_test_command_and_bash_has_default_timeout():
    root = Path(__file__).resolve().parents[2]
    helpers = (root / "distr/core/project_cli_backends/registry/pi_helpers.py").read_text()
    assert "worker_test_command(task.folder)" in helpers
    assert "Never search /Users" in helpers
    bash = (root / "distr/core/project_cli_backends/pi_extensions/checked_bash.ts").read_text()
    assert "DECISIONS_BASH_TIMEOUT_SECONDS" in bash
    assert "timeout: defaultTimeout" in bash


def _seed_running(db, repo):
    from distr.core.db.kanban import ProjectExecutionEvent, ProjectExecutionSession
    from distr.core.db.time import utc_now_naive
    from distr.core.db.workflow import AutoWorkflowRun

    seeded = seed_workflow_graph(db, project_folder=str(repo), step_count=2, ticket_count=1)
    step = seeded["steps"][0]
    run = AutoWorkflowRun(
        workflow_id=seeded["workflow"].id, board_id=seeded["board"].id,
        ticket_id=seeded["tickets"][0].id, status="running", current_step_id=step.id,
        started_at=utc_now_naive() - timedelta(minutes=20), run_data=json.dumps({}),
    )
    db.add(run)
    db.flush()
    sess = ProjectExecutionSession(
        project_id=seeded["project"].id, ticket_id=seeded["tickets"][0].id,
        run_id=run.id, step_id=step.id, status="running",
        started_at=utc_now_naive() - timedelta(minutes=20),
    )
    db.add(sess)
    db.flush()
    return run, sess, ProjectExecutionEvent, utc_now_naive


def test_running_worker_with_live_heartbeat_but_no_output_is_stalled(isolated_db, temp_git_repo):
    from distr.core.workflow.run_health import run_health

    with isolated_db["session_factory"]() as db:
        run, sess, Event, now = _seed_running(db, temp_git_repo)
        db.add(Event(session_id=sess.id, event_type="tool_execution_end", created_at=now() - timedelta(minutes=15)))
        db.add(Event(session_id=sess.id, event_type="heartbeat", created_at=now()))
        db.add(Event(session_id=sess.id, event_type="progress_warning", created_at=now() - timedelta(minutes=10)))
        db.commit()
        health = run_health(db, run, {})
    assert health["worker_health"]["state"] == "stalled", health
    assert health["worker_health"]["basis"] == "no_output"


def test_running_worker_with_recent_output_is_not_stalled(isolated_db, temp_git_repo):
    from distr.core.workflow.run_health import run_health

    with isolated_db["session_factory"]() as db:
        run, sess, Event, now = _seed_running(db, temp_git_repo)
        db.add(Event(session_id=sess.id, event_type="tool_execution_end", created_at=now() - timedelta(seconds=30)))
        db.add(Event(session_id=sess.id, event_type="heartbeat", created_at=now()))
        db.commit()
        health = run_health(db, run, {})
    assert health["worker_health"]["state"] == "active", health


def _seed_briefing(db, repo, *, status="waiting"):
    from distr.core.db.workflow import AutoWorkflowRun

    seeded = seed_workflow_graph(db, project_folder=str(repo), step_count=2, ticket_count=1)
    step = seeded["steps"][0]
    run = AutoWorkflowRun(
        workflow_id=seeded["workflow"].id, board_id=seeded["board"].id,
        ticket_id=seeded["tickets"][0].id, status=status, current_step_id=step.id,
        run_data=json.dumps({"waiting_kind": "run_briefing", "pending_first_step_id": step.id}),
    )
    db.add(run)
    db.commit()
    return run.id, step.id


def _engine():
    import distr.core.workflow.interactions as interactions

    return interactions.engine


def _add_briefing_card(run_id, step_id, status="pending"):
    from sqlalchemy import text
    from distr.core.workflow.interactions import _ensure_table

    engine = _engine()

    _ensure_table()
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO workflow_interactions (token, workflow_id, run_id, step_id, kind, allowed_actions, status, created_at, expires_at) "
            "VALUES (:t, (SELECT workflow_id FROM auto_workflow_runs WHERE id=:r), :r, :s, 'run_briefing', '[\"approve\"]', :st, :now, :exp)"
        ), {"t": f"tok-{run_id}", "r": run_id, "s": step_id, "st": status, "now": time.time(), "exp": time.time() + 86400})


def _card(run_id):
    from sqlalchemy import text

    engine = _engine()

    with engine.begin() as conn:
        return conn.execute(text(
            "SELECT status, resolved_action, response_source FROM workflow_interactions WHERE run_id=:r AND kind='run_briefing'"
        ), {"r": run_id}).fetchone()


def test_confirming_run_briefing_records_approval_on_card(isolated_db, temp_git_repo, monkeypatch):
    monkeypatch.setattr(__import__('distr.core.workflow.interactions', fromlist=['engine']), 'engine', isolated_db['engine'])
    from distr.core.workflow import dispatcher

    with isolated_db["session_factory"]() as db:
        run_id, step_id = _seed_briefing(db, temp_git_repo)
    _add_briefing_card(run_id, step_id)
    monkeypatch.setattr(dispatcher, "_dispatch_workflow_step", lambda *a, **k: {"started": True}, raising=False)
    from distr.core.workflow.dispatcher import continuations
    monkeypatch.setattr(continuations._d(), "_dispatch_workflow_step", lambda *a, **k: {"started": True})
    result = continuations._handle_run_briefing_response(run_id, "")
    assert "error" not in result, result
    status, action, source = _card(run_id)
    assert status == "resolved" and action == "confirm", (status, action, source)
    assert source == "continue_api"


def test_restart_recovery_does_not_skip_unanswered_briefing(isolated_db, temp_git_repo, monkeypatch):
    monkeypatch.setattr(__import__('distr.core.workflow.interactions', fromlist=['engine']), 'engine', isolated_db['engine'])
    from distr.core.workflow.dispatcher.continuations import restart_resume_block_reason
    from distr.core.db.workflow import AutoWorkflowRun

    with isolated_db["session_factory"]() as db:
        run_id, step_id = _seed_briefing(db, temp_git_repo, status="running")
    _add_briefing_card(run_id, step_id, status="expired")
    with isolated_db["session_factory"]() as db:
        run = db.get(AutoWorkflowRun, run_id)
        reason = restart_resume_block_reason(db, run, {"restart_recovery": {"interrupted_waiting_kind": ""}})
    assert "never confirmed" in reason, reason


def test_restart_recovery_allows_confirmed_briefing(isolated_db, temp_git_repo, monkeypatch):
    monkeypatch.setattr(__import__('distr.core.workflow.interactions', fromlist=['engine']), 'engine', isolated_db['engine'])
    from sqlalchemy import text
    from distr.core.workflow.dispatcher.continuations import restart_resume_block_reason
    from distr.core.db.workflow import AutoWorkflowRun

    with isolated_db["session_factory"]() as db:
        run_id, step_id = _seed_briefing(db, temp_git_repo, status="running")
    _add_briefing_card(run_id, step_id, status="expired")
    engine = _engine()
    with engine.begin() as conn:
        conn.execute(text("UPDATE workflow_interactions SET resolved_action='confirm' WHERE run_id=:r"), {"r": run_id})
    with isolated_db["session_factory"]() as db:
        run = db.get(AutoWorkflowRun, run_id)
        reason = restart_resume_block_reason(db, run, {"restart_recovery": {"interrupted_waiting_kind": ""}})
    assert "never confirmed" not in reason, reason


@pytest.mark.parametrize("status", ["failed", "cancelled"])
def test_thread_retry_releases_failed_ticket(isolated_db, temp_git_repo, monkeypatch, status):
    """'Retry ticket #<id>' in a workflow thread (source_type studio_thread) after a failed run."""
    from distr.core.db.kanban import KanbanTicket
    from distr.core.workflow import work_dispatch
    from distr.core.workflow.relaunch_guard import is_explicit_workflow_resume
    from tests.stalls.test_09_failed_ticket_retry import _seed

    assert is_explicit_workflow_resume("Retry ticket #535")
    sf = isolated_db["session_factory"]
    with sf() as db:
        ticket_id, run_id = _seed(db, temp_git_repo, run_status=status, ticket_status=status)

    class _Sentinel(Exception):
        pass

    def _stop_after_precondition(**kwargs):
        raise _Sentinel()

    monkeypatch.setattr(work_dispatch, "_resolve_scope", _stop_after_precondition)
    try:
        result = work_dispatch.dispatch_work_item(
            workflow_id=1,
            ticket_id=ticket_id,
            source_type="studio_thread",
            run_metadata={"resumed_from_run_id": run_id},
            dispatch_async=False,
            _session_provider=isolated_db["get_session"],
        )
    except _Sentinel:
        result = {"passed_guard": True}
    with sf() as db:
        ticket_status = db.get(KanbanTicket, ticket_id).workflow_status
    assert result.get("passed_guard") or "Review its result before retrying" not in str(result.get("error") or ""), result
    assert ticket_status is None, f"thread retry did not release {status} ticket: {ticket_status!r} result={result}"
