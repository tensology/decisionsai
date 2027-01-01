"""Layer 2 RSI tests: Unified RSI Fitness Scorecard.

Verifies:
- Unified fitness vector computation (pass_rate, median_tool_calls,
  median_latency_ms, token_cost_microusd, ratchet_ok).
- Code ratchet evaluation on a synthetic repo root (detects ceiling violations).
- Scorecard comparison (baseline vs candidate deltas & regression detection).
- CLI contract for scripts/rsi_scorecard.py (--json, --dry-run, exit codes 0/1/2).
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "rsi_scorecard.py"


def _sample_benchmarks() -> list[dict]:
    return [
        {
            "id": "rsi_blind_repeat_lookup_google_workspace_find_and_read_email",
            "family": "tool_lookup",
            "failure_class": "blind_repeat_lookup",
            "tool_or_module": "google_workspace.find_and_read_email",
            "observed_calls": 8,
            "observed_seconds": 120.0,
            "target_calls": 1,
            "target_seconds": 3.0,
            "impact_score": 2880.0,
            "token_cost_microusd": 4500,
        },
        {
            "id": "rsi_unknown_action_loop_google_workspace_search_emails",
            "family": "tool_contract",
            "failure_class": "unknown_action_loop",
            "tool_or_module": "google_workspace.search_emails",
            "observed_calls": 4,
            "observed_seconds": 60.0,
            "target_calls": 1,
            "target_seconds": 2.0,
            "impact_score": 960.0,
            "token_cost_microusd": 1500,
        },
    ]


def test_compute_scorecard_vector_and_ratchet_regression(tmp_path: Path) -> None:
    from distr.core.rsi.scorecard import check_code_ratchet, compute_scorecard

    # Synthetic mini-repo with a passing ratchet baseline
    distr_dir = tmp_path / "distr"
    policies_dir = tmp_path / "policies"
    distr_dir.mkdir(parents=True)
    policies_dir.mkdir(parents=True)
    (distr_dir / "small.py").write_text("x = 1\n" * 10, encoding="utf-8")
    (policies_dir / "code_ratchet_baseline.json").write_text(
        json.dumps(
            {
                "schema": "decisionsai-code-ratchet-v1",
                "max_new_file_lines": 50,
                "total_python_lines": 10,
                "ceilings": {},
            }
        ),
        encoding="utf-8",
    )

    sc = compute_scorecard(
        repo_root=tmp_path,
        benchmarks=_sample_benchmarks(),
        skip_tests=True,
    )
    assert sc["schema"] == "decisionsai-rsi-scorecard-v1"
    assert sc["ratchet_ok"] is True
    assert sc["fitness_ok"] is True
    assert sc["median_tool_calls"] == 6.0
    assert sc["median_latency_ms"] == 90000.0
    assert sc["token_cost_microusd"] == 6000
    assert sc["benchmarks"]["count"] == 2

    # Violate max_new_file_lines -> ratchet_ok must flip to False
    (distr_dir / "bloated.py").write_text("y = 2\n" * 60, encoding="utf-8")
    ratchet_bad = check_code_ratchet(repo_root=tmp_path)
    assert ratchet_bad["ok"] is False
    assert ratchet_bad["regressions_count"] == 1


def test_compare_scorecards_detects_improvement_and_regression() -> None:
    from distr.core.rsi.scorecard import compare_scorecards

    baseline = {
        "pass_rate": 1.0,
        "median_tool_calls": 8.0,
        "median_latency_ms": 120000.0,
        "token_cost_microusd": 6000,
        "ratchet_ok": True,
        "fitness_ok": True,
    }
    better = {
        "pass_rate": 1.0,
        "median_tool_calls": 2.0,
        "median_latency_ms": 10000.0,
        "token_cost_microusd": 1500,
        "ratchet_ok": True,
        "fitness_ok": True,
    }
    worse = {
        "pass_rate": 0.95,
        "median_tool_calls": 2.0,
        "median_latency_ms": 10000.0,
        "token_cost_microusd": 1500,
        "ratchet_ok": False,
        "fitness_ok": False,
    }

    diff_good = compare_scorecards(baseline, better)
    assert diff_good["regressions"] == []
    assert diff_good["improved"] is True
    assert diff_good["call_reduction_pct"] == 75.0

    diff_bad = compare_scorecards(baseline, worse)
    assert diff_bad["improved"] is False
    assert "pass_rate_regressed" in diff_bad["regressions"]
    assert "ratchet_regressed" in diff_bad["regressions"]


def test_cli_scorecard_dry_run_and_write_contract(tmp_path: Path) -> None:
    # Seed benchmarks directory with one benchmark JSON
    bench_dir = tmp_path / "benchmarks"
    bench_dir.mkdir()
    (bench_dir / "001_bench.json").write_text(json.dumps(_sample_benchmarks()[0]), encoding="utf-8")

    # Seed mini-repo for fast ratchet check
    (tmp_path / "distr").mkdir()
    (tmp_path / "distr" / "ok.py").write_text("a = 1\n" * 5, encoding="utf-8")
    (tmp_path / "policies").mkdir()
    (tmp_path / "policies" / "code_ratchet_baseline.json").write_text(
        json.dumps({"max_new_file_lines": 50, "total_python_lines": 5, "ceilings": {}}),
        encoding="utf-8",
    )

    out_dir = tmp_path / "scorecards_out"

    # Dry-run: exit 0, valid JSON, does not create out_dir
    res = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--repo-root",
            str(tmp_path),
            "--benchmarks-dir",
            str(bench_dir),
            "--skip-tests",
            "--out",
            str(out_dir),
            "--dry-run",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    payload = json.loads(res.stdout)
    assert payload["ok"] is True
    assert payload["dry_run"] is True
    assert payload["scorecard"]["ratchet_ok"] is True
    assert payload["scorecard"]["median_tool_calls"] == 8.0
    assert not out_dir.exists()

    # Non-dry-run: writes scorecard JSON file
    res_write = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--repo-root",
            str(tmp_path),
            "--benchmarks-dir",
            str(bench_dir),
            "--skip-tests",
            "--out",
            str(out_dir),
            "--label",
            "baseline",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_write.returncode == 0, res_write.stderr
    payload_write = json.loads(res_write.stdout)
    assert payload_write["written_file"]
    assert Path(payload_write["written_file"]).is_file()

    # Trigger ratchet failure -> CLI must return exit code 1
    (tmp_path / "distr" / "too_big.py").write_text("b = 1\n" * 60, encoding="utf-8")
    res_fail = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--repo-root",
            str(tmp_path),
            "--benchmarks-dir",
            str(bench_dir),
            "--skip-tests",
            "--dry-run",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_fail.returncode == 1
    payload_fail = json.loads(res_fail.stdout)
    assert payload_fail["scorecard"]["fitness_ok"] is False
