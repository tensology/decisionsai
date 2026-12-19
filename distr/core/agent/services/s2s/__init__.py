"""Speech-to-speech (S2S) live voice and duplex co-pilot services."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from .gemini_live_duplex import (
    DEFAULT_MODEL as GEMINI_LIVE_DUPLEX_MODEL,
    GeminiLiveDuplexSession,
    LiveDuplexEvent,
)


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
):
    """Instantiate a live full-duplex S2S session (currently Gemini Live Duplex)."""
    norm = (provider or "").strip().lower()
    if norm in ("gemini", "gemini-live", "gemini-live-duplex", "gemini_live_duplex"):
        return GeminiLiveDuplexSession(
            api_key=api_key,
            model=model or GEMINI_LIVE_DUPLEX_MODEL,
            system_instruction=system_instruction,
            tools=tools,
            voice_name=voice_name,
            allowed_live_providers=allowed_live_providers,
            on_barge_in=on_barge_in,
        )
    raise ValueError(f"Unsupported live S2S duplex provider: {provider!r}")


__all__ = [
    "GEMINI_LIVE_DUPLEX_MODEL",
    "GeminiLiveDuplexSession",
    "LiveDuplexEvent",
    "create_live_s2s_session",
]
