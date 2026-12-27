"""Resolve third-party API keys: Decisions Settings DB first, env vars as fallback."""

from __future__ import annotations

import os


def _from_settings(*field_names: str) -> str:
    try:
        from distr.core.settings import load_settings_from_db

        settings = load_settings_from_db() or {}
        for name in field_names:
            value = (settings.get(name) or "").strip()
            if value:
                return value
    except Exception:
        pass
    return ""


def settings_secret(
    *env_names: str,
    settings_fields: tuple[str, ...] = (),
) -> str:
    """Read a secret from env, then from encrypted settings columns."""
    for name in env_names:
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    return _from_settings(*settings_fields)


def composio_api_key() -> str:
    """Composio Connect consumer API key (DB column: rube_token)."""
    return settings_secret(
        "COMPOSIO_API_KEY",
        "COMPOSIO_KEY",
        settings_fields=("rube_token",),
    )


def composio_enabled() -> bool:
    try:
        from distr.core.settings import load_settings_from_db

        settings = load_settings_from_db() or {}
        if settings.get("rube_enabled"):
            return True
        return bool(composio_api_key())
    except Exception:
        return bool(composio_api_key())


def jev_api_key() -> str:
    """JevAI personal key used by its remote decision-routing MCP."""
    return settings_secret("JEV_API_KEY", settings_fields=("jev_key",))


def jev_enabled() -> bool:
    try:
        from distr.core.settings import load_settings_from_db

        settings = load_settings_from_db() or {}
        if settings.get("jev_enabled"):
            return bool(jev_api_key())
        return False
    except Exception:
        return bool(jev_api_key())


def fal_api_key() -> str:
    return settings_secret("FAL_KEY", settings_fields=("fal_key",))


def fal_enabled() -> bool:
    try:
        from distr.core.settings import load_settings_from_db

        settings = load_settings_from_db() or {}
        if settings.get("fal_enabled"):
            return bool((settings.get("fal_key") or "").strip())
        return bool(fal_api_key())
    except Exception:
        return bool(fal_api_key())


def suno_api_key() -> str:
    return settings_secret("SUNO_API_KEY", settings_fields=("suno_key",))


def suno_enabled() -> bool:
    try:
        from distr.core.settings import load_settings_from_db

        settings = load_settings_from_db() or {}
        if settings.get("suno_enabled"):
            return bool((settings.get("suno_key") or "").strip())
        return bool(suno_api_key())
    except Exception:
        return bool(suno_api_key())


def higgsfield_api_key() -> str:
    return settings_secret("HIGGSFIELD_API_KEY", settings_fields=("higgsfield_key",))


def higgsfield_enabled() -> bool:
    try:
        from distr.core.settings import load_settings_from_db

        settings = load_settings_from_db() or {}
        if settings.get("higgsfield_enabled"):
            return bool((settings.get("higgsfield_key") or "").strip())
        return bool(higgsfield_api_key())
    except Exception:
        return bool(higgsfield_api_key())


def kling_api_key() -> str:
    return settings_secret("KLING_API_KEY", settings_fields=("kling_key",))


def kling_enabled() -> bool:
    try:
        from distr.core.settings import load_settings_from_db

        settings = load_settings_from_db() or {}
        if settings.get("kling_enabled"):
            return bool((settings.get("kling_key") or "").strip())
        return bool(kling_api_key())
    except Exception:
        return bool(kling_api_key())


def elevenlabs_api_key() -> str:
    return settings_secret("ELEVENLABS_API_KEY", settings_fields=("elevenlabs_key",))


def assemblyai_api_key() -> str:
    return settings_secret("ASSEMBLYAI_API_KEY", settings_fields=("assemblyai_key",))


def gemini_api_key() -> str:
    return settings_secret("GEMINI_API_KEY", "GOOGLE_API_KEY", settings_fields=("gemini_key",))


def pixazo_api_key() -> str:
    return settings_secret("PIXAZO_API_KEY", settings_fields=("pixazo_key",))


def pixazo_enabled() -> bool:
    try:
        from distr.core.settings import load_settings_from_db

        settings = load_settings_from_db() or {}
        if settings.get("pixazo_enabled"):
            return bool((settings.get("pixazo_key") or "").strip())
        return bool(pixazo_api_key())
    except Exception:
        return bool(pixazo_api_key())


def kie_api_key() -> str:
    return settings_secret("KIE_API_KEY", settings_fields=("kie_key",))


def kie_enabled() -> bool:
    try:
        from distr.core.settings import load_settings_from_db

        settings = load_settings_from_db() or {}
        if settings.get("kie_enabled"):
            return bool((settings.get("kie_key") or "").strip())
        return bool(kie_api_key())
    except Exception:
        return bool(kie_api_key())


def sync_third_party_env_keys() -> None:
    """Mirror DB API keys into process env for MCP subprocesses and Cursor merges."""
    fal = fal_api_key()
    if fal:
        os.environ["FAL_KEY"] = fal
    pixazo = pixazo_api_key()
    if pixazo:
        os.environ["PIXAZO_API_KEY"] = pixazo
    kie = kie_api_key()
    if kie:
        os.environ["KIE_API_KEY"] = kie
    suno = suno_api_key()
    if suno:
        os.environ["SUNO_API_KEY"] = suno
    higgsfield = higgsfield_api_key()
    if higgsfield:
        os.environ["HIGGSFIELD_API_KEY"] = higgsfield
    kling = kling_api_key()
    if kling:
        os.environ["KLING_API_KEY"] = kling
    jev = jev_api_key()
    if jev and jev_enabled():
        os.environ["JEV_API_KEY"] = jev
    else:
        os.environ.pop("JEV_API_KEY", None)


def exa_api_key() -> str:
    return settings_secret("EXA_API_KEY", settings_fields=("exa_key",))
