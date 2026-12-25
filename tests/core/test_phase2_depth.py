"""Phase 2 (DEPTH Axis): real 3-pillar E2E verifier + Proof-Carrying Ticket Closeout Gate."""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

from distr.core.evals.real_pillars import (
    run_all_pillars,
    verify_code_pillar,
    verify_cutroom_pillar,
    verify_planning_pillar,
)
from distr.core.trust.closeout_gate import evaluate_ticket_closeout


def test_real_code_pillar_end_to_end():
    res = verify_code_pillar()
    assert res["ok"] is True, res
    assert res["bug_reproduced"] is True
    assert res["fixed_ok"] is True
    assert res["graph_hits"] >= 1
    assert res["proof_verified"] is True


def test_real_planning_pillar_end_to_end():
    res = verify_planning_pillar()
    assert res["ok"] is True, res
    assert res["design_lint_ok"] is True
    assert res["design_cli_pin_ok"] is True
    assert res["design_inspect_ok"] is True
    assert res["untracked_components_detected"] >= 1


def test_real_cutroom_pillar_end_to_end():
    res = verify_cutroom_pillar()
    assert res["ok"] is True, res
    assert res["resolution"] == "1280x720"
    assert res["video_codec"] == "h264"
    assert res["audio_codec"] == "aac"
    assert res["duration_s"] >= 0.9


def test_run_all_pillars_passes():
    report = run_all_pillars()
    assert report["ok"] is True, report
    assert set(report["pillars"].keys()) == {"code", "planning", "cutroom"}


def test_closeout_gate_refuses_empty_claims(tmp_path):
    decision = evaluate_ticket_closeout(
        ticket_id=42,
        summary="Shipped feature",
        root=tmp_path,
        claims=[],
    )
    assert decision["allowed"] is False
    assert decision["reason"] == "no_claims_provided"
    assert "UNPROVEN" in decision["rendered_text"]


def test_closeout_gate_accepts_verified_and_rejects_tampered(tmp_path):
    target = tmp_path / "app.py"
    target.write_text("VALUE = 1\n", encoding="utf-8")
    good_sha = hashlib.sha256(target.read_bytes()).hexdigest()

    ok_decision = evaluate_ticket_closeout(
        ticket_id=101,
        summary="Updated app.py and passed check",
        root=tmp_path,
        claims=[
            {
                "kind": "file_hash",
                "statement": "app.py matches expected content",
                "evidence": {"path": "app.py", "sha256": good_sha},
            },
            {
                "kind": "test_run",
                "statement": "Python check exits 0",
                "evidence": {"command": [sys.executable, "-c", "print('ok')"], "expected_exit": 0, "passed": True},
            },
        ],
    )
    assert ok_decision["allowed"] is True, ok_decision
    assert ok_decision["verified_count"] == 2
    assert ok_decision["unproven_count"] == 0

    # Tamper with file: closeout gate must fail closed and render UNPROVEN
    bad_decision = evaluate_ticket_closeout(
        ticket_id=102,
        summary="Claimed hash that does not match",
        root=tmp_path,
        claims=[
            {
                "kind": "file_hash",
                "statement": "app.py matches wrong hash",
                "evidence": {"path": "app.py", "sha256": "0" * 64},
            }
        ],
    )
    assert bad_decision["allowed"] is False
    assert bad_decision["unproven_count"] == 1
    assert "UNPROVEN" in bad_decision["rendered_text"]
