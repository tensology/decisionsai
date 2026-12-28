"""Regression tests for Proactive suggestion actions (Open in Development, Ask Agent)."""

from __future__ import annotations

from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from distr.core.initiative import suggestion_store
from distr.core.signals import signal_manager
from distr.gui.web.routes.development.incoming import register_routes


def _client() -> TestClient:
    app = FastAPI()
    router = APIRouter()
    register_routes(router, None)
    app.include_router(router, prefix="/api")
    return TestClient(app)


def test_send_to_agent_emits_web_send_to_agent_requested(monkeypatch):
    emitted = []
    dismissed = []
    monkeypatch.setattr(
        suggestion_store,
        "get_by_id",
        lambda sid: {"id": sid, "kind": "research-lead", "text": "Check MCP server support", "rubric": {}},
    )
    monkeypatch.setattr(suggestion_store, "dismiss", lambda sid: dismissed.append(sid) or True)
    monkeypatch.setattr(
        "distr.core.settings.load_settings_from_db",
        lambda: {
            "agent_current_chat_id": 2565,
            "conversational_llm_provider": "openrouter",
            "conversational_llm_model": "deepseek/deepseek-v4.1-flash-1214",
        },
    )

    class _FakeSignal:
        def emit(self, *args):
            emitted.append(args)

    monkeypatch.setattr(signal_manager, "web_send_to_agent_requested", _FakeSignal())

    resp = _client().post("/api/development/incoming/value-suggestions/77/send-to-agent", json={})
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["dispatched"] is True
    assert body["chat_id"] == 2565
    assert body["agent_url"] == "/agents/?id=2565"
    assert dismissed == [77]
    assert len(emitted) == 1
    chat_id, prompt, speak, provider, model, opts = emitted[0]
    assert chat_id == 2565
    assert "Check MCP server support" in prompt
    assert speak is False
    assert provider == "openrouter"
    assert model == "deepseek/deepseek-v4.1-flash-1214"
    assert opts == {"origin_surface": "web"}
