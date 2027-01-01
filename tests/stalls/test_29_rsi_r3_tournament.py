"""Phase 2 R3 RSI tests: Multi-Hypothesis Worktree Tournament.

Verifies:
- Runs competing strategies in parallel isolated detached worktrees.
- Evaluates every candidate through Layer 4 evaluate_rsi_gate and discards losers.
- Picks the Pareto winner (highest call/latency reduction per LOC added) rather
  than a bloated patch with equal or lower impact.
- Returns winner=None when all hypotheses fail the gate.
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


def test_tournament_picks_pareto_winner_and_discards_losers(tmp_path: Path) -> None:
    from distr.core.rsi.tournament import run_hypothesis_tournament

    repo = tmp_path / "repo"
    _init_mini_git_repo(repo)

    # Custom LLM produces:
    # - 'bloated_fix': 12 added lines, valid
    # - 'surgical_fix': 1 added line, valid (higher Pareto efficiency!)
    # - 'protected_fix': touches tts/voice.py -> discarded by gate
    def _fake_llm(prompt: str, model: str) -> tuple[str, str]:
        if "Strategy: bloated_fix" in prompt:
            pad = "\n".join(f"    _x{i} = {i}" for i in range(11))
            return model, json.dumps(
                {"edits": [{"path": "distr/demo.py", "target": "    return 1", "replacement": f"{pad}\n    return 2"}]}
            )
        if "Strategy: surgical_fix" in prompt:
            return model, json.dumps(
                {"edits": [{"path": "distr/demo.py", "target": "    return 1", "replacement": "    return 2"}]}
            )
        return model, json.dumps(
            {"edits": [{"path": "distr/tts/voice.py", "target": "x", "replacement": "y"}]}
        )

    # Inject a custom replay scorer so both valid candidates get an identical 80% call reduction
    # proving Pareto efficiency breaks the tie in favor of surgical_fix (1 LOC vs 12 LOC)
    def _score_override(proposal: dict) -> dict:
        if proposal.get("candidate_scorecard"):
            proposal = dict(proposal)
            proposal["baseline_scorecard"] = dict(
                proposal["baseline_scorecard"], median_tool_calls=10.0, median_latency_ms=10000.0
            )
            proposal["candidate_scorecard"] = dict(
                proposal["candidate_scorecard"], median_tool_calls=2.0, median_latency_ms=2000.0
            )
        return proposal

    result = run_hypothesis_tournament(
        benchmark={"id": "rsi_demo", "observed_calls": 10, "observed_seconds": 10.0},
        target_files=["distr/demo.py"],
        strategies=[
            ("bloated_fix", "Verbose implementation"),
            ("surgical_fix", "1-line surgical fix"),
            ("protected_fix", "Illegal protected edit"),
        ],
        repo_root=repo,
        llm_fn=_fake_llm,
        proposal_postprocess=_score_override,
        skip_tests=True,
        replay_benchmarks=False,
        dry_run=True,
    )

    assert result["approved_count"] == 2
    assert result["discarded_count"] == 1
    assert result["winner"]["strategy_id"] == "surgical_fix"
    assert result["winner_verdict"]["approved"] is True
    assert result["winner"]["pareto_score"] > next(
        c["pareto_score"] for c in result["candidates"] if c["strategy_id"] == "bloated_fix"
    )
    # Main repo untouched
    assert "return 1" in (repo / "distr" / "demo.py").read_text(encoding="utf-8")


def test_tournament_returns_none_when_all_hypotheses_fail_gate(tmp_path: Path) -> None:
    from distr.core.rsi.tournament import run_hypothesis_tournament

    repo = tmp_path / "repo"
    _init_mini_git_repo(repo)

    def _no_gain_llm(prompt: str, model: str) -> tuple[str, str]:
        return model, json.dumps(
            {"edits": [{"path": "distr/demo.py", "target": "    return 1", "replacement": "    return 1  # noop"}]}
        )

    result = run_hypothesis_tournament(
        benchmark={"id": "rsi_noop", "observed_calls": 5, "observed_seconds": 10.0},
        target_files=["distr/demo.py"],
        strategies=[("s1", "try 1"), ("s2", "try 2")],
        repo_root=repo,
        llm_fn=_no_gain_llm,
        skip_tests=True,
        replay_benchmarks=False,
        dry_run=True,
    )
    assert result["winner"] is None
    assert result["approved_count"] == 0
    assert result["discarded_count"] == 2
