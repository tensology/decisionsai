"""WorkItem and Chunk contract compilation."""

from __future__ import annotations

import json
from pathlib import Path

from distr.core.workflow.work_item import compile_work_item


def test_single_task_work_item_has_contract_fields_and_acceptance():
    item = compile_work_item(
        goal="Fix the settings page button alignment.\n- [ ] button aligned at 390px\n- [ ] no console errors",
        source="telegram",
        thread_id=12,
        project_id=7,
    )
    assert item["schema"] == 2 and item["id"].startswith("wi-")
    assert item["source"] == "telegram" and item["thread_id"] == 12 and item["project_id"] == 7
    assert item["state"] == "queued"
    assert item["acceptance"] == ["button aligned at 390px", "no console errors"]
    assert len(item["chunks"]) == 1
    chunk = item["chunks"][0]
    assert chunk["id"].startswith("chunk-")
    assert chunk["checks"] == item["acceptance"]
    assert chunk["evidence_required"] == item["acceptance"]
    assert chunk["depends_on"] == []
    assert chunk["status"] == "pending"
    assert chunk["complexity"] in {"light", "standard"}


def test_tasks_become_ordered_chunks_with_dependencies_and_checks():
    item = compile_work_item(
        goal="Ship the report fix",
        tasks=[
            {"title": "Locate the report route", "checks": ["route found"]},
            {"title": "Fix the report query", "acceptance": ["report totals match"]},
        ],
    )
    assert [chunk["title"] for chunk in item["chunks"]] == ["Locate the report route", "Fix the report query"]
    first, second = item["chunks"]
    assert first["depends_on"] == []
    assert second["depends_on"] == [first["id"]]
    assert first["checks"] == ["route found"]
    assert second["checks"] == ["report totals match"]


def test_bullet_list_goal_splits_into_chunks():
    item = compile_work_item(goal="Please do these:\n- Update the header\n- Update the footer")
    assert [chunk["title"] for chunk in item["chunks"]] == ["Update the header", "Update the footer"]
    assert item["chunks"][1]["depends_on"] == [item["chunks"][0]["id"]]


def test_risky_work_is_escalated_to_high_risk_and_heavy_class():
    item = compile_work_item(goal="Rotate production API secrets and deploy the credentials update")
    assert item["risk"] == "high"
    assert item["complexity"] in {"heavy", "critical"}


def test_chunk_scheduler_end_to_end_with_evidence_gate(tmp_path, monkeypatch):
    import distr.core.workspace_memory.paths as wm_paths
    from distr.core.workspace_memory.state import record_evidence
    from distr.core.workflow.chunk_scheduler import (
        claim_next_chunk,
        evaluate_merge_gate,
        record_chunk_result,
    )

    monkeypatch.setattr(wm_paths, "WORKSPACES_ROOT", tmp_path / "workspaces")
    monkeypatch.setattr("distr.core.mempalace.wiring.dual_write_workspace_event", lambda **_: None)
    item = compile_work_item(
        goal="Ship the report fix",
        tasks=[
            {"title": "Locate the report route", "checks": ["route found"]},
            {"title": "Fix the report query", "checks": ["report totals match"]},
        ],
        project_id=9,
    )

    first = claim_next_chunk(item, worker_id="worker-a")
    assert first["title"] == "Locate the report route" and first["status"] == "running"
    assert claim_next_chunk(item) is None  # second chunk depends on the first

    record_chunk_result(item, first["id"], passed=True, summary="route located")
    assert item["state"] == "running"
    second = claim_next_chunk(item, worker_id="worker-b")
    assert second["title"] == "Fix the report query"
    record_chunk_result(item, second["id"], passed=True, summary="totals fixed")

    gate = evaluate_merge_gate(item)
    assert gate["ok"] is False
    assert gate["missing_chunks"] == []
    assert set(gate["missing_evidence"]) == {"route found", "report totals match"}
    assert item["state"] == "waiting_evidence"

    record_evidence("projects", 9, claim="route found", command="pytest", result="passed")
    assert evaluate_merge_gate(item)["ok"] is False
    record_evidence("projects", 9, claim="report totals match", command="pytest", result="passed")

    gate = evaluate_merge_gate(item)
    assert gate["ok"] is True and gate["missing_evidence"] == []
    assert item["state"] == "done"


def test_failed_chunk_blocks_work_item_and_dependents():
    from distr.core.workflow.chunk_scheduler import claim_next_chunk, evaluate_merge_gate, record_chunk_result

    item = compile_work_item(
        goal="Two-step work",
        tasks=[{"title": "First"}, {"title": "Second"}],
    )
    first = claim_next_chunk(item)
    record_chunk_result(item, first["id"], passed=False, error="tests failed")
    assert item["state"] == "blocked"
    assert claim_next_chunk(item) is None
    gate = evaluate_merge_gate(item)
    assert gate["ok"] is False
    assert gate["missing_chunks"][0]["status"] == "failed"


def test_work_item_persists_on_development_command():
    from distr.core.workflow.chunk_scheduler import load_work_item, record_chunk_result, save_work_item
    from distr.core.workflow.development_control import enqueue_command
    from distr.core.workflow.development_threads import ensure_development_thread

    tid = int(ensure_development_thread(title="Chunk persistence", project_id=None, source_type="orchestrator"))
    item = compile_work_item(goal="Persist me", source="orchestrator", thread_id=tid)
    command = enqueue_command(tid, "Persist me", source="orchestrator", command_type="followup",
                              metadata={"work_item": item})
    loaded = load_work_item(int(command["id"]))
    assert loaded is not None and loaded["id"] == item["id"]
    chunk_id = loaded["chunks"][0]["id"]
    record_chunk_result(loaded, chunk_id, passed=True)
    save_work_item(int(command["id"]), loaded)
    saved = load_work_item(int(command["id"]))
    assert saved["chunks"][0]["status"] == "passed"


def _turn_with_command(thread_id: int, command_id: int) -> int:
    from distr.core.db import Chat, get_session

    with get_session() as db:
        turn = Chat(
            parent_id=thread_id,
            input="chunk instruction",
            params=json.dumps({"development_turn": {"queued_command_id": command_id}}),
        )
        db.add(turn)
        db.commit()
        return int(turn.id)


def test_advance_work_item_after_turn_enqueues_next_chunk_then_merges_on_evidence(tmp_path, monkeypatch):
    import distr.core.workspace_memory.paths as wm_paths
    from distr.core.workspace_memory.state import load_state
    from distr.core.workflow.chunk_scheduler import (
        advance_work_item_after_turn,
        chunk_prompt,
        load_work_item,
    )
    from distr.core.workflow.development_control import enqueue_command, list_commands_for_id
    from distr.core.workflow.development_threads import ensure_development_thread

    monkeypatch.setattr(wm_paths, "WORKSPACES_ROOT", tmp_path / "workspaces")
    monkeypatch.setattr("distr.core.mempalace.wiring.dual_write_workspace_event", lambda **_: None)

    tid = int(ensure_development_thread(title="Chunked run", project_id=None, source_type="orchestrator"))
    item = compile_work_item(
        goal="Ship the report fix",
        tasks=[
            {"title": "Locate the report route", "checks": ["route found"]},
            {"title": "Fix the report query", "checks": ["report totals match"]},
        ],
        project_id=9,
        thread_id=tid,
    )
    first_chunk = item["chunks"][0]
    command = enqueue_command(
        tid,
        chunk_prompt(item, first_chunk),
        source="orchestrator",
        command_type="followup",
        metadata={"work_item": item, "work_item_chunk_id": first_chunk["id"]},
    )
    first_turn = _turn_with_command(tid, int(command["id"]))
    verification = {"status": "passed", "checks": [{"check": "pytest -q tests/report.py", "status": "passed"}]}

    first_result = advance_work_item_after_turn(
        tid, first_turn, passed=True, summary="route found", verification=verification,
    )
    assert first_result["advanced"] is True and first_result["next_chunk_id"] == item["chunks"][1]["id"]
    assert first_result["evidence_recorded"] == 1
    next_command = list_commands_for_id(first_result["next_command_id"])
    assert next_command is not None and "Step: Fix the report query" in next_command["content"]
    assert any("route found" == e["claim"] for e in load_state("projects", 9)["evidence"])

    second_turn = _turn_with_command(tid, int(next_command["id"]))
    second_result = advance_work_item_after_turn(
        tid, second_turn, passed=True, summary="totals fixed", verification=verification,
    )
    assert second_result["advanced"] is False
    assert second_result["merge_gate"]["ok"] is True
    assert any("report totals match" == e["claim"] for e in load_state("projects", 9)["evidence"])
    saved = load_work_item(int(next_command["id"]))
    assert saved["state"] == "done"
    assert all(chunk["status"] == "passed" for chunk in saved["chunks"])


def test_advance_work_item_waits_when_verification_did_not_pass(tmp_path, monkeypatch):
    import distr.core.workspace_memory.paths as wm_paths
    from distr.core.workflow.chunk_scheduler import advance_work_item_after_turn, chunk_prompt, load_work_item
    from distr.core.workflow.development_control import enqueue_command
    from distr.core.workflow.development_threads import ensure_development_thread

    monkeypatch.setattr(wm_paths, "WORKSPACES_ROOT", tmp_path / "workspaces")
    monkeypatch.setattr("distr.core.mempalace.wiring.dual_write_workspace_event", lambda **_: None)

    tid = int(ensure_development_thread(title="Needs evidence", project_id=None, source_type="orchestrator"))
    item = compile_work_item(goal="Fix the thing", acceptance=["tests pass"], project_id=9, thread_id=tid)
    chunk = item["chunks"][0]
    command = enqueue_command(
        tid, chunk_prompt(item, chunk), source="orchestrator", command_type="followup",
        metadata={"work_item": item, "work_item_chunk_id": chunk["id"]},
    )
    turn = _turn_with_command(tid, int(command["id"]))

    result = advance_work_item_after_turn(
        tid, turn, passed=True, summary="done", verification={"status": "not_run", "checks": []},
    )

    assert result["evidence_recorded"] == 0
    assert result["merge_gate"]["ok"] is False
    assert result["merge_gate"]["missing_evidence"] == ["tests pass"]
    assert load_work_item(int(command["id"]))["state"] == "waiting_evidence"


def _workflow_run_with_report(workflow_id, chat_id, command_id, chunk_id, *, tests_run="pytest -q tests/report.py - 12 passed"):
    from distr.core.db import get_session
    from distr.core.db.workflow import (
        AutoWorkflowRun,
        AutoWorkflowStep,
        AutoWorkflowStepResult,
    )

    with get_session() as db:
        step = AutoWorkflowStep(
            workflow_id=workflow_id, name="Implement", position=0,
            action_type="agent_instruction", instruction="Do the chunk.",
        )
        db.add(step)
        db.flush()
        run = AutoWorkflowRun(
            workflow_id=workflow_id, chat_id=chat_id, status="completed", current_step_id=step.id,
            run_data=json.dumps({
                "work_item_command_id": command_id,
                "work_item_chunk_id": chunk_id,
                "project_id": 9,
            }),
        )
        db.add(run)
        db.flush()
        db.add(AutoWorkflowStepResult(
            step_id=step.id, run_id=run.id, status="passed",
            agent_response=f"Status: completed\nSummary: done\nTests run: {tests_run}\n",
        ))
        db.commit()
        return int(run.id)


def test_workflow_chunk_advancement_enqueues_next_run_and_merges_on_evidence(tmp_path, monkeypatch):
    import distr.core.workspace_memory.paths as wm_paths
    from distr.core.db import get_session
    from distr.core.db.workflow import AutoWorkflow
    from distr.core.workspace_memory.state import load_state
    from distr.core.workflow.chunk_scheduler import (
        advance_work_item_after_workflow,
        chunk_prompt,
        load_work_item,
    )
    from distr.core.workflow.development_control import enqueue_command, list_commands_for_id
    from distr.core.workflow.development_threads import ensure_development_thread

    monkeypatch.setattr(wm_paths, "WORKSPACES_ROOT", tmp_path / "workspaces")
    monkeypatch.setattr("distr.core.mempalace.wiring.dual_write_workspace_event", lambda **_: None)
    with get_session() as db:
        wf = AutoWorkflow(name="Chunked workflow", workflow_type="project_cli", status="active")
        db.add(wf)
        db.commit()
        workflow_id = int(wf.id)

    tid = int(ensure_development_thread(workflow_id=workflow_id, title="Chunked workflow thread",
                                       project_id=None, source_type="orchestrator"))
    item = compile_work_item(
        goal="Ship the report fix",
        tasks=[
            {"title": "Locate the report route", "checks": ["route found"]},
            {"title": "Fix the report query", "checks": ["report totals match"]},
        ],
        project_id=9,
        thread_id=tid,
    )
    first_chunk = item["chunks"][0]
    command = enqueue_command(
        tid, chunk_prompt(item, first_chunk), source="orchestrator", command_type="followup",
        metadata={"work_item": item, "work_item_chunk_id": first_chunk["id"]},
    )
    run_id = _workflow_run_with_report(workflow_id, tid, int(command["id"]), first_chunk["id"])

    result = advance_work_item_after_workflow(run_id, status="completed", summary="done", chat_id=tid)

    assert result["advanced"] is True and result["next_chunk_id"] == item["chunks"][1]["id"]
    assert result["evidence_recorded"] == 1
    next_command = list_commands_for_id(result["next_command_id"])
    assert next_command is not None and "Step: Fix the report query" in next_command["content"]
    assert any(e["claim"] == "route found" for e in load_state("projects", 9)["evidence"])

    second_run = _workflow_run_with_report(
        workflow_id, tid, int(next_command["id"]), item["chunks"][1]["id"],
    )
    second = advance_work_item_after_workflow(second_run, status="completed", summary="done", chat_id=tid)

    assert second["advanced"] is False and second["merge_gate"]["ok"] is True
    assert any(e["claim"] == "report totals match" for e in load_state("projects", 9)["evidence"])
    saved = load_work_item(int(next_command["id"]))
    assert saved["state"] == "done" and all(chunk["status"] == "passed" for chunk in saved["chunks"])


def test_workflow_chunk_failure_blocks_without_advancing(tmp_path, monkeypatch):
    import distr.core.workspace_memory.paths as wm_paths
    from distr.core.db import get_session
    from distr.core.db.workflow import AutoWorkflow
    from distr.core.workflow.chunk_scheduler import advance_work_item_after_workflow, chunk_prompt, load_work_item
    from distr.core.workflow.development_control import enqueue_command
    from distr.core.workflow.development_threads import ensure_development_thread

    monkeypatch.setattr(wm_paths, "WORKSPACES_ROOT", tmp_path / "workspaces")
    monkeypatch.setattr("distr.core.mempalace.wiring.dual_write_workspace_event", lambda **_: None)
    with get_session() as db:
        wf = AutoWorkflow(name="Failing workflow", workflow_type="project_cli", status="active")
        db.add(wf)
        db.commit()
        workflow_id = int(wf.id)
    tid = int(ensure_development_thread(workflow_id=workflow_id, title="Failing workflow thread",
                                       project_id=None, source_type="orchestrator"))
    item = compile_work_item(
        goal="Two step failure",
        tasks=[{"title": "First", "checks": ["first check"]}, {"title": "Second", "checks": ["second check"]}],
        project_id=9,
    )
    chunk = item["chunks"][0]
    command = enqueue_command(
        tid, chunk_prompt(item, chunk), source="orchestrator", command_type="followup",
        metadata={"work_item": item, "work_item_chunk_id": chunk["id"]},
    )
    run_id = _workflow_run_with_report(workflow_id, tid, int(command["id"]), chunk["id"],
                                       tests_run="pytest -q - 2 failed")

    result = advance_work_item_after_workflow(run_id, status="failed", summary="failed", error="tests failed", chat_id=tid)

    assert result["advanced"] is False and result["state"] == "blocked"
    saved = load_work_item(int(command["id"]))
    assert saved["state"] == "blocked"
    assert saved["chunks"][0]["status"] == "failed"


def test_task_allowed_paths_and_explicit_dependencies_are_preserved():
    item = compile_work_item(
        goal="Parallel files",
        tasks=[
            {"title": "A", "allowed_paths": ["a.txt"], "depends_on": [], "checks": ["a done"]},
            {"title": "B", "allowed_paths": ["b.txt"], "depends_on": [], "checks": ["b done"]},
        ],
    )
    assert item["chunks"][0]["allowed_paths"] == ["a.txt"]
    assert item["chunks"][1]["allowed_paths"] == ["b.txt"]
    assert item["chunks"][0]["depends_on"] == []
    assert item["chunks"][1]["depends_on"] == []


def test_advance_auto_launches_ready_parallel_chunks(tmp_path, monkeypatch):
    import distr.core.workspace_memory.paths as wm_paths
    from distr.core.db import get_session
    from distr.core.db.projects import Project
    from distr.core.workspace_memory.state import load_state
    from distr.core.workflow.chunk_scheduler import advance_work_item_after_turn, chunk_prompt, load_work_item
    from distr.core.workflow.development_control import enqueue_command
    from distr.core.workflow.development_threads import ensure_development_thread

    monkeypatch.setattr(wm_paths, "WORKSPACES_ROOT", tmp_path / "workspaces")
    monkeypatch.setattr("distr.core.mempalace.wiring.dual_write_workspace_event", lambda **_: None)
    monkeypatch.setenv("DECISIONS_WORKTREES_DIR", str(tmp_path / "worktrees"))
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (("init", "-q"), ("config", "user.email", "t@e.c"), ("config", "user.name", "T")):
        import subprocess
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    for name in ("a.txt", "b.txt", "c.txt"):
        (repo / name).write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True, capture_output=True)
    with get_session() as db:
        project = Project(name="Parallel Auto", folder_location=str(repo))
        db.add(project)
        db.commit()
        project_id = int(project.id)
    tid = int(ensure_development_thread(title="Parallel auto thread", project_id=project_id, source_type="orchestrator"))
    item = compile_work_item(
        goal="Update all three files",
        tasks=[
            {"title": "Chunk A", "allowed_paths": ["a.txt"], "depends_on": [], "checks": ["one done"]},
            {"title": "Chunk B", "allowed_paths": ["b.txt"], "depends_on": [], "checks": ["two done"]},
            {"title": "Chunk C", "allowed_paths": ["c.txt"], "depends_on": [], "checks": ["three done"]},
        ],
        project_id=project_id,
        thread_id=tid,
    )
    first = item["chunks"][0]
    command = enqueue_command(
        tid, chunk_prompt(item, first), source="orchestrator", command_type="followup",
        metadata={"work_item": item, "work_item_chunk_id": first["id"]},
    )
    turn_id = _turn_with_command(tid, int(command["id"]))
    calls = []

    def fake_worker(chat_id, **kwargs):
        calls.append(kwargs)
        name = "b.txt" if "Chunk B" in kwargs["instruction"] else "c.txt"
        (Path(kwargs["working_dir"]) / name).write_text(kwargs["instruction"].split("Step: ")[1].splitlines()[0] + "\n", encoding="utf-8")
        return {"ok": True, "summary": "done", "output": "Status: completed\nTests run: pytest -q - 5 passed\n"}

    monkeypatch.setattr("distr.core.workflow.chunk_worker.execute_chunk_worker", fake_worker)

    result = advance_work_item_after_turn(
        tid, turn_id, passed=True, summary="chunk one done",
        verification={"status": "passed", "checks": [{"check": "pytest -q", "status": "passed"}]},
    )

    assert result.get("parallel") and result["parallel"]["merge_gate"]["ok"] is True
    assert len(calls) == 2
    assert (repo / "b.txt").read_text() == "Chunk B\n"
    assert (repo / "c.txt").read_text() == "Chunk C\n"
    saved = load_work_item(int(command["id"]))
    assert saved["state"] == "done"
    assert all(chunk["status"] == "passed" for chunk in saved["chunks"])
    evidence = load_state("projects", project_id)["evidence"]
    assert {entry["claim"] for entry in evidence} >= {"one done", "two done", "three done"}


def test_list_thread_work_items_exposes_chunk_progress_for_ui():
    from distr.core.workflow.chunk_scheduler import (
        chunk_prompt,
        list_thread_work_items,
        record_chunk_result,
        save_work_item,
    )
    from distr.core.workflow.development_control import enqueue_command
    from distr.core.workflow.development_threads import ensure_development_thread

    tid = int(ensure_development_thread(title="UI work items", project_id=None, source_type="orchestrator"))
    item = compile_work_item(
        goal="Visualize chunks",
        tasks=[
            {"title": "Chunk A", "allowed_paths": ["a.txt"], "depends_on": [], "checks": ["a done"]},
            {"title": "Chunk B", "allowed_paths": ["b.txt"], "depends_on": [], "checks": ["b done"]},
        ],
    )
    item["chunks"][0]["complexity"] = "light"
    item["chunks"][1]["complexity"] = "critical"
    command = enqueue_command(
        tid, chunk_prompt(item, item["chunks"][0]), source="orchestrator", command_type="followup",
        metadata={"work_item": item, "work_item_chunk_id": item["chunks"][0]["id"]},
    )

    listed = list_thread_work_items(tid)
    assert len(listed) == 1
    assert listed[0]["id"] == item["id"]
    assert listed[0]["command_id"] == int(command["id"])
    assert [chunk["status"] for chunk in listed[0]["chunks"]] == ["pending", "pending"]

    item["chunks"][0]["status"] = "running"
    item["chunks"][0]["route"] = {"tier": "low", "selected": {"backend": "pi", "model": "tiny"}}
    record_chunk_result(item, item["chunks"][0]["id"], passed=True, summary="a done")
    save_work_item(int(command["id"]), item)
    listed = list_thread_work_items(tid)
    assert listed[0]["chunks"][0]["status"] == "passed"
    assert listed[0]["chunks"][0]["route"]["selected"]["model"] == "tiny"
