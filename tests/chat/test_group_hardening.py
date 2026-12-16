"""Comprehensive hardening tests for multi-agent group conversations."""
from __future__ import annotations

import contextlib
import json
import threading
import time
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def env(monkeypatch, tmp_path):
    from distr.core import agent_capabilities, agent_groups, chat, chat_agents, chat_turns, db, orchestrator_memory, settings, signals
    from distr.core.db import Base, Settings
    from distr.core.memory import files as memfiles
    from distr.core.services import settings_service
    from distr.gui.web.routes import chat as routes
    import distr.core.db.orchestrator  # noqa: F401

    engine = create_engine(
        f"sqlite:///{tmp_path / 'hardening.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    @contextlib.contextmanager
    def session_provider():
        session = factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def load():
        with session_provider() as session:
            row = session.query(Settings).first()
            return {col.name: getattr(row, col.name) for col in Settings.__table__.columns} if row else {}

    def save(values):
        with session_provider() as session:
            row = session.query(Settings).first()
            for key, value in values.items():
                if hasattr(row, key):
                    setattr(row, key, value)

    for module in (db, chat, chat_agents, chat_turns, routes, agent_groups, agent_capabilities, orchestrator_memory):
        monkeypatch.setattr(module, "get_session", session_provider)
    for module in (settings, settings_service, routes):
        monkeypatch.setattr(module, "load_settings_from_db", load)
    for module in (settings, settings_service):
        monkeypatch.setattr(module, "save_settings_to_db", save)
    monkeypatch.setattr(orchestrator_memory, "ensure_orchestrator_memory_tables", lambda: None)
    monkeypatch.setattr(memfiles, "default_memory_dir", lambda: tmp_path)
    monkeypatch.setattr(signals, "signal_manager", Mock())

    with session_provider() as session:
        session.add(Settings(selected_oracle="oracle", conversational_llm_model="gpt-5-mini"))

    ids = {}
    for name, role in (
        ("Sarah Dev", "Backend engineer"),
        ("Sarah Ops", "Infrastructure"),
        ("Ada", "Reviewer"),
    ):
        chat_id, _ = chat.ChatService.create_new_chat(
            title=name,
            agent_name=name,
            agent_role=role,
            skin_name="oracle",
            llm_provider="openai",
            llm_model="gpt-4o",
            tts_provider="kokoro",
            tts_voice="af_sky",
            activate=False,
        )
        with session_provider() as session:
            ids[name] = chat_agents.agent_for_conversation(session, chat_id).id
        ids[name + ":chat"] = chat_id

    agent_groups.set_primary(ids["Sarah Dev"])
    save({"agent_current_chat_id": ids["Sarah Dev:chat"]})
    app = FastAPI()
    app.include_router(routes.create_routes(ROOT / "distr/gui/web/templates"), prefix="/api")
    yield {"client": TestClient(app), "sessions": session_provider, "ids": ids, "save": save, "tmp": tmp_path}
    engine.dispose()


def test_patch_agent_chat_syncs_model_and_voice_to_chat_agent(env):
    from distr.core import agent_groups as ag
    from distr.core.db import ChatAgent

    ids = env["ids"]
    resp = env["client"].patch(
        f"/api/agent-conversations/{ids['Ada:chat']}",
        json={
            "provider": "anthropic",
            "model_name": "claude-sonnet-4-20250514",
            "voice_provider": "openai",
            "voice_model": "alloy",
        },
    )
    assert resp.status_code == 200, resp.text
    with env["sessions"]() as session:
        ada = session.get(ChatAgent, ids["Ada"])
        assert ada.provider == "anthropic"
        assert ada.model_name == "claude-sonnet-4-20250514"
        assert ada.voice_provider == "openai"
        assert ada.voice_model == "alloy"

    # Also test main_chat fallback + OpenAI Realtime S2S model coercion
    with env["sessions"]() as session:
        ada = session.get(ChatAgent, ids["Ada"])
        ada.provider = ""
        ada.model_name = ""
    env["client"].patch(
        f"/api/agent-conversations/{ids['Ada:chat']}",
        json={"model_name": "gpt-realtime-2"},
    )
    with env["sessions"]() as session:
        ada = session.get(ChatAgent, ids["Ada"])
        prov, model = ag._resolve_agent_model(ada, {"conversational_llm_model": "gpt-5-mini"})
    assert prov == "openai"
    assert model == "gpt-5-mini"


def test_transcript_enforces_strict_role_alternation_and_budget(env):
    from distr.core import agent_groups as ag
    from distr.core.db import ChatAgent

    ids = env["ids"]
    group = ag.create_group([ids["Sarah Dev"], ids["Sarah Ops"], ids["Ada"]], title="Core")
    with env["sessions"]() as session:
        sarah_dev = session.get(ChatAgent, ids["Sarah Dev"])
        sarah_ops = session.get(ChatAgent, ids["Sarah Ops"])
        ada = session.get(ChatAgent, ids["Ada"])
        session.expunge_all()

    # Consecutive non-self agent replies + user messages + error row
    ag._append_row(group["id"], user_text="Question 1")
    ag._append_row(group["id"], agent=sarah_ops, text="Ops reply 1")
    ag._append_row(group["id"], agent=ada, text="Ada reply 1")
    ag._append_row(group["id"], agent=sarah_ops, text="Bad error", error=True)
    ag._append_row(group["id"], agent=sarah_dev, text="Dev reply 1")
    ag._append_row(group["id"], agent=ada, text="A" * (ag.MAX_MESSAGE_CHARS + 500))

    names = {ids["Sarah Dev"]: "Sarah Dev", ids["Sarah Ops"]: "Sarah Ops", ids["Ada"]: "Ada"}
    transcript = ag.transcript_for(sarah_dev, group["id"], names)

    # Error row excluded; adjacent user turns merged; starts with user; ends with user
    assert transcript[0]["role"] == "user"
    assert transcript[-1]["role"] == "user"
    for i in range(1, len(transcript)):
        assert transcript[i]["role"] != transcript[i - 1]["role"]
    joined = "\n".join(m["content"] for m in transcript)
    assert "Bad error" not in joined
    assert "[truncated]" in joined

    # When HISTORY_LIMIT clips so oldest kept row is assistant, leading user turn is prepended
    ag._append_row(group["id"], agent=sarah_dev, text="Dev final")
    with env["sessions"]() as session:
        pass
    transcript_tail = ag.transcript_for(sarah_dev, group["id"], names)
    assert transcript_tail[0]["role"] == "user"
    assert transcript_tail[-1]["role"] == "user"


def test_mentions_handle_broadcast_emails_code_and_duplicate_first_names(env):
    from distr.core import agent_groups as ag
    from distr.core.db import ChatAgent

    ids = env["ids"]
    with env["sessions"]() as session:
        members = [session.get(ChatAgent, ids[n]) for n in ("Sarah Dev", "Sarah Ops", "Ada")]
        session.expunge_all()

    # Broadcast
    assert [a.name for a in ag.mentioned_agents("Hey @all please review", members, exclude=ids["Ada"])] == [
        "Sarah Dev",
        "Sarah Ops",
    ]
    # Email should NOT trigger @Ada
    assert ag.mentioned_agents("Send logs to bob@ada.com please", members) == []
    # Code fences & inline code should NOT trigger @Ada or @all
    assert ag.mentioned_agents("Use `@Ada` or ```\n@all\n``` in docs", members) == []
    # Full name with shared first name must only pick Sarah Ops, not Sarah Dev
    assert [a.name for a in ag.mentioned_agents("@Sarah Ops check nginx", members)] == ["Sarah Ops"]
    # Unambiguous first name still matches when not duplicated
    assert [a.name for a in ag.mentioned_agents("Hey @Ada check this", members)] == ["Ada"]


def test_group_tool_extraction_nested_json_preamble_cap_and_new_tools(env, monkeypatch):
    from distr.core import agent_groups as ag
    from distr.core.db import ChatAgent, Snippet
    from distr.core.memory.files import agent_memory_sections

    ids = env["ids"]
    with env["sessions"]() as session:
        sarah_dev = session.get(ChatAgent, ids["Sarah Dev"])
        ada = session.get(ChatAgent, ids["Ada"])
        session.add(Snippet(title="Deploy", description="Run ./deploy.sh"))
        session.expunge_all()

    # Extraction handles nested JSON, code fences, and preambles
    extracted = ag._extract_group_tool_call('```json\n[[TOOL:delegate_to_development {"meta": {"a": 1}, "prompt": "Fix"}]]\n```')
    assert extracted == ("delegate_to_development", {"meta": {"a": 1}, "prompt": "Fix"})

    # Malformed integer arg returns clean tool error instead of raising ValueError
    err_out = ag._execute_group_tool(sarah_dev, "read_snippet", {"snippet_id": "abc"}, is_orchestrator=True)
    assert "Invalid integer" in err_out

    # save_memory writes to that agent's private memory only
    mem_out = ag._execute_group_tool(ada, "save_memory", {"note": "Ada private note"}, is_orchestrator=False)
    assert "Saved" in mem_out
    assert agent_memory_sections(ada.id) == ["Ada private note"]
    assert agent_memory_sections(sarah_dev.id) == []

    # calendar_list returns JSON blocks for read-capable agent
    cal_out = ag._execute_group_tool(ada, "calendar_list", {}, is_orchestrator=False)
    assert "blocks" in json.loads(cal_out)

    # read_conversation reads group thread with speaker attribution
    group = ag.create_group([ids["Sarah Dev"], ids["Ada"]], title="Spec Chat")
    ag._append_row(group["id"], user_text="the owner asked")
    ag._append_row(group["id"], agent=sarah_dev, text="Dev answered")
    conv_out = json.loads(ag._execute_group_tool(ada, "read_conversation", {"chat_id": group["id"]}, is_orchestrator=False))
    assert conv_out["ok"] is True and conv_out["is_group"] is True
    assert conv_out["exchanges"][0]["speaker"] == "user"
    assert conv_out["exchanges"][1]["speaker"] == "Sarah Dev"

    # _stream_agent resets preamble tokens if tool call follows, and strips [[TOOL:]] on cap
    calls = []

    def fake_stream(provider, model, messages, settings):
        calls.append(messages)
        if len(calls) == 1:
            yield "Let me check.\n[[TOOL:read_snippet {}]]"
        elif len(calls) <= ag.MAX_GROUP_TOOL_ROUNDS:
            yield "[[TOOL:read_snippet {}]]"
        else:
            yield "Final answer after tools [[TOOL:read_snippet {}]]"

    monkeypatch.setattr("distr.core.llm_factory.create_stream", fake_stream)
    events = []
    out = ag._stream_agent(sarah_dev, [{"role": "user", "content": "check"}], events.append)
    assert "[[TOOL:" not in out
    assert "Final answer after tools" in out
    assert any(e["type"] == "reset_stream" for e in events)
    assert any(e["type"] == "tool_progress" and e["tool"] == "read_snippet" for e in events)


def test_cancel_event_stops_turn_and_suppresses_late_tokens(env):
    from distr.core import agent_groups as ag

    ids = env["ids"]
    group = ag.create_group([ids["Sarah Dev"], ids["Ada"]], title="Cancelable")
    cancel_ev = threading.Event()
    started = threading.Event()
    events = []

    def gen(agent, convo, emit):
        started.set()
        emit({"type": "token", "agent_id": agent.id, "text": "partial"})
        cancel_ev.wait(timeout=2.0)
        # Should be suppressed once cancelled
        emit({"type": "token", "agent_id": agent.id, "text": "late-leak"})
        return "should not persist"

    def trigger_cancel():
        started.wait(timeout=2.0)
        time.sleep(0.05)
        cancel_ev.set()

    t = threading.Thread(target=trigger_cancel, daemon=True)
    t.start()
    replies = ag.run_turn(group["id"], "@Ada go", emit=events.append, cancel_event=cancel_ev, generate=gen)
    assert replies == []
    assert any(e["type"] == "cancelled" for e in events)
    assert not any(e.get("text") == "late-leak" for e in events)
    assert [m["role"] for m in ag.group_messages(group["id"])["messages"]] == ["user"]


def test_archived_group_rejection_and_group_update_endpoint(env):
    from distr.core import agent_groups as ag

    ids = env["ids"]
    client = env["client"]
    group = ag.create_group([ids["Sarah Dev"], ids["Ada"]], title="Initial")

    patch_resp = client.patch(
        f"/api/groups/{group['id']}",
        json={"title": "Renamed Squad", "agent_ids": [ids["Sarah Dev"], ids["Sarah Ops"], ids["Ada"]]},
    )
    assert patch_resp.status_code == 200, patch_resp.text
    assert patch_resp.json()["group"]["title"] == "Renamed Squad"
    assert len(patch_resp.json()["group"]["members"]) == 3

    assert client.delete(f"/api/groups/{group['id']}").status_code == 200
    assert client.get(f"/api/groups/{group['id']}").status_code == 404
    assert client.post(f"/api/groups/{group['id']}/messages", json={"message": "hi"}).status_code == 404
    with pytest.raises(ag.GroupError):
        ag.run_turn(group["id"], "hi")
    with pytest.raises(ag.GroupError):
        ag.message_agent(ids["Sarah Dev"], "Ada", "hi", group_id=group["id"])


def test_message_agent_group_chain_and_broadcast_usefulness(env, monkeypatch):
    from distr.core import agent_groups as ag
    from distr.core.agent.tools.system.agent_workspace_tools import MessageAgentTool

    ids = env["ids"]
    group = ag.create_group([ids["Sarah Dev"], ids["Sarah Ops"], ids["Ada"]], title="War Room")

    def chained_gen(agent, convo, emit):
        if agent.name == "Ada":
            return "@Sarah Ops please verify port 8000."
        return "Port 8000 is healthy."

    res = ag.message_agent(
        ids["Sarah Dev"],
        "Ada",
        "Check deployment",
        group_id=group["id"],
        generate=chained_gen,
    )
    assert res["replies"] == 2
    assert len(res["all_replies"]) == 2
    assert res["all_replies"][1]["agent_name"] == "Sarah Ops"

    # Broadcast inside group via MessageAgentTool with empty agent / "all"
    monkeypatch.setattr(ag, "current_agent_id", lambda strict=False: ids["Sarah Dev"])
    monkeypatch.setattr(
        ag,
        "_stream_agent",
        lambda agent, convo, emit: f"{agent.name} checked in.",
    )
    tool_out = MessageAgentTool()._run(agent="all", message="Status check", group_id=group["id"])
    assert "Sarah Ops replied: Sarah Ops checked in." in tool_out
    assert "Ada replied: Ada checked in." in tool_out


def test_concurrent_direct_thread_creation_is_deduplicated(env):
    from distr.core import agent_groups as ag

    ids = env["ids"]
    results = []
    barrier = threading.Barrier(4, timeout=5)

    def worker():
        barrier.wait()
        results.append(ag.agents_thread(ids["Sarah Dev"], ids["Ada"]))

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    assert len(results) == 4
    assert len(set(results)) == 1
