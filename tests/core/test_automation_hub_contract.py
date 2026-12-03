from tests.development_assets import development_template, development_assets
from pathlib import Path
from fastapi import FastAPI
from fastapi.testclient import TestClient


ROOT = Path(__file__).resolve().parents[2]


def _automation_record_id(automation: dict) -> int:
    record_id = automation.get("record_id")
    if record_id is not None:
        return int(record_id)
    raw = str(automation.get("id") or "").replace("auto_", "").replace("wf_", "")
    return int(raw)


def test_ticket_board_no_longer_exposes_checkin_agent_controls():
    html = (ROOT / "distr/gui/web/templates/kanban/kanban.html").read_text(encoding="utf-8")
    board_js = (ROOT / "distr/gui/web/static/kanban/js/kanban_board.js").read_text(encoding="utf-8")
    kanban_js = (ROOT / "distr/gui/web/static/kanban/js/kanban.js").read_text(encoding="utf-8")

    forbidden = [
        "Check-in",
        "agent check-in",
        "whatsapp_checkin_enabled",
        "kb-board-modal-agent-enabled",
        "kb-board-modal-whatsapp-checkin-enabled",
        "kb-gs-agent-enabled",
        "kanban_agent_",
        "/api/tickets/agent/checkin",
        "/agent-enabled",
        "kb-agent-indicator",
    ]
    for needle in forbidden:
        assert needle not in html
        assert needle not in board_js
        assert needle not in kanban_js

    assert "Default Workflow" in html
    assert "Default Project" in html
    assert "WhatsApp" in html
    assert "default_workflow_id" in board_js
    assert "default_project_id" in board_js


def test_scheduled_actions_remain_available_without_a_development_sidebar_entry():
    base = (ROOT / "distr/gui/web/templates/base.html").read_text(encoding="utf-8")
    server = (ROOT / "distr/gui/web/server.py").read_text(encoding="utf-8")
    studio = development_template()

    assert 'href="/automations/"' not in base
    assert 'id="sidebar-automations-toggle"' not in studio
    assert 'id="sidebar-automation-add"' not in studio
    assert 'id="scheduled-workspace"' in studio
    assert 'id="scheduled-prompt-form"' not in studio  # removed on purpose 2026-10-22
    assert 'id="scheduled-row-menu"' not in studio  # removed on purpose 2026-10-22
    assert "def _legacy_automation_destination" in server
    assert "create_automation_routes" in server


def test_scheduled_prompt_ui_is_removed():
    """The scheduled-prompts UI (row menu, search, bulk delete) was removed on purpose 2026-10-22."""
    javascript = development_assets(".js")
    html = development_template()

    for marker in ('id="scheduled-row-menu"', 'data-scheduled-menu-action=', 'id="scheduled-search-input"',
                   'id="scheduled-delete-all"', 'Delete all automations'):
        assert marker not in html, marker
    # The in-place editor still has a small "Edit automation" context menu.
    # The old scheduled-prompts search/bulk-delete chrome stays gone.
    for marker in ("deleteAllScheduledAutomations", "title: 'Delete all automations'"):
        assert marker not in javascript, marker
    assert "openScheduledRowMenu" in javascript


def test_development_sidebar_exposes_minimal_placeholder_destinations():
    studio = development_template()
    javascript = development_assets(".js")

    for name in ("terminals", "reports"):
        assert f'id="sidebar-{name}-toggle"' in studio
        assert f"/development/{name}/" in javascript
    # Plan left the sidebar and the Kanban header; reached via the board view switcher. Route stays.
    assert 'id="sidebar-plan-toggle"' not in studio
    assert 'id="development-kanban-plan"' not in studio
    assert 'data-board-view-switch' in studio
    assert "/development/plan/" in javascript
    assert 'id="plan-workspace"' in studio
    assert 'id="terminals-home-workspace"' in studio
    assert 'id="reports-workspace"' in studio


def test_automation_instruction_draft_has_a_safe_natural_language_fallback():
    from distr.gui.web.routes.automations import _fallback_automation_draft

    draft = _fallback_automation_draft("Run the focused visual tests every weekday at 08:00")

    assert draft["name"] == "Run the focused visual tests"
    assert draft["instruction"] == "Run the focused visual tests every weekday at 08:00"
    assert draft["schedule"]["kind"] == "weekly"
    assert draft["schedule"]["days"] == "1,2,3,4,5"
    assert draft["schedule"]["time"] == "08:00"
    assert draft["link_current_thread"] is False

    ticket_draft = _fallback_automation_draft("Run ticket 42 daily at 08:30")
    assert ticket_draft["schedule"]["time"] == "08:30"


def test_automation_instruction_draft_endpoint_returns_an_executable_draft(monkeypatch):
    from distr.gui.web.routes import automations as automation_routes

    monkeypatch.setattr(
        automation_routes,
        "_draft_automation",
        lambda instruction, current_thread_title=None: {
            "name": "Morning verification",
            "instruction": instruction,
            "schedule": {"kind": "daily", "time": "08:00"},
            "link_current_thread": current_thread_title == "Current task",
            "drafted_by": "ai",
        },
    )
    app = FastAPI()
    app.include_router(automation_routes.create_routes(), prefix="/api")

    response = TestClient(app).post(
        "/api/automations/draft",
        json={"instruction": "Run the visual checks daily at 08:00", "current_thread_title": "Current task"},
    )

    assert response.status_code == 200
    assert response.json()["name"] == "Morning verification"
    assert response.json()["link_current_thread"] is True


def test_automation_hub_is_plain_crud_scheduler_surface():
    html = (ROOT / "distr/gui/web/templates/development/automations/workspace.html").read_text(encoding="utf-8")
    calendar = (ROOT / "distr/gui/web/templates/development/calendar/workspace.html").read_text(encoding="utf-8")
    js = (ROOT / "distr/gui/web/static/development/automations/index.js").read_text(encoding="utf-8")
    server = (ROOT / "distr/gui/web/server.py").read_text(encoding="utf-8")

    assert 'id="scheduled-workspace"' in html
    assert 'id="scheduled-automation-editor"' in html
    assert 'id="automation-new"' in html
    assert "Add Automation" in html
    assert 'id="automation-presets-btn"' in html
    assert 'id="automation-preset-menu"' in html
    assert 'id="scheduled-list-toolbar"' in html
    assert 'id="scheduled-toolbar-left"' in html
    assert 'id="scheduled-toolbar-center"' in html
    assert 'id="scheduled-toolbar-right"' in html
    assert 'data-scheduled-view="list"' not in html
    assert 'data-scheduled-view="calendar"' not in html
    assert 'id="calendar-workspace"' in calendar
    assert 'data-scheduled-calendar-mode="day"' in calendar
    assert "function openAutomationEditor" in js
    assert "function openNewAutomation" in js
    assert "function payloadFromForm" in js
    assert "function updateScheduleControls" in js
    assert "function setAutomationStatus" in js
    assert "function toggleAutomationStatus" in js
    assert "function setActiveTab" in js
    assert "function renderRuns" in js
    assert "function createAutomationFromPreset" in js
    assert "function loadAutomationPresets" in js
    assert "function stashEditorDraft" in js
    assert "function editorHasUnsavedChanges" in js
    assert "/api/automations/presets" in js or "/automations/presets" in js
    assert "Every N sec/min" in js
    assert "automation-interval-value" in js
    assert "automation-interval-unit" in js
    assert "automation-once-at" in js
    assert "automation-cron" in js
    assert "Run History" in js
    assert "automation-tab-details" in js
    assert "automation-tab-history" in js
    assert 'id="automation-status-switch"' in js
    assert 'id="automation-run-at"' not in js
    assert "window.location.assign(`/automations/" not in js
    assert "def _legacy_automation_destination" in server
    assert "automations/automations.html" not in server

    for needle in ("Custom instruction",):
        assert needle not in html
        assert needle not in js


def test_delete_all_automations_route_uses_bulk_store_operation(monkeypatch):
    import distr.gui.web.routes.automations as automations_routes

    monkeypatch.setattr(
        automations_routes,
        "delete_all_automations",
        lambda: {"deleted": 4, "automations": 3, "legacy_workflows": 1},
    )
    app = FastAPI()
    app.include_router(automations_routes.create_routes(), prefix="/api")

    client = TestClient(app)
    rejected = client.delete("/api/automations")
    response = client.delete("/api/automations?confirm=true")

    assert rejected.status_code == 400
    assert response.status_code == 200
    assert response.json() == {
        "success": True,
        "deleted": 4,
        "automations": 3,
        "legacy_workflows": 1,
    }


def test_automations_api_create_list_and_run_smoke(monkeypatch):
    import json

    from distr.core.db import Chat, get_session
    from distr.core.db.automation import Automation, AutomationRun
    from distr.gui.web.routes.automations import create_routes

    app = FastAPI()
    app.include_router(create_routes(), prefix="/api")
    client = TestClient(app)
    dispatched = []

    monkeypatch.setattr("distr.core.automation_orchestrator.resolve_current_agent_chat_id", lambda settings=None: 404)
    monkeypatch.setattr(
        "distr.core.automation_subagent.start_automation_subagent",
        lambda **kwargs: None,
    )
    monkeypatch.setattr(
        "distr.core.workflow.development_harness.dispatch_development_prompt",
        lambda chat_id, prompt, **kwargs: {"id": "api-smoke-run", "status": "running"},
    )

    create_resp = client.post(
        "/api/automations",
        json={
            "name": "Hourly WhatsApp Intake",
            "automation_type": "scheduled_instruction",
            "instruction": "Create a planning note.",
            "schedule": {"kind": "hourly"},
        },
    )
    assert create_resp.status_code == 200
    automation = create_resp.json()["automation"]
    assert automation["id"]
    assert automation["status"] == "active"
    assert automation["instruction"] == "Create a planning note."
    assert automation["next_run_at"]
    assert automation["thread_chat_id"]
    automation_thread_id = int(automation["thread_chat_id"])
    record_id = _automation_record_id(automation)
    assert str(automation["id"]).startswith("auto_")

    with get_session() as session:
        row = session.query(Automation).filter(Automation.id == record_id).first()
        assert row is not None
        assert row.schedule_enabled is True
        assert row.schedule_preset == "hourly"
        assert row.instruction == "Create a planning note."
        assert session.get(Chat, automation_thread_id) is not None

        run = AutomationRun(
            automation_id=record_id,
            status="completed",
            run_data=json.dumps({"source_type": "automation", "message": "ok"}),
        )
        session.add(run)
        session.commit()

    list_resp = client.get("/api/automations")
    assert list_resp.status_code == 200
    assert any(row["name"] == "Hourly WhatsApp Intake" for row in list_resp.json()["automations"])

    runs_resp = client.get(f"/api/automations/{automation['id']}/runs")
    assert runs_resp.status_code == 200
    assert runs_resp.json()["runs"][0]["status"] == "completed"

    run_resp = client.post(f"/api/automations/{automation['id']}/run")
    assert run_resp.status_code == 200
    body = run_resp.json()
    assert body["success"] is True
    assert body["run"]["automation_id"] == automation["id"]
    assert body["run"]["status"] == "running"
    assert body["run"]["workflow_run_id"] or body["run"].get("automation_run_id")

    delete_resp = client.delete(f"/api/automations/{automation['id']}")
    assert delete_resp.status_code == 200
    assert delete_resp.json()["success"] is True

    with get_session() as session:
        assert session.query(Automation).filter(Automation.id == record_id).first() is None
        assert session.get(Chat, automation_thread_id) is None


def test_automation_update_merges_source_and_routing_config():
    from distr.gui.web.routes.automations import create_routes

    app = FastAPI()
    app.include_router(create_routes(), prefix="/api")
    client = TestClient(app)
    created = client.post(
        "/api/automations",
        json={
            "name": "Config merge",
            "instruction": "Triage messages.",
            "schedule": {"kind": "daily", "time": "09:00"},
            "action_config": {"model_provider": "openai", "model": "gpt-old"},
        },
    ).json()["automation"]

    response = client.put(
        f"/api/automations/{created['id']}",
        json={
            "action_config": {"model_provider": "anthropic", "model": "claude-test"},
            "source_config": {"source": "gmail", "trigger": "incoming_message"},
        },
    )

    assert response.status_code == 200
    config = response.json()["automation"]["action_config"]
    assert config["model_provider"] == "anthropic"
    assert config["model"] == "claude-test"
    assert config["source_config"] == {"source": "gmail", "trigger": "incoming_message"}
    assert config["development_chat_id"] == created["thread_chat_id"]


def test_automation_create_rolls_back_if_thread_preparation_fails(monkeypatch):
    from distr.core.automation.store import list_automations
    from distr.gui.web.routes.automations import create_routes

    before = {item["id"] for item in list_automations()}
    monkeypatch.setattr(
        "distr.core.automation_orchestrator.ensure_automation_thread",
        lambda automation: (_ for _ in ()).throw(ValueError("Thread preparation failed")),
    )
    app = FastAPI()
    app.include_router(create_routes(), prefix="/api")
    response = TestClient(app).post(
        "/api/automations",
        json={
            "name": "Must not survive",
            "instruction": "Do not leave this active.",
            "schedule": {"kind": "daily", "time": "09:00"},
        },
    )

    assert response.status_code == 422
    assert {item["id"] for item in list_automations()} == before


def test_automations_api_accepts_interval_seconds_schedule():
    from distr.core.db import get_session
    from distr.core.db.automation import Automation
    from distr.gui.web.routes.automations import create_routes

    app = FastAPI()
    app.include_router(create_routes(), prefix="/api")
    client = TestClient(app)

    create_resp = client.post(
        "/api/automations",
        json={
            "name": "Frequent Check",
            "instruction": "Ping the board.",
            "schedule": {"kind": "interval", "interval": 15, "interval_unit": "seconds"},
        },
    )

    assert create_resp.status_code == 200
    automation = create_resp.json()["automation"]
    record_id = _automation_record_id(automation)
    assert automation["schedule"]["kind"] == "interval"
    assert automation["schedule"]["interval"] == 15
    assert automation["schedule"]["interval_unit"] == "seconds"
    assert automation["next_run_at"]

    with get_session() as session:
        row = session.query(Automation).filter(Automation.id == record_id).first()
        assert row is not None
        assert row.schedule_preset == "interval"
        assert row.schedule_time == "15:seconds"
        session.delete(row)
        session.commit()


def test_automations_api_normalizes_slash_time_on_save():
    from distr.core.db import get_session
    from distr.core.db.automation import Automation
    from distr.gui.web.routes.automations import create_routes

    app = FastAPI()
    app.include_router(create_routes(), prefix="/api")
    client = TestClient(app)

    create_resp = client.post(
        "/api/automations",
        json={
            "name": "Morning Check",
            "instruction": "Check the board.",
            "schedule": {"kind": "daily", "time": "9/20"},
        },
    )

    assert create_resp.status_code == 200
    automation = create_resp.json()["automation"]
    record_id = _automation_record_id(automation)
    assert automation["schedule"]["time"] == "09:20"
    assert automation["next_run_at"]

    with get_session() as session:
        row = session.query(Automation).filter(Automation.id == record_id).first()
        assert row is not None
        assert row.schedule_time == "09:20"
        assert row.next_run_at is not None
        session.delete(row)
        session.commit()


def test_automations_api_rejects_invalid_schedule_time():
    from distr.gui.web.routes.automations import create_routes

    app = FastAPI()
    app.include_router(create_routes(), prefix="/api")
    client = TestClient(app)

    resp = client.post(
        "/api/automations",
        json={
            "name": "Bad Time",
            "instruction": "This should not save.",
            "schedule": {"kind": "daily", "time": "25/99"},
        },
    )

    assert resp.status_code == 422
    assert "Schedule time out of range" in resp.text


def test_run_now_dispatches_instruction_to_independent_thread(monkeypatch):
    import distr.gui.web.routes.automations as automations_routes

    emitted_events = []
    started = []
    harness_dispatches = []

    def fail_if_workflow_agent_path_is_used(*args, **kwargs):
        raise AssertionError("automation instructions must dispatch to the live chat orchestrator")

    def capture_start(**kwargs):
        started.append(kwargs)
        return None

    monkeypatch.setattr("distr.core.workflow.dispatcher.start_workflow_run", fail_if_workflow_agent_path_is_used)
    monkeypatch.setattr("distr.core.automation_orchestrator.resolve_current_agent_chat_id", lambda settings=None: 77)
    monkeypatch.setattr(
        "distr.core.automation_subagent.start_automation_subagent",
        capture_start,
    )
    monkeypatch.setattr(
        "distr.core.workflow.development_harness.dispatch_development_prompt",
        lambda chat_id, prompt, **kwargs: harness_dispatches.append((chat_id, prompt, kwargs))
        or {"id": "dev-run-1", "status": "running"},
    )
    monkeypatch.setattr(
        automations_routes,
        "_emit_automation_event",
        lambda **kwargs: emitted_events.append(kwargs) or len(emitted_events),
    )

    app = FastAPI()
    app.include_router(automations_routes.create_routes(), prefix="/api")
    client = TestClient(app)

    create_resp = client.post(
        "/api/automations",
        json={
            "name": "Screen Compliment",
            "instruction": (
                'say "Hey babe, you are a sexy beautiful dude!"\n'
                "the move the mouse to the center of the screen on screen 1.\n"
                "the move the mouse to the center of the screen on screen 2.\n"
                "the move the mouse to the center of the screen on screen 3."
            ),
            "schedule": {"kind": "daily", "time": "09:00"},
        },
    )
    automation_id = create_resp.json()["automation"]["id"]

    run_resp = client.post(f"/api/automations/{automation_id}/run")

    assert run_resp.status_code == 200
    run = run_resp.json()["run"]
    assert run["status"] == "running"
    assert run["workflow_run_id"]
    assert run["summary"] == "Development automation dispatched to its linked thread."
    assert harness_dispatches
    assert int(harness_dispatches[0][0]) > 0
    assert harness_dispatches[0][0] != 77
    assert "sexy beautiful dude" in harness_dispatches[0][1]
    assert started == []
    assert [event["event_type"] for event in emitted_events] == ["run_started", "worker_dispatched"]


def test_linked_development_automation_dispatches_to_harness_not_chat_agent(monkeypatch):
    import json

    import distr.gui.web.routes.automations as automations_routes
    from distr.core.db import Chat, get_session
    from distr.core.db.automation import AutomationRun

    with get_session() as session:
        chat = Chat(
            title="Development automation target",
            project_id=None,
            params=json.dumps({"development": {"workflow_id": 444, "ticket_id": None}}),
        )
        session.add(chat)
        session.commit()
        chat_id = chat.id

    dispatched = []
    harness_dispatches = []
    messages = []
    monkeypatch.setattr(
        "distr.core.workflow.work_dispatch.dispatch_work_item",
        lambda *, workflow_id, **kwargs: dispatched.append((workflow_id, kwargs)) or {"run_id": 991, "status": "started", "chat_id": kwargs.get("chat_id")},
    )
    monkeypatch.setattr(
        "distr.core.chat.ChatService.add_user_message",
        lambda target_chat_id, message: messages.append((target_chat_id, message)),
    )
    monkeypatch.setattr(
        "distr.core.automation_subagent.start_automation_subagent",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("Development automation must not use the chat subagent")),
    )
    monkeypatch.setattr(automations_routes, "_emit_automation_event", lambda **kwargs: 1)

    app = FastAPI()
    app.include_router(automations_routes.create_routes(), prefix="/api")
    client = TestClient(app)
    create_resp = client.post(
        "/api/automations",
        json={
            "name": "Nightly Development Verification",
            "instruction": "Run the Development verification suite and repair regressions.",
            "schedule": {"kind": "daily", "time": "23:00"},
            "action_config": {
                "development_chat_id": chat_id,
                "development_workflow_id": 444,
                "mode": "development_harness",
            },
        },
    )
    assert create_resp.status_code == 200
    created_automation = create_resp.json()["automation"]
    automation_id = created_automation["id"]
    owned_chat_id = created_automation["thread_chat_id"]
    assert owned_chat_id != chat_id

    run_resp = client.post(f"/api/automations/{automation_id}/run")

    assert run_resp.status_code == 200
    run = run_resp.json()["run"]
    assert run["workflow_run_id"] == 991
    assert run["status"] == "running"
    assert messages == [(owned_chat_id, "Run the Development verification suite and repair regressions.")]
    assert dispatched == [
        (
            444,
            {
                "context": "Run the Development verification suite and repair regressions.",
                "chat_id": owned_chat_id,
                "project_id": None,
                "ticket_id": None,
                "source_type": "automation",
                "source_ref": automation_id,
                    "run_metadata": {
                        "project_id": None,
                        "automation_id": automation_id,
                        "automation": True,
                        "routing_assessment": {
                            "complexity": "medium",
                            "operational_state": "neutral",
                            "route": {},
                            "source": "automation_import_configuration",
                            "adaptive_model_routing": True,
                        },
                    },
                "dispatch_async": True,
                "_session_provider": get_session,
            },
        )
    ]
    with get_session() as session:
        recorded = session.query(AutomationRun).order_by(AutomationRun.id.desc()).first()
        assert recorded is not None
        data = json.loads(recorded.run_data)
        assert data["execution_mode"] == "development_harness"
        assert data["development_run_id"] == 991


def test_automation_history_reconciles_started_linked_workflows():
    import json
    from datetime import datetime

    from distr.core.automation.store import create_automation
    from distr.core.db import get_session
    from distr.core.db.automation import AutomationRun
    from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun
    from distr.gui.web.routes.automations import create_routes

    automation = create_automation(
        name="Linked workflow history", instruction="Check the ledger.",
        automation_type="scheduled_instruction", status="active", preset_id="",
        schedule={"kind": "daily", "time": "22:30"}, action_config={},
    )
    finished_at = datetime(2026, 12, 2, 8, 36, 8)
    with get_session() as session:
        workflow = AutoWorkflow(name="Reconcile test ledger")
        session.add(workflow)
        session.flush()
        linked = AutoWorkflowRun(
            workflow_id=workflow.id, status="completed", completed_at=finished_at,
            run_data=json.dumps({"result_packet": {"summary": "Read-only checks passed."}}),
        )
        session.add(linked)
        session.flush()
        recorded = AutomationRun(
            automation_id=automation["record_id"], status="started",
            run_data=json.dumps({
                "execution_mode": "development_harness",
                "development_workflow_id": workflow.id,
                "development_run_id": linked.id,
                "summary": "Development automation dispatched to its linked thread.",
            }),
        )
        session.add(recorded)
        session.commit()
        recorded_id = recorded.id

    app = FastAPI()
    app.include_router(create_routes(), prefix="/api")
    response = TestClient(app).get(f'/api/automations/{automation["id"]}/runs')
    assert response.status_code == 200
    run = response.json()["runs"][0]
    assert run["status"] == "completed"
    assert run["completed_at"] == "2026-12-02T08:36:08Z"
    assert run["summary"] == "Read-only checks passed."
    with get_session() as session:
        assert session.get(AutomationRun, recorded_id).status == "completed"


def test_scheduled_automation_dispatches_to_independent_thread_not_workflow_agent(monkeypatch):
    import json
    from datetime import datetime, timedelta

    from distr.core.automation.scheduler import run_scheduled_automation
    from distr.core.automation.store import create_automation, get_automation
    from distr.core.db import get_session
    from distr.core.db.automation import Automation, AutomationRun

    dispatched = []
    harness_dispatches = []

    def fail_if_workflow_agent_path_is_used(*args, **kwargs):
        raise AssertionError("scheduled automations must use their owned Development thread")

    monkeypatch.setattr("distr.core.workflow.service.start_workflow_run", fail_if_workflow_agent_path_is_used)
    monkeypatch.setattr("distr.core.automation_orchestrator.resolve_current_agent_chat_id", lambda settings=None: 88)
    monkeypatch.setattr(
        "distr.core.automation_subagent.start_automation_subagent",
        lambda **kwargs: dispatched.append(kwargs),
    )
    monkeypatch.setattr(
        "distr.core.workflow.development_harness.dispatch_development_prompt",
        lambda chat_id, prompt, **kwargs: harness_dispatches.append((chat_id, prompt, kwargs))
        or {"id": "scheduled-dev-run", "status": "running"},
    )

    automation = create_automation(
        name="Daily Plan Automation",
        automation_type="scheduled_instruction",
        status="active",
        instruction="Tell me my daily plan from tickets and messages.",
        preset_id="",
        schedule={"kind": "daily", "time": "09:00"},
        action_config={},
    )
    record_id = int(automation["record_id"])

    with get_session() as session:
        row = session.query(Automation).filter(Automation.id == record_id).first()
        assert row is not None
        row.next_run_at = datetime.utcnow() - timedelta(minutes=1)
        session.commit()

    due_automation = get_automation(automation["id"])
    assert due_automation is not None
    assert run_scheduled_automation(due_automation) is True
    assert harness_dispatches
    assert int(harness_dispatches[0][0]) > 0
    assert harness_dispatches[0][0] != 88
    assert "Tell me my daily plan" in harness_dispatches[0][1]
    assert harness_dispatches[0][2]["routing_assessment"] == {
        "complexity": "medium",
        "operational_state": "neutral",
        "route": {},
        "source": "automation_import_configuration",
        "adaptive_model_routing": True,
    }
    assert dispatched == []

    with get_session() as session:
        runs = session.query(AutomationRun).filter(AutomationRun.automation_id == record_id).all()
        assert len(runs) == 2
        attempts = [run for run in runs if run.status == "dispatch_accepted"]
        executions = [run for run in runs if run.status == "running"]
        assert len(attempts) == len(executions) == 1
        assert json.loads(attempts[0].run_data)["retry_policy"] == "manual_review"
        data = json.loads(executions[0].run_data)
        assert data["execution_mode"] == "development_harness"
        assert data["phase"] == "scheduled_automation"
        row = session.query(Automation).filter(Automation.id == record_id).first()
        assert row is not None
        assert row.next_run_at is not None
        assert row.next_run_at > datetime.utcnow()

    dispatched.clear()
    assert run_scheduled_automation(due_automation) is False
    assert not dispatched


def test_automation_dispatch_does_not_use_current_chat(monkeypatch):
    import json

    from distr.core.db import Chat, get_session
    from distr.gui.web.routes.automations import create_routes

    with get_session() as session:
        chat = Chat(title="Agent chat")
        session.add(chat)
        session.commit()
        chat_id = chat.id

    dispatched = []
    monkeypatch.setattr(
        "distr.core.automation_orchestrator.resolve_current_agent_chat_id",
        lambda settings=None: chat_id,
    )
    monkeypatch.setattr(
        "distr.core.automation_subagent.start_automation_subagent",
        lambda **kwargs: dispatched.append(kwargs),
    )
    development_dispatches = []
    monkeypatch.setattr(
        "distr.core.workflow.development_harness.dispatch_development_prompt",
        lambda target_chat_id, prompt, **kwargs: development_dispatches.append((target_chat_id, prompt))
        or {"id": "inbox-sweep-run", "status": "running"},
    )

    app = FastAPI()
    app.include_router(create_routes(), prefix="/api")
    client = TestClient(app)

    create_resp = client.post(
        "/api/automations",
        json={
            "name": "Inbox Sweep",
            "instruction": "Summarize unread messages.",
            "schedule": {"kind": "hourly"},
        },
    )
    automation_id = create_resp.json()["automation"]["id"]

    run_resp = client.post(f"/api/automations/{automation_id}/run")
    assert run_resp.status_code == 200
    assert run_resp.json()["run"]["status"] == "running"
    assert development_dispatches
    assert development_dispatches[0][0] != chat_id
    assert dispatched == []

    with get_session() as session:
        assert session.query(Chat).filter(Chat.parent_id == chat_id).count() == 0

def test_removed_cv_parser_nav_and_workflow_home_copy():
    studio = development_template()
    javascript = development_assets(".js")

    assert 'id="sidebar-cv-parser-toggle"' not in studio
    assert ">CV Parser</span>" not in studio
    assert 'id="cv-parser-workspace"' not in studio
    assert "https://cvparser.tensology.com" not in studio
    assert "cv_parser" not in javascript
    assert "/development/cv-parser/" not in javascript
    assert 'id="workflow-prompt-submit">Build workflow</button>' in studio
    assert 'id="workflow-search-input"' not in studio
    assert 'id="workflow-create-focus"' not in studio
    assert "one-off workflow" not in javascript
    assert "currently active" not in javascript
    assert "<h2>Running now</h2>" in javascript
    assert "execution_kind" in javascript
    assert "Boolean(Number(run.workflow_id || 0))" in javascript
    assert "${runs.length} running" in javascript
    category = javascript[javascript.index("function workflowLibraryCategory("):]
    category = category[: category.index("function sortedWorkflowLibraryRows(")]
    assert category.count("return 'reusable';") == 2  # dev preset first, default last
    assert category.index("return 'reusable';") < category.index("return 'test';") < category.index("return 'imported';") < category.rindex("return 'reusable';")
    assert "Are you sure? Do you want to push this into a workflow?" not in javascript  # removed in 2c51270e
    # Step editing is an icon control now, labelled for screen readers.
    assert 'data-workflow-step-edit="' in javascript
    assert 'aria-label="Edit step"' in javascript
