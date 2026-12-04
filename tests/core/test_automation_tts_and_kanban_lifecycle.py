"""Regression tests for automation failure reporting, TTS humanization,
background project activation, and user-confirmed Complete lane + timer stop."""
from __future__ import annotations

import contextlib
from datetime import datetime, timedelta
from queue import Queue
from unittest.mock import Mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from distr.core import conversational_progress as cp
from distr.core import telegram_run_record as records
from distr.core.agent.services.llm.text_utils import spoken_result_summary
from distr.core.db import Base, Chat
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket, KanbanTicketLaneHistory
from distr.core.db.projects import Project
from distr.core.db.workflow import DevelopmentWorkItem
from distr.core.human_engagement import voice_friendly_text
from distr.core.integrations.telegram.remote_tts_delivery import remote_spoken_text


def _make_db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'test.db'}")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    def _session():
        return Session()

    return _session


def test_storefront_failure_summary_surfaces_real_cause_without_duplicate_boilerplate(monkeypatch):
    from distr.core import signals
    from distr.core.initiative import job_progress

    queue = Queue()
    monkeypatch.setattr(signals, "get_agent_event_queue", lambda: queue)
    monkeypatch.setattr(records, "_NOTICES", {})
    monkeypatch.setattr(records, "_CARD_CONTEXT", {})
    monkeypatch.setattr(records, "_run_context", lambda *a: (["run:230"], "Storefront Mailgun voucher failures", ""))
    monkeypatch.setattr("distr.core.workflow.run_control.record_stop_notice_receipt", Mock(return_value=True))
    job_progress.reset_for_tests()

    manager = Mock()
    now = [100.0]
    batch = records.TelegramRunRecord(manager, clock=lambda: now[0], schedule=lambda *args: None)

    def drain():
        while not queue.empty():
            event, payload = queue.get_nowait()
            assert event == "telegram_run_record"
            batch.update(**payload)
            batch.receipt(payload["key"], 901)
        now[0] += 6
        for key in batch.runs:
            batch.flush(key)

    report = (
        "I couldn't finish this one.\n"
        "Check Mailgun and send Mailshot alert didn't clear: Ticket and project preflight failed. "
        "Working directory not found: /Users/demo/.decisionsai/automations/storefront-mailgun"
    )
    records.record_run_update(run_id=230, event_type="workflow_run_failed", status="failed", summary=report)
    drain()
    # Second generic failure event with a stop receipt must not send a second message or overwrite with generic status text.
    records.record_run_update(
        run_id=230,
        event_type="failed",
        status="failed",
        summary="Workflow run finished with status: failed",
        stop_receipt_id="run-stop:run:230:0123456789abcdef0123456789abcdef",
    )
    drain()

    manager.send_to_telegram.assert_called_once()
    sent_text = manager.send_to_telegram.call_args.kwargs["text"]
    assert "Storefront Mailgun voucher failures:" in sent_text
    assert "preflight failed" in sent_text.lower()
    assert "working directory not found" in sent_text.lower()
    assert "I couldn't finish this one" not in sent_text
    assert "the work finished with status: failed" not in sent_text


def test_completed_automation_reply_and_remote_tts_skip_unverified_preamble_and_speak_final_outcome():
    raw_agent = (
        "I'm starting the scheduled database load, first checking that the virtualenv and working directory are intact.\n\n"
        "20% done. The environment is healthy, so I'm running the load now.\n\n"
        "100% done. The Storefront database refreshed cleanly and all six checks passed. No action needed."
    )
    reply = cp.conversational_development_reply(
        raw_agent,
        status="completed",
        success=True,
        change_expected=False,
        verification={
            "status": "skipped",
            "checks": [],
            "required": [],
            "missing": [],
            "skipped_reason": "No checks were required for this request, and no checks ran.",
        },
    )
    assert reply.startswith("100% done.")
    assert "Here's what the agent reported, which I haven't confirmed myself yet:" not in reply

    # Even if a legacy stored summary still carries the old unverified header, TTS strips it and speaks the real outcome.
    legacy_stored = (
        "100% done. Checks were skipped: no checks were required for this request, and no checks ran.\n\n"
        "Here's what the agent reported, which I haven't confirmed myself yet:\n" + raw_agent
    )
    summary = spoken_result_summary(legacy_stored, max_len=280)
    assert "Here's what the agent reported" not in summary
    assert "Checks were skipped" not in summary
    assert "I'm starting" not in summary
    assert "Storefront database refreshed cleanly" in summary

    notice = f"the IDE session finished Storefront. Result: {summary}."
    spoken = voice_friendly_text(notice)
    assert remote_spoken_text(notice, proactive=True) == spoken
    assert "Here's what the agent reported" not in spoken
    assert "Storefront database refreshed cleanly" in spoken


def test_background_project_auto_activation_switches_project_and_board(tmp_path, monkeypatch):
    from distr.core.project_routing import auto_activate_project_from_message

    get_session = _make_db(tmp_path)
    monkeypatch.setattr("distr.core.db.get_session", get_session)

    with get_session() as db:
        p1 = Project(name="DecisionsAI", folder_location=str(tmp_path / "dec"), in_use=True)
        p2 = Project(name="Storefront", folder_location=str(tmp_path / "mp"), additional_trigger_words='["store front"]', in_use=False)
        db.add_all([p1, p2])
        db.flush()
        b1 = KanbanBoard(name="DecisionsAI", source="database", default_project_id=p1.id, in_use=True)
        b2 = KanbanBoard(name="Storefront", source="database", default_project_id=p2.id, in_use=False)
        db.add_all([b1, b2])
        db.flush()
        p1.kanban_board_id = b1.id
        p2.kanban_board_id = b2.id
        chat = Chat(title="Main chat", input="hello")
        db.add(chat)
        db.commit()
        p1_id, p2_id, b1_id, b2_id, chat_id = p1.id, p2.id, b1.id, b2.id, chat.id

    # Vague message must not switch projects.
    assert auto_activate_project_from_message("hey how is it going today?", chat_id=chat_id) is None

    # Explicit project mention switches both Project.in_use and KanbanBoard.in_use.
    switched = auto_activate_project_from_message("Can you check the voucher retry on Storefront?", chat_id=chat_id)
    assert switched and switched["switched"] is True and switched["project_id"] == p2_id

    with get_session() as db:
        assert db.get(Project, p2_id).in_use is True
        assert db.get(Project, p1_id).in_use is False
        assert db.get(KanbanBoard, b2_id).in_use is True
        assert db.get(KanbanBoard, b1_id).in_use is False


def test_user_confirmed_complete_moves_ticket_and_stops_timer(tmp_path, monkeypatch):
    from distr.core.agent.tools.integrations.kanban_ticket import KanbanTicketTool

    get_session = _make_db(tmp_path)
    monkeypatch.setattr("distr.core.db.get_session", get_session)
    monkeypatch.setattr("distr.core.workflow.development_control.get_session", get_session)
    monkeypatch.setattr("distr.core.kanban.ticket_work_thread._session_provider", get_session, raising=False)
    monkeypatch.setattr("distr.core.workflow.development_control.clear_stale_execution_status", lambda *_a, **_k: None)

    with get_session() as db:
        proj = Project(name="Storefront", folder_location=str(tmp_path / "mp"), in_use=True)
        db.add(proj)
        db.flush()
        board = KanbanBoard(name="Storefront", source="database", default_project_id=proj.id, in_use=True)
        db.add(board)
        db.flush()
        l_prog = KanbanLane(board_id=board.id, name="In Progress", position=1)
        l_qa = KanbanLane(board_id=board.id, name="QA", position=2)
        l_done = KanbanLane(board_id=board.id, name="Complete", position=3)
        db.add_all([l_prog, l_qa, l_done])
        db.flush()
        thread = Chat(title="Fix voucher retry", project_id=proj.id, params='{"development": {"enabled": true}}')
        db.add(thread)
        db.flush()
        ticket = KanbanTicket(
            lane_id=l_qa.id,
            title="Fix voucher retry",
            linked_project_id=proj.id,
            source_chat_id=thread.id,
        )
        db.add(ticket)
        db.flush()
        item = DevelopmentWorkItem(
            chat_id=thread.id,
            project_id=proj.id,
            local_ticket_id=ticket.id,
            identity_key=f"ticket:{ticket.id}",
            source_type="prompt",
            time_started_at=datetime.utcnow() - timedelta(minutes=12),
            time_paused=False,
            time_accumulated_seconds=0,
        )
        db.add(item)
        db.commit()
        ticket_id, thread_id, done_lane_id = ticket.id, thread.id, l_done.id

    @contextlib.contextmanager
    def _tool_session():
        s = get_session()
        try:
            yield s
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    tool = KanbanTicketTool()
    monkeypatch.setattr(tool, "_get_session", _tool_session)
    monkeypatch.setattr(tool, "_publish_ticket_move", lambda *_a, **_k: None)

    # Autonomous move to Complete without explicit confirmation remains blocked.
    blocked = tool._action_move_ticket(ticket_id, "Complete")
    assert "Only you can move a QA ticket to Complete" in blocked

    # Explicit user confirmation moves to Complete, logs user_confirmed, and stops timer.
    result = tool._action_move_ticket(ticket_id, "Complete", user_confirmed_complete=True)
    assert "Complete" in result
    assert "stopped its timer" in result

    with get_session() as db:
        t = db.get(KanbanTicket, ticket_id)
        assert t.lane_id == done_lane_id
        item = db.query(DevelopmentWorkItem).filter_by(chat_id=thread_id).first()
        assert item.time_paused is True
        assert item.time_started_at is None
        assert int(item.time_accumulated_seconds or 0) >= 600
        hist = db.query(KanbanTicketLaneHistory).filter_by(ticket_id=ticket_id).order_by(KanbanTicketLaneHistory.id.desc()).first()
        assert hist is not None and hist.actor == "user_confirmed" and hist.to_lane == "Complete"
