"""Tests for automation presets, tool execution, and engagement gates."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


def test_automation_presets_include_daily_plan():
    from distr.core.automation_presets import get_automation_preset, list_automation_presets

    presets = list_automation_presets()
    assert len(presets) == 11
    assert any(row["preset_id"] == "daily_plan" for row in presets)
    assert any(row["preset_id"] == "whatsapp_to_tickets" for row in presets)
    assert any(row["preset_id"] == "timesheet_export_25th" for row in presets)
    assert any(row["preset_id"] == "jira_morning_intake" for row in presets)
    preset = get_automation_preset("daily_plan")
    assert preset is not None
    assert preset["action_config"]["tool"] == "proactive_orchestrator"
    assert preset["action_config"]["args"]["action"] == "daily_plan"
    whatsapp = get_automation_preset("whatsapp_to_tickets")
    assert whatsapp is not None
    assert whatsapp["automation_type"] == "scheduled_instruction"
    jira = get_automation_preset("jira_morning_intake")
    assert jira is not None
    assert jira["automation_type"] == "scheduled_instruction"
    assert "ONE batch" in jira["instruction"]
    assert "Do NOT start workflows" in jira["instruction"]


def test_run_automation_tool_proactive_orchestrator(monkeypatch):
    from distr.core.automation_tool_runner import run_automation_tool

    monkeypatch.setattr(
        "distr.core.agent.tools.system.proactive_orchestrator.ProactiveOrchestratorTool._run",
        lambda self, **kwargs: {
            "success": True,
            "spoken_summary": "Here is your plan.",
            "markdown": "# Plan",
            "action": "daily_plan",
        },
    )
    result = run_automation_tool(
        "proactive_orchestrator",
        {"action": "daily_plan", "format": "summary"},
    )
    assert result["success"] is True
    assert "plan" in result["output"].lower()


def test_engagement_gate_blocks_daily_plan_opt_out():
    from distr.core.engagement_gates import proactive_delivery_blocked, record_daily_plan_opt_out

    record_daily_plan_opt_out(source="test")
    blocked, reason = proactive_delivery_blocked(
        delivery_kind="automation_tool",
        body="Daily plan",
        manual=False,
        preset_id="daily_plan",
    )
    assert blocked is True
    assert reason == "daily_plan_opt_out"
    blocked_manual, _ = proactive_delivery_blocked(
        delivery_kind="automation_tool",
        body="Daily plan",
        manual=True,
        preset_id="daily_plan",
    )
    assert blocked_manual is False


def test_tool_bound_automation_dispatches_directly(tmp_path, monkeypatch):
    import json

    from distr.core.automation_orchestrator import dispatch_automation_to_current_chat
    from distr.core.db import get_session
    from distr.core.db.workflow import AutoWorkflow, AutoWorkflowStep

    db_path = tmp_path / "tool_auto.sqlite3"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path}")

    from distr.core.db import init_db

    init_db()

    marker = {
        "decisions_surface": "automation",
        "automation_type": "tool_action",
        "preset_id": "daily_plan",
        "action_config": {
            "tool": "proactive_orchestrator",
            "args": {"action": "daily_plan"},
        },
        "schedule": {"kind": "daily", "time": "09:00"},
    }
    with get_session() as session:
        wf = AutoWorkflow(
            name="Daily plan",
            description="test",
            status="active",
            workflow_type="scheduled",
            context_rules=json.dumps(marker),
            schedule_enabled=True,
            schedule_preset="daily",
            schedule_time="09:00",
            created_date=datetime.utcnow(),
            modified_date=datetime.utcnow(),
        )
        session.add(wf)
        session.flush()
        session.add(
            AutoWorkflowStep(
                workflow_id=wf.id,
                position=0,
                name="Automation Instruction",
                action_type="agent_instruction",
                step_type="agent_instruction",
                instruction="Build today's plan.",
                config="{}",
            )
        )
        session.commit()
        workflow_id = wf.id

    emitted = []
    monkeypatch.setattr(
        "distr.core.automation_tool_runner.run_automation_tool",
        lambda tool, args: {
            "success": True,
            "output": "Plan ready.",
            "spoken_summary": "Plan ready.",
            "raw": {},
        },
    )
    monkeypatch.setattr(
        "distr.core.automation_orchestrator.resolve_current_agent_chat_id",
        lambda settings=None: 42,
    )
    monkeypatch.setattr(
        "distr.core.automation_subagent._speak_orchestrator",
        lambda text: emitted.append(text) or True,
    )
    monkeypatch.setattr(
        "distr.core.automation_subagent._deliver_automation_speech",
        lambda *args, **kwargs: ("desktop_tts", "queued for voice"),
    )

    from distr.core.automation_orchestrator import serialize_automation_workflow
    from distr.core.automation_subagent import _automation_worker

    def run_inline(**kwargs):
        _automation_worker(**kwargs)

    monkeypatch.setattr(
        "distr.core.automation_subagent.start_automation_subagent",
        run_inline,
    )

    with get_session() as session:
        wf = session.query(AutoWorkflow).filter(AutoWorkflow.id == workflow_id).first()
        automation = serialize_automation_workflow(wf)

    result = dispatch_automation_to_current_chat(automation, manual=True, speak=False)
    assert result["status"] == "running"
    assert emitted == []

    with get_session() as session:
        run = (
            session.query(AutoWorkflow)
            .filter(AutoWorkflow.id == workflow_id)
            .one()
        )
        assert run.last_run_at is not None


def test_proactive_orchestrator_uses_configured_daily_plan_automation(monkeypatch):
    from distr.core.agent.tools.system.proactive_orchestrator import ProactiveOrchestratorTool

    calls = []
    monkeypatch.setattr(
        "distr.core.automation_resolver.find_automation_for_daily_plan",
        lambda **kwargs: {
            "id": "wf_9",
            "name": "Daily plan",
            "workflow_id": 9,
            "action_config": {"tool": "proactive_orchestrator", "args": {"action": "daily_plan"}},
            "instruction": "Build plan",
        },
    )
    monkeypatch.setattr(
        "distr.core.automation_orchestrator.dispatch_automation_to_current_chat",
        lambda automation, **kwargs: calls.append((automation, kwargs))
        or {"status": "completed", "summary": "Ran automation."},
    )

    tool = ProactiveOrchestratorTool()
    result = tool._resolve_daily_plan_result(format="summary", from_automation_run=False)
    assert result["execution_mode"] == "automation_preset"
    assert calls


def test_proactive_orchestrator_daily_plan_from_automation_run_skips_redispatch(monkeypatch):
    from distr.core.agent.tools.system.proactive_orchestrator import ProactiveOrchestratorTool

    calls = []
    monkeypatch.setattr(
        "distr.core.automation_resolver.find_automation_for_daily_plan",
        lambda **kwargs: {
            "id": "wf_9",
            "name": "Daily plan",
            "workflow_id": 9,
            "action_config": {"tool": "proactive_orchestrator", "args": {"action": "daily_plan"}},
        },
    )
    monkeypatch.setattr(
        "distr.core.automation_orchestrator.dispatch_automation_to_current_chat",
        lambda automation, **kwargs: calls.append((automation, kwargs))
        or {"status": "running", "summary": "Should not run."},
    )
    monkeypatch.setattr(
        ProactiveOrchestratorTool,
        "_build_daily_plan_result",
        lambda self, **kwargs: {
            "success": True,
            "action": "daily_plan",
            "spoken_summary": "Inline plan ready.",
            "markdown": "# Plan",
        },
    )

    tool = ProactiveOrchestratorTool()
    result = tool._run(action="daily_plan", from_automation_run=True)
    assert not calls
    assert "REFERENCE:" in result or "plan" in result.lower()


def test_automation_subagent_skips_duplicate_workflow_run(monkeypatch):
    from distr.core.automation_subagent import (
        release_workflow_run,
        start_automation_subagent,
        try_acquire_workflow_run,
    )

    automation = {"id": "wf_42", "workflow_id": 42, "name": "Daily plan", "action_config": {"tool": "noop"}}
    assert try_acquire_workflow_run(42) is True

    updates = []
    monkeypatch.setattr(
        "distr.core.automation_subagent.update_automation_run",
        lambda run_id, **kwargs: updates.append((run_id, kwargs)),
    )
    acks = []
    monkeypatch.setattr(
        "distr.core.automation_subagent._orchestrator_delivery_ack",
        lambda **kwargs: acks.append(kwargs),
    )
    started = []
    monkeypatch.setattr(
        "threading.Thread.start",
        lambda self: started.append(self.name),
    )

    start_automation_subagent(automation=automation, run_id=99, manual=True)
    assert not started
    assert updates
    assert updates[0][0] == 99
    assert updates[0][1]["status"] == "skipped"
    assert acks

    release_workflow_run(42)


def test_scheduled_automation_telegram_delivery_does_not_speak_random_ack(monkeypatch):
    from distr.core.automation_subagent import _orchestrator_delivery_ack

    spoken = []
    monkeypatch.setattr(
        "distr.core.automation_subagent._speak_orchestrator",
        lambda text: spoken.append(text) or True,
    )

    _orchestrator_delivery_ack(
        automation_name="Afternoon work scan",
        success=True,
        channel="telegram",
        channel_detail="queued for Telegram",
        manual=False,
    )

    assert spoken == []


def test_automation_delivery_does_not_use_telegram_or_tts_without_telegram_origin(monkeypatch):
    from distr.core.automation_subagent import _deliver_automation_speech

    queued = []
    spoken = []
    monkeypatch.setattr("distr.core.automation_subagent._telegram_connected", lambda: True)
    monkeypatch.setattr(
        "distr.core.automation_subagent._put_main_event",
        lambda event, data: queued.append((event, data)) or True,
    )
    monkeypatch.setattr(
        "distr.core.automation_subagent._speak_orchestrator",
        lambda text: spoken.append(text) or True,
    )

    channel, detail = _deliver_automation_speech(
        "A scheduled task completed.",
        automation_name="Scheduled task",
        manual=False,
        origin_surface="scheduler",
    )

    assert channel == "none"
    assert detail == "saved in automation run history"
    assert queued == []
    assert spoken == []


def test_telegram_origin_automation_can_reply_to_telegram_without_tts(monkeypatch):
    from distr.core.automation_subagent import _deliver_automation_speech

    queued = []
    spoken = []
    monkeypatch.setattr("distr.core.automation_subagent._telegram_connected", lambda: True)
    monkeypatch.setattr(
        "distr.core.automation_subagent._put_main_event",
        lambda event, data: queued.append((event, data)) or True,
    )
    monkeypatch.setattr(
        "distr.core.automation_subagent._speak_orchestrator",
        lambda text: spoken.append(text) or True,
    )

    channel, _ = _deliver_automation_speech(
        "The Telegram request completed.",
        automation_name="Telegram request",
        manual=False,
        origin_surface="telegram",
    )

    assert channel == "telegram"
    assert queued[0][0] == "send_to_telegram"
    assert queued[0][1]["origin_surface"] == "telegram"
    assert spoken == []


def test_unlinked_first_class_instruction_uses_its_development_thread(monkeypatch):
    from distr.core import automation_orchestrator

    dispatched = []
    monkeypatch.setattr(automation_orchestrator, "ensure_automation_thread", lambda automation: 501)
    monkeypatch.setattr(
        "distr.core.workflow.development_control.resume_thread_time",
        lambda chat_id: {"chat_id": chat_id},
    )
    monkeypatch.setattr(
        automation_orchestrator,
        "_dispatch_development_automation",
        lambda automation, **kwargs: dispatched.append((automation, kwargs))
        or {"status": "running", "chat_id": automation["thread_chat_id"]},
    )
    monkeypatch.setattr(
        automation_orchestrator,
        "resolve_current_agent_chat_id",
        lambda settings=None: (_ for _ in ()).throw(AssertionError("current Chat must not be resolved")),
    )

    result = automation_orchestrator.dispatch_automation_to_current_chat(
        {
            "id": "auto_2",
            "record_id": 2,
            "name": "Load latest database",
            "instruction": "Load the latest database.",
            "action_config": {},
        },
        manual=False,
    )

    assert result == {"status": "running", "chat_id": 501}
    assert dispatched[0][0]["thread_chat_id"] == 501


def test_instruction_automation_without_owned_thread_fails_instead_of_using_chat(monkeypatch):
    from distr.core import automation_orchestrator

    monkeypatch.setattr(
        automation_orchestrator,
        "resolve_current_agent_chat_id",
        lambda settings=None: (_ for _ in ()).throw(AssertionError("current Chat must not be resolved")),
    )
    monkeypatch.setattr(automation_orchestrator, "emit_automation_event", lambda **kwargs: None)
    monkeypatch.setattr(automation_orchestrator, "_record_dispatch_run", lambda **kwargs: 71)

    result = automation_orchestrator.dispatch_automation_to_current_chat(
        {
            "id": "wf_8",
            "workflow_id": 8,
            "name": "Legacy instruction",
            "instruction": "Run a maintenance command.",
            "action_config": {},
        },
        manual=False,
    )

    assert result["status"] == "failed"
    assert result["chat_id"] is None
    assert "independent run thread" in result["summary"]


def test_legacy_planner_proactive_tasks_disabled_on_seed(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'proactive.sqlite3'}")
    from distr.core.db import init_db
    from distr.core.db.proactive import ProactiveTask, ensure_system_proactive_tasks

    init_db()
    from distr.core.db import get_session

    with get_session() as session:
        ensure_system_proactive_tasks(session)
        names = {row.name: row.enabled for row in session.query(ProactiveTask).all()}
    assert names.get("Morning Brief") is False
    assert names.get("Day Planner") is False


def test_tool_automation_posts_result_into_its_thread(tmp_path, monkeypatch):
    import json

    from distr.core.db import Chat, get_session, init_db
    from distr.core.db.automation import Automation, AutomationRun

    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'thread_post.sqlite3'}")
    init_db()

    with get_session() as session:
        chat = Chat(title="Thread post", created_date=datetime.utcnow(), modified_date=datetime.utcnow())
        session.add(chat)
        session.flush()
        chat_id = chat.id
        auto = Automation(
            name="Thread post",
            automation_type="tool_action",
            status="active",
            action_config=json.dumps({"tool": "proactive_orchestrator"}),
        )
        session.add(auto)
        session.flush()
        run = AutomationRun(automation_id=auto.id, status="running", run_data="{}")
        session.add(run)
        session.commit()
        run_id = run.id

    monkeypatch.setattr(
        "distr.core.automation_tool_runner.run_automation_tool",
        lambda tool, args: {"success": True, "output": "Plan ready.", "spoken_summary": "Plan ready.", "raw": {}},
    )

    from distr.core.automation_subagent import _automation_worker

    _automation_worker(
        automation={"id": "auto_1", "name": "Thread post", "action_config": {"tool": "proactive_orchestrator", "args": {}}},
        run_id=run_id,
        manual=False,
        chat_id=chat_id,
        speak=False,
        schedule_metadata=None,
        emit_event=None,
    )

    with get_session() as session:
        children = session.query(Chat).filter(Chat.parent_id == chat_id).all()
        assert any((c.response or "") == "Plan ready." for c in children)
        posted = session.query(AutomationRun).filter(AutomationRun.id == run_id).one()
        assert json.loads(posted.run_data)["delivery_channel"] == "thread"


def test_automations_presets_api():
    from distr.gui.web.routes.automations import create_routes

    app = FastAPI()
    app.include_router(create_routes(), prefix="/api")
    client = TestClient(app)
    resp = client.get("/api/automations/presets")
    assert resp.status_code == 200
    presets = resp.json()["presets"]
    assert any(row["preset_id"] == "daily_plan" for row in presets)


def test_create_daily_plan_preset_automation(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'create_preset.sqlite3'}")
    from distr.core.db import init_db

    init_db()
    from distr.gui.web.routes.automations import create_routes

    app = FastAPI()
    app.include_router(create_routes(), prefix="/api")
    client = TestClient(app)
    resp = client.post(
        "/api/automations",
        json={
            "name": "",
            "preset_id": "daily_plan",
            "schedule": {"kind": "daily", "time": "09:30"},
        },
    )
    assert resp.status_code == 200
    automation = resp.json()["automation"]
    assert automation["preset_id"] == "daily_plan"
    assert automation["action_config"]["tool"] == "proactive_orchestrator"
    assert automation["schedule"]["time"] == "09:30"
    assert automation["context_retention_days"] == 5


def test_run_automation_tool_strips_reference_json_and_formats_scan_markdown(monkeypatch):
    from distr.core.automation_tool_runner import run_automation_tool

    fake_scan = {
        "success": True,
        "spoken_summary": "I found 2 work items worth reviewing. The most important one is from the board for AuctionNow.",
        "summary": {
            "total_candidates": 2,
            "critical_count": 1,
            "high_count": 1,
            "by_source": {"board": 1, "gmail": 1},
            "by_project": {"AuctionNow": 1, "Merrypak": 1},
        },
        "candidates": [
            {
                "ticket_id": 166,
                "title": "Fix auction checkout validation",
                "project_name": "AuctionNow",
                "source": "board",
                "priority": "critical",
                "recommended_action": "ask_dispatch",
            },
            {
                "ticket_id": 199,
                "title": "Bounce voucher investigation",
                "project_name": "Merrypak",
                "source": "gmail",
                "priority": "high",
                "recommended_action": "review_workflow_draft",
            },
        ],
    }
    monkeypatch.setattr(
        "distr.core.orchestrator_proactive.run_proactive_check",
        lambda **kwargs: dict(fake_scan),
    )

    result = run_automation_tool("proactive_orchestrator", {"action": "scan", "limit": 12, "format": "summary"})
    assert result["success"] is True
    assert "REFERENCE:" not in result["output"]
    assert "REFERENCE:" not in result["spoken_summary"]
    assert "Fix auction checkout validation" in result["output"]
    assert "Bounce voucher investigation" in result["output"]
    assert "AuctionNow" in result["output"]


def test_run_automation_tool_preserves_full_daily_plan_markdown_beyond_650_chars(monkeypatch):
    from distr.core.automation_tool_runner import run_automation_tool
    from distr.core.agent.tools.system.proactive_orchestrator import ProactiveOrchestratorTool

    long_markdown = "# Daily Plan\n\n" + "\n".join(f"- Task {i}: verify production deployment item {i}" for i in range(1, 35))
    assert len(long_markdown) > 1000
    monkeypatch.setattr(
        ProactiveOrchestratorTool,
        "_build_daily_plan_result",
        lambda self, **kwargs: {
            "success": True,
            "action": "daily_plan",
            "spoken_summary": "Your daily plan is ready.",
            "markdown": long_markdown,
        },
    )

    result = run_automation_tool(
        "proactive_orchestrator",
        {"action": "daily_plan", "format": "summary", "from_automation_run": True},
    )
    assert result["success"] is True
    assert "REFERENCE:" not in result["output"]
    assert result["output"] == long_markdown
    assert result["spoken_summary"] == "Your daily plan is ready."


def test_automation_context_retention_prunes_older_than_5_days(tmp_path, monkeypatch):
    import json

    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'retention.sqlite3'}")
    from distr.core.automation.context_retention import prune_automation_context
    from distr.core.db import Chat, ChatTurnEvent, get_session, init_db
    from distr.core.db.automation import Automation, AutomationRun

    init_db()
    now = datetime(2026, 12, 8, 12, 0, 0)
    old_ts = now - timedelta(days=8)
    recent_ts = now - timedelta(days=2)

    with get_session() as session:
        root = Chat(
            title="Afternoon work scan",
            input="",
            response="",
            params=json.dumps({"development": {"turn_routes": {"old": {}, "recent": {}}}}),
            created_date=old_ts,
        )
        session.add(root)
        session.flush()
        old_msg = Chat(parent_id=root.id, input="old", response="old resp", created_date=old_ts)
        recent_msg = Chat(parent_id=root.id, input="new", response="new resp", created_date=recent_ts)
        session.add_all([old_msg, recent_msg])
        session.flush()
        root.params = json.dumps({"development": {"turn_routes": {str(old_msg.id): {"a": 1}, str(recent_msg.id): {"b": 2}}}})

        session.add(
            ChatTurnEvent(
                chat_id=root.id,
                turn_id=old_msg.id,
                sequence=1,
                event_id="evt-old-1",
                event_type="done",
                status="completed",
                title="Old",
                summary="",
                detail="",
                metadata_json="{}",
                created_date=old_ts,
                modified_date=old_ts,
            )
        )
        session.add(
            ChatTurnEvent(
                chat_id=root.id,
                turn_id=recent_msg.id,
                sequence=1,
                event_id="evt-recent-1",
                event_type="done",
                status="completed",
                title="Recent",
                summary="",
                detail="",
                metadata_json="{}",
                created_date=recent_ts,
                modified_date=recent_ts,
            )
        )

        auto = Automation(
            name="Afternoon work scan",
            automation_type="tool_action",
            status="active",
            thread_chat_id=root.id,
            action_config=json.dumps({"context_retention_days": 5}),
        )
        session.add(auto)
        session.flush()
        session.add(AutomationRun(automation_id=auto.id, status="completed", started_at=old_ts, completed_at=old_ts, run_data="{}"))
        session.add(AutomationRun(automation_id=auto.id, status="completed", started_at=recent_ts, completed_at=recent_ts, run_data="{}"))
        session.commit()
        auto_id = auto.id
        root_id = root.id
        old_msg_id = old_msg.id
        recent_msg_id = recent_msg.id

    pruned = prune_automation_context(auto_id, now=now)
    assert pruned == {"messages_deleted": 1, "turn_events_deleted": 1, "runs_deleted": 1}

    with get_session() as session:
        remaining_msgs = session.query(Chat).filter(Chat.parent_id == root_id).all()
        assert [m.id for m in remaining_msgs] == [recent_msg_id]
        remaining_events = session.query(ChatTurnEvent).filter(ChatTurnEvent.chat_id == root_id).all()
        assert [e.turn_id for e in remaining_events] == [recent_msg_id]
        remaining_runs = session.query(AutomationRun).filter(AutomationRun.automation_id == auto_id).all()
        assert len(remaining_runs) == 1
        refreshed_root = session.get(Chat, root_id)
        routes = json.loads(refreshed_root.params)["development"]["turn_routes"]
        assert str(old_msg_id) not in routes
        assert str(recent_msg_id) in routes
