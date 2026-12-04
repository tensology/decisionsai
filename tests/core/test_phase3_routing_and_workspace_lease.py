"""Regression tests for Phase 3:
- Unified complexity-aware execution_router (preview == submit, high-complexity proposal escalation)
- Generalized single-writer working-directory lease beyond Plan my Charter
  (blocks competing writers on same folder, allows separate git worktrees & read-only runs)
- Isolated LiveProjectCliSession per chat_id alongside backward-compatible project/board keys
"""
from __future__ import annotations

import pytest

from distr.core.db import get_session
from distr.core.db.projects import Project
from distr.core.kanban.project_execution import complete_execution_session, create_execution_session
from distr.core.project_cli_backends.live_sessions import get_live_session
from distr.core.workflow.execution_router import decide_execution


def test_workspace_lease_blocks_competing_writers_but_allows_worktrees_and_read_only(tmp_path):
    main_repo = tmp_path / "repo-main"
    wt_repo = tmp_path / "repo-worktree-2"
    main_repo.mkdir()
    wt_repo.mkdir()

    with get_session() as db:
        proj = Project(name="Regular Client App", folder_location=str(main_repo))
        db.add(proj)
        db.commit()
        project_id = int(proj.id)

    # First mutating execution in main working directory succeeds
    s1 = create_execution_session(
        project_id=project_id,
        origin="development",
        input_packet={"chat_id": 101},
    )

    # Second competing mutating thread targeting the SAME working directory is blocked!
    with pytest.raises(ValueError, match="already running in"):
        create_execution_session(
            project_id=project_id,
            origin="development",
            input_packet={"chat_id": 202},
        )

    # Read-only / audit execution on the same directory is allowed concurrently
    s_ro = create_execution_session(
        project_id=project_id,
        origin="development",
        input_packet={"chat_id": 303, "read_only": True},
    )
    assert s_ro > 0

    # Mutating execution in a SEPARATE git worktree is allowed concurrently!
    s_wt = create_execution_session(
        project_id=project_id,
        origin="development",
        input_packet={"chat_id": 404, "worktree_path": str(wt_repo)},
    )
    assert s_wt > 0

    # Once first writer completes, a new mutating thread on main working directory succeeds
    complete_execution_session(s1, success=True, status="completed")
    s2 = create_execution_session(
        project_id=project_id,
        origin="development",
        input_packet={"chat_id": 202},
    )
    assert s2 > 0
    complete_execution_session(s_ro, success=True, status="completed")
    complete_execution_session(s_wt, success=True, status="completed")
    complete_execution_session(s2, success=True, status="completed")


def test_live_cli_sessions_isolate_distinct_chat_ids():
    s_legacy = get_live_session(901, "codex", board_id=10)
    s_chat_a = get_live_session(901, "codex", board_id=10, chat_id=501)
    s_chat_b = get_live_session(901, "codex", board_id=10, chat_id=502)
    assert s_legacy is not s_chat_a
    assert s_chat_a is not s_chat_b
    assert get_live_session(901, "codex", board_id=10, chat_id=501) is s_chat_a


def test_execution_router_high_complexity_proposal_escalates_route(monkeypatch, tmp_path):
    from distr.core.incoming import proposals as proposals_mod
    from distr.core.workflow import development_harness
    from distr.core.workspace_memory import paths

    monkeypatch.setattr(paths, "WORKSPACES_ROOT", tmp_path / "workspaces")
    with get_session() as db:
        proj = Project(name="Complex Client", folder_location=str(tmp_path))
        db.add(proj)
        db.commit()
        project_id = int(proj.id)

    proposal = {
        "id": "local:high-complexity-proof",
        "origin": "local",
        "source": "gmail",
        "project_id": project_id,
        "title": "Migrate database schema and deploy production websocket architecture",
        "description": "Full database schema migration, auth security refactor, regression tests, and production deployment.",
        "tasks": ["Migrate schema", "Update websocket auth", "Run full regression suite", "Deploy"],
        "message_ids": ["msg-complex-1"],
    }
    plan = decide_execution(source="incoming_proposal", proposal=proposal, project_id=project_id)
    assert plan["complexity"] == "high"

    monkeypatch.setattr("distr.core.incoming.project_links.proposal_in_scope", lambda p: True)
    monkeypatch.setattr("distr.core.incoming.media.proposal_attachments", lambda *a, **k: [])
    monkeypatch.setattr("distr.core.incoming.media.register_thread_attachments", lambda *a: None)
    monkeypatch.setattr(development_harness, "development_execution_active", lambda cid: False)
    monkeypatch.setattr(
        "distr.core.settings.load_settings_from_db",
        lambda: {
            "automation_cli_backend": "pi",
            "automation_cli_model_provider": "ollama",
            "automation_cli_model": "fast-default-model",
            "project_cli_high_backend": "codex",
            "project_cli_high_model_provider": "openai",
            "project_cli_high_model": "gpt-5.4-high",
        },
    )
    dispatched = []
    monkeypatch.setattr(
        development_harness,
        "dispatch_development_prompt",
        lambda cid, prompt, **kw: dispatched.append((cid, kw)) or {"status": "running"},
    )
    proposals_mod.create_proposal_thread(proposal, start_work=True)
    assert len(dispatched) == 1
    ra = dispatched[0][1]["routing_assessment"]
    assert ra["complexity"] == "high"
    assert ra["route"]["backend"] == "codex"
    assert ra["route"]["model"] == "gpt-5.4-high"
