import json
from types import SimpleNamespace

from distr.core.kanban.ticket_policy import (
    infer_ticket_complexity,
    normalize_source_provider,
    normalize_ticket_complexity,
    resolve_ticket_complexity,
    resolve_ticket_cli_route,
)


def test_board_backend_change_drops_the_previous_harness_model_and_provider():
    settings = {"project_cli_medium_backend": "kilocode", "project_cli_medium_model": "kilo-only"}
    board = SimpleNamespace(orchestrator_policy=json.dumps({
        "complexity_routing": {"medium": {"backend": "codex"}},
    }))

    route = resolve_ticket_cli_route(None, "medium", board, settings=settings)

    assert route["backend"] == "codex"
    assert route["model"] == "auto"
    assert "model_provider" not in route
    assert resolve_ticket_cli_route(None, "medium", settings=settings)["model_provider"] == "kilocode"


def test_ticket_complexity_defaults_to_medium_and_detects_high():
    assert normalize_ticket_complexity("") == "medium"
    assert infer_ticket_complexity("Rename button", "simple copy change") == "low"
    assert infer_ticket_complexity(
        "Migrate workflow orchestration",
        "Add database schema migration, regression tests, server deployment, and websocket integration.",
    ) == "high"


def test_auto_ticket_complexity_resolves_by_assessment_not_literal_auto():
    assert resolve_ticket_complexity(
        "Migrate workflow orchestration",
        "Add database schema migration, regression tests, server deployment, and websocket integration.",
        requested="auto",
    ) == "high"
    assert resolve_ticket_complexity(
        "Rename button",
        "simple copy change",
        requested="low",
    ) == "low"


def test_source_provider_normalization():
    assert normalize_source_provider("email") == "gmail"
    assert normalize_source_provider("wa") == "whatsapp"
    assert normalize_source_provider("jira-issue") == "jira"


def test_complexity_route_uses_global_settings_over_project_backend(monkeypatch):
    class Backend:
        def __init__(self, ready=True):
            self._ready = ready

        def setup_status(self):
            return type("Status", (), {"ready": self._ready})()

    monkeypatch.setattr("distr.core.project_cli_backends.get_backend", lambda backend_id: Backend(True))
    monkeypatch.setattr(
        "distr.core.settings.load_settings_from_db",
        lambda: {"project_cli_high_backend": "codex", "project_cli_high_model": "gpt-5.3-codex"},
    )
    project = type("Project", (), {"coding_backend": "claude_code", "coding_backend_model": "opus"})()

    route = resolve_ticket_cli_route(project, "high")

    assert route["complexity"] == "high"
    assert route["backend"] == "codex"
    assert route["model"] == "gpt-5.3-codex"
    assert route["codex_reasoning_effort"] == ""
    assert route["codex_service_tier"] == ""
    assert route["fallback_backend"]
    assert route["fallback_model"]


def test_complexity_route_maps_legacy_default_to_policy_backend(monkeypatch):
    class Backend:
        def setup_status(self):
            return type("Status", (), {"ready": True})()

    monkeypatch.setattr("distr.core.project_cli_backends.get_backend", lambda backend_id: Backend())
    monkeypatch.setattr("distr.core.settings.load_settings_from_db", lambda: {})
    project = type("Project", (), {"coding_backend": "pi", "coding_backend_model": ""})()

    assert resolve_ticket_cli_route(project, "low")["backend"] == "cursor"
    assert resolve_ticket_cli_route(project, "medium")["backend"] == "codex"


def test_complexity_route_executes_kilo_through_pi_with_provider_metadata(monkeypatch):
    class Backend:
        def setup_status(self):
            return type("Status", (), {"ready": True})()

    monkeypatch.setattr("distr.core.project_cli_backends.get_backend", lambda backend_id: Backend())
    monkeypatch.setattr(
        "distr.core.settings.load_settings_from_db",
        lambda: {
            "project_cli_medium_backend": "kilocode",
            "project_cli_medium_model": "kilo-auto/free",
        },
    )
    project = type("Project", (), {"coding_backend": "pi", "coding_backend_model": ""})()

    route = resolve_ticket_cli_route(project, "medium")
    assert route["complexity"] == "medium"
    assert route["backend"] == "pi"
    assert route["model"] == "kilo-auto/free"
    assert route["model_provider"] == "kilocode"
    assert route["fallback_backend"]
    assert route["fallback_model"]


def test_complexity_route_records_ide_fallback_without_replacing_the_primary(monkeypatch):
    class Backend:
        def __init__(self, backend_id):
            self.backend_id = backend_id

        def setup_status(self):
            ready = self.backend_id != "cursor_ide"
            return type("Status", (), {"ready": ready})()

    monkeypatch.setattr(
        "distr.core.project_cli_backends.get_backend",
        lambda backend_id: Backend(backend_id),
    )
    monkeypatch.setattr(
        "distr.core.settings.load_settings_from_db",
        lambda: {
            "project_cli_low_backend": "cursor_ide",
            "project_cli_low_model": "",
            "project_cli_low_fallback_backend": "cursor",
            "project_cli_low_fallback_model": "composer-2.5",
        },
    )
    project = type("Project", (), {"coding_backend": "pi", "coding_backend_model": ""})()

    route = resolve_ticket_cli_route(project, "low")

    assert route["backend"] == "cursor_ide"
    assert route["model"] == ""
    assert route["fallback_backend"] == "cursor"
    assert route["fallback_model"] == "composer-2.5"
