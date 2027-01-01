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
