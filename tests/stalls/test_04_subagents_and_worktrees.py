"""Stall patterns: sub-agent work discarded on cleanup, high-tier sub-agent refusal leaving parent waiting,
and wait_subagents timeout returning a still-running sub-agent as done.
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

from distr.core.workflow import subagent_runtime
from tests.stalls.conftest import seed_workflow_graph


def test_subagent_work_merged_back_not_discarded_on_cleanup(isolated_db, temp_git_repo):
    """Sub-agent file edits in an isolated worktree must be merged back, NOT deleted on cleanup."""
    sf = isolated_db["session_factory"]
    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=1, ticket_count=1)
        chat_id = seeded["chat"].id

    def _mock_executor(**kwargs):
        working_dir = kwargs.get("working_dir") or str(temp_git_repo)
        target = Path(working_dir) / "subagent_feature.txt"
        target.write_text("implemented by subagent\n", encoding="utf-8")
        return {"ok": True, "summary": "Created subagent_feature.txt", "output": "done"}

    sub, _ = subagent_runtime.spawn_subagent(
        chat_id,
        role="implementer",
        task="Create subagent_feature.txt",
        complexity="low",
        read_only=False,
        workspace_mode="worktree",
        _executor=_mock_executor,
    )
    results = subagent_runtime.wait_subagents(chat_id, [sub["id"]], timeout_seconds=10.0)
    assert results, "Subagent result missing"

    merged_file = temp_git_repo / "subagent_feature.txt"
    assert merged_file.exists(), (
        "STALL/DATA-LOSS REPRODUCED: sub-agent created subagent_feature.txt in its worktree, "
        "but _cleanup_worktree deleted the worktree without merging edits back into parent!"
    )


def test_high_tier_subagent_refusal_does_not_leave_parent_waiting(isolated_db, temp_git_repo, monkeypatch):
    """High-tier sub-agent must route cleanly via API key (non-Antigravity) OR fail immediately without hanging."""
    sf = isolated_db["session_factory"]
    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=1, ticket_count=1)
        project = seeded["project"]
        board = seeded["board"]

    monkeypatch.setattr(
        "distr.core.kanban.ticket_policy.resolve_ticket_cli_route",
        lambda proj, comp, board=None: {
            "backend": "antigravity",
            "model_provider": "google",
            "model": "gemini-3-pro",
        },
        raising=False,
    )

    route = subagent_runtime._resolve_subagent_route(
        project,
        board,
        "High-complexity architecture refactor",
        complexity="high",
    )
    assert str(route.get("backend") or "").lower() != "antigravity", (
        f"STALL/REFUSAL REPRODUCED: high-tier sub-agent still resolves to disallowed backend='antigravity' "
        f"(route={route}), which causes refusal instead of routing via API key (OpenRouter/Pi)!"
    )


def test_wait_subagents_timeout_flags_still_running_not_done(isolated_db, temp_git_repo):
    """wait_subagents timing out on a still-running subagent must explicitly signal timeout, not silently return."""
    sf = isolated_db["session_factory"]
    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=1, ticket_count=1)
        chat_id = seeded["chat"].id

    release = threading.Event()

    def _slow_executor(**kwargs):
        release.wait(timeout=3.0)
        return {"ok": True, "summary": "finally done", "output": "done"}

    try:
        sub, _ = subagent_runtime.spawn_subagent(
            chat_id,
            role="researcher",
            task="Slow task",
            complexity="low",
            read_only=True,
            workspace_mode="shared",
            _executor=_slow_executor,
        )
        t0 = time.monotonic()
        try:
            items = subagent_runtime.wait_subagents(chat_id, [sub["id"]], timeout_seconds=0.15)
        except TimeoutError:
            return
        elapsed = time.monotonic() - t0
        assert elapsed < 2.0, f"wait_subagents did not bound wait time ({elapsed:.2f}s)"
        assert items, "Expected subagent entry"
        item = items[0]
        assert item.get("status") == "running", f"Expected still-running subagent on timeout, got {item}"
        assert item.get("timed_out") is True, (
            f"STALL/SILENT-TIMEOUT REPRODUCED: wait_subagents timed out while subagent was still "
            f"status='running', but returned without timed_out=True or TimeoutError: {item}"
        )
    finally:
        release.set()

