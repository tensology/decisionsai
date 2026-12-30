"""Unit and integration tests for per-ticket detached worktree isolation."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import pytest

from distr.core.workflow.run_worktree import (
    apply_run_worktree_to_main,
    capture_run_worktree_diff,
    cleanup_prior_ticket_worktrees,
    create_run_worktree,
    remove_run_worktree,
    should_isolate_run,
)
from distr.core.project_cli_backends.registry.pi_helpers import (
    _workspace_state_delta,
    _workspace_state_snapshot,
)


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.name", "Test")
    _git(path, "config", "user.email", "test@local")
    (path / "app.py").write_text(
        "\n".join(f"line_{i} = {i}" for i in range(1, 21)) + "\n",
        encoding="utf-8",
    )
    (path / "keep.txt").write_text("original\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-m", "initial")
    return path


def _branches(repo: Path) -> list[str]:
    out = _git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads")
    return sorted(line.strip() for line in out.splitlines() if line.strip())


def test_worktree_creation_seeding_cleanup_and_no_named_branches(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path / "repo")
    wt_root = tmp_path / "worktrees"
    monkeypatch.setenv("DECISIONS_WORKTREES_DIR", str(wt_root))

    # Uncommitted changes in main: tracked modification + untracked file
    (repo / "keep.txt").write_text("modified-in-main\n", encoding="utf-8")
    (repo / "untracked.txt").write_text("untracked-seed\n", encoding="utf-8")
    branches_before = _branches(repo)
    head_before = _git(repo, "rev-parse", "HEAD").strip()

    info = create_run_worktree(repo, run_id=101, ticket_id=42)
    wt = Path(info["worktree_path"])
    assert wt.is_dir()
    assert wt.parent == wt_root.resolve()
    assert info["seeded"] is True
    assert (wt / "keep.txt").read_text(encoding="utf-8") == "modified-in-main\n"
    assert (wt / "untracked.txt").read_text(encoding="utf-8") == "untracked-seed\n"

    # Detached HEAD: no named branches created
    sym = subprocess.run(
        ["git", "-C", str(wt), "symbolic-ref", "-q", "HEAD"],
        capture_output=True,
        text=True,
    )
    assert sym.returncode != 0  # detached HEAD
    assert _branches(repo) == branches_before
    assert _git(repo, "rev-parse", "HEAD").strip() == head_before

    # Diff right after seeding is empty (only run edits should be captured)
    empty_diff = capture_run_worktree_diff(wt, base_sha=info["base_sha"])
    assert empty_diff["has_changes"] is False

    # Cleanup removes worktree cleanly
    assert remove_run_worktree(repo, wt) is True
    assert not wt.exists()
    assert _branches(repo) == branches_before


def test_readonly_snapshot_isolation_between_parallel_worktrees(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path / "repo")
    monkeypatch.setenv("DECISIONS_WORKTREES_DIR", str(tmp_path / "wts"))

    wt_a = create_run_worktree(repo, run_id=201, ticket_id=1)["worktree_path"]
    wt_b = create_run_worktree(repo, run_id=202, ticket_id=2)["worktree_path"]
    assert wt_a != wt_b

    snap_b_before = _workspace_state_snapshot(wt_b)
    # Run A writes and modifies files inside its own worktree
    (Path(wt_a) / "only_in_a.txt").write_text("from run A\n", encoding="utf-8")
    (Path(wt_a) / "keep.txt").write_text("edited by A\n", encoding="utf-8")

    # Run B read-only snapshot must observe zero changes
    snap_b_after = _workspace_state_snapshot(wt_b)
    delta_b = _workspace_state_delta(snap_b_before, snap_b_after)
    assert delta_b["changed"] is False
    assert delta_b["total_changed"] == 0

    # Cleanup
    remove_run_worktree(repo, wt_a)
    remove_run_worktree(repo, wt_b)


def test_apply_back_direct_and_three_way_merge_uncommitted_no_branch(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path / "repo")
    monkeypatch.setenv("DECISIONS_WORKTREES_DIR", str(tmp_path / "wts"))
    branches_before = _branches(repo)
    head_before = _git(repo, "rev-parse", "HEAD").strip()

    wt_a = create_run_worktree(repo, run_id=301, ticket_id=10)
    wt_b = create_run_worktree(repo, run_id=302, ticket_id=11)

    # Run A modifies line_1 and adds file_a.txt
    lines_a = (Path(wt_a["worktree_path"]) / "app.py").read_text(encoding="utf-8").splitlines()
    lines_a[0] = "line_1 = 100  # run A"
    (Path(wt_a["worktree_path"]) / "app.py").write_text("\n".join(lines_a) + "\n", encoding="utf-8")
    (Path(wt_a["worktree_path"]) / "file_a.txt").write_text("hello A\n", encoding="utf-8")

    # Run B modifies line_20 (non-overlapping) and adds file_b.txt
    lines_b = (Path(wt_b["worktree_path"]) / "app.py").read_text(encoding="utf-8").splitlines()
    lines_b[-1] = "line_20 = 200  # run B"
    (Path(wt_b["worktree_path"]) / "app.py").write_text("\n".join(lines_b) + "\n", encoding="utf-8")
    (Path(wt_b["worktree_path"]) / "file_b.txt").write_text("hello B\n", encoding="utf-8")

    res_a = apply_run_worktree_to_main(repo, wt_a["worktree_path"], base_sha=wt_a["base_sha"])
    assert res_a["ok"] is True
    assert res_a["applied"] is True
    assert res_a["worktree_removed"] is True
    assert not Path(wt_a["worktree_path"]).exists()

    res_b = apply_run_worktree_to_main(repo, wt_b["worktree_path"], base_sha=wt_b["base_sha"])
    assert res_b["ok"] is True
    assert res_b["applied"] is True
    assert res_b["worktree_removed"] is True
    assert not Path(wt_b["worktree_path"]).exists()

    # Both edits landed in main as UNCOMMITTED changes; HEAD and branches unchanged
    merged = (repo / "app.py").read_text(encoding="utf-8")
    assert "line_1 = 100  # run A" in merged
    assert "line_20 = 200  # run B" in merged
    assert (repo / "file_a.txt").read_text(encoding="utf-8") == "hello A\n"
    assert (repo / "file_b.txt").read_text(encoding="utf-8") == "hello B\n"
    assert _git(repo, "rev-parse", "HEAD").strip() == head_before
    assert _branches(repo) == branches_before
    status = _git(repo, "status", "--porcelain")
    assert "app.py" in status
    assert "file_a.txt" in status
    assert "file_b.txt" in status


def test_apply_back_conflict_keeps_worktree_and_touches_nothing_in_main(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path / "repo")
    monkeypatch.setenv("DECISIONS_WORKTREES_DIR", str(tmp_path / "wts"))
    branches_before = _branches(repo)

    wt_a = create_run_worktree(repo, run_id=401, ticket_id=20)
    wt_b = create_run_worktree(repo, run_id=402, ticket_id=21)

    # Both runs edit the exact same line differently
    (Path(wt_a["worktree_path"]) / "keep.txt").write_text("version A\n", encoding="utf-8")
    (Path(wt_b["worktree_path"]) / "keep.txt").write_text("version B\n", encoding="utf-8")

    res_a = apply_run_worktree_to_main(repo, wt_a["worktree_path"], base_sha=wt_a["base_sha"])
    assert res_a["ok"] is True
    main_before_conflict = (repo / "keep.txt").read_text(encoding="utf-8")
    assert main_before_conflict == "version A\n"
    status_before_conflict = _git(repo, "status", "--porcelain")

    res_b = apply_run_worktree_to_main(repo, wt_b["worktree_path"], base_sha=wt_b["base_sha"])
    assert res_b["ok"] is False
    assert res_b["conflict"] is True
    assert res_b["worktree_removed"] is False
    # Worktree B is preserved for inspection
    assert Path(wt_b["worktree_path"]).is_dir()
    assert (Path(wt_b["worktree_path"]) / "keep.txt").read_text(encoding="utf-8") == "version B\n"
    # Main working tree and index are completely untouched
    assert (repo / "keep.txt").read_text(encoding="utf-8") == main_before_conflict
    assert "<<<<<<<" not in (repo / "keep.txt").read_text(encoding="utf-8")
    assert _git(repo, "status", "--porcelain") == status_before_conflict
    assert _branches(repo) == branches_before

    remove_run_worktree(repo, wt_b["worktree_path"])


def test_should_isolate_run_respects_flags():
    assert should_isolate_run({"branch_per_ticket": True}, {}, ticket_id=5) is True
    assert should_isolate_run({"branch_per_ticket": False}, {}, ticket_id=5) is False
    assert should_isolate_run({"branch_per_ticket": True}, {}, ticket_id=None) is False
    assert should_isolate_run({"branch_per_ticket": True}, {"isolate_worktree": False}, ticket_id=5) is False
    assert should_isolate_run({"branch_per_ticket": False}, {"isolate_worktree": True}, ticket_id=5) is True


def test_execution_lease_allows_parallel_isolated_worktrees_and_blocks_shared(tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from distr.core.db import Base
    from distr.core.db.kanban import ProjectExecutionSession
    from distr.core.db.projects import Project
    from distr.core.workflow.execution_lease import require_workspace_write_lease

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    shared = tmp_path / "shared"
    for d in (wt1, wt2, shared):
        d.mkdir()

    with Session() as db:
        proj = Project(name="P", folder_location=str(shared))
        db.add(proj)
        db.flush()
        db.add(ProjectExecutionSession(
            project_id=proj.id,
            ticket_id=1,
            run_id=10,
            status="running",
            route_type="project_cli",
            input_packet=json.dumps({"worktree_path": str(wt1), "ticket_id": 1}),
        ))
        db.commit()

        # Separate worktree: allowed
        assert require_workspace_write_lease(
            db, project_id=proj.id, input_packet={"worktree_path": str(wt2)}, ticket_id=2, run_id=11
        ) is None
        # Same worktree: blocked
        err = require_workspace_write_lease(
            db, project_id=proj.id, input_packet={"worktree_path": str(wt1)}, ticket_id=2, run_id=11
        )
        assert err is not None and "already running" in err


def test_cleanup_prior_ticket_worktrees_on_retry(tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from distr.core.db import Base
    from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun

    repo = _init_repo(tmp_path / "repo")
    monkeypatch.setenv("DECISIONS_WORKTREES_DIR", str(tmp_path / "wts"))
    wt = create_run_worktree(repo, run_id=501, ticket_id=77)
    assert Path(wt["worktree_path"]).is_dir()

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        wf = AutoWorkflow(name="Dev")
        db.add(wf)
        db.flush()
        failed_run = AutoWorkflowRun(
            workflow_id=wf.id,
            ticket_id=77,
            status="failed",
            run_data=json.dumps({
                "worktree_path": wt["worktree_path"],
                "worktree_source_folder": wt["source_folder"],
                "worktree_status": "active",
            }),
        )
        db.add(failed_run)
        db.commit()

        cleaned = cleanup_prior_ticket_worktrees(db, 77, exclude_run_id=999)
        db.commit()
        assert cleaned == [wt["worktree_path"]]
        assert not Path(wt["worktree_path"]).exists()
        db.refresh(failed_run)
        assert json.loads(failed_run.run_data)["worktree_status"] == "removed_on_retry"


def test_router_readonly_correction_hint_never_reverts_external_files():
    text = Path("distr/core/workflow/router.py").read_text(encoding="utf-8")
    assert "Revert only the files listed in the read-only evidence" not in text
    assert "never revert files you did" in text
    assert "Do not revert or undo files you did" in text



def test_sequential_workflow_blocks_second_project_run_while_parallel_isolated_allows(tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from distr.core.db import Base
    from distr.core.db.projects import Project
    from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun, AutoWorkflowStep
    import distr.core.workflow.dispatcher as disp

    repo = _init_repo(tmp_path / "repo")
    monkeypatch.setenv("DECISIONS_WORKTREES_DIR", str(tmp_path / "wts"))
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    monkeypatch.setattr(disp, "get_session", lambda: Session())
    monkeypatch.setattr("distr.core.workflow.canonical_execution.authorize_workflow", lambda **kw: {"contract": {"id": "c1"}})
    monkeypatch.setattr("distr.core.workflow.dispatcher.run_start.start_workflow_run", disp.start_workflow_run)

    with Session() as db:
        proj = Project(name="IsoProj", folder_location=str(repo))
        db.add(proj)
        db.flush()

        # Sequential workflow with concurrency_scope=project
        wf_seq = AutoWorkflow(
            name="SeqDev",
            run_settings=json.dumps({
                "execution_mode": "sequential",
                "concurrency_scope": "project",
                "max_parallel_tickets": 1,
                "branch_per_ticket": True,
            }),
        )
        db.add(wf_seq)
        db.flush()
        db.add(AutoWorkflowStep(workflow_id=wf_seq.id, position=1, name="S1", action_type="run_command", config=json.dumps({"command": "true"})))
        # Simulate an active run on ticket 1
        db.add(AutoWorkflowRun(
            workflow_id=wf_seq.id,
            ticket_id=1,
            status="running",
            run_data=json.dumps({"project_id": proj.id, "worktree_isolated": True}),
        ))

        # Parallel workflow with concurrency_scope=project and branch_per_ticket=True
        wf_par = AutoWorkflow(
            name="ParDev",
            run_settings=json.dumps({
                "execution_mode": "parallel",
                "concurrency_scope": "project",
                "max_parallel_tickets": 3,
                "branch_per_ticket": True,
            }),
        )
        db.add(wf_par)
        db.flush()
        db.add(AutoWorkflowStep(workflow_id=wf_par.id, position=1, name="S1", action_type="run_command", config=json.dumps({"command": "true"})))
        db.add(AutoWorkflowRun(
            workflow_id=wf_par.id,
            ticket_id=10,
            status="running",
            run_data=json.dumps({"project_id": proj.id, "worktree_isolated": True}),
        ))
        db.commit()
        seq_id, par_id, pid = wf_seq.id, wf_par.id, proj.id

    # Sequential workflow must still reject second run in the same project
    seq_res = disp.start_workflow_run(seq_id, context="t2", ticket_id=2, run_metadata={"project_id": pid}, dispatch_async=True)
    assert "already running a ticket for this project" in str(seq_res.get("error") or "")

    # Parallel isolated workflow must admit second run in the same project (stop before step dispatch)
    monkeypatch.setattr(disp, "StepDispatcher", type("DummyDisp", (), {"run_in_workflow": staticmethod(lambda *a, **kw: {"status": "ok"})}))
    par_res = disp.start_workflow_run(par_id, context="t11", ticket_id=11, run_metadata={"project_id": pid}, dispatch_async=False)
    assert not par_res.get("error"), par_res
    assert par_res.get("run_id")
    with Session() as db:
        r = db.get(AutoWorkflowRun, int(par_res["run_id"]))
        rd = json.loads(r.run_data or "{}")
        assert rd.get("worktree_isolated") is True
        assert rd.get("worktree_path") and Path(rd["worktree_path"]).is_dir()
        remove_run_worktree(repo, rd["worktree_path"])



def test_runner_honors_worktree_path_and_passes_to_execution_session(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    import distr.core.project_cli_backends.registry.runner as runner_mod
    from distr.core.project_cli_backends.base import BackendTaskResult

    wt = tmp_path / "wt_run"
    main = tmp_path / "main_repo"
    wt.mkdir()
    main.mkdir()

    captured = {}

    class FakeBackend:
        name = "pi"
        def setup_status(self):
            return SimpleNamespace(id="pi", name="pi", ready=True, state="ready", message="", setup_required=False, setup_instructions="")
        async def send_task(self, task, on_event=None):
            captured["task_folder"] = task.folder
            return BackendTaskResult(True, "pi", "pi", output="done")

    def fake_create_session(**kwargs):
        captured["input_packet"] = kwargs.get("input_packet")
        return 1234

    monkeypatch.setattr(runner_mod, "_reg", lambda: SimpleNamespace(
        normalize_backend_id=lambda b: b,
        get_project_backend_id=lambda p: "pi",
        get_backend=lambda b: FakeBackend(),
        _loop_handoff_extra=lambda wid, rid: {},
        _git_status_short=lambda folder: "",
        _workspace_state_snapshot=lambda folder: {},
        _workspace_state_delta=lambda a, b: {"changed": False},
        _completion_contract_error=lambda *a, **kw: "",
        _missing_required_tools_error=lambda *a, **kw: "",
    ))
    monkeypatch.setattr("distr.core.planning.prerequisites.require_plan_prerequisites", lambda *a, **kw: None)
    monkeypatch.setattr("distr.core.kanban.project_execution.create_execution_session", fake_create_session)
    monkeypatch.setattr("distr.core.kanban.project_execution.append_execution_event", lambda *a, **kw: None)
    monkeypatch.setattr("distr.core.kanban.project_execution.complete_execution_session", lambda *a, **kw: None)
    monkeypatch.setattr("distr.core.kanban.project_execution.execution_session_is_cancelled", lambda *a, **kw: False)
    monkeypatch.setattr("distr.core.kanban.canonical_launch.worker_contract_context", lambda *a, **kw: "")

    proj = SimpleNamespace(id=9, name="DecisionsAI", folder_location=str(main), coding_backend_model="auto")
    res = asyncio.run(runner_mod.run_project_task(
        project=proj,
        instruction="check",
        backend_id_override="pi",
        adapter_options={"worktree_path": str(wt)},
    ))
    assert res.success is True
    assert captured["task_folder"] == str(wt)
    assert captured["input_packet"]["folder"] == str(wt)
    assert captured["input_packet"]["worktree_path"] == str(wt)



@pytest.mark.parametrize("isolated", [True, False])
def test_dispatch_dedupe_is_per_run_for_isolated_worktrees(monkeypatch, isolated):
    from contextlib import contextmanager
    from types import SimpleNamespace
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from distr.core.db import Base
    from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun, AutoWorkflowStep
    from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
    from distr.core.kanban.ticket_audit import append_ticket_audit_entry
    import distr.core.workflow.dispatcher.step_dispatcher as sd

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        board = KanbanBoard(name="dedupe")
        db.add(board); db.flush()
        lane = KanbanLane(board_id=board.id, name="In Progress")
        db.add(lane); db.flush()
        ticket = KanbanTicket(lane_id=lane.id, title="dedupe")
        wf = AutoWorkflow(name="dedupe")
        db.add_all([ticket, wf]); db.flush()
        step = AutoWorkflowStep(workflow_id=wf.id, position=1, name="S", action_type="run_command", status="running")
        db.add(step); db.flush()
        run = AutoWorkflowRun(workflow_id=wf.id, ticket_id=ticket.id, status="running",
                              current_step_id=step.id,
                              run_data=json.dumps({"worktree_isolated": isolated}))
        db.add(run); db.flush()
        run_id, step_id, ticket_id = run.id, step.id, ticket.id
        db.commit()

    @contextmanager
    def session():
        with Session() as db:
            yield db

    class Reached(Exception):
        pass

    import logging
    monkeypatch.setattr(sd, "_d", lambda: SimpleNamespace(get_session=session, logger=logging.getLogger(__name__)))
    monkeypatch.setattr("distr.core.workflow.run_control.hold_before_step", lambda *a: None)
    monkeypatch.setattr("distr.core.planning.prerequisites.require_plan_prerequisites", lambda *a, **kw: None)

    dispatcher = sd.StepDispatcher()

    def reached(*a, **kw):
        raise Reached()

    monkeypatch.setattr(dispatcher, "_consume_pending_coordination_replan", reached)

    if isolated:
        with pytest.raises(Reached):
            dispatcher.run_in_workflow(step_id, run_id)
        with Session() as db:
            append_ticket_audit_entry(
                db, ticket_id=ticket_id, run_id=run_id, step_id=step_id, step_result_id=None,
                execution_lane="workflow", status="running", final_verdict="cannot_determine",
                summary="S started", details=f"Step {step_id} entered running state.",
            )
            db.commit()
        assert dispatcher.run_in_workflow(step_id, run_id).get("deduped") is True
        with Session() as db:
            append_ticket_audit_entry(
                db, ticket_id=ticket_id, run_id=run_id, step_id=step_id, step_result_id=None,
                execution_lane="workflow", status="failed", final_verdict="fail",
                summary="S: failed", details="retry",
            )
            db.commit()
        with pytest.raises(Reached):
            dispatcher.run_in_workflow(step_id, run_id)
    else:
        # Dedupe is now always per-run, never based on shared AutoWorkflowStep.status
        with pytest.raises(Reached):
            dispatcher.run_in_workflow(step_id, run_id)


def test_isolated_intermediate_step_does_not_complete_ticket_early(monkeypatch):
    from contextlib import contextmanager
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from distr.core.db import Base
    from distr.core.db.projects import Project
    from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun
    from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket, ProjectExecutionSession
    from distr.core.kanban import project_execution as pe

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        project = Project(name="P", folder_location="/tmp")
        board = KanbanBoard(name="early qa")
        wf = AutoWorkflow(name="early qa")
        db.add_all([project, board, wf]); db.flush()
        lane = KanbanLane(board_id=board.id, name="In Progress")
        db.add(lane); db.flush()
        ticket = KanbanTicket(lane_id=lane.id, title="early", workflow_status="running")
        db.add(ticket); db.flush()
        run = AutoWorkflowRun(workflow_id=wf.id, ticket_id=ticket.id, status="running",
                              run_data=json.dumps({"worktree_isolated": True, "worktree_status": "active"}))
        db.add(run); db.flush()
        es = ProjectExecutionSession(project_id=project.id, ticket_id=ticket.id, run_id=run.id,
                                     status="completed", route_type="project_cli",
                                     output_packet=json.dumps({"success": True}))
        db.add(es); db.commit()
        tid, eid, rid = ticket.id, es.id, run.id

    @contextmanager
    def session():
        with Session() as db:
            yield db

    advanced = []

    def advance(session, row, ticket):
        advanced.append(row.id)
        return True

    monkeypatch.setattr(pe, "get_session", session)
    monkeypatch.setattr(pe, "_has_verified_unchanged_result", lambda *a: True)
    monkeypatch.setattr(pe, "_advance_to_qa", advance)
    pe._record_ticket_outcome(eid)
    with Session() as db:
        assert db.get(KanbanTicket, tid).workflow_status == "running"
    assert advanced == []

    with Session() as db:
        run = db.get(AutoWorkflowRun, rid)
        run.run_data = "{}"
        db.commit()
    pe._record_ticket_outcome(eid)
    assert advanced == [eid]
    with Session() as db:
        assert db.get(KanbanTicket, tid).workflow_status == "completed"
