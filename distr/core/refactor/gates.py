"""Proof gates for performance, complexity and dead-code/duplicate regressions."""
from __future__ import annotations

import time
from typing import Any

_PERF_METRIC_BUDGETS = [
    ("telemetry_snapshot_2000", "backend.telemetry_snapshot_cached_p95_ms"),
    ("telemetry_load_2000", "backend.telemetry_load_p95_ms"),
    ("receipt_load_40", "backend.receipts_load_p95_ms"),
    ("receipt_verify_40", "backend.receipt_chain_verify_cached_p95_ms"),
    ("policy_load", "backend.policy_load_p95_ms"),
    ("contract_compile", "backend.contract_compile_p95_ms"),
    ("settings_wrapper_cached", "backend.settings_wrapper_cached_p95_ms"),
    ("startup_import_core_modules", "startup.import_core_modules_ms"),
    ("bundle_bytes", "frontend.bundle_bytes"),
    ("memory_peak_mb", "runtime.memory_peak_mb"),
]


def _lookup(mapping: dict[str, Any], dotted: str) -> Any:
    cursor: Any = mapping
    for part in dotted.split("."):
        if not isinstance(cursor, dict) or part not in cursor:
            return None
        cursor = cursor[part]
    return cursor


def _metric_p95(report: dict[str, Any], key: str) -> float | None:
    value = report.get(key)
    if isinstance(value, dict):
        p95 = value.get("p95_ms")
        return float(p95) if isinstance(p95, (int, float)) else None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def evaluate_performance_gate(
    report: dict[str, Any],
    budgets: dict[str, Any],
    *,
    override_reason: str = "",
    previous: dict[str, Any] | None = None,
    regression_tolerance: float = 0.5,
    min_regression_ms: float = 1.0,
) -> dict[str, Any]:
    """Fail closed on budget/perf regressions, unless an explicit owner override reason is supplied."""
    violations: list[dict[str, Any]] = []
    seen: set[str] = set()
    for existing in report.get("budget_violations") or []:
        if isinstance(existing, dict):
            violations.append(dict(existing))
            seen.add(str(existing.get("metric") or ""))
    for report_key, budget_key in _PERF_METRIC_BUDGETS:
        budget = _lookup(budgets, budget_key)
        p95 = _metric_p95(report, report_key)
        if isinstance(budget, (int, float)) and p95 is not None and p95 > float(budget) and report_key not in seen:
            violations.append({"metric": report_key, "p95_ms": p95, "budget": budget, "budget_key": budget_key})
    if isinstance(previous, dict):
        for report_key, value in report.items():
            if not isinstance(value, dict):
                continue
            before = previous.get(report_key)
            if not isinstance(before, dict):
                continue
            for stat in ("p50_ms", "p95_ms"):
                current_value = value.get(stat)
                before_value = before.get(stat)
                if not isinstance(current_value, (int, float)) or not isinstance(before_value, (int, float)):
                    continue
                threshold = float(before_value) * (1.0 + max(0.0, float(regression_tolerance))) + float(min_regression_ms)
                if float(current_value) > threshold:
                    violations.append({
                        "metric": report_key,
                        "stat": stat,
                        "current_ms": float(current_value),
                        "previous_ms": float(before_value),
                        "tolerance": float(regression_tolerance),
                    })
    reason = str(override_reason or "").strip()
    waived = bool(violations and reason)
    return {
        "ok": not violations or waived,
        "waived": waived,
        "override_reason": reason,
        "violations": violations,
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def evaluate_complexity_gate(
    delta: dict[str, Any],
    budgets: dict[str, Any],
    *,
    override_reason: str = "",
) -> dict[str, Any]:
    totals = delta.get("totals") or {}
    limits = budgets.get("complexity") if isinstance(budgets.get("complexity"), dict) else budgets
    violations: list[dict[str, Any]] = []
    checks = [
        ("net_lines_growth", "max_net_lines_growth"),
        ("net_branch_growth", "max_net_branch_growth"),
        ("net_function_growth", "max_net_function_growth"),
        ("net_import_growth", "max_net_dependency_growth"),
        ("net_flag_growth", "max_net_flag_growth"),
    ]
    for metric, budget_key in checks:
        limit = limits.get(budget_key) if isinstance(limits, dict) else None
        value = int(totals.get(metric) or 0)
        if isinstance(limit, (int, float)) and value > int(limit):
            violations.append({"metric": metric, "value": value, "budget": int(limit)})
    reason = str(override_reason or "").strip()
    waived = bool(violations and reason)
    return {
        "ok": not violations or waived,
        "waived": waived,
        "override_reason": reason,
        "violations": violations,
        "totals": totals,
    }


def evaluate_quality_gate(
    analyses: dict[str, dict[str, Any]],
    *,
    baseline: dict[str, int] | None = None,
    override_reason: str = "",
) -> dict[str, Any]:
    """Block duplicate definitions and newly introduced unused imports (dead-code regression)."""
    baseline = baseline or {}
    violations: list[dict[str, Any]] = []
    for path, metrics in sorted(analyses.items()):
        duplicates = list(metrics.get("duplicate_symbols") or [])
        if duplicates:
            violations.append({"path": path, "rule": "duplicate_symbol", "symbols": duplicates})
        unused = metrics.get("unused_imports") or []
        allowed = int(baseline.get(path, 0) or 0)
        if len(unused) > allowed:
            violations.append({
                "path": path,
                "rule": "new_unused_imports",
                "count": len(unused),
                "baseline": allowed,
                "names": [str(item.get("name") or "") for item in unused if isinstance(item, dict)],
            })
    reason = str(override_reason or "").strip()
    waived = bool(violations and reason)
    return {
        "ok": not violations or waived,
        "waived": waived,
        "override_reason": reason,
        "violations": violations,
    }
