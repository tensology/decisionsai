"""Tests for glanceable receipts: git snapshots, persistence, completion gate, and footer."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from distr.core.db.receipts import ActionReceipt
from distr.core.receipts import (
    capture_git_snapshot,
    collect_git_receipts,
    format_receipt_footer,
    get_run_receipt_footer,
    record_receipts,
    verify_step_receipts,
)
from distr.core.workflow.router import StepRouter


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return (proc.stdout or "").strip()


def _init_repo_with_remote(tmp_path: Path) -> tuple[Path, Path]:
    remote = tmp_path / "remote.git"
    repo = tmp_path / "repo"
    remote.mkdir()
    repo.mkdir()
    _git(remote, "init", "--bare")
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "initial commit")
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "-u", "origin", "main")
    return repo, remote


def test_commit_and_push_verified_allows_completed(tmp_path: Path):
    repo, _ = _init_repo_with_remote(tmp_path)
    before = capture_git_snapshot(repo)

    (repo / "feature.py").write_text("print('ok')\n", encoding="utf-8")
    _git(repo, "add", "feature.py")
    _git(repo, "commit", "-m", "add feature")
    _git(repo, "push", "origin", "main")

    after = capture_git_snapshot(repo)
    receipts = collect_git_receipts(before, after, repo)

    by_action = {r["action"]: r for r in receipts}
    assert by_action["commit"]["status"] == "verified"
    assert "1 files" in by_action["commit"]["summary"]
    assert by_action["push"]["status"] == "verified"
    assert "in sync" in by_action["push"]["summary"]
    assert by_action["working_tree"]["summary"] == "tree clean"

    check = verify_step_receipts(
        receipts=receipts,
        step_contract={"requires_commit": True, "requires_push": True},
        worker_output="Committed and pushed to origin/main.",
    )
    assert check["passed"] is True
    assert check["status"] == "verified"
    assert check["footer"] == "3 actions · 3 verified"

    run = SimpleNamespace(
        id=101,
        status="running",
        completed_at=None,
        run_data=json.dumps(
            {
                "step_contract": {"requires_commit": True, "requires_push": True},
                "worker_output": "Committed and pushed to origin/main.",
                "receipts": receipts,
            }
        ),
    )
    decision = StepRouter._end_run(run, status="completed")
    assert decision["status"] == "completed"
    assert run.status == "completed"


def test_claimed_commit_without_head_change_blocks_completed(tmp_path: Path):
    repo, _ = _init_repo_with_remote(tmp_path)
    before = capture_git_snapshot(repo)
    after = capture_git_snapshot(repo)
    receipts = collect_git_receipts(before, after, repo)

    check = verify_step_receipts(
        receipts=receipts,
        worker_output="I committed the fix and pushed to origin/main.",
    )
    assert check["passed"] is False
    assert check["status"] == "unverified"
    assert len(check["reasons"]) == 2

    run = SimpleNamespace(
        id=102,
        status="running",
        completed_at=None,
        run_data=json.dumps(
            {
                "worker_output": "I committed the fix and pushed to origin/main.",
                "receipts": receipts,
            }
        ),
    )
    decision = StepRouter._end_run(run, status="completed")
    assert decision["status"] == "unverified"
    assert run.status == "unverified"
    assert "no verified commit receipt" in decision["warning"]


def test_local_commit_without_push_surfaces_failed_push(tmp_path: Path):
    repo, _ = _init_repo_with_remote(tmp_path)
    before = capture_git_snapshot(repo)

    (repo / "local_only.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "local_only.py")
    _git(repo, "commit", "-m", "local only commit")

    after = capture_git_snapshot(repo)
    receipts = collect_git_receipts(before, after, repo)
    by_action = {r["action"]: r for r in receipts}

    assert by_action["commit"]["status"] == "verified"
    assert by_action["push"]["status"] == "failed"
    assert "not pushed" in by_action["push"]["summary"]

    check = verify_step_receipts(
        receipts=receipts,
        step_contract={"requires_commit": True, "requires_push": True},
    )
    assert check["passed"] is False
    assert "no verified push receipt" in check["reasons"][0]
    assert "1 failed" in format_receipt_footer(receipts)


def test_read_only_step_passes_without_false_alarm(tmp_path: Path):
    repo, _ = _init_repo_with_remote(tmp_path)
    before = capture_git_snapshot(repo)
    after = capture_git_snapshot(repo)
    receipts = collect_git_receipts(before, after, repo)

    check = verify_step_receipts(
        receipts=receipts,
        worker_output="Inspected README.md and answered the user's question.",
    )
    assert check["passed"] is True
    assert check["status"] == "verified"


def test_bogus_sha_claim_blocks_completed(tmp_path: Path):
    repo, _ = _init_repo_with_remote(tmp_path)
    before = capture_git_snapshot(repo)

    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-m", "real commit")

    after = capture_git_snapshot(repo)
    receipts = collect_git_receipts(before, after, repo)

    check = verify_step_receipts(
        receipts=receipts,
        worker_output="Done, landed commit deadbeef1.",
    )
    assert check["passed"] is False
    assert any("deadbeef1" in r for r in check["reasons"])


def test_receipts_db_persistence_and_footer():
    engine = create_engine("sqlite:///:memory:")
    ActionReceipt.__table__.create(engine)
    Session = sessionmaker(bind=engine)

    with Session() as db:
        saved = record_receipts(
            [
                {
                    "action": "commit",
                    "target": "main",
                    "status": "verified",
                    "summary": "9f2a0c86 · 2 files · +10 -2 · main",
                    "proof": {"after_head": "9f2a0c86"},
                },
                {
                    "action": "push",
                    "target": "origin/main",
                    "status": "verified",
                    "summary": "origin/main 6fa0f55c..9f2a0c86 · in sync",
                    "proof": {"in_sync": True},
                },
            ],
            run_id=77,
            project_id=9,
            db=db,
            emit_events=False,
        )
        db.commit()
        assert len(saved) == 2
        footer = get_run_receipt_footer(run_id=77, db=db)
        assert footer == "2 actions · 2 verified"


def test_record_receipts_emits_orchestration_events(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    ActionReceipt.__table__.create(engine)
    Session = sessionmaker(bind=engine)
    emitted: list[dict] = []

    def _fake_emit(**kwargs):
        emitted.append(kwargs)
        return len(emitted)

    monkeypatch.setattr("distr.core.orchestration_events.emit_orchestration_event", _fake_emit)

    with Session() as db:
        record_receipts(
            [
                {
                    "action": "commit",
                    "target": "main",
                    "status": "verified",
                    "summary": "abc12345 · 1 files · +5 -0 · main",
                    "proof": {"after_head": "abc12345"},
                }
            ],
            execution_session_id=55,
            project_id=9,
            db=db,
            emit_events=True,
        )
        db.commit()

    assert len(emitted) == 1
    assert emitted[0]["source"] == "receipts"
    assert emitted[0]["event_type"] == "receipt"
    assert emitted[0]["execution_session_id"] == 55
    assert emitted[0]["status"] == "verified"
    assert "abc12345" in emitted[0]["summary"]


def test_dev_file_tools_create_file_emits_inline_receipt(tmp_path: Path, monkeypatch):
    from distr.core.workflow import dev_file_tools

    recorded: list[dict] = []

    def _fake_record(receipts, **kwargs):
        recorded.extend(receipts)
        return receipts

    monkeypatch.setattr("distr.core.receipts.record_receipts", _fake_record)
    res = dev_file_tools.files(
        "create_file",
        "notes.txt",
        content="hello receipts",
        project_folder=str(tmp_path),
        settings={"dev_files_enabled": True},
    )
    assert res["ok"] is True
    assert len(recorded) == 1
    assert recorded[0]["action"] == "file_edit"
    assert recorded[0]["status"] == "verified"
    assert recorded[0]["proof"]["bytes"] == len("hello receipts")
    assert "notes.txt" in recorded[0]["summary"]
