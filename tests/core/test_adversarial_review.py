"""Depth-aware execution and adversarial verification (Phase 5)."""

from __future__ import annotations

from distr.core.workflow.adversarial_review import review_chunk
from distr.core.workflow.chunk_scheduler import (
    claim_next_chunk,
    evaluate_merge_gate,
    record_chunk_result,
)
from distr.core.workflow.chunk_worker import chunk_instruction
from distr.core.workflow.work_item import compile_work_item


def _deep_item(**kwargs):
    defaults = dict(
        goal="Rotate production API secrets and deploy the credentials update",
        depth="deep",
        risk="high",
        altitude="plan",
    )
    defaults.update(kwargs)
    item = compile_work_item(**defaults)
    chunk = claim_next_chunk(item)
    return item, chunk


def test_compile_sets_depth_checklists_and_reviewer_requirement():
    item, chunk = _deep_item()
    assert chunk["reviewer_required"] is True
    assert len(chunk["depth_checklist"]) >= 3
    prompt = chunk_instruction(chunk)
    assert "Required depth: deep" in prompt and "Depth checklist:" in prompt

    light = compile_work_item(goal="Fix the footer.", complexity="light", risk="low")
    lchunk = light["chunks"][0]
    assert lchunk["reviewer_required"] is False
    assert len(lchunk["depth_checklist"]) == 2


def test_deep_chunk_without_verification_is_rejected_and_blocks_merge():
    item, chunk = _deep_item()
    record_chunk_result(item, chunk["id"], passed=True, summary="claims done")
    assert chunk["status"] == "failed"
    assert chunk["review"]["passed"] is False
    assert any("verification" in defect for defect in chunk["review"]["defects"])
    gate = evaluate_merge_gate(item)
    assert gate["ok"] is False and item["state"] == "blocked"
    assert gate["missing_reviews"]


def test_deep_chunk_with_passed_verification_reviews_and_merges():
    item, chunk = _deep_item()
    verification = {"status": "passed", "checks": [{"check": "pytest -q tests/security.py - 8 passed", "status": "passed"}]}
    record_chunk_result(
        item, chunk["id"], passed=True, summary="secrets rotated",
        verification=verification,
    )
    assert chunk["status"] == "passed"
    assert chunk["review"]["passed"] is True
    gate = evaluate_merge_gate(item)
    assert gate["ok"] is True and gate["missing_reviews"] == []


def test_reviewer_flags_non_goal_and_out_of_scope_changes():
    item, chunk = _deep_item(non_goals=["do not change `distr/core/secret.py`"])
    chunk["allowed_paths"] = ["distr/core/config.py"]
    chunk["changed_paths"] = ["distr/core/secret.py", "distr/gui/other.js"]
    verification = {"status": "passed", "checks": [{"check": "pytest -q", "status": "passed"}]}
    receipt = review_chunk(
        item, chunk,
        result={"passed": True, "summary": "done"},
        verification=verification,
        evidence=[{"claim": "done"}],
    )
    assert receipt["passed"] is False
    joined = " ".join(receipt["defects"])
    assert "non-goal path" in joined
    assert "outside allowed paths" in joined


def test_reviewer_flags_incomplete_claim_and_failed_verification():
    item, chunk = _deep_item()
    receipt = review_chunk(
        item, chunk,
        result={"passed": True, "summary": "Not implemented yet", "error": ""},
        verification={"status": "failed", "checks": [{"check": "pytest -q", "status": "failed"}]},
        evidence=[],
    )
    assert receipt["passed"] is False
    assert any("incomplete" in defect for defect in receipt["defects"])
    assert any("verification failed" in defect for defect in receipt["defects"])


def test_merge_gate_requires_review_for_required_chunk_even_if_status_passed():
    item, chunk = _deep_item()
    chunk["status"] = "passed"
    chunk["result"] = {"passed": True, "summary": "done", "evidence": []}
    gate = evaluate_merge_gate(item)
    assert gate["ok"] is False
    assert gate["missing_reviews"] and chunk["review"]["passed"] is False
