"""Stages W3, W4 & W5 tests: Capability Leases + 3-Tier Router + Source-Native Reply Contract."""

from __future__ import annotations

from distr.core.incoming.reply_contract import ReplyContract, build_verified_reply_draft
from distr.core.turn_runtime.tiered_router import route_on_provider_error, select_execution_tier
from distr.core.work_intake.capability_lease import authorize_capability, issue_lease
from distr.core.work_intake.ledger import WorkItemLedger


def test_w3_capability_lease_allows_in_lease_and_blocks_tamper_expiry_and_external():
    lease = issue_lease("item-10", read_only=False, max_usd=0.50, ttl_s=600.0, now_ts=1000.0)
    assert authorize_capability(lease, "write_worktree", spent_usd=0.10, now_ts=1100.0)["allowed"] is True
    assert authorize_capability(lease, "create_reply_draft", spent_usd=0.10, now_ts=1100.0)["allowed"] is True

    # External send outside lease requires explicit approval
    ext = authorize_capability(lease, "send_external", spent_usd=0.10, now_ts=1100.0)
    assert ext["allowed"] is False and ext["requires_approval"] is True

    # Expired lease fails closed
    assert authorize_capability(lease, "read_repo", now_ts=2000.0)["reason"] == "lease_expired"

    # Budget exceeded fails closed
    assert authorize_capability(lease, "read_repo", spent_usd=0.75, now_ts=1100.0)["reason"] == "budget_exceeded"

    # Tampered lease fails closed
    tampered = dict(lease, capabilities=[*lease["capabilities"], "send_external"])
    assert authorize_capability(tampered, "send_external", now_ts=1100.0)["reason"] == "lease_tampered"


def test_w4_tiered_router_uses_tier0_tier1_and_escalates_or_fails_over():
    t0 = select_execution_tier(task_kind="codegraph")
    assert t0["tier"] == 0 and t0["model"] is None

    t1 = select_execution_tier(task_kind="mechanical_edit")
    assert t1["tier"] == 1

    t2_fail = select_execution_tier(task_kind="mechanical_edit", tier1_failed=True)
    assert t2_fail["tier"] == 2 and t2_fail["reason"] == "tier1_verification_failed"

    t2_risk = select_execution_tier(task_kind="mechanical_edit", high_risk=True)
    assert t2_risk["tier"] == 2 and t2_risk["reason"] == "high_risk_scope"

    fo = route_on_provider_error(
        "HTTP 402: insufficient credits",
        failed_provider="openrouter",
        fallback_candidates=[{"provider": "ollama", "model": "qwen2.5-coder:32b"}],
    )
    assert fo["action"] == "failover" and fo["next_candidate"]["provider"] == "ollama"


def test_w5_reply_contract_refuses_unverified_and_routes_to_exact_source_channel(tmp_path):
    gmail_contract = ReplyContract(
        work_item_id="ticket-518",
        source_channel="gmail",
        recipient="ellouise@example.com",
        thread_ref="gmail-thread-1",
        subject="Re: Authentication Code Emails",
    )
    wa_contract = ReplyContract(
        work_item_id="ticket-520",
        source_channel="whatsapp",
        recipient="Merrypak Group",
        thread_ref="wa-jid-1",
    )

    # Unverified / premature draft is physically refused
    premature = build_verified_reply_draft(
        gmail_contract,
        ledger_state="RUNNING",
        proof_verified=False,
        body_text="Fixed it.",
    )
    assert premature["created"] is False and premature["draft"] is None

    # Drive real ledger to DRAFT_READY and verify exact channel routing
    with WorkItemLedger(tmp_path / "ledger.db") as ledger:
        for st in ("INTAKE", "SCOPED", "RUNNING", "VERIFYING", "DRAFT_READY"):
            ledger.append_event("ticket-518", st, idempotency_key=f"518-{st}")
        cur = ledger.current_state("ticket-518")

    g_res = build_verified_reply_draft(
        gmail_contract,
        ledger_state=cur["state"],
        proof_verified=True,
        body_text="Hi Ellouise, I fixed the timestamp offset on authentication code emails and verified it is live.",
    )
    assert g_res["created"] is True
    assert g_res["draft"]["draft_type"] == "gmail_draft"
    assert "Gmail reply draft" in g_res["telegram_approval_card"]

    w_res = build_verified_reply_draft(
        wa_contract,
        ledger_state="DRAFT_READY",
        proof_verified=True,
        body_text="I finished the catalogue cleanup for separated parent SKUs and SAL/LID and verified the counts.",
    )
    assert w_res["created"] is True
    assert w_res["draft"]["draft_type"] == "whatsapp_draft"
    assert "WhatsApp reply draft" in w_res["telegram_approval_card"]
