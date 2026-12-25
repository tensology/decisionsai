"""Phase T4 & T5 tests: Self-Healing Verification Loop + Executive Autopilot Control Plane."""

from __future__ import annotations

from distr.core.ops.autopilot_plane import build_executive_board_summary, format_exception_alert
from distr.core.workflow.verify_recovery import classify_verification_failure, run_self_healing_verification


def test_t4_auto_heals_transient_failure_and_stops_on_deterministic():
    assert classify_verification_failure("HTTP 503 Service Unavailable") == "transient"
    assert classify_verification_failure("AssertionError: expected 200, got 500") == "deterministic"

    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            return False, "Gateway timeout (HTTP 504)"
        return True, "All checks green"

    healed = run_self_healing_verification(flaky, max_retries=2, backoff_s=0.0)
    assert healed["ok"] is True
    assert healed["auto_healed"] is True
    assert healed["attempts"] == 2

    det_calls = {"n": 0}

    def hard_fail():
        det_calls["n"] += 1
        return False, "AssertionError: quote total mismatch"

    failed = run_self_healing_verification(hard_fail, max_retries=2, backoff_s=0.0)
    assert failed["ok"] is False
    assert failed["failure_kind"] == "deterministic"
    assert failed["attempts"] == 1  # did not waste retries on deterministic bug


def test_t5_executive_summary_classifies_all_states_and_alerts_exceptions_only():
    now = 1_700_000_000.0
    items = [
        {"id": 1, "title": "Clean declaration", "lane": "Complete", "run_status": "completed", "proof_verified": True},
        {"id": 2, "title": "Active build", "lane": "In Progress", "run_status": "running", "last_heartbeat_ts": now - 10},
        {"id": 3, "title": "Audit ticket", "lane": "In Progress", "run_status": "failed", "stop_reason": "policy_violation_reverted"},
        {"id": 4, "title": "Ghost QA ticket", "lane": "QA", "run_status": "cancelled"},
        {"id": 5, "title": "Billing paused", "lane": "In Progress", "run_status": "waiting_on_billing"},
        {"id": 6, "title": "Stalled worker", "lane": "In Progress", "run_status": "running", "last_heartbeat_ts": now - 180},
    ]
    summary = build_executive_board_summary(items, now_ts=now, stall_timeout_s=60.0)
    assert summary["healthy"] is False
    assert summary["counts"] == {"running_live": 1, "done_verified": 1, "needs_you": 4}
    action_types = {e["action_type"] for e in summary["needs_you"]}
    assert action_types == {
        "review_quarantined_diff",
        "reconcile_ghost_card",
        "top_up_billing",
        "unstick_stalled_run",
    }
    alert = format_exception_alert(summary)
    assert alert is not None and "4 items" in alert

    clean = build_executive_board_summary(items[:2], now_ts=now, stall_timeout_s=60.0)
    assert clean["healthy"] is True
    assert format_exception_alert(clean) is None
