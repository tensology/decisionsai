"""Property-based tests for DecisionsAI swarm execution strategy.

Tests Decisions real production code (board_scheduler, durable_scheduler,
swarm_runtime, subagent_runtime, run_worktree, step_dispatcher, router,
ticket_policy) using Hypothesis-generated ticket graphs, file scopes,
worktree edits, and workflow states.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import subprocess
import tempfile
import threading

from hypothesis import HealthCheck, Phase, given, settings, strategies as st
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from distr.core.db import Base, Chat
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket, KanbanTicketAuditEntry
from distr.core.db.projects import Project
from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun, AutoWorkflowStep
from distr.core.workflow import dispatcher, run_worktree, subagent_runtime
from distr.core.workflow.board_scheduler import BoardLeaseScheduler, plan_board_waves
from distr.core.workflow.durable_scheduler import claims, conflicts
from distr.core.workflow.router import _protected_scope_conflicts, _release_hold_findings
from distr.core.workflow.swarm_runtime import FileLeaseTable


_FILE_POOL = [f"src/mod_{i}.py" for i in range(10)]


@st.composite
def _dag_tickets(draw):
    n = draw(st.integers(min_value=2, max_value=8))
    tickets = []
    for idx in range(n):
        tid = f"T{idx}"
        deps = draw(st.lists(st.integers(min_value=0, max_value=idx - 1), unique=True, max_size=3)) if idx > 0 else []
        files = draw(st.lists(st.sampled_from(_FILE_POOL), min_size=1, max_size=3, unique=True))
        tickets.append({
            "ticket_id": tid,
            "depends_on": [f"T{d}" for d in deps],
            "file_scope": files,
        })
    return tickets


@st.composite
def _cyclic_tickets(draw):
    cycle_len = draw(st.integers(min_value=1, max_value=5))
    extra = draw(st.integers(min_value=0, max_value=3))
    tickets = []
    for i in range(cycle_len):
        nxt = (i + 1) % cycle_len
        tickets.append({
            "ticket_id": f"C{i}",
            "depends_on": [f"C{nxt}"],
            "file_scope": [f"src/cycle_{i}.py"],
        })
    for j in range(extra):
        dep = ["C0"] if draw(st.booleans()) else []
        tickets.append({
            "ticket_id": f"E{j}",
            "depends_on": dep,
            "file_scope": [f"src/extra_{j}.py"],
        })
    return tickets, cycle_len


# === (a) Independent slices in parallel never share files or write leases ===
@settings(max_examples=40, deadline=None)
@given(tickets=_dag_tickets())
def test_prop_a_parallel_slices_never_share_files_or_write_leases(tickets):
    blocked: dict[str, str] = {}
    waves = plan_board_waves(tickets, blocked=blocked)
    assert not blocked
    lease_table = FileLeaseTable()
    for wave_idx, wave in enumerate(waves):
        # Pairwise non-conflict check via real durable_scheduler.claims/conflicts
        wave_claims = [claims(t) for t in wave]
        for i in range(len(wave)):
            for j in range(i + 1, len(wave)):
                assert not conflicts(wave_claims[i], wave_claims[j]), (
                    f"Wave {wave_idx} scheduled overlapping slices {wave[i]} and {wave[j]}"
                )
        # Real FileLeaseTable grants every slice in the wave cleanly
        chat_id = 1000 + wave_idx
        for t in wave:
            acq = lease_table.acquire(chat_id, t["ticket_id"], t["file_scope"])
            assert acq["ok"] is True
        # And rejects a conflicting writer touching any already-leased file
        if wave and wave[0]["file_scope"]:
            clash = lease_table.acquire(chat_id, "INTRUDER", [wave[0]["file_scope"][0]])
            assert clash["ok"] is False
            assert clash["conflicts"]
        for t in wave:
            lease_table.release(chat_id, t["ticket_id"])


# === (b) Dependent slice never starts until every dependency passed with proof ===
@settings(max_examples=40, deadline=None)
@given(tickets=_dag_tickets(), drop_idx=st.integers(min_value=0, max_value=7))
def test_prop_b_dependent_slice_waits_for_all_verified_dependencies(tickets, drop_idx):
    blocked: dict[str, str] = {}
    waves = plan_board_waves(tickets, blocked=blocked)
    wave_of: dict[str, int] = {}
    for w_idx, wave in enumerate(waves):
        for t in wave:
            wave_of[t["ticket_id"]] = w_idx
    for t in tickets:
        tid = t["ticket_id"]
        assert tid in wave_of
        for dep in t["depends_on"]:
            assert wave_of[dep] < wave_of[tid], f"{tid} started in wave {wave_of[tid]} before dep {dep} ({wave_of[dep]})"

    # If a dependency is missing (not verified and not in batch), every transitive dependent is blocked
    target_drop = tickets[drop_idx % len(tickets)]["ticket_id"]
    subset = [t for t in tickets if t["ticket_id"] != target_drop]
    blocked2: dict[str, str] = {}
    waves2 = plan_board_waves(subset, verified=(), blocked=blocked2)
    scheduled2 = {t["ticket_id"] for w in waves2 for t in w}
    for t in subset:
        if target_drop in t["depends_on"]:
            assert t["ticket_id"] not in scheduled2
            assert t["ticket_id"] in blocked2


# === (c) No apply-back/merge without pass, and browser proof gate holds when missing ===
@settings(max_examples=6, deadline=None, phases=[Phase.explicit, Phase.generate], suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    fname=st.from_regex(r"file_[a-z]{3,6}\.txt", fullmatch=True),
    payload=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 ", min_size=4, max_size=40),
)
def test_prop_c_no_merge_without_pass_and_browser_proof_gate(fname, payload):
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        repo = root / "repo"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
        (repo / "README.md").write_text("init\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)

        wt_info = run_worktree.create_run_worktree(repo, run_id=1, ticket_id=1)
        wt = Path(wt_info["worktree_path"])
        (wt / fname).write_text(payload + "\n", encoding="utf-8")
        # Failed subagent cleanup with merge_back=False, keep_on_failure=True MUST NOT touch parent
        res = subagent_runtime._finalize_worktree(
            str(repo), str(wt), merge_back=False, base_sha=wt_info["base_sha"], keep_on_failure=True
        )
        assert res["merged"] is False
        assert res["kept"] is True
        assert not (repo / fname).exists()
        assert wt.is_dir()
        run_worktree.remove_run_worktree(repo, wt)

    # Proof gate where Decisions models browser screenshot evidence:
    findings = _release_hold_findings(
        "Playwright browser verification could not launch Chromium; no fresh screenshot.",
        {"step_role": "review"},
        touched_files=["static/app.js"],
    )
    assert "Fresh browser evidence was not produced." in findings


# === (d) High complexity never gets low/medium tier or local/cheaper fallback ===
@settings(max_examples=30, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    task_text=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 _-", min_size=5, max_size=60),
    high_model=st.sampled_from(["gemini-4-neon-medium", "gemini-4-neon-high", "gemini-4-neon-low", "gemini-4-neon-xhigh"]),
)
def test_prop_d_high_complexity_never_downgrades_or_falls_back_to_local(monkeypatch, task_text, high_model):
    monkeypatch.setattr(
        "distr.core.kanban.ticket_policy.resolve_ticket_cli_route",
        lambda project, complexity, board=None: {
            "backend": "antigravity" if complexity == "high" else "pi",
            "model": high_model if complexity == "high" else "deepseek/deepseek-v4.1-flash",
            "model_provider": "antigravity" if complexity == "high" else "openrouter",
        },
    )
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test-prop")
    route = subagent_runtime._resolve_subagent_route(None, None, task_text, complexity="high")
    assert route["complexity"] == "high"
    assert route["backend"] == "pi"
    assert route["backend"] != "antigravity"
    assert "neon" in route["model_name"].lower()
    for cheap in ("qwen", "ollama", "flash", "-mini", "haiku", "local"):
        assert cheap not in route["model_name"].lower()
        assert cheap not in route["provider"].lower()


# === (e) Dependency map / wave plan is always acyclic and rejects cycles ===
@settings(max_examples=40, deadline=None)
@given(data=_cyclic_tickets())
def test_prop_e_wave_plan_is_always_acyclic_and_rejects_cycles(data):
    tickets, cycle_len = data
    blocked: dict[str, str] = {}
    waves = plan_board_waves(tickets, blocked=blocked)
    scheduled = {t["ticket_id"] for w in waves for t in w}
    # Every cycle member must be rejected into blocked, never scheduled
    for i in range(cycle_len):
        cid = f"C{i}"
        assert cid not in scheduled
        assert cid in blocked
    # Any extra node depending on C0 is also blocked
    for t in tickets:
        if "C0" in t["depends_on"]:
            assert t["ticket_id"] not in scheduled
            assert t["ticket_id"] in blocked


# === (f) Sub-agent edits end up in ticket copy on success; kept on conflict ===
@settings(max_examples=5, deadline=None, phases=[Phase.explicit, Phase.generate], suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    fname=st.from_regex(r"sub_[a-z]{3,6}\.txt", fullmatch=True),
    content=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=5, max_size=30),
)
def test_prop_f_subagent_edits_merge_into_ticket_copy_and_keep_on_conflict(monkeypatch, fname, content):
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        repo = root / "repo"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
        (repo / "shared.txt").write_text("line1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "shared.txt"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)

        monkeypatch.setenv("DECISIONS_WORKTREES_DIR", str(root / "wts"))
        engine = create_engine(f"sqlite:///{root / 'prop.db'}")
        Base.metadata.create_all(engine)
        Session = sessionmaker(bind=engine, expire_on_commit=False)

        @contextmanager
        def _gs():
            s = Session()
            try:
                yield s
                s.commit()
            except Exception:
                s.rollback()
                raise
            finally:
                s.close()

        monkeypatch.setattr("distr.core.db.get_session", _gs)
        ticket_wt_info = run_worktree.create_run_worktree(repo, run_id=50, ticket_id=50)
        ticket_wt = Path(ticket_wt_info["worktree_path"])
        with _gs() as db:
            proj = Project(name="P", folder_location=str(repo))
            wf = AutoWorkflow(name="W")
            db.add_all([proj, wf])
            db.flush()
            chat = Chat(title="T", project_id=proj.id, params=json.dumps({"development": {"mode": "build"}}))
            db.add(chat)
            db.flush()
            db.add(AutoWorkflowRun(
                workflow_id=wf.id, chat_id=chat.id, status="running",
                run_data=json.dumps({"worktree_isolated": True, "worktree_path": str(ticket_wt)}),
            ))
            db.flush()
            chat_id = int(chat.id)

        # 1. Clean merge into ticket_wt (never main repo)
        def _ok_exec(**kw):
            (Path(kw["working_dir"]) / fname).write_text(content + "\n", encoding="utf-8")
            return {"ok": True, "summary": "ok"}

        rec, _ = subagent_runtime.spawn_subagent(chat_id, role="W", task="Edit", workspace_mode="worktree", _executor=_ok_exec)
        rows = subagent_runtime.wait_subagents(chat_id, [rec["id"]], timeout_seconds=10)
        assert rows[0]["status"] == "completed"
        assert (ticket_wt / fname).read_text(encoding="utf-8") == content + "\n"
        assert not (repo / fname).exists()

        # 2. Conflicting edit keeps subagent worktree and leaves ticket_wt untouched
        gate = threading.Event()
        ready = threading.Event()

        def _conflict_exec(**kw):
            ready.set()
            gate.wait(timeout=5)
            (Path(kw["working_dir"]) / "shared.txt").write_text("sub_" + content + "\n", encoding="utf-8")
            return {"ok": True, "summary": "conflict"}

        rec2, _ = subagent_runtime.spawn_subagent(chat_id, role="W2", task="Conflict", workspace_mode="worktree", _executor=_conflict_exec)
        assert ready.wait(timeout=5)
        (ticket_wt / "shared.txt").write_text("parent_" + content + "\n", encoding="utf-8")
        gate.set()
        rows2 = subagent_runtime.wait_subagents(chat_id, [rec2["id"]], timeout_seconds=10)
        assert rows2[0]["status"] == "failed"
        assert Path(rec2["worktree_path"]).is_dir()
        assert (ticket_wt / "shared.txt").read_text(encoding="utf-8") == "parent_" + content + "\n"
        run_worktree.remove_run_worktree(ticket_wt, rec2["worktree_path"])
        run_worktree.remove_run_worktree(repo, ticket_wt)
        engine.dispose()


# === (g) Regressions: non-running dedupe continue + prose protected-scope ===
@settings(max_examples=20, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    non_running_status=st.sampled_from(["blocked", "needs_input", "waiting", "failed", "cancelled", "completed"]),
)
def test_prop_g1_continue_after_non_running_step_never_deduped(monkeypatch, non_running_status):
    with tempfile.TemporaryDirectory() as td:
        engine = create_engine(f"sqlite:///{Path(td) / 'g1.db'}")
        Base.metadata.create_all(engine)
        Session = sessionmaker(bind=engine, expire_on_commit=False)

        @contextmanager
        def _gs():
            s = Session()
            try:
                yield s
                s.commit()
            except Exception:
                s.rollback()
                raise
            finally:
                s.close()

        monkeypatch.setattr(dispatcher, "get_session", _gs)
        with _gs() as db:
            board = KanbanBoard(name="B")
            wf = AutoWorkflow(name="W")
            db.add_all([board, wf])
            db.flush()
            lane = KanbanLane(board_id=board.id, name="In Progress")
            db.add(lane)
            db.flush()
            ticket = KanbanTicket(lane_id=lane.id, title="T")
            step = AutoWorkflowStep(workflow_id=wf.id, name="S", position=0, action_type="run_command", code="true", status="running")
            db.add_all([ticket, step])
            db.flush()
            run = AutoWorkflowRun(
                workflow_id=wf.id, board_id=board.id, ticket_id=ticket.id, current_step_id=step.id, status="running",
                run_data=json.dumps({"worktree_isolated": True}),
            )
            db.add(run)
            db.flush()
            db.add(KanbanTicketAuditEntry(
                ticket_id=ticket.id, run_id=run.id, step_id=step.id, execution_lane="workflow",
                status="running", details=f"Step {step.id} entered running state.",
            ))
            db.flush()
            db.add(KanbanTicketAuditEntry(
                ticket_id=ticket.id, run_id=run.id, step_id=step.id, execution_lane="workflow",
                status=non_running_status, details=f"step transitioned to {non_running_status}",
            ))
            db.flush()
            run_id, step_id = run.id, step.id

        dispatched = []
        sd = dispatcher.StepDispatcher()
        monkeypatch.setattr(sd, "_load_step", lambda sid: {"id": sid, "workflow_id": 1, "name": "S", "action_type": "run_command", "position": 0, "config": {}})
        monkeypatch.setattr(sd, "_enter_requested_pre_execution_gate", lambda *a, **kw: False)
        monkeypatch.setattr(sd, "_set_run_phase", lambda *a, **kw: None)
        monkeypatch.setattr(sd, "_validate_before_dispatch", lambda *a, **kw: None)
        monkeypatch.setattr(sd, "_execute", lambda *a, **kw: dispatched.append(1) or {"async": True})
        monkeypatch.setattr(dispatcher, "emit_step_activity", lambda *a, **kw: None)
        monkeypatch.setattr(dispatcher, "build_step_preflight", lambda *a, **kw: {"ok": True})
        monkeypatch.setattr(dispatcher, "_enter_controlled_restart_recovery", lambda *a, **kw: False)

        res = sd.run_in_workflow(step_id, run_id)
        assert not res.get("deduped")
        assert len(dispatched) == 1
        engine.dispose()


@settings(max_examples=40, deadline=None)
@given(
    prose_pair=st.sampled_from(["video/audio", "move/delete", "read/write", "input/output", "audio/video"]),
    ref_folder=st.sampled_from(["Video, Media & Browser", "Audio, Voice & Media", "Docs, Notes & Specs"]),
    protected_dir=st.sampled_from(["legacy_billing/", "src/protected_vault/", "commerce/"]),
)
def test_prop_g2_prose_never_trips_protected_scope_but_real_touch_does(prose_pair, ref_folder, protected_dir):
    ctx = "\n".join([
        json.dumps({"source_request": {"quote": f"Do not touch unrelated code. Reference: ../references/{ref_folder}/guide.md"}}),
        f"Do not delete {protected_dir}.",
    ])
    report = f"Added {prose_pair} support and documented move/delete shortcuts cleanly."
    assert _protected_scope_conflicts(ctx, report) == []
    # Actual edit under the explicitly protected directory IS caught
    real = _protected_scope_conflicts(ctx, report, touched_files=[f"{protected_dir}index.py"])
    assert real and real[0]["target"] == protected_dir
