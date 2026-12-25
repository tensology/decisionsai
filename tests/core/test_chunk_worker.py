"""Real chunk worker bridge: prompt, route, verification, and parallel worktree execution."""

from __future__ import annotations

import subprocess
from pathlib import Path

from distr.core.workflow.chunk_worker import (
    chunk_instruction,
    make_chunk_executor,
    route_from_assessment,
    run_parallel_work_item,
    verification_from_result,
)
from distr.core.workflow.work_item import compile_work_item


def test_chunk_instruction_contains_step_paths_and_acceptance():
    chunk = {
        "title": "Fix report query",
        "goal": "Correct the report totals query",
        "allowed_paths": ["reports/query.py"],
        "checks": ["report totals match"],
    }
    text = chunk_instruction(chunk)
    assert "Step: Fix report query" in text
    assert "Allowed paths:" in text and "reports/query.py" in text
    assert "Acceptance checks:" in text and "report totals match" in text


def test_route_from_assessment_maps_configured_tier():
    route = route_from_assessment({
        "complexity": "high",
        "route": {"backend": "codex", "model": "strong", "model_provider": "openai"},
    })
    assert route == {"complexity": "high", "backend": "codex", "provider": "openai", "model_name": "strong"}
    route = route_from_assessment({
        "complexity": "low", "route": {"backend": "pi", "model": "tiny", "model_provider": "ollama"},
    })
    assert route == {"complexity": "low", "backend": "pi", "provider": "ollama", "model_name": "tiny"}


def test_verification_from_result_only_trusts_structured_test_reports():
    passed = verification_from_result({
        "ok": True, "output": "Status: completed\nTests run: pytest -q tests/chunker.py - 5 passed\n",
    })
    assert passed["status"] == "passed" and passed["checks"][0]["status"] == "passed"

    failed = verification_from_result({
        "ok": True, "output": "Status: completed\nTests run: pytest -q - 2 failed\n",
    })
    assert failed["status"] == "failed"

    missing = verification_from_result({"ok": True, "output": "Done, no test info."})
    assert missing == {"status": "not_run", "checks": []}


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (("init", "-q"), ("config", "user.email", "t@e.c"), ("config", "user.name", "T")):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    (repo / "a.txt").write_text("base-a\n")
    (repo / "b.txt").write_text("base-b\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True, capture_output=True)
    return repo


def test_run_parallel_work_item_uses_real_worker_bridge_and_routes(tmp_path, monkeypatch):
    import distr.core.workspace_memory.paths as wm_paths

    monkeypatch.setattr(wm_paths, "WORKSPACES_ROOT", tmp_path / "workspaces")
    monkeypatch.setattr("distr.core.mempalace.wiring.dual_write_workspace_event", lambda **_: None)
    monkeypatch.setenv("DECISIONS_WORKTREES_DIR", str(tmp_path / "worktrees"))
    monkeypatch.setattr("distr.core.settings.load_settings_from_db", lambda: {
        "project_cli_low_backend": "pi", "project_cli_low_model": "tiny", "project_cli_low_model_provider": "ollama",
        "project_cli_medium_backend": "cursor", "project_cli_medium_model": "mid", "project_cli_medium_model_provider": "openrouter",
        "project_cli_high_backend": "codex", "project_cli_high_model": "strong", "project_cli_high_model_provider": "openai",
    })
    repo = _repo(tmp_path)
    item = compile_work_item(
        goal="Update both files",
        tasks=[{"title": "Chunk A", "checks": ["a done"]}, {"title": "Chunk B", "checks": ["b done"]}],
        project_id=9,
    )
    a, b = item["chunks"]
    a.update({"depends_on": [], "allowed_paths": ["a.txt"], "complexity": "light", "risk": "low"})
    b.update({"depends_on": [], "allowed_paths": ["b.txt"], "complexity": "critical", "risk": "high"})
    calls: list[dict] = []

    def fake_worker(chat_id, **kwargs):
        calls.append({"chat_id": chat_id, **kwargs})
        target = Path(kwargs["working_dir"]) / ("a.txt" if "Chunk A" in kwargs["instruction"] else "b.txt")
        target.write_text(("Chunk A" if target.name == "a.txt" else "Chunk B") + "\n")
        return {"ok": True, "summary": "done", "output": "Status: completed\nTests run: pytest -q - 5 passed\n"}

    monkeypatch.setattr("distr.core.workflow.chunk_worker.execute_chunk_worker", fake_worker)

    result = run_parallel_work_item(item, chat_id=3, project_folder=str(repo), project_id=9, max_workers=2)

    assert result["merge_gate"]["ok"] is True and item["state"] == "done"
    assert (repo / "a.txt").read_text() == "Chunk A\n"
    assert (repo / "b.txt").read_text() == "Chunk B\n"
    assert len(calls) == 2
    by_model = {call["route"]["model_name"]: call["route"] for call in calls}
    assert by_model["tiny"]["backend"] == "pi" and by_model["tiny"]["complexity"] == "low"
    assert by_model["strong"]["backend"] == "codex" and by_model["strong"]["complexity"] == "high"
    assert all(call["instruction"].startswith("Implement only this assigned chunk.") for call in calls)


def test_start_followup_auto_launches_parallel_work_item(tmp_path, monkeypatch):
    import json
    import time

    import distr.core.workspace_memory.paths as wm_paths
    from distr.core.db import get_session
    from distr.core.db.projects import Project
    from distr.core.workflow.chunk_scheduler import chunk_prompt, load_work_item
    from distr.core.workflow.development_control import enqueue_command
    from distr.core.workflow.development_threads import ensure_development_thread
    from distr.core.workflow.queued_submissions import start_next_followup

    monkeypatch.setattr(wm_paths, "WORKSPACES_ROOT", tmp_path / "workspaces")
    monkeypatch.setattr("distr.core.mempalace.wiring.dual_write_workspace_event", lambda **_: None)
    monkeypatch.setenv("DECISIONS_WORKTREES_DIR", str(tmp_path / "worktrees"))
    repo = _repo(tmp_path)
    with get_session() as db:
        project = Project(name="Parallel start", folder_location=str(repo))
        db.add(project)
        db.commit()
        project_id = int(project.id)
    tid = int(ensure_development_thread(title="Parallel start thread", project_id=project_id, source_type="orchestrator"))
    item = compile_work_item(
        goal="Update both files",
        tasks=[
            {"title": "Chunk A", "allowed_paths": ["a.txt"], "depends_on": [], "checks": ["a done"]},
            {"title": "Chunk B", "allowed_paths": ["b.txt"], "depends_on": [], "checks": ["b done"]},
        ],
        project_id=project_id,
        thread_id=tid,
    )
    first = item["chunks"][0]
    command = enqueue_command(
        tid, chunk_prompt(item, first), source="orchestrator", command_type="followup",
        metadata={"work_item": item, "work_item_chunk_id": first["id"]},
    )

    def fake_worker(chat_id, **kwargs):
        name = "a.txt" if "Chunk A" in kwargs["instruction"] else "b.txt"
        (Path(kwargs["working_dir"]) / name).write_text(name + "\n")
        return {"ok": True, "summary": "done", "output": "Status: completed\nTests run: pytest -q - 5 passed\n"}

    monkeypatch.setattr("distr.core.workflow.chunk_worker.execute_chunk_worker", fake_worker)

    started = start_next_followup(tid, int(command["id"]), command["modified_at"])
    assert started["started"] is True and started.get("parallel") is True

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        saved = load_work_item(int(command["id"])) or {}
        if saved.get("state") in {"done", "blocked", "waiting_evidence"}:
            break
        time.sleep(0.05)
    saved = load_work_item(int(command["id"]))
    assert saved["state"] == "done"
    assert (repo / "a.txt").read_text() == "a.txt\n"
    assert (repo / "b.txt").read_text() == "b.txt\n"
