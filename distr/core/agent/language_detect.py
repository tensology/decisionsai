"""Per-turn conversational language detection and Pipecat voice routing.

Supports all 8 DecisionsAI languages (en, es, fr, ar, de, pt, zh, ja) with zero
external dependencies:
- Instant script detection for Arabic, Japanese (Kana), and Simplified Chinese (Han).
- High-precision diacritic + stopword scoring for Latin languages (en, es, fr, de, pt).
- Thread-safe active turn language state shared across STT -> LLM -> TTS.
"""

from __future__ import annotations

import re
import threading
from typing import Dict, Optional, Tuple

from distr.core.i18n import (
    DEFAULT_LANGUAGE,
    SUPPORTED_LANGUAGES,
    get_assistant_language_override,
    get_ui_language,
    normalize_language,
)

_ARABIC_RE = re.compile(r"[\u0600-\u06FF]")
_KANA_RE = re.compile(r"[\u3040-\u30FF]")
_CJK_RE = re.compile(r"[\u4E00-\u9FFF]")
_WORD_RE = re.compile(r"[a-zA-ZÀ-ÿ]+")

_STOPWORDS: Dict[str, set[str]] = {
    "es": {
        "el", "la", "los", "las", "un", "una", "de", "del", "que", "en", "por", "para",
        "con", "como", "cómo", "pero", "hola", "gracias", "puedes", "quiero", "estoy",
        "está", "estás", "tengo", "hacer", "sobre", "también", "muy", "más", "aquí",
        "buenos", "días", "favor", "necesito", "ayuda", "cuál", "dónde", "qué",
    },
    "fr": {
        "le", "la", "les", "un", "une", "des", "du", "de", "que", "qui", "dans", "pour",
        "avec", "sur", "pas", "est", "sont", "bonjour", "merci", "salut", "comment",
        "peux", "veux", "suis", "faire", "très", "aussi", "mais", "où", "quand",
        "besoin", "aide", "pouvez", "vous", "nous", "cette", "cet", "voici", "ça",
    },
    "de": {
        "der", "die", "das", "ein", "eine", "und", "oder", "ist", "sind", "nicht", "mit",
        "für", "auf", "von", "zu", "ich", "du", "wir", "sie", "hallo", "danke", "bitte",
        "kannst", "möchte", "habe", "wie", "was", "warum", "wo", "auch", "aber", "sehr",
        "mehr", "jetzt", "heute", "hilfe", "machen", "über", "schon", "noch",
    },
    "pt": {
        "o", "a", "os", "as", "um", "uma", "de", "do", "da", "dos", "das", "que", "em",
        "no", "na", "por", "para", "com", "como", "olá", "oi", "obrigado", "obrigada",
        "você", "posso", "pode", "quero", "estou", "está", "fazer", "também", "muito",
        "mais", "aqui", "bom", "dia", "ajuda", "preciso", "onde", "qual", "não", "sim",
    },
    "en": {
        "the", "and", "that", "have", "for", "not", "with", "you", "this", "but", "from",
        "they", "say", "she", "will", "would", "there", "their", "what", "about", "which",
        "when", "make", "can", "like", "time", "just", "know", "take", "into", "your",
        "could", "hello", "thanks", "please", "help", "how", "where", "why", "need",
    },
}

_DIACRITIC_HINTS: Dict[str, str] = {
    "es": "¿¡ñ",
    "fr": "çœæêèéàùîô",
    "de": "äöüß",
    "pt": "ãõçêéáíóú",
}

# Kokoro-ONNX language identifiers & default voices per language.
KOKORO_LANG_CODES: Dict[str, str] = {
    "en": "en-us",
    "es": "es",
    "fr": "fr-fr",
    "pt": "pt-br",
    "ja": "ja",
    "zh": "cmn",
}

KOKORO_DEFAULT_VOICES: Dict[str, str] = {
    "en": "af_heart",
    "es": "ef_dora",
    "fr": "ff_siwis",
    "pt": "pf_dora",
    "ja": "jf_alpha",
    "zh": "zf_xiaobei",
}

_lock = threading.RLock()
_active_turn_language: Optional[str] = None


def detect_turn_language(
    text: str,
    *,
    stt_hint: Optional[str] = None,
    fallback: str = DEFAULT_LANGUAGE,
) -> Tuple[str, float]:
    """Detect the language of a user utterance from script, diacritics, and stopwords.

    Returns ``(language_code, confidence)`` where confidence is in ``[0.0, 1.0]``.
    """
    raw = (text or "").strip()
    if not raw:
        if stt_hint:
            norm_hint = normalize_language(stt_hint)
            return norm_hint, 0.7
        return normalize_language(fallback), 0.0

    # 1. Script-based detection (near-100% precision)
    ar_count = len(_ARABIC_RE.findall(raw))
    if ar_count >= 2:
        return "ar", 0.98

    kana_count = len(_KANA_RE.findall(raw))
    if kana_count >= 1:
        return "ja", 0.98

    cjk_count = len(_CJK_RE.findall(raw))
    if cjk_count >= 2:
        # Kanji-only Japanese has no Kana; use STT hint or active UI/fallback locale as tie-breaker.
        if (stt_hint and normalize_language(stt_hint) == "ja") or normalize_language(fallback) == "ja":
            return "ja", 0.90
        return "zh", 0.95

    # 2. Latin-script stopword + diacritic scoring
    words = [w.lower() for w in _WORD_RE.findall(raw)]
    if not words:
        if stt_hint:
            return normalize_language(stt_hint), 0.7
        return normalize_language(fallback), 0.0

    scores: Dict[str, float] = {lang: 0.0 for lang in _STOPWORDS}
    for w in words:
        for lang, sw in _STOPWORDS.items():
            if w in sw:
                scores[lang] += 1.0

    lower_raw = raw.lower()
    for lang, chars in _DIACRITIC_HINTS.items():
        hits = sum(1 for ch in lower_raw if ch in chars)
        if hits:
            scores[lang] += min(hits * 0.75, 2.5)

    # Slight boost for explicit STT hint when supported
    if stt_hint:
        norm_hint = normalize_language(stt_hint)
        if norm_hint in scores:
            scores[norm_hint] += 1.0

    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    best_lang, best_score = ranked[0]
    second_score = ranked[1][1] if len(ranked) > 1 else 0.0

    if best_score < 1.0:
        return normalize_language(fallback), 0.25

    margin = best_score - second_score
    if margin < 0.5 and len(words) <= 3:
        return normalize_language(fallback), 0.35

    confidence = min(0.95, 0.5 + (best_score / max(len(words), 1)) * 0.45)
    return best_lang, round(confidence, 2)


def set_active_turn_language(lang: Optional[str]) -> str:
    """Persist the detected language for the active conversational turn."""
    global _active_turn_language
    with _lock:
        _active_turn_language = normalize_language(lang) if lang else None
        return _active_turn_language or get_ui_language()


def get_active_turn_language() -> str:
    """Resolve the active language for the current LLM/TTS turn."""
    pinned = get_assistant_language_override()
    if pinned and pinned != "auto" and pinned in SUPPORTED_LANGUAGES:
        return pinned
    with _lock:
        if _active_turn_language and _active_turn_language in SUPPORTED_LANGUAGES:
            return _active_turn_language
    return get_ui_language()


def should_auto_detect_stt() -> bool:
    """Return True when STT should auto-detect spoken language instead of forcing one."""
    return get_assistant_language_override() in ("", "auto")


def update_turn_language_from_text(text: str, *, stt_hint: Optional[str] = None) -> str:
    """Detect language from an incoming user message/transcript and update active turn state."""
    pinned = get_assistant_language_override()
    if pinned and pinned != "auto" and pinned in SUPPORTED_LANGUAGES:
        return set_active_turn_language(pinned)

    current = get_active_turn_language()
    detected, confidence = detect_turn_language(text, stt_hint=stt_hint, fallback=current)
    if confidence >= 0.5:
        return set_active_turn_language(detected)
    return current


def kokoro_lang_code(lang: Optional[str] = None) -> str:
    """Return the Kokoro-ONNX lang_code for *lang* (defaults to 'en-us')."""
    code = normalize_language(lang) if lang else get_active_turn_language()
    return KOKORO_LANG_CODES.get(code, "en-us")


def kokoro_supports_language(lang: Optional[str] = None) -> bool:
    """Return True if Kokoro natively supports *lang*."""
    code = normalize_language(lang) if lang else get_active_turn_language()
    return code in KOKORO_LANG_CODES
