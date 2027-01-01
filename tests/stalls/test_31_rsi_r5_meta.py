"""Phase 2 R5 RSI tests: Meta-RSI Strategy Ledger (Second-Order Self-Improvement).

Verifies:
- Records per-strategy outcomes (win rate, efficiency, 7-day survival) into JSONL ledger.
- Automatically promotes high-yield, high-survival strategies to the front of R3 tournaments.
- Automatically prunes strategies that repeatedly fail the gate or cause 7-day drift.
- Closed-loop integration: run_rsi_loop uses the Meta-RSI ledger to order strategies
  and logs new tournament outcomes automatically when dry_run=False.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path


def _init_mini_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "distr").mkdir()
    (repo / "distr" / "demo.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    (repo / "policies").mkdir()
    (repo / "policies" / "code_ratchet_baseline.json").write_text(
        json.dumps({"max_new_file_lines": 50, "total_python_lines": 2, "ceilings": {}}),
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "rsi@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "RSI Test"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)


def test_meta_ledger_promotes_winners_and_prunes_chronic_losers(tmp_path: Path) -> None:
    from distr.core.rsi.meta import rank_and_prune_strategies, record_strategy_outcome, score_strategies

    ledger = tmp_path / "strategy_ledger.jsonl"

    # 'schema_alias': 4 wins, 100% 7-day survival, high efficiency
    for _ in range(4):
        record_strategy_outcome(
            strategy_id="schema_alias",
            model="deepseek/deepseek-v4.1-flash-1214",
            benchmark_family="tool_contract",
            gate_approved=True,
            call_reduction_pct=80.0,
            diff_lines_added=2,
            survived_7d=True,
            ledger_path=ledger,
        )

    # 'bloated_rewrite': 4 failures -> should be pruned
    for _ in range(4):
        record_strategy_outcome(
            strategy_id="bloated_rewrite",
            model="deepseek/deepseek-v4.1-flash-1214",
            benchmark_family="tool_contract",
            gate_approved=False,
            call_reduction_pct=0.0,
            diff_lines_added=40,
            survived_7d=None,
            ledger_path=ledger,
        )

    # 'flaky_cache': 3 wins but drifted 2/3 times -> survival_rate < 0.5 -> pruned
    for survived in (False, False, True):
        record_strategy_outcome(
            strategy_id="flaky_cache",
            model="deepseek/deepseek-v4.1-flash-1214",
            benchmark_family="tool_contract",
            gate_approved=True,
            call_reduction_pct=50.0,
            diff_lines_added=5,
            survived_7d=survived,
            ledger_path=ledger,
        )

    stats = score_strategies(ledger_path=ledger, benchmark_family="tool_contract")
    assert stats["schema_alias"]["pruned"] is False
    assert stats["bloated_rewrite"]["pruned"] is True
    assert stats["flaky_cache"]["pruned"] is True

    ranked = rank_and_prune_strategies(
        [
            ("bloated_rewrite", "Big rewrite"),
            ("flaky_cache", "Flaky cache"),
            ("concurrency", "Unexplored strategy"),
            ("schema_alias", "Surgical alias"),
        ],
        ledger_path=ledger,
        benchmark_family="tool_contract",
    )
    ranked_ids = [s[0] for s in ranked]
    assert ranked_ids[0] == "schema_alias"
    assert "concurrency" in ranked_ids  # unexplored strategy preserved for exploration
    assert "bloated_rewrite" not in ranked_ids
    assert "flaky_cache" not in ranked_ids


def test_rsi_loop_closes_second_order_meta_feedback_loop(tmp_path: Path) -> None:
    from distr.core.rsi.loop import run_rsi_loop
    from distr.core.rsi.meta import score_strategies

    repo = tmp_path / "repo"
    _init_mini_git_repo(repo)
    ledger = tmp_path / "strategy_ledger.jsonl"

    def _fake_llm(prompt: str, model: str) -> tuple[str, str]:
        return model, json.dumps(
            {"edits": [{"path": "distr/demo.py", "target": "    return 1", "replacement": "    return 2"}]}
        )

    def _postprocess(proposal: dict) -> dict:
        if proposal.get("candidate_scorecard"):
            proposal = dict(proposal)
            proposal["baseline_scorecard"] = dict(
                proposal["baseline_scorecard"], median_tool_calls=6.0, median_latency_ms=30000.0
            )
            proposal["candidate_scorecard"] = dict(
                proposal["candidate_scorecard"], median_tool_calls=1.0, median_latency_ms=2000.0
            )
        return proposal

    summary = run_rsi_loop(
        repo_root=repo,
        benchmarks=[
            {
                "id": "rsi_meta_demo",
                "family": "tool_contract",
                "failure_class": "unknown_action_loop",
                "tool_or_module": "demo.run",
                "target_files": ["distr/demo.py"],
                "observed_calls": 6,
                "observed_seconds": 30.0,
            }
        ],
        strategies=[("surgical", "Minimal fix")],
        llm_fn=_fake_llm,
        proposal_postprocess=_postprocess,
        packets_dir=tmp_path / "packets",
        negative_memory_path=tmp_path / "neg.jsonl",
        strategy_ledger_path=ledger,
        skip_tests=True,
        replay_benchmarks=False,
        dry_run=False,
    )
    assert summary["packets_ready"] == 1
    assert ledger.is_file()
    stats = score_strategies(ledger_path=ledger, benchmark_family="tool_contract")
    assert stats["surgical"]["attempts"] == 1
    assert stats["surgical"]["wins"] == 1
