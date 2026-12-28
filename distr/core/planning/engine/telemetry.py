"""Phase 7a: Telemetry, cost controls, and health diagnostics for the Planning Engine."""
from __future__ import annotations

import json
from typing import Any

from sqlalchemy.orm import Session as OrmSession

from distr.core.db import engine as default_engine, get_session
from distr.core.db.planning_engine import (
    PlanProjectSpec,
    PlanReviewFinding,
    PlanSwarmRun,
    PlanTicketContract,
    ensure_planning_engine_tables,
)


def get_engine_telemetry(workspace_id: int, *, session: OrmSession | None = None) -> dict[str, Any]:
    """Return structured performance, cost, budget, and health telemetry for a workspace."""
    def _read(db: OrmSession) -> dict[str, Any]:
        spec_row = (
            db.query(PlanProjectSpec)
            .filter(PlanProjectSpec.workspace_id == int(workspace_id))
            .first()
        )
        contracts = (
            db.query(PlanTicketContract)
            .filter(PlanTicketContract.workspace_id == int(workspace_id))
            .all()
        )
        runs = (
            db.query(PlanSwarmRun)
            .filter(PlanSwarmRun.workspace_id == int(workspace_id))
            .order_by(PlanSwarmRun.id.desc())
            .limit(20)
            .all()
        )
        findings = (
            db.query(PlanReviewFinding)
            .filter(PlanReviewFinding.workspace_id == int(workspace_id))
            .order_by(PlanReviewFinding.id.desc())
            .limit(50)
            .all()
        )

        budget = json.loads(spec_row.budget_json or "{}") if spec_row else {}
        spec_tel = json.loads(spec_row.telemetry_json or "{}") if spec_row else {}
        cap_usd = float(budget.get("max_cost_usd", 5.0))

        est_build_microusd = 0
        tier_counts = {"low": 0, "medium": 0, "high": 0}
        status_counts: dict[str, int] = {}
        for c in contracts:
            tier = c.complexity if c.complexity in tier_counts else "medium"
            tier_counts[tier] += 1
            status_counts[c.status] = status_counts.get(c.status, 0) + 1
            routing = json.loads(c.routing_json or "{}")
            est_build_microusd += int(routing.get("est_cost_microusd") or 0)

        actual_swarm_microusd = 0
        for r in runs:
            rtel = json.loads(r.telemetry_json or "{}")
            actual_swarm_microusd += int(rtel.get("actual_cost_microusd") or 0)

        review_microusd = sum(int(f.cost_microusd or 0) for f in findings)
        total_actual_microusd = actual_swarm_microusd + review_microusd

        return {
            "workspace_id": int(workspace_id),
            "initialized": spec_row is not None,
            "revision": int(spec_row.revision) if spec_row else 0,
            "performance": spec_tel,
            "contracts": {
                "total": len(contracts),
                "by_complexity": tier_counts,
                "by_status": status_counts,
            },
            "cost": {
                "budget_cap_usd": round(cap_usd, 4),
                "estimated_build_usd": round(est_build_microusd / 1_000_000, 4),
                "actual_swarm_usd": round(actual_swarm_microusd / 1_000_000, 4),
                "actual_review_usd": round(review_microusd / 1_000_000, 4),
                "total_actual_usd": round(total_actual_microusd / 1_000_000, 4),
                "within_budget": (total_actual_microusd / 1_000_000) <= cap_usd,
                "review_opt_in": bool(budget.get("review_opt_in", False)),
            },
            "swarm_runs": len(runs),
            "review_findings": {
                "total": len(findings),
                "passed": sum(1 for f in findings if f.verdict == "pass"),
                "needs_correction": sum(1 for f in findings if f.verdict == "needs_correction"),
                "correction_tickets_filed": sum(1 for f in findings if f.correction_ticket_id is not None),
            },
        }

    if session is not None:
        return _read(session)
    ensure_planning_engine_tables(default_engine)
    with get_session() as db:
        return _read(db)
