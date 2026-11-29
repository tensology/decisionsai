from contextlib import contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from distr.core.db import Base, Chat
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
from distr.core.db.projects import Project
from distr.core.db.workflow import DevelopmentCalendarSegment, DevelopmentTimeEntry, DevelopmentWorkItem
from distr.core.reports import ticket_calendar
from distr.core.tensology_client import TensologyApiError
from distr.core.workflow import development_control


def test_pending_time_stays_separate_by_ticket_project_and_sast_day():
    start = datetime(2026, 11, 29, 21, 30)
    rows = [
        (SimpleNamespace(ticket_id=ticket_id, project_id=project_id, batch_key=None),
         SimpleNamespace(started_at=start + timedelta(minutes=offset), seconds=480))
        for ticket_id, project_id, offset in ((1, 2, 0), (1, 3, 0), (2, 2, 0), (1, 2, 30))
    ]
    assert ticket_calendar._pending_batches(rows) == ({}, [])


def test_ticket_timer_batches_fifteen_real_minutes_and_retries_without_duplicate(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'timers.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)

    @contextmanager
    def session():
        with factory() as db:
            yield db

    monkeypatch.setattr(ticket_calendar, "get_session", session)
    monkeypatch.setattr(ticket_calendar, "load_review", lambda: {})
    notifications = []
    monkeypatch.setattr(ticket_calendar, "notify_time_entry_changed", lambda **details: notifications.append(details))
    monkeypatch.setattr(ticket_calendar, "_record_local_write", lambda remote_id: None)

    with session() as db:
        project = Project(name="Example", folder_location=str(tmp_path))
        board = KanbanBoard(name="Delivery")
        chat = Chat(title="Delivery")
        db.add_all((project, board, chat))
        db.flush()
        lane = KanbanLane(board_id=board.id, name="In Progress")
        db.add(lane)
        db.flush()
        ticket = KanbanTicket(lane_id=lane.id, title="Check mobile quote layout", time_spent="2s")
        db.add(ticket)
        db.flush()
        item = DevelopmentWorkItem(
            chat_id=chat.id, project_id=project.id, local_ticket_id=ticket.id, identity_key="mobile-quote",
        )
        db.add(item)
        db.flush()
        item_id, ticket_id, project_id = item.id, ticket.id, project.id
        db.commit()

    start = datetime(2026, 11, 29, 7)

    def record(offset, seconds):
        with session() as db:
            item = db.get(DevelopmentWorkItem, item_id)
            item.time_started_at = start + timedelta(seconds=offset)
            item.time_paused = False
            item.time_accumulated_seconds = development_control._close_running_segment(
                db, item, item.time_started_at + timedelta(seconds=seconds), "auto_pause",
            )
            item.time_started_at = None
            item.time_paused = True
            development_control._sync_ticket_time(db, item, item.time_accumulated_seconds)
            db.commit()

    class Client:
        def __init__(self):
            self.requests = []
            self.mapped = False

        def get(self, path):
            assert path == "projects"
            return [{"id": 91, "decisions_project_id": project_id}] if self.mapped else []

        def post(self, path, body, *, idempotency_key):
            assert path == "time-entries"
            self.requests.append((idempotency_key, body))
            if len(self.requests) == 1:
                raise TensologyApiError("response lost", code="unavailable")
            return {"id": 57}

    client = Client()
    monkeypatch.setattr(ticket_calendar, "_client", lambda: client)
    for offset, duration in ((0, 0), (1, 2), (10, 240), (250, 240), (600, 240)):
        record(offset, duration)
    assert ticket_calendar.sync_ticket_calendar() == 0
    with session() as db:
        assert not db.get(KanbanTicket, ticket_id).time_spent

    record(900, 178)  # 15 minutes of work, separated by idle gaps.
    assert ticket_calendar.sync_ticket_calendar() == 0
    assert client.requests == []
    monkeypatch.setattr(ticket_calendar, "_client", lambda: None)
    assert ticket_calendar.sync_ticket_calendar() == 0
    monkeypatch.setattr(ticket_calendar, "_client", lambda: client)
    client.mapped = True
    assert ticket_calendar.sync_ticket_calendar() == 0  # lost response
    assert ticket_calendar.sync_ticket_calendar() == 1
    assert ticket_calendar.sync_ticket_calendar() == 0
    assert len(client.requests) == 2
    assert client.requests[0] == client.requests[1]
    key, payload = client.requests[0]
    assert payload == {
        "title": f"#{ticket_id} Check mobile quote layout (15m tracked Development time)",
        "start_at": "2026-11-29T07:02:58+00:00",
        "end_at": "2026-11-29T07:17:58+00:00",
        "project_id": 91, "billable": False, "ticket_source": "decisionsai", "ticket_key": key,
    }
    assert notifications == [{"entry_id": 57, "event": "created", "origin": "decisions"}]
    with session() as db:
        assert db.get(KanbanTicket, ticket_id).time_spent == "15m"
        assert db.query(DevelopmentTimeEntry).count() == 5
        assert {row.remote_id for row in db.query(DevelopmentCalendarSegment)} == {57}
    engine.dispose()
