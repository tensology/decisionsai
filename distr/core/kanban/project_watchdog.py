"""Project Kanban Watchdog: bounded concurrent ticket runner (default 3 at a time).

Admits eligible Backlog tickets through the Development workflow dispatcher and
promotes verified In Progress tickets to QA. Completion remains a human action.
"""

from __future__ import annotations

import logging
from typing import Any

from distr.core.db import get_session
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket, ProjectExecutionSession
from distr.core.db.workflow import AutoWorkflowRun
from distr.core.initiative.attention import recorded_ticket_hold_reason, ticket_hold_reason
from distr.core.kanban.lifecycle import _record_delivery_lane_move
from distr.core.kanban.project_execution import ticket_history_age_filter
from distr.core.kanban.validation import ValidationBlocked, require_validation_lane
from distr.core.workflow.ticket_dispatch import build_ticket_run_item
from distr.core.workflow.work_dispatch import dispatch_work_item

logger = logging.getLogger(__name__)

_BACKLOG_NAMES = {"backlog", "to do", "todo", "queued"}
_IN_PROGRESS_NAMES = {"in progress", "in_progress", "doing", "active", "working"}
_QA_NAMES = {"qa", "review", "in review", "testing", "verification"}
_ACTIVE_EXECUTIONS = ("initializing", "queued", "running", "waiting", "paused")
WATCHDOG_SOURCE = "project_watchdog"
MAX_ACTIVE_TICKETS = 12


def _workflow_ticket_limit(db, workflow_id: int | None) -> int | None:
    """Resolve a workflow's own concurrency limit (1 for sequential, up to 12 for parallel)."""
    if not workflow_id:
        return None
    try:
        from distr.core.db.workflow import AutoWorkflow
        from distr.core.workflow.dispatcher.packet_quality import _workflow_run_settings

        workflow = db.query(AutoWorkflow).filter(AutoWorkflow.id == int(workflow_id)).first()
        if not workflow:
            return None
        settings = _workflow_run_settings(workflow)
        if settings.get("execution_mode") == "parallel":
            return max(1, min(int(settings.get("max_parallel_tickets") or 1), MAX_ACTIVE_TICKETS))
        return 1
    except Exception:
        return None


def _capacity(max_concurrent: int | None, *, workflow_limit: int | None = None) -> int:
    if workflow_limit is not None:
        return max(1, min(int(workflow_limit), MAX_ACTIVE_TICKETS))
    if max_concurrent is None:
        return 1
    return max(1, min(int(max_concurrent or 1), MAX_ACTIVE_TICKETS))


def active_ticket_ids(db, board_id: int | None = None) -> set[int]:
    """Count a ticket once when both its workflow and worker are active."""
    from distr.core.workflow.dispatcher.packet_quality import workflow_run_occupies_execution_slot

    executions = (db.query(ProjectExecutionSession.ticket_id)
        .join(KanbanTicket, KanbanTicket.id == ProjectExecutionSession.ticket_id)
        .filter(
            ticket_history_age_filter(ProjectExecutionSession.started_at, KanbanTicket.created_date),
            ProjectExecutionSession.completed_at.is_(None),
            ProjectExecutionSession.status.in_(_ACTIVE_EXECUTIONS),
        ).distinct())
    runs = db.query(AutoWorkflowRun).join(KanbanTicket, KanbanTicket.id == AutoWorkflowRun.ticket_id).filter(
        ticket_history_age_filter(AutoWorkflowRun.started_at, KanbanTicket.created_date),
        AutoWorkflowRun.status.in_(("running", "waiting")),
    )
    if board_id is not None:
        executions = executions.join(KanbanLane, KanbanLane.id == KanbanTicket.lane_id).filter(
            KanbanLane.board_id == board_id,
        )
        runs = runs.join(KanbanLane, KanbanLane.id == KanbanTicket.lane_id).filter(
            KanbanLane.board_id == board_id,
        )
    execution_ids = {int(ticket_id) for (ticket_id,) in executions}
    execution_ids.update(int(run.ticket_id) for run in runs if workflow_run_occupies_execution_slot(run))
    return execution_ids


def watchdog_scope_error(ticket, *, board_id, workflow_id, project_id, scope, started=False) -> str | None:
    lane = ticket.lane if ticket is not None else None
    board = lane.board if lane else None
    lane_name = str(lane.name or "").strip().lower() if lane else ""
    in_original_backlog = lane and lane.id == scope.get("lane_id") and lane_name in _BACKLOG_NAMES
    if (
        not ticket or ticket.merged_into_ticket_id or not board or board.archived
        or board.id != board_id or not (in_original_backlog or (started and lane_name in _IN_PROGRESS_NAMES))
        or (ticket.linked_workflow_id or board.default_workflow_id) != workflow_id
        or str(ticket.linked_project_id or board.default_project_id) != str(project_id)
    ):
        return "The watchdog ticket is no longer in its selected backlog, project, or workflow."
    return None


def watchdog_dispatch_error(db, *, ticket_id, board_id, workflow_id, project_id, scope) -> str | None:
    """Recheck the candidate and shared capacity inside the run's writer transaction."""
    if not isinstance(scope, dict) or not ticket_id or not board_id or not project_id:
        return "The watchdog launch is missing its ticket, board, or project scope."
    try:
        wf_limit = _workflow_ticket_limit(db, workflow_id)
        scope_max = scope.get("max_concurrent")
        cap = _capacity(scope_max, workflow_limit=wf_limit if scope_max is None else None)
    except (TypeError, ValueError):
        return "The watchdog launch has an invalid ticket limit."
    ticket = db.get(KanbanTicket, ticket_id, with_for_update=True)
    error = watchdog_scope_error(ticket, board_id=board_id, workflow_id=workflow_id,
                                 project_id=project_id, scope=scope)
    if error:
        return error
    reason = recorded_ticket_hold_reason(ticket.context_notes)
    if reason:
        return reason
    active = active_ticket_ids(db, board_id)
    if ticket_id in active:
        return "This ticket already has an active run."
    if len(active) >= cap:
        return "This board has reached its active ticket limit."
    return None


def _find_lane(lanes: list[KanbanLane], names: set[str]) -> KanbanLane | None:
    for lane in lanes:
        if str(lane.name or "").strip().lower() in names:
            return lane
    for lane in lanes:
        low = str(lane.name or "").strip().lower()
        if any(token in low for token in names):
            return lane
    return None


def watchdog_status(board_id: int, max_concurrent: int | None = None) -> dict[str, Any]:
    """Return current Backlog / In Progress / QA counts for a board."""
    with get_session() as db:
        board = db.get(KanbanBoard, int(board_id))
        wf_limit = _workflow_ticket_limit(db, getattr(board, "default_workflow_id", None)) if board else None
        cap = _capacity(max_concurrent, workflow_limit=wf_limit if max_concurrent is None else None)
        if not board:
            raise LookupError(f"Board {board_id} not found.")
        lanes = (
            db.query(KanbanLane)
            .filter(KanbanLane.board_id == int(board_id))
            .order_by(KanbanLane.position.asc(), KanbanLane.id.asc())
            .all()
        )
        backlog_lane = _find_lane(lanes, _BACKLOG_NAMES)
        in_progress_lane = _find_lane(lanes, _IN_PROGRESS_NAMES)
        qa_lane = _find_lane(lanes, _QA_NAMES)

        route_counts = {"configured": 0, "missing_project": 0, "missing_workflow": 0}
        backlog_count = 0
        if backlog_lane:
            routes = db.query(KanbanTicket.linked_project_id, KanbanTicket.linked_workflow_id).filter(
                KanbanTicket.lane_id == backlog_lane.id, KanbanTicket.merged_into_ticket_id.is_(None),
            ).all()
            backlog_count = len(routes)
            for project_id, workflow_id in routes:
                has_project = bool(project_id or board.default_project_id)
                has_workflow = bool(workflow_id or board.default_workflow_id)
                # Missing counts can overlap. A configured route still needs dispatch preflight.
                route_counts["configured"] += int(has_project and has_workflow)
                route_counts["missing_project"] += int(not has_project)
                route_counts["missing_workflow"] += int(not has_workflow)

        def _count(lane: KanbanLane | None) -> int:
            if not lane:
                return 0
            return (
                db.query(KanbanTicket)
                .filter(KanbanTicket.lane_id == lane.id, KanbanTicket.merged_into_ticket_id.is_(None))
                .count()
            )

        in_prog_tickets = []
        if in_progress_lane:
            rows = (
                db.query(KanbanTicket)
                .filter(KanbanTicket.lane_id == in_progress_lane.id, KanbanTicket.merged_into_ticket_id.is_(None))
                .order_by(KanbanTicket.position.asc(), KanbanTicket.id.asc())
                .all()
            )
            in_prog_tickets = [{"id": t.id, "title": t.title} for t in rows]

        active_count = len(active_ticket_ids(db, board.id))
        return {
            "board_id": int(board_id),
            "project_id": board.default_project_id,
            "max_concurrent": cap,
            "lanes": {
                "backlog": backlog_lane.id if backlog_lane else None,
                "in_progress": in_progress_lane.id if in_progress_lane else None,
                "qa": qa_lane.id if qa_lane else None,
            },
            "counts": {
                "backlog": backlog_count,
                "in_progress": len(in_prog_tickets),
                "qa": _count(qa_lane),
            },
            "backlog_routes": route_counts,
            "active_across_boards": len(active_ticket_ids(db)),
            "active_on_board": active_count,
            "available_slots": max(0, cap - active_count),
            "in_progress_tickets": in_prog_tickets,
        }


def watchdog_tick(board_id: int, max_concurrent: int | None = None) -> dict[str, Any]:
    """Run one bounded watchdog cycle:
    1. Move In Progress tickets with completed sessions and verified evidence -> QA.
    2. Admit Backlog tickets while this board has execution slots available.
    """
    cap = _capacity(max_concurrent) if max_concurrent is not None else 1
    moved_to_qa: list[dict[str, Any]] = []
    qa_blocked: list[dict[str, Any]] = []
    admitted: list[dict[str, Any]] = []
    held: list[dict[str, Any]] = []

    with get_session() as db:
        connection = db.connection()
        if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        board = db.get(KanbanBoard, int(board_id))
        if not board:
            raise LookupError(f"Board {board_id} not found.")
        if board.archived:
            raise ValueError("The board is archived.")
        if max_concurrent is None:
            wf_limit = _workflow_ticket_limit(db, getattr(board, "default_workflow_id", None))
            cap = _capacity(None, workflow_limit=wf_limit)
        lanes = (
            db.query(KanbanLane)
            .filter(KanbanLane.board_id == int(board_id))
            .order_by(KanbanLane.position.asc(), KanbanLane.id.asc())
            .all()
        )
        backlog_lane = _find_lane(lanes, _BACKLOG_NAMES)
        in_progress_lane = _find_lane(lanes, _IN_PROGRESS_NAMES)
        qa_lane = _find_lane(lanes, _QA_NAMES)

        if not backlog_lane or not in_progress_lane or not qa_lane:
            raise ValueError("Board must have Backlog, In Progress, and QA lanes.")

        # Keep a previous completion from moving a ticket while its rerun is active.
        active_ids = active_ticket_ids(db, board.id)
        in_prog_rows = (
            db.query(KanbanTicket)
            .filter(KanbanTicket.lane_id == in_progress_lane.id, KanbanTicket.merged_into_ticket_id.is_(None))
            .order_by(KanbanTicket.position.asc(), KanbanTicket.id.asc())
            .all()
        )
        for ticket in in_prog_rows:
            if ticket.id in active_ids:
                continue
            latest_session = (
                db.query(ProjectExecutionSession)
                .filter(
                    ProjectExecutionSession.ticket_id == ticket.id,
                    ticket_history_age_filter(ProjectExecutionSession.started_at, ticket.created_date),
                )
                .order_by(ProjectExecutionSession.id.desc())
                .first()
            )
            if not latest_session or str(latest_session.status or "").lower() not in {"completed", "done", "succeeded"}:
                continue
            try:
                require_validation_lane(
                    ticket.id, "QA", previous_lane=in_progress_lane.name, board_id=board.id,
                    project_id=ticket.linked_project_id or board.default_project_id, ticket=ticket,
                )
            except ValidationBlocked as exc:
                qa_blocked.append({"id": ticket.id, "session_id": latest_session.id, "reason": str(exc)})
                continue
            _record_delivery_lane_move(db, ticket, qa_lane, in_progress_lane.name, "watchdog_verified_for_qa")
            moved_to_qa.append({"id": ticket.id, "title": ticket.title, "session_id": latest_session.id})

        backlog_id, progress_id = backlog_lane.id, in_progress_lane.id
        candidates = [
            (ticket.id, ticket.title, ticket.linked_project_id or board.default_project_id,
             ticket.linked_workflow_id or board.default_workflow_id)
            for ticket in db.query(KanbanTicket)
            .filter(KanbanTicket.lane_id == backlog_id, KanbanTicket.merged_into_ticket_id.is_(None))
            .order_by(KanbanTicket.position.asc(), KanbanTicket.id.asc())
        ]
        db.commit()

    scope = {"lane_id": backlog_id, "max_concurrent": cap}
    for ticket_id, title, project_id, workflow_id in candidates:
        with get_session() as db:
            if len(active_ticket_ids(db, board_id)) >= cap:
                break
        reason = ticket_hold_reason(ticket_id)
        if reason:
            held.append({"id": ticket_id, "reason": reason})
            continue
        if not workflow_id or not project_id:
            held.append({"id": ticket_id, "reason": "No project or workflow is assigned."})
            continue
        try:
            item = build_ticket_run_item(ticket_id, workflow_id)
            result = dispatch_work_item(
                workflow_id=workflow_id, ticket_id=ticket_id, title=title, context=item["context"],
                board_id=board_id, project_id=project_id, source_type=WATCHDOG_SOURCE,
                source_ref=f"ticket:{ticket_id}", dispatch_async=True,
                run_metadata={
                    **item["run_metadata"], "watchdog_scope": scope, "skip_ticket_queue_advance": True,
                },
                _session_provider=get_session,
            )
        except (ValueError, RuntimeError) as exc:
            held.append({"id": ticket_id, "reason": str(exc)})
            continue
        if not result.get("run_id") or result.get("error") or result.get("success") is False:
            held.append({"id": ticket_id, "reason": result.get("error") or result.get("message")
                         or "Dispatch has not accepted the ticket."})
            continue
        admitted.append({"id": ticket_id, "title": title, "run_id": result["run_id"]})

    with get_session() as db:
        backlog_remaining = (
            db.query(KanbanTicket)
            .filter(KanbanTicket.lane_id == backlog_id, KanbanTicket.merged_into_ticket_id.is_(None))
            .count()
        )
        progress_tickets = {
            ticket_id for (ticket_id,) in db.query(KanbanTicket.id)
            .filter(KanbanTicket.lane_id == progress_id, KanbanTicket.merged_into_ticket_id.is_(None))
        }
        active_count = len(active_ticket_ids(db, board_id))
        active_across_boards = len(active_ticket_ids(db))

    return {
        "success": True,
        "board_id": int(board_id),
        "max_concurrent": cap,
        "moved_to_qa": moved_to_qa,
        "qa_blocked": qa_blocked,
        "admitted_runs": admitted,
        "held_tickets": held,
        "promoted_to_in_progress": [item for item in admitted if item["id"] in progress_tickets],
        "in_progress_count": len(progress_tickets),
        "backlog_remaining": backlog_remaining,
        "active_across_boards": active_across_boards,
        "active_on_board": active_count,
        "available_slots": max(0, cap - active_count),
    }
