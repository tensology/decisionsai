from __future__ import annotations

import contextlib
import inspect
import json
from datetime import timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from distr.core.db import Base, Chat
from distr.core.db.kanban import ProjectExecutionSession
from distr.core.db.projects import Project
from distr.core.db.time import utc_now_naive
from distr.core.db.workflow import AutoWorkflow, DevelopmentWorkItem
from distr.core.workflow import development_control as control


@pytest.fixture()
def development_db(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'development-control.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    @contextlib.contextmanager
    def get_session():
        session = factory()
        try:
            yield session
        finally:
            session.close()

    monkeypatch.setattr(control, "get_session", get_session)
    monkeypatch.setattr("distr.core.incoming.media.get_session", get_session)
    monkeypatch.setattr("distr.core.planning.prerequisites.get_session", get_session)
    with get_session() as db:
        project_root = tmp_path / "project"
        project_root.mkdir()
        project = Project(name="Decisions", folder_location=str(project_root))
        db.add(project)
        db.flush()
        chat = Chat(
            title="Build control plane",
            project_id=project.id,
            params=json.dumps({"development": {"ticket_id": None}}),
            route_mode="auto",
            execution_profile="code",
            autonomy_level="full",
        )
        db.add(chat)
        db.flush()
        db.add(DevelopmentWorkItem(
            chat_id=chat.id,
            identity_key=f"thread:{chat.id}",
            workflow_id=None,
            project_id=project.id,
        ))
        db.commit()
        return {"session": get_session, "chat_id": chat.id, "project_id": project.id, "project_root": project_root}


def test_command_queue_is_ordered_editable_and_cancellable(development_db):
    first = control.enqueue_command(development_db["chat_id"], "Keep the existing navigation", source="web")
    second = control.enqueue_command(development_db["chat_id"], "Add browser evidence", source="telegram", source_ref="tg-42")

    assert [item["id"] for item in control.list_commands(development_db["chat_id"])] == [first["id"], second["id"]]
    assert second["source"] == "telegram"
    assert second["source_ref"] == "tg-42"

    edited = control.update_command(first["id"], content="Keep the existing navigation and spacing")
    cancelled = control.update_command(second["id"], cancel=True)
    assert edited["content"].endswith("and spacing")
    assert cancelled["status"] == "cancelled"
    assert [item["id"] for item in control.list_commands(development_db["chat_id"], include_terminal=False)] == [first["id"]]


def test_command_dispatch_steers_the_active_native_turn_without_a_workflow(development_db, monkeypatch):
    command = control.enqueue_command(development_db["chat_id"], "Re-run the mobile test")
    monkeypatch.setattr(
        "distr.core.turn_runtime.steer_active_turn",
        lambda chat_id, message: {
            "accepted": True,
            "method": "native_turn_steering",
            "runtime_id": "native",
            "event_id": "cte-steer",
        },
    )
    result = control.dispatch_command(command["id"])

    assert result["dispatched"] is True
    assert result["command"]["workflow_id"] is None
    assert result["command"]["run_id"] is None
    assert result["command"]["status"] == "delivered"
    assert result["command"]["metadata"]["delivery"]["method"] == "native_turn_steering"
    assert "apply_run_harness_steer" not in inspect.getsource(control.dispatch_command)


def test_exact_steering_receipt_replays_without_reaching_a_replacement_turn(development_db, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient
    from distr.core import chat_turns
    from distr.core.db import ChatTurnEvent
    from distr.core.turn_runtime import CancellationToken, SteeringChannel
    from distr.core.turn_runtime import service
    from distr.gui.web.routes.development.threads import register_routes

    session = development_db["session"]
    chat_id, project_id = development_db["chat_id"], development_db["project_id"]
    monkeypatch.setattr(chat_turns, "get_session", session)
    with session() as db:
        root = db.get(Chat, chat_id)
        first = Chat(parent_id=chat_id, input="Review delivery")
        second = Chat(parent_id=chat_id, input="Check the handoff")
        db.add_all((first, second))
        db.flush()
        first_id, second_id = first.id, second.id
        root.params = json.dumps({"development": {"execution": {"runtime_id": "native", "turn_id": first_id}}})
        db.commit()
    channel = SteeringChannel()
    monkeypatch.setitem(service._active_turns, chat_id, service._ActiveTurn(CancellationToken(), channel, "native", first_id))
    submission = "a" * 32
    args = (chat_id, first_id, project_id, submission, "Keep the recorded receipt.")
    assert control.exact_steering_receipt(*args[:-1])["status"] == "missing"
    with pytest.raises(ValueError, match="thread changed"):
        control.steer_exact_turn(chat_id, first_id, project_id + 1, submission, args[-1])
    with ThreadPoolExecutor(max_workers=2) as executor:
        replies = list(executor.map(lambda _: control.steer_exact_turn(*args), range(2)))
    assert {reply["status"] for reply in replies} <= {"delivered", "dispatching"}
    assert [item.content for item in channel.drain()] == [args[-1]]
    with pytest.raises(ValueError, match="different steering request"):
        control.steer_exact_turn(*args[:-1], "Change the receipt.")

    replacement = SteeringChannel()
    monkeypatch.setitem(service._active_turns, chat_id, service._ActiveTurn(CancellationToken(), replacement, "native", second_id))
    assert control.steer_exact_turn(*args)["status"] == "delivered"
    receipt = control.exact_steering_receipt(*args[:-1])
    assert receipt == {"chat_id": chat_id, "turn_id": first_id, "submission_id": submission, "status": "delivered",
                       "summary": "Accepted by the selected native Development turn."}
    app, router = FastAPI(), APIRouter()
    register_routes(router, None)
    app.include_router(router)
    client = TestClient(app)
    path = f"/workflows/studio/tasks/{chat_id}/execution/steer-exact"
    params = {"turn_id": first_id, "expected_project_id": project_id, "submission_id": submission}
    response = client.get(path, params=params)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert response.json() == receipt and args[-1] not in response.text
    assert client.get(path, params={**params, "turn_id": second_id}).status_code == 404
    assert client.get(path, params={**params, "submission_id": "invalid"}).status_code == 422
    with pytest.raises(LookupError, match="selected turn"):
        control.exact_steering_receipt(chat_id, second_id, project_id, submission)
    with pytest.raises(LookupError, match="selected project"):
        control.exact_steering_receipt(chat_id, first_id, project_id + 1, submission)
    with pytest.raises(ValueError, match="selected turn changed"):
        control.steer_exact_turn(chat_id, first_id, project_id, "b" * 32, "Old guidance")
    assert replacement.drain() == ()
    assert control.list_commands(chat_id, include_terminal=False) == []
    with session() as db:
        event, = db.query(ChatTurnEvent).filter_by(chat_id=chat_id, event_type="turn_steered").all()
        assert event.turn_id == first_id
        root = db.get(Chat, chat_id)
        root.params = json.dumps({"development": {"execution": {"runtime_id": "native", "turn_id": second_id}}})
        db.commit()

    calls = []
    def end_before_delivery(chat, guidance, *, expected_turn_id):
        calls.append(expected_turn_id)
        return {"accepted": False, "reason": "active_turn_changed"}

    monkeypatch.setattr("distr.core.turn_runtime.steer_active_turn", end_before_delivery)
    second_args = (chat_id, second_id, project_id, "b" * 32, "Keep the handoff.")
    assert control.steer_exact_turn(*second_args)["status"] == "failed"
    assert control.steer_exact_turn(*second_args)["status"] == "failed"
    assert calls == [second_id]
    assert control.list_commands(chat_id, include_terminal=False) == []


def test_command_stays_queued_when_no_native_turn_is_active(development_db, monkeypatch):
    command = control.enqueue_command(development_db["chat_id"], "Only steer this thread")
    monkeypatch.setattr(
        "distr.core.turn_runtime.steer_active_turn",
        lambda chat_id, message: {"accepted": False, "reason": "no_active_native_turn"},
    )
    result = control.dispatch_command(command["id"])

    assert result["dispatched"] is False
    assert result["reason"] == "no_active_native_turn"
    assert control.list_commands(development_db["chat_id"], include_terminal=False)[0]["id"] == command["id"]


def test_concurrent_steer_delivers_the_same_instruction_once(development_db, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    command = control.enqueue_command(development_db["chat_id"], "Keep the selected layout")
    entered, release = Event(), Event()
    delivered = []

    def steer(chat_id, message, **kwargs):
        delivered.append((chat_id, message))
        entered.set()
        assert release.wait(6)
        return {"accepted": True}

    monkeypatch.setattr("distr.core.turn_runtime.steer_active_turn", steer)
    with ThreadPoolExecutor(max_workers=2) as pool:
        original = pool.submit(control.dispatch_command, command["id"])
        assert entered.wait(5)
        try:
            contender = pool.submit(control.dispatch_command, command["id"])
            assert contender.result(timeout=3)["dispatched"] is False
        finally:
            release.set()
        assert original.result(timeout=5)["dispatched"] is True
    assert delivered == [(development_db["chat_id"], command["content"])]


def test_stale_steering_stays_queued_without_starving_the_new_turn(development_db, monkeypatch):
    chat_id = development_db["chat_id"]

    def select_turn(turn_id):
        with development_db["session"]() as db:
            root = db.get(Chat, chat_id)
            params = json.loads(root.params)
            params["development"]["execution"] = {"turn_id": turn_id}
            root.params = json.dumps(params)
            db.commit()

    calls = []

    def steer(_, message, *, expected_turn_id):
        calls.append((message, expected_turn_id))
        return {"accepted": expected_turn_id == 12}

    monkeypatch.setattr("distr.core.turn_runtime.steer_active_turn", steer)
    select_turn(11)
    original = control.enqueue_command(chat_id, "Guidance for the original turn")
    assert not control.dispatch_command(original["id"])["dispatched"]
    select_turn(12)
    next_command = control.enqueue_command(chat_id, "Guidance for the next turn")
    assert control.dispatch_command(original["id"])["reason"] == "active_turn_changed"
    assert control.dispatch_pending(chat_id)["artifacts"][0]["id"] == next_command["id"]
    assert control.list_commands_for_id(original["id"])["status"] == "queued"
    assert calls == [(original["content"], 11), (next_command["content"], 12)]


def test_native_guidance_for_an_old_project_cannot_reach_the_new_worker(development_db, monkeypatch):
    from distr.core.db.projects import Project

    chat_id = development_db["chat_id"]
    original = control.enqueue_command(chat_id, "Guidance for the original project")
    with development_db["session"]() as db:
        project = Project(name="New project")
        db.add(project)
        db.flush()
        project_id = project.id
        db.commit()
    control.update_thread_controls(chat_id, project_id=project_id)
    with development_db["session"]() as db:
        root = db.get(Chat, chat_id)
        params = json.loads(root.params)
        params["development"]["execution"] = {"turn_id": 12}
        root.params = json.dumps(params)
        db.commit()

    calls = []

    def steer(_, message, *, expected_turn_id):
        calls.append((message, expected_turn_id))
        return {"accepted": True}

    monkeypatch.setattr("distr.core.turn_runtime.steer_active_turn", steer)
    assert control.dispatch_command(original["id"])["reason"] == "scope_unverified"
    assert control.dispatch_pending(chat_id)["status"] == "idle"
    current = control.enqueue_command(chat_id, "Guidance for the current project")
    assert control.dispatch_pending(chat_id)["artifacts"][0]["id"] == current["id"]
    assert control.list_commands_for_id(original["id"])["status"] == "queued"
    assert calls == [(current["content"], 12)]


def test_thread_controls_archive_export_and_redacted_snapshot(development_db):
    with development_db["session"]() as db:
        workflow = AutoWorkflow(name="Implementation audit", workflow_type="manual")
        db.add(workflow)
        db.commit()
        workflow_id = workflow.id
    controls = control.update_thread_controls(
        development_db["chat_id"],
        pinned=True,
        permission_profile={"mode": "careful"},
        remote_continuation=True,
        workflow_id=workflow_id,
    )
    assert controls["pinned"] is True
    assert controls["permission_profile"] == {"mode": "careful"}
    assert controls["workflow_id"] == workflow_id
    with development_db["session"]() as db:
        item = db.query(DevelopmentWorkItem).filter_by(chat_id=development_db["chat_id"]).one()
        assert item.workflow_id == workflow_id

    control.enqueue_command(development_db["chat_id"], "Use token=sk-thismustberedacted and inspect /Users/paul/private/file")
    exported = control.thread_export(development_db["chat_id"])
    exported_text = json.dumps(exported)
    assert "sk-thismustberedacted" not in exported_text
    assert "/Users/paul/private/file" not in exported_text

    shared = control.create_shared_snapshot(development_db["chat_id"])
    assert control.get_shared_snapshot(shared["token"])["thread"]["id"] == development_db["chat_id"]
    assert control.get_shared_snapshot("wrong-token") is None

    assert control.archive_thread(development_db["chat_id"], archived=True)["archived"] is True
    assert control.archive_thread(development_db["chat_id"], archived=False)["archived"] is False


def test_completed_direct_turn_can_be_captured_as_project_local_skill(development_db):
    with development_db["session"]() as db:
        execution = ProjectExecutionSession(
            project_id=development_db["project_id"],
            route_type="native_turn",
            route_backend="kilocode",
            selected_model="kilo-auto/free",
            complexity="medium",
            status="completed",
            input_packet=json.dumps({"chat_id": development_db["chat_id"], "prompt": "Repair the menu"}),
            output_packet=json.dumps({
                "runtime_id": "native",
                "output": "Implemented the verified menu repair.",
                "evidence": {"verification": "passed", "token": "sk-secretvalue123"},
            }),
        )
        db.add(execution)
        db.commit()
        execution_session_id = execution.id

    result = control.capture_execution_skill(
        development_db["chat_id"],
        execution_session_id,
        name="Verified UI repair",
    )
    skill_path = development_db["project_root"] / ".decisions" / "skills" / "verified-ui-repair" / "SKILL.md"
    assert result["status"] == "created"
    assert skill_path.is_file()
    assert "Implemented the verified menu repair" in skill_path.read_text(encoding="utf-8")
    assert "sk-secretvalue123" not in skill_path.read_text(encoding="utf-8")


def test_non_completed_direct_turn_cannot_become_a_skill(development_db):
    with development_db["session"]() as db:
        execution = ProjectExecutionSession(
            project_id=development_db["project_id"],
            route_type="native_turn",
            route_backend="kilocode",
            status="failed",
            input_packet=json.dumps({"chat_id": development_db["chat_id"]}),
            output_packet="{}",
        )
        db.add(execution)
        db.commit()
        execution_session_id = execution.id

    with pytest.raises(ValueError, match="Only completed"):
        control.capture_execution_skill(development_db["chat_id"], execution_session_id)


def test_thread_owned_time_can_play_pause_reset_and_auto_pause(development_db):
    started = control.resume_thread_time(development_db["chat_id"])
    assert started["paused"] is False

    reset = control.reset_thread_time(development_db["chat_id"], seconds=95)
    assert reset["seconds"] == 95
    assert reset["paused"] is True
    assert reset["running"] is False
    assert any(entry["source"] in {"manual", "reset", "play"} for entry in reset.get("entries") or [])
    paused = control.pause_thread_time(development_db["chat_id"])
    assert paused["paused"] is True
    assert paused["seconds"] >= 95
    assert any(int(entry["seconds"]) >= 0 for entry in paused.get("entries") or [])

    control.resume_thread_time(development_db["chat_id"])
    with development_db["session"]() as db:
        item = db.query(DevelopmentWorkItem).filter_by(chat_id=development_db["chat_id"]).one()
        item.time_started_at = utc_now_naive() - timedelta(minutes=5)
        item.time_last_activity_at = utc_now_naive() - timedelta(minutes=5)
        response = Chat(
            parent_id=development_db["chat_id"],
            input="Please verify it",
            response="Verified.",
            modified_date=utc_now_naive() - timedelta(minutes=4),
        )
        db.add(response)
        db.commit()
    auto_paused = control.thread_time_state(development_db["chat_id"])
    assert auto_paused["paused"] is True
    assert 150 <= auto_paused["seconds"] <= 165
    assert any(entry["source"] == "auto_pause" for entry in auto_paused.get("entries") or [])
    assert any(int(entry.get("seconds") or 0) >= 0 for entry in auto_paused.get("entries") or [])
    assert all("started_at" in entry and "ended_at" in entry for entry in auto_paused.get("entries") or [])


def test_desktop_timer_handler_updates_the_real_thread_timer(development_db, monkeypatch):
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6 import QtWidgets
    from distr.gui.development_hot_corner import DevelopmentHotCornerPanel

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    panel = DevelopmentHotCornerPanel(enabled=False, pinned_project_ids=[],
                                      session_provider=development_db["session"])
    monkeypatch.setattr(panel, "_refresh_threads", lambda: None)
    chat_id = development_db["chat_id"]
    try:
        panel._update_thread_time(chat_id, "play")
        assert control.thread_time_state(chat_id)["running"] is True
        panel._update_thread_time(chat_id, "pause")
        assert control.thread_time_state(chat_id)["paused"] is True
        control.reset_thread_time(chat_id, seconds=95)
        panel._update_thread_time(chat_id, "reset")
        state = control.thread_time_state(chat_id)
        assert state["seconds"] == 0
        assert state["paused"] is True
    finally:
        panel.close()
        panel.deleteLater()
        app.processEvents()


def test_ticket_time_sync_rejects_runaway_totals(development_db):
    from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket

    with development_db["session"]() as db:
        item = db.query(DevelopmentWorkItem).filter_by(chat_id=development_db["chat_id"]).one()
        board = KanbanBoard(name="Time board")
        db.add(board)
        db.flush()
        lane = KanbanLane(board_id=board.id, name="Doing", position=0)
        db.add(lane)
        db.flush()
        ticket = KanbanTicket(title="Timed", lane_id=lane.id, time_spent="10m")
        db.add(ticket)
        db.flush()
        item.local_ticket_id = ticket.id
        db.commit()
        ticket_id = ticket.id
    control.reset_thread_time(development_db["chat_id"], seconds=control.MAX_TICKET_TIME_SYNC_SECONDS + 60)
    with development_db["session"]() as db:
        ticket = db.get(KanbanTicket, ticket_id)
        assert ticket.time_spent == "10m"


def test_clear_context_preserves_transcript(development_db):
    with development_db["session"]() as db:
        row = Chat(
            parent_id=development_db["chat_id"],
            input="Implement the board model",
            response="The board model is implemented.",
        )
        db.add(row)
        db.commit()
        transcript_id = row.id

    cleared = control.clear_thread_context(development_db["chat_id"])
    assert cleared["cleared"] is True
    with development_db["session"]() as db:
        root = db.get(Chat, development_db["chat_id"])
        transcript = db.get(Chat, transcript_id)
        checkpoint = json.loads(root.additional_context)["compact_checkpoint"]
        assert checkpoint["active"] is True
        assert transcript.input == "Implement the board model"
        assert transcript.response == "The board model is implemented."


def test_clear_context_rejects_an_active_direct_agent(development_db):
    with development_db["session"]() as db:
        root = db.get(Chat, development_db["chat_id"])
        params = json.loads(root.params)
        params["development"]["execution"] = {
            "job_id": "direct-1",
            "status": "running",
        }
        root.params = json.dumps(params)
        db.commit()

    with pytest.raises(ValueError, match="Stop the active agent"):
        control.clear_thread_context(development_db["chat_id"])


def test_development_fork_has_independent_ownership_and_does_not_copy_ticket_identity(development_db):
    source_id = development_db["chat_id"]

    result = control.fork_thread(source_id, title="Independent fork")

    assert result["source_chat_id"] == source_id
    assert result["id"] != source_id
    with development_db["session"]() as db:
        fork = db.get(Chat, result["id"])
        item = db.query(DevelopmentWorkItem).filter_by(chat_id=result["id"]).one()
        metadata = json.loads(fork.params)["development"]
        assert fork.title == "Independent fork"
        assert fork.project_id == development_db["project_id"]
        assert item.identity_key == f"chat:{result['id']}"
        assert item.local_ticket_id is None
        assert metadata["forked_from_chat_id"] == source_id
        assert "ticket_id" not in metadata


def test_development_delete_removes_the_owned_aggregate(development_db, monkeypatch):
    chat_id = development_db["chat_id"]
    monkeypatch.setattr(
        "distr.core.chat.remove_chat_transcript_audit_events",
        lambda _chat_id: 0,
    )

    result = control.delete_thread(chat_id)

    assert result["deleted"] is True
    with development_db["session"]() as db:
        assert db.get(Chat, chat_id) is None
        assert db.query(DevelopmentWorkItem).filter_by(chat_id=chat_id).first() is None


def test_delivered_command_does_not_starve_the_next_queued_instruction(development_db, monkeypatch):
    received = []
    def steer(chat_id, message):
        received.append(message)
        return {"accepted": True}
    monkeypatch.setattr("distr.core.turn_runtime.steer_active_turn", steer)
    chat_id = development_db["chat_id"]
    control.enqueue_command(chat_id, "First instruction")
    control.enqueue_command(chat_id, "Second instruction")
    assert control.dispatch_pending(chat_id)["status"] == "delivered"
    assert control.dispatch_pending(chat_id)["status"] == "delivered"
    assert control.dispatch_pending(chat_id)["status"] == "idle"
    assert received == ["First instruction", "Second instruction"]


def test_idle_thread_without_response_stops_accumulating_time(development_db, monkeypatch):
    now = utc_now_naive()
    monkeypatch.setattr(control, "utc_now_naive", lambda: now)
    monkeypatch.setattr("distr.core.workflow.development_harness.development_execution_active", lambda _: False)
    with development_db["session"]() as db:
        item = db.query(DevelopmentWorkItem).filter_by(chat_id=development_db["chat_id"]).one()
        item.time_paused = False
        item.time_started_at = now - timedelta(days=3)
        item.time_last_activity_at = item.time_started_at
        db.commit()
    result = control.thread_time_state(development_db["chat_id"])
    assert result["running"] is False
    assert result["seconds"] == 2
    assert control.thread_time_state(development_db["chat_id"])["seconds"] == 2


def _set_execution_status(session, chat_id: int, status: str) -> None:
    with session() as db:
        chat = db.get(Chat, chat_id)
        params = json.loads(chat.params)
        params.setdefault("development", {})["execution"] = {"status": status}
        chat.params = json.dumps(params)
        db.commit()


def _read_execution_status(session, chat_id: int) -> str:
    with session() as db:
        chat = db.get(Chat, chat_id)
        return str(
            json.loads(chat.params).get("development", {}).get("execution", {}).get("status") or ""
        )


def test_a_stale_running_status_is_cleared(development_db):
    chat_id = development_db["chat_id"]
    _set_execution_status(development_db["session"], chat_id, "running")

    assert control.clear_stale_execution_status(chat_id) is True

    assert _read_execution_status(development_db["session"], chat_id) == "stopped"


def test_a_live_run_keeps_its_status(development_db):
    from distr.core.db.workflow import AutoWorkflowRun

    chat_id = development_db["chat_id"]
    session = development_db["session"]
    _set_execution_status(session, chat_id, "running")
    with session() as db:
        workflow = AutoWorkflow(name="Ticket: standard (one session)", status="active")
        db.add(workflow)
        db.flush()
        db.add(AutoWorkflowRun(workflow_id=workflow.id, chat_id=chat_id, status="running"))
        db.commit()

    assert control.clear_stale_execution_status(chat_id) is False
    assert _read_execution_status(session, chat_id) == "running"


def test_an_idle_status_is_left_alone(development_db):
    chat_id = development_db["chat_id"]
    _set_execution_status(development_db["session"], chat_id, "completed")

    assert control.clear_stale_execution_status(chat_id) is False
    assert _read_execution_status(development_db["session"], chat_id) == "completed"


def test_stop_and_reset_timer_clears_the_spinner(development_db):
    chat_id = development_db["chat_id"]
    _set_execution_status(development_db["session"], chat_id, "running")

    control.reset_thread_time(chat_id)

    assert _read_execution_status(development_db["session"], chat_id) == "stopped"


def test_stop_timer_clears_the_spinner(development_db):
    chat_id = development_db["chat_id"]
    _set_execution_status(development_db["session"], chat_id, "waiting")

    control.pause_thread_time(chat_id)

    assert _read_execution_status(development_db["session"], chat_id) == "stopped"
