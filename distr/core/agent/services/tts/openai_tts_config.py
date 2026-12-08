"""Shared OpenAI TTS model / voice configuration."""

from __future__ import annotations

import os
from datetime import UTC, date, datetime

# OpenAI shuts off legacy Speech API TTS models (tts-1, tts-1-hd, gpt-4o-mini-tts)
# on January 6, 2027. Users can keep using them with a warning until that date;
# on and after that date OpenAI TTS retires automatically.
OPENAI_TTS_RETIREMENT_DATE = date(2027, 1, 6)

# Default stays tts-1 so existing installs do not change until the user picks otherwise.
DEFAULT_OPENAI_TTS_MODEL = "tts-1"

VALID_OPENAI_TTS_MODELS = (
    "tts-1",
    "tts-1-hd",
    "gpt-4o-mini-tts",
)

OPENAI_TTS_MODEL_OPTIONS = [
    {"id": "tts-1", "name": "tts-1 (low latency)"},
    {"id": "tts-1-hd", "name": "tts-1-hd (higher quality)"},
    {"id": "gpt-4o-mini-tts", "name": "gpt-4o-mini-tts (steerable)"},
]

# Smaller set for legacy tts-1 / tts-1-hd.
OPENAI_TTS_VOICES_LEGACY = frozenset(
    {"alloy", "ash", "coral", "echo", "fable", "onyx", "nova", "sage", "shimmer"}
)

# gpt-4o-mini-tts adds ballad, verse, marin, cedar (and keeps the legacy set).
OPENAI_TTS_VOICES_GPT4O_MINI = OPENAI_TTS_VOICES_LEGACY | {
    "ballad",
    "verse",
    "marin",
    "cedar",
}

# Models that accept the Speech API `instructions` parameter.
OPENAI_TTS_MODELS_WITH_INSTRUCTIONS = frozenset({"gpt-4o-mini-tts"})


def resolve_openai_tts_model(raw: str | None = None) -> str:
    """Resolve a TTS model id from settings / env / default."""
    env = (os.getenv("DECISIONS_OPENAI_TTS_MODEL_ID") or "").strip()
    candidate = (raw or "").strip() or env or DEFAULT_OPENAI_TTS_MODEL
    if candidate not in VALID_OPENAI_TTS_MODELS:
        return DEFAULT_OPENAI_TTS_MODEL
    return candidate


def voices_for_openai_tts_model(model: str | None) -> frozenset[str]:
    """Return the built-in voice ids valid for the given Speech API model."""
    mid = resolve_openai_tts_model(model)
    if mid in OPENAI_TTS_MODELS_WITH_INSTRUCTIONS:
        return OPENAI_TTS_VOICES_GPT4O_MINI
    return OPENAI_TTS_VOICES_LEGACY


def resolve_openai_tts_model_for_voice(
    model: str | None,
    voice: str | None,
) -> str:
    """Return a Speech API model that accepts the selected voice.

    Realtime-only chat configuration can legitimately persist voices such as
    Marin. If a chained TTS path is used for a greeting or fallback, the
    default ``tts-1`` model rejects that voice. Prefer the configured model
    when valid and otherwise upgrade to the compatible steerable model.
    """
    resolved = resolve_openai_tts_model(model)
    selected_voice = (voice or "").strip().lower()
    if not selected_voice or selected_voice in voices_for_openai_tts_model(resolved):
        return resolved
    if selected_voice in OPENAI_TTS_VOICES_GPT4O_MINI:
        return "gpt-4o-mini-tts"
    return resolved


def openai_tts_supports_instructions(model: str | None) -> bool:
    return resolve_openai_tts_model(model) in OPENAI_TTS_MODELS_WITH_INSTRUCTIONS


def is_openai_tts_retired(today: date | None = None) -> bool:
    """True on or after OpenAI's January 6, 2027 legacy TTS shutdown date."""
    current = today or datetime.now(UTC).date()
    return current >= OPENAI_TTS_RETIREMENT_DATE


def openai_tts_deprecation_notice(today: date | None = None) -> dict:
    """User-facing deprecation/retirement metadata for OpenAI Speech API TTS."""
    retired = is_openai_tts_retired(today)
    if retired:
        message = (
            "OpenAI shut off legacy TTS models (tts-1, tts-1-hd, gpt-4o-mini-tts) on "
            "January 6, 2027. OpenAI TTS is now retired; choose Fish Audio, ElevenLabs, "
            "Kokoro, Coqui, or Supertonic in Settings -> General."
        )
    else:
        message = (
            "Deprecation warning: OpenAI is shutting off legacy TTS models "
            "(tts-1, tts-1-hd, gpt-4o-mini-tts) on January 6, 2027. You can continue "
            "using OpenAI TTS until then, after which it will automatically retire. "
            "Switch to Fish Audio, ElevenLabs, Kokoro, Coqui, or Supertonic before that date."
        )
    return {
        "deprecated": True,
        "retired": retired,
        "retirement_date": OPENAI_TTS_RETIREMENT_DATE.isoformat(),
        "message": message,
    }


if __name__ == "__main__":
    # ponytail: smallest check that fails if model/voice gating breaks
    assert resolve_openai_tts_model(None) == DEFAULT_OPENAI_TTS_MODEL
    assert resolve_openai_tts_model("gpt-4o-mini-tts") == "gpt-4o-mini-tts"
    assert "marin" in voices_for_openai_tts_model("gpt-4o-mini-tts")
    assert "marin" not in voices_for_openai_tts_model("tts-1")
    assert resolve_openai_tts_model_for_voice("tts-1", "marin") == "gpt-4o-mini-tts"
    assert openai_tts_supports_instructions("gpt-4o-mini-tts")
    assert not openai_tts_supports_instructions("tts-1")
    print("openai_tts_config: ok")
