"""Integration tests for Work-Item Engine v2 live wiring + Tier 1 boundary enforcement."""

from __future__ import annotations

from pathlib import Path

from distr.core.turn_runtime.tiered_router import (
    enforce_tier1_boundary,
    is_frontier_external_model,
    score_coding_complexity,
    select_execution_tier,
)
from distr.core.work_intake.engine_v2 import (
    authorize_or_propose_action,
    record_draft_outcome,
    record_execution_started,
    record_intake_and_lease,
    record_needs_you,
    record_verified_draft_ready,
    resume_in_flight_work_items,
)


def test_tier1_boundary_allows_deepseek_and_blocks_frontier_misconfig() -> None:
    deepseek = {"provider": "deepseek", "model": "deepseek-4.1"}
    local_muse = {"provider": "ollama", "model": "muse-glimmer"}
    accidental_opus = {"provider": "anthropic", "model": "claude-opus-4"}
    accidental_gpt5 = {"provider": "openai", "model": "gpt-5"}

    assert is_frontier_external_model(deepseek) is False
    assert is_frontier_external_model(local_muse) is False
    assert is_frontier_external_model(accidental_opus) is True
    assert is_frontier_external_model(accidental_gpt5) is True

    # Routine edit with DeepSeek stays on DeepSeek (Tier 1)
    ok_route = select_execution_tier(
        task_kind="mechanical_edit",
        prompt="Fix button padding on settings card",
        file_count=1,
        local_model=deepseek,
    )
    assert ok_route["tier"] == 1
    assert ok_route["model"] == deepseek
    assert ok_route["tier1_boundary_downgraded"] is False

    # Accidental frontier model in Tier 1 slot is automatically downgraded to safe local default
    guarded_route = select_execution_tier(
        task_kind="mechanical_edit",
        prompt="Fix button padding on settings card",
        file_count=1,
        local_model=accidental_opus,
    )
    assert guarded_route["tier"] == 1
    assert guarded_route["tier1_boundary_downgraded"] is True
    assert guarded_route["model"]["provider"] == "ollama"

    safe, downgraded = enforce_tier1_boundary(accidental_gpt5)
    assert downgraded is True
    assert safe["provider"] == "ollama"


def test_coding_complexity_scorer_routes_risky_refactors_to_tier2() -> None:
    low = score_coding_complexity(prompt="Fix typo in readme", file_count=1, blast_radius_symbols=2)
    assert low["band"] == "low"
    assert low["recommended_tier"] == 1

    high = score_coding_complexity(
        prompt="Refactor PayFast payment webhook and OAuth schema migration",
        file_count=7,
        blast_radius_symbols=30,
    )
    assert high["band"] == "high"
    assert high["high_risk"] is True
    assert high["recommended_tier"] == 2

    escalated = select_execution_tier(
        task_kind="mechanical_edit",
        prompt="Refactor PayFast payment webhook and OAuth schema migration",
        file_count=7,
        blast_radius_symbols=30,
    )
    assert escalated["tier"] == 2
    assert escalated["reason"] == "high_risk_scope"


def test_engine_v2_end_to_end_lifecycle_and_trust_kernel_bridge(tmp_path: Path) -> None:
    db = tmp_path / "ledger.db"

    intake = record_intake_and_lease(
        ticket_id=521,
        source_channel="gmail",
        quote="Update invoice footer text",
        audit_only=False,
        db_path=db,
    )
    assert intake["work_item_id"] == "ticket:521"
    assert intake["tier_plan"]["tier"] == 1

    # Routine capability runs silently inside lease
    in_lease = authorize_or_propose_action(intake["lease"], capability="run_tests")
    assert in_lease["allowed"] is True
    assert in_lease["propose_token"] is None

    # Out-of-lease external send bridges to Phase 3 propose_confirm
    out_of_lease = authorize_or_propose_action(
        intake["lease"],
        capability="send_external_email",
        tool_name="email.send",
    )
    assert out_of_lease["allowed"] is False
    assert out_of_lease["requires_approval"] is True
    assert out_of_lease["propose_token"] is not None

    started = record_execution_started(ticket_id=521, dispatch_owner="runner-1", db_path=db)
    assert started["ok"] is True
    assert started["state"] == "RUNNING"

    # Crash recovery detects ticket:521 while RUNNING
    in_flight = resume_in_flight_work_items(db_path=db)
    assert [row["work_item_id"] for row in in_flight] == ["ticket:521"]

    # Verified work produces source-native Gmail draft + Telegram approval card
    draft_res = record_verified_draft_ready(
        ticket_id=521,
        source_channel="gmail",
        recipient="client@example.com",
        body_text="The invoice footer has been updated and verified.",
        proof_verified=True,
        db_path=db,
    )
    assert draft_res["created"] is True
    assert draft_res["draft"]["draft_type"] == "gmail_draft"

    delivered = record_draft_outcome(ticket_id=521, delivered=True, draft_id="d1", db_path=db)
    assert delivered["state"] == "DELIVERED"
    assert resume_in_flight_work_items(db_path=db) == []

    # Separate ticket hitting a blocker moves to NEEDS_YOU cleanly
    record_intake_and_lease(ticket_id=522, quote="Investigate issue", audit_only=True, db_path=db)
    paused = record_needs_you(ticket_id=522, reason="missing_staging_credentials", db_path=db)
    assert paused["state"] == "NEEDS_YOU"


def test_unified_status_drives_existing_ticket_and_thread_surface(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from distr.core.work_intake.engine_v2 import (
        sync_ticket_workflow_status,
        unified_execution_summary,
    )

    db = tmp_path / "unified.db"
    ticket = SimpleNamespace(id=523, workflow_status=None)
    record_intake_and_lease(ticket_id=523, quote="Fix header alignment", db_path=db)
    assert sync_ticket_workflow_status(ticket, db_path=db) == "queued"
    assert ticket.workflow_status == "queued"

    record_execution_started(ticket_id=523, dispatch_owner="runner", db_path=db)
    assert sync_ticket_workflow_status(ticket, db_path=db) == "running"
    assert ticket.workflow_status == "running"

    summary = unified_execution_summary(
        prompt="Audit PayFast logs",
        audit_only=True,
        ticket_id=523,
        db_path=db,
    )
    assert summary["tier"] == 1
    assert summary["sandbox_mode"] == "read-only sandbox"
    assert summary["workflow_status"] == "running"
    assert "Tier 1 · read-only sandbox" in summary["label"]


def test_native_runtime_allows_over_25_productive_steps_and_stops_on_stuck_loop() -> None:
    import asyncio
    from distr.core.turn_runtime.contracts import (
        ModelResponse,
        ModelToolCall,
        ToolObservation,
    )
    from distr.core.turn_runtime.native import NativeTurnRuntime
    from tests.core.test_turn_runtime import _request

    # 1. 30 productive steps finish cleanly (no 25-step cutoff)
    class Productive30StepModel:
        adapter_id = "productive"

        def __init__(self) -> None:
            self.calls = 0

        async def complete(self, messages, tools, *, on_delta=None):
            self.calls += 1
            if self.calls <= 30:
                return ModelResponse(
                    text="",
                    tool_calls=(ModelToolCall(call_id=f"c{self.calls}", name="edit_step", arguments={"n": self.calls}),),
                )
            return ModelResponse(text="All 30 steps finished and verified.")

    class OkTools:
        def definitions(self):
            return [{"name": "edit_step", "description": "edit", "parameters": {"type": "object", "properties": {}}}]

        async def execute(self, name, arguments):
            return ToolObservation(status="success", summary=f"step {arguments.get('n')} ok")

    res_ok = asyncio.run(NativeTurnRuntime(model=Productive30StepModel(), tools=OkTools()).execute(_request()))
    assert res_ok.success is True
    assert "All 30 steps finished" in res_ok.output

    # 2. 3 identical failing calls in a row trigger stuck-loop detection
    class StuckModel:
        adapter_id = "stuck"

        async def complete(self, messages, tools, *, on_delta=None):
            return ModelResponse(
                text="",
                tool_calls=(ModelToolCall(call_id="stuck", name="run_command", arguments={"command": "pytest bad"}),),
            )

    class FailingTools:
        def definitions(self):
            return [{"name": "run_command", "description": "cmd", "parameters": {"type": "object", "properties": {}}}]

        async def execute(self, name, arguments):
            return ToolObservation(status="failed", summary="exit 1", error="ModuleNotFoundError")

    res_stuck = asyncio.run(NativeTurnRuntime(model=StuckModel(), tools=FailingTools()).execute(_request()))
    assert res_stuck.success is False
    assert res_stuck.evidence.get("stuck_loop_detected") is True
    assert res_stuck.evidence.get("identical_failure_streak") == 3
