"""Claim-versus-effect properties for dead-tier model routing.

A 404 / model-not-found on a tier must fall back to the next working tier
(high -> medium -> low) and never select a blank route. Catalog probes mark
404 models unavailable until a later probe succeeds.
"""
from __future__ import annotations

from hypothesis import HealthCheck, given, settings as hyp_settings
from hypothesis import strategies as st

from distr.core.kanban.ticket_policy import resolve_ticket_cli_route
from distr.core.kanban.tier_fallback import (
    default_fallback_for_tier,
    ensure_tier_fallbacks,
    next_working_tier_route,
    resolve_working_tier_route,
    route_is_blank,
)
from distr.core.project_cli_backends.model_availability import (
    mark_model_available,
    mark_model_unavailable,
    model_is_unavailable,
    record_model_probe_result,
    reset_model_availability_for_tests,
)

_HYP = dict(
    max_examples=40,
    deadline=None,
    database=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)

_WORKING = {
    "project_cli_high_backend": "antigravity",
    "project_cli_high_model": "google/gemini-4-neon-medium",
    "project_cli_high_model_provider": "google",
    "project_cli_high_fallback_backend": "",
    "project_cli_high_fallback_model": "",
    "project_cli_medium_backend": "pi",
    "project_cli_medium_model": "deepseek/deepseek-v4-pro",
    "project_cli_medium_model_provider": "openrouter",
    "project_cli_medium_fallback_backend": "",
    "project_cli_medium_fallback_model": "",
    "project_cli_low_backend": "pi",
    "project_cli_low_model": "deepseek/deepseek-v4.1-flash",
    "project_cli_low_model_provider": "openrouter",
    "project_cli_low_fallback_backend": "",
    "project_cli_low_fallback_model": "",
}


def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_MODEL_AVAILABILITY_FILE", str(tmp_path / "model_availability.json"))
    reset_model_availability_for_tests()


@hyp_settings(**_HYP)
@given(level=st.sampled_from(["high", "medium", "low"]))
def test_blank_fallback_never_accepted_as_valid_config(tmp_path, monkeypatch, level):
    _isolate(tmp_path, monkeypatch)
    filled = ensure_tier_fallbacks(_WORKING)
    backend = str(filled.get(f"project_cli_{level}_fallback_backend") or "").strip()
    model = str(filled.get(f"project_cli_{level}_fallback_model") or "").strip()
    assert backend and model
    route = resolve_ticket_cli_route(None, level, settings=_WORKING)
    assert route.get("fallback_backend")
    assert route.get("fallback_model")
    assert not route_is_blank({"backend": route["fallback_backend"], "model": route["fallback_model"]})
    reset_model_availability_for_tests()


@hyp_settings(**_HYP)
@given(error=st.sampled_from([
    "HTTP 404 model not found",
    "Error code: 404 - model_not_found",
    "model not found",
    "status 404",
]))
def test_model_not_found_falls_back_to_working_tier_never_blank(tmp_path, monkeypatch, error):
    _isolate(tmp_path, monkeypatch)
    record_model_probe_result(
        backend="antigravity",
        provider="google",
        model="google/gemini-4-neon-medium",
        status_code=404,
        error=error,
    )
    assert model_is_unavailable("google/gemini-4-neon-medium", backend="antigravity", provider="google")
    working = resolve_working_tier_route("high", _WORKING)
    assert working["model"] != "google/gemini-4-neon-medium"
    assert working["backend"]
    assert working["model"]
    nxt = next_working_tier_route("high", _WORKING, skip_model="google/gemini-4-neon-medium")
    assert nxt is not None
    assert nxt["tier"] in {"medium", "low"}
    assert nxt["model"]
    route = resolve_ticket_cli_route(None, "high", settings=_WORKING)
    assert route["model"] != "google/gemini-4-neon-medium"
    assert route["model"]
    assert route.get("fallback_model")
    mark_model_available("antigravity", "google/gemini-4-neon-medium", provider="google")
    restored = resolve_working_tier_route("high", _WORKING)
    assert restored["model"] == "google/gemini-4-neon-medium"
    reset_model_availability_for_tests()


@hyp_settings(**_HYP)
@given(dead_medium=st.booleans())
def test_high_falls_through_medium_to_low_when_needed(tmp_path, monkeypatch, dead_medium):
    _isolate(tmp_path, monkeypatch)
    mark_model_unavailable("antigravity", "google/gemini-4-neon-medium", provider="google")
    if dead_medium:
        mark_model_unavailable("pi", "deepseek/deepseek-v4-pro", provider="openrouter")
    working = resolve_working_tier_route("high", _WORKING)
    assert working["model"]
    assert working["backend"]
    if dead_medium:
        assert working["model"] == "deepseek/deepseek-v4.1-flash"
        assert working["tier"] == "low"
    else:
        assert working["model"] == "deepseek/deepseek-v4-pro"
        assert working["tier"] == "medium"
    fallback = default_fallback_for_tier("high", _WORKING)
    assert fallback is not None
    assert fallback["model"]
    assert fallback["backend"]
    reset_model_availability_for_tests()
