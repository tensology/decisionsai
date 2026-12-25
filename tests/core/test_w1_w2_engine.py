"""Stage W1 & W2 tests: Durable Event Ledger + Ephemeral Git Worktree & OS Read-Only Sandbox."""

from __future__ import annotations

import platform
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from distr.core.trust.worktree_sandbox import EphemeralWorktree
from distr.core.work_intake.ledger import IllegalStateTransition, WorkItemLedger


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(path), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True)
    (path / "app.py").write_text("VERSION = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "."], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-q", "-m", "init"], check=True)
    return path


def test_w1_ledger_enforces_state_machine_idempotency_and_crash_resume(tmp_path):
    db = tmp_path / "ledger.db"
    with WorkItemLedger(db) as ledger:
        e1 = ledger.append_event("item-1", "INTAKE", idempotency_key="k-intake", payload={"source": "gmail"})
        assert e1["deduplicated"] is False
        # Duplicate idempotency key returns original event without duplicating
        e1_dup = ledger.append_event("item-1", "INTAKE", idempotency_key="k-intake", payload={"source": "gmail"})
        assert e1_dup["deduplicated"] is True and e1_dup["seq"] == e1["seq"]

        # Illegal jump directly from INTAKE -> DRAFT_READY is refused
        with pytest.raises(IllegalStateTransition):
            ledger.append_event("item-1", "DRAFT_READY", idempotency_key="k-bad-jump")

        ledger.append_event("item-1", "SCOPED", idempotency_key="k-scoped", payload={"read_only": False})
        ledger.append_event("item-1", "RUNNING", idempotency_key="k-run-1", payload={"step": 2})

        # Item 2 already delivered should NOT appear in resume_in_flight_items
        ledger.append_event("item-2", "INTAKE", idempotency_key="2-1")
        ledger.append_event("item-2", "SCOPED", idempotency_key="2-2")
        ledger.append_event("item-2", "RUNNING", idempotency_key="2-3")
        ledger.append_event("item-2", "VERIFYING", idempotency_key="2-4")
        ledger.append_event("item-2", "DRAFT_READY", idempotency_key="2-5")
        ledger.append_event("item-2", "APPROVED", idempotency_key="2-6")
        ledger.append_event("item-2", "DELIVERED", idempotency_key="2-7")

    # Simulate process restart by reopening ledger from disk
    with WorkItemLedger(db) as reopened:
        in_flight = reopened.resume_in_flight_items()
        assert len(in_flight) == 1
        assert in_flight[0]["work_item_id"] == "item-1"
        assert in_flight[0]["state"] == "RUNNING"
        assert in_flight[0]["checkpoint"]["step"] == 2


def test_w2_ephemeral_worktree_lands_only_when_verified_and_keeps_live_repo_clean_on_abort(tmp_path):
    repo = _init_repo(tmp_path / "live_repo")
    wt_root = tmp_path / "worktrees"

    # 1. Failed / unverified run: live repo stays 100% untouched
    wt_fail = EphemeralWorktree(repo, "item-fail", read_only=False, worktrees_root=wt_root)
    wt_dir = wt_fail.create()
    (wt_dir / "app.py").write_text("VERSION = 999\n", encoding="utf-8")
    res_fail = wt_fail.land_verified_changes(verified=False)
    assert res_fail["landed"] is False
    assert Path(res_fail["quarantine_patch"]).is_file()
    assert (repo / "app.py").read_text(encoding="utf-8") == "VERSION = 1\n"
    assert not wt_dir.exists()

    # 2. Verified run: patch lands cleanly onto live repo and worktree is pruned
    wt_ok = EphemeralWorktree(repo, "item-ok", read_only=False, worktrees_root=wt_root)
    wt_dir2 = wt_ok.create()
    (wt_dir2 / "app.py").write_text("VERSION = 2\n", encoding="utf-8")
    res_ok = wt_ok.land_verified_changes(verified=True)
    assert res_ok["landed"] is True
    assert (repo / "app.py").read_text(encoding="utf-8") == "VERSION = 2\n"
    assert not wt_dir2.exists()


@pytest.mark.skipif(
    platform.system() != "Darwin" or not shutil.which("sandbox-exec"),
    reason="macOS sandbox-exec required",
)
def test_w2_read_only_worktree_blocks_writes_at_os_kernel_level(tmp_path):
    repo = _init_repo(tmp_path / "ro_repo")
    wt = EphemeralWorktree(repo, "item-ro", read_only=True, worktrees_root=tmp_path / "wt")
    wt_dir = wt.create()
    try:
        proc = wt.run_command([sys.executable, "-c", "open('app.py', 'w').write('HACKED')"])
        assert proc.returncode != 0
        assert (wt_dir / "app.py").read_text(encoding="utf-8") == "VERSION = 1\n"
        assert (repo / "app.py").read_text(encoding="utf-8") == "VERSION = 1\n"
    finally:
        wt.cleanup()
