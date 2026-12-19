"""Unit and API tests for DecisionsAI i18n, RTL direction, LLM language steering, and remote controls side."""

from fastapi import FastAPI
from fastapi.testclient import TestClient

from distr.core import i18n
from distr.gui.web.routes.settings._shared import GeneralSettings


def test_defaults_and_supported_languages():
    defaults = GeneralSettings()
    assert defaults.ui_language == "en"
    assert defaults.remote_controls_side == "right"
    assert i18n.DEFAULT_LANGUAGE == "en"
    assert i18n.DEFAULT_REMOTE_CONTROLS_SIDE == "right"
    assert set(i18n.SUPPORTED_LANGUAGE_CODES) == {"en", "es", "fr", "ar"}


def test_language_normalization_and_rtl():
    assert i18n.normalize_language("es-MX,es;q=0.9,en;q=0.8") == "es"
    assert i18n.normalize_language("fr_CA") == "fr"
    assert i18n.normalize_language("ar-SA") == "ar"
    assert i18n.normalize_language("zz-unknown") == "en"

    assert i18n.get_ui_direction("en") == "ltr"
    assert i18n.get_ui_direction("es") == "ltr"
    assert i18n.get_ui_direction("fr") == "ltr"
    assert i18n.get_ui_direction("ar") == "rtl"


def test_remote_controls_side_normalization():
    assert i18n.normalize_remote_controls_side("left") == "left"
    assert i18n.normalize_remote_controls_side("RIGHT") == "right"
    assert i18n.normalize_remote_controls_side("invalid") == "right"
    assert i18n.normalize_remote_controls_side(None) == "right"


def test_llm_language_steering_and_catalog():
    assert i18n.llm_language_instruction("en") == ""
    es_prompt = i18n.llm_language_instruction("es")
    assert "Spanish" in es_prompt and "Español" in es_prompt
    ar_prompt = i18n.llm_language_instruction("ar")
    assert "Arabic" in ar_prompt and "العربية" in ar_prompt

    catalog = i18n.get_catalog("fr")
    assert catalog["language"] == "fr"
    assert catalog["dir"] == "ltr"
    assert catalog["messages"]["nav.settings"] == "Paramètres"


def test_preferences_and_i18n_routes(monkeypatch):
    from distr.gui.web.routes.settings import general as general_routes
    from distr.core.services import settings_service

    store = {"ui_language": "en", "remote_controls_side": "right"}
    broadcasts = []

    monkeypatch.setattr(settings_service, "load_settings_from_db", lambda: dict(store))
    monkeypatch.setattr(settings_service, "save_settings_to_db", lambda d: store.update(d))
    monkeypatch.setattr(
        settings_service,
        "_broadcast_ui_preferences",
        lambda *, ui_language, remote_controls_side: broadcasts.append((ui_language, remote_controls_side)),
    )
    monkeypatch.setattr("distr.core.settings.load_settings_from_db", lambda: dict(store))

    app = FastAPI()
    from fastapi import APIRouter

    router = APIRouter()
    general_routes.register_routes(router, templates=None)
    app.include_router(router, prefix="/api")
    client = TestClient(app)

    r1 = client.get("/api/i18n?lang=ar")
    assert r1.status_code == 200
    body = r1.json()
    assert body["language"] == "ar"
    assert body["dir"] == "rtl"
    assert body["remote_controls_side"] == "right"

    r2 = client.post("/api/preferences", json={"ui_language": "es", "remote_controls_side": "left"})
    assert r2.status_code == 200
    saved = r2.json()
    assert saved["success"] is True
    assert saved["ui_language"] == "es"
    assert saved["ui_direction"] == "ltr"
    assert saved["remote_controls_side"] == "left"
    assert broadcasts == [("es", "left")]
