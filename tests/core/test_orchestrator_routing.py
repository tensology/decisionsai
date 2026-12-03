"""Unit tests for Hermes hybrid orchestrator routing."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from distr.core.project_cli_backends.base import BackendStatus


def _project():
    return SimpleNamespace(id=1, name="Demo", folder_location="/tmp/demo")


def _board(policy: dict | None = None):
    return SimpleNamespace(
        id=10,
        orchestrator_policy=json.dumps(policy or {}),
    )


def _ticket(*, complexity: str = "medium", title: str = "Fix API bug", description: str = ""):
    return SimpleNamespace(
        id=42,
        title=title,
        description=description,
        complexity=complexity,
        lane_id=5,
    )


def _backend_ready(backend_id: str):
    backend = MagicMock()
    backend.setup_status.return_value = BackendStatus(
        id=backend_id,
        name=backend_id,
        installed=True,
        ready=True,
        state="ready",
        message="ready",
    )
    return backend


def test_harness_category_treats_preserved_frontend_as_backend_constraint():
    from distr.core.orchestrator_routing import _infer_harness_category

    assert _infer_harness_category(
        "Verify the Django backend. Preserve the existing frontend and TrackPlayer."
    ) == "api"


def test_route_takes_task_intent_from_recorded_request_not_followup_notes(monkeypatch):
    from distr.core.orchestrator_routing import resolve_execution_route

    ticket = _ticket(
        title="Fix missing CAPTCHA",
        description="Created from a Development thread. Production release and deployment checks are pending.",
    )
    ticket.context_notes = json.dumps({
        "source_request": {
            "source_turn_id": 123,
            "source_request_quote": "Fix the CAPTCHA on the registration screen. Keep changes local and do not deploy.",
        },
    })
    monkeypatch.setattr("distr.core.project_cli_backends.get_backend", _backend_ready)
    monkeypatch.setattr(
        "distr.core.kanban.ticket_policy.resolve_ticket_cli_route",
        lambda *args, **kwargs: {"backend": "codex", "model": "auto", "complexity": "medium"},
    )

    route = resolve_execution_route(
        project=_project(), ticket=ticket, board=_board(), allow_orchestrator_override=False, emit_event=False,
    )

    assert route.task_intent == "ui_implementation"


@pytest.mark.parametrize("text,expected", [
    ("Implement the fix and do not commit, push, or deploy.", "implementation"),
    ("Implement the approved fix. Scope to the profile view and use targeted tests.", "implementation"),
    ("Deploy the release to development.", "deployment"),
])
def test_deployment_intent_respects_explicit_scope(text, expected):
    from distr.core.orchestrator_routing import _task_intent

    assert _task_intent(text, {}) == expected


@patch("distr.core.settings.load_settings_from_db", return_value={})
@patch(
    "distr.core.project_cli_backends.models_catalog.pi_cli_models",
    return_value=[{"id": "qwen/qwen3-coder:free", "provider": "openrouter"}],
)
def test_pi_route_resolves_missing_provider_from_model_catalog(_models, _settings):
    from distr.core.orchestrator_routing import _resolved_model_provider

    assert _resolved_model_provider(
        "pi",
        {"model": "qwen/qwen3-coder:free"},
    ) == "openrouter"


@patch("distr.core.orchestrator.emit_event")
@patch("distr.core.orchestrator_routing._call_orchestrator_llm", return_value=None)
@patch("distr.core.project_cli_backends.get_backend")
@patch("distr.core.kanban.ticket_policy.resolve_ticket_cli_route")
def test_resolve_execution_route_uses_board_complexity_override(
    mock_resolve,
    mock_get_backend,
    _mock_llm,
    _mock_emit,
):
    from distr.core.orchestrator_routing import resolve_execution_route

    mock_resolve.return_value = {
        "backend": "cursor",
        "model": "auto",
        "complexity": "high",
    }
    mock_get_backend.side_effect = lambda bid: _backend_ready(bid)
    board = _board(
        {
            "routing_mode": "policy",
            "complexity_routing": {
                "high": {"backend": "cursor", "model": "auto"},
            },
        }
    )

    decision = resolve_execution_route(
        project=_project(),
        ticket=_ticket(complexity="high"),
        board=board,
        emit_event=False,
    )

    assert decision.backend_id == "cursor"
    assert decision.model_provider == "cursor"
    assert decision.to_route_dict()["model_provider"] == "cursor"
    assert decision.source in {"board_override", "policy", "harness_preference"}


@patch("distr.core.orchestrator.emit_event")
@patch("distr.core.orchestrator_routing._call_orchestrator_llm", return_value=None)
@patch("distr.core.orchestrator.inspect_visual_baseline_readiness", return_value={"ready": True, "verdict": "pass"})
@patch("distr.core.project_cli_backends.get_backend")
@patch("distr.core.kanban.ticket_policy.resolve_ticket_cli_route")
def test_resolve_execution_route_applies_harness_preference(
    mock_resolve,
    mock_get_backend,
    _mock_readiness,
    _mock_llm,
    _mock_emit,
):
    from distr.core.orchestrator_routing import resolve_execution_route

    mock_resolve.return_value = {"backend": "codex", "model": "auto", "complexity": "medium"}
    mock_get_backend.side_effect = lambda bid: _backend_ready(bid)
    board = _board(
        {
            "harness_preferences": {
                "frontend": {"backend": "cursor", "model": "auto", "skills": ["frontend-design"]},
            },
        }
    )
    ticket = _ticket(title="Update React button styling", description="Tailwind CSS tweak")

    decision = resolve_execution_route(
        project=_project(),
        ticket=ticket,
        board=board,
        emit_event=False,
    )

    assert decision.backend_id == "cursor"
    assert "frontend-design" in decision.skills


@patch("distr.core.orchestrator.emit_event")
@patch("distr.core.orchestrator_routing._call_orchestrator_llm")
@patch("distr.core.project_cli_backends.get_backend")
@patch("distr.core.kanban.ticket_policy.resolve_ticket_cli_route")
def test_resolve_execution_route_requires_approval_for_llm_override(
    mock_resolve,
    mock_get_backend,
    mock_llm,
    _mock_emit,
):
    from distr.core.orchestrator_routing import resolve_execution_route

    mock_resolve.return_value = {"backend": "codex", "model": "auto", "complexity": "medium"}
    mock_get_backend.side_effect = lambda bid: _backend_ready(bid)
    mock_llm.return_value = {
        "backend": "pi",
        "model": "auto",
        "rationale": "Small scoped edit",
        "confidence": 0.8,
    }
    board = _board({"routing_mode": "hybrid", "require_approval_for_override": True})

    decision = resolve_execution_route(
        project=_project(),
        ticket=_ticket(complexity="low", title="Rename label copy"),
        board=board,
        emit_event=False,
    )

    assert decision.requires_approval is True
    assert decision.backend_id == "codex"
    assert decision.override_route is not None


@patch("distr.core.orchestrator.emit_event")
@patch("distr.core.orchestrator_routing._call_orchestrator_llm", return_value=None)
@patch("distr.core.project_cli_backends.get_backend")
@patch("distr.core.kanban.ticket_policy.resolve_ticket_cli_route")
def test_resolve_execution_route_falls_back_when_backend_unavailable(
    mock_resolve,
    mock_get_backend,
    _mock_llm,
    _mock_emit,
):
    from distr.core.orchestrator_routing import resolve_execution_route

    mock_resolve.side_effect = [
        {"backend": "codex", "model": "auto", "complexity": "medium"},
        {
            "backend": "pi",
            "model": "ornith:35b",
            "model_provider": "ollama",
            "complexity": "medium",
        },
    ]

    def _backend_status(bid):
        backend = MagicMock()
        ready = bid == "pi"
        backend.setup_status.return_value = BackendStatus(
            id=bid,
            name=bid,
            installed=True,
            ready=ready,
            state="ready" if ready else "missing",
            message="ready" if ready else "missing",
        )
        return backend

    mock_get_backend.side_effect = _backend_status

    decision = resolve_execution_route(
        project=_project(),
        ticket=_ticket(),
        board=None,
        emit_event=False,
    )

    assert decision.backend_id == "pi"
    assert decision.model == "ornith:35b"
    assert decision.model_provider == "ollama"
    assert decision.source == "fallback"


def _certification_for(blocked: set[tuple[str, str]], status: str):
    from distr.core.qualification import CertificationStatus

    def _get(provider, model, _kind):
        bad = (str(provider), str(model)) in blocked
        return SimpleNamespace(
            status=CertificationStatus(status if bad else "unknown"),
            provider=provider,
            model=model,
        )

    return _get


@patch("distr.core.project_cli_backends.model_policy._free_eligible_model")
@patch("distr.core.qualification.ProviderCertificationStore.blocking_unavailable", return_value=None)
@patch("distr.core.qualification.ProviderCertificationStore.get")
@patch("distr.core.orchestrator_routing._call_orchestrator_llm", return_value=None)
@patch("distr.core.project_cli_backends.get_backend")
@patch("distr.core.kanban.ticket_policy.resolve_ticket_cli_route")
@pytest.mark.parametrize("certification_status", ["limited", "unavailable"])
def test_certified_bad_pin_uses_the_configured_fallback_not_a_free_or_local_model(
    mock_resolve,
    mock_get_backend,
    _mock_llm,
    mock_certification,
    _mock_blocking,
    mock_free_route,
    certification_status,
):
    from distr.core.orchestrator_routing import resolve_execution_route

    mock_resolve.return_value = {
        "backend": "pi",
        "model": "synthetic/worker-pin",
        "model_provider": "openrouter",
        "fallback_backend": "pi",
        "fallback_model": "synthetic-worker:cloud",
        "fallback_model_provider": "ollama",
        "complexity": "medium",
    }
    mock_get_backend.side_effect = lambda bid: _backend_ready(bid)
    mock_certification.side_effect = _certification_for({("openrouter", "synthetic/worker-pin")}, certification_status)

    decision = resolve_execution_route(project=_project(), ticket=_ticket(), board=None, emit_event=False)

    assert decision.backend_id == "pi"
    assert decision.model == "synthetic-worker:cloud"
    assert decision.model_provider == "ollama"
    assert decision.source == "fallback"
    mock_free_route.assert_not_called()


@patch("distr.core.project_cli_backends.model_policy._free_eligible_model")
@patch("distr.core.qualification.ProviderCertificationStore.blocking_unavailable", return_value=None)
@patch("distr.core.qualification.ProviderCertificationStore.get")
@patch("distr.core.orchestrator_routing._call_orchestrator_llm", return_value=None)
@patch("distr.core.project_cli_backends.get_backend")
@patch("distr.core.kanban.ticket_policy.resolve_ticket_cli_route")
def test_certified_bad_pin_without_usable_fallback_keeps_the_configured_model(
    mock_resolve,
    mock_get_backend,
    _mock_llm,
    mock_certification,
    _mock_blocking,
    mock_free_route,
):
    from distr.core.orchestrator_routing import resolve_execution_route

    mock_resolve.return_value = {
        "backend": "codex",
        "model": "synthetic-codex-pin",
        "complexity": "medium",
    }
    mock_get_backend.side_effect = lambda bid: _backend_ready(bid)
    mock_certification.side_effect = _certification_for({("openai", "synthetic-codex-pin"), ("codex", "synthetic-codex-pin")}, "unavailable")

    decision = resolve_execution_route(project=_project(), ticket=_ticket(), board=None, emit_event=False)

    assert decision.backend_id == "codex"
    assert decision.model == "synthetic-codex-pin"
    assert "kept configured model" in decision.rationale
    mock_free_route.assert_not_called()


@pytest.mark.parametrize(("executor_ready", "fallback_status", "uses_fallback"), [
    (True, "certified", True),
    (True, "unavailable", False),
    (False, "certified", False),
])
def test_native_fallback_requires_usable_executor_and_provider(monkeypatch, executor_ready, fallback_status, uses_fallback):
    from distr.core.orchestrator_routing import configured_route_readiness, resolve_execution_route
    from distr.core.qualification import CertificationStatus, ProviderCertificationStore

    route = {
        "backend": "pi",
        "model": "synthetic/retired",
        "model_provider": "openrouter",
        "fallback_backend": "codex",
        "fallback_model": "synthetic-codex",
        "fallback_model_provider": "",
        "complexity": "medium",
    }
    ready_backends = {"pi", "codex"} if executor_ready else {"pi"}

    def backend(backend_id):
        return SimpleNamespace(setup_status=lambda: SimpleNamespace(ready=backend_id in ready_backends))

    def get_certification(_store, provider, model, _capability):
        statuses = {("openrouter", "synthetic/retired"): "unavailable", ("openai", "synthetic-codex"): fallback_status}
        return SimpleNamespace(provider=provider, model=model,
                               status=CertificationStatus(statuses.get((provider, model), "unknown")))

    monkeypatch.setattr("distr.core.project_cli_backends.get_backend", backend)
    monkeypatch.setattr("distr.core.kanban.ticket_policy.resolve_ticket_cli_route", lambda *_a, **_k: route)
    monkeypatch.setattr(ProviderCertificationStore, "blocking_unavailable", lambda *_: None)
    monkeypatch.setattr(ProviderCertificationStore, "get", get_certification)

    decision = resolve_execution_route(project=_project(), ticket=_ticket(), board=None, emit_event=False,
                                       allow_orchestrator_override=False)
    readiness, _detail = configured_route_readiness(route, ready_backends)

    assert (decision.backend_id, decision.model_provider, decision.model) == (
        ("codex", "openai", "synthetic-codex") if uses_fallback else ("pi", "openrouter", "synthetic/retired")
    )
    assert readiness == ("fallback_ready" if uses_fallback else "blocked")


def test_readiness_probe_exception_keeps_configured_model(monkeypatch):
    from distr.core.orchestrator_routing import resolve_execution_route

    route = {
        "backend": "pi",
        "model": "deepseek/deepseek-v4.1-flash",
        "model_provider": "openrouter",
        "complexity": "medium",
    }
    monkeypatch.setattr("distr.core.kanban.ticket_policy.resolve_ticket_cli_route", lambda *a, **k: route)
    monkeypatch.setattr(
        "distr.core.project_cli_backends.get_backend",
        MagicMock(side_effect=RuntimeError("backend probe timed out")),
    )
    monkeypatch.setattr("distr.core.qualification.ProviderCertificationStore.blocking_unavailable", lambda *a: None)
    monkeypatch.setattr(
        "distr.core.qualification.ProviderCertificationStore.get",
        MagicMock(side_effect=_certification_for(set(), "unavailable")),
    )

    decision = resolve_execution_route(
        project=_project(), ticket=_ticket(), board=None, emit_event=False,
        allow_orchestrator_override=False,
    )

    assert (decision.backend_id, decision.model_provider, decision.model) == (
        "pi", "openrouter", "deepseek/deepseek-v4.1-flash",
    )
    assert decision.source == "policy"
    assert "backend readiness check failed" in decision.rationale


@patch("distr.core.orchestrator.emit_event")
@patch("distr.core.orchestrator_routing._call_orchestrator_llm", return_value=None)
@patch("distr.core.project_cli_backends.get_backend")
@patch("distr.core.kanban.ticket_policy.resolve_ticket_cli_route")
def test_route_decided_event_includes_harness_intake_profile(
    mock_resolve,
    mock_get_backend,
    _mock_llm,
    mock_emit,
):
    from distr.core.orchestrator_routing import resolve_execution_route

    mock_resolve.return_value = {"backend": "codex", "model": "auto", "complexity": "medium"}
    mock_get_backend.side_effect = lambda bid: _backend_ready(bid)

    resolve_execution_route(
        project=_project(),
        ticket=_ticket(
            title="UI critical redesign",
            description="Need screenshots and flow polish.",
        ),
        board=_board(),
        emit_event=True,
    )

    payload = mock_emit.call_args.kwargs["payload"]
    profile = payload["intake_profile"]
    assert profile["ui_heavy"] is True
    assert profile["route_pressure"] == "codex"
    assert "ui_critical" in profile["risk_flags"]


@patch(
    "distr.core.orchestrator.inspect_visual_baseline_readiness",
    return_value={
        "ready": False,
        "verdict": "fail",
        "baseline_count": 1,
        "missing_screen_count": 1,
        "missing": [{"screen_name": "Dashboard", "screenshot_path": "/missing/dashboard.png"}],
    },
)
@patch("distr.core.orchestrator.emit_event")
@patch("distr.core.orchestrator_routing._call_orchestrator_llm", return_value=None)
@patch("distr.core.project_cli_backends.get_backend")
@patch("distr.core.kanban.ticket_policy.resolve_ticket_cli_route")
def test_ui_route_decision_records_visual_baseline_readiness_gap(
    mock_resolve,
    mock_get_backend,
    _mock_llm,
    mock_emit,
    mock_readiness,
):
    from distr.core.orchestrator_routing import resolve_execution_route

    mock_resolve.return_value = {"backend": "codex", "model": "auto", "complexity": "medium"}
    mock_get_backend.side_effect = lambda bid: _backend_ready(bid)

    decision = resolve_execution_route(
        project=_project(),
        ticket=_ticket(
            title="Polish React dashboard UI",
            description="Need screenshots, flow summary, and hierarchy review.",
        ),
        board=_board(),
        emit_event=True,
    )

    mock_readiness.assert_called_once_with(board_id=10, project_id=1, include_global=True)
    payload = mock_emit.call_args.kwargs["payload"]
    assert payload["visual_baseline_readiness"]["ready"] is False
    assert payload["visual_baseline_readiness"]["missing_screen_count"] == 1
    assert "visual baseline" in decision.rationale.lower()
    assert "visual baseline" in payload["decision"]["rationale"].lower()


@patch(
    "distr.core.orchestrator.inspect_visual_baseline_readiness",
    return_value={
        "ready": False,
        "verdict": "fail",
        "baseline_count": 0,
        "missing_screen_count": 0,
        "missing": [],
    },
)
@patch("distr.core.orchestrator.emit_event")
@patch("distr.core.orchestrator_routing._call_orchestrator_llm", return_value=None)
@patch("distr.core.project_cli_backends.get_backend")
@patch("distr.core.kanban.ticket_policy.resolve_ticket_cli_route")
def test_low_risk_ui_without_ready_baseline_promotes_to_codex(
    mock_resolve,
    mock_get_backend,
    _mock_llm,
    _mock_emit,
    _mock_readiness,
):
    from distr.core.orchestrator_routing import resolve_execution_route

    mock_resolve.return_value = {"backend": "cursor", "model": "auto", "complexity": "low"}
    mock_get_backend.side_effect = lambda bid: _backend_ready(bid)

    decision = resolve_execution_route(
        project=_project(),
        ticket=_ticket(
            complexity="low",
            title="Rename UI button text",
            description="Small CSS label tweak on the dashboard button.",
        ),
        board=_board(),
        emit_event=False,
    )

    assert decision.backend_id == "codex"
    assert decision.source == "harness_preference"
    assert "visual baseline not ready" in decision.rationale.lower()


@patch(
    "distr.core.orchestrator.inspect_visual_baseline_readiness",
    return_value={"ready": False, "verdict": "fail", "baseline_count": 0, "missing_screen_count": 0},
)
@patch("distr.core.orchestrator.record_routing_override")
@patch("distr.core.orchestrator.emit_event")
@patch("distr.core.orchestrator_routing._call_orchestrator_llm", return_value=None)
@patch("distr.core.project_cli_backends.get_backend")
@patch("distr.core.kanban.ticket_policy.resolve_ticket_cli_route")
def test_demote_override_can_keep_low_risk_ui_on_cursor_despite_missing_baseline(
    mock_resolve,
    mock_get_backend,
    _mock_llm,
    _mock_emit,
    mock_record_override,
    _mock_readiness,
):
    from distr.core.orchestrator_routing import resolve_execution_route

    mock_resolve.return_value = {"backend": "cursor", "model": "auto", "complexity": "low"}
    mock_get_backend.side_effect = lambda bid: _backend_ready(bid)

    decision = resolve_execution_route(
        project=_project(),
        ticket=_ticket(
            complexity="low",
            title="Demote to Cursor",
            description="Small CSS label tweak on the dashboard button.",
        ),
        board=_board(),
        emit_event=True,
    )

    assert decision.backend_id == "cursor"
    assert "visual baseline not ready" in decision.rationale.lower()
    mock_record_override.assert_called_once()


@patch("distr.core.orchestrator.record_routing_override")
@patch("distr.core.orchestrator.emit_event")
@patch("distr.core.orchestrator_routing._call_orchestrator_llm", return_value=None)
@patch("distr.core.project_cli_backends.get_backend")
@patch("distr.core.kanban.ticket_policy.resolve_ticket_cli_route")
def test_explicit_promote_override_forces_codex_and_records_learning(
    mock_resolve,
    mock_get_backend,
    _mock_llm,
    _mock_emit,
    mock_record_override,
):
    from distr.core.orchestrator_routing import resolve_execution_route

    mock_resolve.return_value = {"backend": "cursor", "model": "auto", "complexity": "low"}
    mock_get_backend.side_effect = lambda bid: _backend_ready(bid)

    decision = resolve_execution_route(
        project=_project(),
        ticket=_ticket(
            complexity="low",
            title="Promote to Codex",
            description="Polish the UI hierarchy and screenshot flow.",
        ),
        board=_board(),
        emit_event=True,
    )

    assert decision.backend_id == "codex"
    assert decision.source == "harness_preference"
    assert "promote to codex" in decision.rationale.lower()
    mock_record_override.assert_called_once()
    assert mock_record_override.call_args.kwargs["override"] == "promote_to_codex"
    assert mock_record_override.call_args.kwargs["original_backend"] == "cursor"
    assert mock_record_override.call_args.kwargs["final_backend"] == "codex"


@patch("distr.core.orchestrator.emit_event")
@patch("distr.core.orchestrator_routing._call_orchestrator_llm", return_value=None)
@patch("distr.core.orchestrator.build_visual_taste_context", return_value="[VISUAL TASTE MEMORY]\n- approved: Dense operational layouts.")
@patch("distr.core.orchestrator.build_learned_rules_context", return_value="[BOARD LEARNED RULES]\n- Validate browser flows.")
@patch("distr.core.project_cli_backends.get_backend")
@patch("distr.core.kanban.ticket_policy.resolve_ticket_cli_route")
def test_orchestrator_advisory_receives_visual_taste_context_for_ui_work(
    mock_resolve,
    mock_get_backend,
    _mock_learned,
    _mock_taste,
    mock_llm,
    _mock_emit,
):
    from distr.core.orchestrator_routing import resolve_execution_route

    mock_resolve.return_value = {"backend": "codex", "model": "auto", "complexity": "medium"}
    mock_get_backend.side_effect = lambda bid: _backend_ready(bid)

    resolve_execution_route(
        project=_project(),
        ticket=_ticket(
            title="UI critical redesign",
            description="Need screenshots, flow polish, and visual hierarchy.",
        ),
        board=_board(),
        emit_event=False,
    )

    learned_context = mock_llm.call_args.kwargs["learned_context"]
    assert "[BOARD LEARNED RULES]" in learned_context
    assert "[VISUAL TASTE MEMORY]" in learned_context
    assert "Dense operational layouts" in learned_context
