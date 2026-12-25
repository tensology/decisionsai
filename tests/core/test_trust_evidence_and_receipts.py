"""Trust Kernel Phase 2: typed evidence, real provenance and signed receipts."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from distr.core.trust.evidence import (
    acceptance_coverage,
    build_evidence_item,
    evidence_from_state,
    evidence_from_verification,
    evidence_summary,
    is_passing_evidence,
)
from distr.core.trust.provenance import (
    capture_repo_state,
    cost_snapshot,
    diff_since,
    recon_hit,
    record_recon_hit,
    record_rework,
)


def _git(repo: Path, *args: str):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("before\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    return repo


def test_evidence_requires_captured_output_and_maps_acceptance():
    uncaptured = build_evidence_item(claim="tests pass", command="pytest", passed=True, captured=False)
    assert uncaptured["passed"] is False and uncaptured["output_hash"] == ""
    assert is_passing_evidence(uncaptured) is False

    captured = build_evidence_item(
        claim="tests pass", kind="test", command="pytest -q", passed=True,
        exit_code=0, output="4 passed", verifier="runner",
    )
    assert is_passing_evidence(captured) is True
    assert captured["output_hash"]
    assert evidence_summary([captured, uncaptured])["passing"] == 1
    assert evidence_summary([captured, uncaptured])["uncaptured"] == 1

    empty = evidence_from_verification({"status": "not_run", "checks": []}, claims=["tests pass"])
    assert empty == []
    failed = evidence_from_verification(
        {"status": "failed", "checks": [{"check": "pytest -q", "status": "failed"}]},
        claims=["tests pass"],
    )
    assert failed == []
    passed = evidence_from_verification(
        {"status": "passed", "checks": [{"check": "pytest -q", "status": "passed"}]},
        claims=["tests pass"], verifier="verifier-1",
    )
    assert len(passed) == 1 and passed[0]["verifier"] == "verifier-1"
    coverage = acceptance_coverage(["tests pass", "report matches"], passed)
    assert coverage["ok"] is False and coverage["missing"] == ["report matches"]
    assert coverage["covered"] == ["tests pass"]


def test_evidence_from_workspace_state_is_typed_but_traceable():
    state = {
        "evidence": [
            {"id": "e-1", "claim": "tests pass", "command": "pytest -q", "result": "passed", "commit": "abc"},
            {"id": "e-2", "claim": "not run", "command": "pytest", "result": "failed"},
        ]
    }
    items = evidence_from_state([state])
    assert len(items) == 1
    assert is_passing_evidence(items[0]) and items[0]["claim"] == "tests pass"
    assert items[0]["metadata"]["workspace_evidence_id"] == "e-1"


def test_provenance_captures_real_git_diff_paths_and_recon_hit(tmp_path):
    repo = _repo(tmp_path)
    before = capture_repo_state(repo)
    assert before["is_git_repo"] is True and before["changed_paths"] == []

    (repo / "src" / "app.py").write_text("after\n", encoding="utf-8")
    (repo / "new.txt").write_text("new\n", encoding="utf-8")
    after = capture_repo_state(repo)
    diff = diff_since(repo, before, after=after)
    assert diff["changed_paths"] == ["new.txt", "src/app.py"]
    assert diff["file_hashes"]["src/app.py"]
    assert diff["file_hashes"]["new.txt"]

    work_item = {
        "id": "wi-1",
        "recon": {"affected_files": ["src/app.py", "doc/readme.md"]},
        "affected_surfaces": ["src/app.py"],
    }
    hit = record_recon_hit(work_item, diff["changed_paths"])
    assert hit["hits"] == ["src/app.py"]
    assert hit["hit_rate"] == 0.5 and hit["hit"] is True
    assert work_item["actual_changed_paths"] == ["new.txt", "src/app.py"]
    assert recon_hit(work_item, ["other.txt"])["hit"] is False


def test_provenance_ignores_pre_existing_dirty_files_and_increments_rework(tmp_path):
    repo = _repo(tmp_path)
    (repo / "src" / "untouched.py").write_text("dirty before\n", encoding="utf-8")
    before = capture_repo_state(repo)
    (repo / "src" / "app.py").write_text("agent change\n", encoding="utf-8")
    after = capture_repo_state(repo)
    diff = diff_since(repo, before, after=after)
    assert diff["changed_paths"] == ["src/app.py"]

    work_item = {"id": "wi-rework", "state": "done"}
    assert record_rework(work_item, trigger="followup_after_done", reason="tests failed") == 1
    assert work_item["rework_count"] == 1
    assert work_item["rework_history"][0]["trigger"] == "followup_after_done"


def test_cost_snapshot_reads_real_cost_ledger(monkeypatch):
    def fake_list_entries(**kwargs):
        assert kwargs["project_id"] == 9 and kwargs["display"] == "explicit"
        return {"items": [
            {"cost_usd": 0.25, "provider_cost_usd": 0.20, "resource_cost_usd": 0.05, "tokens_total": 1000},
            {"cost_usd": 0.50, "provider_cost_usd": 0.45, "resource_cost_usd": 0.05, "tokens_total": 2000},
        ]}

    monkeypatch.setattr("distr.core.cost_ledger.service.list_entries", fake_list_entries)
    cost = cost_snapshot(project_id=9)
    assert cost == {
        "available": True, "entries": 2, "cost_usd": 0.75,
        "provider_cost_usd": 0.65, "resource_cost_usd": 0.1, "tokens_total": 3000,
    }


def test_signed_receipt_chain_verifies_and_detects_tampering(tmp_path, monkeypatch):
    from distr.core.trust.receipts import (
        append_receipt, ledger_path, load_receipts, verify_receipt_chain,
    )

    monkeypatch.setenv("DECISIONS_TRUST_DIR", str(tmp_path / "trust"))
    first = append_receipt("chunk_completed", {"ok": True}, work_item_id="wi-1", chunk_id="c-1")
    second = append_receipt("work_item_completed", {"ok": True}, work_item_id="wi-1")
    assert first and second and first["prev_hash"] == "0" * 64
    assert second["prev_hash"] == first["hash"]
    assert verify_receipt_chain()["ok"] is True
    assert verify_receipt_chain()["count"] == 2
    assert len(load_receipts(work_item_id="wi-1")) == 2
    assert (tmp_path / "trust" / "signing.key").stat().st_mode & 0o077 == 0

    lines = ledger_path().read_text(encoding="utf-8").splitlines()
    tampered = json.loads(lines[0])
    tampered["payload"]["ok"] = False
    lines[0] = json.dumps(tampered, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    ledger_path().write_text("\n".join(lines) + "\n", encoding="utf-8")
    result = verify_receipt_chain()
    assert result["ok"] is False
    assert any("content hash" in error for error in result["errors"])


def test_chunk_and_work_item_receipts_wire_evidence_provenance_and_coverage(tmp_path, monkeypatch):
    import distr.core.workspace_memory.paths as wm_paths
    from distr.core.trust.receipts import load_receipts, verify_receipt_chain
    from distr.core.workflow.chunk_scheduler import (
        claim_next_chunk,
        evaluate_merge_gate,
        record_chunk_evidence,
        record_chunk_result,
    )
    from distr.core.workflow.work_item import compile_work_item

    monkeypatch.setattr(wm_paths, "WORKSPACES_ROOT", tmp_path / "workspaces")
    monkeypatch.setattr("distr.core.mempalace.wiring.dual_write_workspace_event", lambda **_: None)
    monkeypatch.setenv("DECISIONS_TELEMETRY_DIR", str(tmp_path / "telemetry"))
    monkeypatch.setenv("DECISIONS_TRUST_DIR", str(tmp_path / "trust"))
    item = compile_work_item(
        goal="Fix report totals.\n- [ ] tests pass",
        tasks=[{"title": "Edit report query", "checks": ["tests pass"], "allowed_paths": ["src/report.py"]}],
        project_id=9,
        thread_id=12,
    )
    assert item["acceptance"] == ["tests pass"]
    chunk = claim_next_chunk(item, worker_id="worker-1")
    verification = {"status": "passed", "checks": [{"check": "pytest -q tests/report.py", "status": "passed"}], "verifier": "verifier-7"}
    evidence = record_chunk_evidence(item, chunk, passed=True, verification=verification)
    record_chunk_result(
        item, chunk["id"], passed=True, summary="totals fixed", evidence=evidence,
        verification=verification, changed_paths=["src/report.py"],
    )
    gate = evaluate_merge_gate(item)
    assert gate["ok"] is True and item["state"] == "done"
    assert item["trust_receipt_id"]
    assert chunk["trust_receipt_id"]
    assert verify_receipt_chain()["ok"] is True
    receipts = load_receipts(work_item_id=item["id"])
    events = [row["event"] for row in receipts]
    assert events == ["chunk_completed", "work_item_completed"]
    chunk_receipt = receipts[0]["payload"]
    work_receipt = receipts[1]["payload"]
    assert chunk_receipt["provenance"]["changed_paths"] == ["src/report.py"]
    assert chunk_receipt["evidence"][0]["captured"] is True
    assert work_receipt["acceptance_coverage"]["ok"] is True
    assert work_receipt["changed_paths"] == ["src/report.py"]
    assert work_receipt["evidence_summary"]["passing"] >= 1


def test_unmapped_acceptance_criterion_blocks_merge(tmp_path, monkeypatch):
    import distr.core.workspace_memory.paths as wm_paths
    from distr.core.workflow.chunk_scheduler import (
        claim_next_chunk,
        evaluate_merge_gate,
        record_chunk_evidence,
        record_chunk_result,
    )
    from distr.core.workflow.work_item import compile_work_item

    monkeypatch.setattr(wm_paths, "WORKSPACES_ROOT", tmp_path / "workspaces")
    monkeypatch.setattr("distr.core.mempalace.wiring.dual_write_workspace_event", lambda **_: None)
    item = compile_work_item(
        goal="Fix report totals.\n- [ ] report matches general ledger",
        tasks=[{"title": "Edit report query", "checks": ["different check"]}],
        project_id=9,
    )
    chunk = claim_next_chunk(item)
    verification = {"status": "passed", "checks": [{"check": "pytest -q", "status": "passed"}]}
    evidence = record_chunk_evidence(item, chunk, passed=True, verification=verification)
    record_chunk_result(item, chunk["id"], passed=True, evidence=evidence, verification=verification)
    gate = evaluate_merge_gate(item)
    assert gate["ok"] is False
    assert gate["missing_acceptance"] == ["report matches general ledger"]
    assert gate["missing_evidence"] == []
    assert item["state"] == "waiting_evidence"
