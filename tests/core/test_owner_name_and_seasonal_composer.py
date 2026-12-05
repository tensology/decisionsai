"""Tests for Settings owner_display_name override, OS fallback, and seasonal composer theme setting."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from distr.core.agent import owner_identity
from distr.core.settings import load_settings_from_db, save_settings_to_db
from distr.gui.web.routes.settings import general as general_routes
from distr.gui.web.routes.settings._shared import GeneralSettings


def test_owner_name_defaults_to_system_and_respects_settings_override(monkeypatch):
    monkeypatch.delenv("DECISIONS_OWNER_NAME", raising=False)
    monkeypatch.setattr(owner_identity, "system_owner_name", lambda: "Juan")

    # Blank setting -> falls back to system OS name.
    settings = load_settings_from_db()
    settings["owner_display_name"] = ""
    save_settings_to_db(settings)
    assert owner_identity.owner_name() == "Juan"
    assert owner_identity.owner_label() == "Juan"

    # Settings override -> takes precedence over OS system name.
    settings["owner_display_name"] = "the owner"
    save_settings_to_db(settings)
    assert owner_identity.owner_name() == "the owner"
    assert owner_identity.owner_label() == "the owner"

    # Explicit env override still wins when set.
    monkeypatch.setenv("DECISIONS_OWNER_NAME", "Commander")
    assert owner_identity.owner_name() == "Commander"


def test_general_settings_route_roundtrips_owner_name_and_seasonal_theme(monkeypatch):
    monkeypatch.delenv("DECISIONS_OWNER_NAME", raising=False)
    monkeypatch.setattr(owner_identity, "system_owner_name", lambda: "SystemAlex")
    monkeypatch.setattr("distr.core.services.settings_service._safe_emit", lambda *a, **k: None)

    app = FastAPI()
    from fastapi import APIRouter

    router = APIRouter(prefix="/api")
    general_routes.register_routes(router, None)
    app.include_router(router)
    client = TestClient(app)

    # Save override + Easter preview
    payload = GeneralSettings(owner_display_name="the owner", seasonal_composer_theme="easter").model_dump()
    resp = client.post("/api/general", json=payload)
    assert resp.status_code == 200

    loaded = client.get("/api/general")
    assert loaded.status_code == 200
    data = loaded.json()
    assert data["owner_display_name"] == "the owner"
    assert data["resolved_system_name"] == "SystemAlex"
    assert data["seasonal_composer_theme"] == "easter"
    assert owner_identity.owner_name() == "the owner"

    # Clear override -> reverts to OS system name
    payload["owner_display_name"] = ""
    payload["seasonal_composer_theme"] = "auto"
    assert client.post("/api/general", json=payload).status_code == 200
    assert owner_identity.owner_name() == "SystemAlex"


def test_chat_manager_uses_owner_display_name_for_system_prompt(monkeypatch):
    from distr.core import chat_manager
    from distr.core.agent import owner_identity
    from distr.core.agent.services.llm import utils as llm_utils

    monkeypatch.setattr(owner_identity, "configured_owner_name", lambda: "Juan Override")
    monkeypatch.setattr(owner_identity, "system_owner_name", lambda: "SystemFall")
    monkeypatch.setattr(llm_utils, "load_system_prompt_template", lambda: "User={username} Agent={agent_name}")

    mgr = chat_manager.ChatManagerCore()
    prompt = mgr._load_agent_prompt()
    assert "User=Juan Override" in prompt


def test_general_settings_accepts_all_seasonal_themes():
    from distr.gui.web.routes.settings._shared import GeneralSettings

    for theme in ("auto", "christmas", "new_year", "valentine", "easter", "spring", "heritage", "halloween", "off"):
        model = GeneralSettings(seasonal_composer_theme=theme)
        assert model.seasonal_composer_theme == theme
