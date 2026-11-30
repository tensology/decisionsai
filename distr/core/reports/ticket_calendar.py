"""Send closed Development ticket time to the Tensology calendar."""
from __future__ import annotations

import json
import logging
import os
from collections import defaultdict
from datetime import UTC, timedelta
from threading import Lock, Thread
from uuid import uuid4
from zoneinfo import ZoneInfo

from distr.core.db import get_session
from distr.core.db.kanban import KanbanTicket, ProjectExecutionSession
from distr.core.db.workflow import DevelopmentCalendarSegment, DevelopmentTimeEntry
from distr.core.reports.calendar_review import load_review
from distr.core.reports.calendar_sync import _client, _projects, _record_local_write, notify_time_entry_changed
from distr.core.secret_redaction import redact_stop_report
from distr.core.tensology_client import TensologyApiError

MIN_BLOCK_SECONDS = 15 * 60
POLL_INTERVAL_MS = 15_000
_BUSINESS_ZONE = ZoneInfo("Africa/Johannesburg")
_worker_lock = Lock()
logger = logging.getLogger(__name__)


def _remote_project(local_id, projects, project_map):
    mapped = project_map.get(str(local_id))
    if mapped is not None:
        return mapped if mapped in projects else None
    matches = [remote_id for remote_id, project in projects.items() if project.get("decisions_project_id") == local_id]
    return matches[0] if len(matches) == 1 else None


def _closed_seconds(entries):
    """Count overlapping timer intervals only once."""
    total = 0
    previous_end = entries[0].started_at
    for entry in entries:
        effective_start = max(previous_end, entry.started_at)
        total += max(0, int((entry.ended_at - effective_start).total_seconds()))
        previous_end = max(previous_end, entry.ended_at)
    return total, previous_end


def _verified_outcome(db, ticket_id, project_id, start, end):
    run = (
        db.query(ProjectExecutionSession)
        .filter_by(ticket_id=ticket_id, project_id=project_id)
        .filter(ProjectExecutionSession.started_at <= end,
                ProjectExecutionSession.completed_at >= start - timedelta(seconds=60))
        .order_by(ProjectExecutionSession.completed_at.desc())
        .first()
    )
    if not run:
        return ""
    if run.status in {"failed", "blocked", "cancelled", "interrupted"}:
        return f", run {run.status}"
    try:
        verdict = json.loads(run.output_packet or "{}").get("completion_review", {}).get("verification", {})
    except (ValueError, AttributeError):
        return ""
    return ", checks passed" if run.status == "completed" and verdict.get("status") == "passed" else ""


def _pending_batches(rows):
    pending = defaultdict(list)
    batches = {}
    for segment, entry in rows:
        if segment.batch_key:
            if segment.batch_body:
                batches[segment.batch_key] = json.loads(segment.batch_body)
            continue
        day = entry.started_at.replace(tzinfo=UTC).astimezone(_BUSINESS_ZONE).date()
        pending[segment.project_id, segment.ticket_id, day].append((segment, entry))

    return batches, [
        (project_id, ticket_id, fragments)
        for (project_id, ticket_id, _), fragments in pending.items()
        if sum(entry.seconds for _, entry in fragments) >= MIN_BLOCK_SECONDS
    ]


def _prepare_batches(db, batches, eligible, projects, project_map):
    for project_id, ticket_id, fragments in eligible:
        seconds, end = _closed_seconds([entry for _, entry in fragments])
        if seconds < MIN_BLOCK_SECONDS:
            continue
        remote_project = _remote_project(project_id, projects, project_map)
        ticket = db.get(KanbanTicket, ticket_id)
        if remote_project is None or ticket is None:
            continue
        key = f"development-timer:{ticket_id}:{uuid4().hex}"
        minutes, remaining = divmod(seconds, 60)
        duration = f"{minutes}m {remaining}s" if remaining else f"{minutes}m"
        outcome = _verified_outcome(db, ticket_id, project_id, fragments[0][1].started_at, end)
        suffix = f" ({duration} tracked Development time{outcome})"
        title = " ".join(redact_stop_report(ticket.title or "").split())
        prefix = f"#{ticket_id} " + title
        body = {
            "title": prefix[:255 - len(suffix)].rstrip() + suffix,
            "start_at": (end - timedelta(seconds=seconds)).replace(tzinfo=UTC).isoformat(),
            "end_at": end.replace(tzinfo=UTC).isoformat(),
            "project_id": remote_project,
            "billable": False,
            "ticket_source": "decisionsai",
            "ticket_key": key,
        }
        encoded_body = json.dumps(body)
        for segment, _ in fragments:
            segment.batch_key = key
            segment.batch_body = encoded_body
        batches[key] = body
    db.commit()
    return batches


def sync_ticket_calendar():
    """Freeze each batch before sending so failed requests retry with the same body and key."""
    with get_session() as db:
        rows = (
            db.query(DevelopmentCalendarSegment, DevelopmentTimeEntry)
            .join(DevelopmentTimeEntry, DevelopmentTimeEntry.id == DevelopmentCalendarSegment.entry_id)
            .filter(DevelopmentCalendarSegment.remote_id.is_(None))
            .order_by(DevelopmentTimeEntry.started_at, DevelopmentTimeEntry.id)
            .all()
        )
        batches, eligible = _pending_batches(rows)
        if not batches and not eligible:
            return 0
        client = _client()
        if client is None:
            return 0
        if eligible:
            batches = _prepare_batches(db, batches, eligible, _projects(client),
                                       (load_review() or {}).get("project_map", {}))
        delivered = 0
        for key, body in batches.items():
            try:
                response = client.post("time-entries", body, idempotency_key=key)
                remote_id = response.get("id") if isinstance(response, dict) else None
                if type(remote_id) is not int or remote_id <= 0:
                    logger.warning("Tensology has not confirmed timer block %s", key)
                    continue
            except TensologyApiError as exc:
                logger.warning("Tensology timer block %s is pending retry (%s)", key, exc.code)
                continue
            db.query(DevelopmentCalendarSegment).filter_by(batch_key=key).update({"remote_id": remote_id})
            db.commit()
            delivered += 1
            _record_local_write(remote_id)
            notify_time_entry_changed(entry_id=remote_id, event="created", origin="decisions")
        return delivered


def queue_ticket_calendar_sync():
    """Poll in one background worker to keep network calls off the desktop thread."""
    if os.environ.get("DECISIONS_TEST_MODE") == "1" or not _worker_lock.acquire(blocking=False):
        return

    def sync():
        try:
            sync_ticket_calendar()
        except TensologyApiError as exc:
            logger.warning("Tensology ticket calendar sync deferred (%s)", exc.code)
        except Exception:
            logger.exception("Ticket calendar sync failed and will retry")
        finally:
            _worker_lock.release()

    try:
        Thread(target=sync, name="ticket-calendar-sync", daemon=True).start()
    except Exception:
        _worker_lock.release()
        raise
