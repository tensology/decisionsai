"""Reopened tickets can be dispatched again, and a landed worktree stays applied."""
from __future__ import annotations

import json

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from distr.core.db import Base
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun
from distr.core.work_intake.service import closed_ticket_execution_error, reset_ticket_for_redispatch
from distr.core.workflow.run_worktree import create_run_worktree
from distr.core.workflow.worktree_completion import completion_status_for_worktree


def test_moving_completed_ticket_to_backlog_clears_dispatch_lock():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        board = KanbanBoard(name="Board")
        backlog = KanbanLane(name="Backlog", board=board, position=0)
        done = KanbanLane(name="Complete", board=board, position=3)
        ticket = KanbanTicket(
            title="QA rerun",
            lane=done,
            workflow_status="completed",
            context_notes=json.dumps({"dispatch": {"key": "pi-write-dispatch-1", "owner": "workflow:466"}}),
        )
        db.add_all((board, ticket))
        db.commit()
        assert closed_ticket_execution_error(ticket, backlog, board) is not None
        assert reset_ticket_for_redispatch(ticket, backlog, board) is True
        db.commit()
        db.refresh(ticket)
        notes = json.loads(ticket.context_notes or "{}")
        assert ticket.workflow_status is None
        assert "dispatch" not in notes
        assert closed_ticket_execution_error(ticket, backlog, board) is None


def test_successful_merge_status_survives_later_rollback(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_WORKTREES_DIR", str(tmp_path / "wts"))
    repo = tmp_path / "repo"
    repo.mkdir()
    import subprocess

    def git(*args):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

    git("init", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@local")
    (repo / "app.py").write_text("value = 1\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-m", "initial")
    wt = create_run_worktree(repo, run_id=466, ticket_id=526)
    from pathlib import Path

    Path(wt["worktree_path"], "app.py").write_text("value = 2\n", encoding="utf-8")

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        workflow = AutoWorkflow(name="T3")
        db.add(workflow)
        db.flush()
        run = AutoWorkflowRun(
            workflow_id=workflow.id,
            status="running",
            run_data=json.dumps({
                "worktree_isolated": True,
                "worktree_path": wt["worktree_path"],
                "worktree_source_folder": wt["source_folder"],
                "worktree_base_sha": wt["base_sha"],
                "worktree_status": "active",
            }),
        )
        db.add(run)
        db.commit()
        run_id = run.id

    with Session() as db:
        run = db.get(AutoWorkflowRun, run_id)
        data = json.loads(run.run_data)
        status, data, reason = completion_status_for_worktree("completed", data)
        assert status == "completed"
        assert data["worktree_status"] == "applied"
        assert not Path(wt["worktree_path"]).exists()
        run.run_data = json.dumps(data)
        db.commit()
        run.status = "failed"
        run.run_data = json.dumps({**data, "worktree_status": "active"})
        db.rollback()

    with Session() as db:
        stored = db.get(AutoWorkflowRun, run_id)
        saved = json.loads(stored.run_data)
        assert saved["worktree_status"] == "applied"
        assert stored.status == "running"
        assert (repo / "app.py").read_text(encoding="utf-8") == "value = 2\n"


def test_complete_run_keeps_applied_worktree_when_evidence_write_fails(tmp_path, monkeypatch):
    import contextlib
    from unittest.mock import MagicMock, patch

    monkeypatch.setenv("DECISIONS_WORKTREES_DIR", str(tmp_path / "wts"))
    repo = tmp_path / "repo"
    repo.mkdir()
    import subprocess
    from pathlib import Path

    def git(*args):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

    git("init", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@local")
    (repo / "app.py").write_text("value = 1\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-m", "initial")
    wt = create_run_worktree(repo, run_id=466, ticket_id=526)
    Path(wt["worktree_path"], "app.py").write_text("value = 2\n", encoding="utf-8")

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)

    @contextlib.contextmanager
    def get_session():
        session = factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    with get_session() as db:
        workflow = AutoWorkflow(name="T3")
        db.add(workflow)
        db.flush()
        run = AutoWorkflowRun(
            workflow_id=workflow.id,
            status="running",
            run_data=json.dumps({
                "worktree_isolated": True,
                "worktree_path": wt["worktree_path"],
                "worktree_source_folder": wt["source_folder"],
                "worktree_base_sha": wt["base_sha"],
                "worktree_status": "active",
            }),
        )
        db.add(run)
        db.flush()
        run_id = run.id

    def boom(*_args, **_kwargs):
        raise OSError("evidence write failed")

    from distr.core.workflow.dispatcher.continuations import complete_run

    with patch("distr.core.workflow.dispatcher.get_session", get_session), patch(
        "distr.core.workflow.dispatcher.increment_workflow_updated", MagicMock()
    ), patch("distr.core.workflow.dispatcher.record_workflow_chat_event", MagicMock()), patch(
        "distr.core.workflow.dispatcher.continuations._record_workflow_qa_evidence_packet", boom
    ):
        try:
            complete_run(run_id, "completed")
        except OSError:
            pass

    with get_session() as db:
        stored = db.get(AutoWorkflowRun, run_id)
        saved = json.loads(stored.run_data or "{}")
        assert saved.get("worktree_status") == "applied"
        assert not Path(wt["worktree_path"]).exists()
        assert (repo / "app.py").read_text(encoding="utf-8") == "value = 2\n"
