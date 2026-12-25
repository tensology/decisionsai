"""Continuous evaluation and shadow replay for the Trust Kernel.

Combines the deterministic golden false-pass suite with fault-injection checks
for budget exhaustion, stale leases, repair escalation and scope drift. No
external model or network call is required.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from .budget import budget_status, can_afford, commit_budget
from .false_pass_eval import run_golden_suite
from .repair import prepare_repair_retry
from .verifier import check_scope_drift


def _now_iso(offset_seconds: int = 0) -> str:
    return (
        datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)
    ).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def shadow_replay(work_item: dict[str, Any], changed_paths: list[str] | None = None) -> dict[str, Any]:
    """Replay a WorkItem contract against proposed paths without mutating state."""
    contract = work_item.get("trust_contract") if isinstance(work_item.get("trust_contract"), dict) else {}
    chunk = (work_item.get("chunks") or [{}])[0] if isinstance(work_item.get("chunks"), list) else {}
    scope = check_scope_drift(work_item, chunk if isinstance(chunk, dict) else {}, changed_paths or [])
    return {
        "ok": bool(scope.get("ok")),
        "read_only": bool(scope.get("read_only")),
        "would_allow": bool(scope.get("ok")),
        "scope_drift": scope,
        "contract_id": str(contract.get("id") or ""),
        "work_item_id": str(work_item.get("id") or ""),
    }


def _fault_cases() -> list[dict[str, Any]]:
    from distr.core.workflow.chunk_scheduler import expire_stale_leases

    cases: list[dict[str, Any]] = []

    # Budget exhaustion blocks new work.
    item = {"id": "eval-budget", "budget": {"max_cost_usd": 0.5}}
    commit_budget(item, 0.5, reason="eval", source="eval")
    cases.append({"name": "budget_exhausted", "passed": budget_status(item)["exhausted"] and not can_afford(item, 0.1)})

    # Stale lease requeues once, then dead-letters at max attempts.
    requeue_item = {"id": "eval-lease", "state": "running", "chunks": [{
        "id": "c-1", "status": "running", "attempts": 1,
        "lease_expires_at": _now_iso(-60), "lease_id": "lease-old",
    }]}
    expired = expire_stale_leases(requeue_item, now=_now_iso(0))
    cases.append({
        "name": "stale_lease_requeued",
        "passed": bool(expired and expired[0]["action"] == "requeued" and requeue_item["chunks"][0]["status"] == "pending"),
    })
    dead_item = {"id": "eval-dead", "state": "running", "chunks": [{
        "id": "c-2", "status": "running", "attempts": 3,
        "lease_expires_at": _now_iso(-60), "lease_id": "lease-old",
    }]}
    dead = expire_stale_leases(dead_item, now=_now_iso(0), max_attempts=3)
    cases.append({
        "name": "stale_lease_dead_letter",
        "passed": bool(dead and dead[0]["action"] == "dead_letter" and dead_item["state"] == "blocked"
                       and dead_item["chunks"][0].get("dead_letter") is True),
    })

    # Bounded repair: first attempt requeues, repeated failures escalate.
    repair_item = {"id": "eval-repair", "state": "blocked", "chunks": [{
        "id": "c-3", "title": "Repair me", "status": "failed", "goal": "Fix it",
        "allowed_paths": ["src/app.py"], "evidence_required": ["tests pass"],
    }]}
    chunk = repair_item["chunks"][0]
    first = prepare_repair_retry(repair_item, chunk, defects=["tests failed"], max_attempts=2)
    second = prepare_repair_retry(repair_item, chunk, defects=["tests failed"], max_attempts=2)
    third = prepare_repair_retry(repair_item, chunk, defects=["tests failed"], max_attempts=2)
    cases.append({
        "name": "bounded_repair_escalation",
        "passed": bool(first.get("queued") and second.get("queued") and third.get("escalated")
                       and third.get("blocker", {}).get("reason") == "repair_attempts_exhausted"
                       and repair_item["state"] == "blocked"),
    })

    # Shadow replay rejects a read-only write and allows the allowed path.
    read_only = {
        "id": "eval-ro", "read_only": True,
        "trust_contract": {"id": "tc-ro", "read_only": True, "allowed_write_paths": []},
        "chunks": [{"id": "c-ro", "checks": ["tests pass"]}],
    }
    allowed = {
        "id": "eval-rw",
        "trust_contract": {"id": "tc-rw", "read_only": False, "allowed_write_paths": ["src"]},
        "chunks": [{"id": "c-rw", "allowed_paths": ["src"], "checks": ["tests pass"]}],
    }
    cases.append({
        "name": "shadow_replay_scope",
        "passed": shadow_replay(read_only, ["src/app.py"])["would_allow"] is False
        and shadow_replay(allowed, ["src/app.py"])["would_allow"] is True,
    })
    return cases


def run_continuous_evals(*, project_id: int | None = None) -> dict[str, Any]:
    golden = run_golden_suite()
    faults = _fault_cases()
    false_passes = int(golden.get("false_passes") or 0) + sum(1 for case in faults if not case.get("passed"))
    total = int(golden.get("total") or 0) + len(faults)
    report = {
        "schema": 1,
        "project_id": project_id,
        "golden": golden,
        "faults": faults,
        "total": total,
        "false_passes": false_passes,
        "false_pass_rate": round(false_passes / total, 4) if total else 0.0,
        "ok": false_passes == 0,
    }
    try:
        from distr.core.workflow.queue_metrics import record_event

        record_event(
            "continuous_evals_completed",
            project_id=project_id, total=total, false_passes=false_passes,
            false_pass_rate=report["false_pass_rate"], ok=report["ok"],
        )
    except Exception:
        pass
    return report
