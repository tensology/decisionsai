"""Tests for Pipecat per-turn language detection and multilingual STT/LLM/TTS routing."""

from distr.core.agent import language_detect as ld


def test_detect_turn_language_all_eight_languages():
    assert ld.detect_turn_language("Hello, can you please help me with this project?")[0] == "en"
    assert ld.detect_turn_language("Hola, ¿cómo estás? Necesito ayuda con esto por favor.")[0] == "es"
    assert ld.detect_turn_language("Bonjour, pouvez-vous m'aider avec ce projet merci ?")[0] == "fr"
    assert ld.detect_turn_language("مرحبا كيف حالك اليوم أحتاج مساعدة")[0] == "ar"
    assert ld.detect_turn_language("Hallo, kannst du mir bitte bei diesem Projekt helfen?")[0] == "de"
    assert ld.detect_turn_language("Olá, você pode me ajudar com este projeto por favor?")[0] == "pt"
    assert ld.detect_turn_language("你好，请问你可以帮我处理这个项目吗？")[0] == "zh"
    assert ld.detect_turn_language("こんにちは、このプロジェクトを手伝ってください。")[0] == "ja"


def test_turn_language_switches_dynamically_in_auto_mode(monkeypatch):
    monkeypatch.setattr(ld, "get_assistant_language_override", lambda: "auto")
    monkeypatch.setattr(ld, "get_ui_language", lambda: "en")
    ld.set_active_turn_language(None)

    assert ld.should_auto_detect_stt() is True
    assert ld.update_turn_language_from_text("Bonjour, merci pour votre aide !") == "fr"
    assert ld.get_active_turn_language() == "fr"
    assert ld.kokoro_lang_code() == "fr-fr"

    # Switch mid-conversation to Arabic
    assert ld.update_turn_language_from_text("مرحبا كيف حالك اليوم") == "ar"
    assert ld.get_active_turn_language() == "ar"
    assert ld.kokoro_supports_language("ar") is False

    # Short ambiguous utterance stays sticky to current language
    assert ld.update_turn_language_from_text("OK") == "ar"

    # Switch to Japanese
    assert ld.update_turn_language_from_text("こんにちは、ありがとう") == "ja"
    assert ld.kokoro_lang_code("ja") == "ja"
    ld.set_active_turn_language(None)


def test_pinned_assistant_language_overrides_auto_detection(monkeypatch):
    monkeypatch.setattr(ld, "get_assistant_language_override", lambda: "de")
    monkeypatch.setattr(ld, "get_ui_language", lambda: "en")
    assert ld.should_auto_detect_stt() is False
    assert ld.update_turn_language_from_text("Bonjour merci") == "de"
    assert ld.get_active_turn_language() == "de"
    ld.set_active_turn_language(None)


def test_unset_assistant_language_detects_turns_independently_of_ui(monkeypatch):
    monkeypatch.setattr(ld, "get_assistant_language_override", lambda: "")
    monkeypatch.setattr(ld, "get_ui_language", lambda: "de")
    ld.set_active_turn_language(None)

    assert ld.should_auto_detect_stt() is True
    assert ld.get_active_turn_language() == "de"
    assert ld.update_turn_language_from_text("Bonjour, merci pour votre aide !") == "fr"

    monkeypatch.setattr(ld, "get_assistant_language_override", lambda: "en")
    assert ld.should_auto_detect_stt() is False
    assert ld.update_turn_language_from_text("Bonjour, merci pour votre aide !") == "en"
    ld.set_active_turn_language(None)
