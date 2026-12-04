"""Project Kanban Watchdog: bounded concurrent ticket runner (default 3 at a time).

Moves unblocked tickets from Backlog -> In Progress (up to max_concurrent) and
promotes verified/completed In Progress tickets to QA. Never moves tickets into
Done (human review gate).
"""

from __future__ import annotations

import logging
from typing import Any

from distr.core.db import get_session
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket, ProjectExecutionSession
from distr.core.kanban.project_execution import create_execution_session

logger = logging.getLogger(__name__)

_BACKLOG_NAMES = {"backlog", "to do", "todo", "queued"}
_IN_PROGRESS_NAMES = {"in progress", "in_progress", "doing", "active", "working"}
_QA_NAMES = {"qa", "review", "in review", "testing", "verification"}


def _find_lane(lanes: list[KanbanLane], names: set[str]) -> KanbanLane | None:
    for lane in lanes:
        if str(lane.name or "").strip().lower() in names:
            return lane
    for lane in lanes:
        low = str(lane.name or "").strip().lower()
        if any(token in low for token in names):
            return lane
    return None


def watchdog_status(board_id: int, max_concurrent: int = 3) -> dict[str, Any]:
    """Return current Backlog / In Progress / QA counts for a board."""
    cap = max(1, min(int(max_concurrent or 3), 5))
    with get_session() as db:
        board = db.get(KanbanBoard, int(board_id))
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
                "backlog": _count(backlog_lane),
                "in_progress": len(in_prog_tickets),
                "qa": _count(qa_lane),
            },
            "in_progress_tickets": in_prog_tickets,
        }


def watchdog_tick(board_id: int, max_concurrent: int = 3) -> dict[str, Any]:
    """Run one bounded watchdog cycle:
    1. Move In Progress tickets whose latest execution session completed -> QA.
    2. Promote up to (max_concurrent - in_progress_count) Backlog tickets -> In Progress.
    """
    cap = max(1, min(int(max_concurrent or 3), 5))
    moved_to_qa: list[dict[str, Any]] = []
    promoted_to_in_progress: list[dict[str, Any]] = []

    with get_session() as db:
        board = db.get(KanbanBoard, int(board_id))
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

        if not backlog_lane or not in_progress_lane or not qa_lane:
            raise ValueError("Board must have Backlog, In Progress, and QA lanes.")

        # 1. Promote completed In Progress tickets to QA.
        in_prog_rows = (
            db.query(KanbanTicket)
            .filter(KanbanTicket.lane_id == in_progress_lane.id, KanbanTicket.merged_into_ticket_id.is_(None))
            .order_by(KanbanTicket.position.asc(), KanbanTicket.id.asc())
            .all()
        )
        still_active = 0
        for ticket in in_prog_rows:
            latest_session = (
                db.query(ProjectExecutionSession)
                .filter(ProjectExecutionSession.ticket_id == ticket.id)
                .order_by(ProjectExecutionSession.id.desc())
                .first()
            )
            if latest_session and str(latest_session.status or "").lower() in {"completed", "done", "succeeded"}:
                ticket.lane_id = qa_lane.id
                moved_to_qa.append({"id": ticket.id, "title": ticket.title, "session_id": latest_session.id})
            else:
                still_active += 1

        # 2. Fill up to max_concurrent slots from Backlog -> In Progress.
        slots = max(0, cap - still_active)
        if slots > 0:
            backlog_rows = (
                db.query(KanbanTicket)
                .filter(KanbanTicket.lane_id == backlog_lane.id, KanbanTicket.merged_into_ticket_id.is_(None))
                .order_by(KanbanTicket.position.asc(), KanbanTicket.id.asc())
                .limit(slots)
                .all()
            )
            for ticket in backlog_rows:
                ticket.lane_id = in_progress_lane.id
                project_id = ticket.linked_project_id or board.default_project_id
                session_id = None
                if project_id:
                    session_id = create_execution_session(
                        project_id=int(project_id),
                        ticket_id=int(ticket.id),
                        origin="project_watchdog",
                        input_packet={"ticket_id": int(ticket.id), "title": ticket.title},
                    )
                promoted_to_in_progress.append({
                    "id": ticket.id,
                    "title": ticket.title,
                    "session_id": session_id,
                })

        db.commit()

        backlog_remaining = (
            db.query(KanbanTicket)
            .filter(KanbanTicket.lane_id == backlog_lane.id, KanbanTicket.merged_into_ticket_id.is_(None))
            .count()
        )
        in_progress_count = still_active + len(promoted_to_in_progress)

    return {
        "success": True,
        "board_id": int(board_id),
        "max_concurrent": cap,
        "moved_to_qa": moved_to_qa,
        "promoted_to_in_progress": promoted_to_in_progress,
        "in_progress_count": in_progress_count,
        "backlog_remaining": backlog_remaining,
    }
