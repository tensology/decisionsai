"""Phase 7 settings flags, telemetry API, and UI wiring."""

from __future__ import annotations

from pathlib import Path


def test_phase_flags_have_conservative_defaults_and_columns():
    import importlib.util

    from distr.core.db import Settings

    spec = importlib.util.spec_from_file_location("phase7_settings_fixture", Path("distr/core/settings.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    DEFAULT_SETTINGS = module.DEFAULT_SETTINGS

    expected = {
        "work_contract_v2_enabled": True,
        "turn_arbiter_enabled": True,
        "work_readiness_gate_enabled": True,
        "recon_scout_enabled": True,
        "adversarial_review_enabled": True,
        "speculative_candidates_enabled": False,
        "speculative_candidate_count": 2,
        "speculative_cost_cap_usd": 2.0,
    }
    for key, value in expected.items():
        assert key in DEFAULT_SETTINGS, key
        assert DEFAULT_SETTINGS[key] == value, key
        assert hasattr(Settings, key), key


def test_candidate_config_reads_settings_and_env(monkeypatch):
    from distr.core.workflow.chunk_candidates import candidate_config

    cfg = candidate_config({
        "speculative_candidates_enabled": True,
        "speculative_candidate_count": 9,
        "speculative_cost_cap_usd": 0.75,
    })
    assert cfg == {"enabled": True, "count": 3, "max_cost_usd": 0.75}

    monkeypatch.setenv("DECISIONS_SPECULATIVE_CANDIDATES", "0")
    monkeypatch.setenv("DECISIONS_SPECULATIVE_CANDIDATE_COUNT", "1")
    monkeypatch.setenv("DECISIONS_SPECULATIVE_COST_CAP_USD", "0.25")
    cfg = candidate_config({"speculative_candidates_enabled": True})
    assert cfg == {"enabled": False, "count": 1, "max_cost_usd": 0.25}


def test_telemetry_route_is_registered():
    from fastapi import FastAPI

    from distr.gui.web.routes.development.threads import register_routes

    app = FastAPI()
    router = __import__("fastapi").APIRouter()
    register_routes(router, None)
    app.include_router(router)
    paths = {getattr(route, "path", "") for route in app.routes}
    assert "/workflows/studio/telemetry" in paths


def test_threads_ui_shows_contract_recon_review_candidates_and_telemetry():
    source = Path("distr/gui/web/static/development/threads/sticky-info.js").read_text(encoding="utf-8")
    for marker in (
        "Altitude:", "Depth:", "Readiness:",
        "Recon:", "Candidates:", "Review:",
        "/workflows/studio/telemetry", "First-pass rate",
    ):
        assert marker in source, marker


def test_dev_tools_settings_exposes_phase_flags_and_ui_controls():
    from distr.gui.web.routes.dev_tools_settings import _view

    view = _view({})
    for key in (
        "work_contract_v2_enabled", "turn_arbiter_enabled", "work_readiness_gate_enabled",
        "recon_scout_enabled", "adversarial_review_enabled", "speculative_candidates_enabled",
        "speculative_candidate_count", "speculative_cost_cap_usd",
    ):
        assert key in view, key
    assert view["speculative_candidates_enabled"] is False
    js = Path("distr/gui/web/static/settings/js/dev_tools_settings.js").read_text(encoding="utf-8")
    for marker in ("devtools-contract-v2", "devtools-turn-arbiter", "devtools-candidates", "Candidate count"):
        assert marker in js, marker
