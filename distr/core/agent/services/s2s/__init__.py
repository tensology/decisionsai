"""Speech-to-speech (S2S) live voice and duplex co-pilot services."""

from __future__ import annotations

from dataclasses import dataclass
import os
from typing import Any, Callable, Mapping, Sequence

from .desktop import (
    LiveSocketMetricsTracker,
    compact_live_tool_result,
    pcm16_rms,
    run_live_desktop,
)
from .gemini_live_duplex import (
    DEFAULT_MODEL as GEMINI_LIVE_DUPLEX_MODEL,
    GeminiLiveDuplexSession,
    LiveDuplexEvent,
)
from .realtime_live import (
    DEFAULT_OPENAI_REALTIME_MODEL,
    DEFAULT_OPENROUTER_REALTIME_MODEL,
    OpenRouterRealtimeSession,
)


@dataclass(frozen=True)
class LiveS2SModelOption:
    """Selectable model/provider entry for Decisions Live."""

    provider: str
    model: str
    label: str
    implemented: bool = True
    note: str = ""


DEFAULT_LIVE_S2S_MODELS: tuple[LiveS2SModelOption, ...] = (
    # Direct Google Gemini Live Interactions API (v1beta /interactions/live)
    LiveS2SModelOption(
        provider="gemini",
        model=GEMINI_LIVE_DUPLEX_MODEL,
        label="Gemini Live Duplex 1 (Gemini)",
        implemented=True,
        note="Direct Gemini Live Interactions API v1beta (store: false). Explicit Start/Stop only.",
    ),
    LiveS2SModelOption(
        provider="gemini",
        model="gemini-live-1",
        label="Gemini Live 1 (Gemini)",
        implemented=True,
        note="Direct Gemini Live Interactions API.",
    ),
    # OpenRouter Realtime (wss://openrouter.ai/api/alpha/realtime)
    LiveS2SModelOption(
        provider="openrouter",
        model=DEFAULT_OPENROUTER_REALTIME_MODEL,
        label="GPT Realtime 2.1 (OpenRouter)",
        implemented=True,
        note="OpenRouter Realtime WebSocket (alpha).",
    ),
    LiveS2SModelOption(
        provider="openrouter",
        model="google/gemini-live-duplex-1",
        label="Gemini Live Duplex 1 (OpenRouter)",
        implemented=True,
        note="OpenRouter Realtime WebSocket (alpha).",
    ),
    LiveS2SModelOption(
        provider="openrouter",
        model="google/gemini-live-1",
        label="Gemini Live 1 (OpenRouter)",
        implemented=True,
        note="OpenRouter Realtime WebSocket (alpha).",
    ),
    # Direct OpenAI Realtime API (wss://api.openai.com/v1/realtime)
    LiveS2SModelOption(
        provider="openai",
        model=DEFAULT_OPENAI_REALTIME_MODEL,
        label="GPT Realtime 2.1 (OpenAI)",
        implemented=True,
        note="Direct OpenAI Realtime WebSocket.",
    ),
    LiveS2SModelOption(
        provider="openai",
        model="gpt-realtime-2.1-mini",
        label="GPT Realtime 2.1 Mini (OpenAI)",
        implemented=True,
        note="Direct OpenAI Realtime WebSocket.",
    ),
)

_BIDI_ONLY_MODELS: frozenset[str] = frozenset(
    {
        "gemini-2.5-flash-native-audio-preview-12-2025",
        "gemini-live-2.5-flash-native-audio",
    }
)

_PROVIDER_FACTORIES: dict[str, Callable[..., Any]] = {}


def register_live_s2s_provider(provider: str, factory: Callable[..., Any]) -> None:
    """Register an additional live S2S provider factory without hardwiring one model."""
    key = (provider or "").strip().lower()
    if not key:
        raise ValueError("Provider name must be non-empty")
    _PROVIDER_FACTORIES[key] = factory


def configured_live_providers(
    settings: Mapping[str, Any] | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> set[str]:
    """Return the set of live providers that actually have a key configured in Decisions or env."""
    if settings is None:
        try:
            from distr.core.utils import load_settings_from_db

            settings = load_settings_from_db() or {}
        except Exception:
            settings = {}
    env_map = os.environ if env is None else env
    ready: set[str] = set()

    if (bool(settings.get("openrouter_enabled")) and bool(str(settings.get("openrouter_key") or "").strip())) or bool(
        str(env_map.get("OPENROUTER_API_KEY") or "").strip()
    ):
        ready.add("openrouter")

    if (bool(settings.get("gemini_enabled")) and bool(str(settings.get("gemini_key") or "").strip())) or bool(
        str(env_map.get("GEMINI_API_KEY") or env_map.get("GOOGLE_API_KEY") or "").strip()
    ):
        ready.add("gemini")

    if (bool(settings.get("openai_enabled")) and bool(str(settings.get("openai_key") or "").strip())) or bool(
        str(env_map.get("OPENAI_API_KEY") or "").strip()
    ):
        ready.add("openai")

    return ready


def list_live_s2s_models(
    extra_models: Sequence[LiveS2SModelOption] = (),
    *,
    settings: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    configured_only: bool = False,
) -> list[LiveS2SModelOption]:
    """Return live S2S model options. When ``configured_only=True``, only include providers with keys."""
    allowed_providers = configured_live_providers(settings, env=env) if configured_only else None
    seen: set[tuple[str, str]] = set()
    out: list[LiveS2SModelOption] = []
    for item in (*DEFAULT_LIVE_S2S_MODELS, *extra_models):
        prov = item.provider.strip().lower()
        if allowed_providers is not None and prov not in allowed_providers:
            continue
        key = (prov, item.model.strip())
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def is_audio_mandatory_live_model(provider: str | None, model: str | None = None) -> bool:
    """Return True when the live S2S route always generates billed audio output (cannot disable audio modality)."""
    norm = (provider or "").strip().lower()
    m_low = (model or "").strip().lower()
    if norm in ("gemini", "gemini-live", "gemini-live-duplex", "gemini_live_duplex"):
        return True
    if m_low.startswith("google/gemini-live") or m_low.startswith("gemini-live"):
        return True
    return False


def create_live_s2s_session(
    provider: str,
    *,
    api_key: str,
    model: str | None = None,
    system_instruction: str = "",
    tools: Sequence[Mapping[str, Any]] = (),
    voice_name: str = "Aoede",
    allowed_live_providers: Sequence[str] | None = None,
    on_barge_in=None,
    speak: bool | None = None,
):
    """Instantiate a live full-duplex S2S session for the selected configured provider/model."""
    norm = (provider or "").strip().lower()
    if norm in _PROVIDER_FACTORIES:
        return _PROVIDER_FACTORIES[norm](
            api_key=api_key,
            model=model,
            system_instruction=system_instruction,
            tools=tools,
            voice_name=voice_name,
            allowed_live_providers=allowed_live_providers,
            on_barge_in=on_barge_in,
        )
    if norm in ("gemini", "gemini-live", "gemini-live-duplex", "gemini_live_duplex"):
        chosen_model = (model or GEMINI_LIVE_DUPLEX_MODEL).strip()
        if chosen_model in _BIDI_ONLY_MODELS:
            raise NotImplementedError(
                f"{chosen_model} uses BidiGenerateContent and is not wired to the Live Interactions duplex runner yet."
            )
        return GeminiLiveDuplexSession(
            api_key=api_key,
            model=chosen_model,
            system_instruction=system_instruction,
            tools=tools,
            voice_name=voice_name,
            allowed_live_providers=allowed_live_providers,
            on_barge_in=on_barge_in,
            speak=True if speak is None else bool(speak),
        )
    if norm in ("openrouter", "openrouter-realtime", "openrouter_realtime"):
        return OpenRouterRealtimeSession(
            provider="openrouter",
            api_key=api_key,
            model=model or DEFAULT_OPENROUTER_REALTIME_MODEL,
            system_instruction=system_instruction,
            tools=tools,
            voice_name=voice_name if voice_name != "Aoede" else "marin",
            allowed_live_providers=allowed_live_providers,
            on_barge_in=on_barge_in,
            speak=bool(speak),
        )
    if norm in ("openai", "openai-realtime", "openai_realtime"):
        return OpenRouterRealtimeSession(
            provider="openai",
            api_key=api_key,
            model=model or DEFAULT_OPENAI_REALTIME_MODEL,
            system_instruction=system_instruction,
            tools=tools,
            voice_name=voice_name if voice_name != "Aoede" else "marin",
            allowed_live_providers=allowed_live_providers,
            on_barge_in=on_barge_in,
            speak=bool(speak),
        )
    if norm in ("gemini-bidi", "gemini_bidi"):
        raise NotImplementedError(
            "Gemini BidiGenerateContent models are not wired to the Live Interactions duplex runner yet."
        )
    raise ValueError(f"Unsupported live S2S duplex provider: {provider!r}")


__all__ = [
    "DEFAULT_LIVE_S2S_MODELS",
    "DEFAULT_OPENAI_REALTIME_MODEL",
    "DEFAULT_OPENROUTER_REALTIME_MODEL",
    "GEMINI_LIVE_DUPLEX_MODEL",
    "GeminiLiveDuplexSession",
    "LiveDuplexEvent",
    "LiveS2SModelOption",
    "OpenRouterRealtimeSession",
    "configured_live_providers",
    "create_live_s2s_session",
    "is_audio_mandatory_live_model",
    "list_live_s2s_models",
    "register_live_s2s_provider",
    "run_live_desktop",
]


LIVE_PROVIDER_NAMES: dict[str, str] = {
    "gemini": "Google Gemini",
    "openrouter": "OpenRouter",
    "openai": "OpenAI",
}

DEFAULT_LIVE_PROVIDER = "gemini"
DEFAULT_LIVE_MODEL = GEMINI_LIVE_DUPLEX_MODEL


def resolve_live_s2s_selection(
    settings: Mapping[str, Any] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    models: Sequence[LiveS2SModelOption] | None = None,
) -> LiveS2SModelOption | None:
    """Return the Live model configured in LLMs > Computer Use / Live.

    Uses the saved ``live_provider`` / ``live_model`` when that provider still has a
    key configured. Otherwise defaults to Gemini Live Duplex 1 (Gemini) when Gemini
    is configured, else the first configured live model. ``None`` when no live
    provider key is configured.
    """
    if settings is None:
        try:
            from distr.core.utils import load_settings_from_db

            settings = load_settings_from_db() or {}
        except Exception:
            settings = {}
    options = (
        list(models)
        if models is not None
        else list_live_s2s_models(settings=settings, env=env, configured_only=True)
    )
    if not options:
        return None
    saved_provider = str(settings.get("live_provider") or "").strip().lower()
    saved_model = str(settings.get("live_model") or "").strip()
    if saved_provider and saved_model:
        for opt in options:
            if opt.provider.strip().lower() == saved_provider and opt.model.strip() == saved_model:
                return opt
    for opt in options:
        if opt.provider.strip().lower() == DEFAULT_LIVE_PROVIDER and opt.model.strip() == DEFAULT_LIVE_MODEL:
            return opt
    return options[0]
