"""Speculative candidates in isolated worktrees (Phase 6)."""

from __future__ import annotations

import subprocess
from pathlib import Path

from distr.core.workflow.chunk_candidates import run_speculative_candidates, should_speculate
from distr.core.workflow.work_item import compile_work_item


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (("init", "-q"), ("config", "user.email", "t@e.c"), ("config", "user.name", "T")):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    (repo / "a.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True, capture_output=True)
    return repo


def _item():
    item = compile_work_item(
        goal="Rotate production API secrets and deploy the credentials update",
        depth="deep",
        risk="high",
        altitude="plan",
        project_id=9,
    )
    chunk = item["chunks"][0]
    chunk["allowed_paths"] = ["a.txt"]
    return item, chunk


def _workspace(tmp_path, monkeypatch):
    import distr.core.workspace_memory.paths as wm_paths

    monkeypatch.setattr(wm_paths, "WORKSPACES_ROOT", tmp_path / "workspaces")
    monkeypatch.setattr("distr.core.mempalace.wiring.dual_write_workspace_event", lambda **_: None)
    monkeypatch.setenv("DECISIONS_WORKTREES_DIR", str(tmp_path / "worktrees"))


def test_one_passing_candidate_is_selected_merged_and_losers_discarded(tmp_path, monkeypatch):
    _workspace(tmp_path, monkeypatch)
    repo = _repo(tmp_path)
    item, chunk = _item()
    calls = []

    def executor(attempt, worktree_path, assessment):
        index = int(attempt["candidate_index"])
        calls.append(index)
        (Path(worktree_path) / "a.txt").write_text(f"candidate-{index}\n", encoding="utf-8")
        if index == 0:
            return {
                "passed": True, "summary": "candidate 0",
                "verification": {"status": "failed", "checks": [{"check": "pytest -q - 1 failed", "status": "failed"}]},
            }
        return {
            "passed": True, "summary": "candidate 1",
            "verification": {"status": "passed", "checks": [{"check": "pytest -q - 4 passed", "status": "passed"}]},
        }

    result = run_speculative_candidates(
        item, chunk, chat_id=3, project_folder=str(repo), executor=executor,
        count=2, enabled=True, candidate_cost_usd=0.1, max_cost_usd=1.0,
    )

    assert result["ran"] is True and result["merged"] is True
    assert calls == [0, 1]
    assert result["selected_index"] == 1
    assert (repo / "a.txt").read_text(encoding="utf-8") == "candidate-1\n"
    assert [c["passed"] for c in result["candidates"]] == [False, True]
    assert [c["selected"] for c in result["candidates"]] == [False, True]
    assert not any((tmp_path / "worktrees").rglob("chunk-*"))


def test_all_candidates_failing_leaves_project_untouched_and_blocks(tmp_path, monkeypatch):
    _workspace(tmp_path, monkeypatch)
    repo = _repo(tmp_path)
    item, chunk = _item()

    def executor(attempt, worktree_path, assessment):
        (Path(worktree_path) / "a.txt").write_text("bad candidate\n", encoding="utf-8")
        return {"passed": False, "summary": "failed", "error": "tests failed"}

    result = run_speculative_candidates(
        item, chunk, chat_id=3, project_folder=str(repo), executor=executor,
        count=2, enabled=True, candidate_cost_usd=0.1, max_cost_usd=1.0,
    )

    assert result["ran"] is True and result["merged"] is False
    assert result["selected_index"] is None
    assert item["state"] == "blocked" and chunk["status"] == "failed"
    assert (repo / "a.txt").read_text(encoding="utf-8") == "base\n"
    assert not any((tmp_path / "worktrees").rglob("chunk-*"))


def test_cost_cap_stops_extra_candidates(tmp_path, monkeypatch):
    _workspace(tmp_path, monkeypatch)
    repo = _repo(tmp_path)
    item, chunk = _item()
    calls = []

    def executor(attempt, worktree_path, assessment):
        calls.append(attempt["candidate_index"])
        (Path(worktree_path) / "a.txt").write_text("candidate\n", encoding="utf-8")
        return {
            "passed": True, "summary": "ok",
            "verification": {"status": "passed", "checks": [{"check": "pytest -q", "status": "passed"}]},
        }

    result = run_speculative_candidates(
        item, chunk, chat_id=3, project_folder=str(repo), executor=executor,
        count=3, enabled=True, candidate_cost_usd=0.3, max_cost_usd=0.5,
    )

    assert result["stopped_by_cost"] is True
    assert calls == [0]
    assert len(result["candidates"]) == 1


def test_start_speculative_work_item_auto_runs_candidate_winner(tmp_path, monkeypatch):
    import time

    from distr.core.db import get_session
    from distr.core.db.projects import Project
    from distr.core.workflow.chunk_scheduler import load_work_item
    from distr.core.workflow.chunk_worker import start_speculative_work_item_if_ready
    from distr.core.workflow.development_control import enqueue_command
    from distr.core.workflow.development_threads import ensure_development_thread

    _workspace(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "distr.core.workflow.chunk_candidates.candidate_config",
        lambda: {"enabled": True, "count": 2, "max_cost_usd": 1.0},
    )
    repo = _repo(tmp_path)
    with get_session() as db:
        project = Project(name="Speculative start", folder_location=str(repo))
        db.add(project)
        db.commit()
        project_id = int(project.id)
    tid = int(ensure_development_thread(title="Speculative thread", project_id=project_id, source_type="orchestrator"))
    item, chunk = _item()
    item["project_id"] = project_id
    item["thread_id"] = tid
    chunk["project_id"] = project_id
    command = enqueue_command(
        tid, "speculative chunk", source="orchestrator", command_type="followup",
        metadata={"work_item": item, "work_item_chunk_id": chunk["id"]},
    )
    calls = []

    def fake_worker(chat_id, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return {"ok": False, "summary": "first candidate failed", "output": "Status: failed\nTests run: pytest -q - 1 failed\n"}
        (Path(kwargs["working_dir"]) / "a.txt").write_text("candidate-1\n", encoding="utf-8")
        return {"ok": True, "summary": "second candidate passed", "output": "Status: completed\nTests run: pytest -q - 4 passed\n"}

    monkeypatch.setattr("distr.core.workflow.chunk_worker.execute_chunk_worker", fake_worker)

    started = start_speculative_work_item_if_ready(tid, int(command["id"]), item)
    assert started and started["speculative"] is True

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        saved = load_work_item(int(command["id"])) or {}
        if saved.get("state") in {"done", "blocked", "waiting_evidence"}:
            break
        time.sleep(0.05)
    saved = load_work_item(int(command["id"]))
    assert saved["state"] == "done"
    assert (repo / "a.txt").read_text(encoding="utf-8") == "candidate-1\n"
    assert saved["chunks"][0]["speculation"]["merged"] is True
    assert len(calls) == 2
    assert not any((tmp_path / "worktrees").rglob("chunk-*"))


def test_non_deep_or_disabled_chunk_does_not_speculate():
    item = compile_work_item(goal="Fix the footer.", complexity="light", risk="low")
    chunk = item["chunks"][0]
    assert should_speculate(item, chunk) is False
    assert should_speculate(item, chunk, enabled=True) is False
    deep_item, deep_chunk = _item()
    assert should_speculate(deep_item, deep_chunk, enabled=True) is True
    assert should_speculate(deep_item, deep_chunk, enabled=False, force=True) is True
