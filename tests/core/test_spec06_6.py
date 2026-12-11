import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from distr.core.db import Base, Chat
from distr.core.db.projects import Project
from distr.core.project_routing import infer_ticket_project


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all([Project(id=701, name="Spoortrack", in_use=True), Project(id=702, name="DecisionsAI", folder_location="/code/DecisionsAI"), Project(id=703, name="Plan My Charter", additional_trigger_words='["PMC"]')])
        session.commit()
        yield session
    engine.dispose()


@pytest.mark.parametrize("text,expected", [("Decisions orchestrator run controls", 702), ("Plan My Charter blueprint", 703), ("PMC blueprint", 703)])
def test_named_project_over_current(db, text, expected, caplog):
    result = infer_ticket_project(db, text, current_project_id=701)
    assert result["project_id"] == expected
    assert result["mismatch"] and result["flagged"]
    assert "Ticket project routing" in caplog.text


def test_ambiguous_current_flagged(db):
    result = infer_ticket_project(db, "Fix the process", current_project_id=701)
    assert result["project_id"] == 701
    assert result["low_confidence"] and result["flagged"]


def test_keyword_fragment_cannot_override_project_scope(db):
    db.add(Project(id=706, name="ThatShirtShow", additional_trigger_words='["that shirt show"]'))
    db.commit()
    result = infer_ticket_project(
        db, "Leave tickets that lack a worker route in Backlog", current_project_id=702,
    )
    assert result["project_id"] == 702
    assert result["reason"] == "current"
    assert not result["mismatch"]


def test_explicit_wins_over_content(db):
    assert infer_ticket_project(db, "Decisions orchestrator controls", explicit="Plan My Charter", current_project_id=701)["project_id"] == 703


def test_repo_then_thread_then_keywords(db):
    db.add(Chat(id=704, project_id=703))
    db.commit()
    assert infer_ticket_project(db, "Fix controls", repo_path="/code/DecisionsAI/distr", source_chat_id=704)["project_id"] == 702
    assert infer_ticket_project(db, "Fix controls", source_chat_id=704)["project_id"] == 703
    assert infer_ticket_project(db, "charter blueprint")["project_id"] == 703


def test_project_direction_wins_over_content_name(db):
    result = infer_ticket_project(db, "Create a ticket in Plan My Charter about Decisions orchestrator controls", current_project_id=701)
    assert result["project_id"] == 703


@pytest.fixture
def routed_db(db, monkeypatch):
    import contextlib
    from distr.core.db.kanban import KanbanBoard, KanbanLane
    @contextlib.contextmanager
    def session():
        yield db
        db.commit()
    for project_id in (701, 702, 703):
        board = KanbanBoard(id=project_id + 100, name=f"Board {project_id}", default_project_id=project_id)
        db.add(board)
        db.add(KanbanLane(id=project_id + 200, board_id=board.id, name="Backlog", position=0))
        db.get(Project, project_id).kanban_board_id = board.id
    db.commit()
    monkeypatch.setattr("distr.core.db.get_session", session)
    return db, session


def test_create_ticket_routes_internal_work_to_internal_board(routed_db, monkeypatch):
    monkeypatch.setattr("distr.core.work_intake.service.current_request_source", lambda *a, **kw: {
        "source_request_quote": "Create a ticket for Decisions orchestrator run controls", "source_turn_id": 1})
    from distr.core.agent.tools.integrations import kanban_ticket
    from distr.core.db.kanban import KanbanTicket
    db, session = routed_db
    monkeypatch.setattr(kanban_ticket, "_append_recommended_skills", lambda title, description, text: (description, []))
    tool = kanban_ticket.KanbanTicketTool()
    reply = tool._action_create_ticket(text="Decisions orchestrator run controls", title="Decisions orchestrator run controls")
    ticket = db.query(KanbanTicket).one()
    assert ticket.linked_project_id == 702 and ticket.lane_id == 902
    assert "Project routing needs review" in reply


def test_spawn_infers_project_and_returns_mismatch(routed_db, monkeypatch):
    from distr.core.db.kanban import KanbanTicket
    from distr.core.workflow import spawn_workflow
    db, session = routed_db
    ticket = KanbanTicket(title="Decisions orchestrator run controls", lane_id=901, linked_project_id=701, linked_workflow_id=991)
    db.add(ticket)
    db.commit()
    monkeypatch.setattr(spawn_workflow, "get_session", session)
    monkeypatch.setattr("distr.core.workflow.service.get_workflow", lambda workflow_id: {"id": workflow_id, "steps": []})
    monkeypatch.setattr("distr.core.workflow.selection.select_workflow_for_request", lambda *a, **kw: {"selected": True})
    result = spawn_workflow.spawn_workflow_for_ticket(ticket.id, start_run=False)
    assert result["success"] and result["project_routing"]["mismatch"]
    assert ticket.linked_project_id == 701


def test_orchestrator_intake_uses_shared_project_route(routed_db, monkeypatch):
    from distr.core.work_intake import WorkIntake
    from distr.core.work_intake import service
    db, session = routed_db
    monkeypatch.setattr(service, "get_session", session)
    intake = WorkIntake(source="desktop", user_text="Plan My Charter blueprint", metadata={"active_project_id": 701})
    board, lane, project, workflow = service.OrchestratorIntakeService()._resolve_scope(intake)
    assert project.id == 703 and board.default_project_id == 703
    assert intake.metadata["project_routing"]["mismatch"]


def test_one_word_overlap_does_not_select_board(routed_db):
    from distr.core.agent.tools.integrations.kanban_ticket import KanbanTicketTool
    db, _ = routed_db
    from distr.core.db.kanban import KanbanBoard
    board = db.get(KanbanBoard, 801)
    board.name = "Alpha Delivery"
    board.in_use = True
    db.commit()
    assert KanbanTicketTool()._find_board(board_name="Beta Delivery") is None
    assert KanbanTicketTool()._find_board(board_name="Delivery") is None
    assert KanbanTicketTool()._find_board(board_name="Plan My Charter") is None


def test_new_ticket_source_requires_development_in_target_project(routed_db):
    from types import SimpleNamespace
    from distr.core.agent.tools.integrations.kanban_ticket import KanbanTicketTool
    db, _ = routed_db
    chat = Chat(id=711, project_id=701, title="Main conversation")
    db.add(chat)
    db.commit()
    tool = KanbanTicketTool()
    tool.chat_manager = SimpleNamespace(get_current_chat=lambda: chat.id)
    assert tool._source_chat_id_for_new_ticket(project_id=701) is None
    chat.params = '{"development": {"source_type": "prompt"}}'
    db.commit()
    assert tool._source_chat_id_for_new_ticket(project_id=702) is None
    assert tool._source_chat_id_for_new_ticket(project_id=701) == chat.id


def test_http_create_ticket_infers_project(routed_db, monkeypatch):
    import asyncio, json
    from starlette.requests import Request
    from distr.gui.web.routes import kanban
    from distr.core.db.kanban import KanbanTicket
    db, session = routed_db
    monkeypatch.setattr(kanban, "get_session", session)
    monkeypatch.setattr(kanban, "_emit_ticket_channel_intake", lambda *a, **kw: None)
    monkeypatch.setattr("distr.core.workspace_memory.lifecycle.hook_ensure_workspace", lambda *a, **kw: None)
    endpoint = next(route.endpoint for route in kanban.create_routes().routes if route.path == "/tickets/tickets" and "POST" in route.methods)
    request = Request({"type": "http", "method": "POST", "scheme": "http", "path": "/tickets/tickets",
                       "server": ("testserver", 80), "headers": [
                           (b"host", b"testserver"), (b"origin", b"http://testserver"),
                           (b"sec-fetch-site", b"same-origin"), (b"sec-fetch-mode", b"cors"),
                       ]})
    response = asyncio.run(endpoint(kanban.TicketCreate(lane_id=901, title="Decisions orchestrator controls"), request))
    result = json.loads(response.body)
    assert db.get(KanbanTicket, result["id"]).linked_project_id == 702
    assert result["project_routing"]["mismatch"]


def test_http_send_workflow_infers_project_and_flags(routed_db, monkeypatch):
    import asyncio, json
    from distr.gui.web.routes import kanban
    from distr.core.db.kanban import KanbanTicket
    db, session = routed_db
    ticket = KanbanTicket(lane_id=901, title="Decisions orchestrator controls", linked_workflow_id=991)
    db.add(ticket)
    db.commit()
    monkeypatch.setattr(kanban, "get_session", session)
    monkeypatch.setattr("distr.core.planning.prerequisites.require_plan_prerequisites", lambda *a, **kw: None)
    calls = []
    def dispatch(**kw):
        calls.append(kw)
        return {"chat_id": 777, "development_url": "/development/777", "run_id": 991}
    monkeypatch.setattr("distr.core.workflow.work_dispatch.dispatch_work_item", dispatch)
    monkeypatch.setattr("distr.core.kanban.ticket_workflow_brief.build_ticket_workflow_brief", lambda *a, **kw: {})
    endpoint = next(route.endpoint for route in kanban.create_routes().routes if route.path.endswith("/{ticket_id}/send-to-workflow"))
    result = json.loads(asyncio.run(endpoint(ticket.id, kanban.SendToWorkflowRequest())).body)
    assert calls[0]["project_id"] == 702
    assert result["project_routing"]["mismatch"]


def test_named_project_without_board_never_uses_active_board(routed_db, monkeypatch):
    monkeypatch.setattr("distr.core.work_intake.service.current_request_source", lambda *a, **kw: {
        "source_request_quote": "Create a ticket for Decisions orchestrator controls", "source_turn_id": 1})
    from distr.core.agent.tools.integrations.kanban_ticket import KanbanTicketTool
    from distr.core.db.kanban import KanbanBoard, KanbanTicket
    db, _ = routed_db
    db.get(Project, 702).kanban_board_id = None
    db.delete(db.get(KanbanBoard, 802))
    db.get(KanbanBoard, 801).in_use = True
    db.commit()
    reply = KanbanTicketTool()._action_create_ticket(text="Decisions orchestrator controls", title="Decisions orchestrator controls")
    assert "Project routing needs review" in reply
    assert db.query(KanbanTicket).count() == 0


@pytest.mark.parametrize("text,expected", [("fix the map on old spoortrack", 705), ("fix the Player One login", 706)])
def test_existing_spoken_project_matching_is_preserved(db, text, expected):
    db.add_all([Project(id=705, name="Spoortrack (Old)"), Project(id=706, name="Player1Sport")])
    db.commit()
    assert infer_ticket_project(db, text, current_project_id=701)["project_id"] == expected


def test_telegram_does_not_guess_from_in_use_project(routed_db, monkeypatch):
    from distr.core.work_intake import WorkIntake
    from distr.core.work_intake import service
    _, session = routed_db
    monkeypatch.setattr(service, "get_session", session)
    with pytest.raises(service.ScopeNeedsInfo, match="Which project"):
        service.OrchestratorIntakeService()._resolve_scope(WorkIntake(source="telegram", user_text="Fix the login"))


def test_telegram_explicit_project_context_remains_usable(routed_db, monkeypatch):
    from distr.core.work_intake import WorkIntake
    from distr.core.work_intake import service
    _, session = routed_db
    monkeypatch.setattr(service, "get_session", session)
    intake = WorkIntake(source="telegram", user_text="Fix the login", metadata={"active_project_id": 701})
    _, _, project, _ = service.OrchestratorIntakeService()._resolve_scope(intake)
    assert project.id == 701 and intake.metadata["project_routing"]["flagged"]
