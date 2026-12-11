"""Development thread work moves its linked ticket Backlog -> In Progress -> QA/Done."""

from __future__ import annotations

import inspect
from contextlib import contextmanager
from datetime import timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from distr.core.db import Base, Chat
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket, KanbanTicketLaneHistory
from distr.core.db.time import utc_now_naive
from distr.core.db.workflow import DevelopmentCommand, DevelopmentWorkItem
from distr.core.kanban import thread_lane_tracking as tracking
from distr.core.kanban.validation import require_validation_lane


@pytest.fixture()
def db(monkeypatch):
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    published: list = []
    # Spec 04 G5 replays at the lane boundary; packet policy has separate tests.
    def validated_lane(ticket_id, lane, *, previous_lane=None, **kwargs):
        from distr.core.kanban.validation import ValidationBlocked
        if lane.lower() in {"complete", "completed", "done"} and str(previous_lane).lower() not in {"qa", "review"}:
            raise ValidationBlocked("Complete requires prior QA and owner acceptance.")
    monkeypatch.setattr("distr.core.kanban.validation.require_validation_lane", validated_lane)
    monkeypatch.setattr("distr.core.kanban.validation.inspect_ticket_validation", lambda *args, **kwargs: {"state": "accepted"})
    monkeypatch.setattr(tracking, "_publish", lambda *args: published.append(args))

    @contextmanager
    def provider():
        session = factory()
        try:
            yield session
        finally:
            session.close()

    session = factory()
    try:
        yield session, provider, published
    finally:
        session.close()
        engine.dispose()


def _board(session, lanes=("Backlog", "In Progress", "QA", "Complete"), source="database"):
    board = KanbanBoard(name="Pizza House", source=source, default_project_id=7)
    session.add(board)
    session.flush()
    by_name = {}
    for position, name in enumerate(lanes):
        lane = KanbanLane(board_id=board.id, name=name, position=position)
        session.add(lane)
        session.flush()
        by_name[name] = lane
    return board, by_name


def _thread(session, lane, *, project_id=7, source_type="prompt", board_provider="local", link="work_item", **ticket_kw):
    chat = Chat(project_id=project_id, title="Fix the button")
    session.add(chat)
    session.flush()
    ticket = KanbanTicket(lane_id=lane.id, title="Fix the button", **ticket_kw)
    if link == "source_chat":
        ticket.source_chat_id = chat.id
    session.add(ticket)
    session.flush()
    if link == "work_item":
        session.add(DevelopmentWorkItem(
            chat_id=chat.id, identity_key=f"ticket:{ticket.id}", source_type=source_type,
            board_provider=board_provider, local_ticket_id=ticket.id, project_id=project_id,
        ))
    session.commit()
    return chat, ticket


def _lane_of(session, ticket):
    session.expire_all()
    return session.get(KanbanLane, session.get(KanbanTicket, ticket.id).lane_id).name


def _hand_move(session, ticket, at):
    session.add(KanbanTicketLaneHistory(
        ticket_id=ticket.id, from_lane="In Progress", to_lane="Backlog", actor="user",
        reason="board_move", source="http_move", created_at=at,
    ))
    session.commit()


def test_start_then_finish_moves_forward_and_records_history(db):
    session, provider, published = db
    _board_row, lanes = _board(session)
    chat, ticket = _thread(session, lanes["Backlog"])

    assert tracking.track_work_started(chat.id, _session_provider=provider) == "In Progress"
    assert _lane_of(session, ticket) == "In Progress"
    # Idempotent: a second turn start does nothing.
    assert tracking.track_work_started(chat.id, _session_provider=provider) is None

    assert tracking.track_work_finished(chat.id, _session_provider=provider) == "QA"
    assert _lane_of(session, ticket) == "QA"
    assert tracking.track_work_finished(chat.id, _session_provider=provider) is None

    rows = session.query(KanbanTicketLaneHistory).order_by(KanbanTicketLaneHistory.id).all()
    assert [(r.from_lane, r.to_lane, r.actor, r.reason, r.source) for r in rows] == [
        ("Backlog", "In Progress", "automation", "thread_work_started", "thread_lane_tracking"),
        ("In Progress", "QA", "automation", "thread_work_finished", "thread_lane_tracking"),
    ]
    assert [p[2] for p in published] == ["In Progress", "QA"]


def test_completion_gate_reads_linked_ticket_without_moving_its_lane(db, monkeypatch):
    session, provider, published = db
    board, lanes = _board(session)
    chat, ticket = _thread(session, lanes["QA"])

    def check(ticket_id, lane, *, previous_lane, board_id, project_id, ticket):
        from distr.core.kanban.validation import ValidationBlocked
        assert (ticket_id, lane, previous_lane, board_id, project_id) == (
            ticket.id, "QA", "QA", board.id, board.default_project_id,
        )
        raise ValidationBlocked("G2: The independent test failed.")

    monkeypatch.setattr("distr.core.db.get_session", provider)
    monkeypatch.setattr("distr.core.kanban.validation.require_validation_lane", check)
    assert tracking.completion_gate_blocker(chat.id) == "G2: The independent test failed."
    assert _lane_of(session, ticket) == "QA"
    assert published == []


def test_child_chat_and_source_chat_link_resolve_the_ticket(db):
    session, provider, _ = db
    _b, lanes = _board(session, lanes=("To Do", "In Progress", "QA", "Done"))
    chat, ticket = _thread(session, lanes["To Do"], link="source_chat")
    child = Chat(parent_id=chat.id, project_id=7, title="reply")
    session.add(child)
    session.commit()
    assert tracking.track_work_started(child.id, _session_provider=provider) == "In Progress"
    assert _lane_of(session, ticket) == "In Progress"


def test_finished_cannot_bypass_qa_when_board_has_no_qa_lane(db):
    session, provider, _ = db
    _b, lanes = _board(session, lanes=("Backlog", "In Progress", "Done"))
    chat, ticket = _thread(session, lanes["In Progress"])
    assert tracking.track_work_finished(chat.id, _session_provider=provider) is None
    assert _lane_of(session, ticket) == "In Progress"


@pytest.mark.parametrize("lane_name", ["QA", "Complete"])
def test_never_moves_backwards(db, lane_name):
    session, provider, _ = db
    _b, lanes = _board(session)
    chat, ticket = _thread(session, lanes[lane_name])
    assert tracking.track_work_started(chat.id, _session_provider=provider) is None
    assert tracking.track_work_finished(chat.id, _session_provider=provider) is None
    assert _lane_of(session, ticket) == lane_name


def test_finish_does_not_jump_from_backlog(db):
    session, provider, _ = db
    _b, lanes = _board(session)
    chat, ticket = _thread(session, lanes["Backlog"])
    assert tracking.track_work_finished(chat.id, _session_provider=provider) is None
    assert _lane_of(session, ticket) == "Backlog"


def test_recent_hand_move_is_never_overridden(db):
    session, provider, _ = db
    _b, lanes = _board(session)
    chat, ticket = _thread(session, lanes["Backlog"])
    _hand_move(session, ticket, utc_now_naive() - timedelta(minutes=5))
    assert tracking.track_work_started(chat.id, _session_provider=provider) is None
    assert _lane_of(session, ticket) == "Backlog"


def test_old_hand_move_does_not_block_a_new_start(db):
    session, provider, _ = db
    _b, lanes = _board(session)
    chat, ticket = _thread(session, lanes["Backlog"])
    _hand_move(session, ticket, utc_now_naive() - timedelta(hours=2))
    assert tracking.track_work_started(chat.id, _session_provider=provider) == "In Progress"


def test_hand_move_during_a_long_turn_blocks_finish(db):
    session, provider, _ = db
    _b, lanes = _board(session)
    chat, ticket = _thread(session, lanes["In Progress"])
    now = utc_now_naive()
    _hand_move(session, ticket, now - timedelta(hours=1))
    assert tracking.track_work_finished(
        chat.id, started_at=now - timedelta(hours=2), now=now, _session_provider=provider,
    ) is None
    assert _lane_of(session, ticket) == "In Progress"


def test_queued_instruction_defers_finish(db):
    session, provider, _ = db
    _b, lanes = _board(session)
    chat, ticket = _thread(session, lanes["In Progress"])
    session.add(DevelopmentCommand(chat_id=chat.id, content="also fix the footer", status="queued"))
    session.commit()
    assert tracking.track_work_finished(chat.id, _session_provider=provider) is None
    assert _lane_of(session, ticket) == "In Progress"


@pytest.mark.parametrize(
    "board_source, thread_kw",
    [
        ("database", {"external_source": "tensology"}),
        ("database", {"source_provider": "jira"}),
        ("jira", {}),
        ("database", {"board_provider": "jira"}),
        ("database", {"source_type": "automation"}),
        ("database", {"project_id": None}),
    ],
)
def test_client_synced_automation_and_projectless_threads_are_skipped(db, board_source, thread_kw):
    session, provider, _ = db
    _b, lanes = _board(session, source=board_source)
    chat, ticket = _thread(session, lanes["Backlog"], **thread_kw)
    assert tracking.track_work_started(chat.id, _session_provider=provider) is None
    assert _lane_of(session, ticket) == "Backlog"


def test_missing_target_lane_is_not_created(db):
    session, provider, _ = db
    board, lanes = _board(session, lanes=("Backlog", "Complete"))
    chat, ticket = _thread(session, lanes["Backlog"])
    assert tracking.track_work_started(chat.id, _session_provider=provider) is None
    assert session.query(KanbanLane).filter_by(board_id=board.id).count() == 2


def test_errors_never_reach_the_turn():
    def broken():
        raise RuntimeError("database locked")

    assert tracking.track_work_started(1, _session_provider=broken) is None
    assert tracking.track_work_finished(1, _session_provider=broken) is None


def test_cli_pane_submit_starts_work_for_its_own_thread_only(db):
    session, provider, _ = db
    _b, lanes = _board(session)
    chat, ticket = _thread(session, lanes["Backlog"])
    tabs = {"tabs": [{"tab_id": f"thread-{chat.id}", "process_id": "pty-1"}]}
    loader = lambda _project_id: tabs  # noqa: E731

    assert tracking.track_cli_pane_submit(99, "pty-1", _load_tabs=loader, _session_provider=provider) is None
    assert tracking.track_cli_pane_submit(7, "pty-2", _load_tabs=loader, _session_provider=provider) is None
    assert _lane_of(session, ticket) == "Backlog"
    assert tracking.track_cli_pane_submit(7, "pty-1", _load_tabs=loader, _session_provider=provider) == "In Progress"


def test_cli_pane_submit_waits_for_verified_worker_on_canonical_ticket(db):
    session, provider, published = db
    _board_row, lanes = _board(session)
    chat, ticket = _thread(
        session,
        lanes["Backlog"],
        context_notes='{"contract":{"defect":true,"visual":false,"high_risk":false,"read_only":false}}',
    )
    tabs = {"tabs": [{"tab_id": f"thread-{chat.id}", "process_id": "pty-1"}]}

    assert tracking.track_cli_pane_submit(7, "pty-1", _load_tabs=lambda _: tabs, _session_provider=provider) is None
    assert _lane_of(session, ticket) == "Backlog"
    assert session.query(KanbanTicketLaneHistory).count() == 0
    assert published == []


@pytest.mark.parametrize("canonical", [True, False])
def test_project_cli_session_does_not_start_canonical_timer_before_worker(db, monkeypatch, canonical):
    from distr.core.db.projects import Project
    from distr.core.kanban import project_execution

    session, provider, _published = db
    session.add(Project(id=7, name="Pizza House", folder_location="/tmp"))
    _board_row, lanes = _board(session)
    _chat, ticket = _thread(session, lanes["Backlog"])
    timer_starts = []
    monkeypatch.setattr(project_execution, "get_session", provider)
    monkeypatch.setattr(project_execution, "ensure_project_execution_tables", lambda: None)
    monkeypatch.setattr(project_execution, "_start_thread_timer", timer_starts.append)
    monkeypatch.setattr("distr.core.orchestrator.resolve_board_id_for_ticket", lambda _: None)
    monkeypatch.setattr("distr.core.orchestration_events.emit_orchestration_event", lambda **_: None)
    monkeypatch.setattr("distr.gui.web.workflow_events.increment_workflow_updated", lambda: None)
    monkeypatch.setattr(
        "distr.core.kanban.canonical_launch.capture_canonical_launch",
        lambda *_args: {"file": "launch.json", "sha256": "fixture"} if canonical else None,
    )
    monkeypatch.setattr("distr.core.kanban.canonical_packet.initialize_packet", lambda *_args: None)

    session_id = project_execution.create_execution_session(
        project_id=7, ticket_id=ticket.id, origin="kanban_ticket",
    )

    assert timer_starts == ([] if canonical else [session_id])
    assert _lane_of(session, ticket) == "Backlog"


@pytest.mark.parametrize(("request_options", "expected_status", "expected_detail"), [
    ({}, 409, "fixture-provider/fixture-model"),
    ({"model": "fixture-model"}, 409, "fixture-provider/fixture-model"),
    ({"model_provider": "ollama", "model": "ornith:9b"}, 409, "ollama/ornith:9b"),
    ({"model_provider": "ollama"}, 422, "exact model"),
    ({"model_provider": "ollama", "model": "auto"}, 422, "exact model"),
    ({"backend_id": "codex", "model_provider": "ollama", "model": "ornith:9b"}, 422, "Pi"),
])
def test_direct_cli_rejects_invalid_or_unavailable_route_before_dispatch(
    db, monkeypatch, request_options, expected_status, expected_detail,
):
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from distr.core.db.kanban import ProjectExecutionSession
    from distr.core.db.projects import Project
    from distr.core.db.workflow import AutoWorkflowRun
    from distr.core.project_cli_backends.base import BackendTaskResult
    from distr.core.qualification import CertificationStatus
    from distr.gui.web.routes import kanban

    session, provider, _published = db
    session.add(Project(id=7, name="Pizza House", folder_location="/tmp"))
    _board_row, lanes = _board(session)
    chat, ticket = _thread(
        session, lanes["Backlog"],
        context_notes='{"contract":{"defect":true,"visual":false,"high_risk":false,"read_only":false}}',
    )
    monkeypatch.setattr(kanban, "get_session", provider)
    monkeypatch.setattr("distr.core.kanban.ticket_work_thread.ensure_ticket_work_thread", lambda _: chat.id)
    monkeypatch.setattr("distr.core.kanban.ticket_cli_memory.enrich_kanban_ticket_cli_instruction",
                        lambda *_args, **kwargs: kwargs["base_instruction"])
    monkeypatch.setattr("distr.core.planning.prerequisites.require_plan_prerequisites", lambda *_args, **_: None)
    monkeypatch.setattr("distr.core.orchestrator_routing.resolve_execution_route", lambda **_: SimpleNamespace(
        to_route_dict=lambda: {"backend": "pi", "model_provider": "fixture-provider", "model": "fixture-model"},
    ))
    monkeypatch.setattr("distr.core.qualification.ProviderCertificationStore", lambda: SimpleNamespace(
        blocking_unavailable=lambda *args: SimpleNamespace(status=CertificationStatus.UNAVAILABLE),
    ))

    worker_calls = []

    async def no_worker(*_args, **_kwargs):
        worker_calls.append(True)
        return BackendTaskResult(False, "pi", "fixture", error="Unexpected launch.")

    monkeypatch.setattr("distr.core.project_cli_backends.registry.run_project_task", no_worker)
    app = FastAPI()
    app.include_router(kanban.create_routes())
    with TestClient(app) as client:
        response = client.post(f"/tickets/tickets/{ticket.id}/send-to-cli", json={
            "instruction": "Fixture", **request_options,
        })

    assert response.status_code == expected_status, response.text
    assert worker_calls == []
    assert expected_detail in response.json()["detail"]
    with provider() as check:
        assert check.query(AutoWorkflowRun).count() == 0
        assert check.query(ProjectExecutionSession).count() == 0
    assert _lane_of(session, ticket) == "Backlog"


@pytest.mark.parametrize(("lane_name", "workflow_status", "archived", "detail"), [
    ("Backlog", "completed", False, "The previous execution is marked completed. Review its result before retrying."),
    ("Backlog", "failed", False, "The previous execution is marked failed. Review its result before retrying."),
    ("Backlog", "cancelled", False, "The previous execution is marked cancelled. Review its result before retrying."),
    ("Complete", "completed", False, "The ticket is closed, deprecated or archived."),
    ("Backlog", None, True, "The ticket is closed, deprecated or archived."),
])
def test_direct_cli_explains_dispatch_blocker_without_moving_ticket(db, monkeypatch, lane_name, workflow_status, archived, detail):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from distr.core.db.projects import Project
    from distr.core.db.workflow import AutoWorkflowRun
    from distr.gui.web.routes import kanban

    session, provider, _published = db
    session.add(Project(id=7, name="Pizza House", folder_location="/tmp"))
    board, lanes = _board(session)
    board.archived = archived
    _, ticket = _thread(session, lanes[lane_name], workflow_status=workflow_status)
    monkeypatch.setattr(kanban, "get_session", provider)
    monkeypatch.setattr("distr.core.planning.prerequisites.require_plan_prerequisites", lambda *_args, **_: None)
    monkeypatch.setattr("distr.core.orchestrator_routing.resolve_execution_route",
                        lambda **_: pytest.fail("Closed tickets must stop before route selection."))
    monkeypatch.setattr("distr.core.kanban.ticket_work_thread.start_ticket_run_time",
                        lambda _: pytest.fail("Closed tickets must not start a timer."))

    app = FastAPI()
    app.include_router(kanban.create_routes())
    with TestClient(app) as client:
        response = client.post(f"/tickets/tickets/{ticket.id}/send-to-cli", json={"instruction": "Fixture"})

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == detail
    assert _lane_of(session, ticket) == lane_name
    with provider() as check:
        assert check.query(AutoWorkflowRun).count() == 0
        assert check.query(KanbanTicketLaneHistory).count() == 0


def test_direct_cli_rejects_a_fourth_ticket_before_reserving_a_run(db, monkeypatch):
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from distr.core.db.projects import Project
    from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun
    from distr.core.project_cli_backends.base import BackendTaskResult
    from distr.gui.web.routes import kanban

    session, provider, _published = db
    session.add(Project(id=7, name="Pizza House", folder_location="/tmp"))
    board, lanes = _board(session)
    _, requested = _thread(session, lanes["Backlog"])
    workflow = AutoWorkflow(name="Existing workload")
    session.add(workflow)
    session.flush()
    for status in ("running", "waiting", "running"):
        _, active = _thread(session, lanes["In Progress"])
        session.add(AutoWorkflowRun(
            workflow_id=workflow.id, ticket_id=active.id, board_id=board.id,
            status=status, started_at=utc_now_naive(),
        ))
    session.commit()

    monkeypatch.setattr(kanban, "get_session", provider)
    monkeypatch.setattr("distr.core.planning.prerequisites.require_plan_prerequisites", lambda *_args, **_: None)
    monkeypatch.setattr("distr.core.orchestrator_routing.resolve_execution_route", lambda **_: SimpleNamespace(
        to_route_dict=lambda: {"backend": "pi"},
    ))
    launches = []

    async def inspect_worker(*args, **kwargs):
        launches.append("worker")
        return BackendTaskResult(False, "pi", "fixture", error="Unexpected launch.")

    monkeypatch.setattr("distr.core.kanban.ticket_work_thread.ensure_ticket_work_thread",
                        lambda _: launches.append("thread"))
    monkeypatch.setattr("distr.core.kanban.ticket_work_thread.start_ticket_run_time",
                        lambda _: launches.append("timer"))
    monkeypatch.setattr("distr.core.project_cli_backends.registry.run_project_task", inspect_worker)

    app = FastAPI()
    app.include_router(kanban.create_routes())
    with TestClient(app) as client:
        response = client.post(f"/tickets/tickets/{requested.id}/send-to-cli", json={"instruction": "Fixture"})

    assert response.status_code == 409, response.text
    assert response.json()["reason_code"] == "ticket_capacity"
    assert not launches
    with provider() as check:
        assert check.query(AutoWorkflowRun).count() == 3
        assert check.query(AutoWorkflow).count() == 1
        assert check.query(KanbanTicketLaneHistory).filter_by(ticket_id=requested.id).count() == 0
        assert check.get(KanbanTicket, requested.id).lane_id == lanes["Backlog"].id


@pytest.mark.parametrize("request_options,expected_backend,expected_provider,expected_model,instruction,read_only", [
    ({"backend_id": "codex"}, "codex", "openai", "auto",
     "Implement the ticket. Keep production read-only.", False),
    ({"backend_id": "codex", "model": "gpt-5.4"}, "codex", "openai", "gpt-5.4",
     "Run the named tests in read-only mode. Do not edit files.", True),
    ({"model_provider": " Ollama ", "model": "ornith:9b"}, "pi", "ollama", "ornith:9b",
     "Run the named tests in read-only mode. Do not edit files.", True),
    ({}, "pi", "openrouter", "vendor/pi-model", "Implement the ticket.", False),
])
def test_direct_cli_preserves_requested_execution_route(
    db, monkeypatch, request_options, expected_backend, expected_provider, expected_model, instruction, read_only,
):
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from distr.core.db.projects import Project
    from distr.core.project_cli_backends.base import BackendTaskResult
    from distr.gui.web.routes import kanban

    session, provider, _published = db
    session.add(Project(id=7, name="Pizza House", folder_location="/tmp", coding_backend_model="pi-project-model"))
    _board_row, lanes = _board(session)
    chat, ticket = _thread(session, lanes["Backlog"],
                           context_notes='{"contract":{"defect":true,"visual":false,"high_risk":false,"read_only":false}}')
    monkeypatch.setattr(kanban, "get_session", provider)
    monkeypatch.setattr("distr.core.planning.prerequisites.require_plan_prerequisites", lambda *_args, **_: None)
    monkeypatch.setattr("distr.core.kanban.ticket_work_thread.ensure_ticket_work_thread", lambda _: chat.id)
    monkeypatch.setattr("distr.core.kanban.ticket_cli_memory.enrich_kanban_ticket_cli_instruction",
                        lambda *_args, **kwargs: kwargs["base_instruction"])
    monkeypatch.setattr("distr.core.orchestrator_routing.resolve_execution_route", lambda **_: SimpleNamespace(
        to_route_dict=lambda: {"backend": "pi", "model_provider": "openrouter", "model": "vendor/pi-model"},
    ))
    checked_routes = []

    def check_route(provider, model):
        checked_routes.append((provider, model))
        return ""

    monkeypatch.setattr("distr.core.orchestrator_routing.saved_project_execution_blocker", check_route)
    worker_args = []

    async def inspect_worker(*_args, **kwargs):
        worker_args.append(kwargs)
        return BackendTaskResult(True, expected_backend, "fixture", waits_for_human=True)

    monkeypatch.setattr("distr.core.project_cli_backends.registry.run_project_task", inspect_worker)
    app = FastAPI()
    app.include_router(kanban.create_routes())
    with TestClient(app) as client:
        response = client.post(f"/tickets/tickets/{ticket.id}/send-to-cli", json={
            "instruction": instruction, **request_options,
        })

    assert response.status_code == 200, response.text
    sent, = worker_args
    assert checked_routes == [(expected_provider, expected_model)]
    assert sent["backend_id_override"] == expected_backend
    assert sent["model_override"] == expected_model
    assert sent["adapter_options"]["model_provider"] == expected_provider
    assert sent["adapter_options"].get("read_only_expected", False) is read_only


@pytest.mark.parametrize("outcome", ["failed", "needs_approval", "handoff", "exception", "exception_after_start", "packet_conflict"])
def test_direct_cli_nonterminal_or_failed_outcome_does_not_advance_ticket(db, monkeypatch, outcome):
    import json
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from distr.core.db.kanban import ProjectExecutionSession
    from distr.core.db.projects import Project
    from distr.core.db.workflow import AutoWorkflowRun, AutoWorkflowStep
    from distr.core.kanban.validation import CanonicalPacketConflict
    from distr.core.project_cli_backends.base import BackendTaskResult
    from distr.gui.web.routes import kanban

    session, provider, _published = db
    session.add(Project(id=7, name="Pizza House", folder_location="/tmp"))
    _board_row, lanes = _board(session)
    chat, ticket = _thread(
        session, lanes["Backlog"],
        context_notes='{"contract":{"defect":true,"visual":false,"high_risk":false,"read_only":false}}',
    )
    chat_id, ticket_id = chat.id, ticket.id
    issue = "Waiting for owner approval." if outcome == "needs_approval" else "Worker could not start."

    async def refuse(*_args, **kwargs):
        assert kwargs["chat_id"] == chat_id
        if outcome == "handoff":
            return BackendTaskResult(True, "pi", "fixture", waits_for_human=True, execution_session_id=55)
        if outcome == "exception_after_start":
            with provider() as execution:
                execution.add(ProjectExecutionSession(
                    ticket_id=ticket_id, project_id=7, run_id=kwargs["run_id"],
                    route_type="project_cli", status="running",
                ))
                execution.commit()
        if outcome in {"exception", "exception_after_start"}:
            raise RuntimeError(issue)
        if outcome == "packet_conflict":
            raise CanonicalPacketConflict(issue)
        return BackendTaskResult(
            False, "pi", "fixture", output=issue if outcome == "needs_approval" else "",
            error=issue if outcome == "failed" else "", waits_for_human=outcome == "needs_approval",
        )

    monkeypatch.setattr(kanban, "get_session", provider)
    monkeypatch.setattr("distr.core.kanban.ticket_work_thread.ensure_ticket_work_thread", lambda _: chat_id)
    monkeypatch.setattr("distr.core.kanban.ticket_work_thread.start_ticket_run_time",
                        lambda _: pytest.fail("The route started a timer before the worker."))
    monkeypatch.setattr("distr.core.kanban.ticket_cli_memory.enrich_kanban_ticket_cli_instruction",
                        lambda *_args, **kwargs: kwargs["base_instruction"])
    monkeypatch.setattr("distr.core.planning.prerequisites.require_plan_prerequisites", lambda *_args, **_: None)
    monkeypatch.setattr("distr.core.orchestrator_routing.resolve_execution_route",
                        lambda **_: SimpleNamespace(to_route_dict=lambda: {"backend": "pi"}))
    monkeypatch.setattr("distr.core.project_cli_backends.registry.run_project_task", refuse)

    app = FastAPI()
    app.include_router(kanban.create_routes())
    with TestClient(app) as client:
        response = client.post(f"/tickets/tickets/{ticket_id}/send-to-cli", json={"instruction": "Fixture"})

    expected_http = {"exception": 500, "exception_after_start": 500, "packet_conflict": 409}
    assert response.status_code == expected_http.get(outcome, 200)
    payload = response.json()
    assert payload["success"] is (outcome == "handoff")
    expected_status = {"needs_approval": "needs_input", "handoff": "needs_input", "packet_conflict": "blocked"}
    assert payload["status"] == expected_status.get(outcome, "failed")
    if outcome == "handoff":
        assert "waiting for the backend handoff" in payload["message"]
        assert payload["error"] == ""
        assert payload["execution_session_id"] == 55
    else:
        assert payload["error"] == payload["message"] == issue
        assert payload.get("execution_session_id") is None
    with provider() as check:
        run = check.get(AutoWorkflowRun, payload["run_id"])
        step = check.get(AutoWorkflowStep, run.current_step_id)
        if outcome in {"handoff", "exception_after_start"}:
            assert run.status == step.status == "running"
            assert run.completed_at is None
        else:
            expected = {"needs_approval": "cancelled", "packet_conflict": "blocked"}.get(outcome, "failed")
            assert run.status == step.status == expected
            assert run.completed_at is not None
            assert json.loads(run.run_data)["terminal_warning"] == issue
    assert _lane_of(session, ticket) == "Backlog"
    assert session.query(KanbanTicketLaneHistory).count() == 0


@pytest.mark.parametrize(("browser_request", "qa_blocker"), [
    (True, ""),
    (False, ""),
    (True, "G1: Implementation close-out requires a canonical evidence packet."),
])
def test_direct_cli_tracks_one_worker_from_backlog_to_qa(db, monkeypatch, browser_request, qa_blocker):
    import json
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from distr.core.db.kanban import ProjectExecutionSession
    from distr.core.db.projects import Project
    from distr.core.db.workflow import AutoWorkflowRun, DevelopmentTimeEntry
    from distr.core.kanban import project_execution
    from distr.core.project_cli_backends import registry
    from distr.core.project_cli_backends.base import BackendTaskResult, ProjectTask
    from distr.core.workflow import development_control, development_harness
    from distr.gui.web.routes import kanban

    session, provider, _published = db
    session.add(Project(id=7, name="Pizza House", folder_location="/tmp"))
    _board_row, lanes = _board(session)
    chat, ticket = _thread(
        session, lanes["Backlog"],
        context_notes='{"contract":{"defect":true,"visual":false,"high_risk":false,"read_only":false}}',
    )
    chat_id, ticket_id = chat.id, ticket.id
    now = utc_now_naive()
    monkeypatch.setattr("distr.core.db.get_session", provider)
    monkeypatch.setattr(kanban, "get_session", provider)
    monkeypatch.setattr(project_execution, "get_session", provider)
    monkeypatch.setattr(project_execution, "ensure_project_execution_tables", lambda: None)
    monkeypatch.setattr(project_execution, "_record_ticket_outcome", lambda *_: None)
    monkeypatch.setattr(project_execution, "utc_now_naive", lambda: now)
    monkeypatch.setattr(development_control, "utc_now_naive", lambda: now)
    monkeypatch.setattr("distr.core.kanban.lane_history.utc_now_naive", lambda: now)
    monkeypatch.setattr(development_harness, "development_execution_active", lambda _: False)
    monkeypatch.setattr("distr.core.kanban.ticket_work_thread.ensure_ticket_work_thread", lambda _: chat_id)
    monkeypatch.setattr("distr.core.kanban.ticket_cli_memory.enrich_kanban_ticket_cli_instruction",
                        lambda *_args, **kwargs: kwargs["base_instruction"])
    monkeypatch.setattr("distr.core.kanban.canonical_launch.capture_canonical_launch",
                        lambda *_: {"file": "launch.json", "sha256": "fixture"})
    monkeypatch.setattr("distr.core.kanban.canonical_packet.initialize_packet", lambda *_: None)
    monkeypatch.setattr("distr.core.kanban.canonical_packet.finish_packet", lambda *_: None)
    monkeypatch.setattr("distr.core.planning.prerequisites.require_plan_prerequisites", lambda *_args, **_: None)
    monkeypatch.setattr("distr.core.orchestrator_routing.resolve_execution_route",
                        lambda **_: SimpleNamespace(to_route_dict=lambda: {"backend": "pi"}))
    monkeypatch.setattr("distr.core.orchestrator.resolve_board_id_for_ticket", lambda _: None)
    monkeypatch.setattr("distr.core.orchestration_events.emit_orchestration_event", lambda **_: None)
    monkeypatch.setattr("distr.core.initiative.job_progress.report", lambda *_args, **_: None)
    monkeypatch.setattr("distr.gui.web.workflow_events.increment_workflow_updated", lambda: None)
    if qa_blocker:
        monkeypatch.setattr("distr.core.kanban.validation.require_validation_lane", require_validation_lane)
        monkeypatch.setattr("distr.core.kanban.validation.inspect_ticket_validation", lambda *_args, **_: None)

    async def simulate_worker(project, instruction, **dispatch):
        nonlocal now
        scope = {key: dispatch[key] for key in ("ticket_id", "workflow_id", "run_id", "step_id", "origin")}
        assert dispatch["chat_id"] == chat_id
        execution_id = project_execution.create_execution_session(
            project_id=project.id, route_backend="pi",
            input_packet={"chat_id": chat_id, "board_id": _board_row.id}, **scope,
        )
        with provider() as check:
            now = check.get(ProjectExecutionSession, execution_id).started_at
            assert check.get(KanbanTicket, ticket_id).lane_id == lanes["Backlog"].id
            assert check.query(DevelopmentWorkItem).filter_by(chat_id=chat_id).one().time_started_at is None

        now += timedelta(seconds=1)
        assert project_execution.append_execution_event(execution_id, "executor_start", status="running")
        task = ProjectTask(
            project_id=project.id, project_name=project.name, folder=project.folder_location,
            chat_id=chat_id, instruction=instruction, execution_session_id=execution_id, **scope,
        )
        task.canonical_launch = True
        task.chat_id = chat_id + 1000
        monkeypatch.setattr("distr.core.kanban.ticket_work_thread.start_ticket_run_time", lambda _: True)
        assert not registry._confirm_ticket_execution_started(task, SimpleNamespace(returncode=None))
        with provider() as check:
            assert check.get(KanbanTicket, ticket_id).lane_id == lanes["Backlog"].id
            assert check.query(DevelopmentWorkItem).filter_by(chat_id=chat_id).one().time_started_at is None
        task.chat_id = chat_id
        assert registry._confirm_ticket_execution_started(task, SimpleNamespace(returncode=None))
        with provider() as check:
            assert check.get(KanbanTicket, ticket_id).lane_id == lanes["In Progress"].id
            assert check.query(DevelopmentWorkItem).filter_by(chat_id=chat_id).one().time_started_at == now

        now += timedelta(seconds=4)
        project_execution.complete_execution_session(execution_id, success=True)
        return BackendTaskResult(True, "pi", "fixture", execution_session_id=execution_id)

    monkeypatch.setattr(registry, "run_project_task", simulate_worker)
    app = FastAPI()
    app.include_router(kanban.create_routes())
    headers = {"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "cors"}
    with TestClient(app) as client:
        response = client.post(f"/tickets/tickets/{ticket_id}/send-to-cli", json={"instruction": "Fixture"},
                               headers=headers if browser_request else {})
    payload = response.json()
    if qa_blocker:
        assert response.status_code == 409, response.text
        assert not payload["success"] and payload["status"] == "blocked"
        assert payload["execution_success"]
        assert qa_blocker in payload["detail"]
    else:
        assert response.status_code == 200, response.text
        assert payload["success"] and payload["status"] == "completed"

    with provider() as check:
        execution = check.get(ProjectExecutionSession, payload["execution_session_id"])
        run = check.get(AutoWorkflowRun, payload["run_id"])
        item = check.query(DevelopmentWorkItem).filter_by(chat_id=chat_id).one()
        entry = check.query(DevelopmentTimeEntry).filter_by(chat_id=chat_id).one()
        transitions = check.query(KanbanTicketLaneHistory).filter_by(ticket_id=ticket_id).order_by(
            KanbanTicketLaneHistory.id,
        ).all()
        expected_transitions = [("Backlog", "In Progress")]
        if not qa_blocker:
            expected_transitions.append(("In Progress", "QA"))
        assert [(row.from_lane, row.to_lane) for row in transitions] == expected_transitions
        assert execution.started_at <= transitions[0].created_at <= execution.completed_at
        assert entry.started_at <= transitions[0].created_at <= entry.ended_at == execution.completed_at
        assert execution.completed_at == run.completed_at
        assert execution.status == run.status == "completed"
        assert bool(json.loads(run.run_data).get("board_user_request")) is browser_request
        assert item.time_paused and item.time_started_at is None and item.time_accumulated_seconds == 4
        assert check.get(KanbanTicket, ticket_id).lane_id == lanes["In Progress" if qa_blocker else "QA"].id


@pytest.mark.parametrize(
    ("project_state", "detail"),
    [
        ("missing", "Linked project #7 no longer exists. Relink the ticket or its board to an existing project."),
        ("removed", "Linked project #7 has been removed from active work. Restore or relink the project before dispatch."),
        ("no_folder", "Project has no folder location set"),
    ],
)
def test_cli_preview_and_dispatch_explain_unavailable_project(db, monkeypatch, project_state, detail):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from distr.core.db.projects import Project
    from distr.core.db.workflow import AutoWorkflowRun
    from distr.gui.web.routes import kanban

    session, provider, _published = db
    if project_state != "missing":
        session.add(Project(
            id=7, name="Pizza House",
            folder_location="/tmp" if project_state == "removed" else None,
            deleted_at=utc_now_naive() if project_state == "removed" else None,
        ))
    _board_row, lanes = _board(session)
    _chat, ticket = _thread(session, lanes["Backlog"])
    monkeypatch.setattr(kanban, "get_session", provider)
    monkeypatch.setattr("distr.core.planning.prerequisites.require_plan_prerequisites", lambda *_args, **_: None)
    monkeypatch.setattr(
        "distr.core.project_cli_backends.registry.run_project_task",
        lambda *_args, **_: pytest.fail("Unavailable projects cannot start workers."),
    )
    app = FastAPI()
    app.include_router(kanban.create_routes())
    with TestClient(app) as client:
        base = f"/tickets/tickets/{ticket.id}"
        for invoke in (
            lambda: client.get(base + "/cli-context", params={"preview": 1}),
            lambda: client.post(base + "/send-to-cli", json={"instruction": "Fixture"}),
        ):
            response = invoke()
            assert response.status_code == 400
            assert response.json()["detail"] == detail
    assert session.query(AutoWorkflowRun).count() == 0
    assert _lane_of(session, ticket) == "Backlog"


def test_shared_cli_pane_process_is_ambiguous():
    tabs = {"tabs": [
        {"tab_id": "thread-1", "process_id": "pty-1"},
        {"tab_id": "thread-2", "process_id": "pty-1"},
    ]}
    assert tracking.thread_for_cli_pane(7, "pty-1", _load_tabs=lambda _p: tabs) is None


@pytest.mark.parametrize("worker_event, scope", [
    ("turn_start", "linked"),
    ("turn.started", "linked"),
    ("native_worker_started", "linked"),
    ("native_worker_started", "audit"),
    ("turn_start", "different_board"),
    ("native_worker_started", "legacy_qa"),
    ("native_worker_started", "canonical_standalone"),
    ("native_worker_started", "canonical_standalone_audit"),
    ("native_worker_started", "canonical_workflow"),
    ("turn.started", "canonical_development_cli"),
    ("turn.started", "canonical_kanban_cli"),
])
def test_confirmed_worker_starts_timer_before_moving_ticket(db, monkeypatch, worker_event, scope):
    from distr.core.kanban import canonical_launch, canonical_packet, project_execution
    from distr.core.db.kanban import ProjectExecutionEvent, ProjectExecutionSession
    from distr.core.db.projects import Project

    session, provider, _published = db
    board, lanes = _board(session)
    canonical = scope.startswith("canonical_")
    kanban_cli = scope == "canonical_kanban_cli"
    cli = scope in {"canonical_development_cli", "canonical_kanban_cli"}
    audit = scope in {"audit", "canonical_standalone_audit"}
    source_lane = "QA" if canonical or scope == "legacy_qa" else "Backlog"
    chat, ticket = _thread(session, lanes[source_lane])
    monkeypatch.setattr(project_execution, "get_session", provider)
    monkeypatch.setattr(project_execution, "ensure_project_execution_tables", lambda: None)
    if canonical:
        session.add(Project(id=board.default_project_id, name="Customer project"))
        session.commit()
        monkeypatch.setattr(canonical_launch, "capture_canonical_launch", lambda *args: {"file": "launch.json"})
        monkeypatch.setattr(canonical_packet, "initialize_packet", lambda *args: None)

    session_id = project_execution.create_execution_session(
        project_id=board.default_project_id, ticket_id=ticket.id,
        route_type="native_turn" if canonical and not cli else "project_cli", route_backend="pi",
        run_id=32 if scope in {"canonical_workflow", "canonical_development_cli", "canonical_kanban_cli"} else None,
        origin="kanban_ticket" if kanban_cli else "development", input_packet={
            "chat_id": chat.id, "board_id": board.id + (scope == "different_board"), "turn_id": 29,
            "read_only_expected": audit,
            "work_mode": "audit" if audit else "implementation",
        },
    )
    assert _lane_of(session, ticket) == source_lane
    assert session.query(DevelopmentWorkItem).filter_by(chat_id=chat.id).one().time_paused
    assert project_execution.append_execution_event(session_id, "executor_start", status="running")
    assert _lane_of(session, ticket) == source_lane
    assert session.query(DevelopmentWorkItem).filter_by(chat_id=chat.id).one().time_paused

    assert project_execution.append_execution_event(session_id, worker_event, status="running")
    starts_ticket = scope in {"linked", "canonical_standalone", "canonical_workflow"} or cli
    assert _lane_of(session, ticket) == ("In Progress" if starts_ticket else source_lane)
    timer = session.query(DevelopmentWorkItem).filter_by(chat_id=chat.id).one()
    if scope == "different_board":
        assert timer.time_paused
        return
    assert not timer.time_paused
    if starts_ticket:
        move = session.query(KanbanTicketLaneHistory).filter_by(ticket_id=ticket.id).one()
        assert session.get(ProjectExecutionSession, session_id).started_at <= move.created_at
        assert timer.time_started_at <= move.created_at
    if scope == "canonical_workflow" or cli:
        assert ticket.workflow_status == "running"
    timer.time_paused = True
    session.commit()

    assert project_execution.append_execution_event(session_id, worker_event, status="running")
    session.expire_all()
    assert timer.time_paused
    assert session.query(ProjectExecutionEvent).filter_by(
        session_id=session_id, event_type="development_worker_started",
    ).count() == 1


def test_harness_finishes_lanes_only_for_delivered_work():
    from distr.core.workflow import development_harness

    source = inspect.getsource(development_harness._run_execution)
    assert "track_work_started(chat_id)" not in source
    assert (
        'if status == "completed" and success and not waiting and not audit_only and git_change_count:'
        in source
    )
    assert "track_work_finished(chat_id, started_at=lane_tracking_started_at)" in source


def test_cli_pane_websocket_hooks_only_pi_cli_enter():
    from distr.gui.web.routes.development import terminals

    source = inspect.getsource(terminals)
    assert 'if "\\r" in inp and getattr(sess, "purpose", "") == "pi_cli":' in source
