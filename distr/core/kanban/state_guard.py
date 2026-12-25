"""Atomic Proof-Gated Kanban State Machine Guard (Phase T2).

Applies universally to every Kanban board and ticket in DecisionsAI:
- Physically blocks any transition into QA / Review / Done / Complete unless the
  latest linked run status is strictly `completed`, no read-only violation occurred,
  and any attached closeout proof verdict passed.
- Audits boards for ghost cards sitting in QA/Complete without a completed run.
"""

from __future__ import annotations

from typing import Any

PROTECTED_FORWARD_LANES = {"qa", "review", "done", "complete", "completed", "shipped"}
NON_COMPLETE_RUN_STATUSES = {"cancelled", "canceled", "failed", "interrupted", "queued", "running", "blocked", "none", ""}


def _norm_lane(name: str) -> str:
    return " ".join(str(name or "").strip().lower().split())


def validate_lane_transition(
    *,
    target_lane: str,
    run_status: str,
    proof_decision: dict[str, Any] | None = None,
    read_only_violated: bool = False,
) -> dict[str, Any]:
    """Gate any forward Kanban lane move. Returns {allowed, recommended_lane, reason, message}."""
    lane_norm = _norm_lane(target_lane)
    status_norm = str(run_status or "").strip().lower()

    if lane_norm not in PROTECTED_FORWARD_LANES:
        return {
            "allowed": True,
            "recommended_lane": target_lane,
            "reason": "non_gated_lane",
            "message": f"Transition to {target_lane!r} permitted.",
        }

    if read_only_violated:
        return {
            "allowed": False,
            "recommended_lane": "In Progress",
            "reason": "audit_violation_reverted",
            "message": f"Blocked move to {target_lane!r}: read-only run mutated workspace files and was reverted.",
        }

    if status_norm != "completed":
        return {
            "allowed": False,
            "recommended_lane": "In Progress",
            "reason": f"run_not_completed:{status_norm or 'missing'}",
            "message": f"Blocked move to {target_lane!r}: latest run status is {status_norm or 'missing'!r}, not 'completed'.",
        }

    if proof_decision is not None and not bool(proof_decision.get("allowed")):
        return {
            "allowed": False,
            "recommended_lane": "In Progress",
            "reason": str(proof_decision.get("reason") or "unproven_claims"),
            "message": f"Blocked move to {target_lane!r}: closeout proof gate failed ({proof_decision.get('reason')}).",
        }

    return {
        "allowed": True,
        "recommended_lane": target_lane,
        "reason": "verified_completed",
        "message": f"Transition to {target_lane!r} verified.",
    }


def audit_board_ghost_cards(tickets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return every ticket sitting in a protected lane (QA/Complete) without a completed run."""
    ghosts: list[dict[str, Any]] = []
    for t in tickets:
        lane = str(t.get("lane") or "")
        status = str(t.get("last_run_status") or "").strip().lower()
        if _norm_lane(lane) in PROTECTED_FORWARD_LANES and status != "completed":
            ghosts.append({
                "ticket_id": t.get("id"),
                "title": t.get("title"),
                "current_lane": lane,
                "last_run_status": status or "missing",
                "recommended_lane": "In Progress",
                "reason": f"ghost_card_in_{_norm_lane(lane)}:{status or 'missing'}",
            })
    return ghosts
