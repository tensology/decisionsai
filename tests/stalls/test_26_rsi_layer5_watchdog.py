"""Layer 5 RSI tests: Pre-Verified Evidence Packet & 7-Day Drift Watchdog.

Verifies:
- Approval evidence packet packages diff + before/after fitness numbers only for
  gate-approved proposals, enforces approval_required=True / auto_merge=False,
  and redacts secrets/PII.
- 7-day drift watchdog detects post-merge pass_rate, ratchet, or >= 15% call/latency
  regressions, emits a human-gated revert proposal, and records negative memory
  (both local JSONL and optional MemPalace drawer callback) to prevent oscillation.
- Known negative pattern lookup blocks re-proposing the same failed fingerprint.
- CLI contract for scripts/rsi_watchdog.py (--json, --dry-run, exit codes 0/1/2).
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "rsi_watchdog.py"


def _approved_proposal_and_verdict() -> tuple[dict, dict]:
    proposal = {
        "schema": "decisionsai-rsi-proposal-v1",
        "benchmark_id": "rsi_blind_repeat_lookup_google_workspace_find_and_read_email",
        "status": "evaluated",
        "changed_files": ["distr/core/agent/tools/integrations/google_workspace_tool.py"],
        "diff": "--- a/google_workspace_tool.py\n+++ b/google_workspace_tool.py\n+alias\n",
        "baseline_scorecard": {
            "pass_rate": 1.0,
            "median_tool_calls": 8.0,
            "median_latency_ms": 120000.0,
            "token_cost_microusd": 4000,
            "ratchet_ok": True,
            "fitness_ok": True,
        },
        "candidate_scorecard": {
            "pass_rate": 1.0,
            "median_tool_calls": 2.0,
            "median_latency_ms": 12000.0,
            "token_cost_microusd": 1000,
            "ratchet_ok": True,
            "fitness_ok": True,
        },
    }
    verdict = {
        "schema": "decisionsai-rsi-gate-v1",
        "benchmark_id": proposal["benchmark_id"],
        "approved": True,
        "decision": "approve",
        "reasons": [],
        "call_reduction_pct": 75.0,
        "latency_reduction_pct": 90.0,
    }
    return proposal, verdict


def test_build_approval_packet_requires_gate_approval_and_writes_redacted_packet(tmp_path: Path) -> None:
    from distr.core.rsi.watchdog import build_approval_packet

    proposal, verdict = _approved_proposal_and_verdict()
    proposal["diff"] += "# leak alice@example.com api_key=sk-secret1234567890abcdef\n"

    # Unapproved verdict must be refused
    bad_verdict = dict(verdict, approved=False, decision="discard", reasons=["ratchet_regressed"])
    refused = build_approval_packet(proposal, bad_verdict, out_dir=tmp_path, dry_run=True)
    assert refused["ready_for_approval"] is False
    assert refused["auto_merge"] is False

    # Approved verdict builds redacted packet with markdown summary
    pkt = build_approval_packet(proposal, verdict, out_dir=tmp_path, dry_run=False)
    assert pkt["ready_for_approval"] is True
    assert pkt["approval_required"] is True
    assert pkt["auto_merge"] is False
    assert Path(pkt["packet_json_path"]).is_file()
    assert Path(pkt["packet_md_path"]).is_file()

    serialized = json.dumps(pkt) + Path(pkt["packet_md_path"]).read_text(encoding="utf-8")
    assert "alice@example.com" not in serialized
    assert "sk-secret1234567890abcdef" not in serialized
    assert "75.0%" in serialized


def test_drift_watchdog_detects_regression_records_negative_memory_and_prevents_oscillation(tmp_path: Path) -> None:
    from distr.core.rsi.watchdog import check_post_merge_drift, is_known_negative_pattern

    baseline = {
        "pass_rate": 1.0,
        "median_tool_calls": 2.0,
        "median_latency_ms": 10000.0,
        "ratchet_ok": True,
        "fitness_ok": True,
    }
    healthy = {
        "pass_rate": 1.0,
        "median_tool_calls": 2.0,
        "median_latency_ms": 10500.0,
        "ratchet_ok": True,
        "fitness_ok": True,
    }
    drifted = {
        "pass_rate": 0.92,
        "median_tool_calls": 4.0,
        "median_latency_ms": 25000.0,
        "ratchet_ok": True,
        "fitness_ok": False,
    }
    neg_file = tmp_path / "negative_memory.jsonl"
    mp_calls: list[dict] = []

    def _fake_mempalace(**kwargs) -> None:
        mp_calls.append(kwargs)

    # Healthy check -> no drift, no negative memory written
    ok_res = check_post_merge_drift(
        benchmark_id="rsi_email_lookup",
        merged_commit="abc1234",
        patch_fingerprint="fp_001",
        baseline_scorecard=baseline,
        current_scorecard=healthy,
        negative_memory_path=neg_file,
        mempalace_writer=_fake_mempalace,
        dry_run=False,
    )
    assert ok_res["drift_detected"] is False
    assert ok_res["revert_proposal"] is None
    assert not neg_file.exists()
    assert mp_calls == []

    # Drifted check -> drift detected, revert proposal generated, negative memory written
    bad_res = check_post_merge_drift(
        benchmark_id="rsi_email_lookup",
        merged_commit="abc1234",
        patch_fingerprint="fp_001",
        baseline_scorecard=baseline,
        current_scorecard=drifted,
        negative_memory_path=neg_file,
        mempalace_writer=_fake_mempalace,
        dry_run=False,
    )
    assert bad_res["drift_detected"] is True
    assert bad_res["revert_proposal"]["target_commit"] == "abc1234"
    assert bad_res["revert_proposal"]["requires_human_approval"] is True
    assert neg_file.is_file()
    assert len(mp_calls) == 1
    assert mp_calls[0]["wing"] == "decisionsai"
    assert mp_calls[0]["room"] == "rsi-negative-memory"

    # Anti-oscillation lookup must recognize this (benchmark_id, patch_fingerprint)
    assert is_known_negative_pattern("rsi_email_lookup", "fp_001", negative_memory_path=neg_file) is True
    assert is_known_negative_pattern("rsi_email_lookup", "fp_999", negative_memory_path=neg_file) is False


def test_cli_watchdog_packet_and_drift_contracts(tmp_path: Path) -> None:
    proposal, verdict = _approved_proposal_and_verdict()
    prop_f = tmp_path / "prop.json"
    verd_f = tmp_path / "verd.json"
    prop_f.write_text(json.dumps(proposal), encoding="utf-8")
    verd_f.write_text(json.dumps(verdict), encoding="utf-8")

    # Packet dry-run -> exit 0, valid JSON, nothing written
    out_pkt = tmp_path / "packets"
    res_pkt = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--packet",
            "--proposal",
            str(prop_f),
            "--verdict",
            str(verd_f),
            "--out",
            str(out_pkt),
            "--dry-run",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_pkt.returncode == 0, res_pkt.stderr
    p_pkt = json.loads(res_pkt.stdout)
    assert p_pkt["packet"]["ready_for_approval"] is True
    assert not out_pkt.exists()

    # Drift dry-run with regression -> exit 1, valid JSON, negative memory not written
    base_f = tmp_path / "base.json"
    curr_f = tmp_path / "curr.json"
    base_f.write_text(json.dumps(proposal["candidate_scorecard"]), encoding="utf-8")
    curr_f.write_text(
        json.dumps(dict(proposal["candidate_scorecard"], median_tool_calls=6.0, fitness_ok=False)),
        encoding="utf-8",
    )
    neg_f = tmp_path / "neg.jsonl"
    res_drift = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--drift",
            "--benchmark-id",
            proposal["benchmark_id"],
            "--merged-commit",
            "e5fbc709",
            "--baseline-scorecard",
            str(base_f),
            "--current-scorecard",
            str(curr_f),
            "--negative-memory",
            str(neg_f),
            "--dry-run",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_drift.returncode == 1
    p_drift = json.loads(res_drift.stdout)
    assert p_drift["drift"]["drift_detected"] is True
    assert not neg_f.exists()
