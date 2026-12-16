"""Canonical lane lifecycle for DecisionsAI delivery boards."""

from __future__ import annotations

from typing import Any, Iterable

from sqlalchemy import func

from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
from distr.core.db.projects import Project


DELIVERY_LANES: tuple[str, ...] = (
    "Backlog",
    "In Progress",
    "QA",
    "Complete",
)

DELIVERY_SOURCE_LANE = DELIVERY_LANES[0]
DELIVERY_DONE_LANE = DELIVERY_LANES[-1]

_LEGACY_DELIVERY_LANE_ALIASES: dict[str, tuple[str, ...]] = {
    "In Progress": ("Current", "Doing", "Active"),
    "QA": ("QA / Assess", "QA/Assess", "Review", "Testing"),
    "Complete": ("Done", "Completed", "Closed"),
}


def ensure_project_boards(session: Any) -> dict[int, KanbanBoard]:
    """Return one visible primary board per project, creating only missing boards."""
    projects = session.query(Project).filter(Project.deleted_at.is_(None)).order_by(Project.position, Project.name, Project.id).all()
    boards = (
        session.query(KanbanBoard)
        .order_by(KanbanBoard.archived, KanbanBoard.position, KanbanBoard.name, KanbanBoard.id)
        .all()
    )
    by_id = {int(board.id): board for board in boards}
    by_project: dict[int, KanbanBoard] = {}
    for board in boards:
        if board.default_project_id is not None:
            by_project.setdefault(int(board.default_project_id), board)

    result: dict[int, KanbanBoard] = {}
    for project in projects:
        project_id = int(project.id)
        explicit = by_id.get(int(project.kanban_board_id or 0))
        board = (
            explicit
            if explicit is not None and int(explicit.default_project_id or project_id) == project_id
            else by_project.get(project_id)
        )
        if board is None:
            board = KanbanBoard(
                name=project.name or "Untitled",
                description=f"Board for project: {project.name or 'Untitled'}",
                source="database",
                default_project_id=project_id,
            )
            session.add(board)
            session.flush()
            ensure_delivery_lanes(session, int(board.id))
            by_id[int(board.id)] = board
        elif board.default_project_id is None:
            board.default_project_id = project_id
        board.archived = False
        project.kanban_board_id = int(board.id)
        by_project[project_id] = board
        result[project_id] = board
    session.flush()
    return result


def require_automation_lane(lane_name: str) -> str:
    """Validate a lane requested by an agent or background automation.

    ``Complete`` is an acceptance decision, not an execution state.  Keeping
    this guard independent of the workflow dispatcher lets every automated
    entry point (Initiative, chat tools, recovery jobs) enforce the same human
    boundary before it writes a ticket directly.
    """
    target_name = str(lane_name or "").strip()
    from distr.core.kanban.lane_history import is_complete_lane_name

    if is_complete_lane_name(target_name):
        raise ValueError("Only a human may move a QA ticket to Complete")
    return canonical_delivery_lane_name(target_name)


def canonical_delivery_lane_name(lane_name: str) -> str:
    """Map a legacy lane name (e.g. ``Current``) to its canonical lifecycle lane."""
    name = str(lane_name or "").strip()
    key = name.casefold()
    for canonical in DELIVERY_LANES:
        if canonical.casefold() == key:
            return canonical
    for canonical, aliases in _LEGACY_DELIVERY_LANE_ALIASES.items():
        if any(alias.casefold() == key for alias in aliases):
            return canonical
    return name


def ensure_delivery_lanes(
    session: Any,
    board_id: int,
    *,
    legacy_source_names: Iterable[str] = (),
) -> dict[str, KanbanLane]:
    """Ensure a board has the canonical lifecycle without dropping tickets.

    A legacy source lane is renamed to Backlog only when Backlog does not
    already exist. Renaming retains the lane id, so its ticket relationships
    remain untouched.
    """
    lanes = (
        session.query(KanbanLane)
        .filter(KanbanLane.board_id == int(board_id))
        .order_by(KanbanLane.position, KanbanLane.id)
        .all()
    )
    by_name = {str(item.name or "").strip().lower(): item for item in lanes}
    source = by_name.get(DELIVERY_SOURCE_LANE.lower())
    if source is None:
        for legacy_name in legacy_source_names:
            legacy_key = str(legacy_name or "").strip().lower()
            legacy = by_name.get(legacy_key)
            if legacy is None:
                continue
            legacy.name = DELIVERY_SOURCE_LANE
            source = legacy
            by_name[DELIVERY_SOURCE_LANE.lower()] = legacy
            by_name.pop(legacy_key, None)
            break

    # Older Decisions boards used Current / QA Assess / Done. Reuse those
    # lane records when the canonical destination is absent so their tickets,
    # ordering, and audit identity survive the migration without producing a
    # second set of visually conflicting lanes.
    for lane_name, aliases in _LEGACY_DELIVERY_LANE_ALIASES.items():
        canonical_key = lane_name.lower()
        if by_name.get(canonical_key) is not None:
            continue
        for alias in aliases:
            alias_key = alias.lower()
            legacy = by_name.get(alias_key)
            if legacy is None:
                continue
            legacy.name = lane_name
            by_name[canonical_key] = legacy
            by_name.pop(alias_key, None)
            break

    for position, lane_name in enumerate(DELIVERY_LANES):
        lane = by_name.get(lane_name.lower())
        if lane is None:
            lane = KanbanLane(
                board_id=int(board_id),
                name=lane_name,
                position=position,
            )
            session.add(lane)
            session.flush()
            by_name[lane_name.lower()] = lane
        else:
            lane.position = position
    return {name: by_name[name.lower()] for name in DELIVERY_LANES}


_ALLOWED_DELIVERY_TRANSITIONS = frozenset({
    ("Backlog", "In Progress"),
    ("In Progress", "QA"),
    # A rejected QA result may be sent back through the workflow for rework.
    ("QA", "In Progress"),
})


def delivery_lane_transition_error(current_lane_name: str, target_name: str) -> str | None:
    """Return an error string if moving ``current_lane_name`` to ``target_name`` is disallowed."""
    current_name = str(current_lane_name or "").strip()
    canonical_current = canonical_delivery_lane_name(current_name)
    canonical_target = canonical_delivery_lane_name(target_name)
    if canonical_current == canonical_target:
        return None
    if (canonical_current, canonical_target) in _ALLOWED_DELIVERY_TRANSITIONS:
        return None
    return (
        f"Automation may not move a ticket from {current_name or 'an unknown lane'} "
        f"to {canonical_target}; expected Backlog -> In Progress -> QA"
    )


def move_ticket_to_delivery_lane(
    session: Any,
    ticket_id: int,
    lane_name: str,
    *,
    reason: str = "delivery_lane_move",
    raise_on_validation_failure: bool = False,
) -> bool:
    """Move a local ticket through the canonical human-visible lifecycle.

    DecisionsAI owns Backlog -> In Progress -> QA.  Complete is deliberately
    excluded: a human must accept QA and make that final move themselves.
    Returns whether the ticket actually changed lanes. Set
    raise_on_validation_failure when publishing the workflow verdict.
    """
    target_name = require_automation_lane(lane_name)
    if target_name not in {"In Progress", "QA"}:
        raise ValueError("Automation may only move tickets to In Progress or QA")
    ticket = session.query(KanbanTicket).filter(KanbanTicket.id == int(ticket_id)).first()
    if not ticket:
        return False
    current_lane = session.query(KanbanLane).filter(KanbanLane.id == ticket.lane_id).first()
    if not current_lane:
        return False
    lanes = ensure_delivery_lanes(
        session,
        int(current_lane.board_id),
        legacy_source_names=("Scoped work", "To Do", "Current", "Queue", "Queued"),
    )
    target = lanes[target_name]
    already_there = int(ticket.lane_id) == int(target.id)
    if already_there and not raise_on_validation_failure:
        return False
    current_name = str(current_lane.name or "").strip()
    if not already_there:
        transition_error = delivery_lane_transition_error(current_name, target_name)
        if transition_error:
            raise ValueError(transition_error)
    from distr.core.kanban.validation import ValidationBlocked, require_validation_lane

    project_id = ticket.linked_project_id
    if project_id is None and target_name == "QA":
        board = session.get(KanbanBoard, int(current_lane.board_id))
        project_id = board.default_project_id if board else None
    try:
        verified = require_validation_lane(ticket.id, target_name, previous_lane=current_name,
                                           board_id=current_lane.board_id, project_id=project_id, ticket=ticket)
    except ValidationBlocked:
        if raise_on_validation_failure:
            raise
        return False
    if already_there:
        return False
    return _record_delivery_lane_move(session, ticket, target, current_name, reason,
                                      verified_qa=target_name == "QA" and verified is True)


def _record_delivery_lane_move(session, ticket, target, current_name, reason, *, verified_qa=False):
    max_position = (
        session.query(func.max(KanbanTicket.position))
        .filter(KanbanTicket.lane_id == int(target.id))
        .scalar()
    )
    ticket.lane_id = int(target.id)
    ticket.position = (int(max_position) + 1) if max_position is not None else 0
    from distr.core.kanban.lane_history import record_lane_change

    lane_change = record_lane_change(
        session,
        int(ticket.id),
        from_lane=current_name or None,
        to_lane=target.name,
        actor="automation",
        reason=reason,
        source="lifecycle",
    )
    if verified_qa:
        from distr.core.incoming.telegram_updates import retain_qa_handoff

        retain_qa_handoff(session, ticket, lane_change)
    if ticket.source_chat_id:
        from distr.core.kanban.ticket_chat_notify import queue_source_chat_ticket_notice

        queue_source_chat_ticket_notice(session, int(ticket.id), from_lane=current_name, to_lane=target.name)
    return True


STALE_LANE_DAYS = 3


def stale_lane_tickets(session: Any, *, days: int = STALE_LANE_DAYS, now: Any = None) -> list[dict[str, Any]]:
    """In Progress / QA tickets with no work, lane move or edit for ``days`` days.

    Flagged to the owner instead of being left (or re-laned) silently. Read-only.
    """
    from datetime import timedelta

    from distr.core.db.kanban import KanbanBoard, ProjectExecutionSession
    from distr.core.db.time import utc_now_naive
    from distr.core.db.kanban import KanbanTicketLaneHistory

    now = now or utc_now_naive()
    cutoff = now - timedelta(days=max(1, int(days)))
    rows = (
        session.query(KanbanTicket, KanbanLane, KanbanBoard)
        .join(KanbanLane, KanbanLane.id == KanbanTicket.lane_id)
        .join(KanbanBoard, KanbanBoard.id == KanbanLane.board_id)
        .filter(KanbanLane.name.in_(("In Progress", "QA")))
        .all()
    )
    out: list[dict[str, Any]] = []
    for ticket, lane, board in rows:
        stamps = [ticket.modified_date]
        last_move = (
            session.query(func.max(KanbanTicketLaneHistory.created_at))
            .filter(KanbanTicketLaneHistory.ticket_id == ticket.id)
            .scalar()
        )
        last_run = (
            session.query(func.max(ProjectExecutionSession.updated_at))
            .filter(ProjectExecutionSession.ticket_id == ticket.id)
            .scalar()
        )
        stamps += [last_move, last_run]
        last = max((stamp for stamp in stamps if stamp is not None), default=None)
        if last is None or last < cutoff:
            out.append({
                "ticket_id": int(ticket.id),
                "title": str(ticket.title or ""),
                "board": str(board.name or ""),
                "lane": str(lane.name or ""),
                "idle_days": (now - last).days if last else None,
            })
    out.sort(key=lambda item: -(item["idle_days"] or 0))
    return out
