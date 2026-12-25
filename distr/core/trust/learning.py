"""Outcome-based routing from real chunk completion telemetry.

The router keeps the deterministic tier default from ``chunk_routing`` unless
there is enough measured history (minimum samples) for the project/complexity
to justify promoting or demoting a tier. This is deliberately conservative and
explainable; every decision records its reason and sample counts.
"""
from __future__ import annotations

import os
from typing import Any

DEFAULT_MIN_SAMPLES = 2
TIER_ORDER = ("low", "medium", "high")
PROMOTE_GAIN = 0.15


def outcome_routing_enabled() -> bool:
    env = os.environ.get("DECISIONS_OUTCOME_ROUTING", "").strip().lower()
    if env in {"1", "true", "yes", "on"}:
        return True
    if env in {"0", "false", "no", "off"}:
        return False
    try:
        from distr.core.trust.runtime_snapshot import settings_snapshot

        return bool(settings_snapshot().get("outcome_routing_enabled", True))
    except Exception:
        return True


def outcome_stats(*, project_id: int | None = None, min_samples: int = DEFAULT_MIN_SAMPLES) -> dict[str, Any]:
    """Aggregate measured chunk outcomes by tier/model for one project (or all)."""
    try:
        from distr.core.workflow import queue_metrics

        if not queue_metrics._enabled():
            return {"available": False, "rows": 0, "by_tier": {}, "by_model": {}}
        events = queue_metrics.load_events(limit=20000)
    except Exception:
        return {"available": False, "rows": 0, "by_tier": {}, "by_model": {}}
    chunks = [row for row in events if row.get("event") == "chunk_completed"]
    if project_id is not None:
        chunks = [row for row in chunks if str(row.get("project_id") or "") == str(project_id)]
    tiers: dict[str, list[dict[str, Any]]] = {}
    models: dict[str, list[dict[str, Any]]] = {}
    for row in chunks:
        tier = str(row.get("tier") or "unknown")
        tiers.setdefault(tier, []).append(row)
        model = str(row.get("model") or "")
        if model:
            models.setdefault(model, []).append(row)

    def summarize(group: list[dict[str, Any]]) -> dict[str, Any]:
        total = len(group)
        passed = sum(1 for row in group if row.get("passed") is True)
        durations = [float(row["duration_seconds"]) for row in group if isinstance(row.get("duration_seconds"), (int, float))]
        return {
            "attempts": total,
            "passed": passed,
            "pass_rate": round(passed / total, 4) if total else 0.0,
            "avg_duration_seconds": round(sum(durations) / len(durations), 3) if durations else 0.0,
            "eligible": total >= max(1, int(min_samples)),
        }

    return {
        "available": True,
        "rows": len(chunks),
        "min_samples": int(min_samples),
        "by_tier": {tier: summarize(rows) for tier, rows in sorted(tiers.items())},
        "by_model": {model: summarize(rows) for model, rows in sorted(models.items())},
    }


def choose_tier_from_outcomes(
    default_tier: str,
    *,
    project_id: int | None = None,
    complexity: str = "",
    risk: str = "",
    min_samples: int = DEFAULT_MIN_SAMPLES,
) -> dict[str, Any]:
    """Return the outcome-calibrated tier plus an explainable decision."""
    default = str(default_tier or "medium").lower()
    if default not in TIER_ORDER:
        default = "medium"
    if not outcome_routing_enabled():
        return {"tier": default, "overridden": False, "reason": "outcome_routing_disabled", "stats": {}}
    stats = outcome_stats(project_id=project_id, min_samples=min_samples)
    by_tier = stats.get("by_tier") or {}
    default_stats = by_tier.get(default) or {}
    if not stats.get("available"):
        return {"tier": default, "overridden": False, "reason": "telemetry_unavailable", "stats": stats}
    if default_stats.get("eligible") and float(default_stats.get("pass_rate") or 0.0) >= 0.75:
        return {
            "tier": default, "overridden": False,
            "reason": f"default tier {default} is passing ({default_stats.get('passed')}/{default_stats.get('attempts')})",
            "stats": stats,
        }
    default_rate = float(default_stats.get("pass_rate") or 0.0) if default_stats.get("eligible") else None
    risk_key = str(risk or "").lower()
    index = TIER_ORDER.index(default)
    # Prefer a higher tier when the default is weak/failing and a higher tier is measured.
    for candidate in TIER_ORDER[index + 1:]:
        row = by_tier.get(candidate) or {}
        if not row.get("eligible"):
            continue
        rate = float(row.get("pass_rate") or 0.0)
        if default_rate is None:
            continue
        if rate >= max(0.75, default_rate + PROMOTE_GAIN):
            return {
                "tier": candidate, "overridden": True,
                "reason": (
                    f"outcome promotion from {default} ({default_rate:.2f}) to {candidate} ({rate:.2f})"
                ),
                "stats": stats,
            }
    # Downgrade only low-risk work with measured high success on a lower tier.
    if risk_key in {"low", ""}:
        for candidate in reversed(TIER_ORDER[:index]):
            row = by_tier.get(candidate) or {}
            if not row.get("eligible"):
                continue
            rate = float(row.get("pass_rate") or 0.0)
            if (default_rate is None or default_rate < 0.5) and rate >= 0.9:
                return {
                    "tier": candidate, "overridden": True,
                    "reason": f"outcome demotion for low-risk work from {default} to {candidate} ({rate:.2f})",
                    "stats": stats,
                }
    return {"tier": default, "overridden": False, "reason": "insufficient_measured_advantage", "stats": stats}


def record_routing_decision(work_item: dict[str, Any], chunk: dict[str, Any], decision: dict[str, Any], *, default_tier: str) -> None:
    if not isinstance(decision, dict) or not decision.get("overridden"):
        return
    try:
        from distr.core.workflow.queue_metrics import record_event

        record_event(
            "outcome_routing_decision",
            work_item_id=(work_item or {}).get("id"),
            chunk_id=(chunk or {}).get("id"),
            default_tier=default_tier,
            selected_tier=decision.get("tier"),
            reason=str(decision.get("reason") or "")[:300],
            project_id=(work_item or {}).get("project_id"),
        )
    except Exception:
        pass
