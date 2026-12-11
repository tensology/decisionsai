"""E2E: sequential queue auto-advances to the next ticket after a successful run."""

from __future__ import annotations

import contextlib
import json
import time
from pathlib import Path
from unittest.mock import patch

import distr.core.db.orchestrator  # noqa: F401
import distr.core.db.workflow  # noqa: F401
from distr.core.db import Chat, ChatTurnEvent
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
from distr.core.db.orchestrator import OrchestratorEvent
from distr.core.db.projects import Project
from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun
from distr.core.project_cli_backends import registry as backend_registry

from tests.core.workflow_e2e_harness import (
    MatrixFakeBackend,
    apply_preset_to_workflow,
    get_session_factory,
    make_factory,
    wait_for_terminal_run,
    workflow_patch_stack,
)
import pytest

pytestmark = pytest.mark.slow


@pytest.fixture(autouse=True)
def isolate_queue_storage_and_closeout(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr("distr.core.kanban.validation.require_validation_lane", lambda *a, **kw: None)


def _seed_two_queued_tickets(factory, tmp_path, workflow_id: int) -> dict:
    session = factory()
    try:
        project = Project(
            name="Queue Handoff Project",
            folder_location=str(tmp_path),
            coding_backend="pi",
            in_use=True,
        )
        session.add(project)
        session.flush()

        board = KanbanBoard(
            name="Queue Board",
            in_use=True,
            default_project_id=project.id,
            default_workflow_id=workflow_id,
        )
        session.add(board)
        session.flush()

        lane = KanbanLane(board_id=board.id, name="Queue", position=0)
        session.add(lane)
        session.flush()

        ticket_a = KanbanTicket(
            lane_id=lane.id,
            title="First queued ticket",
            description="First in queue.",
            linked_project_id=project.id,
            linked_workflow_id=workflow_id,
            workflow_queue_position=1,
            position=0,
        )
        ticket_b = KanbanTicket(
            lane_id=lane.id,
            title="Second queued ticket",
            description="Should auto-start after first completes.",
            linked_project_id=project.id,
            linked_workflow_id=workflow_id,
            workflow_queue_position=3,
            position=1,
        )
        unrelated_board = KanbanBoard(name="Other project board", in_use=True, default_workflow_id=workflow_id)
        session.add(unrelated_board)
        session.flush()
        unrelated_lane = KanbanLane(board_id=unrelated_board.id, name="Backlog", position=0)
        session.add(unrelated_lane)
        session.flush()
        unrelated_ticket = KanbanTicket(
            lane_id=unrelated_lane.id,
            title="Unrelated ticket with an earlier global queue position",
            linked_workflow_id=workflow_id,
            workflow_queue_position=2,
            position=0,
        )
        from distr.core.work_intake.service import record_ticket_request
        for ticket in (ticket_a, ticket_b):
            record_ticket_request(ticket, f"Implement {ticket.title}", f"fixture-turn:{ticket.workflow_queue_position}")
        session.add(ticket_a)
        session.add(ticket_b)
        session.add(unrelated_ticket)
        session.flush()

        ids = {
            "project_id": project.id,
            "board_id": board.id,
            "ticket_a_id": ticket_a.id,
            "ticket_b_id": ticket_b.id,
        }
        session.commit()
        return ids
    finally:
        session.close()


def _set_sequential_run_settings(factory, workflow_id: int) -> None:
    session = factory()
    try:
        wf = session.query(AutoWorkflow).filter(AutoWorkflow.id == workflow_id).one()
        wf.run_settings = json.dumps(
            {
                "execution_mode": "sequential",
                "concurrency_scope": "workflow",
                "max_parallel_tickets": 1,
                "branch_per_ticket": True,
                # Headless queue test: no human checkpoints to wait on.
                "human_checkpoints": False,
            }
        )
        session.commit()
    finally:
        session.close()


def test_sequential_queue_auto_starts_next_ticket(tmp_path):
    from distr.core.workflow.dispatcher import _active_runs, _runs_lock, start_workflow_run
    from distr.core.workflow_engine.agent_bridge import WorkflowAgentBridge

    # Queue handoff crosses worker threads.  A StaticPool in-memory SQLite
    # connection cannot safely serve concurrent cursors and causes intermittent
    # SQLAlchemy row-decoding failures unrelated to workflow behavior.
    factory = make_factory(tmp_path, memory=False)
    applied = apply_preset_to_workflow(factory, "development-ticket-to-implementation")
    workflow_id = applied["workflow_id"]
    _set_sequential_run_settings(factory, workflow_id)
    ids = _seed_two_queued_tickets(factory, tmp_path, workflow_id)

    MatrixFakeBackend.calls = 0
    original_pi = backend_registry._BACKENDS.get("pi")
    backend_registry._BACKENDS["pi"] = MatrixFakeBackend()

    first_run_id = None
    second_run_id = None
    try:
        with contextlib.ExitStack() as stack:
            report = WorkflowAgentBridge._generate_report
            for patcher in workflow_patch_stack(factory, tmp_path):
                stack.enter_context(patcher)
            stack.enter_context(patch("distr.core.chat_turns.get_session", get_session_factory(factory)))
            stack.enter_context(patch("distr.core.chat_turns._broadcast"))
            stack.enter_context(patch("distr.core.chat.record_chat_audit_event"))
            stack.enter_context(patch("distr.core.workflow_engine.agent_bridge.WorkflowAgentBridge._generate_report", report))

            result = start_workflow_run(
                workflow_id,
                board_id=ids["board_id"],
                ticket_id=ids["ticket_a_id"],
                run_metadata={
                    "project_id": ids["project_id"],
                    "project_name": "Queue Handoff Project",
                    "project_folder": str(tmp_path),
                    "ticket_title": "First queued ticket",
                },
            )
            assert "error" not in result, result
            first_run_id = result["run_id"]

            first_run = wait_for_terminal_run(factory, first_run_id, timeout=90.0)
            assert first_run.status == "completed"

            # The completion receipt is committed before asynchronous handoff.
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                with factory() as session:
                    successor = session.query(AutoWorkflowRun).filter_by(
                        workflow_id=workflow_id, ticket_id=ids["ticket_b_id"],
                    ).one_or_none()
                    if successor:
                        second_run_id = successor.id
                        assert successor.status in ("running", "waiting", "completed")
                        break
                time.sleep(0.05)
            assert second_run_id is not None, "expected auto-started run for second ticket"

            if second_run_id:
                second_run = wait_for_terminal_run(factory, second_run_id, timeout=90.0)
                assert second_run.status == "completed"
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    with factory() as session:
                        run = session.get(AutoWorkflowRun, second_run_id)
                        data = json.loads(run.run_data or "{}")
                        if data.get("terminal_receipt") and "terminal_turn_pending" not in data:
                            turn_id = data["development_turn_id"]
                            assert session.query(ChatTurnEvent).filter_by(
                                chat_id=run.chat_id, turn_id=turn_id, event_type="turn_completed",
                            ).count() == 1
                            notices = session.query(Chat).filter_by(parent_id=run.chat_id).all()
                            assert sum(json.loads(row.params or "{}").get("workflow_reply")
                                       == {"run_id": run.id, "turn_id": turn_id} for row in notices) == 1
                            break
                    time.sleep(0.05)
                else:
                    pytest.fail("The queued workflow did not finish publishing its launch turn.")

            with factory() as session:
                decision_run_ids = {
                    event.run_id for event in session.query(OrchestratorEvent).filter(
                        OrchestratorEvent.run_id.in_((first_run_id, second_run_id)),
                    )
                    if json.loads(event.payload or "{}").get("orchestration", {}).get("subtype")
                    == "workflow_step_route_decided"
                }
                assert decision_run_ids == {first_run_id, second_run_id}

            with _runs_lock:
                for run_id in list(_active_runs.keys()):
                    ctx = _active_runs.pop(run_id, None)
                    if ctx and ctx.event_loop is not None:
                        ctx.event_loop.call_soon_threadsafe(ctx.event_loop.stop)
    finally:
        if original_pi is not None:
            backend_registry._BACKENDS["pi"] = original_pi
