"""Video production Kanban stage store: runs against an in-memory SQLite session, never the real settings DB."""

from __future__ import annotations

import sys
import types

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool


def _fake_db(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    maker = sessionmaker(bind=engine)

    class _Ctx:
        def __enter__(self):
            self.s = maker()
            return self.s

        def __exit__(self, *exc):
            self.s.close()

    fake = types.ModuleType("distr.core.db")
    fake.get_session = lambda: _Ctx()
    monkeypatch.setitem(sys.modules, "distr.core.db", fake)


@pytest.fixture()
def stages(monkeypatch):
    _fake_db(monkeypatch)
    from distr.core.kanban import production_stages
    return production_stages


def test_empty_then_set_and_list(stages):
    assert stages.list_stages(9) == {}
    res = stages.set_stage(9, 41, "shot_01", "script")
    assert res["stage"] == "script" and res["generate_at"] == ""
    assert stages.list_stages(9)["41:shot_01"]["stage"] == "script"
    assert stages.list_stages(10) == {}


def test_generate_records_time_once_and_keeps_it(stages):
    first = stages.set_stage(9, 41, "shot_02", "generate")
    assert first["generate_at"]
    again = stages.set_stage(9, 41, "shot_02", "generate")
    assert again["generate_at"] == first["generate_at"]
    review = stages.set_stage(9, 41, "shot_02", "review")
    assert review["generate_at"] == first["generate_at"]
    back = stages.set_stage(9, 41, "shot_02", "generate")
    assert back["generate_at"] >= first["generate_at"]


@pytest.mark.parametrize("board,key,stage", [
    (0, "shot_01", "review"), (True, "shot_01", "review"), ("4", "shot_01", "review"),
    (4, "1bad", "review"), (4, "", "review"), (4, "shot_01", "done"), (4, "shot_01", None),
])
def test_rejects_bad_input(stages, board, key, stage):
    with pytest.raises(ValueError):
        stages.set_stage(9, board, key, stage)


def test_stage_order_matches_board():
    from distr.core.kanban.production_stages import STAGES
    assert STAGES == ("concept", "script", "storyboard", "generate", "review", "approved")


def test_routes_list_and_put(monkeypatch):
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient
    from distr.gui.web.routes.development.planning import register_routes

    _fake_db(monkeypatch)

    router = APIRouter()
    register_routes(router, None)
    app = FastAPI()
    app.include_router(router, prefix="/api")
    client = TestClient(app)
    base = "/api/workflows/studio/plan-workspaces/9/production-stages"
    assert client.get(base).json() == {"stages": {}}
    ok = client.put(base, json={"board_id": 41, "shot_key": "shot_01", "stage": "generate"})
    assert ok.status_code == 200 and ok.json()["generate_at"]
    assert client.get(base).json()["stages"]["41:shot_01"]["stage"] == "generate"
    bad = client.put(base, json={"board_id": 41, "shot_key": "shot_01", "stage": "shipped"})
    assert bad.status_code == 422 and "stage must be one of" in bad.json()["detail"]
