"""Regression tests for the DecisionsAI tightening plan (Phases 1-4)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine

from distr.core.cost_ledger.service import check_spend_cap, record_usage
from distr.core.handoff_packet import (
    build_handoff_packet,
    render_handoff_markdown,
    validate_handoff_packet,
)
from distr.core.receipts import (
    build_receipt_retry_prompt,
    build_step_contract,
    capture_git_snapshot,
    collect_git_receipts,
    finalize_run_status,
    should_retry_receipt_failure,
    verify_step_receipts,
)
from distr.core.repo_lock import track_repo_writer
from distr.core.workflow.blueprint_adherence import consume_run_power_budget, power_budget_is_exhausted
from distr.core.workflow.development_harness.git_changes import _file_fingerprint, _output_justifies_noop
from distr.core.workflow.router import StepRouter
from distr.core.workflow.step_executor.computer_use import ComputerUseStepMixin


def _init_git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True, capture_output=True)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo, check=True, capture_output=True)
    return repo


def test_finalize_run_status_fails_closed_on_receipt_loader_error(monkeypatch):
    def _boom(**kwargs):
        raise RuntimeError("db locked")

    monkeypatch.setattr("distr.core.receipts.get_run_receipts", _boom)
    res = finalize_run_status("completed", run_id=42, step_contract={"requires_commit": True})
    assert res["status"] == "unverified"
    assert "failed closed" in (res["warning"] or "")
    assert res["check"]["passed"] is False


def test_router_end_run_fails_closed_on_gate_error(monkeypatch):
    def _boom(**kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("distr.core.receipts.get_run_receipts", _boom)
    run = SimpleNamespace(
        id=99,
        status="running",
        completed_at=None,
        run_data=json.dumps({"step_contract": {"requires_commit": True}}),
    )
    decision = StepRouter._end_run(run, status="completed")
    assert decision["status"] == "unverified"
    assert run.status == "unverified"


def test_step_contract_requires_file_change_and_required_checks():
    contract = build_step_contract(requires_file_change=True, required_checks=["pytest"])
    assert contract["allow_noop"] is False
    clean_tree = [{"action": "working_tree", "target": "repo", "status": "verified", "summary": "tree clean", "proof": {"dirty_count": 0, "dirty_delta": 0}}]
    res = verify_step_receipts(receipts=clean_tree, step_contract=contract, worker_output="Done.")
    assert res["passed"] is False
    assert any("requires file changes" in r for r in res["reasons"])
    assert any("pytest" in r for r in res["reasons"])

    satisfied = [
        {"action": "file_edit", "target": "app.py", "status": "verified", "summary": "wrote app.py", "proof": {}},
        {"action": "check", "target": "pytest", "status": "verified", "summary": "pytest passed", "proof": {"exit_code": 0}},
    ]
    ok = verify_step_receipts(receipts=satisfied, step_contract=contract, worker_output="Done.")
    assert ok["passed"] is True


def test_noop_prose_cannot_bypass_mutating_contract():
    mutating = build_step_contract(requires_file_change=True)
    assert _output_justifies_noop("I already looked at it and no changes needed.", step_contract=mutating) is False
    # Bare word "already" without full noop phrase should not justify noop even without a contract
    assert _output_justifies_noop("This bug was already reported yesterday.") is False
    assert _output_justifies_noop("This is already implemented in main.") is True


def test_bounded_receipt_retry_helpers():
    contract = build_step_contract(requires_commit=True, max_retries=2)
    failed = {"passed": False, "reasons": ["step contract requires a commit, but no verified commit receipt was collected"]}
    assert should_retry_receipt_failure(failed, attempt=0, step_contract=contract) is True
    assert should_retry_receipt_failure(failed, attempt=1, step_contract=contract) is True
    assert should_retry_receipt_failure(failed, attempt=2, step_contract=contract) is False
    prompt = build_receipt_retry_prompt(failed["reasons"], attempt=1, max_retries=2)
    assert "retry 1/2" in prompt
    assert "requires a commit" in prompt


def test_file_fingerprint_skips_large_files(tmp_path: Path):
    big = tmp_path / "big.bin"
    big.write_bytes(b"x" * 2048)
    fp = _file_fingerprint(big, max_bytes=1024)
    assert fp.startswith("skipped_large:2048:")


def test_computer_use_post_check_verifies_real_state(tmp_path: Path):
    target = tmp_path / "done.txt"
    ok, msg = ComputerUseStepMixin._cu_run_post_check({"post_check": {"type": "file_exists", "path": str(target)}})
    assert ok is False
    assert "not found" in msg

    target.write_text("ok", encoding="utf-8")
    ok2, msg2 = ComputerUseStepMixin._cu_run_post_check({"post_check": {"type": "file_exists", "path": str(target)}})
    assert ok2 is True
    assert "verified file exists" in msg2

    ok_req, msg_req = ComputerUseStepMixin._cu_run_post_check({"require_post_check": True})
    assert ok_req is False
    assert "required" in msg_req


def test_durable_spend_cap_and_power_budget_breaker(tmp_path: Path):
    eng = create_engine(f"sqlite:///{tmp_path / 'ledger.db'}")
    record_usage(run_id=77, provider="openai", model="gpt-4o", tokens_in=100_000, tokens_out=100_000, bind=eng)
    cap_hit = check_spend_cap(0.01, run_id=77, bind=eng)
    assert cap_hit["allowed"] is False
    assert "Spend cap reached" in cap_hit["reason"]

    cap_ok = check_spend_cap(999.0, run_id=77, bind=eng)
    assert cap_ok["allowed"] is True

    # Power budget breaker enforces max_cost_usd
    rd, interrupt = consume_run_power_budget({"power_budget": {"max_cost_usd": 0.001, "estimated_cost_usd": 0.002}}, turns=1, tokens=1000, model_provider="openai")
    assert interrupt is not None
    assert interrupt["kind"] == "spend_cap_exceeded"
    assert power_budget_is_exhausted(rd["power_budget"]) is True


def test_repo_lock_tags_shared_tree_without_branches(tmp_path: Path):
    repo = _init_git_repo(tmp_path)
    before = capture_git_snapshot(repo)
    with track_repo_writer(repo, "writer-a") as state_a:
        with track_repo_writer(repo, "writer-b") as state_b:
            (repo / "README.md").write_text("updated\n", encoding="utf-8")
            assert state_b["shared_tree"] is True
            assert "writer-a" in state_b["external_writers"]
    assert state_a["shared_tree"] is True
    after = capture_git_snapshot(repo)
    receipts = collect_git_receipts(before, after, repo, shared_tree=state_a["shared_tree"], external_writers=state_a["external_writers"])
    assert any((r.get("proof") or {}).get("shared_tree") for r in receipts)
    check = verify_step_receipts(receipts=receipts)
    assert check["shared_tree"] is True
    assert check["warnings"]


def test_handoff_packet_roundtrip():
    packet = build_handoff_packet(
        goal="Tighten completion gate",
        repo_path="/tmp/repo",
        acceptance_criteria=["pytest passes", "no fail-open catches"],
        step_contract={"requires_file_change": True, "max_retries": 1},
    )
    assert validate_handoff_packet(packet) == []
    md = render_handoff_markdown(packet)
    assert "Tighten completion gate" in md
    assert "Acceptance Criteria" in md
