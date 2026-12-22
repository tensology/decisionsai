"""Centralized provider billing/cap/fallback detection, browser top-up opener, and humanized spoken alerts.

Covers LLM, Basejump Live, STT, and TTS providers (Gemini, OpenRouter, OpenAI, Anthropic,
Groq, DeepSeek, Fish Audio, ElevenLabs, Cartesia, Deepgram, Pixazo, KiloCode).
Includes a per-provider cooldown so repeated failures never spam tabs or voice alerts.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import os
import re
import threading
import time
import webbrowser
from typing import Callable, Optional

logger = logging.getLogger(__name__)

PROVIDER_BILLING_URLS: dict[str, str] = {
    "gemini": "https://aistudio.google.com/spend",
    "google": "https://aistudio.google.com/spend",
    "openrouter": "https://openrouter.ai/settings/credits",
    "openai": "https://platform.openai.com/settings/organization/billing/overview",
    "anthropic": "https://console.anthropic.com/settings/billing",
    "claude": "https://console.anthropic.com/settings/billing",
    "groq": "https://console.groq.com/settings/billing",
    "deepseek": "https://platform.deepseek.com/top_up",
    "fish": "https://fish.audio/app/billing/",
    "fishaudio": "https://fish.audio/app/billing/",
    "fish_audio": "https://fish.audio/app/billing/",
    "elevenlabs": "https://elevenlabs.io/app/subscription",
    "cartesia": "https://play.cartesia.ai/billing",
    "deepgram": "https://console.deepgram.com/billing",
    "pixazo": "https://www.pixazo.ai/pricing",
    "kilocode": "https://app.kilocode.ai/billing",
    "kilo": "https://app.kilocode.ai/billing",
}

PROVIDER_DISPLAY_NAMES: dict[str, str] = {
    "gemini": "Gemini",
    "google": "Gemini",
    "openrouter": "OpenRouter",
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "claude": "Anthropic",
    "groq": "Groq",
    "deepseek": "DeepSeek",
    "fish": "Fish Audio",
    "fishaudio": "Fish Audio",
    "fish_audio": "Fish Audio",
    "elevenlabs": "ElevenLabs",
    "cartesia": "Cartesia",
    "deepgram": "Deepgram",
    "pixazo": "Pixazo",
    "kilocode": "KiloCode",
    "kilo": "KiloCode",
}

_BILLING_MARKERS = (
    "prepayment credits",
    "credits are depleted",
    "credit balance",
    "out of credits",
    "insufficient_quota",
    "insufficient quota",
    "insufficient_balance",
    "insufficient balance",
    "insufficient credits",
    "payment required",
    "status 402",
    "error code: 402",
    "http 402",
    "402 ",
    "spend limit",
    "spending limit",
    "budget cap",
    "usage cap",
    "quota_exceeded",
    "quota exceeded",
    "billing",
    "top up",
    "add credits",
)
_RATE_LIMIT_MARKERS = ("rate limit", "too many requests", "status 429", "error code: 429", "http 429")
_AUTH_MARKERS = ("invalid_api_key", "invalid api key", "unauthorized", "status 401", "error code: 401", "authentication", "missing api key")

_COOLDOWN_LOCK = threading.Lock()
_LAST_BROWSER_OPEN: dict[str, float] = {}
_LAST_SPOKEN_ALERT: dict[tuple[str, str], float] = {}


@dataclass(frozen=True)
class ProviderIssueAlert:
    provider_key: str
    provider_name: str
    kind: str  # billing_depleted | rate_limit | auth_invalid | fallback | error
    billing_url: str
    spoken_text: str
    opened_browser: bool = False


def normalize_provider_key(provider: str = "", error_text: str = "") -> str:
    p = re.sub(r"[^a-z0-9_]+", "", (provider or "").strip().lower())
    for known in PROVIDER_BILLING_URLS:
        if p == known or p.startswith(known):
            return known
    low = (error_text or "").lower()
    if "aistudio.google.com" in low or "gemini" in low or "google" in low:
        return "gemini"
    if "openrouter" in low:
        return "openrouter"
    if "elevenlabs" in low:
        return "elevenlabs"
    if "fish.audio" in low or "fishaudio" in low or "fish audio" in low:
        return "fishaudio"
    if "anthropic" in low or "claude" in low:
        return "anthropic"
    if "openai" in low:
        return "openai"
    if "groq" in low:
        return "groq"
    if "deepseek" in low:
        return "deepseek"
    if "pixazo" in low:
        return "pixazo"
    if "deepgram" in low:
        return "deepgram"
    if "cartesia" in low:
        return "cartesia"
    return p


def get_provider_billing_url(provider: str = "", error_text: str = "") -> str:
    key = normalize_provider_key(provider, error_text)
    return PROVIDER_BILLING_URLS.get(key, "")


def classify_provider_issue(
    provider: str = "",
    error_text: str = "",
    *,
    role: str = "llm",
    fallback_to: str = "",
) -> ProviderIssueAlert:
    """Classify a provider error/fallback into a humanized spoken sentence and billing URL."""
    key = normalize_provider_key(provider, error_text)
    name = PROVIDER_DISPLAY_NAMES.get(key, provider.strip().title() if provider.strip() else "your AI provider")
    billing_url = PROVIDER_BILLING_URLS.get(key, "")
    low = (error_text or "").lower()
    role_l = (role or "llm").strip().lower()
    role_phrase = {
        "base_jump_live": "for Basejump Live",
        "tts": "for voice output",
        "stt": "for speech recognition",
        "llm": "",
    }.get(role_l, "")
    role_suffix = f" {role_phrase}" if role_phrase else ""
    fb_clean = (fallback_to or "").strip()

    if any(m in low for m in _BILLING_MARKERS):
        kind = "billing_depleted"
        if fb_clean:
            spoken = f"Heads up, {name} ran out of credits{role_suffix}, so I've switched over to {fb_clean} for now."
        else:
            spoken = f"Heads up, your {name} credits have run out{role_suffix}."
        if billing_url:
            spoken += f" I've opened the {name} billing page in your browser so you can top up."
        else:
            spoken += " Please top up your billing or switch providers in Settings."
    elif any(m in low for m in _RATE_LIMIT_MARKERS):
        kind = "rate_limit"
        if fb_clean:
            spoken = f"{name} hit a rate limit{role_suffix}, so I've switched over to {fb_clean} for now."
        else:
            spoken = f"{name} hit a rate limit{role_suffix}. Give it a moment or switch providers in Settings."
    elif any(m in low for m in _AUTH_MARKERS):
        kind = "auth_invalid"
        if fb_clean:
            spoken = f"{name} rejected the API key{role_suffix}, so I've fallen back to {fb_clean}."
        else:
            spoken = f"{name} rejected the API key{role_suffix}. Please check your key in Settings."
    elif fb_clean:
        kind = "fallback"
        spoken = f"{name} ran into a problem{role_suffix}, so I've switched over to {fb_clean} for now."
    else:
        kind = "error"
        cleaned = re.sub(r"https?://\S+", "", str(error_text or ""))
        cleaned = " ".join(cleaned.split()).strip(" .")
        if len(cleaned) > 160:
            cleaned = cleaned[:160].rsplit(" ", 1)[0].rstrip(" ,;:")
        spoken = f"{cleaned}." if cleaned else f"{name} ran into an error{role_suffix}."

    return ProviderIssueAlert(
        provider_key=key,
        provider_name=name,
        kind=kind,
        billing_url=billing_url,
        spoken_text=spoken,
        opened_browser=False,
    )


def notify_provider_issue(
    provider: str = "",
    error_text: str = "",
    *,
    role: str = "llm",
    fallback_to: str = "",
    speak_fn: Optional[Callable[[str], None]] = None,
    open_browser: Optional[bool] = None,
    browser_opener: Optional[Callable[[str], bool]] = None,
    cooldown_s: float = 60.0,
) -> ProviderIssueAlert:
    """Open the provider's billing/spend URL on credit depletion (with cooldown) and speak a humanized alert."""
    alert = classify_provider_issue(provider, error_text, role=role, fallback_to=fallback_to)
    now = time.monotonic()

    should_open = (
        (alert.kind == "billing_depleted" and bool(alert.billing_url))
        if open_browser is None
        else (bool(open_browser) and bool(alert.billing_url))
    )
    # Never pop open real browser tabs during automated pytest runs unless an explicit mock opener is injected
    if should_open and browser_opener is None and os.environ.get("PYTEST_CURRENT_TEST"):
        should_open = False

    opened = False
    if should_open:
        with _COOLDOWN_LOCK:
            last_t = _LAST_BROWSER_OPEN.get(alert.provider_key or alert.billing_url, 0.0)
            if (now - last_t) >= max(0.0, float(cooldown_s)):
                _LAST_BROWSER_OPEN[alert.provider_key or alert.billing_url] = now
                do_open = True
            else:
                do_open = False
        if do_open:
            opener = browser_opener or webbrowser.open
            try:
                opened = bool(opener(alert.billing_url))
                logger.info("Opened provider billing URL for %s: %s", alert.provider_name, alert.billing_url)
            except Exception as exc:
                logger.debug("Could not open billing URL %s: %s", alert.billing_url, exc)

    if callable(speak_fn) and alert.spoken_text:
        speak_key = (alert.provider_key or "generic", alert.kind)
        with _COOLDOWN_LOCK:
            last_sp = _LAST_SPOKEN_ALERT.get(speak_key, 0.0)
            can_speak = (now - last_sp) >= min(15.0, max(0.0, float(cooldown_s)))
            if can_speak:
                _LAST_SPOKEN_ALERT[speak_key] = now
        if can_speak:
            try:
                speak_fn(alert.spoken_text)
            except Exception as exc:
                logger.debug("Provider spoken alert failed: %s", exc)

    return ProviderIssueAlert(
        provider_key=alert.provider_key,
        provider_name=alert.provider_name,
        kind=alert.kind,
        billing_url=alert.billing_url,
        spoken_text=alert.spoken_text,
        opened_browser=opened,
    )


def reset_provider_alert_cooldowns() -> None:
    """Test helper: clear per-provider browser and speech cooldown timers."""
    with _COOLDOWN_LOCK:
        _LAST_BROWSER_OPEN.clear()
        _LAST_SPOKEN_ALERT.clear()
