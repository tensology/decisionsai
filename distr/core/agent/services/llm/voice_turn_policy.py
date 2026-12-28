"""Voice-turn history windowing, prosody prompt policy, and live hot-reload state.

Extracted from ``openai_compat.py`` so voice-turn policy is small, independently
testable, and reloadable at runtime without restarting the desktop app.
"""

from __future__ import annotations

import os
import threading
from typing import Any


_POLICY_LOCK = threading.RLock()
_POLICY_GENERATION = 0
_RUNTIME_OVERRIDES: dict[str, Any] = {}


def get_voice_policy_generation() -> int:
    """Return the monotonic hot-reload generation for voice/prompt settings."""
    with _POLICY_LOCK:
        return _POLICY_GENERATION


def reload_voice_policy_config(overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    """Bump the hot-reload generation and optionally update runtime overrides."""
    global _POLICY_GENERATION
    with _POLICY_LOCK:
        if isinstance(overrides, dict):
            for key, value in overrides.items():
                if value is None:
                    _RUNTIME_OVERRIDES.pop(key, None)
                else:
                    _RUNTIME_OVERRIDES[key] = value
        _POLICY_GENERATION += 1
        return {
            "generation": _POLICY_GENERATION,
            "voice_max_history_messages": voice_max_history_messages(),
            "voice_max_context_tokens": voice_max_context_tokens(),
            "voice_min_history_tokens": voice_min_history_tokens(),
            "system_prompt_cache_ttl_sec": system_prompt_cache_ttl_sec(),
            "voice_disable_reasoning": is_voice_reasoning_disabled(),
        }


def _env_or_override(key: str, env_name: str, default: str) -> str:
    with _POLICY_LOCK:
        if key in _RUNTIME_OVERRIDES:
            return str(_RUNTIME_OVERRIDES[key])
    return str(os.environ.get(env_name, default) or default)


def voice_max_history_messages() -> int:
    try:
        return max(8, int(_env_or_override("voice_max_history_messages", "DECISIONSAI_VOICE_MAX_HISTORY_MESSAGES", "30")))
    except (TypeError, ValueError):
        return 30


def voice_max_context_tokens() -> int:
    try:
        return max(4096, int(_env_or_override("voice_max_context_tokens", "DECISIONSAI_VOICE_MAX_CONTEXT_TOKENS", "32000")))
    except (TypeError, ValueError):
        return 32000


def voice_min_history_tokens() -> int:
    """Minimum token headroom reserved for conversation history above the system prompt."""
    try:
        return max(2048, int(_env_or_override("voice_min_history_tokens", "DECISIONSAI_VOICE_MIN_HISTORY_TOKENS", "8000")))
    except (TypeError, ValueError):
        return 8000


def system_prompt_cache_ttl_sec() -> float:
    try:
        return max(0.0, float(_env_or_override("system_prompt_cache_ttl_sec", "DECISIONSAI_SYSTEM_PROMPT_CACHE_TTL_SEC", "45")))
    except (TypeError, ValueError):
        return 45.0


def is_voice_reasoning_disabled() -> bool:
    raw = _env_or_override("voice_disable_reasoning", "DECISIONSAI_VOICE_DISABLE_REASONING", "1").strip().lower()
    return raw not in ("0", "false", "no")


def window_messages_for_voice_turn(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Slice long chat histories to system + latest N complete messages on voice turns."""
    limit = voice_max_history_messages()
    if len(messages) <= limit + 1:
        return list(messages)
    head = [messages[0]] if messages and messages[0].get("role") == "system" else []
    tail = list(messages[-limit:])
    while tail and tail[0].get("role") == "tool":
        tail = tail[1:]
    return head + tail


def voice_prosody_instruction() -> str:
    """Return the concise inline-cue directive for live voice turns."""
    return (
        "Voice delivery: your live voice engine natively performs real vocal cues and expression. "
        "Actively use these exact inline tags to bring out your character and sound naturally human: "
        "<laugh>, <chuckle>, <sigh>, <whisper>...</whisper>, <excited>...</excited>, "
        "<warm>...</warm>, <pause=150ms>. "
        "Weave them in naturally where the beat calls for it: use <excited> and a <chuckle> or "
        "<laugh> when greeting or celebrating a win, drop a <chuckle> or <whisper>...</whisper> "
        "for dry or darkly funny asides and punchlines, and use <sigh> or <pause=150ms> for "
        "comic timing or exasperation. Keep it natural rather than tagging every sentence, and "
        "never say you cannot laugh or lack lungs. Tags are stripped from chat automatically."
    )
