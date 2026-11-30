"""Ticket PUT persists supplied notes and preserves omitted notes and execution state."""

from contextlib import contextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from distr.core.db import Base
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
from distr.gui.web.routes import kanban


@pytest.fixture
def ticket_api(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'tickets.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    @contextmanager
    def get_session():
        with factory.begin() as session:
            yield session

    monkeypatch.setattr(kanban, "get_session", get_session)
    monkeypatch.setattr(
        "distr.core.workspace_memory.lifecycle.hook_ensure_workspace",
        lambda *_a, **_k: None,
    )
    with get_session() as session:
        board = KanbanBoard(name="Notes regression")
        session.add(board)
        session.flush()
        lane = KanbanLane(board_id=board.id, name="In Progress", position=0)
        session.add(lane)
        session.flush()
        ticket = KanbanTicket(
            lane_id=lane.id, title="Preserve ticket state",
            context_notes="Existing notes", workflow_status="running",
        )
        session.add(ticket)
        session.flush()
        ticket_id, lane_id = ticket.id, lane.id

    app = FastAPI()
    app.include_router(kanban.create_routes(), prefix="/api")
    try:
        with TestClient(app) as client:
            yield client, get_session, ticket_id, lane_id
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "payload, expected_notes",
    [
        pytest.param({"context_notes": "  Exact notes\nSecond line\t "},
                     "  Exact notes\nSecond line\t ", id="supplied"),
        pytest.param({}, "Existing notes", id="omitted"),
    ],
)
def test_update_ticket_context_notes(ticket_api, payload, expected_notes):
    client, get_session, ticket_id, lane_id = ticket_api
    response = client.put(f"/api/tickets/tickets/{ticket_id}", json=payload)
    assert response.status_code == 200, response.text
    with get_session() as session:
        ticket = session.get(KanbanTicket, ticket_id)
        assert ticket.context_notes == expected_notes
        assert ticket.lane_id == lane_id
        assert ticket.workflow_status == "running"
