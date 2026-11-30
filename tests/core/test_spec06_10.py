import json
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from distr.core.db import Base
from distr.core.db.kanban import KanbanTicket, ProjectExecutionSession
from distr.core.db.workflow import DevelopmentCalendarSegment, DevelopmentTimeEntry
from distr.core.reports.ticket_calendar import _prepare_batches


@pytest.mark.parametrize("offset,duration,expected", [
    (-2, 600, True), (-7200, 600, False), (-7200, 7800, True),
    (-2, 1200, True), (-120, 60, True), (3600, 600, False),
])
def test_time_entry_title_matches_run_overlap(tmp_path, offset, duration, expected):
    engine = create_engine(f"sqlite:///{tmp_path / 'calendar.db'}")
    Base.metadata.create_all(engine)
    start = datetime(2026, 11, 29, 12)
    try:
        with Session(engine) as db:
            ticket = KanbanTicket(title="Verify sample process", lane_id=1)
            db.add(ticket)
            db.flush()
            run_start = start + timedelta(seconds=offset)
            db.add(ProjectExecutionSession(
                ticket_id=ticket.id, project_id=7, status="completed", started_at=run_start,
                completed_at=run_start + timedelta(seconds=duration),
                output_packet=json.dumps({"completion_review": {"verification": {"status": "passed"}}}),
            ))
            entry = DevelopmentTimeEntry(work_item_id=1, chat_id=1, started_at=start,
                ended_at=start + timedelta(minutes=15), seconds=900)
            db.add(entry)
            db.flush()
            segment = DevelopmentCalendarSegment(entry_id=entry.id, ticket_id=ticket.id, project_id=7)
            db.add(segment)
            batches = _prepare_batches(db, {}, [(7, ticket.id, [(segment, entry)])],
                {91: {"decisions_project_id": 7}}, {})
            title = next(iter(batches.values()))["title"]
            assert ("checks passed" in title) is expected
    finally:
        engine.dispose()
