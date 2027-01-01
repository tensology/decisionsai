"""Phase 2 R3 RSI: Multi-Hypothesis Worktree Tournament.

Runs 2 to 3 competing fix strategies in parallel isolated detached worktrees,
evaluates every candidate through Layer 4 evaluate_rsi_gate, selects the Pareto
winner (highest call/latency reduction per LOC added), and discards losers.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from distr.core.rsi.gate import DEFAULT_MIN_REDUCTION_PCT, evaluate_rsi_gate
from distr.core.rsi.scorecard import DEFAULT_SUITES, REPO_ROOT, compute_scorecard
from distr.core.rsi.synthesizer import (
    DEFAULT_MAX_LLM_CALLS,
    DEFAULT_MAX_REPAIR_ROUNDS,
    ESCALATION_RSI_MODEL,
    LLMCallable,
    PRIMARY_RSI_MODEL,
    synthesize_rsi_proposal,
)
from distr.core.rsi.watchdog import DEFAULT_NEGATIVE_MEMORY_PATH

DEFAULT_STRATEGIES: tuple[tuple[str, str], ...] = (
    ("schema_alias", "Add a backward-compatible action or parameter alias without breaking existing callers."),
    ("output_indexing", "Return the top match plus a concise index of remaining matches/threads in one call."),
    ("concurrency", "Fetch independent read-only items concurrently with bounded ThreadPoolExecutor preserving order."),
)


def count_diff_lines_added(diff_text: str) -> int:
    """Count added content lines in a unified diff (excluding +++ headers)."""
    return sum(
        1
        for line in (diff_text or "").splitlines()
        if line.startswith("+") and not line.startswith("+++")
    )


def pareto_efficiency_score(verdict: dict[str, Any], diff_text: str) -> float:
    """Higher score = more call/latency reduction per line of code added."""
    if not verdict.get("approved"):
        return 0.0
    gain = max(0.0, float(verdict.get("call_reduction_pct") or 0.0)) + max(
        0.0, float(verdict.get("latency_reduction_pct") or 0.0)
    )
    if verdict.get("eliminated_failure_class"):
        gain += 25.0
    added = max(1, count_diff_lines_added(diff_text))
    return round(gain / added, 4)


def run_hypothesis_tournament(
    *,
    benchmark: dict[str, Any],
    target_files: list[str],
    strategies: list[tuple[str, str]] | tuple[tuple[str, str], ...] = DEFAULT_STRATEGIES,
    repo_root: Path | str = REPO_ROOT,
    models: tuple[str, ...] = (PRIMARY_RSI_MODEL, ESCALATION_RSI_MODEL),
    max_workers: int = 3,
    max_repair_rounds: int = DEFAULT_MAX_REPAIR_ROUNDS,
    max_llm_calls: int = DEFAULT_MAX_LLM_CALLS,
    min_reduction_pct: float = DEFAULT_MIN_REDUCTION_PCT,
    negative_memory_path: Path | str = DEFAULT_NEGATIVE_MEMORY_PATH,
    suites: tuple[str, ...] | list[str] = DEFAULT_SUITES,
    skip_tests: bool = False,
    replay_benchmarks: bool = True,
    llm_fn: LLMCallable | None = None,
    proposal_postprocess: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Run competing synthesis strategies in parallel detached worktrees and pick Pareto winner."""
    root = Path(repo_root).resolve()
    bench_id = str(benchmark.get("id") or "rsi_benchmark")
    strat_list = list(strategies)[:max(1, max_workers)]

    # Compute baseline scorecard once on main so all hypotheses compare fairly
    base_sc = compute_scorecard(
        repo_root=root,
        benchmarks=[benchmark],
        suites=suites,
        skip_tests=skip_tests,
        replay_benchmarks=replay_benchmarks,
    )

    def _run_one(item: tuple[str, str]) -> dict[str, Any]:
        sid, instruction = item
        proposal = synthesize_rsi_proposal(
            benchmark=benchmark,
            target_files=target_files,
            repo_root=root,
            strategy_id=sid,
            strategy_instruction=instruction,
            models=models,
            max_repair_rounds=max_repair_rounds,
            max_llm_calls=max_llm_calls,
            negative_memory_path=negative_memory_path,
            baseline_scorecard=base_sc,
            suites=suites,
            skip_tests=skip_tests,
            replay_benchmarks=replay_benchmarks,
            llm_fn=llm_fn,
            dry_run=True,  # only the winning candidate should be persisted downstream
        )
        if proposal_postprocess is not None:
            proposal = proposal_postprocess(proposal)
        verdict = evaluate_rsi_gate(proposal, min_reduction_pct=min_reduction_pct)
        score = pareto_efficiency_score(verdict, str(proposal.get("diff") or ""))
        return {
            "strategy_id": sid,
            "approved": bool(verdict["approved"]),
            "pareto_score": score,
            "diff_lines_added": count_diff_lines_added(str(proposal.get("diff") or "")),
            "proposal": proposal,
            "verdict": verdict,
        }

    workers = min(max_workers, len(strat_list))
    if workers <= 1:
        evaluated = [_run_one(s) for s in strat_list]
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            evaluated = list(pool.map(_run_one, strat_list))

    approved = [c for c in evaluated if c["approved"]]
    approved.sort(key=lambda c: (-c["pareto_score"], c["diff_lines_added"], c["strategy_id"]))
    winner_entry = approved[0] if approved else None

    return {
        "schema": "decisionsai-rsi-tournament-v1",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "benchmark_id": bench_id,
        "dry_run": bool(dry_run),
        "candidates_count": len(evaluated),
        "approved_count": len(approved),
        "discarded_count": len(evaluated) - len(approved),
        "winner": (
            dict(winner_entry["proposal"], pareto_score=winner_entry["pareto_score"])
            if winner_entry
            else None
        ),
        "winner_verdict": winner_entry["verdict"] if winner_entry else None,
        "candidates": [
            {
                "strategy_id": c["strategy_id"],
                "approved": c["approved"],
                "pareto_score": c["pareto_score"],
                "diff_lines_added": c["diff_lines_added"],
                "status": c["proposal"].get("status"),
                "reasons": c["verdict"].get("reasons") or [],
            }
            for c in evaluated
        ],
    }
