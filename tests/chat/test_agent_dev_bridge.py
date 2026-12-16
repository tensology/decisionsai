"""Unit tests for the Main Orchestrator (/agents/) -> Development bridge and tool-capable group turns."""

from __future__ import annotations

import json
import time

import pytest

from distr.core import agent_groups
from distr.core.agent.tools.system.agent_workspace_tools import (
    DelegateToDevelopmentTool,
    delegate_to_development_work,
)
from distr.core.db import Chat, ChatAgent, get_session
from distr.core.db.projects import Project


@pytest.fixture()
def isolated_rows():
    created_chats: list[int] = []
    created_projects: list[int] = []
    created_agents: list[int] = []
    yield created_chats, created_projects, created_agents
    with get_session() as db:
        for cid in reversed(created_chats):
            row = db.get(Chat, cid)
            if row is not None:
                db.delete(row)
        for pid in reversed(created_projects):
            row = db.get(Project, pid)
            if row is not None:
                db.delete(row)
        for aid in reversed(created_agents):
            row = db.get(ChatAgent, aid)
            if row is not None:
                db.delete(row)
        db.commit()


def test_delegate_to_development_tool_creates_orchestrate_thread(monkeypatch, isolated_rows):
    created_chats, created_projects, _ = isolated_rows
    uniq = str(time.monotonic_ns())
    with get_session() as db:
        proj = Project(name=f"BridgeProj-{uniq}", description="Bridge test project")
        db.add(proj)
        db.commit()
        proj_id = int(proj.id)
        created_projects.append(proj_id)

    dispatched: list[tuple[int, str]] = []

    def fake_send(tid: int, prompt: str):
        dispatched.append((tid, prompt))
        created_chats.append(tid)
        return {"started": True, "thread_id": tid}

    monkeypatch.setattr(
        "distr.core.workflow.oracle_thread_handoff.send_instruction_to_thread",
        fake_send,
    )

    tool = DelegateToDevelopmentTool()
    out = tool._run(prompt="Implement parallel API checks", project=f"BridgeProj-{uniq}")
    assert "Delegated to Development thread" in out
    assert "mode=orchestrate" in out
    assert "/development?chat_id=" in out
    assert len(dispatched) == 1
    tid, sent_prompt = dispatched[0]
    assert sent_prompt == "Implement parallel API checks"
    with get_session() as db:
        chat = db.get(Chat, tid)
        assert chat is not None
        assert chat.project_id == proj_id
        assert chat.autonomy_level == "orchestrate"

    err = delegate_to_development_work("Build something", project="NonexistentProjectXYZ999")
    assert err["ok"] is False
    assert "No active project matched" in err["error"]


def test_execute_group_tool_enforces_orchestrator_for_delegation(monkeypatch, isolated_rows):
    _, _, created_agents = isolated_rows
    with get_session() as db:
        agent = ChatAgent(
            name=f"PeerAgent-{time.monotonic_ns()}",
            role="Analyst",
            provider="openai",
            model_name="gpt-4o",
        )
        db.add(agent)
        db.commit()
        created_agents.append(int(agent.id))
        db.expunge(agent)

    # Mock development_overview and delegate_to_development_work
    monkeypatch.setattr(
        "distr.core.agent.tools.system.agent_workspace_tools.development_overview",
        lambda **kw: json.dumps({"projects": [{"id": 1, "name": "DecisionsAI"}], "threads": []}),
    )
    monkeypatch.setattr(
        "distr.core.agent.tools.system.agent_workspace_tools.delegate_to_development_work",
        lambda prompt, **kw: {
            "ok": True,
            "thread_id": 4242,
            "project_name": "DecisionsAI",
            "autonomy_level": kw.get("autonomy_level") or "orchestrate",
            "url": "/development?chat_id=4242",
        },
    )

    overview = agent_groups._execute_group_tool(agent, "development_overview", {"limit": 5}, is_orchestrator=False)
    assert "DecisionsAI" in overview

    denied = agent_groups._execute_group_tool(
        agent,
        "delegate_to_development",
        {"project": "DecisionsAI", "prompt": "Fix bug"},
        is_orchestrator=False,
    )
    assert "Permission denied" in denied

    allowed = agent_groups._execute_group_tool(
        agent,
        "delegate_to_development",
        {"project": "DecisionsAI", "prompt": "Fix bug", "autonomy_level": "orchestrate"},
        is_orchestrator=True,
    )
    assert "4242" in allowed
    assert "/development?chat_id=4242" in allowed


def test_stream_agent_runs_bounded_tool_round_without_leaking_tool_syntax(monkeypatch, isolated_rows):
    _, _, created_agents = isolated_rows
    with get_session() as db:
        agent = ChatAgent(
            name=f"StreamAgent-{time.monotonic_ns()}",
            role="Researcher",
            provider="openai",
            model_name="gpt-4o",
        )
        db.add(agent)
        db.commit()
        created_agents.append(int(agent.id))
        db.expunge(agent)

    monkeypatch.setattr("distr.core.settings.load_settings_from_db", lambda: {})
    monkeypatch.setattr(
        agent_groups,
        "_execute_group_tool",
        lambda a, name, args, is_orchestrator=False: '{"projects":[{"name":"DecisionsAI"}],"threads":[]}',
    )

    calls: list[list[dict]] = []

    def fake_create_stream(provider, model, messages, settings):
        calls.append([dict(m) for m in messages])
        if len(calls) == 1:
            yield "[[TOOL:development_overview "
            yield '{"limit": 5}]]'
        else:
            yield "Here is the summary: "
            yield "1 project found."

    monkeypatch.setattr("distr.core.llm_factory.create_stream", fake_create_stream)

    emitted: list[dict] = []
    reply = agent_groups._stream_agent(
        agent,
        [{"role": "system", "content": "sys"}, {"role": "user", "content": "check dev"}],
        emitted.append,
    )

    assert reply == "Here is the summary: 1 project found."
    assert len(calls) == 2
    assert any("[ToolResult development_overview]" in m["content"] for m in calls[1])

    tool_events = [e for e in emitted if e.get("type") == "tool_progress"]
    assert len(tool_events) == 1
    assert tool_events[0]["tool"] == "development_overview"

    token_text = "".join(e["text"] for e in emitted if e.get("type") == "token")
    assert token_text == "Here is the summary: 1 project found."
    assert "[[TOOL:" not in token_text
