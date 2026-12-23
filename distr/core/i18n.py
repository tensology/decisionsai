"""Internationalization (i18n) and remote-layout engine for DecisionsAI.

Supports four primary languages:
- ``en``: English (LTR, default)
- ``es``: Spanish / Español (LTR)
- ``fr``: French / Français (LTR)
- ``ar``: Arabic / العربية (RTL, 6-form CLDR pluralization)

Locale catalogs live under ``distr/core/locales/{lang}/{namespace}.json``
with canonical product terminology locked in ``distr/core/locales/glossary.json``.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

logger = logging.getLogger(__name__)

DEFAULT_LANGUAGE = "en"
DEFAULT_REMOTE_CONTROLS_SIDE = "right"
VALID_REMOTE_CONTROLS_SIDES = ("left", "right")
NAMESPACES: Tuple[str, ...] = ("common", "settings", "workspace", "ui_phrases", "app_strings")
LOCALES_DIR = Path(__file__).resolve().parent / "locales"

def _load_supported_languages() -> Dict[str, Dict[str, str]]:
    """Load ordered language metadata from distr/core/locales/languages.json."""
    path = LOCALES_DIR / "languages.json"
    if path.exists():
        try:
            entries = json.loads(path.read_text(encoding="utf-8"))
            loaded: Dict[str, Dict[str, str]] = {}
            for item in entries:
                if isinstance(item, dict) and item.get("code"):
                    code = str(item["code"]).strip().lower()
                    loaded[code] = {
                        "code": code,
                        "name": str(item.get("name") or code),
                        "native_name": str(item.get("native_name") or item.get("name") or code),
                        "flag": str(item.get("flag") or ""),
                        "dir": "rtl" if str(item.get("dir", "")).lower() == "rtl" else "ltr",
                        "bcp47": str(item.get("bcp47") or code),
                        "plural_rule": str(item.get("plural_rule") or "latin"),
                    }
            if DEFAULT_LANGUAGE in loaded:
                return loaded
        except Exception as exc:
            logger.warning("Failed to load %s: %s", path, exc)
    return {
        "en": {
            "code": "en",
            "name": "English",
            "native_name": "English",
            "flag": "🇬🇧",
            "dir": "ltr",
            "bcp47": "en-US",
            "plural_rule": "latin",
        }
    }


SUPPORTED_LANGUAGES: Dict[str, Dict[str, str]] = _load_supported_languages()

SUPPORTED_LANGUAGE_CODES: Tuple[str, ...] = tuple(SUPPORTED_LANGUAGES.keys())

# Request-scoped language cache to prevent repeated DB reads per request.
_request_ui_language: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "decisionsai_request_ui_language",
    default=None,
)

# Compiled in-memory caches populated once from distr/core/locales/.
_COMPILED_NAMESPACES: Dict[str, Dict[str, Dict[str, Any]]] = {}
_NAMESPACE_HASHES: Dict[str, Dict[str, str]] = {}
_GLOSSARY: Dict[str, Any] = {}
CATALOG: Dict[str, Dict[str, Any]] = {}


def _hash_payload(data: Any) -> str:
    encoded = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:12]


def reload_locales() -> None:
    """Load and compile all locale JSON namespaces and glossary into memory."""
    global _COMPILED_NAMESPACES, _NAMESPACE_HASHES, _GLOSSARY, CATALOG

    glossary_path = LOCALES_DIR / "glossary.json"
    if glossary_path.exists():
        try:
            _GLOSSARY = json.loads(glossary_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Failed to load i18n glossary %s: %s", glossary_path, exc)
            _GLOSSARY = {}
    else:
        _GLOSSARY = {}

    compiled: Dict[str, Dict[str, Dict[str, Any]]] = {}
    hashes: Dict[str, Dict[str, str]] = {}
    flat_catalog: Dict[str, Dict[str, Any]] = {}

    # Load English first so other languages inherit missing keys cleanly.
    en_ns: Dict[str, Dict[str, Any]] = {}
    for ns in NAMESPACES:
        ns_path = LOCALES_DIR / DEFAULT_LANGUAGE / f"{ns}.json"
        if ns_path.exists():
            en_ns[ns] = json.loads(ns_path.read_text(encoding="utf-8"))
        else:
            en_ns[ns] = {}

    for code in SUPPORTED_LANGUAGE_CODES:
        compiled[code] = {}
        hashes[code] = {}
        merged_flat: Dict[str, Any] = {}
        for ns in NAMESPACES:
            ns_data = dict(en_ns.get(ns, {}))
            if code != DEFAULT_LANGUAGE:
                ns_path = LOCALES_DIR / code / f"{ns}.json"
                if ns_path.exists():
                    try:
                        ns_data.update(json.loads(ns_path.read_text(encoding="utf-8")))
                    except Exception as exc:
                        logger.warning("Failed to load locale %s/%s: %s", code, ns, exc)
            compiled[code][ns] = ns_data
            hashes[code][ns] = _hash_payload(ns_data)
            merged_flat.update(ns_data)
        flat_catalog[code] = merged_flat

    _COMPILED_NAMESPACES = compiled
    _NAMESPACE_HASHES = hashes
    CATALOG.clear()
    CATALOG.update(flat_catalog)


# Compile locales at import time.
reload_locales()

# Backward-compatible phrase map derived from workspace/settings catalogs for legacy callers.
PHRASE_TRANSLATIONS: Dict[str, Dict[str, str]] = {
    code: {
        en_val: loc_val
        for k, en_val in CATALOG[DEFAULT_LANGUAGE].items()
        if isinstance(en_val, str)
        and isinstance((loc_val := CATALOG[code].get(k)), str)
        and loc_val != en_val
    }
    for code in SUPPORTED_LANGUAGE_CODES
    if code != DEFAULT_LANGUAGE
}


def set_request_language(lang: Optional[str]) -> contextvars.Token:
    """Bind the active request language into contextvars for O(1) lookup."""
    normalized = normalize_language(lang) if lang is not None else None
    return _request_ui_language.set(normalized)


def reset_request_language(token: contextvars.Token) -> None:
    """Restore previous request language contextvar."""
    _request_ui_language.reset(token)


def normalize_language(value: Optional[str]) -> str:
    """Normalize a language code or Accept-Language header to a supported code."""
    if not value:
        return DEFAULT_LANGUAGE
    raw = str(value).strip().lower()
    if not raw:
        return DEFAULT_LANGUAGE
    for part in raw.split(","):
        token = part.split(";")[0].strip()
        if not token:
            continue
        primary = token.split("-")[0].split("_")[0]
        if primary in SUPPORTED_LANGUAGES:
            return primary
    return DEFAULT_LANGUAGE


def normalize_optional_language(value: Optional[str], *, allow_auto: bool = False) -> str:
    """Normalize an optional override language ('', 'auto', or supported code)."""
    raw = str(value or "").strip().lower()
    if not raw:
        return ""
    if allow_auto and raw == "auto":
        return "auto"
    primary = raw.split(",")[0].split(";")[0].strip().split("-")[0].split("_")[0]
    if primary in SUPPORTED_LANGUAGES:
        return primary
    return ""


def normalize_remote_controls_side(value: Optional[str]) -> str:
    """Normalize remote controls side to 'left' or 'right' (default 'right')."""
    raw = str(value or "").strip().lower()
    if raw in VALID_REMOTE_CONTROLS_SIDES:
        return raw
    return DEFAULT_REMOTE_CONTROLS_SIDE


def _load_settings_safe() -> Dict[str, Any]:
    try:
        from distr.core.settings import load_settings_from_db

        data = load_settings_from_db()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def get_ui_language() -> str:
    """Return active UI language from request contextvar or persisted settings."""
    ctx_lang = _request_ui_language.get()
    if ctx_lang is not None:
        return ctx_lang
    return normalize_language(_load_settings_safe().get("ui_language"))


def get_assistant_language() -> str:
    """Return effective assistant language ('auto' or supported code; inherits ui_language)."""
    settings = _load_settings_safe()
    override = normalize_optional_language(settings.get("assistant_language"), allow_auto=True)
    if override:
        return override
    return normalize_language(settings.get("ui_language"))


def get_assistant_language_override() -> str:
    """Return the saved assistant language, or an empty string when unset."""
    return normalize_optional_language(_load_settings_safe().get("assistant_language"), allow_auto=True)


def get_artifact_language() -> str:
    """Return effective language for reports and generated artifacts (inherits ui_language)."""
    settings = _load_settings_safe()
    override = normalize_optional_language(settings.get("artifact_language"), allow_auto=False)
    if override:
        return override
    return normalize_language(settings.get("ui_language"))


def get_language_profile() -> Dict[str, str]:
    """Return the 3-axis language profile (raw overrides + resolved values)."""
    settings = _load_settings_safe()
    ui_lang = normalize_language(settings.get("ui_language"))
    raw_assistant = normalize_optional_language(settings.get("assistant_language"), allow_auto=True)
    raw_artifact = normalize_optional_language(settings.get("artifact_language"), allow_auto=False)
    return {
        "ui_language": ui_lang,
        "ui_direction": SUPPORTED_LANGUAGES[ui_lang]["dir"],
        "assistant_language": raw_assistant,
        "effective_assistant_language": raw_assistant or ui_lang,
        "artifact_language": raw_artifact,
        "effective_artifact_language": raw_artifact or ui_lang,
    }


def get_ui_direction(lang: Optional[str] = None) -> str:
    """Return 'rtl' or 'ltr' for the given (or current) language."""
    code = normalize_language(lang) if lang is not None else get_ui_language()
    return SUPPORTED_LANGUAGES[code]["dir"]


def get_remote_controls_side() -> str:
    """Return the persisted remote controls side ('right' default, or 'left')."""
    return normalize_remote_controls_side(_load_settings_safe().get("remote_controls_side"))


def resolve_request_language(request: Any = None) -> str:
    """Resolve active language for an HTTP request: query > saved profile > header."""
    if request is not None:
        try:
            q_lang = request.query_params.get("lang") if hasattr(request, "query_params") else None
            if q_lang:
                return normalize_language(q_lang)
        except Exception:
            pass
    saved = normalize_language(_load_settings_safe().get("ui_language"))
    if saved != DEFAULT_LANGUAGE:
        return saved
    if request is not None:
        try:
            header = request.headers.get("accept-language") if hasattr(request, "headers") else None
            if header:
                return normalize_language(header)
        except Exception:
            pass
    return saved


def plural_category(lang: str, count: int | float) -> str:
    """Return the CLDR cardinal plural category for any registered language."""
    code = normalize_language(lang)
    rule = SUPPORTED_LANGUAGES[code].get("plural_rule", "latin")
    n = abs(count)
    is_int = isinstance(count, int) or (isinstance(count, float) and count.is_integer())
    n_int = int(n) if is_int else None

    if rule == "other_only":
        return "other"

    if rule == "arabic":
        if n == 0:
            return "zero"
        if n == 1:
            return "one"
        if n == 2:
            return "two"
        if n_int is not None:
            mod100 = n_int % 100
            if 3 <= mod100 <= 10:
                return "few"
            if 11 <= mod100 <= 99:
                return "many"
        return "other"

    if rule == "french":
        return "one" if 0 <= n < 2 else "other"

    # latin (en, es, de, pt, etc.)
    return "one" if n == 1 else "other"


def bdi_isolate(text: str) -> str:
    """Wrap an LTR technical token (path, identifier, command) with Unicode FSI/PDI isolates."""
    if not text:
        return ""
    return f"\u2066{text}\u2069"


def translate(key: str, lang: Optional[str] = None, default: Optional[str] = None, **kwargs: Any) -> str:
    """Translate a catalog key for the given (or active) language."""
    code = normalize_language(lang) if lang is not None else get_ui_language()
    val = CATALOG.get(code, {}).get(key)
    if val is None:
        val = CATALOG[DEFAULT_LANGUAGE].get(key)
    if isinstance(val, Mapping):
        if "count" in kwargs:
            return translate_plural(key, kwargs["count"], lang=code, default=default, **{k: v for k, v in kwargs.items() if k != "count"})
        val = val.get("other") or next(iter(val.values()), None)
    if val is None:
        val = default if default is not None else key
    text = str(val)
    if kwargs:
        try:
            return text.format(**kwargs)
        except Exception:
            return text
    return text


def translate_plural(
    key: str,
    count: int | float,
    lang: Optional[str] = None,
    default: Optional[str] = None,
    **kwargs: Any,
) -> str:
    """Translate a pluralized catalog key using CLDR plural rules for the active language."""
    code = normalize_language(lang) if lang is not None else get_ui_language()
    entry = CATALOG.get(code, {}).get(key)
    if not isinstance(entry, Mapping):
        entry = CATALOG[DEFAULT_LANGUAGE].get(key)
    if isinstance(entry, Mapping):
        cat = plural_category(code, count)
        template = entry.get(cat) or entry.get("other") or next(iter(entry.values()), default or key)
    else:
        template = str(entry) if entry is not None else (default if default is not None else key)
    params = {"count": count, **kwargs}
    try:
        return str(template).format(**params)
    except Exception:
        return str(template)


def get_namespace_bundle(lang: Optional[str], namespace: str) -> Tuple[Dict[str, Any], str]:
    """Return ``(messages_dict, content_hash)`` for a single language + namespace."""
    code = normalize_language(lang) if lang is not None else get_ui_language()
    ns = namespace if namespace in NAMESPACES else "common"
    return _COMPILED_NAMESPACES[code][ns], _NAMESPACE_HASHES[code][ns]


def get_bootstrap_payload(
    lang: Optional[str] = None,
    namespaces: Tuple[str, ...] = NAMESPACES,
) -> Dict[str, Any]:
    """Return lightweight HTML bootstrap metadata (hashes + URLs, no full catalog bloat)."""
    code = normalize_language(lang) if lang is not None else get_ui_language()
    ns_list = [ns for ns in namespaces if ns in NAMESPACES] or list(NAMESPACES)
    ns_hashes = {ns: _NAMESPACE_HASHES[code][ns] for ns in ns_list}
    return {
        "language": code,
        "dir": SUPPORTED_LANGUAGES[code]["dir"],
        "bcp47": SUPPORTED_LANGUAGES[code]["bcp47"],
        "meta": SUPPORTED_LANGUAGES[code],
        "languages": list(SUPPORTED_LANGUAGES.values()),
        "namespaces": ns_hashes,
        "version": _hash_payload(ns_hashes),
    }


def get_catalog(lang: Optional[str] = None) -> Dict[str, Any]:
    """Return the full client i18n payload for the given (or active) language."""
    code = normalize_language(lang) if lang is not None else get_ui_language()
    messages = dict(CATALOG[DEFAULT_LANGUAGE])
    messages.update(CATALOG.get(code, {}))
    phrases: Dict[str, str] = {}
    if code != DEFAULT_LANGUAGE:
        for k, en_val in CATALOG[DEFAULT_LANGUAGE].items():
            loc_val = messages.get(k)
            if isinstance(en_val, str) and isinstance(loc_val, str) and loc_val and loc_val != en_val:
                phrases[en_val] = loc_val
        phrases.update(PHRASE_TRANSLATIONS.get(code, {}))
    return {
        "language": code,
        "dir": SUPPORTED_LANGUAGES[code]["dir"],
        "bcp47": SUPPORTED_LANGUAGES[code]["bcp47"],
        "meta": SUPPORTED_LANGUAGES[code],
        "languages": list(SUPPORTED_LANGUAGES.values()),
        "namespaces": dict(_NAMESPACE_HASHES[code]),
        "messages": messages,
        "phrases": phrases,
    }


def list_supported_languages() -> List[Dict[str, str]]:
    """Return ordered metadata for all supported languages."""
    return list(SUPPORTED_LANGUAGES.values())


def get_glossary_terms(lang: Optional[str] = None) -> Dict[str, str]:
    """Return ``{english_term: localized_term}`` from glossary.json for a language."""
    code = normalize_language(lang) if lang is not None else get_ui_language()
    terms = _GLOSSARY.get("terms") or {}
    out: Dict[str, str] = {}
    for en_term, mapping in terms.items():
        if isinstance(mapping, Mapping) and code in mapping:
            out[en_term] = str(mapping[code])
    return out


def llm_language_instruction(lang: Optional[str] = None, *, for_artifacts: bool = False) -> str:
    """Return a concise, glossary-synchronized LLM system-prompt instruction."""
    if lang is not None:
        raw = str(lang).strip().lower()
        code = "auto" if raw == "auto" else normalize_language(lang)
    else:
        code = get_artifact_language() if for_artifacts else get_assistant_language()

    if code == "auto":
        supported_names = ", ".join(m["name"] for m in SUPPORTED_LANGUAGES.values())
        return (
            "Language preference: Automatically match the language of the user's latest message "
            f"({supported_names}). Keep code, file paths, commands, and technical identifiers unchanged."
        )

    if code == DEFAULT_LANGUAGE:
        return ""

    meta = SUPPORTED_LANGUAGES[code]
    glossary_pairs = [
        f"{en}={loc}"
        for en, loc in get_glossary_terms(code).items()
        if loc and loc != en
    ]
    glossary_clause = (
        f" Use these exact DecisionsAI UI terms: {', '.join(glossary_pairs[:10])}."
        if glossary_pairs
        else ""
    )
    script_clause = (
        " Write Chinese prose in Simplified Chinese characters (简体中文), even when the transcript uses Traditional Chinese."
        if code == "zh" else ""
    )
    return (
        f"Language preference: The user's interface language is {meta['name']} ({meta['native_name']}). "
        f"Respond naturally in {meta['name']} by default unless the user explicitly asks or writes in another language. "
        f"Keep code, file paths, commands, and technical identifiers unchanged.{script_clause}{glossary_clause}"
    )


def get_stt_language_code(lang: Optional[str] = None) -> str:
    """Return the ISO-639-1 language code for STT/TTS hints."""
    if lang is not None:
        return normalize_language(lang)
    assistant_lang = get_assistant_language()
    if assistant_lang == "auto":
        return get_ui_language()
    return assistant_lang
