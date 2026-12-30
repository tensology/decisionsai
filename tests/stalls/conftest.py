"""Shared isolated SQLite + git-repo fixtures for thread stall edge-case tests.

Never touches live db/settings.db. Mocks only the LLM/CLI boundary; drives real
Decisions dispatcher, continuations, router, run_briefing, project_execution,
project_watchdog, ticket_queue, run_health, thread_lifecycle, followups, and
subagent_runtime code.
"""
from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

try:
    import distr.core.signals  # noqa: F401
except ImportError:
    _mock_signals = MagicMock()
    _mock_signals.signal_manager = MagicMock()
    sys.modules.setdefault("distr.core.signals", _mock_signals)
    sys.modules.setdefault("PySide6.QtCore", MagicMock())
    sys.modules.setdefault("PySide6", MagicMock())


def _configure_sqlite_pragmas(dbapi_conn, _connection_record):
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA journal_mode=WAL")
    cur.execute("PRAGMA synchronous=NORMAL")
    cur.execute("PRAGMA busy_timeout=5000")
    cur.close()


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    """Create a fresh temp SQLite DB with full Decisions schema and patch get_session everywhere."""
    import distr.core.db as db_mod
    from distr.core.db import Base

    import distr.core.db.kanban  # noqa: F401
    import distr.core.db.projects  # noqa: F401
    import distr.core.db.workflow  # noqa: F401

    db_file = tmp_path / "stalls_test.db"
    engine = create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False},
    )
    event.listen(engine, "connect", _configure_sqlite_pragmas)
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)

    @contextlib.contextmanager
    def _get_session():
        session = SessionFactory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    monkeypatch.setattr(db_mod, "get_session", _get_session, raising=False)
    monkeypatch.setattr(db_mod, "SessionLocal", SessionFactory, raising=False)
    monkeypatch.setattr(db_mod, "engine", engine, raising=False)

    for mod_name, mod in list(sys.modules.items()):
        if not mod_name.startswith("distr.") or mod is None:
            continue
        if getattr(mod, "get_session", None) is not None:
            monkeypatch.setattr(mod, "get_session", _get_session, raising=False)

    yield {
        "engine": engine,
        "session_factory": SessionFactory,
        "get_session": _get_session,
        "db_path": db_file,
    }
    engine.dispose()


@pytest.fixture
def temp_git_repo(tmp_path) -> Path:
    """Create a real local git repository with an initial commit for worktree/subagent tests."""
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Stall Test",
        "GIT_AUTHOR_EMAIL": "stall@test.local",
        "GIT_COMMITTER_NAME": "Stall Test",
        "GIT_COMMITTER_EMAIL": "stall@test.local",
    }
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, env=env, check=True, capture_output=True)
    (repo / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, env=env, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo, env=env, check=True, capture_output=True)
    return repo


def seed_workflow_graph(
    session,
    *,
    project_folder: str = "/tmp/stall-test-project",
    execution_mode: str = "parallel",
    max_parallel_tickets: int = 8,
    human_checkpoints: bool = False,
    step_count: int = 2,
    ticket_count: int = 1,
):
    """Seed Project, Board, Lanes, Tickets, AutoWorkflow, and linked AutoWorkflowSteps."""
    from distr.core.db import Chat
    from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
    from distr.core.db.projects import Project
    from distr.core.db.workflow import AutoWorkflow, AutoWorkflowStep

    project = Project(name="StallTestProj", folder_location=project_folder)
    session.add(project)
    session.flush()

    wf_settings = json.dumps({
        "execution_mode": execution_mode,
        "max_parallel_tickets": max_parallel_tickets,
        "human_checkpoints": human_checkpoints,
        "concurrency_scope": "workflow",
    })
    workflow = AutoWorkflow(
        name="Stall Test Dev Workflow",
        description="Test workflow",
        status="active",
        workflow_type="development",
        run_settings=wf_settings,
    )
    session.add(workflow)
    session.flush()

    board = KanbanBoard(
        name="Stall Board",
        default_project_id=project.id,
        default_workflow_id=workflow.id,
    )
    session.add(board)
    session.flush()

    backlog = KanbanLane(board_id=board.id, name="Backlog", position=0)
    in_progress = KanbanLane(board_id=board.id, name="In Progress", position=1)
    qa = KanbanLane(board_id=board.id, name="QA", position=2)
    session.add_all([backlog, in_progress, qa])
    session.flush()

    steps = []
    for i in range(step_count):
        s = AutoWorkflowStep(
            workflow_id=workflow.id,
            name=f"Step {i + 1}",
            description=f"Step {i + 1} desc",
            instruction=f"Execute step {i + 1} faithfully.",
            step_type="cli",
            position=i,
            status="idle",
            config=json.dumps({"role": "plan" if i == 0 else "implement"}),
        )
        session.add(s)
        steps.append(s)
    session.flush()

    for i in range(len(steps) - 1):
        steps[i].on_pass_goto = steps[i + 1].id
    session.flush()

    tickets = []
    for i in range(ticket_count):
        t = KanbanTicket(
            lane_id=backlog.id,
            title=f"Ticket {i + 1}",
            description=f"Description for ticket {i + 1}",
            linked_workflow_id=workflow.id,
            linked_project_id=project.id,
            position=i,
        )
        session.add(t)
        tickets.append(t)
    session.flush()

    chat = Chat(
        title="Stall Test Thread",
        project_id=project.id,
        params=json.dumps({}),
    )
    session.add(chat)
    session.flush()
    session.commit()

    return {
        "project": project,
        "workflow": workflow,
        "board": board,
        "lanes": {"backlog": backlog, "in_progress": in_progress, "qa": qa},
        "steps": steps,
        "tickets": tickets,
        "chat": chat,
    }

