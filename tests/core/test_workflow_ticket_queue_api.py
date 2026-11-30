"""Regression: workflow ticket queue API must not 500 when tickets have projects."""

from __future__ import annotations

import contextlib
import json
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from distr.core.db import Base


def _make_factory():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


@contextlib.contextmanager
def _session_ctx(factory):
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _seed_workflow_ticket(factory):
    from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
    from distr.core.db.projects import Project
    from distr.core.db.workflow import AutoWorkflow

    session = factory()
    try:
        workflow = AutoWorkflow(name="Development", status="active")
        project = Project(
            name="Spotify",
            folder_location="/tmp/spotify-remake",
            coding_backend="cursor",
            in_use=True,
        )
        session.add_all([workflow, project])
        session.flush()

        board = KanbanBoard(
            name="[e2e] Product board",
            default_project_id=project.id,
            in_use=True,
        )
        session.add(board)
        session.flush()

        lane = KanbanLane(board_id=board.id, name="Backlog", position=0)
        session.add(lane)
        session.flush()

        ticket = KanbanTicket(
            lane_id=lane.id,
            title="Tighten the now-playing bar",
            description="Make the scrubber easier to grab.",
            linked_project_id=project.id,
            linked_workflow_id=workflow.id,
            workflow_queue_position=0,
            position=0,
        )
        session.add(ticket)
        session.commit()
        return workflow.id, ticket.id
    finally:
        session.close()


def test_get_workflow_tickets_includes_cli_route_without_500():
    from distr.gui.web.routes.kanban import create_routes

    factory = _make_factory()
    workflow_id, ticket_id = _seed_workflow_ticket(factory)

    def get_session():
        return _session_ctx(factory)

    app = FastAPI()
    with patch("distr.gui.web.routes.kanban.get_session", get_session):
        app.include_router(create_routes(), prefix="/api")
        client = TestClient(app, headers={"Origin": "http://testserver", "sec-fetch-site": "same-origin",
                                          "sec-fetch-mode": "cors"})
        response = client.get(f"/api/tickets/workflows/{workflow_id}/tickets")

    assert response.status_code == 200, response.text
    rows = response.json()
    assert len(rows) == 1
    assert rows[0]["id"] == ticket_id
    assert isinstance(rows[0].get("cli_route"), dict)


def test_workflow_board_view_uses_lightweight_ticket_payload():
    from distr.core.db.kanban import (
        KanbanBoard,
        KanbanLane,
        KanbanTicket,
        KanbanTicketFile,
        KanbanTicketLink,
        KanbanTicketTodo,
    )
    from distr.gui.web.routes.kanban import create_routes

    factory = _make_factory()
    with factory() as session:
        board = KanbanBoard(name="Workflow board", in_use=True)
        session.add(board)
        session.flush()
        lane = KanbanLane(board_id=board.id, name="Backlog", position=0)
        session.add(lane)
        session.flush()
        ticket = KanbanTicket(
            lane_id=lane.id,
            title="Compact payload ticket",
            description="Only sidebar fields should come back.",
            time_estimate="2h",
            time_spent="30m",
            workflow_status="waiting",
            position=0,
        )
        session.add(ticket)
        session.flush()
        session.add(KanbanTicketFile(ticket_id=ticket.id, filename="spec.md", file_path="/tmp/spec.md"))
        session.add(KanbanTicketLink(ticket_id=ticket.id, title="Attachment", url="https://example.com"))
        session.add(KanbanTicketTodo(ticket_id=ticket.id, text="Investigate", done=False, position=0))
        session.commit()
        board_id = board.id
        ticket_id = ticket.id

    def get_session():
        return _session_ctx(factory)

    app = FastAPI()
    with patch("distr.gui.web.routes.kanban.get_session", get_session):
        app.include_router(create_routes(), prefix="/api")
        client = TestClient(app, headers={"Origin": "http://testserver", "sec-fetch-site": "same-origin",
                                          "sec-fetch-mode": "cors"})
        response = client.get(f"/api/tickets/boards/{board_id}/workflow-view")

    assert response.status_code == 200, response.text
    payload = response.json()
    row = payload["lanes"][0]["tickets"][0]
    assert row["id"] == ticket_id
    assert row["time_estimate"] == "2h"
    assert row["time_spent"] == "30m"
    assert row["workflow_status"] == "waiting"
    assert "files" not in row
    assert "links" not in row
    assert "todos" not in row


def test_create_ticket_auto_complexity_stores_assessed_level():
    from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
    from distr.gui.web.routes.kanban import create_routes

    factory = _make_factory()
    with factory() as session:
        board = KanbanBoard(name="Auto complexity board", in_use=True)
        session.add(board)
        session.flush()
        lane = KanbanLane(board_id=board.id, name="Backlog", position=0)
        session.add(lane)
        session.commit()
        lane_id = lane.id

    def get_session():
        return _session_ctx(factory)

    app = FastAPI()
    with patch("distr.gui.web.routes.kanban.get_session", get_session):
        app.include_router(create_routes(), prefix="/api")
        client = TestClient(app, headers={"Origin": "http://testserver", "sec-fetch-site": "same-origin",
                                          "sec-fetch-mode": "cors"})
        response = client.post(
            "/api/tickets/tickets",
            json={
                "lane_id": lane_id,
                "title": "Migrate workflow orchestration",
                "description": "Add database schema migration, regression tests, server deployment, and websocket integration.",
                "priority": "medium",
                "complexity": "auto",
            },
        )

    assert response.status_code == 200, response.text
    ticket_id = response.json()["id"]
    with factory() as session:
        ticket = session.get(KanbanTicket, ticket_id)
        assert ticket.complexity == "high"


def test_create_ticket_explicit_complexity_overrides_auto_assessment():
    from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
    from distr.gui.web.routes.kanban import create_routes

    factory = _make_factory()
    with factory() as session:
        board = KanbanBoard(name="Manual complexity board", in_use=True)
        session.add(board)
        session.flush()
        lane = KanbanLane(board_id=board.id, name="Backlog", position=0)
        session.add(lane)
        session.commit()
        lane_id = lane.id

    def get_session():
        return _session_ctx(factory)

    app = FastAPI()
    with patch("distr.gui.web.routes.kanban.get_session", get_session):
        app.include_router(create_routes(), prefix="/api")
        client = TestClient(app, headers={"Origin": "http://testserver", "sec-fetch-site": "same-origin",
                                          "sec-fetch-mode": "cors"})
        response = client.post(
            "/api/tickets/tickets",
            json={
                "lane_id": lane_id,
                "title": "Migrate workflow orchestration",
                "description": "Add database schema migration, regression tests, server deployment, and websocket integration.",
                "priority": "medium",
                "complexity": "low",
            },
        )

    assert response.status_code == 200, response.text
    ticket_id = response.json()["id"]
    with factory() as session:
        ticket = session.get(KanbanTicket, ticket_id)
        assert ticket.complexity == "low"
