"""Domain-major sweep scheduling for harness recursion.

Tasks within a domain run in stable order so later tasks read earlier library lessons; domains run
concurrently across `workers` threads after a seeded shuffle of domain order (stable results).
"""

from __future__ import annotations

import random
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from .library import Library, library_enabled, library_root_for
from .recursion import record_reflection, run_recursion


def _build_groups(adapters: dict[str, Any], names: list[str] | None) -> dict[str, list[tuple[str, Any]]]:
    groups: dict[str, list[tuple[str, Any]]] = {}
    for name in sorted(adapters):
        if names and name not in names:
            continue
        adapter = adapters[name]
        for task in sorted(adapter.tasks(), key=lambda t: t.task_id):
            groups.setdefault(task.domain, []).append((name, task))
    return groups


def run_sweep(*, adapters: dict[str, Any] | None = None, adapter_names: list[str] | None = None,
              domains: list[str] | None = None, mode: str = "parallel", k: int = 1,
              workers: int = 4, seed: int = 42,
              root: str | Path | None = None) -> dict[str, Any]:
    if adapters is None:
        from .adapters import adapter_registry

        adapters = adapter_registry()
    if adapter_names:
        unknown = [n for n in adapter_names if n not in adapters]
        if unknown:
            raise ValueError(f"adapter(s) not available: {unknown}; have {sorted(adapters)}")
    groups = _build_groups(adapters, adapter_names)
    if domains:
        groups = {d: v for d, v in groups.items() if d in set(domains)}
    if not groups:
        raise ValueError("no tasks selected for sweep")
    domain_order = sorted(groups)
    random.Random(int(seed)).shuffle(domain_order)

    base = Path(root).expanduser().resolve() if root else Path("/tmp") / f"decisions-sweep-{seed}"
    base.mkdir(parents=True, exist_ok=True)
    enabled = library_enabled()
    lib_root = library_root_for(base) if enabled else None

    def run_domain(domain: str) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for adapter_name, task in groups[domain]:
            adapter = adapters[adapter_name]
            prior: list[str] = []
            if enabled and lib_root is not None:
                lib = Library(lib_root, domain)
                prior = lib.entries()
                if hasattr(adapter, "set_prior_lessons"):
                    adapter.set_prior_lessons([{"task_id": e} for e in prior])
            runs_dir = base / "runs" / domain / task.task_id
            result = run_recursion(adapter, task=task, mode=mode, k=k, workers=1, drop_root=runs_dir)
            reflection: dict[str, Any] = {"recorded": False}
            if enabled and lib_root is not None:
                reflection = record_reflection(result, lib_root, run_id=f"{mode}-k{k}-{task.task_id}")
            rows.append({
                "adapter": adapter_name, "task_id": task.task_id, "domain": domain,
                "ok": result["ok"], "score_before": result["score_before"],
                "score_after": result["score_after"], "chosen_edits": result["chosen_edits"],
                "ledger": result["ledger"], "proposer": result.get("proposer"),
                "prior_lessons": prior, "library": reflection,
                "reflections": len(result.get("reflections") or []),
                "cached_rollouts": int(result["ledger"].get("cached_rollouts") or 0),
                "runmarks": len(list(runs_dir.rglob(".harness_complete"))),
            })
        return rows

    from .fleet_sweep import fleet_scheduler_enabled, run_fleet_sweep

    use_fleet = int(workers) > 1 and fleet_scheduler_enabled()
    if use_fleet:
        fleet_meta = run_fleet_sweep(domain_order, run_domain, workers=int(workers))
        rows = list(fleet_meta["rows"])
        score_matrix = list(fleet_meta["score_matrix"])
        ledger_totals = fleet_meta["ledger_totals"]
        run_marks_total = fleet_meta["run_marks"]
        scheduler = "fleet"
    else:
        with ThreadPoolExecutor(max_workers=max(1, min(int(workers), len(domain_order)))) as pool:
            domain_rows = list(pool.map(run_domain, domain_order))
        rows = [row for group in domain_rows for row in group]
        score_matrix = sorted([[r["adapter"], r["task_id"], r["score_before"], r["score_after"]]
                               for r in rows])
        ledger_totals = {
            "R": sum(int(r["ledger"]["R"]) for r in rows),
            "P": sum(int(r["ledger"]["P"]) for r in rows),
            "expected_R": sum(int(r["ledger"]["expected_R"]) for r in rows),
            "expected_P": sum(int(r["ledger"]["expected_P"]) for r in rows),
        }
        run_marks_total = sum(int(r["runmarks"]) for r in rows)
        scheduler = "threadpool"
        fleet_meta = {"probe_concurrency": 1, "leases_acquired": 0, "lease_conflicts": 0,
                      "lease_errors": [], "auto_reverted": 0, "conflict_count": 0,
                      "reverted": [], "conflicts": []}
    lib_domains: dict[str, list[str]] = {}
    if enabled and lib_root is not None and lib_root.is_dir():
        for d in sorted(p.name for p in lib_root.iterdir() if p.is_dir()):
            lib_domains[d] = Library(lib_root, d).entries()
    return {
        "suite": "harness_sweep",
        "ok": all(r["ok"] for r in rows),
        "mode": mode, "k": k, "workers": workers, "seed": seed,
        "scheduler": scheduler,
        "adapters": sorted(adapters if not adapter_names else adapter_names),
        "domain_order": domain_order,
        "rows": rows,
        "score_matrix": score_matrix,
        "ledger_totals": ledger_totals,
        "library_enabled": enabled,
        "library_root": str(lib_root) if lib_root else "",
        "library_domains": lib_domains,
        "run_marks": run_marks_total,
        "fleet": {
            "probe_concurrency": fleet_meta.get("probe_concurrency"),
            "leases_acquired": fleet_meta.get("leases_acquired"),
            "lease_conflicts": fleet_meta.get("lease_conflicts"),
            "lease_errors": fleet_meta.get("lease_errors"),
            "auto_reverted": fleet_meta.get("auto_reverted"),
            "conflicts": fleet_meta.get("conflict_count"),
            "reverted": fleet_meta.get("reverted") or [],
        },
    }
