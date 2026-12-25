"""Phase T1 tests: Hard Read-Only Isolation & Auto-Quarantine."""

from __future__ import annotations

import subprocess
from pathlib import Path

from distr.core.trust.read_only_guard import (
    enforce_read_only_post_run,
    snapshot_workspace,
    strip_mutating_tools,
)


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(path), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True)
    (path / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (path / "notes.txt").write_text("original\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "."], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-q", "-m", "init"], check=True)
    return path


def test_strip_mutating_tools_blocks_writes_and_keeps_reads():
    tools = [
        {"name": "read_file"},
        {"name": "grep_search"},
        {"name": "write_file"},
        {"name": "edit_file"},
        {"name": "delete_record"},
        {"name": "codegraph_explore"},
    ]
    kept = [t["name"] for t in strip_mutating_tools(tools)]
    assert kept == ["read_file", "grep_search", "codegraph_explore"]


def test_read_only_guard_quarantines_and_reverts_unauthorized_edits(tmp_path):
    repo = _init_repo(tmp_path / "client_repo")
    # Pre-existing user edit must be preserved untouched
    (repo / "notes.txt").write_text("user pre-existing edit\n", encoding="utf-8")

    snap = snapshot_workspace(repo)

    # Simulate rogue audit-only worker mutating a tracked file and creating an untracked file
    (repo / "app.py").write_text("VALUE = 999\n", encoding="utf-8")
    (repo / "rogue.py").write_text("print('oops')\n", encoding="utf-8")

    qdir = tmp_path / "quarantine"
    verdict = enforce_read_only_post_run(snap, run_id="audit-519", quarantine_dir=qdir)
    assert verdict["ok"] is False
    assert verdict["violated"] is True
    assert verdict["reverted"] is True
    assert set(verdict["violating_files"]) == {"app.py", "rogue.py"}
    patch_file = Path(verdict["quarantine_patch"])
    assert patch_file.is_file()
    assert "VALUE = 999" in patch_file.read_text(encoding="utf-8")

    # Tracked file restored, rogue untracked file deleted, pre-existing user edit preserved!
    assert (repo / "app.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    assert not (repo / "rogue.py").exists()
    assert (repo / "notes.txt").read_text(encoding="utf-8") == "user pre-existing edit\n"


def test_read_only_guard_passes_clean_run(tmp_path):
    repo = _init_repo(tmp_path / "clean_repo")
    snap = snapshot_workspace(repo)
    verdict = enforce_read_only_post_run(snap, run_id="audit-ok", quarantine_dir=tmp_path / "q")
    assert verdict["ok"] is True
    assert verdict["violated"] is False
    assert verdict["quarantine_patch"] is None
