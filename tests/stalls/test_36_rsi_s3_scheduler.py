"""Phase 3 S3 RSI tests: Scheduled Nightly + Watchdog Runner Integration.

Verifies:
- Nightly 06:00 window gate skips outside window unless force=True.
- Non-blocking flock prevents overlapping scheduled RSI runs.
- Enrolling a merged RSI commit into merged_watch.jsonl automatically feeds
  active (< 7d) watch records into run_rsi_loop drift checks (and expires > 7d).
- scripts/rsi_loop.py supports --scheduled and exits 0 cleanly when skipped.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import fcntl
import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "rsi_loop.py"


def test_scheduler_window_gate_and_flock_serialization(tmp_path: Path) -> None:
    from distr.core.rsi.scheduler import run_scheduled_rsi_pass

    lock_file = tmp_path / "scheduler.lock"
    watch_file = tmp_path / "merged_watch.jsonl"

    # Outside 06:00-06:29 window -> skipped
    noon = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
    res_skip = run_scheduled_rsi_pass(
        scheduled=True,
        now=noon,
        lock_file=lock_file,
        watch_file=watch_file,
        benchmarks=[],
        skip_tests=True,
        replay_benchmarks=False,
        dry_run=True,
    )
    assert res_skip["ran"] is False
    assert res_skip["skipped"] == "outside_nightly_window"

    # Inside 06:05 window, but lock already held -> skipped cleanly
    morning = datetime(2027, 1, 1, 6, 5, tzinfo=timezone.utc)
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    with lock_file.open("a+") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        res_locked = run_scheduled_rsi_pass(
            scheduled=True,
            now=morning,
            lock_file=lock_file,
            watch_file=watch_file,
            benchmarks=[],
            skip_tests=True,
            replay_benchmarks=False,
            dry_run=True,
        )
        fcntl.flock(held.fileno(), fcntl.LOCK_UN)
    assert res_locked["ran"] is False
    assert res_locked["skipped"] == "already_running"

    # Inside window and unlocked -> executes
    res_ran = run_scheduled_rsi_pass(
        scheduled=True,
        now=morning,
        lock_file=lock_file,
        watch_file=watch_file,
        benchmarks=[],
        skip_tests=True,
        replay_benchmarks=False,
        dry_run=True,
    )
    assert res_ran["ran"] is True
    assert res_ran["skipped"] is None


def test_watch_list_enrollment_runs_drift_checks_and_expires_after_7_days(tmp_path: Path) -> None:
    from distr.core.rsi.scheduler import (
        enroll_merged_commit,
        load_active_watch_records,
        run_scheduled_rsi_pass,
    )

    watch_file = tmp_path / "merged_watch.jsonl"
    now = datetime(2027, 1, 10, 6, 10, tzinfo=timezone.utc)

    # Active record (2 days old)
    enroll_merged_commit(
        benchmark_id="rsi_recent",
        merged_commit="abc1234",
        baseline_scorecard={"pass_rate": 1.0, "median_tool_calls": 1.0, "median_latency_ms": 1000.0, "ratchet_ok": True, "fitness_ok": True},
        enrolled_at_utc=(now - timedelta(days=2)).isoformat(timespec="seconds"),
        watch_file=watch_file,
    )
    # Expired record (10 days old)
    enroll_merged_commit(
        benchmark_id="rsi_old",
        merged_commit="old9999",
        baseline_scorecard={"pass_rate": 1.0, "median_tool_calls": 1.0, "median_latency_ms": 1000.0, "ratchet_ok": True, "fitness_ok": True},
        enrolled_at_utc=(now - timedelta(days=10)).isoformat(timespec="seconds"),
        watch_file=watch_file,
    )

    active = load_active_watch_records(watch_file, now_utc=now)
    assert [r["benchmark_id"] for r in active] == ["rsi_recent"]

    # Run scheduled pass with a drifted current scorecard -> surfaces drift alert
    res = run_scheduled_rsi_pass(
        scheduled=False,
        now=now,
        lock_file=tmp_path / "s.lock",
        watch_file=watch_file,
        benchmarks=[],
        current_scorecard_override={"pass_rate": 0.85, "median_tool_calls": 5.0, "median_latency_ms": 20000.0, "ratchet_ok": True, "fitness_ok": False},
        skip_tests=True,
        replay_benchmarks=False,
        dry_run=True,
    )
    assert res["ran"] is True
    assert len(res["loop"]["drift_alerts"]) == 1
    assert res["loop"]["drift_alerts"][0]["benchmark_id"] == "rsi_recent"


def test_cli_rsi_loop_scheduled_flag_accepts_json_contract(tmp_path: Path) -> None:
    empty_log = tmp_path / "empty.log"
    empty_log.write_text("", encoding="utf-8")
    res = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--scheduled",
            "--log-path",
            str(empty_log),
            "--no-db",
            "--watch-file",
            str(tmp_path / "watch.jsonl"),
            "--skip-tests",
            "--dry-run",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    # Either skipped cleanly (0) or ran with 0 packets (1), never usage error (2)
    assert res.returncode in (0, 1), res.stderr
    payload = json.loads(res.stdout)
    assert payload["ok"] is True
    assert "scheduled" in payload
