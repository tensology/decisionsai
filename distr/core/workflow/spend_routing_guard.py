"""H9: Development workflow spend and model routing guard + OpenRouter 402 pause."""
from __future__ import annotations

import json
import logging
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_DEV_FLASH_PROVIDER = "openrouter"
DEFAULT_DEV_FLASH_MODEL = "deepseek/deepseek-v4.1-flash-1214"
ALLOWED_DEV_WORKFLOW_MODEL_TOKENS = (
    "deepseek-v4.1-flash",
    "gemini-4-neon",
    "gemini-neon",
)


def is_local_qwen_model(provider: str | None, model: str | None) -> bool:
    """Return True if a route targets a local Ollama/Qwen model disallowed in Development."""
    p = str(provider or "").strip().lower()
    m = str(model or "").strip().lower()
    if "qwen" in m and p in {"", "ollama", "local", "lmstudio"}:
        return True
    if p == "ollama" and m.startswith("qwen"):
        return True
    return False


def enforce_dev_workflow_model(
    provider: str | None,
    model: str | None,
    *,
    allow_override: bool = False,
) -> tuple[str, str]:
    """Lock Development workflows to Flash and Gemini Neon (never local qwen)."""
    p = str(provider or "").strip()
    m = str(model or "").strip()
    if is_local_qwen_model(p, m):
        logger.warning(
            "H9 routing guard: blocked local qwen route (%s/%s); routing to %s/%s.",
            p,
            m,
            DEFAULT_DEV_FLASH_PROVIDER,
            DEFAULT_DEV_FLASH_MODEL,
        )
        return DEFAULT_DEV_FLASH_PROVIDER, DEFAULT_DEV_FLASH_MODEL
    if allow_override and m:
        return p or DEFAULT_DEV_FLASH_PROVIDER, m
    ml = m.lower()
    if any(tok in ml for tok in ALLOWED_DEV_WORKFLOW_MODEL_TOKENS):
        return p or DEFAULT_DEV_FLASH_PROVIDER, m
    return DEFAULT_DEV_FLASH_PROVIDER, DEFAULT_DEV_FLASH_MODEL


def is_openrouter_payment_required(error: Any) -> bool:
    """Return True when an error represents HTTP 402 Payment Required / insufficient credits."""
    status_code = getattr(error, "status_code", None)
    if status_code == 402:
        return True
    text = str(error or "").lower()
    return any(
        needle in text
        for needle in (
            "402 payment required",
            "http 402",
            "status_code=402",
            "status code 402",
            "insufficient credits",
            "requires more credits",
            "openrouter 402",
        )
    )


def pause_run_for_billing_error(db: Any, run: Any, error_text: str) -> dict[str, Any]:
    """Pause a workflow run cleanly on OpenRouter 402 with an explicit operator alert."""
    try:
        data = json.loads(run.run_data or "{}") or {}
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    alert = (
        "Workflow queue paused: OpenRouter returned 402 Payment Required (insufficient credits). "
        "Top up OpenRouter credits or switch to Gemini Neon, then resume this run."
    )
    data["waiting_kind"] = "billing_paused"
    data["waiting_prompt"] = alert
    data["billing_pause_reason"] = str(error_text or "")[:1000]
    data["queue_paused"] = True
    data["human_intervention_state"] = "needs_human_input"
    run.status = "waiting"
    run.run_data = json.dumps(data)
    db.flush()
    return {
        "paused": True,
        "waiting_kind": "billing_paused",
        "alert": alert,
        "run_id": int(run.id) if getattr(run, "id", None) is not None else None,
    }
