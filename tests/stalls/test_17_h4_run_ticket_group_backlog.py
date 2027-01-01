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
        workflow = seeded["workflow"]
        workflow.run_settings = '{"execution_mode": "sequential"}'
        workflow_id = workflow.id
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


def test_h4_run_ticket_group_returns_per_ticket_reasons_never_silent_null(isolated_db, temp_git_repo):
    """Multica issue_trigger pattern: every ticket in a group gets an explicit status + reason."""
    sf = isolated_db["session_factory"]
    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=2, ticket_count=2)
        workflow = seeded["workflow"]
        workflow.run_settings = '{"execution_mode": "sequential"}'
        workflow_id = workflow.id
        t1, t2 = seeded["tickets"][0], seeded["tickets"][1]
        t1.context_notes = None
        t2.context_notes = None
        t1.workflow_status = None
        t2.workflow_status = None
        db.commit()
        t1_id, t2_id = t1.id, t2.id

    # Simulate one ticket launching and a second ticket queued behind it in sequential mode
    with patch.object(StepDispatcher, "run_in_workflow", lambda self, s, r: {"success": True}):
        res = start_workflow_ticket_group(
            workflow_id,
            [{"ticket_id": t1_id}, {"ticket_id": t2_id}],
            dispatch_async=False,
        )

    ticket_results = res.get("ticket_results")
    assert isinstance(ticket_results, list) and len(ticket_results) == 2, (
        f"Expected explicit per-ticket decisions in ticket_results, got {res}"
    )
    by_ticket = {row["ticket_id"]: row for row in ticket_results}
    assert by_ticket[t1_id]["status"] == "started"
    assert by_ticket[t1_id]["run_id"] is not None
    assert by_ticket[t1_id]["reason"]
    assert by_ticket[t2_id]["status"] == "queued"
    assert by_ticket[t2_id]["run_id"] is None
    assert by_ticket[t2_id]["reason"]

    # When dispatch_work_item declines a ticket (returns run_id=None), it must return status='declined' + reason
    with patch(
        "distr.core.workflow.work_dispatch.dispatch_work_item",
        return_value={"run_id": None, "status": "blocked_by_active_run", "message": "Ticket already has an active run"},
    ):
        declined_res = start_workflow_ticket_group(
            workflow_id,
            [{"ticket_id": t1_id}],
            dispatch_async=False,
        )
    declined_by_ticket = {row["ticket_id"]: row for row in (declined_res.get("ticket_results") or [])}
    assert declined_by_ticket[t1_id]["status"] == "declined"
    assert declined_by_ticket[t1_id]["run_id"] is None
    assert "active run" in declined_by_ticket[t1_id]["reason"].lower()


def test_h4_workflow_launch_routes_do_not_bypass_shared_dispatch_entrypoint():
    """VNX dispatch_sidedoor_audit pattern: web routes must use dispatch_work_item or start_workflow_ticket_group."""
    import re
    from pathlib import Path

    routes_root = Path(__file__).resolve().parents[2] / "distr" / "gui" / "web" / "routes"
    direct_start_re = re.compile(r"\bstart_workflow_run\s*\(")
    shared_launch_re = re.compile(r"\b(?:dispatch_work_item|start_workflow_ticket_group)\s*\(")

    expected_launch_route_files = {
        "development/threads.py",
        "development/workflow_execution.py",
        "kanban/dispatch_routes.py",
        "kanban/external_board_routes.py",
    }

    bypass_violations = []
    discovered_launch_files = set()
    for path in sorted(routes_root.rglob("*.py")):
        rel = path.relative_to(routes_root).as_posix()
        text = path.read_text(encoding="utf-8")
        if direct_start_re.search(text):
            bypass_violations.append(rel)
        if shared_launch_re.search(text):
            discovered_launch_files.add(rel)

    assert bypass_violations == [], (
        f"Web route(s) bypass dispatch_work_item by calling start_workflow_run directly: {bypass_violations}"
    )
    assert discovered_launch_files <= expected_launch_route_files, (
        f"Unregistered workflow-launch route file(s) added: {discovered_launch_files - expected_launch_route_files}"
    )
