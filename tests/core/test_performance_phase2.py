"""Performance & Refactor Engine Phase 2: canonical execution + cached read model."""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest


def test_canonical_execution_service_authorizes_all_work_types(monkeypatch):
    from distr.core.trust.gate import PolicyDenied
    from distr.core.workflow.canonical_execution import (
        authorize_direct_turn,
        authorize_proposal,
        authorize_work_item,
        authorize_workflow,
    )

    monkeypatch.setenv("DECISIONS_TRUST_KERNEL", "enforce")
    turn = authorize_direct_turn(chat_id=12, prompt="Fix the footer alignment.", project_id=7)
    assert turn["contract"]["read_only"] is False
    assert turn["gate"]["allowed"] is True and turn["token"] is not None
    workflow = authorize_workflow(workflow_id=5, context="Fix report", project_id=7, metadata={})
    assert workflow["contract"]["goal"] == "Fix report"
    assert workflow["gate"]["allowed"] is True
    proposal = authorize_proposal({"id": "tensology:1", "title": "Fix", "description": "Details"}, project_id=7)
    assert proposal["contract"]["source"] == "incoming_proposal"
    assert proposal["token"] is not None
    with pytest.raises(PolicyDenied):
        authorize_work_item({"id": "wi-uncontracted", "chunks": []})


def test_thread_state_read_model_caches_and_invalidates_on_receipt_append(tmp_path, monkeypatch):
    from distr.core.trust import receipts
    from distr.core.workflow import chunk_scheduler, thread_state
    from distr.core.workflow.work_item import compile_work_item

    monkeypatch.setenv("DECISIONS_TRUST_DIR", str(tmp_path / "trust"))
    monkeypatch.setattr(thread_state, "_db_signature", lambda: ("test-db", 1))
    thread_state.clear_cache()
    receipts.invalidate_receipt_caches()
    item = compile_work_item(goal="Fix report\n- [ ] tests pass", project_id=9, thread_id=12)
    monkeypatch.setattr(chunk_scheduler, "list_thread_work_items", lambda chat_id: [item])
    first = thread_state.get_task_trust(12)
    assert first["chat_id"] == 12
    second = thread_state.get_task_trust(12)
    stats = thread_state.stats()
    assert stats["hits"] >= 1 and stats["misses"] >= 1
    receipts.append_receipt("chunk_completed", {"ok": True}, work_item_id=item["id"], chat_id=12, thread_id=12)
    third = thread_state.get_task_trust(12)
    after = thread_state.stats()
    assert after["misses"] > stats["misses"]
    assert third["scorecard"] is not None


def test_runtime_snapshot_caches_settings_and_policy_by_revision(tmp_path, monkeypatch):
    from distr.core.trust import policy_packs, runtime_snapshot

    calls = []
    fake_settings = SimpleNamespace(
        get_settings_revision=lambda: 7,
        get_settings_wrapper_cache_stats=lambda: {"hits": 0, "db_loads": 1, "total_calls": 1},
        load_settings_from_db=lambda: calls.append(1) or {"work_readiness_gate_enabled": True, "trust_kernel_mode": "off"},
    )
    monkeypatch.setitem(sys.modules, "distr.core.settings", fake_settings)
    import distr.core
    monkeypatch.setattr(distr.core, "settings", fake_settings, raising=False)
    runtime_snapshot.clear_runtime_snapshot_cache()
    first = runtime_snapshot.settings_snapshot()
    second = runtime_snapshot.settings_snapshot()
    assert first["work_readiness_gate_enabled"] is True and dict(second) == dict(first)
    assert len(calls) == 1
    assert runtime_snapshot.snapshot_stats()["settings_hits"] >= 1

    monkeypatch.setenv("DECISIONS_TRUST_DIR", str(tmp_path / "trust"))
    policy_packs.save_project_policy(9, {"network_policy": "deny"})
    one = runtime_snapshot.policy_snapshot(9)
    two = runtime_snapshot.policy_snapshot(9)
    assert one["network_policy"] == two["network_policy"] == "deny"
    assert runtime_snapshot.snapshot_stats()["policy_hits"] >= 1


def test_thread_context_read_model_returns_summary(tmp_path, monkeypatch):
    from distr.core.trust import receipts
    from distr.core.workflow import chunk_scheduler, thread_state
    from distr.core.workflow.work_item import compile_work_item

    monkeypatch.setenv("DECISIONS_TRUST_DIR", str(tmp_path / "trust"))
    monkeypatch.setattr(thread_state, "_db_signature", lambda: ("test-db-ctx", 1))
    thread_state.clear_cache()
    item = compile_work_item(goal="Fix report", project_id=9, thread_id=12)
    monkeypatch.setattr(chunk_scheduler, "list_thread_work_items", lambda chat_id: [item])
    ctx = thread_state.get_thread_context(12)
    assert ctx["chat_id"] == 12 and ctx["work_item_id"] == item["id"]
    assert ctx["status"] in {"verified", "incomplete", "blocked"}
    assert isinstance(ctx["work_items"], list)
