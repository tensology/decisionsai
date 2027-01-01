"""Phase 2 R2 RSI tests: Autonomous Patch Synthesizer.

Verifies:
- Strict model allowlist (Flash + Gemini Neon only; rejects local qwen).
- Synthesis inside an isolated detached worktree with bounded self-repair
  (recovers on round 2 after a failed round 1 edit, escalating model).
- Protected-path guardrail rejects LLM-generated edits targeting TTS/voice/P1.
- Budget cap enforcement (never exceeds max_llm_calls / max_repair_rounds).
- Negative memory is injected into the synthesis prompt and secrets are redacted.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
import pytest


def _init_mini_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "distr").mkdir()
    (repo / "distr" / "calc.py").write_text("def compute():\n    return 1\n", encoding="utf-8")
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


def test_model_allowlist_rejects_qwen_and_unknown_models() -> None:
    from distr.core.rsi.synthesizer import validate_rsi_model

    assert validate_rsi_model("deepseek/deepseek-v4.1-flash-1214") == "deepseek/deepseek-v4.1-flash-1214"
    assert validate_rsi_model("gemini-neon") == "gemini-neon"
    with pytest.raises(ValueError, match="allowlist"):
        validate_rsi_model("qwen3:32b")
    with pytest.raises(ValueError, match="allowlist"):
        validate_rsi_model("ollama/qwen2.5-coder")


def test_synthesizer_self_repairs_across_rounds_and_escalates_model(tmp_path: Path) -> None:
    from distr.core.rsi.synthesizer import synthesize_rsi_proposal

    repo = tmp_path / "repo"
    _init_mini_git_repo(repo)
    neg_mem = tmp_path / "negative_memory.jsonl"
    neg_mem.write_text(
        json.dumps({"benchmark_id": "rsi_calc", "summary": "Avoid naive caching"}) + "\n",
        encoding="utf-8",
    )

    seen_prompts: list[str] = []
    seen_models: list[str] = []

    def _fake_llm(prompt: str, model: str) -> tuple[str, str]:
        seen_prompts.append(prompt)
        seen_models.append(model)
        if len(seen_models) == 1:
            # Round 1: returns a broken target that fails to apply -> triggers repair round 2
            return model, json.dumps(
                {"edits": [{"path": "distr/calc.py", "target": "NONEXISTENT", "replacement": "return 2"}]}
            )
        # Round 2: returns a valid minimal edit
        return model, json.dumps(
            {"edits": [{"path": "distr/calc.py", "target": "return 1", "replacement": "return 42"}]}
        )

    proposal = synthesize_rsi_proposal(
        benchmark={
            "id": "rsi_calc",
            "failure_class": "slow_serial_tool",
            "tool_or_module": "calc.compute",
            "observed_calls": 5,
            "observed_seconds": 25.0,
            "repro_trace_summary": "Contact alice@example.com api_key=sk-secret1234567890abcdef",
        },
        target_files=["distr/calc.py"],
        repo_root=repo,
        strategy_id="concurrency",
        negative_memory_path=neg_mem,
        llm_fn=_fake_llm,
        skip_tests=True,
        replay_benchmarks=False,
        dry_run=True,
    )

    assert proposal["status"] == "evaluated"
    assert proposal["llm_calls"] == 2
    assert proposal["repair_rounds"] == 1
    assert seen_models[0] == "deepseek/deepseek-v4.1-flash-1214"
    assert seen_models[1] != seen_models[0]  # escalated to Gemini Neon on repair
    assert "Avoid naive caching" in seen_prompts[0]
    assert "alice@example.com" not in seen_prompts[0]
    assert "sk-secret1234567890abcdef" not in seen_prompts[0]
    assert "+    return 42" in proposal["diff"]
    # Main repo must remain completely untouched
    assert "return 1" in (repo / "distr" / "calc.py").read_text(encoding="utf-8")


def test_synthesizer_blocks_protected_path_and_respects_budget_cap(tmp_path: Path) -> None:
    from distr.core.rsi.synthesizer import synthesize_rsi_proposal

    repo = tmp_path / "repo"
    _init_mini_git_repo(repo)
    calls = {"n": 0}

    def _bad_llm(prompt: str, model: str) -> tuple[str, str]:
        calls["n"] += 1
        return model, json.dumps(
            {"edits": [{"path": "distr/tts/voice.py", "target": "a", "replacement": "b"}]}
        )

    proposal = synthesize_rsi_proposal(
        benchmark={"id": "rsi_bad", "observed_calls": 3, "observed_seconds": 10.0},
        target_files=["distr/calc.py"],
        repo_root=repo,
        llm_fn=_bad_llm,
        max_repair_rounds=2,
        max_llm_calls=2,
        skip_tests=True,
        replay_benchmarks=False,
        dry_run=True,
    )
    assert proposal["status"] == "rejected_protected_path"
    assert calls["n"] == 1  # stops immediately on protected path violation
