"""Phase 2 R4 RSI: Autonomous Closed-Loop Runner + Live MemPalace Wiring.

Wires Layers 1 to 5 + R1 to R3 into one bounded closed loop:
  Mine -> Filter Negative Memory -> Tournament (Worktrees + Replay + Gate)
  -> Pre-Verified Approval Evidence Packet -> 7-Day Drift Watchdog + MemPalace.
Never mutates main, never auto-commits, never auto-merges.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from distr.core.rsi.meta import (
    DEFAULT_STRATEGY_LEDGER_PATH,
    rank_and_prune_strategies,
    record_strategy_outcome,
)
from distr.core.rsi.miner import DEFAULT_DB_PATH, DEFAULT_LOG_PATH, mine_friction_clusters
from distr.core.rsi.proposer import is_protected_path
from distr.core.rsi.scorecard import DEFAULT_SUITES, REPO_ROOT
from distr.core.rsi.synthesizer import ESCALATION_RSI_MODEL, LLMCallable, PRIMARY_RSI_MODEL
from distr.core.rsi.tournament import DEFAULT_STRATEGIES, run_hypothesis_tournament
from distr.core.rsi.watchdog import (
    DEFAULT_NEGATIVE_MEMORY_PATH,
    DEFAULT_PACKETS_DIR,
    build_approval_packet,
    check_post_merge_drift,
    fingerprint_diff,
    is_known_negative_pattern,
)

DEFAULT_MAX_BENCHMARKS_PER_RUN = 3

_TOOL_TO_FILES: dict[str, list[str]] = {
    "google_workspace": [
        "distr/core/agent/tools/integrations/google_workspace_tool.py",
        "distr/core/agent/services/integrations/google_workspace.py",
    ],
    "tensology_workspace": [
        "distr/core/agent/tools/integrations/tensology_workspace_tool.py",
    ],
    "tool_routing": [
        "distr/core/agent/services/llm/tool_routing.py",
    ],
    "openai_compat": [
        "distr/core/agent/services/llm/openai_compat.py",
    ],
    "agent": [
        "distr/core/agent/anaphora.py",
        "distr/core/agent/services/llm/tool_routing.py",
    ],
}


def resolve_target_files_for_benchmark(benchmark: dict[str, Any], repo_root: Path) -> list[str]:
    """Resolve non-protected repo files for a mined benchmark."""
    explicit = benchmark.get("target_files")
    candidates: list[str] = []
    if isinstance(explicit, list):
        candidates = [str(p) for p in explicit if p]
    else:
        tool = str(benchmark.get("tool_or_module") or "").split(".", 1)[0].strip().lower()
        candidates = list(_TOOL_TO_FILES.get(tool) or [])
    return [p for p in candidates if not is_protected_path(p) and (repo_root / p).is_file()]


def make_live_mempalace_writer(palace_path: Path | str | None = None) -> Callable[..., Any]:
    """Return a writer callback backed by MemPalace hub (with offline journal fallback)."""

    def _writer(*, wing: str, room: str, content: str, added_by: str, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
        from distr.core.mempalace import hub

        palace = str(palace_path or (Path.home() / ".mempalace" / "palace"))
        args = {
            "wing": wing,
            "room": room,
            "content": content,
            "added_by": added_by,
            "metadata": metadata or {},
        }
        try:
            return hub.call_tool(palace, "mempalace_add_drawer", args)
        except Exception:
            path = hub.journal_append(palace, "mempalace_add_drawer", args)
            return {"queued": True, "journal": str(path)}

    return _writer


def run_rsi_loop(
    *,
    repo_root: Path | str = REPO_ROOT,
    benchmarks: list[dict[str, Any]] | None = None,
    log_path: Path | str | None = DEFAULT_LOG_PATH,
    db_path: Path | str | None = DEFAULT_DB_PATH,
    max_benchmarks: int = DEFAULT_MAX_BENCHMARKS_PER_RUN,
    strategies: list[tuple[str, str]] | tuple[tuple[str, str], ...] = DEFAULT_STRATEGIES,
    models: tuple[str, ...] = (PRIMARY_RSI_MODEL, ESCALATION_RSI_MODEL),
    suites: tuple[str, ...] | list[str] = DEFAULT_SUITES,
    skip_tests: bool = False,
    replay_benchmarks: bool = True,
    llm_fn: LLMCallable | None = None,
    proposal_postprocess: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    packets_dir: Path | str = DEFAULT_PACKETS_DIR,
    negative_memory_path: Path | str = DEFAULT_NEGATIVE_MEMORY_PATH,
    strategy_ledger_path: Path | str = DEFAULT_STRATEGY_LEDGER_PATH,
    drift_records: list[dict[str, Any]] | None = None,
    mempalace_writer: Callable[..., Any] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Execute one bounded closed-loop RSI pass (never touches main)."""
    root = Path(repo_root).resolve()
    mined = (
        list(benchmarks)
        if benchmarks is not None
        else mine_friction_clusters(log_path=log_path, db_path=db_path)
    )
    selected = mined[: max(0, int(max_benchmarks))]

    tournaments: list[dict[str, Any]] = []
    packets: list[dict[str, Any]] = []
    skipped_benchmarks: list[dict[str, str]] = []

    for bench in selected:
        bench_id = str(bench.get("id") or "rsi_benchmark")
        targets = resolve_target_files_for_benchmark(bench, root)
        if not targets:
            skipped_benchmarks.append({"benchmark_id": bench_id, "reason": "no_unprotected_target_files"})
            continue

        ranked_strategies = rank_and_prune_strategies(
            strategies,
            ledger_path=strategy_ledger_path,
            benchmark_family=str(bench.get("family") or "general"),
        )

        tourney = run_hypothesis_tournament(
            benchmark=bench,
            target_files=targets,
            strategies=ranked_strategies,
            repo_root=root,
            models=models,
            negative_memory_path=negative_memory_path,
            suites=suites,
            skip_tests=skip_tests,
            replay_benchmarks=replay_benchmarks,
            llm_fn=llm_fn,
            proposal_postprocess=proposal_postprocess,
            dry_run=dry_run,
        )
        tournaments.append(tourney)

        if not dry_run:
            fam = str(bench.get("family") or "general")
            for cand in tourney.get("candidates") or []:
                is_win = bool(cand.get("approved"))
                win_verdict = tourney.get("winner_verdict") if (tourney.get("winner") or {}).get("strategy_id") == cand.get("strategy_id") else None
                record_strategy_outcome(
                    strategy_id=str(cand.get("strategy_id") or "unknown"),
                    model=models[0] if models else "",
                    benchmark_family=fam,
                    gate_approved=is_win,
                    call_reduction_pct=float((win_verdict or {}).get("call_reduction_pct") or 0.0),
                    diff_lines_added=int(cand.get("diff_lines_added") or 0),
                    ledger_path=strategy_ledger_path,
                )

        winner = tourney.get("winner")
        verdict = tourney.get("winner_verdict")
        if winner and verdict and verdict.get("approved"):
            fp = fingerprint_diff(str(winner.get("diff") or ""))
            if is_known_negative_pattern(bench_id, fp, negative_memory_path=negative_memory_path):
                skipped_benchmarks.append({"benchmark_id": bench_id, "reason": "known_negative_pattern"})
                continue
            pkt = build_approval_packet(winner, verdict, out_dir=packets_dir, dry_run=dry_run)
            if pkt.get("ready_for_approval"):
                packets.append(pkt)

    drift_alerts: list[dict[str, Any]] = []
    writer = mempalace_writer or (None if dry_run else make_live_mempalace_writer())
    for rec in drift_records or []:
        drift = check_post_merge_drift(
            benchmark_id=str(rec.get("benchmark_id") or "unknown"),
            merged_commit=str(rec.get("merged_commit") or "HEAD"),
            patch_fingerprint=str(rec.get("patch_fingerprint") or ""),
            baseline_scorecard=dict(rec.get("baseline_scorecard") or {}),
            current_scorecard=dict(rec.get("current_scorecard") or {}),
            negative_memory_path=negative_memory_path,
            mempalace_writer=writer,
            dry_run=dry_run,
        )
        if drift["drift_detected"]:
            drift_alerts.append(drift)

    return {
        "schema": "decisionsai-rsi-loop-v1",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "dry_run": bool(dry_run),
        "mined_count": len(mined),
        "attempted_count": len(tournaments),
        "skipped_benchmarks": skipped_benchmarks,
        "packets_ready": len(packets),
        "packets": packets,
        "tournaments": tournaments,
        "drift_alerts": drift_alerts,
    }
