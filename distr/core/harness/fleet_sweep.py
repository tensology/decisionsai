"""Fleet-backed recursion sweep scheduling: domain leases, bounded probes, conflict-free merge.

Product default for `--workers > 1` (unless DECISIONS_HARNESS_FLEET=0). Each worker claims a
domain lease via the fleet LeaseStore, executes that domain's tasks sequentially (library lessons
stay ordered within a domain), releases the lease, and returns rows. The merge step deduplicates by
(adapter, task), records conflicts, and auto-reverts any row whose adopted harness regressed
(score_after < score_before). Probe concurrency is capped to protect FTS/SQLite readers.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

DEFAULT_PROBE_CONCURRENCY = 4


def fleet_scheduler_enabled() -> bool:
    return str(os.environ.get("DECISIONS_HARNESS_FLEET") or "").strip() != "0"


def probe_concurrency_cap() -> int:
    try:
        cap = int(os.environ.get("DECISIONS_HARNESS_PROBE_CONCURRENCY") or DEFAULT_PROBE_CONCURRENCY)
    except ValueError:
        cap = DEFAULT_PROBE_CONCURRENCY
    return max(1, cap)


def merge_sweep_rows(domain_order: list[str], domain_rows: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """Merge domain rows in deterministic domain order; conflicts + regression auto-revert."""
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    all_rows: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    reverted: list[dict[str, Any]] = []
    for domain in domain_order:
        for row in domain_rows.get(domain) or []:
            row = dict(row)
            if float(row.get("score_after") or 0) < float(row.get("score_before") or 0):
                row["reverted"] = True
                row["revert_reason"] = "score_regression"
                reverted.append({"domain": domain, "adapter": row.get("adapter"),
                                 "task_id": row.get("task_id"),
                                 "score_before": row.get("score_before"),
                                 "score_after": row.get("score_after")})
                all_rows.append(row)
                continue
            key = (str(row.get("adapter")), str(row.get("task_id")))
            if key in merged:
                prior = merged[key]
                if (prior.get("score_after") != row.get("score_after")
                        or (prior.get("ledger") or {}).get("R") != (row.get("ledger") or {}).get("R")):
                    conflicts.append({"key": list(key), "kept_domain": prior.get("domain"),
                                      "conflicting_domain": domain})
                continue
            merged[key] = row
            all_rows.append(row)
    merged_rows = list(merged.values())
    score_matrix = sorted([[r["adapter"], r["task_id"], r["score_before"], r["score_after"]]
                           for r in merged_rows])
    return {
        "rows": merged_rows,
        "all_rows": all_rows,
        "reverted": reverted,
        "conflicts": conflicts,
        "score_matrix": score_matrix,
        "ledger_totals": {
            "R": sum(int((r.get("ledger") or {}).get("R") or 0) for r in merged_rows),
            "P": sum(int((r.get("ledger") or {}).get("P") or 0) for r in merged_rows),
            "expected_R": sum(int((r.get("ledger") or {}).get("expected_R") or 0) for r in merged_rows),
            "expected_P": sum(int((r.get("ledger") or {}).get("expected_P") or 0) for r in merged_rows),
        },
        "run_marks": sum(int(r.get("runmarks") or 0) for r in merged_rows),
    }


def run_fleet_sweep(domain_order: list[str],
                    run_domain: Callable[[str], list[dict[str, Any]]],
                    *, workers: int = 4) -> dict[str, Any]:
    """Execute domains across leased workers (work-stealing queue) and merge results."""
    from distr.core.fleet.leases import LeaseStore

    run_id = uuid.uuid4().hex[:8]
    lease_store = LeaseStore()
    width = max(1, min(int(workers), probe_concurrency_cap(), len(domain_order)))
    queue = list(domain_order)
    queue_lock = threading.Lock()
    results: dict[str, list[dict[str, Any]]] = {}
    leases_acquired = 0
    lease_conflicts = 0
    lease_errors: list[str] = []

    def next_domain() -> str | None:
        with queue_lock:
            return queue.pop(0) if queue else None

    def worker(idx: int) -> None:
        nonlocal leases_acquired, lease_conflicts
        agent = f"harness-{run_id}-w{idx}"
        while True:
            domain = next_domain()
            if domain is None:
                return
            keys = [f"harness/domain/{domain}"]
            lease_ok = False
            for attempt in range(30):
                try:
                    lease = lease_store.acquire(agent, keys, ttl_seconds=900, card_id=domain)
                except Exception as exc:  # noqa: BLE001
                    lease_errors.append(f"{domain}: {exc}")
                    break
                if lease.get("ok"):
                    lease_ok = True
                    leases_acquired += 1
                    break
                lease_conflicts += 1
                time.sleep(0.02)
            try:
                results[domain] = run_domain(domain)
            finally:
                if lease_ok:
                    try:
                        lease_store.release(agent, keys)
                    except Exception as exc:  # noqa: BLE001
                        lease_errors.append(f"{domain}: release: {exc}")

    with ThreadPoolExecutor(max_workers=width) as pool:
        list(pool.map(worker, range(width)))
    ordered = {d: results.get(d, []) for d in domain_order}
    merged = merge_sweep_rows(domain_order, ordered)
    merged.update({
        "scheduler": "fleet",
        "probe_concurrency": width,
        "leases_acquired": leases_acquired,
        "lease_conflicts": lease_conflicts,
        "lease_errors": lease_errors,
        "auto_reverted": len(merged.get("reverted") or []),
        "conflict_count": len(merged.get("conflicts") or []),
    })
    return merged
