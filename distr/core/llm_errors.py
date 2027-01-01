"""User-facing formatting for model/provider failures."""

from __future__ import annotations

import re


_SECRET_RE = re.compile(r"\b(?:sk|sk-proj|or|gsk|AIza)[A-Za-z0-9_\-]{12,}\b")


def redact_model_error_text(text: str) -> str:
    """Remove obvious API-key shaped strings before showing provider errors."""
    return _SECRET_RE.sub("[redacted-key]", text or "")


def extract_provider_error_message(exc: BaseException | str) -> str:
    """Pull the useful provider message out of SDK exceptions.

    OpenAI-compatible SDK exceptions often stringify as:
    "Error code: 404 - {'error': {'message': '...'}}".
    This keeps the part a human can act on.
    """
    raw = redact_model_error_text(str(exc or "")).strip()
    if not raw:
        return "Unknown model error"

    for pattern in (
        r"'message'\s*:\s*'([^']+)'",
        r'"message"\s*:\s*"([^"]+)"',
        r"message=([^,}]+)",
    ):
        match = re.search(pattern, raw)
        if match and match.group(1).strip():
            return match.group(1).strip()

    return raw


def classify_provider_quota_error(exc: BaseException | str) -> dict[str, object]:
    """Classify provider billing/quota/auth errors (ported from nod/src/shared/model-quota.ts, Apache-2.0).

    Separates depleted credits (HTTP 402 -> pause Development dispatch, do not burn H1 retries)
    from temporary rate limits (HTTP 429 -> backoff) and sign-in errors (HTTP 401).
    """
    raw = str(exc or "").strip()
    low = raw.lower()
    status = getattr(exc, "status_code", None)

    is_402 = (
        status == 402
        or bool(re.search(r"\b(?:http|status(?:\s+code)?)\s*[:=]?\s*402\b", low))
        or any(
            marker in low
            for marker in (
                "payment required",
                "insufficient credits",
                "requires more credits",
                "out of credits",
                "credits are depleted",
                "openrouter 402",
            )
        )
    )
    if is_402:
        return {
            "kind": "credits_depleted",
            "pause_queue": True,
            "retryable": False,
            "message": "Provider credits depleted (HTTP 402). Development queue paused; top up credits before resuming.",
        }

    if status == 401 or any(
        marker in low for marker in ("http 401", "unauthorized", "invalid_api_key", "invalid api key", "authentication_error")
    ):
        return {
            "kind": "sign_in",
            "pause_queue": False,
            "retryable": False,
            "message": "Provider authentication failed (HTTP 401). Check the API key in Settings -> LLMs.",
        }

    if "daily" in low and ("quota" in low or "limit" in low):
        return {
            "kind": "daily_quota",
            "pause_queue": True,
            "retryable": False,
            "message": "Provider daily quota reached. Pause dispatch until the quota resets.",
        }

    if status == 429 or any(
        marker in low for marker in ("http 429", "too many requests", "rate limit", "rate_limit", "resource_exhausted")
    ):
        return {
            "kind": "rate_limit",
            "pause_queue": False,
            "retryable": True,
            "message": "Provider rate limit hit (HTTP 429). Back off temporarily before retrying.",
        }

    return {
        "kind": "other",
        "pause_queue": False,
        "retryable": True,
        "message": extract_provider_error_message(raw),
    }


def classify_model_error(exc: BaseException | str) -> str:
    text = str(exc or "").lower()
    status = getattr(exc, "status_code", None)
    if status == 401 or "401" in text or "unauthorized" in text or "invalid api key" in text:
        return "authentication"
    if status == 402 or "402" in text or "insufficient_quota" in text or "exceeded your current quota" in text or "billing" in text or "payment required" in text or "insufficient credit" in text or "out of credit" in text or "no credits" in text:
        return "quota"
    if status == 404 or "not found" in text or "no endpoints found" in text or "no longer available" in text:
        return "model_unavailable"
    if status == 429 or "429" in text or "rate_limit" in text or "rate-limited" in text:
        return "rate_limit"
    if "unsupported" in text or "does not support" in text or "not support" in text:
        return "unsupported_model"
    if "timeout" in text or "timed out" in text:
        return "timeout"
    if "connection" in text or "connect" in text:
        return "connection"
    return "model_error"


def format_model_error(
    exc: BaseException | str,
    *,
    provider: str = "",
    model: str = "",
    operation: str = "generate a response",
) -> str:
    """Return a concise message suitable for chat, TTS, modals, and workflows."""
    message = extract_provider_error_message(exc)
    kind = classify_model_error(exc)
    provider_text = provider or "configured provider"
    model_text = model or "configured model"

    if kind == "authentication":
        lead = "Model authentication failed"
        fix = "Check the API key in Settings -> LLMs / Third Party."
    elif kind == "quota":
        lead = "Model quota or billing failed"
        fix = "Check billing/tier limits or switch provider/model in Settings -> LLMs."
    elif kind == "rate_limit":
        lead = "Model rate limit hit"
        fix = "Wait and retry, or switch provider/model in Settings -> LLMs."
    elif kind == "model_unavailable":
        lead = "Model is unavailable or not supported"
        fix = "Choose a supported model in Settings -> LLMs."
    elif kind == "unsupported_model":
        lead = "Model does not support this request"
        fix = "Choose a different model for this task in Settings -> LLMs."
    elif kind == "timeout":
        lead = "Model request timed out"
        fix = "Retry, or switch to a faster/available provider in Settings -> LLMs."
    elif kind == "connection":
        lead = "Model provider connection failed"
        fix = "Check the provider service/network or switch provider in Settings -> LLMs."
    else:
        lead = "Model request failed"
        fix = "Check the model/provider settings or switch model in Settings -> LLMs."

    return (
        f"{lead} while trying to {operation}. "
        f"Provider: {provider_text}. Model: {model_text}. "
        f"Error: {_humanize_provider_message(message)}. {fix}"
    )


def _humanize_provider_message(message: str) -> str:
    """Collapse provider error text and drop links/secret noise for humans."""
    text = re.sub(r"https?://\S+", "", str(message or ""))
    text = re.sub(r"\s+at\s*\.", ".", text)
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"\s+(?:at|from|via|see)\s*$", "", text, flags=re.IGNORECASE)
    text = text.strip(" .")
    if not text:
        return "no further detail was provided"
    if len(text) > 200:
        text = text[:197].rstrip() + "..."
    return text


_TTS_ERROR_MESSAGES = {
    "authentication": "That model API key is not working. Check settings.",
    "quota": "That model is out of quota. Check billing or switch models in settings.",
    "rate_limit": "I hit a rate limit on that model. Wait a moment, or switch models in settings.",
    "model_unavailable": "That model is not available right now. Try another one in settings.",
    "unsupported_model": "That model does not support this request. Try a different model.",
    "timeout": "The model took too long to respond. Try again or switch models.",
    "connection": "I could not reach the model provider. Check the connection or switch provider.",
    "model_error": "Something went wrong with the model. Try again or switch models in settings.",
}


def format_model_error_for_tts(
    exc: BaseException | str,
    *,
    provider: str = "",
    model: str = "",
    operation: str = "generate a response",
) -> str:
    """Short spoken line for voice mode — not the full technical chat message."""
    kind = classify_model_error(exc)
    return _TTS_ERROR_MESSAGES.get(kind, _TTS_ERROR_MESSAGES["model_error"])


def is_formatted_model_error_message(text: str) -> bool:
    """True when text matches ``format_model_error`` chat output (not for TTS)."""
    t = (text or "").strip()
    if not t:
        return False
    return (
        "Provider:" in t
        and "Model:" in t
        and "Error:" in t
        and "Settings -> LLMs" in t
        and " while trying to " in t
    )


class LLMModelError(RuntimeError):
    """Exception wrapper that preserves provider/model context for callers."""

    def __init__(
        self,
        exc: BaseException | str,
        *,
        provider: str = "",
        model: str = "",
        operation: str = "generate a response",
    ):
        self.original = exc
        self.provider = provider
        self.model = model
        self.operation = operation
        super().__init__(format_model_error(exc, provider=provider, model=model, operation=operation))

