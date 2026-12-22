"""Decisions Live "Enable TTS response" setting: default off, persisted, preserved, and honoured by the menu toggle."""

from __future__ import annotations

from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from distr.gui.web.routes.settings.llms import register_routes


def _client():
    app = FastAPI()
    router = APIRouter(prefix="/api")
    register_routes(router, templates=None)
    app.include_router(router)
    return TestClient(app)


def _llms_payload(**extra):
    base = {
        "stt_model": "whisper",
        "conversational_provider": "ollama",
        "conversational_model": "",
        "coding_provider": "ollama",
        "coding_model": "",
        "vision_provider": "ollama",
        "vision_model": "",
        "image_provider": "ollama",
        "image_model": "",
    }
    base.update(extra)
    return base


def test_live_tts_enabled_defaults_off():
    from distr.core.db import Settings, init_db
    from distr.core.settings import load_settings_from_db

    init_db()
    assert Settings.__table__.columns["live_tts_enabled"].default.arg is False
    assert bool(load_settings_from_db().get("live_tts_enabled", False)) is False
    res = _client().get("/api/llms")
    assert res.status_code == 200
    assert res.json()["live_tts_enabled"] is False


def test_live_tts_enabled_persists_on_and_off():
    from distr.core.settings import load_settings_from_db

    client = _client()
    for value in (True, False, True):
        res = client.post("/api/llms", json=_llms_payload(live_tts_enabled=value))
        assert res.status_code == 200, res.text
        assert bool(load_settings_from_db().get("live_tts_enabled")) is value
        assert client.get("/api/llms").json()["live_tts_enabled"] is value
    client.post("/api/llms", json=_llms_payload(live_tts_enabled=False))


def test_llms_save_without_field_and_other_tab_save_do_not_clobber():
    from distr.core.settings import load_settings_from_db, save_settings_to_db

    client = _client()
    assert client.post("/api/llms", json=_llms_payload(live_tts_enabled=True)).status_code == 200
    # LLMs save that does not send the field keeps the saved value.
    assert client.post("/api/llms", json=_llms_payload()).status_code == 200
    assert bool(load_settings_from_db().get("live_tts_enabled")) is True
    # Another tab saving its own fields keeps it too.
    save_settings_to_db({"speech_volume": 55})
    assert bool(load_settings_from_db().get("live_tts_enabled")) is True
    # Saving Live provider/model keeps it.
    assert client.post("/api/llms", json=_llms_payload(live_provider="", live_model="")).status_code == 200
    assert bool(load_settings_from_db().get("live_tts_enabled")) is True
    client.post("/api/llms", json=_llms_payload(live_tts_enabled=False))


def test_live_card_has_enable_tts_switch_in_settings_toggle_style():
    from pathlib import Path

    html = Path("distr/gui/web/templates/settings/sections/basejump.html").read_text()
    assert 'id="live_tts_enabled"' in html
    assert "Enable TTS response" in html
    assert 'class="llms-inline-checkbox settings-toggle"' in html
    assert 'class="settings-toggle__input"' in html
    assert 'class="settings-toggle__switch"' in html
    tag = html[html.index('<input type="checkbox" id="live_tts_enabled"'):]
    assert "checked" not in tag[: tag.index(">")]
