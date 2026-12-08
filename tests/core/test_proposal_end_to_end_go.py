"""Regression tests for proposal end-to-end start, source_context JSON preservation,
ticket go approval, and local desktop notifications."""

from __future__ import annotations

import json
from unittest.mock import patch

from distr.core.db import Chat, get_session
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
from distr.core.db.projects import Project
from distr.core.incoming.source_context import sync_ticket_source_context
from distr.core.tensology_notify import notify_thread_needs_attention
from distr.core.work_intake.service import (
    record_ui_ticket_request,
    ticket_execution_precondition_error,
    ticket_request_source,
)


def _make_project_board_ticket(db):
    project = Project(name="Storefront Test", folder_location="/tmp/storefront-test")
    db.add(project)
    db.flush()
    board = KanbanBoard(name="Storefront Test", source="database", default_project_id=project.id)
    db.add(board)
    db.flush()
    lane = KanbanLane(board_id=board.id, name="Backlog", position=0)
    db.add(lane)
    db.flush()
    chat = Chat(
        title="Check whether 40 mailing tubes fit the carton",
        project_id=project.id,
        params=json.dumps({
            "development": {"ticket_id": None, "source_type": "incoming_proposal"},
            "incoming_source_context": {
                "source": "whatsapp",
                "source_thread_id": "1203630000@g.us",
                "message_ids": ["msg-1"],
            },
        }),
    )
    db.add(chat)
    db.flush()
    ticket = KanbanTicket(
        lane_id=lane.id,
        title="Check whether 40 mailing tubes fit the carton",
        description="Review quote Q1442W",
        linked_project_id=project.id,
        source_chat_id=chat.id,
        source_provider="development",
        source_external_id="tensology:184",
    )
    db.add(ticket)
    db.commit()
    return project.id, chat.id, ticket.id


def test_sync_ticket_source_context_preserves_json_source_request(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_DB_PATH", str(tmp_path / "test.db"))
    from distr.core.db import init_db

    init_db()
    with get_session() as db:
        _, chat_id, ticket_id = _make_project_board_ticket(db)
        ticket = db.get(KanbanTicket, ticket_id)
        record_ui_ticket_request(ticket, "/workflows/studio/incoming/proposals/thread")
        db.commit()

    sync_ticket_source_context(chat_id)

    with get_session() as db:
        ticket = db.get(KanbanTicket, ticket_id)
        parsed = json.loads(ticket.context_notes)
        assert isinstance(parsed, dict)
        assert parsed["source_request"]["origin"] == "ui"
        assert "Original source references" in parsed["notes"]
        assert ticket_request_source(ticket)["origin"] == "ui"
        assert ticket_execution_precondition_error(db, ticket_id, chat_id=chat_id) is None


def test_notify_thread_needs_attention_calls_desktop_notification():
    with patch("distr.core.tensology_notify.show_desktop_notification") as mock_show:
        notify_thread_needs_attention(
            project_name="Storefront",
            thread_title="Check whether 40 mailing tubes fit",
            status="waiting",
            summary="25% done. Queued, waiting on the owner's go for ticket #475.",
            chat_id=4023,
        )
    mock_show.assert_called_once()
    heading, body = mock_show.call_args.args
    assert heading == "Waiting for input"
    assert "Storefront" in body
    assert "Check whether 40 mailing tubes fit" in body
    assert "waiting on the owner's go" in body


def test_whatsapp_503_not_connected_raises_preflight_not_unconfirmed():
    import pytest
    from distr.core.incoming.source_reply import ReplyPreflightError, send_reply

    target = {"channel": "whatsapp", "jid": "120363339060471282@g.us"}
    with patch(
        "distr.core.integrations.whatsapp.relay_client.send_message_via_relay",
        return_value={
            "success": False,
            "status_code": 503,
            "error": "WhatsApp relay not connected",
        },
    ):
        with pytest.raises(ReplyPreflightError, match="WhatsApp relay not connected"):
            send_reply(target, "Hello Jordan", "draft-1")


def test_completed_ticket_allows_authorized_followup_dispatch(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_DB_PATH", str(tmp_path / "test_followup.db"))
    from datetime import datetime, timezone
    from distr.core.db import init_db
    from distr.core.db.kanban import ProjectExecutionSession
    from distr.core.work_intake.service import authorize_direct_ticket_retry

    init_db()
    with get_session() as db:
        project_id, chat_id, ticket_id = _make_project_board_ticket(db)
        ticket = db.get(KanbanTicket, ticket_id)
        record_ui_ticket_request(ticket, "/workflows/studio/incoming/proposals/thread")
        session_row = ProjectExecutionSession(
            ticket_id=ticket_id,
            project_id=project_id,
            origin="development",
            status="completed",
            input_packet=json.dumps({"chat_id": chat_id}),
            completed_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )
        db.add(session_row)
        db.commit()
        session_id = session_row.id

    with get_session() as db:
        # Claim dispatch for the first completed session
        assert ticket_execution_precondition_error(
            db, ticket_id, claim=True, dispatch_owner=f"session:{session_id}", chat_id=chat_id
        ) is None
        db.commit()

        # Without allow_completed_followup, replacing a completed session is rejected
        import pytest
        with pytest.raises(ValueError):
            authorize_direct_ticket_retry(db, ticket_id, chat_id, project_id)

        # With allow_completed_followup=True, the follow-up turn is authorized to replace it
        owner = authorize_direct_ticket_retry(
            db, ticket_id, chat_id, project_id, allow_completed_followup=True
        )
        assert owner == f"session:{session_id}"


def test_client_signoff_detector():
    from distr.core.incoming.followups import is_client_signoff_message

    assert is_client_signoff_message({"evidence": [{"body": "Morning. Thank you the owner.", "direction": "inbound"}]}) is True
    assert is_client_signoff_message({"evidence": [{"body": "Thanks the owner, all sorted!", "direction": "inbound"}]}) is True
    assert is_client_signoff_message({"evidence": [{"body": "Thanks, can you also check Q1442W?", "direction": "inbound"}]}) is False
    assert is_client_signoff_message({"evidence": [{"body": "Yes please the owner.", "direction": "inbound"}]}) is False


def test_append_followup_amends_ticket_and_handles_client_signoff(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_DB_PATH", str(tmp_path / "test_signoff.db"))
    from distr.core.db import SourceReplyDraft, init_db
    from distr.core.db.kanban import KanbanTicketAuditEntry
    from distr.core.incoming.followups import append_followup

    init_db()
    with get_session() as db:
        project_id, chat_id, ticket_id = _make_project_board_ticket(db)
        ticket = db.get(KanbanTicket, ticket_id)
        record_ui_ticket_request(ticket, "/workflows/studio/incoming/proposals/thread")
        db.commit()

    # 1. Work follow-up amends ticket context_notes + audit entry
    followup_proposal = {
        "id": "tensology:185",
        "project_id": project_id,
        "title": "Re-quote Q1442W with smaller carton",
        "description": "Jordan confirmed re-quoting the last 8 tubes in a smaller carton.",
        "evidence": [{"body": "Yes please the owner.", "direction": "inbound", "sender_name": "Jordan"}],
    }
    cmd = append_followup(chat_id, followup_proposal, start_work=False)
    assert cmd.get("status") == "queued"

    with get_session() as db:
        ticket = db.get(KanbanTicket, ticket_id)
        parsed = json.loads(ticket.context_notes)
        assert any("Re-quote Q1442W" in line for line in parsed.get("followups", []))
        audits = db.query(KanbanTicketAuditEntry).filter_by(ticket_id=ticket_id, summary="client_followup_amended").all()
        assert len(audits) == 1
        # Simulate an outbound reply sent to Jordan
        db.add(SourceReplyDraft(
            id="draft-sent-1",
            chat_id=chat_id,
            status="sent",
            payload=json.dumps({"id": "draft-sent-1", "status": "sent", "response_id": 1}),
        ))
        db.commit()

    # 2. Pure client thank-you triggers signoff_pending (one-click confirmation card) without a coding turn
    signoff_proposal = {
        "id": "tensology:186",
        "project_id": project_id,
        "project_name": "Storefront",
        "title": "Thank you the owner",
        "description": "Thank you the owner!",
        "evidence": [{"body": "Thank you the owner!", "direction": "inbound", "sender_name": "Jordan"}],
    }
    with patch("distr.core.tensology_notify.show_desktop_notification") as mock_notify:
        res = append_followup(chat_id, signoff_proposal, start_work=True)
    assert res["status"] == "signoff_pending"
    assert res["ticket_id"] == ticket_id
    mock_notify.assert_called_once()

    with get_session() as db:
        chat = db.get(Chat, chat_id)
        signoff = json.loads(chat.params)["development"]["client_signoff"]
        assert signoff["pending"] is True
        assert signoff["sender"] == "Jordan"
        audits = db.query(KanbanTicketAuditEntry).filter_by(ticket_id=ticket_id, summary="client_signoff_received").all()
        assert len(audits) == 1


