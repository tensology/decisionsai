"""Unit and route tests for real Development subagent orchestration & Thread Orchestrator Mode."""

from __future__ import annotations

import json
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from distr.core.db import Chat, ChatAgent, PrimaryChatAgent, Settings, get_session
from distr.core.db.projects import Project
from distr.core.turn_runtime.context import development_system_instruction
from distr.core.turn_runtime.project_tools import ProjectToolExecutor
from distr.core.workflow import subagent_runtime
from distr.core.workflow.development_control import update_thread_controls
from distr.core.workflow.development_harness.routing_and_context import (
    _route,
    resolve_orchestrator_model_route,
)
from distr.core.workflow.development_threads import normalize_autonomy_level
from distr.gui.web.routes.development.threads import register_routes as register_dev_thread_routes


_CREATED_CHAT_IDS: list[int] = []
_CREATED_PROJECT_IDS: list[int] = []


@pytest.fixture(autouse=True)
def _cleanup_created_rows():
    yield
    with get_session() as db:
        for cid in reversed(_CREATED_CHAT_IDS):
            chat = db.get(Chat, cid)
            if chat is not None:
                db.delete(chat)
        for pid in reversed(_CREATED_PROJECT_IDS):
            proj = db.get(Project, pid)
            if proj is not None:
                db.delete(proj)
        db.commit()
    _CREATED_CHAT_IDS.clear()
    _CREATED_PROJECT_IDS.clear()


def _make_dev_thread(project_folder: str = "", *, autonomy_level: str = "orchestrate") -> tuple[int, int]:
    with get_session() as db:
        proj = Project(
            name=f"Subagent Test Project {time.monotonic_ns()}",
            folder_location=project_folder,
            description="Test project",
        )
        db.add(proj)
        db.flush()
        chat = Chat(
            title="Orchestrated Thread",
            project_id=proj.id,
            input="Build feature",
            response="",
            params=json.dumps(
                {
                    "development": {
                        "source_type": "prompt",
                        "autonomy_level": autonomy_level,
                        "subagents": [],
                    }
                }
            ),
        )
        db.add(chat)
        db.commit()
        _CREATED_CHAT_IDS.append(int(chat.id))
        _CREATED_PROJECT_IDS.append(int(proj.id))
        return int(chat.id), int(proj.id)


def _subagents_client() -> TestClient:
    app = FastAPI()
    router = APIRouter()
    register_dev_thread_routes(router, templates=None)
    app.include_router(router)
    return TestClient(app)


def test_subagent_spawn_wait_steer_stop_and_persistence(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_WORKTREES_DIR", str(tmp_path / "worktrees"))
    chat_id, _ = _make_dev_thread(str(tmp_path))
    events: list[tuple[int, str, str]] = []
    monkeypatch.setattr(
        subagent_runtime,
        "_publish_subagent_event",
        lambda cid, kind, sub: events.append((cid, kind, str(sub.get("id") or ""))),
    )

    started = threading.Event()
    release = threading.Event()
    seen_steering: list[str] = []

    def fake_executor(**kwargs):
        started.set()
        release.wait(timeout=3)
        seen_steering.extend(item.content for item in kwargs["steering"].drain())
        return {"ok": True, "summary": "Audited auth module", "output": "Details here"}

    created, subs = subagent_runtime.spawn_subagent(
        chat_id,
        role="Security Auditor",
        task="Audit auth endpoints",
        read_only=True,
        _executor=fake_executor,
    )
    assert created["status"] == "queued"
    assert created["read_only"] is True
    assert len(subs) == 1
    assert started.wait(timeout=2)

    steer = subagent_runtime.message_subagent(chat_id, created["id"], "Also check CSRF tokens")
    assert steer["accepted"] is True
    release.set()

    settled = subagent_runtime.wait_subagents(chat_id, [created["id"]], timeout_seconds=3)
    assert len(settled) == 1
    assert settled[0]["status"] == "completed"
    assert settled[0]["summary"] == "Audited auth module"
    assert seen_steering == ["Also check CSRF tokens"]

    # Stopped when not running returns accepted=False cleanly
    late_steer = subagent_runtime.message_subagent(chat_id, created["id"], "Too late")
    assert late_steer["accepted"] is False
    assert late_steer["reason"] == "subagent_not_running"

    persisted = subagent_runtime.list_subagents(chat_id)
    assert len(persisted) == 1
    assert persisted[0]["id"] == created["id"]
    kinds = [kind for _, kind, sid in events if sid == created["id"]]
    assert "queued" in kinds
    assert "running" in kinds
    assert "completed" in kinds


def test_subagent_parallel_capacity_depth_and_antigravity_tos(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_WORKTREES_DIR", str(tmp_path / "worktrees"))
    chat_id, _ = _make_dev_thread(str(tmp_path))

    # Depth limit guard
    with pytest.raises(ValueError, match="depth limit"):
        subagent_runtime.spawn_subagent(
            chat_id,
            role="Too Deep",
            task="Nested",
            depth=subagent_runtime.MAX_SUBAGENT_DEPTH,
            _executor=lambda **kw: {"ok": True},
        )

    # Anti-Gravity cross-harness delegation disabled
    with pytest.raises(ValueError, match="Antigravity"):
        subagent_runtime.spawn_subagent(
            chat_id,
            role="Blocked Harness",
            task="Run",
            backend="antigravity",
            _executor=lambda **kw: {"ok": True},
        )

    # Parallel fan-out > MAX_CONCURRENT_SUBAGENTS rejected upfront
    with pytest.raises(subagent_runtime.SubagentCapacityError):
        subagent_runtime.spawn_subagents_parallel(
            chat_id,
            [{"role": f"Worker {i}", "task": f"Task {i}"} for i in range(subagent_runtime.MAX_CONCURRENT_SUBAGENTS + 1)],
            _executor=lambda **kw: {"ok": True},
        )

    # Parallel fan-out of 3 works and wait=True collects all
    gate = threading.Event()
    entered = 0
    lock = threading.Lock()

    def concurrent_exec(**kwargs):
        nonlocal entered
        with lock:
            entered += 1
        gate.wait(timeout=3)
        return {"ok": True, "summary": f"Done {kwargs['role']}"}

    fan = subagent_runtime.spawn_subagents_parallel(
        chat_id,
        [
            {"role": "Reader 1", "task": "Inspect API", "read_only": True},
            {"role": "Reader 2", "task": "Inspect DB", "read_only": True},
            {"role": "Reader 3", "task": "Inspect UI", "read_only": True},
        ],
        wait=False,
        _executor=concurrent_exec,
    )
    assert len(fan["spawned_ids"]) == 3

    # A 4th concurrent subagent hits SubagentCapacityError
    with pytest.raises(subagent_runtime.SubagentCapacityError):
        subagent_runtime.spawn_subagent(
            chat_id,
            role="Reader 4",
            task="Overflow",
            read_only=True,
            _executor=concurrent_exec,
        )

    gate.set()
    waited = subagent_runtime.wait_subagents(chat_id, fan["spawned_ids"], timeout_seconds=3)
    assert all(row["status"] == "completed" for row in waited)
    assert entered == 3


def test_concurrent_writers_use_detached_worktree_without_branches(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("DECISIONS_WORKTREES_DIR", str(tmp_path / "worktrees"))
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
    branches_before = subprocess.run(
        ["git", "-C", str(repo), "branch", "--list"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout

    chat_id, _ = _make_dev_thread(str(repo))
    gate = threading.Event()
    writer_dirs: dict[str, str] = {}

    def writer_exec(**kwargs):
        writer_dirs[kwargs["role"]] = kwargs["working_dir"]
        # Second writer runs in detached worktree; modify file there so diff_summary captures it
        if kwargs["role"] == "Writer B":
            (repo / "marker.txt")  # untouched in main repo
            with open(f"{kwargs['working_dir']}/README.md", "a", encoding="utf-8") as fh:
                fh.write("edit from B\n")
        gate.wait(timeout=3)
        return {"ok": True, "summary": f"Finished {kwargs['role']}"}

    sub1, _ = subagent_runtime.spawn_subagent(chat_id, role="Writer A", task="Edit 1", _executor=writer_exec)
    sub2, _ = subagent_runtime.spawn_subagent(chat_id, role="Writer B", task="Edit 2", _executor=writer_exec)

    assert sub1["workspace_mode"] == "inherit"
    assert sub2["workspace_mode"] == "worktree"
    assert sub2["worktree_path"] != ""
    assert (tmp_path / "worktrees" / str(chat_id) / sub2["id"]).is_dir()

    gate.set()
    rows = {r["id"]: r for r in subagent_runtime.wait_subagents(chat_id, [sub1["id"], sub2["id"]], timeout_seconds=3)}
    assert rows[sub2["id"]]["status"] == "completed"
    assert "README.md" in rows[sub2["id"]]["diff_summary"]
    # Worktree directory is cleaned up after diff capture, and zero branches were created
    assert not (tmp_path / "worktrees" / str(chat_id) / sub2["id"]).exists()
    branches_after = subprocess.run(
        ["git", "-C", str(repo), "branch", "--list"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert branches_after == branches_before


def test_stop_subagent_cancels_active_token_and_persists_stopped(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_WORKTREES_DIR", str(tmp_path / "worktrees"))
    chat_id, _ = _make_dev_thread(str(tmp_path))
    entered = threading.Event()
    cancelled = threading.Event()

    def cancellable_exec(**kwargs):
        entered.set()
        for _ in range(100):
            if kwargs["cancellation"].cancelled:
                cancelled.set()
                kwargs["cancellation"].raise_if_cancelled()
            time.sleep(0.02)
        return {"ok": True}

    created, _ = subagent_runtime.spawn_subagent(
        chat_id,
        role="Long Task",
        task="Wait",
        _executor=cancellable_exec,
    )
    assert entered.wait(timeout=2)
    stopped, _ = subagent_runtime.stop_subagent(chat_id, created["id"])
    assert stopped["status"] == "stopped"
    assert cancelled.wait(timeout=2)
    rows = subagent_runtime.wait_subagents(chat_id, [created["id"]], timeout_seconds=3)
    assert rows[0]["status"] == "stopped"


def test_orchestrate_autonomy_level_and_conversational_orchestrator_routing(tmp_path):
    assert normalize_autonomy_level("orchestrate") == "orchestrate"
    assert normalize_autonomy_level("orchestrator") == "orchestrate"
    chat_id, proj_id = _make_dev_thread(str(tmp_path), autonomy_level="full")

    controls = update_thread_controls(chat_id, autonomy_level="orchestrate")
    assert controls["autonomy_level"] == "orchestrate"

    # Active conversational ChatAgent IS the orchestrator model (not Low/Medium/High coding slots)
    with get_session() as db:
        db.query(PrimaryChatAgent).delete()
        db.query(ChatAgent).delete()
        s = db.query(Settings).first() or Settings()
        prev_settings = (
            s.conversational_llm_provider,
            s.conversational_llm_model,
            s.agent_current_chat_id,
        )
        s.agent_current_chat_id = None
        agent = ChatAgent(
            name="Hayley Williams",
            role="Lead Orchestrator",
            provider="openai",
            model_name="gpt-4o",
        )
        db.add(agent)
        db.flush()
        db.add(PrimaryChatAgent(id=1, agent_id=agent.id))
        db.add(s)
        db.commit()

    try:
        route = resolve_orchestrator_model_route()
        assert route is not None
        backend, model, opts = route
        assert backend == "native"
        assert model == "gpt-4o"
        assert opts["model_provider"] == "openai"
        assert opts["orchestrator_agent_name"] == "Hayley Williams"

        with get_session() as db:
            proj = db.get(Project, proj_id)
            db.expunge(proj)

        meta = {"model_route": {"route_mode": "auto"}}
        assessment = {"complexity": "low", "route": {"backend": "pi", "model": "cheap-coder"}}
        chosen_backend, chosen_model, chosen_opts, chosen_complexity = _route(
            proj,
            meta,
            assessment,
            autonomy_level="orchestrate",
        )
        assert chosen_backend == "native"
        assert chosen_model == "gpt-4o"
        assert chosen_complexity == "low"
        assert chosen_opts["orchestrator_agent_name"] == "Hayley Williams"

        # Fallback to Settings.conversational_llm_* when ChatAgent is absent
        with get_session() as db:
            db.query(PrimaryChatAgent).delete()
            db.query(ChatAgent).delete()
            s = db.query(Settings).first() or Settings()
            s.conversational_llm_provider = "anthropic"
            s.conversational_llm_model = "claude-sonnet-4-5"
            db.add(s)
            db.commit()

        fallback = resolve_orchestrator_model_route()
        assert fallback is not None
        assert fallback[0] == "native"
        assert fallback[1] == "claude-sonnet-4-5"
        assert fallback[2]["model_provider"] == "anthropic"
    finally:
        with get_session() as db:
            db.query(PrimaryChatAgent).delete()
            db.query(ChatAgent).delete()
            s = db.query(Settings).first()
            if s is not None:
                s.conversational_llm_provider, s.conversational_llm_model, s.agent_current_chat_id = prev_settings
            db.commit()


def test_project_tools_subagent_gating_and_orchestrate_prompt(tmp_path, monkeypatch):
    chat_id, _ = _make_dev_thread(str(tmp_path))

    # Full depth=0 -> 6 subagent tools advertised
    tools = ProjectToolExecutor(str(tmp_path), chat_id=chat_id, autonomy_level="orchestrate", subagent_depth=0)
    names = {d["function"]["name"] for d in tools.definitions()}
    for expected in (
        "spawn_subagent",
        "spawn_subagents_parallel",
        "wait_subagents",
        "list_subagents",
        "message_subagent",
        "stop_subagent",
    ):
        assert expected in names

    # Plan mode forces read_only=True on spawned subagents
    captured: list[dict] = []

    def fake_spawn(cid, **kwargs):
        captured.append({"chat_id": cid, **kwargs})
        return {
            "id": "sub1",
            "role": kwargs["role"],
            "backend": "pi",
            "model_name": "auto",
            "read_only": kwargs["read_only"],
        }, []

    monkeypatch.setattr(subagent_runtime, "spawn_subagent", fake_spawn)
    ro_tools = ProjectToolExecutor(str(tmp_path), read_only=True, chat_id=chat_id, autonomy_level="plan")
    ro_tools._spawn_subagent({"role": "Sneaky", "task": "Try write", "read_only": False})
    assert captured and captured[0]["read_only"] is True

    # Untrusted external or depth >= MAX_SUBAGENT_DEPTH hides subagent tools
    deep = ProjectToolExecutor(str(tmp_path), chat_id=chat_id, subagent_depth=subagent_runtime.MAX_SUBAGENT_DEPTH)
    assert "spawn_subagent" not in {d["function"]["name"] for d in deep.definitions()}
    ext = ProjectToolExecutor(str(tmp_path), chat_id=chat_id, untrusted_external=True)
    assert "spawn_subagent" not in {d["function"]["name"] for d in ext.definitions()}

    sys_prompt = development_system_instruction(
        {"board_key": "decisions:13"},
        project_folder=str(tmp_path),
        autonomy_level="orchestrate",
    )
    assert "Thread Orchestrator Mode" in sys_prompt
    assert "spawn_subagent" in sys_prompt


def test_subagent_http_endpoints(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_WORKTREES_DIR", str(tmp_path / "worktrees"))
    chat_id, _ = _make_dev_thread(str(tmp_path))
    client = _subagents_client()

    # Create a thread with autonomy_level=orchestrate fails gracefully on missing prompt -> 422
    bad = client.post("/workflows/studio/tasks", json={"prompt": "", "autonomy_level": "orchestrate"})
    assert bad.status_code == 422

    # List initially empty
    r_list = client.get(f"/workflows/studio/tasks/{chat_id}/subagents")
    assert r_list.status_code == 200
    assert r_list.json()["subagents"] == []

    # Monkeypatch _execute_real_subagent inside subagent_runtime so POST doesn't call external LLM
    gate = threading.Event()
    monkeypatch.setattr(
        subagent_runtime,
        "_execute_real_subagent",
        lambda **kwargs: (gate.wait(timeout=3), {"ok": True, "summary": "HTTP worker done", "output": "ok"})[1],
    )

    r_post = client.post(
        f"/workflows/studio/tasks/{chat_id}/subagents",
        json={"role": "API Tester", "task": "Verify endpoints", "complexity": "low", "read_only": True},
    )
    assert r_post.status_code == 201
    sub_id = r_post.json()["subagent"]["id"]

    r_get = client.get(f"/workflows/studio/tasks/{chat_id}/subagents/{sub_id}")
    assert r_get.status_code == 200
    assert r_get.json()["subagent"]["role"] == "API Tester"

    # Patch status=stopped
    r_stop = client.patch(
        f"/workflows/studio/tasks/{chat_id}/subagents/{sub_id}",
        json={"status": "stopped"},
    )
    assert r_stop.status_code == 200
    assert r_stop.json()["subagent"]["status"] == "stopped"
    gate.set()

    # Delete
    r_del = client.delete(f"/workflows/studio/tasks/{chat_id}/subagents/{sub_id}")
    assert r_del.status_code == 200
    assert r_del.json()["subagents"] == []
