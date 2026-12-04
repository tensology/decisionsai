"""Regression tests for Phase 2 runtime reliability fixes:
- First-class Automation.next_run_at honored by adaptive workflow scheduler interval
- list_due_automations chronological next_run_at ordering & expanded active-run status guard
- Tool-bound automation with linked_project_id routes to tool execution (not dev prompt)
- KanbanTicketTool._set_active_local_board keeps Project.in_use aligned via scope.set_active_board
- KanbanTicketTool._action_update_ticket preserves priority when linking a workflow
- KanbanTicketTool._action_delete_ticket detaches DevelopmentWorkItem and Chat development params
- deactivate_project clears linked KanbanBoard.in_use so reconcile_active_scope cannot revive it
- record_ticket_workflow_elapsed avoids double-counting wall-clock time on DevelopmentWorkItem threads
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from unittest.mock import patch

from distr.core.db import Chat, get_session
from distr.core.db.automation import Automation, AutomationRun
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
from distr.core.db.projects import Project
from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun, DevelopmentWorkItem


def test_scheduler_interval_honors_first_class_automation_next_run_at():
    from distr.core.workflow.scheduler import (
        SCHEDULER_POLL_IDLE_MS,
        get_seconds_until_next_due_workflow,
        get_workflow_scheduler_interval_ms,
    )

    now = datetime.utcnow()
    with get_session() as db:
        auto = Automation(
            name="Near-term first-class automation",
            automation_type="scheduled",
            status="active",
            schedule_enabled=True,
            schedule_preset="daily",
            schedule_time="09:00",
            next_run_at=now + timedelta(seconds=30),
        )
        db.add(auto)
        db.commit()

    secs = get_seconds_until_next_due_workflow()
    assert secs is not None
    assert 0 <= secs <= 35
    interval_ms = get_workflow_scheduler_interval_ms()
    assert interval_ms < SCHEDULER_POLL_IDLE_MS
    assert interval_ms <= 35_000


def test_list_due_automations_orders_by_next_run_at_and_skips_initializing_runs():
    from distr.core.automation.store import list_due_automations

    now = datetime.utcnow()
    with get_session() as db:
        later_time_string_earlier_due = Automation(
            name="Earlier due",
            automation_type="scheduled",
            status="active",
            schedule_enabled=True,
            schedule_preset="daily",
            schedule_time="23:55",
            next_run_at=now - timedelta(minutes=10),
        )
        earlier_time_string_later_due = Automation(
            name="Later due",
            automation_type="scheduled",
            status="active",
            schedule_enabled=True,
            schedule_preset="daily",
            schedule_time="01:00",
            next_run_at=now - timedelta(minutes=2),
        )
        already_initializing = Automation(
            name="Initializing run",
            automation_type="scheduled",
            status="active",
            schedule_enabled=True,
            schedule_preset="daily",
            schedule_time="00:30",
            next_run_at=now - timedelta(minutes=15),
        )
        db.add_all([later_time_string_earlier_due, earlier_time_string_later_due, already_initializing])
        db.flush()
        db.add(AutomationRun(automation_id=already_initializing.id, status="initializing"))
        earlier_id = later_time_string_earlier_due.id
        later_id = earlier_time_string_later_due.id
        init_id = already_initializing.id
        db.commit()

    due = list_due_automations()
    due_ids = [item["record_id"] for item in due]
    assert init_id not in due_ids
    assert due_ids.index(earlier_id) < due_ids.index(later_id)


def test_tool_bound_automation_with_linked_project_routes_to_tool_handler(monkeypatch):
    from distr.core import automation_orchestrator

    seen = []
    monkeypatch.setattr(
        automation_orchestrator,
        "ensure_automation_thread",
        lambda auto: 999,
    )
    monkeypatch.setattr(
        "distr.core.workflow.development_control.resume_thread_time",
        lambda cid: None,
    )
    monkeypatch.setattr(
        automation_orchestrator,
        "_dispatch_tool_bound_automation",
        lambda auto, **kw: seen.append(("tool", auto["name"])) or {"status": "completed", "summary": "ok"},
    )
    monkeypatch.setattr(
        automation_orchestrator,
        "_dispatch_development_automation",
        lambda auto, **kw: seen.append(("dev", auto["name"])) or {"status": "running", "summary": "dev"},
    )

    result = automation_orchestrator.dispatch_automation_to_current_chat(
        {
            "id": "auto-1",
            "record_id": 1,
            "name": "Proactive scan",
            "instruction": "",
            "linked_project_id": 42,
            "action_config": {"tool": "proactive_orchestrator"},
        },
        manual=True,
    )
    assert result["status"] == "completed"
    assert seen == [("tool", "Proactive scan")]


def test_activate_board_and_deactivate_project_preserve_unified_scope():
    from distr.core.agent.services.rag.project import deactivate_project
    from distr.core.agent.tools.integrations.kanban_ticket import KanbanTicketTool
    from distr.core.kanban.scope import reconcile_active_scope

    with get_session() as db:
        proj_a = Project(name="Scope Alpha", in_use=True)
        proj_b = Project(name="Scope Beta", in_use=False)
        db.add_all([proj_a, proj_b])
        db.flush()
        board_a = KanbanBoard(name="Scope Alpha", default_project_id=proj_a.id, in_use=True)
        board_b = KanbanBoard(name="Scope Beta", default_project_id=proj_b.id, in_use=False)
        db.add_all([board_a, board_b])
        db.flush()
        proj_a.kanban_board_id = board_a.id
        proj_b.kanban_board_id = board_b.id
        proj_a_id, proj_b_id = proj_a.id, proj_b.id
        board_a_id, board_b_id = board_a.id, board_b.id
        db.commit()

    tool = KanbanTicketTool()
    tool._set_active_local_board(board_b_id)

    with get_session() as db:
        assert db.get(KanbanBoard, board_b_id).in_use is True
        assert db.get(KanbanBoard, board_a_id).in_use is False
        assert db.get(Project, proj_b_id).in_use is True
        assert db.get(Project, proj_a_id).in_use is False

    res = deactivate_project(proj_b_id)
    assert res["success"] is True

    with get_session() as db:
        reconcile_active_scope(db)
        assert db.get(Project, proj_b_id).in_use is False
        assert db.get(KanbanBoard, board_b_id).in_use is False


def test_kanban_tool_update_preserves_priority_and_delete_detaches_thread():
    from distr.core.agent.tools.integrations.kanban_ticket import KanbanTicketTool

    with get_session() as db:
        board = KanbanBoard(name="Tool CRUD Board", in_use=True)
        db.add(board)
        db.flush()
        lane = KanbanLane(board_id=board.id, name="Backlog", position=0)
        db.add(lane)
        db.flush()
        chat = Chat(title="Ticket thread", params=json.dumps({"development": {"ticket_id": None}}))
        db.add(chat)
        db.flush()
        ticket = KanbanTicket(lane_id=lane.id, title="Keep my priority", priority="high", source_chat_id=chat.id)
        db.add(ticket)
        db.flush()
        chat.params = json.dumps({"development": {"ticket_id": ticket.id, "board_ticket_key": f"T-{ticket.id}"}})
        work_item = DevelopmentWorkItem(
            chat_id=chat.id,
            identity_key=f"local:{ticket.id}",
            local_ticket_id=ticket.id,
            ticket_key=f"T-{ticket.id}",
            ticket_lane="Backlog",
        )
        db.add(work_item)
        ticket_id, chat_id = ticket.id, chat.id
        db.commit()

    tool = KanbanTicketTool()
    tool._action_update_ticket(ticket_id, linked_workflow_id=7)
    with get_session() as db:
        refreshed = db.get(KanbanTicket, ticket_id)
        assert refreshed.linked_workflow_id == 7
        assert refreshed.priority == "high"

    tool._action_delete_ticket(ticket_id)
    with get_session() as db:
        assert db.get(KanbanTicket, ticket_id) is None
        wi = db.query(DevelopmentWorkItem).filter_by(chat_id=chat_id).first()
        assert wi.local_ticket_id is None
        assert wi.identity_key == f"chat:{chat_id}"
        chat_params = json.loads(db.get(Chat, chat_id).params)
        assert chat_params["development"]["ticket_id"] is None


def test_record_ticket_workflow_elapsed_does_not_double_count_work_item_thread(monkeypatch):
    from distr.core.kanban.ticket_workflow_engagement import record_ticket_workflow_elapsed

    settled = []
    monkeypatch.setattr(
        "distr.core.workflow.development_control.settle_finished_thread_time",
        lambda cid: settled.append(cid),
    )

    now = datetime.utcnow()
    with get_session() as db:
        board = KanbanBoard(name="Time Board")
        db.add(board)
        db.flush()
        lane = KanbanLane(board_id=board.id, name="In Progress", position=1)
        db.add(lane)
        db.flush()
        chat = Chat(title="Workflow thread")
        db.add(chat)
        db.flush()
        ticket = KanbanTicket(lane_id=lane.id, title="Timed ticket", time_spent="10m", source_chat_id=chat.id)
        db.add(ticket)
        db.flush()
        db.add(DevelopmentWorkItem(chat_id=chat.id, identity_key=f"local:{ticket.id}", local_ticket_id=ticket.id))
        wf = AutoWorkflow(name="WF", workflow_type="task")
        db.add(wf)
        db.flush()
        run = AutoWorkflowRun(
            workflow_id=wf.id,
            ticket_id=ticket.id,
            status="completed",
            started_at=now - timedelta(hours=3),
            completed_at=now,
            run_data=json.dumps({"chat_id": chat.id}),
        )
        db.add(run)
        db.flush()
        ticket_id, run_id, chat_id = ticket.id, run.id, chat.id
        db.commit()

    with patch("distr.core.kanban.ticket_workflow_engagement.notify_ticket_workflow_progress"):
        result = record_ticket_workflow_elapsed(ticket_id=ticket_id, run_id=run_id, status="completed")

    assert settled == [chat_id]
    # Must NOT have added 3h wall-clock (including paused human wait) onto 10m!
    assert result == "10m"
