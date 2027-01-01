"""H4: Ticket-group launch for Backlog tickets matches send-to-workflow.

POST /api/workflows/{id}/run-ticket-group (start_workflow_ticket_group) must
launch Backlog tickets with a real non-null run_id (just like send-to-workflow)
instead of returning run_id: None without creating AutoWorkflowRun rows.
"""
from __future__ import annotations

from unittest.mock import patch

from distr.core.db.kanban import KanbanTicket
from distr.core.db.workflow import AutoWorkflowRun
from distr.core.workflow.dispatcher import StepDispatcher, start_workflow_ticket_group
from tests.stalls.conftest import seed_workflow_graph


def test_h4_run_ticket_group_launches_backlog_tickets_with_real_run_id(isolated_db, temp_git_repo):
    sf = isolated_db["session_factory"]
    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=2, ticket_count=2)
        workflow_id = seeded["workflow"].id
        t1, t2 = seeded["tickets"][0], seeded["tickets"][1]
        # Backlog tickets with no prior ticket_request_source in context_notes.
        t1.context_notes = None
        t2.context_notes = None
        t1.workflow_status = None
        t2.workflow_status = None
        db.commit()
        t1_id, t2_id = t1.id, t2.id

    with patch.object(StepDispatcher, "run_in_workflow", lambda self, s, r: {"success": True}):
        res = start_workflow_ticket_group(
            workflow_id,
            [{"ticket_id": t1_id}, {"ticket_id": t2_id}],
            dispatch_async=False,
        )

    assert res.get("success") is True, f"H4 REPRODUCED: start_workflow_ticket_group failed: {res}"
    started = res.get("started") or []
    assert len(started) >= 1, f"H4 REPRODUCED: no started runs: {res}"
    assert started[0].get("run_id") is not None, (
        f"H4 REPRODUCED: run_ticket_group returned run_id=None for Backlog ticket: {res}"
    )

    with sf() as db:
        run = db.get(AutoWorkflowRun, int(started[0]["run_id"]))
        assert run is not None
        assert run.ticket_id == t1_id
