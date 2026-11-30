"""Track an owner-authorized local check without advancing build acceptance."""

from contextlib import contextmanager
import fcntl
import json
from pathlib import Path

from distr.core.db import get_session
from distr.core.db.kanban import (
    KanbanBoard, KanbanLane, KanbanTicket, KanbanTicketLaneHistory, ProjectExecutionEvent, ProjectExecutionSession,
)
from distr.core.db.time import utc_now_naive
from distr.core.db.workflow import DevelopmentTimeEntry, DevelopmentWorkItem
from distr.core.kanban.lifecycle import _record_delivery_lane_move, move_ticket_to_delivery_lane
from distr.core.kanban.project_execution import _execution_session_for_write, create_execution_session
from distr.core.workflow.development_control import _close_running_segment, _sync_ticket_time, start_thread_time


ROUTE = "local_browser_verification"
LEGACY_PILOT_REASON = "Owner-approved local browser and timer verification; build acceptance remains open"


def reserve(*, ticket_id, board_id, project_id, chat_id, owner_request_ref, lease):
    if not owner_request_ref or not lease_active(lease):
        raise ValueError("Local verification needs the owner's request and a live worker lease.")
    return create_execution_session(
        ticket_id=ticket_id, project_id=project_id, origin="development",
        route_type=ROUTE, route_backend="playwright-firefox", local_verification=True,
        selection_reason="Owner-authorized local browser verification. Build acceptance stays open.",
        input_packet={"chat_id": chat_id, "board_id": board_id, "owner_request_ref": owner_request_ref,
                      "worker_lease": lease},
    )


@contextmanager
def worker_lease(path):
    """The owning runner holds the lock until it closes the browser and timer."""
    path = Path(path).resolve()
    with path.open("xb") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield str(path)


def lease_active(path):
    if not isinstance(path, str):
        return False
    try:
        with Path(path).open("rb") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        pass
    return False


def owned_worker_active(row):
    return row.route_type == ROUTE and lease_active(json.loads(row.input_packet).get("worker_lease"))


def _scope(db, row):
    inputs = json.loads(row.input_packet)
    ticket = db.get(KanbanTicket, row.ticket_id)
    item = db.query(DevelopmentWorkItem).filter_by(
        local_ticket_id=row.ticket_id, project_id=row.project_id, chat_id=inputs["chat_id"],
    ).one_or_none()
    if not ticket or not item or ticket.lane.board_id != inputs["board_id"]:
        raise ValueError("The local run is no longer on its original ticket, board and thread.")
    board = db.get(KanbanBoard, ticket.lane.board_id)
    if (ticket.linked_project_id or board.default_project_id) != row.project_id:
        raise ValueError("The local run is no longer linked to its original project.")
    return ticket, item


def _event(db, row, kind, message, payload):
    db.add(ProjectExecutionEvent(session_id=row.id, event_type=kind, status=row.status,
                                 message=message, payload=json.dumps(payload), created_at=utc_now_naive()))


def _latest_move(db, ticket_id):
    return db.query(KanbanTicketLaneHistory).filter_by(ticket_id=ticket_id).order_by(
        KanbanTicketLaneHistory.id.desc()).first()


def _restore_qa(db, ticket, reason):
    # Reopen the existing review position. The canonical build validation files
    # and the ticket's build status are untouched.
    qa = db.query(KanbanLane).filter_by(board_id=ticket.lane.board_id, name="QA").one()
    _record_delivery_lane_move(db, ticket, qa, "In Progress", reason)


def _restore_interrupted_pilot(db, ticket, item, current_row):
    prior = _latest_move(db, ticket.id)
    if prior is None or prior.from_lane != "QA":
        return False
    if prior.reason == LEGACY_PILOT_REASON and prior.source == "http_move":
        if not item.time_paused or item.time_started_at:
            return False
    else:
        interrupted = db.query(ProjectExecutionSession).filter(
            ProjectExecutionSession.ticket_id == ticket.id, ProjectExecutionSession.id < current_row.id,
        ).order_by(ProjectExecutionSession.id.desc()).first()
        if (not interrupted or interrupted.route_type != ROUTE or interrupted.status not in {"interrupted", "cancelled"}
                or not interrupted.completed_at or prior.reason != f"Local verification #{interrupted.id}: linked worker started"):
            return False
        if item.time_started_at:
            launch = json.loads(interrupted.input_packet).get("local_launch") or {}
            if item.time_started_at.isoformat() != launch.get("started_at"):
                return False
            item.time_accumulated_seconds = _close_running_segment(
                db, item, interrupted.completed_at, "local_verification_interrupted",
            )
            item.time_started_at = None
            item.time_paused = True
            item.time_last_activity_at = interrupted.completed_at
            _sync_ticket_time(db, item, item.time_accumulated_seconds)
    _restore_qa(db, ticket, "Restore the prior QA position after the interrupted local pilot.")
    db.flush()
    db.expire(ticket, ["lane"])
    return True


def start(session_id, *, worker_pid):
    """Publish the confirmed process, linked timer and lane change together."""
    with get_session() as db:
        row = _execution_session_for_write(db, session_id)
        if row is None or row.route_type != ROUTE or row.status != "queued":
            raise ValueError("The local verification reservation is no longer queued.")
        ticket, item = _scope(db, row)
        if ticket.lane.name == "In Progress" and not _restore_interrupted_pilot(db, ticket, item, row):
            raise ValueError("The existing In Progress position is not from the interrupted local pilot.")
        if not item.time_paused or item.time_started_at:
            raise ValueError("The Development thread timer already has an owner.")
        if ticket.lane.name != "QA":
            raise ValueError("Run local verification from the ticket's existing QA position.")
        now = utc_now_naive()
        start_thread_time(db, item, now)
        reason = f"Local verification #{row.id}: linked worker started"
        if not move_ticket_to_delivery_lane(db, ticket.id, "In Progress", reason=reason):
            raise ValueError("The linked worker could not move the ticket to In Progress.")
        db.flush()
        move = _latest_move(db, ticket.id)
        launch = {"lane_history_id": move.id, "started_at": now.isoformat(), "worker_pid": worker_pid}
        inputs = json.loads(row.input_packet)
        inputs["local_launch"] = launch
        row.input_packet = json.dumps(inputs)
        row.status = "running"
        row.updated_at = now
        _event(db, row, "development_worker_started", reason, launch)
        db.commit()
        return launch


def finish(session_id, *, report=None, error=""):
    """Close the exact timer and restore QA only if this run still owns the lane."""
    with get_session() as db:
        row = _execution_session_for_write(db, session_id)
        if row is None or row.route_type != ROUTE or row.completed_at:
            raise ValueError("The local verification session is no longer active.")
        inputs = json.loads(row.input_packet)
        ticket, item = _scope(db, row)
        now = utc_now_naive()
        launch = inputs.get("local_launch")
        proof = {}
        entry_id = None
        if launch:
            move = db.get(KanbanTicketLaneHistory, launch["lane_history_id"])
            owns_timer = (not item.time_paused and item.time_started_at is not None
                          and item.time_started_at.isoformat() == launch["started_at"])
            if owns_timer:
                item.time_accumulated_seconds = _close_running_segment(db, item, now, "local_verification")
                item.time_paused = True
                item.time_last_activity_at = now
                started_at = item.time_started_at
                item.time_started_at = None
                _sync_ticket_time(db, item, item.time_accumulated_seconds)
                db.flush()
                entry = db.query(DevelopmentTimeEntry).filter_by(
                    work_item_id=item.id, started_at=started_at, source="local_verification").first()
                entry_id = entry.id if entry else None
                transitions = db.query(KanbanTicketLaneHistory.id).filter(
                    KanbanTicketLaneHistory.ticket_id == ticket.id,
                    KanbanTicketLaneHistory.to_lane == "In Progress",
                    KanbanTicketLaneHistory.created_at >= row.started_at,
                    KanbanTicketLaneHistory.created_at < now,
                ).count()
                proof = {"session_id": row.id, "lane_history_id": move.id, "timer_entry_id": entry_id,
                         "timer_start": started_at.isoformat(), "timer_stop": now.isoformat(),
                         "seconds": int((now - started_at).total_seconds()), "in_progress_moves": transitions}
                if not (entry_id and transitions == 1 and row.started_at <= started_at <= move.created_at < now):
                    error = error or "Local P0 could not verify one linked lane move and advancing timer."
            else:
                error = error or "The local verification lost ownership of the thread timer."
            if ticket.lane.name == "In Progress" and _latest_move(db, ticket.id).id == move.id:
                _restore_qa(db, ticket, f"Local verification #{row.id} stopped; build acceptance remains open.")
        if not launch or not report:
            error = error or "The local verification did not produce a browser report."
        row.status = "failed" if error else "completed"
        row.error = error
        row.completed_at = row.updated_at = now
        result = {"scope": "local_verification", "build_acceptance": "open", "launch": proof,
                  "completion_review": {"verification": {"status": "failed" if error else "passed"}},
                  "browser_report": report, "error": error}
        row.output_packet = json.dumps(result)
        _event(db, row, "local_verification_finished", error or "Local checks finished.", result)
        db.commit()
    if result["error"] == "" and entry_id is not None:
        from distr.core.reports.ticket_calendar import MIN_BLOCK_SECONDS, sync_ticket_calendar

        if proof["seconds"] >= MIN_BLOCK_SECONDS:
            sync_ticket_calendar(entry_id=entry_id)
    return result
