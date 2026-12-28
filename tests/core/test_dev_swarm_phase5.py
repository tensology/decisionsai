"""Phase 5 tests: Laya self-calibrating tier engine and Development swarm status API."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from distr.core.laya_calibration import calibrated_thresholds_for_project, classify_with_calibration
from distr.core.trust.earned_autonomy import EarnedAutonomyStore
from distr.core.workflow.swarm_runtime import SwarmBlackboard, get_global_file_leases


def test_laya_calibration_relaxes_on_clean_history_and_tightens_on_regressions(tmp_path: Path):
    db = tmp_path / "autonomy.db"

    # Baseline with no history
    base = calibrated_thresholds_for_project("AlphaRepo", "coding", autonomy_db_path=str(db))
    assert base["calibration_state"] == "baseline"

    # Record 10 clean passes -> relaxed calibration
    with EarnedAutonomyStore(db_path=db) as store:
        for _ in range(10):
            store.record_outcome("AlphaRepo", "coding", passed=True)

    relaxed = classify_with_calibration(
        {"difficulty": 1.15, "needs_tools": True, "is_sensitive": False},
        project_key="AlphaRepo",
        task_class="coding",
        file_count_hint=1,
        autonomy_db_path=str(db),
    )
    assert relaxed["calibration_state"] == "relaxed"
    assert relaxed["tier"] == "T1"

    # Record a rollback on BetaRepo -> tightened calibration escalates 1.5 -> T3
    with EarnedAutonomyStore(db_path=db) as store:
        store.record_outcome("BetaRepo", "coding", passed=False, rolled_back=True)

    tightened = classify_with_calibration(
        {"difficulty": 1.5, "needs_tools": True, "is_sensitive": False},
        project_key="BetaRepo",
        task_class="coding",
        file_count_hint=2,
        autonomy_db_path=str(db),
    )
    assert tightened["calibration_state"] == "tightened"
    assert tightened["tier"] == "T3"
    assert tightened["require_blind_verifier"] is True


def test_development_swarm_status_api_returns_leases_blackboard_and_calibration(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("DECISIONS_SWARM_DB", str(tmp_path / "swarm.db"))
    monkeypatch.setenv("DECISIONS_TRUST_SCORE_DB", str(tmp_path / "autonomy.db"))

    with SwarmBlackboard() as board:
        board.post(777, "coordinator", "contract", "Split backend & UI")
    leases = get_global_file_leases()
    leases.acquire(777, "worker-1", ["distr/api.py"])

    monkeypatch.setattr("distr.core.workflow.subagent_runtime.list_subagents", lambda cid: [{"id": "sub-1", "role": "Builder", "status": "running"}])

    from distr.gui.web.routes.development.threads import register_routes
    from fastapi import APIRouter

    app = FastAPI()
    router = APIRouter(prefix="/api")
    register_routes(router, templates=None)
    app.include_router(router)
    client = TestClient(app)

    try:
        resp = client.get("/api/development/chats/777/swarm")
        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert body["chat_id"] == 777
        assert len(body["subagents"]) == 1
        assert body["active_leases"] == {"distr/api.py": "worker-1"}
        assert len(body["blackboard"]) == 1
        assert body["blackboard"][0]["kind"] == "contract"
        assert "calibration" in body
    finally:
        leases.release(777, "worker-1")
