"""Per-chunk capability-aware routing over the project's configured tiers.

Chunks are routed independently: light/standard low-risk chunks use the low or
medium configured CLI route, heavy/critical or high-risk chunks use the high
route. A thread's manual model pin still overrides this in the harness.
"""
from __future__ import annotations

from typing import Any

TIER_BY_COMPLEXITY = {
    "light": "low",
    "standard": "medium",
    "medium": "medium",
    "heavy": "high",
    "critical": "high",
    "low": "low",
    "high": "high",
}


def route_tier_for_chunk(work_item: dict[str, Any], chunk: dict[str, Any]) -> str:
    complexity = str(chunk.get("complexity") or work_item.get("complexity") or "standard").strip().lower()
    tier = TIER_BY_COMPLEXITY.get(complexity, "medium")
    risk = str(chunk.get("risk") or work_item.get("risk") or "low").strip().lower()
    if risk == "high":
        tier = "high"
    return tier


def chunk_route_assessment(
    work_item: dict[str, Any],
    chunk: dict[str, Any],
    *,
    settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the routing assessment passed to the harness for one chunk."""
    from distr.core.kanban.ticket_policy import resolve_ticket_cli_route
    from distr.core.settings import load_settings_from_db

    settings = settings if settings is not None else (load_settings_from_db() or {})
    default_tier = route_tier_for_chunk(work_item, chunk)
    tier = default_tier
    outcome_decision = None
    try:
        from distr.core.trust.learning import choose_tier_from_outcomes, record_routing_decision

        outcome_decision = choose_tier_from_outcomes(
            default_tier,
            project_id=work_item.get("project_id"),
            complexity=str(chunk.get("complexity") or work_item.get("complexity") or ""),
            risk=str(chunk.get("risk") or work_item.get("risk") or ""),
        )
        tier = str(outcome_decision.get("tier") or default_tier)
        record_routing_decision(work_item, chunk, outcome_decision, default_tier=default_tier)
    except Exception:
        outcome_decision = None
        tier = default_tier
    route = resolve_ticket_cli_route(None, tier, settings=settings)
    route = {key: value for key, value in route.items() if key != "complexity"}
    title = str(chunk.get("title") or chunk.get("goal") or "chunk").strip()[:120]
    complexity = str(chunk.get("complexity") or work_item.get("complexity") or "standard").strip().lower()
    risk = str(chunk.get("risk") or work_item.get("risk") or "low").strip().lower()
    return {
        "source": "chunk_router",
        "complexity": tier,
        "route": route,
        "adaptive_model_routing": tier == "high",
        "decision_engine": "chunk_outcome" if outcome_decision and outcome_decision.get("overridden") else "chunk_complexity",
        "reason": (
            str(outcome_decision.get("reason") or "")
            if outcome_decision and outcome_decision.get("overridden")
            else f"Chunk '{title}' is {complexity}/{risk} → {tier} route."
        ),
        **(
            {"outcome_routing": {
                "default_tier": default_tier,
                "selected_tier": tier,
                "overridden": bool(outcome_decision.get("overridden")),
                "reason": str(outcome_decision.get("reason") or ""),
            }}
            if outcome_decision is not None else {}
        ),
    }


def record_chunk_route(
    work_item: dict[str, Any],
    chunk_id: str,
    route_receipt: dict[str, Any] | None = None,
    *,
    assessment: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Persist the selected route on the chunk for outcome learning/audit."""
    from distr.core.workflow.chunk_scheduler import find_chunk

    chunk = find_chunk(work_item, chunk_id)
    if chunk is None:
        return None
    receipt = route_receipt if isinstance(route_receipt, dict) else {}
    selected = receipt.get("selected") if isinstance(receipt.get("selected"), dict) else {}
    if not selected and isinstance(assessment, dict) and isinstance(assessment.get("route"), dict):
        route = assessment["route"]
        selected = {
            key: route.get(key)
            for key in ("backend", "provider", "model_provider", "model")
            if route.get(key) not in (None, "")
        }
        if selected.get("model_provider") and "provider" not in selected:
            selected["provider"] = selected.pop("model_provider")
    chunk["route"] = {
        "tier": str((assessment or {}).get("complexity") or receipt.get("complexity") or ""),
        "selected": dict(selected),
        "decision_engine": str(receipt.get("decision_engine") or (assessment or {}).get("decision_engine") or ""),
        "reason": str(receipt.get("decision_reason") or (assessment or {}).get("reason") or ""),
        "source": str((assessment or {}).get("source") or "chunk_router"),
    }
    return chunk["route"]
