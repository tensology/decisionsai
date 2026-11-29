from distr.core.initiative.policy import PolicyDecision, evaluate
from distr.core.initiative.proposed_action import ProposedAction, parse_llm_response
from distr.core.initiative.service import InitiativeService, build_initiative_boundaries
from distr.core.initiative.voice_commands import match_draft_decision
from distr.core.project_cli_backends import get_backend, normalize_backend_id


def test_new_work_action_types_parse_from_llm_response():
    action = parse_llm_response(
        '{"action_type":"workflow_start","description":"Run ticket workflow","payload":{"ticket_ids":[1]}}'
    )

    assert action.action_type == "workflow_start"
    assert action.payload["ticket_ids"] == [1]


def test_workflow_start_requires_routine_and_workflow_scope():
    action = ProposedAction(action_type="workflow_start", description="Run it")

    assert evaluate(action, "operate", {}, policy_context=None) == PolicyDecision.DRAFT_AND_ASK
    assert evaluate(
        action,
        "operate",
        {
            "initiative_allow_routine_tasks": True,
            "initiative_allow_workflow_start": True,
        },
        policy_context=None,
    ) == PolicyDecision.EXECUTE


def test_project_cli_task_requires_explicit_project_cli_scope():
    action = ProposedAction(action_type="project_cli_task", description="Send to CLI")

    assert evaluate(
        action,
        "own",
        {
            "initiative_allow_routine_tasks": True,
            "initiative_allow_project_cli": False,
        },
        policy_context=None,
    ) == PolicyDecision.DRAFT_AND_ASK
    assert evaluate(
        action,
        "own",
        {
            "initiative_allow_routine_tasks": True,
            "initiative_allow_project_cli": True,
        },
        policy_context=None,
    ) == PolicyDecision.EXECUTE


def test_ticket_lane_move_can_execute_when_allowed():
    action = ProposedAction(action_type="ticket_lane_move", description="Move backlog")

    assert evaluate(action, "operate", {}, policy_context=None) == PolicyDecision.DRAFT_AND_ASK
    assert evaluate(
        action,
        "operate",
        {"initiative_allow_ticket_lane_moves": True},
        policy_context=None,
    ) == PolicyDecision.EXECUTE


def test_ticket_lane_move_message_uses_clean_plural_wording():
    from distr.core.initiative.action_handlers import _moved_tickets_message

    assert _moved_tickets_message(1, "Current") == "Moved 1 ticket to Current"
    assert _moved_tickets_message(2, "Current") == "Moved 2 tickets to Current"
    assert "ticket(s)" not in _moved_tickets_message(2, "Current")


def test_initiative_cannot_complete_a_ticket_for_the_human():
    from distr.core.initiative.action_handlers import move_tickets

    import pytest

    with pytest.raises(ValueError, match="Only a human"):
        move_tickets({"board_id": 1, "ticket_ids": [1], "target_lane": "Complete"})


def test_lane_only_initiative_move_requires_the_exact_live_session_and_timer(monkeypatch):
    import json
    from datetime import timedelta

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from distr.core.db import Base, Chat
    from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket, ProjectExecutionSession
    from distr.core.db.projects import Project
    from distr.core.db.time import utc_now_naive
    from distr.core.db.workflow import DevelopmentWorkItem
    from distr.core.initiative.action_handlers import move_tickets

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr("distr.core.db.Session", factory)

    with factory.begin() as db:
        project = Project(name="Scratch project")
        db.add(project)
        db.flush()
        board = KanbanBoard(name="Scratch board", default_project_id=project.id)
        thread, unrelated_thread = Chat(project_id=project.id), Chat(project_id=project.id)
        db.add_all([board, thread, unrelated_thread])
        db.flush()
        backlog = KanbanLane(board_id=board.id, name="Backlog", position=0)
        db.add_all([backlog, KanbanLane(board_id=board.id, name="In Progress", position=1)])
        db.flush()
        ticket = KanbanTicket(lane_id=backlog.id, title="Scratch ticket")
        db.add(ticket)
        db.flush()
        timer = DevelopmentWorkItem(
            chat_id=thread.id, project_id=project.id, local_ticket_id=ticket.id, identity_key="scratch",
            time_started_at=utc_now_naive() - timedelta(seconds=5), time_paused=True,
        )
        worker = ProjectExecutionSession(
            project_id=project.id, ticket_id=ticket.id, status="queued",
            input_packet=json.dumps({"chat_id": unrelated_thread.id}),
        )
        db.add_all([timer, worker])
        db.flush()
        timer_id, worker_id = timer.id, worker.id

    payload = {"board_id": board.id, "ticket_ids": [ticket.id], "target_lane": "Current"}

    def assert_queued():
        result = move_tickets(payload)
        assert result["success"] is False
        assert result["blocked_ticket_ids"] == [ticket.id]
        assert "live session and advancing timer" in result["message"]
        with factory() as db:
            assert db.get(KanbanTicket, ticket.id).lane.name == "Backlog"

    assert_queued()
    with factory.begin() as db:
        db.get(ProjectExecutionSession, worker_id).status = "running"
        db.get(DevelopmentWorkItem, timer_id).time_paused = False
    assert_queued()
    with factory.begin() as db:
        db.get(ProjectExecutionSession, worker_id).input_packet = json.dumps({"chat_id": thread.id})
        db.get(DevelopmentWorkItem, timer_id).time_paused = True
    assert_queued()
    with factory.begin() as db:
        db.get(DevelopmentWorkItem, timer_id).time_paused = False
    assert move_tickets(payload)["ticket_ids"] == [ticket.id]
    with factory() as db:
        assert db.get(KanbanTicket, ticket.id).lane.name == "In Progress"
    engine.dispose()


def test_telegram_continue_phrase_approves_pending_draft():
    assert match_draft_decision("yes continue") == "approve"
    assert match_draft_decision("go ahead and continue") == "approve"


def test_codex_project_cli_backend_is_registered():
    assert normalize_backend_id("codex_cli") == "codex"
    assert get_backend("codex").id == "codex"


def test_initiative_boundaries_available_for_scheduler_cycle():
    settings = {
        "initiative_allow_project_cli": True,
        "initiative_allow_workflow_start": True,
        "initiative_ask_external_comms": False,
    }

    boundaries = build_initiative_boundaries(settings)

    assert hasattr(InitiativeService, "_initiative_boundaries")
    assert InitiativeService._initiative_boundaries(settings) == boundaries
    assert boundaries["initiative_allow_project_cli"] is True
    assert boundaries["initiative_allow_workflow_start"] is True
    assert boundaries["initiative_ask_external_comms"] is False
    assert boundaries["initiative_ask_file_changes"] is True


def _scan_bundle(*proposals):
    from types import SimpleNamespace

    return SimpleNamespace(work_scan={"proposals": list(proposals)})


def test_work_scan_skips_recent_duplicate_and_picks_next_candidate():
    stale = {
        "action_type": "workflow_start",
        "description": "Ticket #230 looks ready to execute",
        "payload": {"ticket_ids": [230], "board_id": 13},
    }
    triage = {
        "action_type": "message_triage",
        "description": "1 WhatsApp message arrived",
        "payload": {"source": "whatsapp", "message_ids": [1]},
    }
    settings = {"initiative_allow_workflow_start": True}
    service = InitiativeService.__new__(InitiativeService)
    from collections import deque

    service._recent_proposals = deque()
    service._proposal_cooldown_s = 7200.0

    first = InitiativeService._proposal_from_work_scan(
        _scan_bundle(stale, triage), settings, "operate", is_duplicate=service._is_duplicate_proposal
    )
    assert first.action_type == "workflow_start"
    service._record_proposal(first)

    second = InitiativeService._proposal_from_work_scan(
        _scan_bundle(stale, triage), settings, "operate", is_duplicate=service._is_duplicate_proposal
    )
    assert second.action_type == "message_triage"


def test_work_scan_returns_top_candidate_when_everything_is_duplicate():
    stale = {"action_type": "workflow_start", "description": "Ticket #230", "payload": {"ticket_ids": [230]}}
    settings = {"initiative_allow_workflow_start": True}
    action = InitiativeService._proposal_from_work_scan(
        _scan_bundle(stale), settings, "operate", is_duplicate=lambda _a: True
    )
    assert action.action_type == "workflow_start"
    assert InitiativeService._proposal_from_work_scan(_scan_bundle(stale), settings, "operate").payload == {
        "ticket_ids": [230]
    }


def test_board_proposes_real_dispatch_without_first_promoting_backlog():
    from distr.core.initiative.work_scanner import _add_board_proposals

    scan = {"proposals": []}
    board = {
        "id": 14,
        "name": "Plan My Charter",
        "source_lane": "",
        "lanes": [
            {"name": "Backlog", "tickets": [
                {"id": 329, "title": "Unscheduled task"},
                {"id": 330, "title": "Reorder dates", "linked_project_id": 12, "linked_workflow_id": 11},
            ]},
            {"name": "In Progress", "tickets": []},
        ],
    }
    _add_board_proposals(scan, board)

    assert [p["action_type"] for p in scan["proposals"]] == ["workflow_start"]
    assert scan["proposals"][0]["payload"]["ticket_ids"] == [330]


def test_move_ticket_maps_legacy_current_lane_to_in_progress():
    """Queued proposals still say target_lane 'Current'; the move must land in
    In Progress instead of failing 'Automation may only move tickets to In
    Progress or QA'."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from distr.core.db import Base
    from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
    from distr.core.kanban.lifecycle import move_ticket_to_delivery_lane, require_automation_lane

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    try:
        board = KanbanBoard(name="B", source="database")
        db.add(board)
        db.flush()
        for i, name in enumerate(("Backlog", "In Progress", "QA", "Complete")):
            db.add(KanbanLane(board_id=board.id, name=name, position=i))
        db.flush()
        lane = db.query(KanbanLane).filter_by(board_id=board.id, name="Backlog").first()
        ticket = KanbanTicket(lane_id=lane.id, title="x")
        db.add(ticket)
        db.flush()

        target = require_automation_lane("Current")
        assert move_ticket_to_delivery_lane(db, ticket.id, target) is True
        db.flush()
        moved_lane = db.query(KanbanLane).filter_by(id=ticket.lane_id).first()
        assert moved_lane.name == "In Progress"
    finally:
        db.close()


def test_automation_lane_accepts_legacy_current_name():
    """Regression: queued proposals still carry target_lane 'Current'; it must
    resolve to In Progress instead of failing the In Progress/QA guard."""
    import pytest
    from distr.core.kanban.lifecycle import require_automation_lane

    assert require_automation_lane("Current") == "In Progress"
    assert require_automation_lane("QA / Assess") == "QA"
    assert require_automation_lane("In Progress") == "In Progress"
    with pytest.raises(ValueError):
        require_automation_lane("Done")


def test_board_scan_default_source_lane_is_canonical():
    from distr.core.initiative.work_scanner import _add_board_proposals

    scan = {"proposals": []}
    board = {
        "id": 14,
        "name": "Plan My Charter",
        "source_lane": "In Progress",
        "lanes": [
            {"name": "Backlog", "tickets": [{"id": 330, "title": "Reorder dates", "linked_workflow_id": 7}]},
            {"name": "In Progress", "tickets": [{"id": 331, "title": "Check forms", "linked_workflow_id": 8}]},
        ],
    }
    _add_board_proposals(scan, board)
    assert [p["action_type"] for p in scan["proposals"]] == ["workflow_start"]
    assert scan["proposals"][0]["payload"]["ticket_ids"] == [331]
