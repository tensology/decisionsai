"""A Development ticket can bind its normal worker to a separate local worktree."""

import json
import subprocess
import threading
from pathlib import Path

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from distr.core.db import Chat
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
from distr.core.db.projects import Project
from distr.core.turn_runtime import TurnResult
from distr.core.workflow import development_harness as harness
from distr.core.workflow.development_worktree import validate_development_worktree
from distr.gui.web.routes.development.threads import register_routes
from tests.core.test_proposal_continuity_integration import _join_new_workers, intake


def git(folder, *args):
    return subprocess.run(
        ["git", "-C", str(folder), *args], check=True, capture_output=True, text=True,
    ).stdout.strip()


def create_repo(root):
    git(root, "init", "-q", "--initial-branch=main")
    (root / "note.txt").write_text("committed\n")
    git(root, "add", "note.txt")
    tree = git(root, "write-tree")
    head = git(root, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
               "commit-tree", tree, "-m", "initial")
    git(root, "update-ref", "HEAD", head)


def test_rejects_a_different_repo_and_the_primary_checkout(tmp_path):
    root, other = tmp_path / "root", tmp_path / "other"
    for repo in (root, other):
        repo.mkdir()
        create_repo(repo)
    for candidate in (root, other):
        with pytest.raises(ValueError, match="separate registered Git worktree"):
            validate_development_worktree(root, candidate)
    linked = tmp_path / "linked"
    git(root, "worktree", "add", "-q", "--detach", str(linked))
    assert validate_development_worktree(root, linked)["path"] == str(linked.resolve())


def test_ticket_creation_runs_inside_a_bound_worktree_and_never_falls_back(intake, tmp_path, monkeypatch):
    session, _, projects = intake
    with session() as db:
        project = db.get(Project, projects[0])
        root = Path(project.folder_location)
        board = KanbanBoard(name="Synthetic board", source="local", default_project_id=project.id)
        db.add(board)
        db.flush()
        lane = KanbanLane(board_id=board.id, name="Backlog", position=0)
        db.add(lane)
        db.flush()
        ticket = KanbanTicket(lane_id=lane.id, title="Verify fixture", linked_project_id=project.id)
        db.add(ticket)
        db.commit()
        board_id, ticket_id = board.id, ticket.id
    create_repo(root)
    linked = tmp_path / "linked"
    git(root, "worktree", "add", "-q", "--detach", str(linked))
    original = root / "note.txt"
    original.write_text("user edit\n")
    calls = []

    async def execute(request, **kwargs):
        calls.append((request.project.folder_location, request.scope.project_folder))
        (Path(request.scope.project_folder) / "worker.txt").write_text("scratch proof")
        return TurnResult(success=False, backend_id="pi", model="auto",
                          runtime_id="cli_harness", error="Fixture worker stopped")

    monkeypatch.setattr("distr.core.turn_runtime.execute_turn", execute)
    monkeypatch.setattr("distr.gui.web.security.get_internal_api_token", lambda: "synthetic-token")
    monkeypatch.setattr("distr.core.settings.load_settings_from_db", lambda: {})
    app, router = FastAPI(), APIRouter()
    register_routes(router, None)
    app.include_router(router)
    client = TestClient(app)
    payload = {"prompt": "Implement the fixture change", "project_id": projects[0],
               "ticket_id": ticket_id, "board_key": f"decisions:{board_id}", "board_provider": "local",
               "route_mode": "manual", "backend": "pi", "provider": "ollama", "model_name": "fixture-model",
               "worktree_path": str(linked)}
    endpoint = "/workflows/studio/tasks"
    headers = {"X-DecisionsAI-Internal-Token": "synthetic-token"}
    assert client.post(endpoint, json=payload).status_code == 401
    bad = client.post(endpoint, headers=headers, json={**payload, "worktree_path": str(root)})
    assert bad.status_code == 422, bad.text
    bad_route = client.post(endpoint, headers=headers, json={**payload, "model_name": ""})
    assert bad_route.status_code == 422, bad_route.text
    with session() as db:
        assert db.get(KanbanTicket, ticket_id).source_chat_id is None
    previous = set(threading.enumerate())
    response = client.post(endpoint, headers=headers, json=payload)
    assert response.status_code == 200, response.text
    chat_id = response.json()["task"]["id"]
    _join_new_workers(chat_id, previous)

    assert calls == [(str(linked.resolve()), str(linked.resolve()))]
    assert (linked / "worker.txt").read_text() == "scratch proof"
    assert original.read_text() == "user edit\n"
    assert not (root / "worker.txt").exists()
    with session() as db:
        metadata = json.loads(db.get(Chat, chat_id).params)["development"]
        assert metadata["worktree"]["path"] == str(linked.resolve())
        assert db.get(Project, projects[0]).folder_location == str(root)

    moved = tmp_path / "relocated"
    git(root, "worktree", "move", str(linked), str(moved))
    followup = client.post(endpoint + f"/{chat_id}/messages", json={"message": "Continue the change"})
    assert followup.status_code in (409, 422), followup.text
    assert "worktree" in followup.json()["detail"].lower()
    assert len(calls) == 1
