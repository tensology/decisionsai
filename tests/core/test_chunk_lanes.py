"""Parallel isolated chunk lanes: worktrees, disjoint-path policy, merge + evidence gate."""

from __future__ import annotations

import subprocess
import threading
from pathlib import Path

from distr.core.workflow.chunk_lanes import run_parallel_chunks
from distr.core.workflow.work_item import compile_work_item


def _git(repo: Path, *args: str):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "a.txt").write_text("base-a\n", encoding="utf-8")
    (repo / "b.txt").write_text("base-b\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    return repo


def _workspace(tmp_path, monkeypatch):
    import distr.core.workspace_memory.paths as wm_paths

    monkeypatch.setattr(wm_paths, "WORKSPACES_ROOT", tmp_path / "workspaces")
    monkeypatch.setattr("distr.core.mempalace.wiring.dual_write_workspace_event", lambda **_: None)
    monkeypatch.setenv("DECISIONS_WORKTREES_DIR", str(tmp_path / "worktrees"))


def test_disjoint_chunks_run_concurrently_in_worktrees_and_merge_on_evidence(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _workspace(tmp_path, monkeypatch)
    item = compile_work_item(
        goal="Update both files",
        tasks=[{"title": "Chunk A", "checks": ["a done"]}, {"title": "Chunk B", "checks": ["b done"]}],
        project_id=9,
    )
    a, b = item["chunks"]
    a.update({"depends_on": [], "allowed_paths": ["a.txt"]})
    b.update({"depends_on": [], "allowed_paths": ["b.txt"]})

    lock = threading.Lock()
    active = 0
    max_active = 0
    both = threading.Event()

    def executor(chunk, worktree_path, assessment):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
            if active >= 2:
                both.set()
        both.wait(timeout=3)
        target = Path(worktree_path) / ("a.txt" if "Chunk A" in chunk["title"] else "b.txt")
        target.write_text(chunk["title"] + "\n", encoding="utf-8")
        with lock:
            active -= 1
        return {
            "passed": True,
            "summary": f"{chunk['title']} done",
            "verification": {"status": "passed", "checks": [{"check": "pytest -q", "status": "passed"}]},
        }

    result = run_parallel_chunks(item, project_folder=str(repo), chat_id=3, executor=executor, max_workers=2)

    assert len(result["waves"]) == 1 and len(result["ran"]) == 2
    assert result["merge_gate"]["ok"] is True
    assert item["state"] == "done"
    assert max_active == 2
    assert (repo / "a.txt").read_text(encoding="utf-8") == "Chunk A\n"
    assert (repo / "b.txt").read_text(encoding="utf-8") == "Chunk B\n"
    assert all(chunk["status"] == "passed" for chunk in item["chunks"])
    assert not any((tmp_path / "worktrees").rglob("chunk-*"))


def test_overlapping_paths_serialize_into_two_waves(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _workspace(tmp_path, monkeypatch)
    item = compile_work_item(
        goal="Update shared file",
        tasks=[{"title": "First", "checks": []}, {"title": "Second", "checks": []}],
        project_id=9,
    )
    first, second = item["chunks"]
    first.update({"depends_on": [], "allowed_paths": ["shared.txt"]})
    second.update({"depends_on": [], "allowed_paths": ["shared.txt"]})
    lock = threading.Lock()
    active = 0
    max_active = 0

    def executor(chunk, worktree_path, assessment):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        (Path(worktree_path) / "shared.txt").write_text(chunk["title"] + "\n", encoding="utf-8")
        with lock:
            active -= 1
        return {"passed": True, "summary": "done"}

    result = run_parallel_chunks(item, project_folder=str(repo), chat_id=3, executor=executor, max_workers=2)

    assert len(result["waves"]) == 2
    assert max_active == 1
    assert result["merge_gate"]["ok"] is True
    assert (repo / "shared.txt").read_text(encoding="utf-8") == "Second\n"


def test_failed_parallel_chunk_discards_worktree_changes_and_blocks(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _workspace(tmp_path, monkeypatch)
    item = compile_work_item(
        goal="Update both files",
        tasks=[{"title": "Chunk A", "checks": []}, {"title": "Chunk B", "checks": []}],
        project_id=9,
    )
    a, b = item["chunks"]
    a.update({"depends_on": [], "allowed_paths": ["a.txt"]})
    b.update({"depends_on": [], "allowed_paths": ["b.txt"]})

    def executor(chunk, worktree_path, assessment):
        target = Path(worktree_path) / ("a.txt" if "Chunk A" in chunk["title"] else "b.txt")
        target.write_text(chunk["title"] + "\n", encoding="utf-8")
        if "Chunk B" in chunk["title"]:
            return {"passed": False, "summary": "failed", "error": "tests failed"}
        return {"passed": True, "summary": "ok"}

    result = run_parallel_chunks(item, project_folder=str(repo), chat_id=3, executor=executor, max_workers=2)

    assert result["merged"] == []
    assert item["state"] == "blocked"
    assert (repo / "a.txt").read_text(encoding="utf-8") == "base-a\n"
    assert (repo / "b.txt").read_text(encoding="utf-8") == "base-b\n"
    statuses = {chunk["title"]: chunk["status"] for chunk in item["chunks"]}
    assert statuses == {"Chunk A": "pending", "Chunk B": "failed"}


def test_read_only_trust_contract_blocks_parallel_merge(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _workspace(tmp_path, monkeypatch)
    monkeypatch.setenv("DECISIONS_TRUST_KERNEL", "enforce")
    item = compile_work_item(
        goal="Audit both files without changing them",
        tasks=[{"title": "Chunk A", "checks": []}, {"title": "Chunk B", "checks": []}],
        project_id=9,
        read_only=True,
    )
    a, b = item["chunks"]
    a.update({"depends_on": [], "allowed_paths": ["a.txt"]})
    b.update({"depends_on": [], "allowed_paths": ["b.txt"]})

    def executor(chunk, worktree_path, assessment):
        target = Path(worktree_path) / ("a.txt" if "Chunk A" in chunk["title"] else "b.txt")
        target.write_text(chunk["title"] + "\n", encoding="utf-8")
        return {"passed": True, "summary": "done"}

    result = run_parallel_chunks(item, project_folder=str(repo), chat_id=3, executor=executor, max_workers=2)

    assert result["merged"] == []
    assert "read-only" in result["reason"].lower()
    assert item["state"] == "blocked"
    assert (repo / "a.txt").read_text(encoding="utf-8") == "base-a\n"
    assert (repo / "b.txt").read_text(encoding="utf-8") == "base-b\n"
    assert all(chunk["status"] == "failed" for chunk in item["chunks"])
    assert all(chunk["independent_verification"]["passed"] is False for chunk in item["chunks"])
    assert not any((tmp_path / "worktrees").rglob("chunk-*"))
