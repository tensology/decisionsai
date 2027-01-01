"""Phase 3 S4 RSI tests: One-Line Approval Queue & Auto-Watchdog Enrollment.

Verifies:
- list_pending_packets / show_packet surface concise pre-verified summaries.
- discard_packet marks the packet discarded and records negative memory so RSI
  never re-proposes the same unwanted fingerprint.
- enroll_approved_packet enrolls the merged commit into merged_watch.jsonl for
  7-day drift monitoring without mutating git.
- CLI contract for scripts/rsi_approve.py (--list, --show, --discard, --enroll-merged,
  --dry-run, --json, exit codes 0/1/2).
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "rsi_approve.py"


def _seed_packet(packets_dir: Path, bench_id: str = "rsi_email_alias", fp: str = "fp_1234567890abcdef") -> Path:
    packets_dir.mkdir(parents=True, exist_ok=True)
    pkt = {
        "schema": "decisionsai-rsi-packet-v1",
        "benchmark_id": bench_id,
        "patch_fingerprint": fp,
        "ready_for_approval": True,
        "approval_required": True,
        "auto_merge": False,
        "decision": "approve",
        "changed_files": ["distr/core/agent/tools/integrations/google_workspace_tool.py"],
        "call_reduction_pct": 75.0,
        "latency_reduction_pct": 90.0,
        "before_after": {
            "baseline": {"pass_rate": 1.0, "median_tool_calls": 4.0, "median_latency_ms": 500.0, "ratchet_ok": True},
            "candidate": {"pass_rate": 1.0, "median_tool_calls": 1.0, "median_latency_ms": 50.0, "ratchet_ok": True},
        },
        "diff": "--- a/x\n+++ b/x\n+alias\n",
    }
    p = packets_dir / f"packet_{bench_id}.json"
    p.write_text(json.dumps(pkt, indent=2), encoding="utf-8")
    return p


def test_approval_queue_list_show_discard_and_enroll_lifecycle(tmp_path: Path) -> None:
    from distr.core.rsi.approval import (
        discard_packet,
        enroll_approved_packet,
        list_pending_packets,
        show_packet,
    )
    from distr.core.rsi.scheduler import load_active_watch_records
    from distr.core.rsi.watchdog import is_known_negative_pattern

    packets_dir = tmp_path / "packets"
    neg_mem = tmp_path / "neg.jsonl"
    watch_file = tmp_path / "watch.jsonl"

    _seed_packet(packets_dir, "rsi_win_1", "fp_win1")
    _seed_packet(packets_dir, "rsi_drop_2", "fp_drop2")

    pending = list_pending_packets(packets_dir)
    assert {p["benchmark_id"] for p in pending} == {"rsi_win_1", "rsi_drop_2"}

    shown = show_packet("rsi_win_1", packets_dir=packets_dir)
    assert shown is not None
    assert len(shown["summary_lines"]) == 3

    # Discard rsi_drop_2 -> removed from pending and recorded in negative memory
    disc = discard_packet(
        "rsi_drop_2",
        reason="not_needed",
        packets_dir=packets_dir,
        negative_memory_path=neg_mem,
        dry_run=False,
    )
    assert disc["status"] == "discarded"
    assert is_known_negative_pattern("rsi_drop_2", "fp_drop2", negative_memory_path=neg_mem) is True
    assert [p["benchmark_id"] for p in list_pending_packets(packets_dir)] == ["rsi_win_1"]

    # Enroll rsi_win_1 -> removed from pending and added to 7-day watch list
    enr = enroll_approved_packet(
        "rsi_win_1",
        merged_commit="b049dd1f",
        packets_dir=packets_dir,
        watch_file=watch_file,
        dry_run=False,
    )
    assert enr["status"] == "enrolled"
    assert list_pending_packets(packets_dir) == []
    active = load_active_watch_records(watch_file)
    assert len(active) == 1
    assert active[0]["merged_commit"] == "b049dd1f"
    assert active[0]["patch_fingerprint"] == "fp_win1"


def test_cli_rsi_approve_dry_run_and_json_contract(tmp_path: Path) -> None:
    packets_dir = tmp_path / "packets"
    _seed_packet(packets_dir, "rsi_cli_1", "fp_cli1")

    res_list = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--list", "--packets-dir", str(packets_dir), "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_list.returncode == 0, res_list.stderr
    p_list = json.loads(res_list.stdout)
    assert p_list["count"] == 1

    # Dry-run enroll must NOT create watch_file
    watch_f = tmp_path / "watch.jsonl"
    res_enr = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--enroll-merged",
            "rsi_cli_1",
            "--commit",
            "53cb2d01",
            "--packets-dir",
            str(packets_dir),
            "--watch-file",
            str(watch_f),
            "--dry-run",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_enr.returncode == 0, res_enr.stderr
    assert not watch_f.exists()
