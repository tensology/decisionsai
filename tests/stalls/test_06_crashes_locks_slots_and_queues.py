"""Stall patterns: dead worker with no heartbeat, restart leaving orphan runs & subagents,
DB/board lock contention under parallel runs, thread active-work slot stuck after failure,
and followup queue never draining.
"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from distr.core.db import Chat
from distr.core.db.kanban import KanbanTicketAuditEntry, ProjectExecutionEvent, ProjectExecutionSession
from distr.core.db.workflow import AutoWorkflowRun, DevelopmentWorkItem
from distr.core.workflow import run_health, subagent_runtime
from distr.core.workflow.development_harness import followups
from distr.core.workflow.dispatcher import recovery
from distr.core.workflow.thread_lifecycle import reconcile_thread, thread_status
from tests.stalls.conftest import seed_workflow_graph


def test_dead_worker_no_heartbeat_does_not_stay_running_forever(isolated_db, temp_git_repo):
    """A dead worker whose heartbeat stopped (> HEARTBEAT_TIMEOUT_SECONDS) must not stay status='running' forever."""
    sf = isolated_db["session_factory"]
    stale_time = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=180)
    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=1, ticket_count=1)
        run = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=seeded["board"].id,
            ticket_id=seeded["tickets"][0].id,
            status="running",
            current_step_id=seeded["steps"][0].id,
            started_at=stale_time,
            run_data=json.dumps({}),
        )
        db.add(run)
        db.flush()
        sess = ProjectExecutionSession(
            project_id=seeded["project"].id,
            ticket_id=seeded["tickets"][0].id,
            workflow_id=seeded["workflow"].id,
            run_id=run.id,
            step_id=seeded["steps"][0].id,
            status="running",
            route_type="project_cli",
            route_backend="pi",
            started_at=stale_time,
        )
        db.add(sess)
        db.flush()
        db.add(ProjectExecutionEvent(
            session_id=sess.id,
            event_type="heartbeat",
            message="alive",
            created_at=stale_time,
        ))
        db.commit()
        run_id = run.id

    with patch("distr.gui.web.workflow_events.increment_workflow_updated", lambda: None):
        run_health.check_worker_heartbeats()

    with sf() as db:
        run = db.get(AutoWorkflowRun, run_id)
        assert run.status != "running", (
            "STALL REPRODUCED: check_worker_heartbeats() detected dead worker (180s stale heartbeat) "
            "but left AutoWorkflowRun.status='running' forever (read-only annotation only)!"
        )


def test_restart_while_running_recovers_orphan_runs_and_subagents(isolated_db, temp_git_repo):
    """Startup recovery must clear BOTH orphan running workflow runs AND orphan running subagents."""
    sf = isolated_db["session_factory"]
    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=1, ticket_count=1)
        chat = seeded["chat"]
        chat.params = json.dumps({
            "development": {
                "subagents": [
                    {
                        "id": "sub-orphan-1",
                        "role": "implementer",
                        "status": "running",
                        "task": "Orphaned across restart",
                        "summary": "",
                    }
                ]
            }
        })
        run = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=seeded["board"].id,
            ticket_id=seeded["tickets"][0].id,
            status="running",
            current_step_id=seeded["steps"][0].id,
            run_data=json.dumps({}),
        )
        db.add(run)
        db.commit()
        run_id, chat_id = run.id, chat.id

    with subagent_runtime._active_lock:
        subagent_runtime._active_runs.clear()

    recovery._cleanup_orphaned_runs_on_startup()

    with sf() as db:
        run = db.get(AutoWorkflowRun, run_id)
        run_status = run.status
    subs = subagent_runtime.list_subagents(chat_id)
    assert len(subs) == 1, f"Expected seeded orphan subagent in development.subagents, got {subs}"
    orphan_sub_status = subs[0]["status"]

    assert run_status != "running", f"Orphan workflow run stayed 'running' after startup recovery: {run_status}"
    assert orphan_sub_status != "running", (
        "STALL REPRODUCED: _cleanup_orphaned_runs_on_startup() left orphan subagent in status='running' "
        "after restart with no active worker thread!"
    )


def test_db_and_board_lock_contention_with_parallel_runs(isolated_db, temp_git_repo):
    """6 concurrent threads writing audit/run state to SQLite must not crash with OperationalError: database is locked."""
    sf = isolated_db["session_factory"]
    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=1, ticket_count=6)
        wf_id = seeded["workflow"].id
        step_id = seeded["steps"][0].id
        board_id = seeded["board"].id
        ticket_ids = [t.id for t in seeded["tickets"]]

    errors = []

    def _worker(tid):
        try:
            for i in range(10):
                with isolated_db["get_session"]() as db:
                    run = AutoWorkflowRun(
                        workflow_id=wf_id,
                        board_id=board_id,
                        ticket_id=tid,
                        status="running",
                        current_step_id=step_id,
                        run_data=json.dumps({"iter": i}),
                    )
                    db.add(run)
                    db.flush()
                    db.add(KanbanTicketAuditEntry(
                        ticket_id=tid,
                        run_id=run.id,
                        step_id=step_id,
                        execution_lane="workflow",
                        status="running",
                        details=f"write {i}",
                    ))
                    db.commit()
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(tid,)) for tid in ticket_ids]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15.0)

    assert not errors, f"STALL/LOCK-CONTENTION REPRODUCED: parallel DB writes failed: {errors[:3]}"


def test_thread_single_active_work_slot_released_after_failure(isolated_db, temp_git_repo):
    """After a run fails, reconciling the thread must release its active-work slot so new work can enter."""
    sf = isolated_db["session_factory"]
    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=1, ticket_count=1)
        chat = seeded["chat"]
        ticket = seeded["tickets"][0]
        run = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=seeded["board"].id,
            ticket_id=ticket.id,
            status="failed",
            current_step_id=seeded["steps"][0].id,
            chat_id=chat.id,
            run_data=json.dumps({"error": "worker crashed"}),
        )
        db.add(run)
        db.flush()
        db.add(DevelopmentWorkItem(
            chat_id=chat.id,
            identity_key=f"local:{seeded['board'].id}:{ticket.id}",
            source_type="kanban",
            board_provider="local",
            board_key=str(seeded["board"].id),
            ticket_key=str(ticket.id),
            local_ticket_id=ticket.id,
            project_id=seeded["project"].id,
            workflow_id=seeded["workflow"].id,
            ticket_title=ticket.title,
            ticket_lane="In Progress",
        ))
        chat.params = json.dumps({
            "development": {
                "active_run_id": run.id,
                "active_turn_id": "turn-failed-1",
                "thread_state": "running",
            }
        })
        db.commit()
        chat_id = chat.id

    reconcile_thread(chat_id, _session_provider=isolated_db["get_session"])
    st = thread_status(chat_id)
    state_val = str(st.get("state") or "").lower()
    assert state_val not in {"running", "busy", "active"}, (
        f"STALL REPRODUCED: thread active-work slot stayed occupied ({st}) after run failed!"
    )


def test_followup_queue_drains_after_completion_or_failure(isolated_db, temp_git_repo):
    """A queued follow-up instruction must drain when the prior run finishes/fails, not sit stuck forever."""
    sf = isolated_db["session_factory"]
    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=1, ticket_count=1)
        chat = seeded["chat"]
        chat.params = json.dumps({
            "development": {
                "project_id": seeded["project"].id,
                "board_id": seeded["board"].id,
                "ticket_id": seeded["tickets"][0].id,
                "workflow_id": seeded["workflow"].id,
                "queued_instructions": [
                    {
                        "id": "fq-1",
                        "instruction": "Run follow-up verification pass",
                        "queued_at": datetime.now(timezone.utc).isoformat(),
                    }
                ],
            }
        })
        db.commit()
        chat_id = chat.id

    started = followups._start_next_queued_instruction(
        chat_id,
        _session_provider=isolated_db["get_session"],
    )
    with sf() as db:
        chat = db.get(Chat, chat_id)
        params = json.loads(chat.params or "{}")
        remaining = (params.get("development") or {}).get("queued_instructions") or []

    assert started or len(remaining) == 0, (
        f"STALL REPRODUCED: followup queue did not drain after prior work finished "
        f"(started={started!r}, remaining={remaining})"
    )

