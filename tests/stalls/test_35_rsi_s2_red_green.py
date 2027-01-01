"""Phase 3 S2 RSI tests: Universal Red-First Test Proof (Auto-Generated Replay).

Verifies:
- A generated test that FAILS on unpatched HEAD and PASSES after the candidate
  edits inside the isolated detached worktree marks verified=True and sets
  eliminated_failure_class on the proposal so Layer 4's gate approves it.
- A tautological test that ALREADY PASSES on unpatched HEAD is rejected
  (reason='test_passed_on_baseline').
- Protected test paths are blocked before writing.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path


def _init_mini_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "distr").mkdir()
    (repo / "distr" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "distr" / "buggy.py").write_text("def double(x: int) -> int:\n    return x\n", encoding="utf-8")
    (repo / "tests").mkdir()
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


def test_synthesizer_universal_red_green_proof_unlocks_layer4_gate(tmp_path: Path) -> None:
    from distr.core.rsi.gate import evaluate_rsi_gate
    from distr.core.rsi.synthesizer import synthesize_rsi_proposal

    repo = tmp_path / "repo"
    _init_mini_git_repo(repo)

    def _fake_llm(prompt: str, model: str) -> tuple[str, str]:
        return model, json.dumps(
            {
                "test_file": "tests/test_double_red_green.py",
                "test_content": (
                    "from distr.buggy import double\n"
                    "def test_double_works():\n"
                    "    assert double(21) == 42\n"
                ),
                "edits": [
                    {"path": "distr/buggy.py", "target": "return x", "replacement": "return x * 2"}
                ],
            }
        )

    proposal = synthesize_rsi_proposal(
        benchmark={
            "id": "rsi_novel_bug_double",
            "failure_class": "clarification_tool_drop",
            "tool_or_module": "distr.buggy.double",
            "observed_calls": 3,
            "observed_seconds": 15.0,
        },
        target_files=["distr/buggy.py"],
        repo_root=repo,
        llm_fn=_fake_llm,
        skip_tests=True,
        replay_benchmarks=False,
        dry_run=True,
    )

    assert proposal["status"] == "evaluated"
    assert proposal["red_green_proof"]["verified"] is True
    assert proposal["red_green_proof"]["red_failed"] is True
    assert proposal["red_green_proof"]["green_passed"] is True
    assert proposal["eliminated_failure_class"] == "clarification_tool_drop"

    # Layer 4 gate MUST approve this novel failure class via eliminated_failure_class
    verdict = evaluate_rsi_gate(proposal)
    assert verdict["approved"] is True
    assert verdict["eliminated_failure_class"] == "clarification_tool_drop"

    # Main repo untouched
    assert "return x\n" in (repo / "distr" / "buggy.py").read_text(encoding="utf-8")


def test_red_green_rejects_tautological_test_that_passes_on_unpatched_head(tmp_path: Path) -> None:
    from distr.core.rsi.proposer import isolated_experiment_worktree
    from distr.core.rsi.red_green import verify_red_green_in_worktree

    repo = tmp_path / "repo"
    _init_mini_git_repo(repo)

    with isolated_experiment_worktree(repo) as wt:
        res = verify_red_green_in_worktree(
            wt,
            test_rel_path="tests/test_tautology.py",
            test_content="def test_always_true():\n    assert True\n",
            apply_fix_fn=lambda _w: None,
        )
    assert res["verified"] is False
    assert res["red_failed"] is False
    assert res["reason"] == "test_passed_on_baseline"
