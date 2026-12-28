"""Phase 4 tests: Atomic Merge & Blind-Verify Arbiter across real git worktrees."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from distr.core.workflow.swarm_merge import merge_and_verify_worktrees
from distr.core.workflow.swarm_runtime import SwarmBlackboard


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(path), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True)
    (path / "a.py").write_text("VALUE = 1\n", encoding="utf-8")
    (path / "b.py").write_text("NAME = 'init'\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "."], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-q", "-m", "init"], check=True)
    return path


def _add_wt(repo: Path, dest: Path) -> Path:
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "--detach", str(dest), "HEAD"], check=True, capture_output=True)
    return dest


def test_atomic_merge_lands_clean_multi_worker_patches_and_new_files(tmp_path: Path):
    repo = _init_repo(tmp_path / "repo")
    wt1 = _add_wt(repo, tmp_path / "wt1")
    wt2 = _add_wt(repo, tmp_path / "wt2")

    (wt1 / "a.py").write_text("VALUE = 42\n", encoding="utf-8")
    (wt2 / "b.py").write_text("NAME = 'updated'\n", encoding="utf-8")
    (wt2 / "c.py").write_text("NEW_FILE = True\n", encoding="utf-8")

    with SwarmBlackboard(db_path=tmp_path / "board.db") as board:
        res = merge_and_verify_worktrees(
            repo,
            [wt1, wt2],
            original_request="Update a.py, b.py, and add c.py",
            test_cmd=[sys.executable, "-c", "import a, b, c; assert a.VALUE == 42 and b.NAME == 'updated' and c.NEW_FILE"],
            blackboard=board,
            chat_id=101,
        )
        notes = board.read(101, kind="verdict")

    assert res["ok"] is True
    assert res["status"] == "merged"
    assert res["landed"] is True
    assert res["applied_shards"] == 2
    assert (repo / "a.py").read_text(encoding="utf-8") == "VALUE = 42\n"
    assert (repo / "b.py").read_text(encoding="utf-8") == "NAME = 'updated'\n"
    assert (repo / "c.py").read_text(encoding="utf-8") == "NEW_FILE = True\n"
    assert len(notes) == 1


def test_atomic_merge_rejects_conflict_without_touching_live_repo(tmp_path: Path):
    repo = _init_repo(tmp_path / "repo")
    wt1 = _add_wt(repo, tmp_path / "wt1")
    wt2 = _add_wt(repo, tmp_path / "wt2")

    (wt1 / "a.py").write_text("VALUE = 100\n", encoding="utf-8")
    (wt2 / "a.py").write_text("VALUE = 200\n", encoding="utf-8")

    res = merge_and_verify_worktrees(repo, [wt1, wt2], original_request="Conflicting edits")
    assert res["ok"] is False
    assert res["status"] == "conflict"
    assert res["landed"] is False
    # Live repo untouched
    assert (repo / "a.py").read_text(encoding="utf-8") == "VALUE = 1\n"


def test_atomic_merge_rejects_blind_verifier_catch_and_failed_tests(tmp_path: Path):
    repo = _init_repo(tmp_path / "repo")
    wt_bad = _add_wt(repo, tmp_path / "wt_bad")
    (wt_bad / "a.py").write_text("VALUE = 9\nbreakpoint()\n", encoding="utf-8")

    res_blind = merge_and_verify_worktrees(repo, [wt_bad], original_request="Clean update")
    assert res_blind["ok"] is False
    assert res_blind["status"] == "blind_rejected"
    assert res_blind["landed"] is False
    assert (repo / "a.py").read_text(encoding="utf-8") == "VALUE = 1\n"

    wt_fail = _add_wt(repo, tmp_path / "wt_fail")
    (wt_fail / "a.py").write_text("VALUE = 999\n", encoding="utf-8")
    res_test = merge_and_verify_worktrees(
        repo,
        [wt_fail],
        original_request="Must pass test",
        test_cmd=[sys.executable, "-c", "import a; assert a.VALUE == 1"],
    )
    assert res_test["ok"] is False
    assert res_test["status"] == "tests_failed"
    assert res_test["landed"] is False
    assert (repo / "a.py").read_text(encoding="utf-8") == "VALUE = 1\n"
