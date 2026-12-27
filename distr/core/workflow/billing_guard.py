"""Pre-Flight Credit Guard & Automatic Model Failover (Phase T3).

Applies universally to every model-backed run across DecisionsAI:
- Accurately detects provider billing/credit-limit walls (never misclassifying
  them as code or repository bugs).
- Automatically fails over to the next available backup provider or local model
  when fallback is permitted; otherwise pauses cleanly in `waiting_on_billing`
  with one actionable alert.
"""

from __future__ import annotations

import re
from typing import Any

_BILLING_WALL_RE = re.compile(
    r"(?i)(credit balance is too low|insufficient credits|insufficient_quota|"
    r"requires more credits|openrouter_credits|payment required|"
    r"(?:http|status)\s*402|(?:^|\s)402\s*:|\"code\"\s*:\s*402|"
    r"billing.*limit|exceeded your current quota|"
    r"can only afford \d+(?:\s+tokens)?|out of credits|not enough credits)"
)


def is_billing_wall_error(error_text: str) -> bool:
    """Return True if an error message indicates a provider billing or credit limit."""
    return bool(_BILLING_WALL_RE.search(str(error_text or "")))


def resolve_billing_failover(
    error_text: str,
    *,
    failed_provider: str,
    candidates: list[dict[str, Any]],
    allow_fallback: bool = True,
) -> dict[str, Any]:
    """Choose next fallback model on a billing wall, or pause cleanly in waiting_on_billing."""
    if not is_billing_wall_error(error_text):
        return {
            "is_billing_wall": False,
            "action": "standard_error",
            "next_candidate": None,
            "target_state": "failed",
            "alert": None,
        }

    failed_norm = str(failed_provider or "").strip().lower()
    if allow_fallback:
        for cand in candidates:
            prov = str(cand.get("provider") or "").strip().lower()
            if prov and prov != failed_norm:
                return {
                    "is_billing_wall": True,
                    "action": "failover",
                    "next_candidate": cand,
                    "target_state": "running",
                    "alert": (
                        f"Provider {failed_provider!r} hit a credit limit; "
                        f"failing over automatically to {cand.get('provider')}/{cand.get('model')}."
                    ),
                }

    return {
        "is_billing_wall": True,
        "action": "pause_waiting_billing",
        "next_candidate": None,
        "target_state": "waiting_on_billing",
        "alert": (
            f"Provider {failed_provider!r} hit a credit limit and no fallback model is available. "
            "Top up account credits or enable a local/backup model to resume."
        ),
    }
