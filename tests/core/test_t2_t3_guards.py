"""Phase T2 & T3 tests: Atomic Kanban State Guard + Billing-Wall Failover."""

from __future__ import annotations

from distr.core.kanban.state_guard import audit_board_ghost_cards, validate_lane_transition
from distr.core.workflow.billing_guard import is_billing_wall_error, resolve_billing_failover


def test_t2_blocks_cancelled_or_failed_run_from_entering_qa():
    for bad in ("cancelled", "failed", "interrupted", "running", ""):
        res = validate_lane_transition(target_lane="QA", run_status=bad)
        assert res["allowed"] is False, (bad, res)
        assert res["recommended_lane"] == "In Progress"


def test_t2_blocks_audit_violation_and_unproven_closeout():
    v1 = validate_lane_transition(target_lane="QA", run_status="completed", read_only_violated=True)
    assert v1["allowed"] is False
    assert v1["reason"] == "audit_violation_reverted"

    v2 = validate_lane_transition(
        target_lane="Complete",
        run_status="completed",
        proof_decision={"allowed": False, "reason": "unproven_claims"},
    )
    assert v2["allowed"] is False
    assert v2["reason"] == "unproven_claims"

    ok = validate_lane_transition(
        target_lane="QA",
        run_status="completed",
        proof_decision={"allowed": True, "reason": "verified"},
    )
    assert ok["allowed"] is True


def test_t2_ghost_card_audit_finds_cancelled_card_in_qa():
    tickets = [
        {"id": 1, "title": "Clean done", "lane": "QA", "last_run_status": "completed"},
        {"id": 2, "title": "Ghost card", "lane": "QA", "last_run_status": "cancelled"},
        {"id": 3, "title": "Active work", "lane": "In Progress", "last_run_status": "running"},
    ]
    ghosts = audit_board_ghost_cards(tickets)
    assert len(ghosts) == 1
    assert ghosts[0]["ticket_id"] == 2
    assert ghosts[0]["recommended_lane"] == "In Progress"


def test_t3_detects_billing_wall_and_fails_over_or_pauses():
    err = "HTTP 402: insufficient credits - requested 32000 tokens, can only afford 5000 tokens"
    assert is_billing_wall_error(err) is True
    assert is_billing_wall_error("SyntaxError: invalid syntax") is False

    # Auto-failover to backup/local model
    fo = resolve_billing_failover(
        err,
        failed_provider="openrouter",
        candidates=[
            {"provider": "openrouter", "model": "claude-sonnet"},
            {"provider": "ollama", "model": "qwen2.5-coder:32b"},
        ],
        allow_fallback=True,
    )
    assert fo["action"] == "failover"
    assert fo["next_candidate"]["provider"] == "ollama"

    # Pause cleanly when no fallback is allowed
    paused = resolve_billing_failover(
        err,
        failed_provider="openrouter",
        candidates=[{"provider": "ollama", "model": "qwen2.5-coder:32b"}],
        allow_fallback=False,
    )
    assert paused["action"] == "pause_waiting_billing"
    assert paused["target_state"] == "waiting_on_billing"
    assert "Top up" in paused["alert"]
