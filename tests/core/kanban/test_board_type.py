"""Tests for KanbanBoard.board_type model, normalization, and board routes."""

from __future__ import annotations

from contextlib import contextmanager
import json
import subprocess
from pathlib import Path

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from distr.core.db import Base
from distr.core.db.kanban import (
    VALID_BOARD_TYPES,
    VIDEO_PRODUCTION_LANES,
    KanbanLane,
    KanbanTicket,
    normalize_board_type,
)
from distr.gui.web.routes.kanban import board_routes


@pytest.fixture()
def kanban_client(monkeypatch):
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)

    @contextmanager
    def _session_ctx():
        session = SessionLocal()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    monkeypatch.setattr(board_routes, "get_session", _session_ctx)
    app = FastAPI()
    router = APIRouter(prefix="/api")
    board_routes.register_board_routes(router)
    app.include_router(router)
    return TestClient(app), SessionLocal


def test_normalize_board_type_maps_aliases_and_defaults():
    assert normalize_board_type(None) == "website"
    assert normalize_board_type("") == "website"
    assert normalize_board_type("website") == "website"
    assert normalize_board_type("application") == "application"
    assert normalize_board_type("client_app") == "application"
    assert normalize_board_type("video") == "video_production"
    assert normalize_board_type("video_production") == "video_production"
    assert normalize_board_type("unknown-value") == "website"
    assert set(VALID_BOARD_TYPES) == {"website", "application", "video_production"}


def test_create_and_update_board_type_syncs_empty_lanes(kanban_client):
    client, _ = kanban_client
    res = client.post("/api/tickets/boards", json={"name": "Intro Video", "board_type": "video_production"})
    assert res.status_code == 200
    created = res.json()
    assert created["board_type"] == "video_production"

    detail = client.get(f"/api/tickets/boards/{created['id']}").json()
    assert detail["board_type"] == "video_production"
    assert [lane["name"] for lane in detail["lanes"]] == list(VIDEO_PRODUCTION_LANES)

    listed = client.get("/api/tickets/boards").json()
    assert any(b["id"] == created["id"] and b["board_type"] == "video_production" for b in listed)

    # Switching an empty board back to website replaces lanes with default software lanes.
    updated = client.put(
        f"/api/tickets/boards/{created['id']}",
        json={"board_type": "website"},
    ).json()
    assert updated["board_type"] == "website"
    detail_after = client.get(f"/api/tickets/boards/{created['id']}").json()
    assert [lane["name"] for lane in detail_after["lanes"]] == ["Backlog", "In Progress", "QA", "Complete"]


def test_update_board_type_preserves_lanes_when_tickets_exist(kanban_client):
    client, SessionLocal = kanban_client
    created = client.post("/api/tickets/boards", json={"name": "Client Site", "board_type": "website"}).json()
    db = SessionLocal()
    try:
        lane = db.query(KanbanLane).filter(KanbanLane.board_id == created["id"]).first()
        db.add(KanbanTicket(lane_id=lane.id, title="Keep my lane"))
        db.commit()
    finally:
        db.close()

    updated = client.put(
        f"/api/tickets/boards/{created['id']}",
        json={"board_type": "video_production"},
    ).json()
    assert updated["board_type"] == "video_production"
    detail = client.get(f"/api/tickets/boards/{created['id']}").json()
    assert [lane["name"] for lane in detail["lanes"]] == ["Backlog", "In Progress", "QA", "Complete"]


def test_board_view_switch_hides_terminals_and_disabled_icons_on_video_boards():
    root = Path(__file__).resolve().parents[3]
    module_path = root / "distr/gui/web/static/development/planning/view-switch.js"
    script = f"""
import {{ boardViewOptions }} from {json.dumps(module_path.as_uri())};
const videoNoThread = boardViewOptions('kanban', null, {{ canOpenTerminals: true, isVideoBoard: true }});
const videoWithThread = boardViewOptions('kanban', 42, {{ canOpenTerminals: true, isVideoBoard: true }});
const webNoThread = boardViewOptions('kanban', null, {{ canOpenTerminals: true, isVideoBoard: false }});
console.log(JSON.stringify({{ videoNoThread, videoWithThread, webNoThread }}));
"""
    proc = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, check=True)
    data = json.loads(proc.stdout)
    assert [opt["view"] for opt in data["videoNoThread"]] == ["kanban", "plan"]
    assert all(not opt["disabled"] for opt in data["videoNoThread"])
    assert [opt["view"] for opt in data["videoWithThread"]] == ["kanban", "plan", "thread"]
    assert [opt["view"] for opt in data["webNoThread"]] == ["kanban", "plan", "thread", "terminals"]
