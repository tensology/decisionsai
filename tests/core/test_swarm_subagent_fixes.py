"""Focused unit and regression tests for the 8 swarm & sub-agent fixes."""
from __future__ import annotations

import json
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from distr.core.db import Base, Chat
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket, KanbanTicketAuditEntry
from distr.core.db.projects import Project
from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun, AutoWorkflowStep
from distr.core.kanban import project_watchdog
from distr.core.workflow import dispatcher, run_briefing, run_worktree, subagent_runtime
from distr.core.workflow.router import _protected_scope_conflicts


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)


def _make_temp_db(tmp_path: Path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'test.db'}")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    from contextlib import contextmanager

    @contextmanager
    def _get_session():
        s = Session()
        try:
            yield s
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    monkeypatch.setattr("distr.core.db.get_session", _get_session)
    monkeypatch.setattr(run_briefing, "get_session", _get_session)
    monkeypatch.setattr(project_watchdog, "get_session", _get_session)
    monkeypatch.setattr(dispatcher, "get_session", _get_session)
    return _get_session, engine


# === FIX 1: Per-thread sub-agent cap & atomic spawn lock ===
def test_fix1_default_cap_is_8_and_concurrent_spawns_are_atomic(tmp_path, monkeypatch):
    assert subagent_runtime.MAX_CONCURRENT_SUBAGENTS == 8
    get_session, engine = _make_temp_db(tmp_path, monkeypatch)
    monkeypatch.setenv("DECISIONS_WORKTREES_DIR", str(tmp_path / "worktrees"))
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    with get_session() as db:
        proj = Project(name="P1", folder_location=str(repo))
        db.add(proj)
        db.flush()
        chat = Chat(title="Dev", project_id=proj.id, params=json.dumps({"development": {"mode": "build"}}))
        db.add(chat)
        db.flush()
        chat_id = int(chat.id)

    gate = threading.Event()
    cap = subagent_runtime.MAX_CONCURRENT_SUBAGENTS

    def hold_exec(**kwargs):
        gate.wait(timeout=5)
        return {"ok": True, "summary": "done"}

    def try_spawn(idx: int):
        try:
            rec, _ = subagent_runtime.spawn_subagent(
                chat_id, role=f"R{idx}", task=f"T{idx}", read_only=True, _executor=hold_exec
            )
            return ("ok", rec["id"])
        except subagent_runtime.SubagentCapacityError:
            return ("cap", None)

    with ThreadPoolExecutor(max_workers=14) as pool:
        results = list(pool.map(try_spawn, range(14)))
    ok_ids = [r[1] for r in results if r[0] == "ok"]
    cap_errs = [r for r in results if r[0] == "cap"]
    assert len(ok_ids) == cap
    assert len(cap_errs) == 14 - cap
    gate.set()
    subagent_runtime.wait_subagents(chat_id, ok_ids, timeout_seconds=5)
    engine.dispose()


# === FIX 2: Ticket concurrency respects workflow max_parallel_tickets up to 12 ===
def test_fix2_watchdog_and_queue_use_workflow_max_parallel_up_to_12(tmp_path, monkeypatch):
    assert project_watchdog.MAX_ACTIVE_TICKETS == 12
    assert project_watchdog._capacity(9) == 9
    assert project_watchdog._capacity(25) == 12
    assert project_watchdog._capacity(None) == 1
    get_session, engine = _make_temp_db(tmp_path, monkeypatch)
    with get_session() as db:
        wf_par = AutoWorkflow(name="Par", run_settings=json.dumps({"execution_mode": "parallel", "max_parallel_tickets": 7}))
        wf_seq = AutoWorkflow(name="Seq", run_settings=json.dumps({"execution_mode": "sequential", "max_parallel_tickets": 7}))
        db.add_all([wf_par, wf_seq])
        db.flush()
        assert project_watchdog._workflow_ticket_limit(db, wf_par.id) == 7
        assert project_watchdog._workflow_ticket_limit(db, wf_seq.id) == 1
    engine.dispose()


# === FIX 3 & FIX 4: Seed from ticket worktree, merge back on success, keep on conflict/fail, no silent fallback ===
def test_fix3_fix4_subagent_uses_ticket_worktree_seeds_merges_and_keeps_on_conflict(tmp_path, monkeypatch):
    get_session, engine = _make_temp_db(tmp_path, monkeypatch)
    monkeypatch.setenv("DECISIONS_WORKTREES_DIR", str(tmp_path / "worktrees"))
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    # Create isolated ticket worktree with uncommitted state
    ticket_wt_info = run_worktree.create_run_worktree(repo, run_id=900, ticket_id=501)
    ticket_wt = Path(ticket_wt_info["worktree_path"])
    (ticket_wt / "ticket_seed.txt").write_text("from ticket\n", encoding="utf-8")

    with get_session() as db:
        proj = Project(name="P", folder_location=str(repo))
        wf = AutoWorkflow(name="W")
        db.add_all([proj, wf])
        db.flush()
        chat = Chat(title="T", project_id=proj.id, params=json.dumps({"development": {"mode": "build"}}))
        db.add(chat)
        db.flush()
        run = AutoWorkflowRun(
            workflow_id=wf.id,
            chat_id=chat.id,
            status="running",
            run_data=json.dumps({"worktree_isolated": True, "worktree_path": str(ticket_wt)}),
        )
        db.add(run)
        db.flush()
        chat_id = int(chat.id)

    seen_seed = []

    def good_sub(**kwargs):
        wd = Path(kwargs["working_dir"])
        seen_seed.append((wd / "ticket_seed.txt").read_text(encoding="utf-8"))
        (wd / "sub_out.txt").write_text("from subagent\n", encoding="utf-8")
        return {"ok": True, "summary": "wrote sub_out.txt"}

    rec, _ = subagent_runtime.spawn_subagent(
        chat_id, role="Coder", task="Add file", workspace_mode="worktree", _executor=good_sub
    )
    rows = subagent_runtime.wait_subagents(chat_id, [rec["id"]], timeout_seconds=10)
    assert rows[0]["status"] == "completed"
    assert seen_seed == ["from ticket\n"]
    # Merged into ticket worktree, NOT main repo!
    assert (ticket_wt / "sub_out.txt").read_text(encoding="utf-8") == "from subagent\n"
    assert not (repo / "sub_out.txt").exists()
    assert not Path(rec["worktree_path"]).exists()

    # Conflict case: parent modifies same line while subagent runs -> worktree kept, parent untouched
    gate = threading.Event()
    started = threading.Event()

    def conflict_sub(**kwargs):
        wd = Path(kwargs["working_dir"])
        started.set()
        gate.wait(timeout=5)
        (wd / "README.md").write_text("subagent conflicting line\n", encoding="utf-8")
        return {"ok": True, "summary": "edited README"}

    rec_c, _ = subagent_runtime.spawn_subagent(
        chat_id, role="Conflicter", task="Edit README", workspace_mode="worktree", _executor=conflict_sub
    )
    assert started.wait(timeout=5)
    (ticket_wt / "README.md").write_text("parent conflicting line\n", encoding="utf-8")
    gate.set()
    rows_c = subagent_runtime.wait_subagents(chat_id, [rec_c["id"]], timeout_seconds=10)
    assert rows_c[0]["status"] == "failed"
    assert Path(rec_c["worktree_path"]).is_dir()
    assert (ticket_wt / "README.md").read_text(encoding="utf-8") == "parent conflicting line\n"

    # Failure to create worktree on non-git dir fails clearly instead of silent fallback
    non_git = tmp_path / "not_a_repo"
    non_git.mkdir()
    with pytest.raises(RuntimeError, match="not a Git repository"):
        subagent_runtime._maybe_create_worktree(str(non_git), chat_id, "bad1", requested_mode="worktree", read_only=False)

    run_worktree.remove_run_worktree(repo, ticket_wt)
    engine.dispose()


# === FIX 5: High-tier sub-agents reroute Gemini Neon to Pi API-key route; explicit antigravity still blocked ===
def test_fix5_high_tier_reroutes_to_pi_openrouter_and_preserves_tos_guard(monkeypatch):
    monkeypatch.setattr(
        "distr.core.kanban.ticket_policy.resolve_ticket_cli_route",
        lambda project, complexity, board=None: {
            "backend": "antigravity",
            "model": "gemini-4-neon-medium",
            "model_provider": "antigravity",
        },
    )
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test-dummy")
    route = subagent_runtime._resolve_subagent_route(None, None, "Complex refactor", complexity="high")
    assert route["backend"] == "pi"
    assert route["provider"] == "openrouter"
    assert route["model_name"] == "google/gemini-4-neon"

    # Explicit antigravity request remains forbidden by ToS guard
    with pytest.raises(ValueError, match="Antigravity"):
        subagent_runtime.spawn_subagent(1, role="X", task="Y", backend="antigravity")


# === FIX 6: Auto-approve routine passing step_review & log audit; stop on failures/destructive/input ===
def test_fix6_auto_approve_routine_step_review_and_stop_on_non_routine(tmp_path, monkeypatch):
    get_session, engine = _make_temp_db(tmp_path, monkeypatch)
    monkeypatch.setattr(run_briefing, "enter_step_review_wait", lambda **kw: "paused")
    with get_session() as db:
        board = KanbanBoard(name="B")
        wf = AutoWorkflow(name="W")
        db.add_all([board, wf])
        db.flush()
        lane = KanbanLane(board_id=board.id, name="In Progress")
        db.add(lane)
        db.flush()
        ticket = KanbanTicket(lane_id=lane.id, title="T1")
        s1 = AutoWorkflowStep(workflow_id=wf.id, name="Implement", position=0, action_type="run_command")
        s2 = AutoWorkflowStep(workflow_id=wf.id, name="Run tests", position=1, action_type="run_command")
        s_prod = AutoWorkflowStep(workflow_id=wf.id, name="Deploy to production", position=2, action_type="run_command")
        db.add_all([ticket, s1, s2, s_prod])
        db.flush()
        run = AutoWorkflowRun(
            workflow_id=wf.id, board_id=board.id, ticket_id=ticket.id, current_step_id=s1.id, status="running",
            run_data=json.dumps({"run_settings": {"human_checkpoints": True}}),
        )
        db.add(run)
        db.flush()
        run_id, s1_id, s2_id, s_prod_id, tid = run.id, s1.id, s2.id, s_prod.id, ticket.id

    # Routine passing step_review auto-approves (returns False) and logs audit
    paused = run_briefing.maybe_pause_before_next_step(
        run_id=run_id, completed_step_id=s1_id, passed=True, result_text="All unit tests passed.", next_step_id=s2_id
    )
    assert paused is False
    with get_session() as db:
        audits = db.query(KanbanTicketAuditEntry).filter(KanbanTicketAuditEntry.ticket_id == tid).all()
        assert any(a.final_verdict == "auto_approved" for a in audits)

    # Failed review STILL pauses
    assert run_briefing.maybe_pause_before_next_step(
        run_id=run_id, completed_step_id=s1_id, passed=False, result_text="Review failed.", next_step_id=s2_id
    ) is True

    # Production / destructive next step STILL pauses
    assert run_briefing.maybe_pause_before_next_step(
        run_id=run_id, completed_step_id=s1_id, passed=True, result_text="Ready.", next_step_id=s_prod_id
    ) is True
    engine.dispose()


# === FIX 7: Isolated dedupe does not stall when continuing after blocked / worker_needs_input ===
def test_fix7_isolated_dedupe_allows_continue_after_worker_needs_input(tmp_path, monkeypatch):
    get_session, engine = _make_temp_db(tmp_path, monkeypatch)
    with get_session() as db:
        board = KanbanBoard(name="B")
        wf = AutoWorkflow(name="W")
        db.add_all([board, wf])
        db.flush()
        lane = KanbanLane(board_id=board.id, name="In Progress")
        db.add(lane)
        db.flush()
        ticket = KanbanTicket(lane_id=lane.id, title="T389")
        step = AutoWorkflowStep(workflow_id=wf.id, name="Build", position=0, action_type="run_command", code="true", status="running")
        db.add_all([ticket, step])
        db.flush()
        run = AutoWorkflowRun(
            workflow_id=wf.id, board_id=board.id, ticket_id=ticket.id, current_step_id=step.id, status="running",
            run_data=json.dumps({"worktree_isolated": True}),
        )
        db.add(run)
        db.flush()
        # Earlier running audit entry, followed by blocked (worker_needs_input)
        db.add(KanbanTicketAuditEntry(
            ticket_id=ticket.id, run_id=run.id, step_id=step.id, execution_lane="workflow",
            status="running", details=f"Step {step.id} entered running state.",
        ))
        db.flush()
        db.add(KanbanTicketAuditEntry(
            ticket_id=ticket.id, run_id=run.id, step_id=step.id, execution_lane="workflow",
            status="blocked", details="worker_needs_input: which field?",
        ))
        db.flush()
        run_id, step_id = run.id, step.id

    dispatched = []
    sd = dispatcher.StepDispatcher()
    monkeypatch.setattr(sd, "_load_step", lambda sid: {"id": sid, "workflow_id": 1, "name": "Build", "action_type": "run_command", "position": 0, "config": {}})
    monkeypatch.setattr(sd, "_enter_requested_pre_execution_gate", lambda *a, **kw: False)
    monkeypatch.setattr(sd, "_set_run_phase", lambda *a, **kw: None)
    monkeypatch.setattr(sd, "_validate_before_dispatch", lambda *a, **kw: None)
    monkeypatch.setattr(sd, "_execute", lambda *a, **kw: dispatched.append((a, kw)) or {"async": True})
    monkeypatch.setattr(dispatcher, "emit_step_activity", lambda *a, **kw: None)
    monkeypatch.setattr(dispatcher, "build_step_preflight", lambda *a, **kw: {"ok": True})
    monkeypatch.setattr(dispatcher, "_enter_controlled_restart_recovery", lambda *a, **kw: False)

    res = sd.run_in_workflow(step_id, run_id)
    assert not res.get("deduped"), f"unexpected dedupe: {res}"
    assert len(dispatched) == 1, f"expected dispatch, got res={res}"

    # When newest audit entry IS running, isolated dedupe STILL prevents duplicate dispatch
    with get_session() as db:
        db.add(KanbanTicketAuditEntry(
            ticket_id=1, run_id=run_id, step_id=step_id, execution_lane="workflow",
            status="running", details=f"Step {step_id} entered running state.",
        ))
    res_dup = sd.run_in_workflow(step_id, run_id)
    assert res_dup.get("deduped") is True
    engine.dispose()


# === FIX 8: Protected-scope false positive regression (ticket 535) ===
def test_fix8_protected_scope_ignores_reference_json_and_prose_but_catches_real_edits():
    ticket_535_context = "\n".join([
        '{"source_request": {"quote": "Do not modify legacy billing. Reference docs at ../references/Video, Media & Browser/spec.md"}}',
        "See ../references/Video, Media & Browser/notes.md; do not rename existing exports.",
        "Do not delete src/protected_vault/.",
    ])
    prose_report = (
        "Implemented video/audio timeline scrubbing and move/delete keyboard shortcuts in the editor. "
        "All checks passed."
    )
    assert _protected_scope_conflicts(ticket_535_context, prose_report) == []

    # Concrete file edit inside explicitly protected path IS caught
    real_edit = _protected_scope_conflicts(
        ticket_535_context, prose_report, touched_files=["src/protected_vault/keys.py"]
    )
    assert real_edit and real_edit[0]["target"] == "src/protected_vault/"

    # Concrete destructive command against explicitly protected path IS caught
    real_cmd = _protected_scope_conflicts(
        ticket_535_context, "Next step: run rm -rf src/protected_vault/ to reset state."
    )
    assert real_cmd and real_cmd[0]["target"] == "src/protected_vault/"



# === FIX 9: completion_manifest exclusions template, retry error feedback, id->item normalisation ===
def test_fix9_completion_manifest_exclusions_template_and_normalisation(monkeypatch):
    import asyncio
    from distr.core.completion_protocol import validate_completion_manifest
    from distr.core.project_cli_backends.registry import pi_helpers

    base = {
        "objective": "Ship feature",
        "inventory": [{"id": "legacy", "status": "excluded", "reason": "out of scope"}],
        "negative_space_checks": [{"passed": True, "evidence": "checked"}],
        "journeys": [{"verified": True, "evidence": "passed"}],
        "blockers": [],
        "independent_audit": {"passed": True, "reviewed_against_original": True, "findings": []},
        "verdict": "complete",
    }
    res_no_approved = validate_completion_manifest({**base, "exclusions": [{"id": "legacy", "reason": "out of scope"}]})
    assert res_no_approved.valid is False
    assert any("approved=true" in e for e in res_no_approved.errors)

    res_with_approved = validate_completion_manifest({**base, "exclusions": [{"id": "legacy", "approved": True, "reason": "out of scope"}]})
    assert res_with_approved.valid is True
    assert res_with_approved.complete is True

    captured_cmd = []

    class _FakeStdout:
        async def readline(self):
            return b""

    class _FakeProc:
        pid = 99999
        returncode = 0
        stdout = _FakeStdout()
        stderr = None
        async def wait(self):
            return 0
        def terminate(self):
            pass
        def kill(self):
            pass

    async def _fake_exec(*cmd, **kw):
        captured_cmd.extend(cmd)
        return _FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    task = SimpleNamespace(
        project_folder="/tmp", folder="/tmp",
        model="auto",
        adapter_options={
            "expected_outputs": ["completion_manifest"],
            "prior_manifest_error": "exclusions[0] requires item, approved=true, and a reason",
        },
        origin="workflow", chat_id=None, project_id=1, run_id=1, step_id=1, ticket_id=1, execution_session_id=1, board_id=1, working_dir="/tmp", timeout_seconds=60, env={},
    )
    asyncio.run(pi_helpers._finalize_pi_workflow_session(pi_path="pi", task=task, on_event=None))
    prompt = captured_cmd[-1]
    assert '"exclusions": [{"item": "...", "approved": true, "reason": "..."}]' in prompt
    assert "exclusions[0] requires item, approved=true, and a reason" in prompt
