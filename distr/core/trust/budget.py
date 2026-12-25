"""Per-WorkItem budget ledger built on real cost inputs.

WorkItem ``budget`` may set ``max_cost_usd`` and ``max_repair_attempts``. Spend
and reservations are stored on the WorkItem and mirrored to telemetry; a cap
of 0/absent means unlimited for legacy work.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _as_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return number


def _ensure_state(work_item: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(work_item, dict):
        return {"max_cost_usd": None, "spent_usd": 0.0, "reserved_usd": 0.0, "entries": []}
    budget = work_item.get("budget") if isinstance(work_item.get("budget"), dict) else {}
    state = work_item.get("budget_state") if isinstance(work_item.get("budget_state"), dict) else {}
    max_cost = _as_float(budget.get("max_cost_usd", state.get("max_cost_usd")))
    if max_cost == 0:
        max_cost = None
    return {
        "max_cost_usd": max_cost,
        "spent_usd": round(max(0.0, float(state.get("spent_usd") or work_item.get("spent_usd") or 0.0)), 6),
        "reserved_usd": round(max(0.0, float(state.get("reserved_usd") or 0.0)), 6),
        "entries": list(state.get("entries") or []),
    }


def _persist(work_item: dict[str, Any], state: dict[str, Any]) -> None:
    if not isinstance(work_item, dict):
        return
    state["entries"] = state["entries"][-100:]
    work_item["budget_state"] = state
    work_item["spent_usd"] = round(float(state.get("spent_usd") or 0.0), 6)


def budget_status(work_item: dict[str, Any]) -> dict[str, Any]:
    state = _ensure_state(work_item)
    max_cost = state["max_cost_usd"]
    spent = float(state["spent_usd"])
    reserved = float(state["reserved_usd"])
    remaining = None if max_cost is None else round(max(0.0, max_cost - spent - reserved), 6)
    return {
        "max_cost_usd": max_cost,
        "spent_usd": round(spent, 6),
        "reserved_usd": round(reserved, 6),
        "remaining_usd": remaining,
        "exhausted": bool(max_cost is not None and remaining is not None and remaining <= 0),
        "entries": len(state["entries"]),
    }


def can_afford(work_item: dict[str, Any], amount_usd: float = 0.0) -> bool:
    status = budget_status(work_item)
    if status["max_cost_usd"] is None:
        return True
    amount = max(0.0, float(amount_usd or 0.0))
    remaining = float(status["remaining_usd"] or 0.0)
    if amount == 0.0:
        return remaining > 0.0
    return amount <= remaining + 1e-9


def reserve_budget(work_item: dict[str, Any], amount_usd: float, *, reason: str = "") -> dict[str, Any]:
    amount = max(0.0, float(amount_usd or 0.0))
    if not can_afford(work_item, amount):
        return {"reserved": False, "reason": "budget_exhausted", "status": budget_status(work_item)}
    state = _ensure_state(work_item)
    state["reserved_usd"] = round(float(state["reserved_usd"]) + amount, 6)
    _persist(work_item, state)
    return {"reserved": True, "amount_usd": amount, "reason": reason, "status": budget_status(work_item)}


def commit_budget(
    work_item: dict[str, Any],
    amount_usd: float,
    *,
    reason: str = "",
    source: str = "",
    release_reserved: bool = False,
) -> dict[str, Any]:
    amount = max(0.0, float(amount_usd or 0.0))
    state = _ensure_state(work_item)
    if release_reserved:
        state["reserved_usd"] = round(max(0.0, float(state["reserved_usd"]) - amount), 6)
    state["spent_usd"] = round(float(state["spent_usd"]) + amount, 6)
    state["entries"].append({
        "at": _now_iso(), "amount_usd": amount, "reason": str(reason or "")[:120],
        "source": str(source or "")[:80],
    })
    _persist(work_item, state)
    try:
        from distr.core.workflow.queue_metrics import record_event

        record_event(
            "cost",
            work_item_id=work_item.get("id"), cost_usd=amount,
            reason=str(reason or ""), source=str(source or ""),
        )
    except Exception:
        pass
    return budget_status(work_item)


def release_budget(work_item: dict[str, Any], amount_usd: float) -> dict[str, Any]:
    amount = max(0.0, float(amount_usd or 0.0))
    state = _ensure_state(work_item)
    state["reserved_usd"] = round(max(0.0, float(state["reserved_usd"]) - amount), 6)
    _persist(work_item, state)
    return budget_status(work_item)


def record_work_item_cost(work_item: dict[str, Any], amount_usd: float, *, reason: str = "", source: str = "") -> dict[str, Any]:
    return commit_budget(work_item, amount_usd, reason=reason, source=source)
