"""Claim-versus-effect properties for Development transport selection.

Every CLI tier backend, including Antigravity, must run through cli_harness.
An Antigravity-only model id must never be sent to the Gemini/OpenAI-compatible
client. A Gemini API 404 must not blacklist the same id on the agy transport.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from hypothesis import HealthCheck, given, settings as hyp_settings
from hypothesis import strategies as st

from distr.core.project_cli_backends.agy_models import is_agy_cli_only_model
from distr.core.project_cli_backends.model_availability import (
    mark_model_unavailable,
    model_is_unavailable,
    record_model_probe_result,
    reset_model_availability_for_tests,
)
from distr.core.turn_runtime.contracts import ModelRoute, TurnRequest, TurnScope
from distr.core.turn_runtime.openai_compatible import OpenAICompatibleModelAdapter
from distr.core.turn_runtime.service import native_turn_available, select_turn_runtime_id
from distr.core.workflow.development_harness.local_workers import (
    CLI_BACKENDS,
    development_transport_for_backend,
)

_HYP = dict(
    max_examples=40,
    deadline=None,
    database=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)

_AGY_MODELS = (
    "gemini-4-neon-medium",
    "gemini-4-neon-high",
    "gemini-4-neon-xhigh",
    "gemini-4-neon-low",
    "gemini-4-carbon-medium",
    "gemini-helium-high",
    "gemini-4-hydrogen-low",
    "gemini-pro-orchestrator-neon",
    "claude-opus-5-5-high",
    "claude-sonnet-5-5-medium",
)

_BACKENDS = tuple(sorted(CLI_BACKENDS | {"antigravity"}))


def _request(tmp_path: Path, *, backend: str, provider: str, model: str) -> TurnRequest:
    folder = tmp_path / "project"
    folder.mkdir(parents=True, exist_ok=True)
    return TurnRequest(
        instruction="implement the change",
        project=SimpleNamespace(name="bench", folder_location=str(folder)),
        route=ModelRoute(provider=provider, model=model, backend_id=backend, adapter_options={}),
        scope=TurnScope(
            chat_id=7718,
            project_id=1,
            board_id=None,
            ticket_id=None,
            turn_id=1,
            project_folder=str(folder),
        ),
        autonomy_level="full",
        complexity="high",
        required_capabilities=("tools", "files"),
        metadata={"source": "development"},
    )


@hyp_settings(**_HYP)
@given(backend=st.sampled_from(_BACKENDS))
def test_development_transport_matches_tier_backend(backend):
    assert development_transport_for_backend(backend) == "cli_harness"


@hyp_settings(**_HYP)
@given(
    backend=st.sampled_from(_BACKENDS),
    model=st.sampled_from(_AGY_MODELS + ("deepseek/deepseek-v4.1-flash", "gpt-5.3-codex")),
)
def test_cli_tier_never_selects_native_transport(tmp_path, backend, model):
    provider = "google" if backend == "antigravity" else "openrouter"
    request = _request(tmp_path, backend=backend, provider=provider, model=model)
    chosen = development_transport_for_backend(backend)
    assert chosen == "cli_harness"
    assert select_turn_runtime_id(request, runtime_id=chosen) == "cli_harness"
    if backend == "antigravity":
        assert select_turn_runtime_id(request, runtime_id="native") == "cli_harness"
        assert native_turn_available(request) is False


@hyp_settings(**_HYP)
@given(model=st.sampled_from(_AGY_MODELS))
def test_agy_model_id_is_never_sent_to_gemini_client(model):
    assert is_agy_cli_only_model(model) is True
    with pytest.raises(ValueError, match="agy CLI"):
        OpenAICompatibleModelAdapter(
            provider="google",
            model=model,
            settings={"gemini_key": "test-key-not-a-secret"},
            client=object(),
        )


@hyp_settings(**_HYP)
@given(model=st.sampled_from(_AGY_MODELS))
def test_gemini_api_404_does_not_blacklist_agy_cli_model(tmp_path, monkeypatch, model):
    monkeypatch.setenv("DECISIONS_MODEL_AVAILABILITY_FILE", str(tmp_path / "avail.json"))
    reset_model_availability_for_tests()
    record_model_probe_result(
        backend="antigravity",
        provider="google",
        model=model,
        transport="native",
        status_code=404,
        error=(
            f"Error code: 404 - models/{model} is not found for API version v1main, "
            "or is not supported for generateContent"
        ),
    )
    assert model_is_unavailable(model, backend="antigravity", transport="native") is True
    assert model_is_unavailable(model, backend="antigravity", transport="cli_harness") is False
    mark_model_unavailable(
        "antigravity",
        model,
        transport="cli_harness",
        reason="agy CLI reported model not found",
    )
    assert model_is_unavailable(model, backend="antigravity", transport="cli_harness") is True
