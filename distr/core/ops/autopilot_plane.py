"""Executive Autopilot Control Plane & Exception-Only Watchdog (Phase T5).

Applies universally across all boards, projects, and active runs:
- Rolls every item into exactly 3 honest states:
    1. running_live  (active heartbeat within stall_timeout_s)
    2. done_verified (completed with verified proof)
    3. needs_you     (exact actionable human exception: billing, quarantined diff,
                      ghost QA card, failed verification, or stalled worker)
- Emits zero-noise exception alerts only when human action is genuinely needed.
"""

from __future__ import annotations

import time
from typing import Any

from distr.core.kanban.state_guard import PROTECTED_FORWARD_LANES


def _norm(val: Any) -> str:
    return " ".join(str(val or "").strip().lower().split())


def build_executive_board_summary(
    items: list[dict[str, Any]],
    *,
    now_ts: float | None = None,
    stall_timeout_s: float = 60.0,
) -> dict[str, Any]:
    """Classify every board item into running_live, done_verified, or needs_you."""
    now = float(now_ts if now_ts is not None else time.time())
    running_live: list[dict[str, Any]] = []
    done_verified: list[dict[str, Any]] = []
    needs_you: list[dict[str, Any]] = []

    for item in items:
        item_id = item.get("id")
        title = str(item.get("title") or f"Item #{item_id}")
        lane = _norm(item.get("lane"))
        status = _norm(item.get("run_status"))
        reason = _norm(item.get("stop_reason"))
        proof_ok = bool(item.get("proof_verified"))
        hb = item.get("last_heartbeat_ts")

        if reason == "waiting_on_billing" or status == "waiting_on_billing":
            needs_you.append({
                "id": item_id,
                "title": title,
                "action_type": "top_up_billing",
                "summary": f"{title}: paused on provider credit limit (top up or switch model).",
            })
            continue

        if reason == "policy_violation_reverted":
            needs_you.append({
                "id": item_id,
                "title": title,
                "action_type": "review_quarantined_diff",
                "summary": f"{title}: audit-only run touched files (reverted cleanly; review quarantine patch).",
            })
            continue

        if lane in PROTECTED_FORWARD_LANES and status != "completed":
            needs_you.append({
                "id": item_id,
                "title": title,
                "action_type": "reconcile_ghost_card",
                "summary": f"{title}: sitting in {item.get('lane')} with run status '{status or 'missing'}' (needs rerun).",
            })
            continue

        if status == "completed" and proof_ok:
            done_verified.append({"id": item_id, "title": title, "lane": item.get("lane")})
            continue

        if status == "running":
            age = (now - float(hb)) if hb is not None else stall_timeout_s + 1.0
            if age <= stall_timeout_s:
                running_live.append({"id": item_id, "title": title, "heartbeat_age_s": round(age, 1)})
            else:
                needs_you.append({
                    "id": item_id,
                    "title": title,
                    "action_type": "unstick_stalled_run",
                    "summary": f"{title}: worker stalled ({int(age)}s without heartbeat).",
                })
            continue

        if status in ("blocked", "failed", "cancelled", "interrupted") or (status == "completed" and not proof_ok):
            needs_you.append({
                "id": item_id,
                "title": title,
                "action_type": "rerun_verification",
                "summary": f"{title}: stopped ({status or 'unverified'}) and needs verification or retry.",
            })

    return {
        "healthy": len(needs_you) == 0,
        "counts": {
            "running_live": len(running_live),
            "done_verified": len(done_verified),
            "needs_you": len(needs_you),
        },
        "running_live": running_live,
        "done_verified": done_verified,
        "needs_you": needs_you,
    }


def format_exception_alert(summary: dict[str, Any]) -> str | None:
    """Return a concise exception-only alert string, or None when no human action is needed."""
    items = summary.get("needs_you") or []
    if not items:
        return None
    lines = [f"DecisionsAI needs your input on {len(items)} item{'s' if len(items) != 1 else ''}:"]
    for entry in items:
        lines.append(f"- {entry['summary']}")
    return "\n".join(lines)
