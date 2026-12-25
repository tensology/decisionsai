"""Speculative Multi-Hypothesis Parallel Racer (Stage F3 - Performance Axis).

Launches multiple cheap Tier 1 candidates (for example DeepSeek 4.1 + local Muse Glimmer
with different diagnostic hypotheses) concurrently in isolated worktrees. The first
candidate that passes BOTH tests and the Blind Adversarial Verifier wins; losing
candidates are discarded cleanly.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable


def run_speculative_race(
    candidates: list[dict[str, Any]],
    runner: Callable[[dict[str, Any]], dict[str, Any]],
    *,
    max_workers: int = 3,
) -> dict[str, Any]:
    """Race cheap Tier 1 candidates in parallel and return the first verified winner."""
    if not candidates:
        return {"winner": None, "attempts": [], "reason": "no_candidates"}

    attempts: list[dict[str, Any]] = []
    winner: dict[str, Any] | None = None
    workers = max(1, min(int(max_workers), len(candidates)))

    with ThreadPoolExecutor(max_workers=workers) as pool:
        future_map = {pool.submit(runner, cand): cand for cand in candidates}
        for future in as_completed(future_map):
            cand = future_map[future]
            try:
                outcome = future.result()
            except Exception as exc:
                outcome = {"passed": False, "blind_verdict": "broken", "error": str(exc)}
            record = {
                "candidate_id": str(cand.get("id") or cand.get("model") or "candidate"),
                "model": cand.get("model"),
                "hypothesis": cand.get("hypothesis", ""),
                **outcome,
            }
            attempts.append(record)
            is_winner = bool(record.get("passed")) and str(record.get("blind_verdict") or "unbroken") == "unbroken"
            if is_winner and winner is None:
                winner = record
                for other in future_map:
                    if not other.done():
                        other.cancel()
                break

    return {
        "winner": winner,
        "attempts": attempts,
        "reason": "verified_winner_found" if winner else "all_candidates_failed",
    }
