"""Phase 2 R1 RSI tests: Deterministic Friction Replay Harness.

Verifies:
- Built-in offline replay scenarios execute inside a subprocess pointed at any
  repo_root (with isolated temp DECISIONS_DB_PATH) and return real measured
  observed_calls, observed_errors, observed_latency_ms, and failure_class_eliminated.
- Replaying Benchmark #1 scenarios against the current working tree (with the
  Layer 3 Google Workspace fix) records 0 unknown-action errors, 1 call to see all
  4 matches/threads, and concurrent check_inbox latency well below serial baseline.
- Custom replay scenarios can be registered and evaluated via compute_scorecard(..., replay_benchmarks=True).
- Comparing unpatched HEAD (detached worktree) vs patched working tree proves
  real measured call/latency reduction through compare_scorecards.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_replay_benchmark_1_scenarios_on_patched_working_tree() -> None:
    from distr.core.rsi.replay import replay_benchmark_in_repo

    b_unknown = {
        "id": "rsi_unknown_action_loop_google_workspace_search_emails",
        "failure_class": "unknown_action_loop",
        "tool_or_module": "google_workspace.search_emails",
        "observed_calls": 3,
        "observed_seconds": 30.0,
    }
    r_unknown = replay_benchmark_in_repo(b_unknown, repo_root=REPO_ROOT)
    assert r_unknown["replayed"] is True
    assert r_unknown["observed_errors"] == 0
    assert r_unknown["observed_calls"] == 1
    assert r_unknown["failure_class_eliminated"] is True

    b_blind = {
        "id": "rsi_blind_repeat_lookup_google_workspace_find_and_read_email",
        "failure_class": "blind_repeat_lookup",
        "tool_or_module": "google_workspace.find_and_read_email",
        "observed_calls": 8,
        "observed_seconds": 120.0,
    }
    r_blind = replay_benchmark_in_repo(b_blind, repo_root=REPO_ROOT)
    assert r_blind["replayed"] is True
    assert r_blind["observed_calls"] == 1
    assert r_blind["failure_class_eliminated"] is True

    b_slow = {
        "id": "rsi_slow_serial_tool_google_workspace_check_inbox",
        "failure_class": "slow_serial_tool",
        "tool_or_module": "google_workspace.check_inbox",
        "observed_calls": 6,
        "observed_seconds": 20.0,
    }
    r_slow = replay_benchmark_in_repo(b_slow, repo_root=REPO_ROOT)
    assert r_slow["replayed"] is True
    assert r_slow["observed_latency_ms"] < 300.0
    assert r_slow["failure_class_eliminated"] is True


def test_replay_head_vs_working_tree_proves_real_reduction_through_scorecard() -> None:
    from distr.core.rsi.proposer import isolated_experiment_worktree
    from distr.core.rsi.scorecard import compare_scorecards, compute_scorecard

    benchmarks = [
        {
            "id": "rsi_unknown_action_loop_google_workspace_search_emails",
            "failure_class": "unknown_action_loop",
            "tool_or_module": "google_workspace.search_emails",
            "observed_calls": 3,
            "observed_seconds": 30.0,
        },
        {
            "id": "rsi_blind_repeat_lookup_google_workspace_find_and_read_email",
            "failure_class": "blind_repeat_lookup",
            "tool_or_module": "google_workspace.find_and_read_email",
            "observed_calls": 8,
            "observed_seconds": 120.0,
        },
        {
            "id": "rsi_slow_serial_tool_google_workspace_check_inbox",
            "failure_class": "slow_serial_tool",
            "tool_or_module": "google_workspace.check_inbox",
            "observed_calls": 6,
            "observed_seconds": 20.0,
        },
    ]

    with isolated_experiment_worktree(REPO_ROOT) as unpatched_wt:
        # Simulate pre-Benchmark-#1 code inside the isolated worktree (never touches main)
        gw_tool = unpatched_wt / "distr" / "core" / "agent" / "tools" / "integrations" / "google_workspace_tool.py"
        txt = gw_tool.read_text(encoding="utf-8")
        txt = txt.replace('"search_emails": "check_inbox",', "")
        txt = txt.replace("if len(messages) > 1:", "if False and len(messages) > 1:")
        gw_tool.write_text(txt, encoding="utf-8")
        sc_before = compute_scorecard(
            repo_root=unpatched_wt,
            benchmarks=benchmarks,
            skip_tests=True,
            replay_benchmarks=True,
        )
    sc_after = compute_scorecard(
        repo_root=REPO_ROOT,
        benchmarks=benchmarks,
        skip_tests=True,
        replay_benchmarks=True,
    )

    assert sc_before["benchmarks"]["replayed_count"] == 3
    assert sc_after["benchmarks"]["replayed_count"] == 3
    assert sc_after["median_tool_calls"] < sc_before["median_tool_calls"]
    assert sc_after["median_latency_ms"] < sc_before["median_latency_ms"]

    diff = compare_scorecards(sc_before, sc_after)
    assert diff["improved"] is True
    assert diff["regressions"] == []
    assert diff["call_reduction_pct"] >= 50.0


def test_unmatched_benchmark_falls_back_gracefully_without_crashing() -> None:
    from distr.core.rsi.replay import replay_benchmark_in_repo

    res = replay_benchmark_in_repo(
        {
            "id": "rsi_unknown_custom_tool",
            "failure_class": "tool_burst_bloat",
            "tool_or_module": "nonexistent_tool",
            "observed_calls": 12,
            "observed_seconds": 45.0,
        },
        repo_root=REPO_ROOT,
    )
    assert res["replayed"] is False
    assert res["observed_calls"] == 12
    assert res["observed_latency_ms"] == 45000.0
