"""Tests for Phase 4: Event-Driven Intake & Speculative Shadow Pre-Execution."""

from __future__ import annotations

from pathlib import Path
import subprocess
import threading

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import distr.core.db.kanban  # noqa: F401
import distr.core.db.projects  # noqa: F401
import distr.core.db.workflow  # noqa: F401
from distr.core.db import Base
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
from distr.core.db.projects import Project
from distr.core.incoming import events as incoming_events
from distr.core.incoming import speculative_shadow as shadow
from distr.core.workflow import ticket_dispatch
from distr.core.workflow.development_worktree import WorktreePool


@pytest.fixture(autouse=True)
def _clear_shadow_cache():
    shadow.clear_shadow_cache_for_tests()
    yield
    shadow.clear_shadow_cache_for_tests()


def _init_sample_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    (path / "src").mkdir()
    (path / "tests").mkdir()
    (path / "src" / "checkout_service.py").write_text("def checkout(): return True\n", encoding="utf-8")
    (path / "src" / "billing_export.py").write_text("def export(): return []\n", encoding="utf-8")
    (path / "tests" / "test_checkout_service.py").write_text("def test_checkout(): assert True\n", encoding="utf-8")
    (path / "tests" / "test_billing_export.py").write_text("def test_export(): assert True\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True)
    return path


def test_shadow_pre_execution_maps_files_tests_and_warms_worktree(tmp_path):
    repo = _init_sample_repo(tmp_path / "repo")
    pool = WorktreePool(pool_root=tmp_path / "pool")
    try:
        res = shadow.run_shadow_pre_execution(
            proposal_key="prop-101",
            title="Fix checkout_service crash on empty cart",
            description="Customers report checkout_service fails when submitting.",
            project_id=9,
            project_folder=str(repo),
            warm_worktree=True,
            worktree_pool=pool,
        )

        assert res.status == "ready"
        assert res.warm_worktree_ready is True
        assert pool.stats(repo)["idle"] == 1
        assert "src/checkout_service.py" in res.candidate_files
        assert "tests/test_checkout_service.py" in res.suggested_tests
        assert "Likely files:" in res.hydrated_context_summary

        # Risky classification for schema migrations
        risky = shadow.run_shadow_pre_execution(
            proposal_key="prop-102",
            title="Add a schema migration for invoices",
            project_folder=str(repo),
            warm_worktree=False,
        )
        assert risky.complexity == "risky"
    finally:
        pool.cleanup(repo)


def test_enqueue_shadow_pre_execution_runs_in_background_and_caches(tmp_path):
    repo = _init_sample_repo(tmp_path / "repo")
    done = threading.Event()
    captured = []

    def _on_ready(res):
        captured.append(res)
        done.set()

    queued = shadow.enqueue_shadow_pre_execution(
        proposal_key="prop-bg-1",
        title="Update billing_export CSV columns",
        project_folder=str(repo),
        warm_worktree=False,
        on_ready=_on_ready,
    )
    assert queued is True
    assert done.wait(timeout=5.0)
    assert len(captured) == 1
    cached = shadow.get_shadow_result(proposal_key="prop-bg-1")
    assert cached is not None
    assert "src/billing_export.py" in cached["candidate_files"]


def test_incoming_event_listeners_trigger_without_polling(monkeypatch):
    monkeypatch.setattr("distr.gui.web.workflow_events.increment_workflow_updated", lambda: None)
    monkeypatch.setattr("distr.gui.web.routes.chat.publish_topic_event_threadsafe", lambda *_a, **_kw: None)
    received = []

    def _listener(payload):
        received.append(payload)

    incoming_events.register_incoming_listener(_listener)
    try:
        incoming_events.publish_incoming_change(event="proposal_created", request_id="p-77", status="new")
        assert len(received) == 1
        assert received[0]["request_id"] == "p-77"
    finally:
        incoming_events.unregister_incoming_listener(_listener)

    incoming_events.publish_incoming_change(event="proposal_created", request_id="p-78", status="new")
    assert len(received) == 1


def test_ticket_dispatch_injects_cached_shadow_pre_execution(tmp_path, monkeypatch):
    repo = _init_sample_repo(tmp_path / "repo")
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=True)
    monkeypatch.setattr(ticket_dispatch, "get_session", lambda: factory())

    with factory() as db:
        project = Project(name="Demo", folder_location=str(repo))
        db.add(project)
        db.flush()
        board = KanbanBoard(name="Board", default_project_id=project.id)
        db.add(board)
        db.flush()
        lane = KanbanLane(board_id=board.id, name="Ready", position=0)
        db.add(lane)
        db.flush()
        ticket = KanbanTicket(
            lane_id=lane.id,
            title="Fix checkout_service button",
            linked_project_id=project.id,
            external_id="PROP-900",
        )
        db.add(ticket)
        db.commit()
        ticket_id = int(ticket.id)

    shadow.run_shadow_pre_execution(
        proposal_key=f"ticket:{ticket_id}",
        title="Fix checkout_service button",
        project_folder=str(repo),
        warm_worktree=False,
    )

    item = ticket_dispatch.build_ticket_run_item(ticket_id, workflow_id=1)
    assert "shadow_pre_execution" in item["run_metadata"]
    assert "src/checkout_service.py" in item["run_metadata"]["shadow_pre_execution"]["candidate_files"]
    assert "[Speculative Pre-Triage]" in item["context"]
