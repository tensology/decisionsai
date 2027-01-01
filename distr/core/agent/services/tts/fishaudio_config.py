"""Fish Audio TTS models and voice defaults."""

from __future__ import annotations

DEFAULT_FISHAUDIO_TTS_MODEL = "s3-pro-free"
DEFAULT_FISHAUDIO_VOICE = "9a9cf47702da476aa4629e2506d4a857"
DEFAULT_FISHAUDIO_AGENT = "Fish Audio"

VALID_FISHAUDIO_TTS_MODELS = (
    "s3-pro-free",
    "s3-pro",
    "s2.1-pro-free",
    "s2.1-pro",
    "s2-pro",
)

FISHAUDIO_TTS_MODEL_OPTIONS = [
    {"id": "s3-pro-free", "name": "s3-pro-free (default, fair-use)"},
    {"id": "s3-pro", "name": "s3-pro (latest)"},
    {"id": "s2.1-pro-free", "name": "s2.1-pro-free (legacy fair-use)"},
    {"id": "s2.1-pro", "name": "s2.1-pro"},
    {"id": "s2-pro", "name": "s2-pro"},
]


def resolve_fishaudio_tts_model(raw: str | None = None) -> str:
    value = (raw or "").strip()
    if value == "s1":
        # Legacy s1 retires 2026-12-31; migrate transparently to s3-pro.
        return "s3-pro"
    if value in VALID_FISHAUDIO_TTS_MODELS:
        return value
    return DEFAULT_FISHAUDIO_TTS_MODEL
