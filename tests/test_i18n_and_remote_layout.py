"""Unit and API tests for DecisionsAI i18n, CLDR pluralization, caching, RTL, voice, and 3-axis profile."""

from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from distr.core import i18n
from distr.core.agent.services.tts.sentence_split import extract_complete_sentences
from distr.gui import i18n_qt
from distr.gui.web.routes.settings._shared import GeneralSettings


def test_defaults_and_supported_languages():
    defaults = GeneralSettings()
    assert defaults.ui_language == "en"
    assert defaults.assistant_language == ""
    assert defaults.artifact_language == ""
    assert defaults.remote_controls_side == "right"
    assert i18n.DEFAULT_LANGUAGE == "en"
    assert i18n.DEFAULT_REMOTE_CONTROLS_SIDE == "right"
    assert set(i18n.SUPPORTED_LANGUAGE_CODES) == {"en", "es", "fr", "ar", "de", "pt", "zh", "ja"}


def test_language_normalization_and_rtl():
    assert i18n.normalize_language("es-MX,es;q=0.9,en;q=0.8") == "es"
    assert i18n.normalize_language("fr_CA") == "fr"
    assert i18n.normalize_language("ar-SA") == "ar"
    assert i18n.normalize_language("de-AT") == "de"
    assert i18n.normalize_language("pt-BR") == "pt"
    assert i18n.normalize_language("zh-CN") == "zh"
    assert i18n.normalize_language("ja-JP") == "ja"
    assert i18n.normalize_language("zz-unknown") == "en"

    for code in ("en", "es", "fr", "de", "pt", "zh", "ja"):
        assert i18n.get_ui_direction(code) == "ltr"
    assert i18n.get_ui_direction("ar") == "rtl"


def test_remote_controls_side_normalization():
    assert i18n.normalize_remote_controls_side("left") == "left"
    assert i18n.normalize_remote_controls_side("RIGHT") == "right"
    assert i18n.normalize_remote_controls_side("invalid") == "right"
    assert i18n.normalize_remote_controls_side(None) == "right"


def test_cldr_pluralization_all_four_languages():
    # English & Spanish
    assert i18n.translate_plural("count.agents", 1, lang="en") == "1 agent"
    assert i18n.translate_plural("count.agents", 3, lang="en") == "3 agents"
    assert i18n.translate_plural("count.agents", 1, lang="es") == "1 agente"
    assert i18n.translate_plural("count.agents", 4, lang="es") == "4 agentes"

    # French treats 0 and 1 as singular ("one")
    assert i18n.plural_category("fr", 0) == "one"
    assert i18n.plural_category("fr", 1) == "one"
    assert i18n.plural_category("fr", 2) == "other"
    assert i18n.translate_plural("count.agents", 0, lang="fr") == "0 agent"
    assert i18n.translate_plural("count.agents", 2, lang="fr") == "2 agents"

    # Arabic 6 CLDR plural forms
    assert i18n.plural_category("ar", 0) == "zero"
    assert i18n.plural_category("ar", 1) == "one"
    assert i18n.plural_category("ar", 2) == "two"
    assert i18n.plural_category("ar", 5) == "few"
    assert i18n.plural_category("ar", 15) == "many"
    assert i18n.plural_category("ar", 100) == "other"

    assert i18n.translate_plural("count.agents", 0, lang="ar") == "لا يوجد وكلاء"
    assert i18n.translate_plural("count.agents", 1, lang="ar") == "وكيل واحد"
    assert i18n.translate_plural("count.agents", 2, lang="ar") == "وكيلان"
    assert i18n.translate_plural("count.agents", 5, lang="ar") == "5 وكلاء"
    assert i18n.translate_plural("count.agents", 15, lang="ar") == "15 وكيلاً"
    assert i18n.translate_plural("count.agents", 100, lang="ar") == "100 وكيل"

    # German, Portuguese, Simplified Chinese, Japanese
    assert i18n.translate_plural("count.agents", 1, lang="de") == "1 Agent"
    assert i18n.translate_plural("count.agents", 3, lang="de") == "3 Agenten"
    assert i18n.translate_plural("count.actions", 1, lang="pt") == "1 ação"
    assert i18n.translate_plural("count.actions", 2, lang="pt") == "2 ações"
    assert i18n.plural_category("zh", 1) == "other"
    assert i18n.translate_plural("count.agents", 5, lang="zh") == "5 个智能体"
    assert i18n.plural_category("ja", 1) == "other"
    assert i18n.translate_plural("count.agents", 3, lang="ja") == "3 件のエージェント"


def test_request_contextvar_avoids_repeated_db_reads(monkeypatch):
    calls = 0

    def _counting_db():
        nonlocal calls
        calls += 1
        return {"ui_language": "es"}

    monkeypatch.setattr("distr.core.settings.load_settings_from_db", _counting_db)

    token = i18n.set_request_language("fr")
    try:
        assert i18n.get_ui_language() == "fr"
        assert i18n.translate("nav.settings") == "Paramètres"
        assert calls == 0
    finally:
        i18n.reset_request_language(token)


def test_llm_language_steering_glossary_and_bdi():
    assert i18n.llm_language_instruction("en") == ""
    auto_prompt = i18n.llm_language_instruction("auto")
    assert "Automatically match" in auto_prompt

    es_prompt = i18n.llm_language_instruction("es")
    assert "Spanish" in es_prompt and "Español" in es_prompt
    assert "Snippets=Fragmentos" in es_prompt

    ar_prompt = i18n.llm_language_instruction("ar")
    assert "Arabic" in ar_prompt and "العربية" in ar_prompt
    assert "Snippets=المقتطفات" in ar_prompt

    isolated = i18n.bdi_isolate("/api/preferences")
    assert isolated.startswith("\u2066") and isolated.endswith("\u2069")

    catalog = i18n.get_catalog("fr")
    assert catalog["language"] == "fr"
    assert catalog["dir"] == "ltr"
    assert catalog["messages"]["nav.settings"] == "Paramètres"


def test_multilingual_tts_sentence_splitting():
    # Arabic question mark U+061F
    sentences_ar, rem_ar = extract_complete_sentences("كيف حالك اليوم؟ أنا بخير.")
    assert sentences_ar == ["كيف حالك اليوم؟", "أنا بخير."]
    assert rem_ar == ""

    # French guillemets & abbreviations
    sentences_fr, rem_fr = extract_complete_sentences("Bonjour Mme. Dupont. « Tout va bien ! » Merci")
    assert sentences_fr == ["Bonjour Mme. Dupont.", "« Tout va bien ! »"]
    assert rem_fr == "Merci"

    # Spanish abbreviations
    sentences_es, rem_es = extract_complete_sentences("Hola Sra. García. Todo listo.")
    assert sentences_es == ["Hola Sra. García.", "Todo listo."]
    assert rem_es == ""

    # Chinese & Japanese CJK stops without trailing spaces
    sentences_zh, rem_zh = extract_complete_sentences("你好！今天怎么样？正在处理")
    assert sentences_zh == ["你好！", "今天怎么样？"]
    assert rem_zh == "正在处理"

    sentences_ja, rem_ja = extract_complete_sentences("こんにちは。準備できました！")
    assert sentences_ja == ["こんにちは。", "準備できました！"]
    assert rem_ja == ""


def test_qt_bridge_translation_and_listener():
    events = []
    i18n_qt.register_language_listener(lambda lang, direction: events.append((lang, direction)))
    assert i18n_qt.qt_t("nav.settings", lang="ar") == "الإعدادات"
    assert i18n_qt.qt_tp("count.items", 2, lang="ar") == "عنصران"
    i18n_qt.notify_qt_language_changed("ar")
    assert ("ar", "rtl") in events


def test_preferences_namespace_etag_and_3axis_routes(monkeypatch):
    from distr.gui.web.routes.settings import general as general_routes
    from distr.core.services import settings_service

    store = {
        "ui_language": "en",
        "assistant_language": "",
        "artifact_language": "",
        "remote_controls_side": "right",
    }
    broadcasts = []

    monkeypatch.setattr(settings_service, "load_settings_from_db", lambda: dict(store))
    monkeypatch.setattr(settings_service, "save_settings_to_db", lambda d: store.update(d))
    monkeypatch.setattr(
        settings_service,
        "_broadcast_ui_preferences",
        lambda *, ui_language, remote_controls_side, remote_dictation_mode="dictate", remote_preferences=None: broadcasts.append(
            (ui_language, remote_controls_side, remote_dictation_mode, remote_preferences)
        ),
    )
    monkeypatch.setattr("distr.core.settings.load_settings_from_db", lambda: dict(store))

    app = FastAPI()
    router = APIRouter()
    general_routes.register_routes(router, templates=None)
    app.include_router(router, prefix="/api")
    client = TestClient(app)

    # Full catalog endpoint (backward-compatible)
    r1 = client.get("/api/i18n?lang=ar")
    assert r1.status_code == 200
    body = r1.json()
    assert body["language"] == "ar"
    assert body["dir"] == "rtl"
    assert body["remote_controls_side"] == "right"
    assert "common" in body["namespaces"]

    # Content-hashed immutable namespace bundle + ETag 304
    ns_hash = body["namespaces"]["common"]
    r_ns = client.get(f"/api/i18n/ar/common?v={ns_hash}")
    assert r_ns.status_code == 200
    assert "immutable" in r_ns.headers["cache-control"]
    etag = r_ns.headers["etag"]
    r_304 = client.get(f"/api/i18n/ar/common?v={ns_hash}", headers={"If-None-Match": etag})
    assert r_304.status_code == 304

    # 3-axis language profile persistence via /api/preferences
    r2 = client.post(
        "/api/preferences",
        json={
            "ui_language": "es",
            "assistant_language": "auto",
            "artifact_language": "en",
            "remote_controls_side": "left",
        },
    )
    assert r2.status_code == 200
    saved = r2.json()
    assert saved["success"] is True
    assert saved["ui_language"] == "es"
    assert saved["ui_direction"] == "ltr"
    assert saved["assistant_language"] == "auto"
    assert saved["effective_assistant_language"] == "auto"
    assert saved["artifact_language"] == "en"
    assert saved["effective_artifact_language"] == "en"
    assert saved["remote_controls_side"] == "left"
    assert saved["remote_dictation_mode"] == "dictate"
    assert broadcasts[-1][:3] == ("es", "left", "dictate")

    # Remote dictation vs microphone mode and all remote preferences persist via /api/preferences and /api/general
    r_mic = client.post(
        "/api/preferences",
        json={
            "remote_dictation_mode": "mic",
            "remote_preferences": {
                "show_keyboard": True,
                "selected_screen": 2,
                "all_screens": False,
                "rtc_quality": "balanced",
                "rtc_fps": 24,
                "stream_mode": "webp",
                "stream_fps_index": 5,
                "agent_audio_enabled": False,
                "stream_audio": True,
                "clipboard_sync": False,
                "ptt_as_mic": True,
                "ptt_auto_switch_mic": False,
                "ptt_play_speakers": True,
            },
        },
    )
    assert r_mic.status_code == 200
    assert r_mic.json()["remote_dictation_mode"] == "mic"
    prefs = r_mic.json()["remote_preferences"]
    assert prefs["dictation_mode"] == "mic"
    assert prefs["show_keyboard"] is True
    assert prefs["selected_screen"] == 2
    assert prefs["all_screens"] is False
    assert prefs["rtc_quality"] == "balanced"
    assert prefs["rtc_fps"] == 24
    assert prefs["stream_mode"] == "webp"
    assert prefs["stream_fps_index"] == 5
    assert prefs["agent_audio_enabled"] is False
    assert prefs["stream_audio"] is True
    assert prefs["clipboard_sync"] is False
    assert prefs["ptt_as_mic"] is True
    assert prefs["ptt_auto_switch_mic"] is False
    assert prefs["ptt_play_speakers"] is True
    assert broadcasts[-1][:3] == ("es", "left", "mic")

    # Partial update preserves all other saved preferences
    r_partial = client.post("/api/preferences", json={"remote_preferences": {"all_screens": True}})
    assert r_partial.status_code == 200
    r_gen = client.get("/api/general")
    assert r_gen.status_code == 200
    gen_prefs = r_gen.json()["remote_preferences"]
    assert gen_prefs["all_screens"] is True
    assert gen_prefs["show_keyboard"] is True
    assert gen_prefs["selected_screen"] == 2
    assert gen_prefs["rtc_quality"] == "balanced"
    assert r_gen.json()["remote_dictation_mode"] == "mic"

    r_bad_mode = client.post("/api/preferences", json={"remote_dictation_mode": "invalid"})
    assert r_bad_mode.status_code == 422

    # Dynamic validation accepts Tier 1 languages and rejects unknown codes
    r_ja = client.post("/api/preferences", json={"ui_language": "ja"})
    assert r_ja.status_code == 200
    assert r_ja.json()["ui_language"] == "ja"
    r_bad = client.post("/api/preferences", json={"ui_language": "zz"})
    assert r_bad.status_code == 422
