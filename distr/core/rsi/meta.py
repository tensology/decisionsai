"""Phase 2 R5 RSI: Meta-RSI Strategy Ledger (Second-Order Self-Improvement).

Tracks empirical strategy win rates, efficiency (reduction per added LOC), and
7-day post-merge survival rates under ~/.decisions/self-improve/rsi/strategy_ledger.jsonl.
Automatically promotes high-yield strategies and prunes chronic failures or drifters
for future R3 tournaments, closing the true recursive self-improvement loop.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

from distr.core.rsi.miner import DEFAULT_RSI_DIR

DEFAULT_STRATEGY_LEDGER_PATH = DEFAULT_RSI_DIR / "strategy_ledger.jsonl"


def record_strategy_outcome(
    *,
    strategy_id: str,
    model: str = "",
    benchmark_family: str = "general",
    gate_approved: bool,
    call_reduction_pct: float = 0.0,
    diff_lines_added: int = 0,
    token_cost_microusd: int = 0,
    survived_7d: bool | None = None,
    ledger_path: Path | str = DEFAULT_STRATEGY_LEDGER_PATH,
) -> dict[str, Any]:
    """Append one strategy outcome record to the Meta-RSI ledger."""
    entry = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "strategy_id": str(strategy_id),
        "model": str(model),
        "benchmark_family": str(benchmark_family or "general"),
        "gate_approved": bool(gate_approved),
        "call_reduction_pct": round(float(call_reduction_pct or 0.0), 2),
        "diff_lines_added": int(diff_lines_added or 0),
        "token_cost_microusd": int(token_cost_microusd or 0),
        "survived_7d": survived_7d,
    }
    p = Path(ledger_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, sort_keys=True) + "\n")
    return entry


def _load_entries(ledger_path: Path | str) -> list[dict[str, Any]]:
    p = Path(ledger_path)
    if not p.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict) and obj.get("strategy_id"):
                rows.append(obj)
        except Exception:
            continue
    return rows


def score_strategies(
    *,
    ledger_path: Path | str = DEFAULT_STRATEGY_LEDGER_PATH,
    benchmark_family: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Compute empirical win_rate, survival_rate, efficiency, meta_score, and pruned flag."""
    all_rows = _load_entries(ledger_path)
    rows = (
        [r for r in all_rows if r.get("benchmark_family") == benchmark_family]
        if benchmark_family
        else all_rows
    )
    if benchmark_family and not rows:
        rows = all_rows

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        grouped[str(r["strategy_id"])].append(r)

    stats: dict[str, dict[str, Any]] = {}
    for sid, items in grouped.items():
        attempts = len(items)
        wins = sum(1 for r in items if r.get("gate_approved"))
        win_rate = (wins + 1.0) / (attempts + 2.0)  # Laplace-smoothed exploration prior

        surv_items = [r for r in items if r.get("survived_7d") is not None]
        survival_checks = len(surv_items)
        if survival_checks > 0:
            survival_rate = sum(1 for r in surv_items if r.get("survived_7d")) / survival_checks
        else:
            survival_rate = 1.0

        effs = [
            float(r.get("call_reduction_pct") or 0.0) / max(1, int(r.get("diff_lines_added") or 1))
            for r in items
            if r.get("gate_approved")
        ]
        avg_eff = (sum(effs) / len(effs)) if effs else 10.0

        pruned = (attempts >= 3 and (wins / attempts) <= 0.25) or (
            survival_checks >= 2 and survival_rate < 0.5
        )
        meta_score = round(win_rate * survival_rate * (1.0 + avg_eff / 100.0), 4)
        stats[sid] = {
            "attempts": attempts,
            "wins": wins,
            "win_rate": round(win_rate, 4),
            "survival_checks": survival_checks,
            "survival_rate": round(survival_rate, 4),
            "avg_efficiency": round(avg_eff, 4),
            "meta_score": meta_score,
            "pruned": bool(pruned),
        }
    return stats


def rank_and_prune_strategies(
    strategies: list[tuple[str, str]] | tuple[tuple[str, str], ...],
    *,
    ledger_path: Path | str = DEFAULT_STRATEGY_LEDGER_PATH,
    benchmark_family: str | None = None,
) -> list[tuple[str, str]]:
    """Order strategies by empirical meta_score and prune chronic failures/drifters."""
    stats = score_strategies(ledger_path=ledger_path, benchmark_family=benchmark_family)
    default_unexplored_score = 0.55

    kept: list[tuple[float, int, tuple[str, str]]] = []
    fallback: list[tuple[float, int, tuple[str, str]]] = []
    for idx, strat in enumerate(strategies):
        sid = strat[0]
        info = stats.get(sid)
        score = info["meta_score"] if info else default_unexplored_score
        fallback.append((score, idx, strat))
        if not info or not info["pruned"]:
            kept.append((score, idx, strat))

    chosen = kept if kept else fallback[:1]
    chosen.sort(key=lambda item: (-item[0], item[1]))
    return [item[2] for item in chosen]
