"""Tests for Development thread task chunking, update_steps tool, and CLI harness step extraction."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from distr.core.agent.loop_guard import is_harness_read
from distr.core.turn_runtime.context import DEVELOPMENT_RESPONSE_GUIDANCE
from distr.core.turn_runtime.project_tools import ProjectToolExecutor
from distr.core.turn_runtime.thread_steps import (
    clear_stale_thread_steps,
    extract_steps_from_tool_call,
    finalize_thread_steps,
    load_thread_steps,
    normalize_thread_steps,
    save_thread_steps,
)


def test_normalize_thread_steps_aliases_and_fields():
    steps = normalize_thread_steps(
        [
            {"title": "Audit docs routes and mock site", "status": "completed"},
            {"step": "Verify tests, builds, and visual UI", "status": "active"},
            {"content": "Commit, push, restart, and redeploy", "status": "todo"},
            {"text": "Broken step", "status": "error"},
            {"label": "Optional step", "status": "canceled"},
            {"title": "   ", "status": "pending"},
            "Plain string step",
        ]
    )
    assert [s["status"] for s in steps] == ["done", "in_progress", "pending", "failed", "skipped", "pending"]
    assert [s["title"] for s in steps] == [
        "Audit docs routes and mock site",
        "Verify tests, builds, and visual UI",
        "Commit, push, restart, and redeploy",
        "Broken step",
        "Optional step",
        "Plain string step",
    ]


def test_extract_steps_from_native_claude_and_codex_tools():
    assert extract_steps_from_tool_call("read_file", {"path": "README.md"}) is None

    native = extract_steps_from_tool_call(
        "update_steps",
        {"steps": [{"title": "Inspect schema", "status": "done"}, {"title": "Patch route", "status": "in_progress"}]},
    )
    assert native is not None
    assert [(s["title"], s["status"]) for s in native] == [
        ("Inspect schema", "done"),
        ("Patch route", "in_progress"),
    ]

    claude = extract_steps_from_tool_call(
        "TodoWrite",
        {"todos": [{"content": "Read tests", "status": "completed"}, {"content": "Fix bug", "status": "in_progress"}]},
    )
    assert claude is not None
    assert [(s["title"], s["status"]) for s in claude] == [
        ("Read tests", "done"),
        ("Fix bug", "in_progress"),
    ]

    codex_plan = extract_steps_from_tool_call(
        "update_plan",
        {"plan": [{"step": "Audit module", "status": "completed"}, {"step": "Run pytest", "status": "pending"}]},
    )
    assert codex_plan is not None
    assert [(s["title"], s["status"]) for s in codex_plan] == [
        ("Audit module", "done"),
        ("Run pytest", "pending"),
    ]

    codex_item = extract_steps_from_tool_call(
        "",
        item={"type": "todo_list", "items": [{"text": "Refactor handler", "completed": True}, {"text": "Ship", "completed": False}]},
    )
    assert codex_item is not None
    assert [(s["title"], s["status"]) for s in codex_item] == [
        ("Refactor handler", "done"),
        ("Ship", "pending"),
    ]


def test_save_load_and_finalize_thread_steps_db_and_broadcast(tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from distr.core.db import Base, Chat

    engine = create_engine(f"sqlite:///{tmp_path / 'steps.db'}")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    with Session() as db:
        chat = Chat(title="Dev thread", params=json.dumps({"development": {"project_id": 1}}))
        db.add(chat)
        db.commit()
        chat_id = chat.id

    published = []
    with (
        patch("distr.core.db.get_session", side_effect=lambda: Session()),
        patch("distr.gui.web.routes.chat.publish_chat_event_threadsafe", side_effect=published.append),
    ):
        saved = save_thread_steps(
            chat_id,
            [
                {"title": "Inspect layout", "status": "done"},
                {"title": "Build Overview card", "status": "in_progress"},
                {"title": "Verify UI", "status": "pending"},
            ],
            broadcast=True,
        )
        assert len(saved) == 3
        assert len(published) == 1
        assert published[0]["event"] == "thread_steps"
        assert published[0]["chat_id"] == chat_id
        assert [s["status"] for s in published[0]["steps"]] == ["done", "in_progress", "pending"]

        loaded = load_thread_steps(chat_id)
        assert loaded == saved

        failed_final = finalize_thread_steps(chat_id, status="failed")
        assert [s["status"] for s in failed_final] == ["done", "failed", "pending"]

        save_thread_steps(
            chat_id,
            [
                {"title": "Inspect layout", "status": "done"},
                {"title": "Build Overview card", "status": "done"},
                {"title": "Verify UI", "status": "in_progress"},
            ],
            broadcast=False,
        )
        done_final = finalize_thread_steps(chat_id, status="completed")
        assert [s["status"] for s in done_final] == ["done", "done", "done"]

        # Starting a new turn clears completed checklists so they never stick to later messages.
        assert clear_stale_thread_steps(chat_id, broadcast=True) is True
        assert load_thread_steps(chat_id) == []

        # Active in_progress checklists (e.g. background workstreams) are preserved.
        save_thread_steps(
            chat_id,
            [{"title": "Background workstream", "status": "in_progress"}],
            broadcast=False,
        )
        assert clear_stale_thread_steps(chat_id, broadcast=False) is False
        assert len(load_thread_steps(chat_id)) == 1


def test_project_tool_executor_exposes_and_runs_update_steps(tmp_path: Path):
    executor = ProjectToolExecutor(str(tmp_path), read_only=False)
    names = {d["function"]["name"] for d in executor.definitions()}
    assert "update_steps" in names

    plan_executor = ProjectToolExecutor(str(tmp_path), read_only=True)
    plan_names = {d["function"]["name"] for d in plan_executor.definitions()}
    assert "update_steps" in plan_names

    obs = asyncio.run(
        executor.execute(
            "update_steps",
            {
                "steps": [
                    {"title": "Audit codebase", "status": "done"},
                    {"title": "Edit module", "status": "in_progress"},
                    {"title": "Run tests", "status": "pending"},
                ]
            },
        )
    )
    assert obs.status == "success"
    assert obs.output["done"] == 1
    assert obs.output["total"] == 3
    assert "Edit module" in obs.summary


def test_loop_guard_ignores_step_tools_and_guidance_requires_chunking():
    for name in ("update_steps", "update_plan", "TodoWrite", "todo_write", "write_todos"):
        assert is_harness_read(name) is None


def test_save_thread_steps_on_oracle_chat_does_not_reclassify_as_development(tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from distr.core.db import Base, Chat
    from distr.core.turn_runtime.thread_steps import load_thread_steps_state
    from distr.core.workflow.development_threads import is_development_thread

    engine = create_engine(f"sqlite:///{tmp_path / 'oracle_steps.db'}")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    with Session() as db:
        chat = Chat(title="Oracle chat", params="{}")
        db.add(chat)
        db.commit()
        chat_id = chat.id

    with patch("distr.core.db.get_session", side_effect=lambda: Session()):
        saved = save_thread_steps(
            chat_id,
            [{"title": "Shape ticket", "status": "in_progress"}],
            focus="Shaping",
            broadcast=False,
        )
        assert len(saved) == 1
        with Session() as db:
            chat_row = db.get(Chat, chat_id)
            assert is_development_thread(db, chat_id) is False
            stored_params = json.loads(chat_row.params or "{}")
            assert "development" not in stored_params
            assert "thread_steps" in stored_params
        state = load_thread_steps_state(chat_id)
        assert state["steps"] == saved
        assert state["focus"] == "Shaping"
        assert state["started_at"] is not None


def test_is_development_thread_ignores_step_only_legacy_development_metadata(tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from distr.core.db import Base, Chat
    from distr.core.workflow.development_threads import is_development_thread

    engine = create_engine(f"sqlite:///{tmp_path / 'legacy_steps.db'}")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    with Session() as db:
        poisoned_chat = Chat(
            title="Poisoned Oracle chat",
            params=json.dumps(
                {
                    "development": {
                        "steps": [{"id": "step-1", "title": "Shape ticket", "status": "in_progress"}],
                        "steps_focus": "Shaping",
                    }
                }
            ),
        )
        real_dev_chat = Chat(
            title="Real Dev thread",
            params=json.dumps({"development": {"project_id": 1}}),
        )
        db.add_all([poisoned_chat, real_dev_chat])
        db.commit()

        assert is_development_thread(db, poisoned_chat) is False
        assert is_development_thread(db, real_dev_chat) is True
    assert "update_steps" in DEVELOPMENT_RESPONSE_GUIDANCE
    assert "in_progress" in DEVELOPMENT_RESPONSE_GUIDANCE
    assert "3 to 8 short imperative steps" in DEVELOPMENT_RESPONSE_GUIDANCE
