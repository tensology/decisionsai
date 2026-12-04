"""Phase 5 regression tests: HITL sync, terminal restart, Gmail/proposal tools, and agent groups."""
import json
import threading
import time
from unittest.mock import MagicMock, patch


def test_workflow_wait_ask_surfaces_feedback_and_step_review():
    from distr.core.initiative.approval_notice import workflow_wait_ask

    fb = workflow_wait_ask(
        waiting_kind="feedback",
        ticket_id=42,
        ticket_title="Checkout fix",
        step_name="QA verification",
        project_name="Demo",
    )
    sr = workflow_wait_ask(
        waiting_kind="step_review",
        ticket_id=42,
        ticket_title="Checkout fix",
        step_name="Implementation",
        project_name="Demo",
    )
    assert fb is not None and "QA verification" in fb[0]
    assert sr is not None and "Implementation" in sr[0]


def test_remote_chat_events_forwards_approvals_and_source_replies_topics():
    from distr.core.integrations.telegram.remote_chat_events import APP_TOPICS

    assert "time_entries" in APP_TOPICS
    assert "approvals" in APP_TOPICS
    assert "source_replies" in APP_TOPICS


def test_settle_source_reply_flows_retires_live_telegram_cards(monkeypatch):
    from distr.core.initiative import outcome_flow

    saved_calls = []
    edited_calls = []
    fake_flows = {
        "k1": {
            "key": "k1",
            "kind": "reply",
            "draft_id": "draft-123",
            "status": "awaiting_decision",
            "client": "Alex",
            "source": "WhatsApp",
            "telegram_message_ids": [901],
            "telegram_chat_id": 77,
        },
        "k2": {
            "key": "k2",
            "kind": "reply",
            "draft_id": "other-draft",
            "status": "awaiting_decision",
            "client": "Sam",
            "source": "Gmail",
        },
    }
    monkeypatch.setattr(outcome_flow, "settle_draft_card", lambda *a, **kw: None)
    monkeypatch.setattr(outcome_flow, "_load_state", lambda: {"flows": fake_flows})
    monkeypatch.setattr(
        outcome_flow,
        "save_flow",
        lambda key, **fields: (saved_calls.append((key, fields)), {**fake_flows[key], **fields})[1],
    )
    monkeypatch.setattr(
        outcome_flow,
        "_edit_flow_cards",
        lambda key, flow=None, text="": edited_calls.append((key, text)),
    )

    count = outcome_flow.settle_source_reply_flows("draft-123", approved=True)
    assert count == 1
    assert saved_calls == [("k1", {"status": "sent"})]
    assert edited_calls and edited_calls[0][0] == "k1"
    assert "Sent to Alex on WhatsApp." in edited_calls[0][1]


def test_restart_project_startup_terminals_and_tool_discoverability(monkeypatch):
    from distr.core.project_startup_terminals import (
        ProjectTerminalActionResult,
        restart_project_startup_terminals,
    )
    from distr.core.agent.tools.integrations.terminal_overview import TerminalOverviewTool

    calls = []

    def fake_stop(pid, announce=True):
        calls.append(("stop", pid))
        return ProjectTerminalActionResult(
            success=True, project_id=pid, project_name="Demo", action="stopped", stopped=2
        )

    def fake_start(pid, **kwargs):
        calls.append(("start", pid))
        return ProjectTerminalActionResult(
            success=True, project_id=pid, project_name="Demo", action="started", started=2
        )

    monkeypatch.setattr("distr.core.project_startup_terminals.stop_project_startup_terminals", fake_stop)
    monkeypatch.setattr("distr.core.project_startup_terminals.start_project_startup_terminals", fake_start)

    res = restart_project_startup_terminals(9, announce=False)
    assert calls == [("stop", 9), ("start", 9)]
    assert res.success is True
    assert res.action == "restarted"
    assert res.stopped == 2
    assert res.started == 2

    tool = TerminalOverviewTool()
    assert "restart" in tool.description.lower()
    assert "start" in tool.description.lower()
    assert "restart terminal" in [t.lower() for t in tool.get_triggers()]


def test_google_workspace_get_email_thread_and_gmail_to_ticket(monkeypatch):
    from distr.core.agent.tools.integrations.google_workspace_tool import GoogleWorkspaceTool

    tool = GoogleWorkspaceTool()
    fake_connector = MagicMock()
    fake_connector.is_connected.return_value = True
    fake_connector.is_authenticated.return_value = True
    fake_connector.get_email_thread.return_value = [
        {
            "id": "m1",
            "thread_id": "t-99",
            "from": "client@example.com",
            "to": "paul@example.com",
            "subject": "Fix checkout",
            "date": "2026-12-01",
            "body": "Checkout throws 500.",
            "attachments": [],
        },
        {
            "id": "m2",
            "thread_id": "t-99",
            "from": "client@example.com",
            "to": "paul@example.com",
            "subject": "Re: Fix checkout",
            "date": "2026-12-02",
            "body": "Happens on Safari too.",
            "attachments": [{"filename": "err.png", "attachment_id": "a1"}],
        },
    ]
    tool._ensure_initialized()
    object.__setattr__(tool, "connector", fake_connector)

    thread_out = tool._run(action="get_email_thread", params={"thread_id": "t-99"})
    assert "Thread ID: t-99" in thread_out
    assert "Checkout throws 500." in thread_out
    assert "Happens on Safari too." in thread_out

    captured = {}

    def fake_ingest(**kwargs):
        captured.update(kwargs)
        return {"decision": "ticket_created", "ticket_id": 501}

    monkeypatch.setattr("distr.core.incoming.service.ingest_gmail_as_work", fake_ingest)
    raw = tool._run(
        action="gmail_to_ticket",
        params={"thread_id": "t-99", "board_hint": "Store", "project_hint": "Shop"},
    )
    data = json.loads(raw)
    assert data["action"] == "gmail_to_ticket"
    assert data["message_count"] == 2
    assert data["result"]["ticket_id"] == 501
    assert captured["thread_id"] == "t-99"
    assert captured["board_hint"] == "Store"
    assert captured["project_hint"] == "Shop"
    assert "Checkout throws 500." in captured["body"]
    assert "Happens on Safari too." in captured["body"]


def test_development_control_proposal_actions(monkeypatch):
    from distr.core.agent.tools.integrations.development_control import DevelopmentControlTool

    sample = {"id": "prop-7", "title": "Add export CSV", "source": "whatsapp"}
    monkeypatch.setattr(
        "distr.core.incoming.proposals.list_incoming_proposals",
        lambda **kw: {"proposals": [sample], "count": 1},
    )
    monkeypatch.setattr(
        "distr.core.incoming.proposals.create_proposal_thread",
        lambda prop, start_work=False: {"chat_id": 88, "ticket_id": 12, "start_work": start_work},
    )
    monkeypatch.setattr(
        "distr.core.incoming.proposals.dismiss_proposal",
        lambda prop: True,
    )

    tool = DevelopmentControlTool()
    listed = json.loads(tool._run(action="list_proposals"))
    assert listed["count"] == 1
    assert listed["proposals"][0]["id"] == "prop-7"

    accepted = json.loads(tool._run(action="accept_proposal", proposal_id="prop-7", start_work=True))
    assert accepted["action"] == "accepted"
    assert accepted["chat_id"] == 88
    assert accepted["start_work"] is True

    dismissed = json.loads(tool._run(action="dismiss_proposal", proposal_id="prop-7"))
    assert dismissed["action"] == "dismissed"
    assert dismissed["dismissed"] is True


def test_agent_groups_timeout_nonblocking_membership_and_concurrent_dispatch(monkeypatch):
    from distr.core import agent_groups
    from distr.core.db import Chat, ChatAgent, get_session

    # Create 3 distinct agents
    with get_session() as s:
        objs = [
            ChatAgent(name="LeaderTest", role="Coordinates work", skin_name="oracle"),
            ChatAgent(name="WorkerAlpha", role="Handles backend", skin_name="oracle"),
            ChatAgent(name="WorkerBeta", role="Handles frontend", skin_name="oracle"),
        ]
        s.add_all(objs)
        s.commit()
        a1, a2, a3 = [o.id for o in objs]

    # Group with only a1 and a2
    grp = agent_groups.create_group([a1, a2], title="Alpha Squad", kind="group")
    gid = grp["id"]

    # 1. message_agent with group_id rejects non-member a3
    try:
        agent_groups.message_agent(a1, "WorkerBeta", "hello", group_id=gid)
        assert False, "Expected GroupError for non-member"
    except agent_groups.GroupError as exc:
        assert "must belong to group" in str(exc)

    # 2. run_turn timeout does NOT block waiting for a hung worker and writes a persisted error row + done event
    release_hung = threading.Event()
    events = []
    monkeypatch.setattr(agent_groups, "AGENT_REPLY_TIMEOUT_SECS", 0.15)

    def hung_generate(agent, convo, emit):
        release_hung.wait(timeout=5.0)
        return "too late"

    t0 = time.monotonic()
    replies = agent_groups.run_turn(
        gid,
        "Status?",
        responders=[a2],
        chain=False,
        generate=hung_generate,
        emit=events.append,
    )
    elapsed = time.monotonic() - t0
    release_hung.set()
    assert elapsed < 1.5, f"run_turn blocked on hung worker ({elapsed:.2f}s)"
    assert len(replies) == 1 and replies[0]["error"] is True and replies[0]["id"] is not None
    assert any(ev.get("type") == "done" and ev.get("agent_id") == a2 and ev.get("error") is True for ev in events)

    # Give the released thread a moment and ensure no late duplicate row was written
    time.sleep(0.05)
    with get_session() as s:
        msgs = s.query(Chat).filter(Chat.parent_id == gid, Chat.response.isnot(None)).all()
        assert len(msgs) == 1
        assert "took longer than" in (msgs[0].response or "")

    # 3. dispatch_agents fans out concurrently to multiple peer agents
    monkeypatch.setattr(agent_groups, "AGENT_REPLY_TIMEOUT_SECS", 5.0)
    started = []
    barrier = threading.Barrier(2, timeout=2.0)

    def parallel_generate(agent, convo, emit):
        started.append(agent.name)
        barrier.wait()
        return f"Done by {agent.name}"

    dispatched = agent_groups.dispatch_agents(
        a1,
        [
            {"agent": "WorkerAlpha", "message": "Check API"},
            {"agent": "WorkerBeta", "message": "Check UI"},
        ],
        generate=parallel_generate,
    )
    assert len(dispatched) == 2
    assert {r["agent_name"] for r in dispatched} == {"WorkerAlpha", "WorkerBeta"}
    assert all(not r["error"] and "Done by" in r["reply"] for r in dispatched)

    # 4. delete_agent cleans up orphaned 0-member groups
    solo_grp = agent_groups.create_group([a2, a3], title="Temp Pair", kind="group")["id"]
    agent_groups.delete_agent(a2)
    with get_session() as s:
        assert s.get(Chat, solo_grp) is not None  # a3 still in it
    agent_groups.delete_agent(a3)
    with get_session() as s:
        assert s.get(Chat, solo_grp) is None  # 0 members -> orphan cleaned up
