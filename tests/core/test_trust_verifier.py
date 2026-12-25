"""Trust Kernel Phase 3: independent verification, integrity and false-pass gates."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from distr.core.trust.verifier import (
    build_verification_plan,
    check_scope_drift,
    check_test_integrity,
    run_independent_verification,
    verifier_active,
)
from distr.core.workflow.adversarial_review import review_chunk
from distr.core.workflow.work_item import compile_work_item


def _git(repo: Path, *args: str):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def _repo(tmp_path: Path, *, passing: bool = True) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("before\n", encoding="utf-8")
    (repo / "test_ok.py").write_text(
        "def test_ok():\n    assert 1 + 1 == 2\n", encoding="utf-8"
    )
    (repo / "test_fail.py").write_text(
        "def test_fail():\n    assert 1 + 1 == 3\n", encoding="utf-8"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    return repo


def test_verification_plan_derives_commands_from_contract_and_conventions(tmp_path):
    repo = _repo(tmp_path)
    item = compile_work_item(goal="Update app", test_commands=["python -m pytest -q test_ok.py"], project_id=9)
    plan = build_verification_plan(item, item["chunks"][0], project_root=repo)
    assert plan["checks"][0]["command"] == "python -m pytest -q test_ok.py"
    assert plan["checks"][0]["source"] == "work_item.test_commands"

    bare = compile_work_item(goal="Update app", project_id=9)
    convention = build_verification_plan(bare, bare["chunks"][0], project_root=repo)
    assert convention["checks"] and convention["checks"][0]["command"] == "pytest -q"


def test_independent_verifier_reruns_passing_and_failing_commands(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_TRUST_KERNEL", "enforce")
    repo = _repo(tmp_path)
    item = compile_work_item(
        goal="Update app\n- [ ] tests pass",
        test_commands=["python -m pytest -q test_ok.py"],
        project_id=9,
    )
    chunk = item["chunks"][0]
    result = run_independent_verification(item, chunk, project_root=repo, changed_paths=["src/app.py"])
    assert result["passed"] is True and result["status"] == "passed"
    assert result["verification"]["independent"] is True
    assert result["evidence"] and result["evidence"][0]["captured"] is True
    assert result["evidence"][0]["verifier"] == "independent_verifier"
    assert result["scope_drift"]["ok"] is True

    failing = compile_work_item(
        goal="Update app\n- [ ] tests pass",
        test_commands=["python -m pytest -q test_fail.py"],
        project_id=9,
    )
    failed = run_independent_verification(failing, failing["chunks"][0], project_root=repo, changed_paths=["src/app.py"])
    assert failed["passed"] is False and failed["status"] == "failed"
    assert any("independent check failed" in defect for defect in failed["defects"])


def test_scope_drift_and_read_only_changes_are_rejected():
    item = compile_work_item(goal="Update report", project_id=9)
    item["trust_contract"]["allowed_write_paths"] = ["src/report.py"]
    chunk = item["chunks"][0]
    chunk["allowed_paths"] = ["src/report.py"]
    assert check_scope_drift(item, chunk, ["src/report.py"])["ok"] is True
    drift = check_scope_drift(item, chunk, ["src/report.py", "src/auth.py"])
    assert drift["ok"] is False and drift["outside_paths"] == ["src/auth.py"]

    audit = compile_work_item(goal="Audit report", project_id=9, read_only=True)
    audit_chunk = audit["chunks"][0]
    assert check_scope_drift(audit, audit_chunk, ["src/report.py"])["ok"] is False
    assert check_scope_drift(audit, audit_chunk, [])["ok"] is True


def test_test_integrity_detects_deleted_weakened_and_skipped_tests(tmp_path):
    repo = _repo(tmp_path)
    (repo / "test_ok.py").write_text("def test_ok():\n    pass\n", encoding="utf-8")
    weakened = check_test_integrity(repo, ["test_ok.py"])
    assert weakened["ok"] is False
    assert weakened["weakened_tests"] == ["test_ok.py"]
    assert any("assertions removed" in defect for defect in weakened["defects"])

    (repo / "test_ok.py").write_text(
        "import pytest\n@pytest.mark.skip\ndef test_ok():\n    assert 1 + 1 == 2\n",
        encoding="utf-8",
    )
    skipped = check_test_integrity(repo, ["test_ok.py"])
    assert any("skipped" in defect for defect in skipped["defects"])

    (repo / "test_ok.py").unlink()
    deleted = check_test_integrity(repo, ["test_ok.py"])
    assert deleted["ok"] is False
    assert deleted["deleted_tests"] == ["test_ok.py"]


def test_required_independent_verification_blocks_without_project_folder():
    item = compile_work_item(
        goal="Rotate production secrets and deploy",
        depth="deep", risk="high", project_id=9,
    )
    chunk = item["chunks"][0]
    result = run_independent_verification(item, chunk, project_root="", changed_paths=[])
    assert result["passed"] is False and result["required"] is True
    assert any("project folder" in defect for defect in result["defects"])


def test_scheduler_blocks_chunk_when_independent_verifier_fails(tmp_path, monkeypatch):
    import distr.core.workspace_memory.paths as wm_paths
    from distr.core.workflow.chunk_scheduler import (
        claim_next_chunk,
        evaluate_merge_gate,
        record_chunk_evidence,
        record_chunk_result,
    )

    monkeypatch.setattr(wm_paths, "WORKSPACES_ROOT", tmp_path / "workspaces")
    monkeypatch.setattr("distr.core.mempalace.wiring.dual_write_workspace_event", lambda **_: None)
    monkeypatch.setenv("DECISIONS_TRUST_KERNEL", "enforce")
    monkeypatch.setenv("DECISIONS_TRUST_VERIFIER", "1")
    repo = _repo(tmp_path)
    item = compile_work_item(
        goal="Fix checkout\n- [ ] tests pass",
        tasks=[{"title": "Fix checkout", "checks": ["tests pass"]}],
        test_commands=["python -m pytest -q test_fail.py"],
        depth="deep", risk="high", project_id=9,
    )
    item["project_root"] = str(repo)
    chunk = claim_next_chunk(item)
    verification = {"status": "passed", "checks": [{"check": "claimed pass", "status": "passed"}]}
    evidence = record_chunk_evidence(item, chunk, passed=True, verification=verification)
    record_chunk_result(
        item, chunk["id"], passed=True, summary="claims done", evidence=evidence,
        verification=verification, changed_paths=["src/app.py"],
    )
    assert chunk["status"] == "failed"
    assert chunk["independent_verification"]["passed"] is False
    assert "independent check failed" in (chunk["result"]["error"] or "")
    gate = evaluate_merge_gate(item)
    assert gate["ok"] is False and item["state"] == "blocked"
    assert gate["missing_verifications"]


def test_reviewer_records_model_identity_prompt_hash_and_independent_verdict():
    item = compile_work_item(
        goal="Rotate production secrets and deploy",
        depth="deep", risk="high", project_id=9,
    )
    chunk = item["chunks"][0]
    receipt = review_chunk(
        item, chunk,
        result={"passed": True, "summary": "done"},
        verification={"status": "passed", "checks": [{"check": "python -m pytest -q", "status": "passed"}]},
        evidence=[{"claim": "done"}],
        independent_verification={"passed": True, "status": "passed", "required": True},
        reviewer="independent_verifier+deterministic",
        reviewer_model="reviewer-model-x",
    )
    assert receipt["passed"] is True
    assert receipt["model"] == "reviewer-model-x"
    assert receipt["prompt_hash"]
    assert receipt["independent_verification"]["passed"] is True
    assert receipt["dissent"] is False
