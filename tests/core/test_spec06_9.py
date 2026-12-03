"""Retirement handling uses fake workers and an in-memory candidate catalogue."""
import asyncio
from types import SimpleNamespace
import pytest
from distr.core.project_cli_backends import model_policy
from distr.core.project_cli_backends.base import BackendTaskResult


@pytest.fixture
def candidates(monkeypatch):
    monkeypatch.setattr(model_policy, "_RETIRED_MODELS", set())
    monkeypatch.setattr(model_policy, "_drop_retired_openrouter_free_models", lambda models: models)
    import distr.core.project_cli_backends.models_catalog as catalog
    monkeypatch.setattr(catalog, "recommend_cli_model", lambda models, **kw: models[0])
    return {"_pi_cli_models_cache": [
        {"id": name, "provider": "fake", "free": True} for name in ("model-a", "model-b")
    ]}


@pytest.mark.parametrize("error", [
    "HTTP 410 Gone",
    "status 410",
    "Error code: 410",
    '410 {"type":"about:blank","title":"Gone","status":410,"detail":"Model retired."}',
    "model not found",
    "model_not_found",
])
def test_retired_worker_falls_back_and_is_excluded(candidates, error):
    task = SimpleNamespace(model="model-a", adapter_options={"model_provider": "fake"})
    calls = []
    async def send():
        calls.append(task.model)
        return BackendTaskResult(task.model == "model-b", "pi", "fake", error=error if task.model == "model-a" else "")
    result = asyncio.run(model_policy.run_with_retired_model_fallback(task, send, settings=candidates))
    assert result.success and calls == ["model-a", "model-b"]
    assert model_policy._free_eligible_model(candidates)["model"] == "model-b"


def test_all_retired_fails_with_names(candidates):
    task = SimpleNamespace(model="model-a", adapter_options={"model_provider": "fake"})
    async def send():
        return BackendTaskResult(False, "pi", "fake", error="HTTP 410 Gone")
    result = asyncio.run(model_policy.run_with_retired_model_fallback(task, send, settings=candidates))
    assert not result.success
    assert "No working model" in result.error
    assert "model-a" in result.error and "model-b" in result.error


def test_ordinary_failure_is_not_retirement(candidates):
    task = SimpleNamespace(model="model-a", adapter_options={"model_provider": "fake"})
    async def send():
        return BackendTaskResult(False, "pi", "fake", error="Test assertion failed")
    result = asyncio.run(model_policy.run_with_retired_model_fallback(task, send, settings=candidates))
    assert not result.success and not model_policy._RETIRED_MODELS


def test_retired_exception_falls_back(candidates):
    task = SimpleNamespace(model="model-a", adapter_options={"model_provider": "fake"})
    class Gone(Exception):
        status_code = 410
    async def send():
        if task.model == "model-a":
            raise Gone("Provider rejected request")
        return BackendTaskResult(True, "pi", "fake")
    assert asyncio.run(model_policy.run_with_retired_model_fallback(task, send, settings=candidates)).success
    assert task.model == "model-b"


@pytest.mark.parametrize(("error", "output"), [
    ("Test failed at line 410", ""),
    ('410 {"failed_assertions":410}', ""),
    ("", "model not found"),
    ("worker failed", "HTTP 410 Gone"),
])
def test_worker_text_is_not_provider_retirement(candidates, error, output):
    task = SimpleNamespace(model="model-a", adapter_options={"model_provider": "fake"})
    async def send():
        return BackendTaskResult(False, "pi", "fake", error=error, output=output)
    result = asyncio.run(model_policy.run_with_retired_model_fallback(task, send, settings=candidates))
    assert not result.success
    assert task.model == "model-a"
    assert not model_policy._RETIRED_MODELS


@pytest.mark.parametrize("attribute", ["status_code", "status"])
def test_response_http_410_is_provider_retirement(candidates, attribute):
    task = SimpleNamespace(model="model-a", adapter_options={"model_provider": "fake"})
    class Gone(Exception):
        response = SimpleNamespace(**{attribute: 410})
    async def send():
        if task.model == "model-a":
            raise Gone("Provider rejected request")
        return BackendTaskResult(True, "pi", "fake")
    assert asyncio.run(model_policy.run_with_retired_model_fallback(task, send, settings=candidates)).success
    assert task.model == "model-b"


def test_all_retired_registry_records_failure(candidates, monkeypatch, tmp_path):
    from unittest.mock import Mock
    from distr.core.project_cli_backends import registry
    class Backend:
        name = "Fake worker"
        def setup_status(self):
            return SimpleNamespace(ready=True, message="ready", to_dict=lambda: {})
        async def send_task(self, task, **kw):
            return BackendTaskResult(False, "pi", "fake", error="HTTP 410 Gone")
    monkeypatch.setattr(registry, "get_backend", lambda _: Backend())
    monkeypatch.setattr(registry, "_git_status_short", lambda _: [])
    monkeypatch.setattr(registry, "_loop_handoff_extra", lambda *a: {})
    monkeypatch.setattr(registry, "_update_run_handoff_state", Mock())
    monkeypatch.setattr("distr.core.planning.prerequisites.require_plan_prerequisites", lambda *a, **kw: None)
    monkeypatch.setattr("distr.core.terminal.get_project_runtime_snapshot", lambda *a: {})
    monkeypatch.setattr("distr.core.settings.load_settings_from_db", lambda: candidates)
    monkeypatch.setattr("distr.core.project_cli_backends.live_sessions.any_live_session_running", lambda *a, **kw: False)
    monkeypatch.setattr("distr.core.orchestrator.build_backend_handoff_packet", lambda **kw: {})
    monkeypatch.setattr("distr.core.orchestrator.record_backend_handoff", lambda **kw: None)
    monkeypatch.setattr("distr.core.kanban.project_execution.create_execution_session", lambda **kw: 999)
    monkeypatch.setattr("distr.core.kanban.project_execution.append_execution_event", lambda *a, **kw: None)
    monkeypatch.setattr("distr.core.kanban.project_execution.execution_session_is_cancelled", lambda *a, **kw: False)
    complete = Mock()
    monkeypatch.setattr("distr.core.kanban.project_execution.complete_execution_session", complete)
    project = SimpleNamespace(id=999, name="Fake project", folder_location=str(tmp_path), coding_backend="pi")
    result = asyncio.run(registry.run_project_task(project, "Run fixture", origin="workflow", backend_id_override="pi",
        model_override="model-a", adapter_options={"model_provider": "fake", "provider_preflight_override": True}))
    assert not result.success
    assert complete.call_args.kwargs["success"] is False
    assert "model-a" in complete.call_args.kwargs["error"]
    assert "model-b" in complete.call_args.kwargs["error"]
