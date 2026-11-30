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
    ("native_worker_started", "canonical_workflow"),
])
def test_confirmed_worker_starts_timer_before_moving_ticket(db, monkeypatch, worker_event, scope):
    from distr.core.kanban import canonical_launch, canonical_packet, project_execution
    from distr.core.db.kanban import ProjectExecutionEvent, ProjectExecutionSession
    from distr.core.db.projects import Project

    session, provider, _published = db
    board, lanes = _board(session)
    canonical = scope == "canonical_workflow"
    source_lane = "QA" if canonical else "Backlog"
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
        route_type="native_turn" if canonical else "project_cli", route_backend="pi",
        run_id=32 if canonical else None,
        origin="development", input_packet={
            "chat_id": chat.id, "board_id": board.id + (scope == "different_board"), "turn_id": 29,
            "read_only_expected": scope == "audit",
            "work_mode": "audit" if scope == "audit" else "implementation",
        },
    )
    assert _lane_of(session, ticket) == source_lane
    assert session.query(DevelopmentWorkItem).filter_by(chat_id=chat.id).one().time_paused
    assert project_execution.append_execution_event(session_id, "executor_start", status="running")
    assert _lane_of(session, ticket) == source_lane
    assert session.query(DevelopmentWorkItem).filter_by(chat_id=chat.id).one().time_paused

    assert project_execution.append_execution_event(session_id, worker_event, status="running")
    starts_ticket = scope in {"linked", "canonical_workflow"}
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
    if canonical:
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
