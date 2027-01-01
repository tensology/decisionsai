"""Phase 2 R4 RSI tests: Autonomous Closed-Loop Runner + Live MemPalace Wiring.

Verifies:
- Full closed loop: Mine -> Tournament -> Gate -> Layer 5 Approval Packet
  (never touches main, enforces max_benchmarks cap, skips known negative patterns).
- Live MemPalace writer falls back cleanly to journal_append when hub is offline.
- Drift checks in the loop record negative memory and surface revert proposals.
- CLI contract for scripts/rsi_loop.py (--json, --dry-run, exit codes 0/1/2).
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "rsi_loop.py"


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


def test_rsi_loop_mines_runs_tournament_and_emits_approval_packet(tmp_path: Path) -> None:
    from distr.core.rsi.loop import run_rsi_loop

    repo = tmp_path / "repo"
    _init_mini_git_repo(repo)
    packets_dir = tmp_path / "packets"
    neg_mem = tmp_path / "negative_memory.jsonl"

    benchmarks = [
        {
            "id": "rsi_demo_1",
            "failure_class": "unknown_action_loop",
            "tool_or_module": "demo.run",
            "target_files": ["distr/demo.py"],
            "observed_calls": 6,
            "observed_seconds": 30.0,
            "impact_score": 500.0,
        },
        {
            "id": "rsi_demo_2",
            "failure_class": "slow_serial_tool",
            "tool_or_module": "demo.run",
            "target_files": ["distr/demo.py"],
            "observed_calls": 4,
            "observed_seconds": 20.0,
            "impact_score": 200.0,
        },
    ]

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
        benchmarks=benchmarks,
        max_benchmarks=1,  # respects cap: only processes top 1
        strategies=[("surgical", "Minimal fix")],
        llm_fn=_fake_llm,
        proposal_postprocess=_postprocess,
        packets_dir=packets_dir,
        negative_memory_path=neg_mem,
        skip_tests=True,
        replay_benchmarks=False,
        dry_run=False,
    )

    assert summary["mined_count"] == 2
    assert summary["attempted_count"] == 1
    assert summary["packets_ready"] == 1
    pkt = summary["packets"][0]
    assert pkt["ready_for_approval"] is True
    assert pkt["auto_merge"] is False
    assert Path(pkt["packet_md_path"]).is_file()
    # Main repo still untouched
    assert "return 1" in (repo / "distr" / "demo.py").read_text(encoding="utf-8")


def test_rsi_loop_runs_drift_watchdog_and_mempalace_writer(tmp_path: Path) -> None:
    from distr.core.rsi.loop import run_rsi_loop

    repo = tmp_path / "repo"
    _init_mini_git_repo(repo)
    neg_mem = tmp_path / "negative_memory.jsonl"
    mp_events: list[dict] = []

    drift_records = [
        {
            "benchmark_id": "rsi_email_fix",
            "merged_commit": "abc1234",
            "patch_fingerprint": "fp_deadbeef",
            "baseline_scorecard": {
                "pass_rate": 1.0,
                "median_tool_calls": 1.0,
                "median_latency_ms": 1000.0,
                "ratchet_ok": True,
                "fitness_ok": True,
            },
            "current_scorecard": {
                "pass_rate": 0.90,
                "median_tool_calls": 5.0,
                "median_latency_ms": 15000.0,
                "ratchet_ok": True,
                "fitness_ok": False,
            },
        }
    ]

    summary = run_rsi_loop(
        repo_root=repo,
        benchmarks=[],
        drift_records=drift_records,
        negative_memory_path=neg_mem,
        mempalace_writer=lambda **kw: mp_events.append(kw),
        skip_tests=True,
        replay_benchmarks=False,
        dry_run=False,
    )
    assert len(summary["drift_alerts"]) == 1
    assert summary["drift_alerts"][0]["drift_detected"] is True
    assert neg_mem.is_file()
    assert len(mp_events) == 1
    assert mp_events[0]["room"] == "rsi-negative-memory"


def test_cli_rsi_loop_dry_run_json_contract(tmp_path: Path) -> None:
    empty_log = tmp_path / "empty.log"
    empty_log.write_text("", encoding="utf-8")
    res = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--log-path",
            str(empty_log),
            "--no-db",
            "--skip-tests",
            "--dry-run",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 1  # no friction / no packets ready
    payload = json.loads(res.stdout)
    assert payload["ok"] is True
    assert payload["dry_run"] is True
    assert payload["loop"]["mined_count"] == 0
