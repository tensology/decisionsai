"""Phase 3b: Complexity classification and provider-tier routing manifest.

Auto-classifies each compiled ticket contract as low / medium / high and maps
it to DecisionsAI's configured provider tiers while enforcing cost and budget
controls.
"""
from __future__ import annotations

from typing import Any

# Conservative default estimated cost per ticket execution (in micro-USD; 1 USD = 1_000_000)
DEFAULT_TIER_COST_MICROUSD: dict[str, int] = {
    "low": 15_000,      # $0.015 (local or fast mini model)
    "medium": 120_000,  # $0.12
    "high": 450_000,    # $0.45
}

DEFAULT_TIER_ROUTES: dict[str, dict[str, str]] = {
    "low": {"backend": "ollama", "model": "muse-glimmer", "model_provider": "local"},
    "medium": {"backend": "codex", "model": "auto", "model_provider": "openai"},
    "high": {"backend": "codex", "model": "gpt-5.3-codex", "model_provider": "openai"},
}

SENSITIVE_KEYWORDS = (
    "auth",
    "oauth",
    "jwt",
    "rbac",
    "permission",
    "security",
    "payment",
    "stripe",
    "billing",
    "invoice",
    "migration",
    "secret",
    "token",
    "webhook",
)


def classify_ticket_complexity(contract: dict[str, Any]) -> tuple[str, list[str], float]:
    """Classify a ticket contract into ``low | medium | high`` with rationale.

    Returns ``(complexity, reasons, numeric_score)``.
    """
    reasons: list[str] = []
    score = 0.0

    kind = str(contract.get("kind") or "page").lower()
    title = str(contract.get("title") or "")
    scope = contract.get("scope") or {}
    depends_on = list(contract.get("depends_on") or [])
    file_targets = list(contract.get("file_targets") or [])

    haystack = " ".join([
        title,
        str(scope.get("route") or ""),
        str(scope.get("behaviour") or ""),
        " ".join(file_targets),
    ]).lower()

    sensitive_hits = [kw for kw in SENSITIVE_KEYWORDS if kw in haystack]
    if sensitive_hits:
        score += 3.0
        reasons.append(f"Sensitive domain keywords: {', '.join(sensitive_hits[:3])}")

    if scope.get("auth"):
        score += 1.5
        reasons.append("Requires authentication / access control")

    if kind == "foundation":
        score += 1.5
        reasons.append("Foundation schema/data contract with downstream dependents")
    elif kind == "integration":
        score += 2.0
        reasons.append("External integration contract")

    element_count = int(scope.get("element_count") or 0)
    if element_count >= 10:
        score += 1.8
        reasons.append(f"High UI density ({element_count} elements)")
    elif element_count >= 5:
        score += 0.9
        reasons.append(f"Moderate UI surface ({element_count} elements)")

    if len(depends_on) >= 2:
        score += 1.0
        reasons.append(f"Cross-page dependencies ({len(depends_on)} upstream)")
    elif len(depends_on) == 1:
        score += 0.4

    if len(file_targets) >= 4:
        score += 1.0
        reasons.append(f"Touches {len(file_targets)} files")

    if score >= 3.0:
        level = "high"
    elif score >= 1.2:
        level = "medium"
    else:
        level = "low"
        if not reasons:
            reasons.append("Bounded self-contained page or scaffold")

    return level, reasons, round(score, 2)


def _route_from_settings(tier: str, settings_row: Any | None, *, prefer_local: bool) -> dict[str, Any]:
    """Read configured tier route from DecisionsAI Settings, with safe defaults."""
    base = dict(DEFAULT_TIER_ROUTES.get(tier, DEFAULT_TIER_ROUTES["medium"]))
    if settings_row is not None:
        backend = str(getattr(settings_row, f"project_cli_{tier}_backend", "") or "").strip()
        model = str(getattr(settings_row, f"project_cli_{tier}_model", "") or "").strip()
        provider = str(getattr(settings_row, f"project_cli_{tier}_model_provider", "") or "").strip()
        if backend:
            base["backend"] = backend
        if model:
            base["model"] = model
        if provider:
            base["model_provider"] = provider

    if tier == "low" and prefer_local and base["backend"] not in {"ollama", "local", "lmstudio"}:
        # Respect prefer_local budget preference for low-complexity scaffolds
        base["prefer_local_applied"] = True
        base["backend"] = "ollama"
        base["model"] = "muse-glimmer"
        base["model_provider"] = "local"

    base["tier"] = tier
    base["est_cost_microusd"] = (
        5_000 if base.get("model_provider") == "local" or base.get("backend") == "ollama"
        else DEFAULT_TIER_COST_MICROUSD.get(tier, 120_000)
    )
    return base


def build_routing_manifest(
    contracts: list[dict[str, Any]],
    *,
    budget: dict[str, Any] | None = None,
    settings_row: Any | None = None,
) -> dict[str, Any]:
    """Classify and route all contracts, enforcing configured cost and tier budgets."""
    cfg = {
        "max_cost_usd": 5.0,
        "max_high_tier_tickets": 4,
        "prefer_local": True,
        "review_opt_in": False,
    }
    if isinstance(budget, dict):
        cfg.update(budget)

    max_cost_microusd = int(float(cfg.get("max_cost_usd", 5.0)) * 1_000_000)
    max_high = int(cfg.get("max_high_tier_tickets", 4))
    prefer_local = bool(cfg.get("prefer_local", True))

    routes: list[dict[str, Any]] = []
    tier_counts = {"low": 0, "medium": 0, "high": 0}
    warnings: list[str] = []
    high_used = 0
    total_microusd = 0

    for contract in contracts:
        complexity, reasons, score = classify_ticket_complexity(contract)
        effective_tier = complexity
        downgraded = False

        is_sensitive = any("Sensitive domain" in r for r in reasons)
        if effective_tier == "high":
            if high_used >= max_high and not is_sensitive:
                effective_tier = "medium"
                downgraded = True
                warnings.append(
                    f"Downgraded non-sensitive contract '{contract['contract_key']}' from high to medium to respect max_high_tier_tickets={max_high}."
                )
            else:
                high_used += 1

        route = _route_from_settings(effective_tier, settings_row, prefer_local=prefer_local)
        est_cost = int(route["est_cost_microusd"])
        total_microusd += est_cost
        tier_counts[effective_tier] += 1

        route_entry = {
            "contract_key": contract["contract_key"],
            "title": contract["title"],
            "wave_index": contract["wave_index"],
            "classified_complexity": complexity,
            "assigned_tier": effective_tier,
            "downgraded_for_budget": downgraded,
            "score": score,
            "reasons": reasons,
            "backend": route["backend"],
            "model": route["model"],
            "model_provider": route["model_provider"],
            "est_cost_microusd": est_cost,
            "est_cost_usd": round(est_cost / 1_000_000, 4),
        }
        contract["complexity"] = effective_tier
        contract["routing"] = route_entry
        routes.append(route_entry)

    within_budget = total_microusd <= max_cost_microusd
    if not within_budget:
        warnings.append(
            f"Estimated plan cost (${total_microusd / 1_000_000:.2f}) exceeds budget cap (${max_cost_microusd / 1_000_000:.2f})."
        )

    return {
        "total_tickets": len(contracts),
        "tier_counts": tier_counts,
        "total_estimated_cost_microusd": total_microusd,
        "total_estimated_cost_usd": round(total_microusd / 1_000_000, 4),
        "budget_cap_usd": round(max_cost_microusd / 1_000_000, 4),
        "within_budget": within_budget,
        "prefer_local": prefer_local,
        "review_opt_in": bool(cfg.get("review_opt_in", False)),
        "warnings": warnings,
        "routes": routes,
    }
