"""H3: Thread replies while a worker waits (worker_needs_input).

Posting a message to a Development thread while its linked workflow run is
waiting (worker_needs_input) must route to _resume_worker_needs_input instead
of returning HTTP 409 development_workflow_launch_blocked.
"""
from __future__ import annotations

import json
from unittest.mock import patch

from distr.core.db.time import utc_now_naive
from distr.core.db.workflow import AutoWorkflowRun
from distr.core.workflow.dispatcher import StepDispatcher
from tests.stalls.conftest import seed_workflow_graph


def test_h3_thread_reply_routes_to_resume_worker_needs_input(isolated_db, temp_git_repo):
    from distr.core.workflow.dispatcher.continuations import resume_waiting_thread_reply

    sf = isolated_db["session_factory"]
    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=2, ticket_count=1)
        step_id = seeded["steps"][0].id
        run = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=seeded["board"].id,
            ticket_id=seeded["tickets"][0].id,
            chat_id=777,
            status="waiting",
            current_step_id=step_id,
            started_at=utc_now_naive(),
            run_data=json.dumps({
                "waiting_kind": "worker_needs_input",
                "worker_question": "Should the overlay default to 80% opacity?",
                "waiting_prompt": "Should the overlay default to 80% opacity?",
                "execution_route": {"backend": "pi", "model": "deepseek/deepseek-v4.1-flash-1214"},
            }),
        )
        db.add(run)
        db.commit()
        run_id, ticket_id = run.id, seeded["tickets"][0].id

    dispatched = []
    with patch.object(StepDispatcher, "run_in_workflow", lambda self, s, r: dispatched.append((s, r)) or {"success": True}):
        res = resume_waiting_thread_reply(
            chat_id=777,
            message="Yes, default overlay opacity to 80%.",
            ticket_id=ticket_id,
        )

    assert res is not None and res.get("resumed") is True, f"H3 REPRODUCED: {res}"
    assert res["run_id"] == run_id
    assert dispatched == [(step_id, run_id)]

    with sf() as db:
        run = db.get(AutoWorkflowRun, run_id)
        data = json.loads(run.run_data or "{}")
    assert run.status == "running"
    assert data.get("waiting_kind") is None
    assert data.get("worker_answer") == "Yes, default overlay opacity to 80%."
    assert data.get("human_intervention_state") == "answer_received"


def test_h3_thread_reply_passes_expected_checkpoint_and_records_input_history(isolated_db, temp_git_repo):
    """Dify human_input_service pattern: pass current checkpoint and record reply against request."""
    from distr.core.db import Chat
    from distr.core.workflow.dispatcher import continuations
    from distr.core.workflow.dispatcher.continuations import resume_waiting_thread_reply

    sf = isolated_db["session_factory"]
    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=2, ticket_count=1)
        chat = Chat(title="H3 thread", project_id=seeded["project"].id)
        db.add(chat)
        db.flush()
        step_id = seeded["steps"][0].id
        run = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=seeded["board"].id,
            ticket_id=seeded["tickets"][0].id,
            chat_id=chat.id,
            status="waiting",
            current_step_id=step_id,
            started_at=utc_now_naive(),
            run_data=json.dumps({
                "waiting_kind": "worker_needs_input",
                "worker_question": "Use 24fps or 30fps for export?",
                "waiting_prompt": "Use 24fps or 30fps for export?",
                "execution_route": {"backend": "pi", "model": "deepseek/deepseek-v4.1-flash-1214"},
            }),
        )
        db.add(run)
        db.commit()
        run_id, ticket_id, chat_id = run.id, seeded["tickets"][0].id, chat.id

    seen_checkpoints = []
    real_resume = continuations._resume_worker_needs_input

    def _spy_resume(r_id, feedback, *, expected_checkpoint=None):
        seen_checkpoints.append(expected_checkpoint)
        return real_resume(r_id, feedback, expected_checkpoint=expected_checkpoint)

    with patch.object(continuations, "_resume_worker_needs_input", side_effect=_spy_resume):
        with patch("distr.core.workflow.dispatcher._resume_worker_needs_input", side_effect=_spy_resume):
            with patch.object(StepDispatcher, "run_in_workflow", lambda self, s, r: {"success": True}):
                res = resume_waiting_thread_reply(chat_id=chat_id, message="Use 30fps.", ticket_id=ticket_id)

    assert res is not None and res.get("resumed") is True
    assert len(seen_checkpoints) == 1
    assert isinstance(seen_checkpoints[0], dict) and seen_checkpoints[0], (
        f"Expected non-empty expected_checkpoint dict, got {seen_checkpoints[0]!r}"
    )

    with sf() as db:
        data = json.loads(db.get(AutoWorkflowRun, run_id).run_data or "{}")
    history = data.get("worker_input_history") or []
    assert len(history) == 1
    assert history[0]["question"] == "Use 24fps or 30fps for export?"
    assert history[0]["answer"] == "Use 30fps."


def test_h3_duplicate_thread_reply_is_rejected_without_double_dispatch(isolated_db, temp_git_repo):
    """Dify human_input_service pattern: duplicate reply to an already-answered question returns 409."""
    from distr.core.db import Chat
    from distr.core.workflow.dispatcher.continuations import (
        _resume_worker_needs_input,
        resume_waiting_thread_reply,
    )
    from distr.core.workflow.interactions import _checkpoint_scope

    sf = isolated_db["session_factory"]
    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=2, ticket_count=1)
        chat = Chat(title="H3 dup thread", project_id=seeded["project"].id)
        db.add(chat)
        db.flush()
        step_id = seeded["steps"][0].id
        run = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=seeded["board"].id,
            ticket_id=seeded["tickets"][0].id,
            chat_id=chat.id,
            status="waiting",
            current_step_id=step_id,
            started_at=utc_now_naive(),
            run_data=json.dumps({
                "waiting_kind": "worker_needs_input",
                "worker_question": "Keep existing caption font?",
                "waiting_prompt": "Keep existing caption font?",
                "execution_route": {"backend": "pi", "model": "deepseek/deepseek-v4.1-flash-1214"},
            }),
        )
        db.add(run)
        db.commit()
        run_id, ticket_id, chat_id = run.id, seeded["tickets"][0].id, chat.id
        stale_checkpoint = _checkpoint_scope(db.connection(), int(run_id), require_waiting=False)

    dispatched = []
    with patch.object(StepDispatcher, "run_in_workflow", lambda self, s, r: dispatched.append((s, r)) or {"success": True}):
        first = resume_waiting_thread_reply(chat_id=chat_id, message="Yes, keep it.", ticket_id=ticket_id)
        # Duplicate identical reply on the same thread immediately after
        dup = resume_waiting_thread_reply(chat_id=chat_id, message="Yes, keep it.", ticket_id=ticket_id)
        # Stale-checkpoint direct call must also be rejected cleanly as 409 instead of crashing/re-dispatching
        stale = _resume_worker_needs_input(run_id, "Yes, keep it.", expected_checkpoint=stale_checkpoint)

    assert first is not None and first.get("resumed") is True
    assert dup is not None and dup.get("resumed") is False
    assert dup.get("duplicate") is True
    assert dup.get("status_code") == 409
    assert stale.get("status_code") == 409
    assert len(dispatched) == 1
