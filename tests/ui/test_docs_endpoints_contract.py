"""Contract tests for /docs/endpoints and clean /api/agents + /api/development aliases."""

from fastapi import FastAPI
from fastapi.testclient import TestClient

from distr.gui.web.routes.api_extensions import create_router as create_api_extensions_router
from distr.gui.web.routes.chat import create_routes as create_chat_routes
from distr.gui.web.routes.development import register_routes as register_development_routes
from distr.gui.web.routes.docs import create_routes as create_docs_routes
from fastapi import APIRouter
from pathlib import Path


def _docs_payload() -> dict:
    app = FastAPI()
    app.include_router(create_docs_routes(), prefix="/docs/api")
    client = TestClient(app)
    resp = client.get("/docs/api/endpoints")
    assert resp.status_code == 200
    return resp.json()


def test_docs_catalogue_uses_clean_agents_and_removes_workflows():
    payload = _docs_payload()
    sections = payload["sections"]
    section_names = [s["section"] for s in sections]

    assert "Workflows" not in section_names
    assert "Agents" in section_names
    assert "Development" in section_names
    assert "Programmatic API" in section_names

    all_endpoints = [ep for s in sections for ep in s["endpoints"]]
    for ep in all_endpoints:
        path = ep["path"]
        curl = ep.get("curl") or ""
        assert "/api/agent-conversations" not in path, f"Stale agent-conversations path: {path}"
        assert "/api/agent-conversations" not in curl, f"Stale agent-conversations curl: {curl}"
        assert "/api/workflows" not in path, f"Stale workflows path: {path}"
        assert "/api/workflows" not in curl, f"Stale workflows curl: {curl}"
        assert "{{" not in path, f"Double-braced path placeholder: {path}"

    agents_section = next(s for s in sections if s["section"] == "Agents")
    agents_paths = {(ep["method"], ep["path"]) for ep in agents_section["endpoints"]}
    for expected in (
        ("GET", "/api/agents"),
        ("GET", "/api/agents/current"),
        ("GET", "/api/agents/setup"),
        ("GET", "/api/agents/{chat_id}"),
        ("POST", "/api/agents"),
        ("PATCH", "/api/agents/{chat_id}"),
        ("DELETE", "/api/agents/{chat_id}"),
        ("POST", "/api/agents/{chat_id}/load"),
        ("POST", "/api/agents/{chat_id}/send"),
        ("GET", "/api/agents/{chat_id}/turns"),
        ("GET", "/api/agents/{chat_id}/messages"),
    ):
        assert expected in agents_paths, f"Missing expected Agents endpoint: {expected}"

    programmatic_section = next(s for s in sections if s["section"] == "Programmatic API")
    programmatic_paths = [ep["path"] for ep in programmatic_section["endpoints"]]
    assert all(not p.startswith("/api/agents") for p in programmatic_paths)
    assert all(not p.startswith("/api/development") for p in programmatic_paths)
    assert "/api/settings" in programmatic_paths
    assert "/api/settings/schema" in programmatic_paths
    assert "/api/settings/{section}" in programmatic_paths

    dev_section = next(s for s in sections if s["section"] == "Development")
    dev_paths = {(ep["method"], ep["path"]) for ep in dev_section["endpoints"]}
    assert ("POST", "/api/development/threads/{chat_id}/messages") in dev_paths
    assert ("GET", "/api/development/incoming/proposals") in dev_paths
    assert ("GET", "/api/development/automations") in dev_paths


def test_documented_agents_and_development_routes_are_mounted():
    app = FastAPI()
    app.include_router(create_api_extensions_router(), prefix="/api")
    app.include_router(create_chat_routes(Path("."), base_path="/agents"), prefix="/api")
    dev_router = APIRouter()
    register_development_routes(dev_router, templates=None)
    app.include_router(dev_router, prefix="/api")

    registered = {
        (method, route.path)
        for route in app.routes
        if hasattr(route, "methods") and hasattr(route, "path")
        for method in route.methods
    }

    required = [
        ("GET", "/api/agents"),
        ("GET", "/api/agents/current"),
        ("GET", "/api/agents/setup"),
        ("GET", "/api/agents/{chat_id}"),
        ("POST", "/api/agents"),
        ("PATCH", "/api/agents/{chat_id}"),
        ("DELETE", "/api/agents/{chat_id}"),
        ("POST", "/api/agents/{chat_id}/load"),
        ("POST", "/api/agents/{chat_id}/send"),
        ("GET", "/api/agents/{chat_id}/turns"),
        ("GET", "/api/agents/{chat_id}/turns/{turn_id}"),
        ("GET", "/api/agents/{chat_id}/messages"),
        ("GET", "/api/agents/{chat_id}/messages/{message_id}"),
        ("PATCH", "/api/agents/{chat_id}/messages/{message_id}"),
        ("DELETE", "/api/agents/{chat_id}/messages/{message_id}"),
        ("POST", "/api/agents/{chat_id}/messages/{message_id}/truncate-after"),
        ("POST", "/api/development/threads/{chat_id}/messages"),
        ("GET", "/api/development/incoming/proposals"),
        ("GET", "/api/development/automations"),
        ("POST", "/api/development/automations"),
        ("PATCH", "/api/development/automations/{workflow_id}"),
        ("DELETE", "/api/development/automations/{workflow_id}"),
        # Legacy aliases remain intact
        ("GET", "/api/agent-conversations"),
        ("GET", "/api/agent-conversations/current"),
        ("POST", "/api/workflows/studio/tasks/{chat_id}/messages"),
    ]
    for method, path in required:
        assert (method, path) in registered, f"Route not mounted: {method} {path}"
