"""3-Tier Speculative Model Router with Billing Failover (Stage W4).

- Tier 0 (Free, <100ms): deterministic local tools (codegraph, compression, lint, checks).
- Tier 1 (Local / Fast): triage, mechanical edits, first-pass diagnosis, reply drafting.
- Tier 2 (Frontier — Earned Only): escalates automatically only on Tier 1 failure or
  explicit high-risk/architectural scope, with automatic T3 billing-wall failover.
"""

from __future__ import annotations

import re
from typing import Any

from distr.core.workflow.billing_guard import resolve_billing_failover

TIER0_TASK_KINDS = frozenset({"codegraph", "compress", "lint", "verify_static", "route_skills"})
TIER1_TASK_KINDS = frozenset({"triage", "mechanical_edit", "first_pass_diagnosis", "reply_draft"})

_HIGH_RISK_CODE_RE = re.compile(
    r"\b(?:migration|schema|auth|oauth|payment|payfast|stripe|billing|security|encrypt|"
    r"keychain|production\s+deploy|database\s+drop|architecture\s+rewrite|cross-service)\b",
    re.I,
)

_FRONTIER_MODEL_RE = re.compile(
    r"(?:claude[-_ ]?(?:3|4|opus|sonnet)|gpt[-_ ]?(?:4o|4\.1|5)\b|(?:\bo1\b|\bo3\b)|gemini[-_ ]?2\.5[-_ ]?pro)",
    re.I,
)
_CHEAP_MODEL_RE = re.compile(
    r"(?:mini|nano|flash|haiku|deepseek|qwen|llama|mistral|gemma|muse|glimmer|local)",
    re.I,
)
_LOCAL_PROVIDERS = frozenset({"ollama", "lmstudio", "local", "vllm", "mlx", "llamacpp"})


def is_frontier_external_model(model_cfg: dict[str, Any] | None) -> bool:
    """Return True if a model config points to an expensive external frontier model."""
    if not isinstance(model_cfg, dict):
        return False
    provider = str(model_cfg.get("provider") or "").strip().lower()
    model = str(model_cfg.get("model") or "").strip()
    if provider in _LOCAL_PROVIDERS:
        return False
    if _CHEAP_MODEL_RE.search(model):
        return False
    return bool(_FRONTIER_MODEL_RE.search(model))


def enforce_tier1_boundary(
    model_cfg: dict[str, Any] | None,
    *,
    fallback_local: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Guarantee Tier 1 never silently executes on an expensive external frontier model."""
    candidate = model_cfg or {"provider": "ollama", "model": "local-default"}
    if is_frontier_external_model(candidate):
        safe = fallback_local or {"provider": "ollama", "model": "local-default"}
        return safe, True
    return candidate, False


def score_coding_complexity(
    *,
    prompt: str = "",
    file_count: int = 0,
    blast_radius_symbols: int = 0,
    audit_only: bool = False,
) -> dict[str, Any]:
    """Score a coding task's complexity (0-100) to route between cheap/local Tier 1 and frontier Tier 2."""
    text = str(prompt or "")
    score = 10
    reasons: list[str] = []

    if audit_only:
        return {
            "score": 15,
            "band": "low",
            "high_risk": False,
            "recommended_tier": 1,
            "reasons": ["audit_only_read_sandbox"],
        }

    if file_count >= 6:
        score += 35
        reasons.append(f"multi_file:{file_count}")
    elif file_count >= 3:
        score += 15
        reasons.append(f"moderate_files:{file_count}")

    if blast_radius_symbols >= 25:
        score += 30
        reasons.append(f"high_blast_radius:{blast_radius_symbols}")
    elif blast_radius_symbols >= 10:
        score += 15
        reasons.append(f"moderate_blast_radius:{blast_radius_symbols}")

    risk_hits = sorted({m.group(0).lower() for m in _HIGH_RISK_CODE_RE.finditer(text)})
    if risk_hits:
        score += 35
        reasons.append(f"risk_keywords:{','.join(risk_hits[:4])}")

    score = min(100, score)
    high_risk = score >= 60 or bool(risk_hits and file_count >= 3)
    band = "high" if high_risk else ("medium" if score >= 35 else "low")
    return {
        "score": score,
        "band": band,
        "high_risk": high_risk,
        "recommended_tier": 2 if high_risk else 1,
        "reasons": reasons or ["routine_scoped_change"],
    }


def select_execution_tier(
    *,
    task_kind: str,
    high_risk: bool = False,
    tier1_failed: bool = False,
    prompt: str = "",
    file_count: int = 0,
    blast_radius_symbols: int = 0,
    audit_only: bool = False,
    local_model: dict[str, Any] | None = None,
    frontier_model: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Select the cheapest capable execution tier (0, 1, or 2) with coding complexity scoring."""
    kind = str(task_kind or "").strip().lower()
    if kind in TIER0_TASK_KINDS and not high_risk:
        return {
            "tier": 0,
            "mode": "local_deterministic",
            "model": None,
            "complexity": {"score": 0, "band": "trivial", "high_risk": False, "reasons": ["deterministic"]},
            "reason": "deterministic_local_tool",
        }

    complexity = score_coding_complexity(
        prompt=prompt,
        file_count=file_count,
        blast_radius_symbols=blast_radius_symbols,
        audit_only=audit_only,
    )
    effective_high_risk = bool(high_risk or complexity["high_risk"])

    if effective_high_risk or tier1_failed:
        return {
            "tier": 2,
            "mode": "frontier_escalated",
            "model": frontier_model or {"provider": "cloud", "model": "frontier-default"},
            "complexity": complexity,
            "reason": "tier1_verification_failed" if tier1_failed else "high_risk_scope",
        }

    safe_tier1_model, downgraded = enforce_tier1_boundary(local_model)
    return {
        "tier": 1,
        "mode": "local_or_fast",
        "model": safe_tier1_model,
        "complexity": complexity,
        "tier1_boundary_downgraded": downgraded,
        "reason": "tier1_frontier_downgraded_to_safe" if downgraded else "routine_tier1_execution",
    }


def route_on_provider_error(
    error_text: str,
    *,
    failed_provider: str,
    fallback_candidates: list[dict[str, Any]],
    allow_fallback: bool = True,
) -> dict[str, Any]:
    """Delegate billing-wall failures cleanly to T3 failover without killing the work item."""
    return resolve_billing_failover(
        error_text,
        failed_provider=failed_provider,
        candidates=fallback_candidates,
        allow_fallback=allow_fallback,
    )
