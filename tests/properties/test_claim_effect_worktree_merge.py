"""Claim-versus-effect properties for workflow worktree completion.

No run reaches completed while its isolated worktree stays unmerged. Failed or
skipped merges end blocked with a needs_merge reason. Reconciliation demotes
existing completed runs whose worktree never landed.
"""
from __future__ import annotations

import json
import subprocess
import uuid
from pathlib import Path

from hypothesis import HealthCheck, given, settings as hyp_settings
from hypothesis import strategies as st
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from distr.core.db import Base
from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun
from distr.core.workflow.run_worktree import create_run_worktree
from distr.core.workflow.worktree_completion import (
    completion_status_for_worktree,
    reconcile_unmerged_completed_runs,
    worktree_needs_merge,
)

_HYP = dict(
    max_examples=20,
    deadline=None,
    database=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return res.stdout


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.name", "Test")
    _git(path, "config", "user.email", "test@local")
    (path / "app.py").write_text("value = 1\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-m", "initial")
    return path


@hyp_settings(**_HYP)
@given(change=st.booleans(), skip_merge=st.booleans())
def test_completed_requires_merged_worktree(tmp_path, monkeypatch, change, skip_merge):
    run_dir = tmp_path / f"case-{uuid.uuid4().hex}"
    run_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DECISIONS_WORKTREES_DIR", str(run_dir / "wts"))
    repo = _init_repo(run_dir / "repo")
    wt = create_run_worktree(repo, run_id=464, ticket_id=3)
    if change:
        Path(wt["worktree_path"], "app.py").write_text("value = 2\n", encoding="utf-8")
    run_data = {
        "worktree_isolated": True,
        "worktree_path": "" if skip_merge else wt["worktree_path"],
        "worktree_source_folder": wt["source_folder"],
        "worktree_base_sha": wt["base_sha"],
        "worktree_status": "active",
    }
    status, data, reason = completion_status_for_worktree("completed", run_data)
    if skip_merge:
        assert status != "completed"
        assert status == "blocked"
        assert "needs_merge" in (reason or data.get("terminal_warning") or "")
        assert worktree_needs_merge(data)
    else:
        assert status == "completed"
        assert data["worktree_status"] in {"applied", "applied_empty"}
        assert not worktree_needs_merge(data)
        if change:
            assert (repo / "app.py").read_text(encoding="utf-8") == "value = 2\n"


@hyp_settings(**_HYP)
@given(status=st.sampled_from(["active", "", "needs_merge", "conflict_kept"]))
def test_reconcile_never_leaves_unmerged_run_completed(tmp_path, status):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        wf = AutoWorkflow(name="T3")
        db.add(wf)
        db.flush()
        run = AutoWorkflowRun(
            workflow_id=wf.id,
            status="completed",
            run_data=json.dumps({
                "worktree_isolated": True,
                "worktree_path": str(tmp_path / "missing-wt"),
                "worktree_source_folder": str(tmp_path),
                "worktree_status": status,
            }),
        )
        db.add(run)
        db.commit()
        run_id = run.id
        report = reconcile_unmerged_completed_runs(db=db)
        assert report["demoted"] == 1
        stored = db.get(AutoWorkflowRun, run_id)
        assert stored.status != "completed"
        assert stored.status == "blocked"
        data = json.loads(stored.run_data)
        assert data["worktree_status"] == "needs_merge"
        assert "needs_merge" in data["terminal_warning"]


def test_run_464_shape_completed_worktree_never_merged_is_demoted(tmp_path):
    """Run 464 shape: completed, worktree recorded, directory gone, change not on main."""
    repo = _init_repo(tmp_path / "project")
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    missing_wt = tmp_path / "gone-worktree-464"
    with Session() as db:
        wf = AutoWorkflow(name="T3")
        db.add(wf)
        db.flush()
        run = AutoWorkflowRun(
            id=464,
            workflow_id=wf.id,
            status="completed",
            run_data=json.dumps({
                "worktree_isolated": True,
                "git_worktree_path": str(missing_wt),
                "worktree_source_folder": str(repo),
                "worktree_status": "applied",
                "worktree_base_sha": _git(repo, "rev-parse", "HEAD").strip(),
                "worktree_applied_files": ["app.py"],
            }),
        )
        db.add(run)
        db.commit()
        # Main still has the original file; the worktree change never landed.
        assert (repo / "app.py").read_text(encoding="utf-8") == "value = 1\n"
        report = reconcile_unmerged_completed_runs(db=db)
        assert report["demoted"] == 1
        stored = db.get(AutoWorkflowRun, 464)
        assert stored.status == "blocked"
        data = json.loads(stored.run_data)
        assert data["worktree_status"] == "needs_merge"
        assert "needs_merge" in data["terminal_warning"]

