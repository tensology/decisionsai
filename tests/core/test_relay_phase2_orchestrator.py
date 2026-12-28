"""Relay Engine Phase 2 tests: 3-Layer Relay Orchestrator, Discernment Engine, and Diminishing-Returns Stopper."""

from __future__ import annotations

from pathlib import Path

from distr.core.workflow.relay_engine import (
    RelayPlan,
    RelayShard,
    decide_polish_policy,
    run_relay_pipeline,
)
from distr.core.workflow.swarm_runtime import FileLeaseTable, SwarmBlackboard


def test_discernment_engine_skip_visual_and_security_policies():
    # High-trust routine backend -> skip polish (0 frontier polish tokens)
    skip = decide_polish_policy(
        ["distr/core/utils.py", "tests/test_utils.py"],
        trust_profile={"score": 95, "autonomy_mode": "streamlined"},
        blind_verdict="unbroken",
    )
    assert skip["policy"] == "skip"
    assert skip["should_polish"] is False

    # UI/CSS change -> visual_polish even with high trust
    ui = decide_polish_policy(
        ["distr/gui/web/static/development/styles.css"],
        trust_profile={"score": 98, "autonomy_mode": "streamlined"},
        blind_verdict="unbroken",
    )
    assert ui["policy"] == "visual_polish"
    assert ui["should_polish"] is True

    # Auth / billing / migration -> security_polish
    sec = decide_polish_policy(
        ["distr/core/auth/tokens.py"],
        trust_profile={"score": 98, "autonomy_mode": "streamlined"},
        blind_verdict="unbroken",
    )
    assert sec["policy"] == "security_polish"
    assert sec["should_polish"] is True


def test_ambiguity_gate_halts_at_t0_with_zero_swarm_tokens():
    builder_called = []
    plan = RelayPlan(
        ticket_id="T-1",
        project_key="Demo",
        original_request="Fix it",
        needs_clarification=True,
        clarification_question="Which screen should this change target?",
        tokens_used=400,
    )
    res = run_relay_pipeline(
        chat_id=1,
        plan=plan,
        builder_fn=lambda s, a: builder_called.append(s) or {"ok": True},
    )
    assert res["ok"] is False
    assert res["status"] == "needs_clarification"
    assert builder_called == []
    assert res["tokens_by_layer"]["layer2_swarm"] == 0


def test_relay_pipeline_skip_polish_and_builder_self_repair(tmp_path: Path):
    attempts = {"w1": 0, "w2": 0}
    polish_calls = []

    def builder(shard, attempt):
        wid = shard["worker_id"]
        attempts[wid] += 1
        # w1 fails attempt 1, self-repairs on attempt 2
        if wid == "w1" and attempt == 1:
            return {"ok": False, "error": "lint fail", "tokens_used": 1000}
        return {"ok": True, "summary": f"{wid} ok", "tokens_used": 1500}

    plan = RelayPlan(
        ticket_id="T-2",
        project_key="Demo",
        original_request="Add backend helpers",
        frozen_contracts="def helper() -> int",
        shards=[
            RelayShard("w1", "Backend 1", "Write helper", owned_paths=("distr/core/a.py",)),
            RelayShard("w2", "Backend 2", "Write tests", owned_paths=("tests/test_a.py",)),
        ],
        tokens_used=600,
    )

    with SwarmBlackboard(db_path=tmp_path / "relay.db") as board:
        res = run_relay_pipeline(
            chat_id=50,
            plan=plan,
            builder_fn=builder,
            polish_fn=lambda ctx: polish_calls.append(ctx) or {"material_findings": 0, "tokens_used": 900},
            trust_profile={"score": 96, "autonomy_mode": "streamlined"},
            blackboard=board,
            lease_table=FileLeaseTable(),
        )

    assert res["ok"] is True
    assert attempts == {"w1": 2, "w2": 1}
    assert res["polish_policy"]["policy"] == "skip"
    assert res["polish_passes"] == 0
    assert polish_calls == []
    assert res["tokens_by_layer"] == {
        "layer1_architect": 600,
        "layer2_swarm": 4000,
        "layer3_polish": 0,
    }


def test_diminishing_returns_stopper_halts_after_clean_polish_pass(tmp_path: Path):
    polish_runs = []

    def polish(ctx):
        polish_runs.append(ctx["pass_index"])
        # Pass 1 reports 0 material findings -> stopper halts before pass 2
        return {"material_findings": 0, "tokens_used": 500}

    plan = RelayPlan(
        ticket_id="T-3",
        project_key="Demo",
        original_request="Update header CSS",
        shards=[
            RelayShard("ui", "UI Builder", "Update CSS", owned_paths=("distr/gui/web/static/development/styles.css",)),
        ],
        tokens_used=500,
    )

    res = run_relay_pipeline(
        chat_id=51,
        plan=plan,
        builder_fn=lambda s, a: {"ok": True, "tokens_used": 2000},
        polish_fn=polish,
        trust_profile={"score": 96, "autonomy_mode": "streamlined"},
        lease_table=FileLeaseTable(),
    )
    assert res["ok"] is True
    assert res["polish_policy"]["policy"] == "visual_polish"
    assert polish_runs == [1]
    assert res["polish_passes"] == 1
    assert res["tokens_by_layer"]["layer3_polish"] == 500
