"""Send closed Development ticket time to the Tensology calendar."""
from __future__ import annotations

import json
import logging
import os
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from threading import Lock, Thread
from zoneinfo import ZoneInfo

from distr.core.db import get_session
from distr.core.db.kanban import KanbanTicket, ProjectExecutionEvent, ProjectExecutionSession
from distr.core.db.workflow import DevelopmentCalendarSegment, DevelopmentTimeEntry, DevelopmentWorkItem
from distr.core.reports.calendar_review import load_review
from distr.core.reports.calendar_sync import _client, _projects, _record_local_write, notify_time_entry_changed
from distr.core.secret_redaction import redact_stop_report
from distr.core.tensology_client import TensologyApiError

MIN_BLOCK_SECONDS = 18 * 60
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


def _business_day(utc_value):
    return utc_value.replace(tzinfo=UTC).astimezone(_BUSINESS_ZONE).date()


def _closed_seconds(entries):
    """Count overlapping timer intervals only once."""
    total = 0.0
    previous_end = entries[0].started_at
    for entry in entries:
        effective_start = max(previous_end, entry.started_at)
        total += max(0, (entry.ended_at - effective_start).total_seconds())
        previous_end = max(previous_end, entry.ended_at)
    return int(total), previous_end


def _verified_entry(db, segment, entry):
    """A standalone timer or failed admission is not evidence of verified work."""
    if entry.source not in {"auto_pause", "local_verification"}:
        return False
    run = (
        db.query(ProjectExecutionSession)
        .join(ProjectExecutionEvent, ProjectExecutionEvent.session_id == ProjectExecutionSession.id)
        .filter(
            ProjectExecutionSession.ticket_id == segment.ticket_id,
            ProjectExecutionSession.project_id == segment.project_id,
            ProjectExecutionSession.status == "completed",
            ProjectExecutionEvent.event_type == "development_worker_started",
            ProjectExecutionEvent.created_at <= entry.started_at + timedelta(seconds=3),
            ProjectExecutionSession.completed_at >= entry.ended_at - timedelta(seconds=3),
        )
        .order_by(ProjectExecutionSession.id.desc())
        .first()
    )
    if not run:
        return False
    try:
        packet = json.loads(run.output_packet or "{}")
        verdict = packet.get("completion_review", {}).get("verification", {}).get("status")
    except (ValueError, TypeError, AttributeError):
        return False
    if entry.source == "local_verification":
        return (verdict == "passed" and run.route_type == "local_browser_verification"
                and packet.get("scope") == "local_verification"
                and packet.get("launch", {}).get("timer_entry_id") == entry.id)
    return verdict == "passed" and run.route_type != "local_browser_verification"


def _pending_batches(db, rows, today):
    pending = defaultdict(list)
    batches = {}
    open_days = {
        (item.project_id, _business_day(item.time_started_at))
        for item in db.query(DevelopmentWorkItem)
        .filter(DevelopmentWorkItem.time_paused.is_(False), DevelopmentWorkItem.time_started_at.is_not(None))
    }
    for segment, entry in rows:
        if segment.batch_key:
            if segment.batch_body:
                batches[segment.batch_key] = json.loads(segment.batch_body)
            continue
        if not _verified_entry(db, segment, entry):
            continue
        day = _business_day(entry.started_at)
        is_short = entry.seconds < MIN_BLOCK_SECONDS
        if is_short and (day >= today or (segment.project_id, day) in open_days):
            continue
        # A long segment posts independently. Every short segment belongs to its
        # project's closed day, even when the combined total exceeds 18 minutes.
        pending[segment.project_id, day, None if is_short else entry.id].append((segment, entry))
    return batches, pending


def _prepare_batches(db, batches, eligible, projects, project_map):
    for (project_id, day, standalone), fragments in eligible.items():
        seconds, end = _closed_seconds([entry for _, entry in fragments])
        remote_project = _remote_project(project_id, projects, project_map)
        if remote_project is None or seconds <= 0:
            continue
        lines = []
        for ticket_id in dict.fromkeys(segment.ticket_id for segment, _ in fragments):
            ticket = db.get(KanbanTicket, ticket_id)
            if ticket is None:
                break
            title = " ".join(redact_stop_report(ticket.title or "").split())
            lines.append(f"#{ticket_id} {title}")
        else:
            minutes, remaining = divmod(seconds, 60)
            duration = f"{minutes}m {remaining}s" if remaining else f"{minutes}m"
            key = (
                f"development-timer:{fragments[0][0].ticket_id}:entry:{standalone}"
                if standalone is not None else f"development-timer:project:{project_id}:{day.isoformat()}"
            )
            if key in batches or db.query(DevelopmentCalendarSegment.entry_id).filter_by(batch_key=key).first():
                logger.warning("New fragments require review for the already closed calendar batch %s", key)
                continue
            verification = ("local verification; build acceptance open"
                            if fragments[0][1].source == "local_verification" else "checks passed")
            description = (
                f"{lines[0]} ({duration} tracked Development time, {verification})"
                if standalone is not None else
                f"Verified Development work ({duration})\n" + "\n".join(f"- {line}" for line in lines)
            )
            body = {
                "title": description,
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


def sync_ticket_calendar(*, entry_id=None):
    """Freeze each batch before sending so failed requests retry with the same body and key."""
    with get_session() as db:
        query = (
            db.query(DevelopmentCalendarSegment, DevelopmentTimeEntry)
            .join(DevelopmentTimeEntry, DevelopmentTimeEntry.id == DevelopmentCalendarSegment.entry_id)
            .filter(DevelopmentCalendarSegment.remote_id.is_(None))
            .order_by(DevelopmentTimeEntry.started_at, DevelopmentTimeEntry.id)
        )
        if entry_id is not None:
            query = query.filter(DevelopmentCalendarSegment.entry_id == entry_id)
        rows = query.all()
        batches, eligible = _pending_batches(db, rows, datetime.now(_BUSINESS_ZONE).date())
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
