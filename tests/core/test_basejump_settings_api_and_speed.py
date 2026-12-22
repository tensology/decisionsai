"""Tests for Base Jump Live Settings unified API, caching, profiles, remediation, and benchmark."""

from __future__ import annotations

from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from distr.gui.web.routes.settings.llms import register_routes


def _make_app() -> FastAPI:
    app = FastAPI()
    router = APIRouter()
    register_routes(router, None)
    app.include_router(router)
    return app


def test_basejump_status_returns_unified_catalog_profiles_and_caches_doctor(monkeypatch):
    stored = {
        "gemini_enabled": True,
        "gemini_key": "test-key",
        "live_provider": "gemini",
        "live_model": "gemini-2.5-flash-native-audio-preview-12-2025",
        "live_tts_enabled": True,
        "live_profile": "reflex",
        "live_confirm_policy": "destructive",
        "live_budget_cap_usd": 2.5,
    }
    monkeypatch.setattr("distr.core.settings.load_settings_from_db", lambda: dict(stored))
    monkeypatch.setattr(
        "distr.core.cost_ledger.service.list_entries",
        lambda limit=20, source=None: {"items": [{"total_cost_usd": 0.125}, {"total_cost_usd": 0.075}]},
    )

    doctor_calls = {"n": 0}

    def _fake_doctor():
        doctor_calls["n"] += 1
        return {
            "status": "ok",
            "platform": "darwin",
            "checks": [{"name": "accessibility_permission", "ok": True, "optional": False, "detail": "granted", "fix": None}],
            "next_steps": [],
        }

    monkeypatch.setattr("distr.core.agent.services.live.doctor.run_basejump_doctor", _fake_doctor)

    client = TestClient(_make_app())
    r1 = client.get("/basejump-status")
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["configured"] is True
    assert d1["live_profile"] == "reflex"
    assert d1["live_budget_cap_usd"] == 2.5
    assert d1["live_confirm_policy"] == "destructive"
    assert isinstance(d1["live_providers"], list) and len(d1["live_providers"]) >= 1
    assert isinstance(d1["live_models"], list) and len(d1["live_models"]) >= 1
    assert d1["pricing"]["recent_runs_count"] == 2
    assert d1["pricing"]["recent_spend_usd"] == 0.2
    assert doctor_calls["n"] == 1

    # Second call within TTL uses cached doctor
    r2 = client.get("/basejump-status")
    assert r2.status_code == 200
    assert doctor_calls["n"] == 1

    # force_doctor=1 bypasses TTL cache
    r3 = client.get("/basejump-status?force_doctor=1")
    assert r3.status_code == 200
    assert doctor_calls["n"] == 2


def test_basejump_settings_save_persists_profile_cap_and_returns_pricing(monkeypatch):
    db_state = {"gemini_key": "test-key"}
    monkeypatch.setattr("distr.core.settings.load_settings_from_db", lambda: dict(db_state))

    def _save(new_s):
        db_state.clear()
        db_state.update(new_s)

    monkeypatch.setattr("distr.core.settings.save_settings_to_db", _save)
    monkeypatch.setattr(
        "distr.core.cost_ledger.service.list_entries",
        lambda limit=20, source=None: {"items": []},
    )

    client = TestClient(_make_app())
    resp = client.post(
        "/basejump-settings",
        json={
            "live_provider": "gemini",
            "live_model": "gemini-2.5-flash-native-audio-preview-12-2025",
            "live_tts_enabled": True,
            "live_tts_route_agent": True,
            "live_profile": "saver",
            "live_confirm_policy": "dry_run",
            "live_budget_cap_usd": 0.75,
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["success"] is True
    assert data["live_profile"] == "saver"
    assert data["live_confirm_policy"] == "dry_run"
    assert data["live_budget_cap_usd"] == 0.75
    assert data["live_tts_route_agent"] is True
    assert "agent_tts_provider" in data
    assert "pricing" in data and data["pricing"]["provider"] == "gemini"
    assert db_state["live_profile"] == "saver"
    assert db_state["live_budget_cap_usd"] == 0.75
    assert db_state["live_tts_route_agent"] is True


def test_basejump_remediate_rejects_unknown_action():
    client = TestClient(_make_app())
    resp = client.post("/basejump-remediate", json={"action": "rm_rf"})
    assert resp.status_code == 400
    assert resp.json()["ok"] is False


def test_basejump_benchmark_returns_timing_shape(monkeypatch):
    monkeypatch.setattr(
        "distr.core.agent.services.live.actuator.default_macos_foreground_inspector",
        lambda: {"frontmost_owner": "Finder"},
    )
    client = TestClient(_make_app())
    resp = client.post("/basejump-benchmark")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert isinstance(data["total_local_ms"], (int, float))
    assert data["total_local_ms"] >= 0
