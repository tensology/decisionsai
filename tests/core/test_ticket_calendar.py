from contextlib import contextmanager
from datetime import date, datetime, timedelta
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from distr.core.db import Base, Chat
from distr.core.db.kanban import (
    KanbanBoard, KanbanLane, KanbanTicket, ProjectExecutionEvent, ProjectExecutionSession,
)
from distr.core.db.projects import Project
from distr.core.db.workflow import DevelopmentCalendarSegment, DevelopmentTimeEntry, DevelopmentWorkItem
from distr.core.reports import ticket_calendar
from distr.core.tensology_client import TensologyApiError
from distr.core.workflow import development_control


def test_pending_short_time_groups_by_project_and_closed_sast_day(monkeypatch):
    start = datetime(2026, 11, 29, 21, 30)
    db = SimpleNamespace(query=lambda *_: SimpleNamespace(filter=lambda *_: []))
    monkeypatch.setattr(ticket_calendar, "_verified_entry", lambda _, segment, __: segment.ticket_id != 3)
    rows = [
        (SimpleNamespace(ticket_id=ticket_id, project_id=project_id, batch_key=None),
         SimpleNamespace(id=i, started_at=start + timedelta(minutes=offset), seconds=seconds))
        for i, (ticket_id, project_id, offset, seconds) in enumerate(
            ((1, 2, 0, 480), (1, 3, 0, 480), (2, 2, 10, 480), (1, 2, 30, 480),
             (3, 2, 11, 480), (4, 2, 40, 1080)), 1)
    ]
    batches, pending = ticket_calendar._pending_batches(db, rows, date(2026, 11, 30))
    assert not batches
    assert {key: [entry.id for _, entry in entries] for key, entries in pending.items()} == {
        (2, date(2026, 11, 29), None): [1, 3],
        (3, date(2026, 11, 29), None): [2],
        (2, date(2026, 11, 30), 6): [6],
    }


def test_ticket_timer_groups_short_verified_work_and_retries_without_duplicate(tmp_path, monkeypatch):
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

    class ClosedDay(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 30, 12, tzinfo=tz)

    monkeypatch.setattr(ticket_calendar, "datetime", ClosedDay)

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
        second_ticket = KanbanTicket(lane_id=lane.id, title="Verify quote totals")
        second_chat = Chat(title="Quote totals")
        db.add_all((second_ticket, second_chat))
        db.flush()
        second_item = DevelopmentWorkItem(
            chat_id=second_chat.id, project_id=project.id, local_ticket_id=second_ticket.id,
            identity_key="quote-totals",
        )
        db.add(second_item)
        db.flush()
        second_ticket_id, second_item_id = second_ticket.id, second_item.id
        db.commit()

    start = datetime(2026, 11, 29, 7)

    def record(offset, seconds, *, owner=item_id, verified=True):
        with session() as db:
            item = db.get(DevelopmentWorkItem, owner)
            item.time_started_at = start + timedelta(seconds=offset)
            item.time_paused = False
            item.time_accumulated_seconds = development_control._close_running_segment(
                db, item, item.time_started_at + timedelta(seconds=seconds), "auto_pause",
            )
            if seconds and verified:
                run = ProjectExecutionSession(
                    ticket_id=item.local_ticket_id, project_id=project_id, route_type="cli", route_backend="test",
                    status="completed", started_at=item.time_started_at,
                    completed_at=item.time_started_at + timedelta(seconds=seconds),
                    output_packet='{"completion_review":{"verification":{"status":"passed"}}}',
                )
                db.add(run)
                db.flush()
                db.add(ProjectExecutionEvent(session_id=run.id, event_type="development_worker_started",
                                             created_at=item.time_started_at))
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
    record(905, 60, owner=second_item_id)  # Same project overlap is only counted once.
    record(1200, 20, owner=second_item_id, verified=False)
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
        "title": (f"Verified Development work (15m)\n- #{ticket_id} Check mobile quote layout"
                  f"\n- #{second_ticket_id} Verify quote totals"),
        "start_at": "2026-11-29T07:02:58+00:00",
        "end_at": "2026-11-29T07:17:58+00:00",
        "project_id": 91, "billable": False, "ticket_source": "decisionsai", "ticket_key": key,
    }
    assert notifications == [{"entry_id": 57, "event": "created", "origin": "decisions"}]
    with session() as db:
        assert db.get(KanbanTicket, ticket_id).time_spent == "15m"
        assert db.query(DevelopmentTimeEntry).count() == 7
        assert db.query(DevelopmentCalendarSegment).filter_by(remote_id=57).count() == 6
        assert db.query(DevelopmentCalendarSegment).filter_by(remote_id=None).count() == 1
    engine.dispose()
