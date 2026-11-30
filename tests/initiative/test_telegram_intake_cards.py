"""Isolated callback/card regression checks. No live transport or ticket database."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine

from distr.core.initiative import outcome_flow as of
from distr.core.kanban import whatsapp_intake_approval as wi


OWNER = 984897897


@pytest.fixture
def card(monkeypatch, tmp_path):
    monkeypatch.setenv("DECISIONS_DB_DIR", str(tmp_path))
    engine = create_engine(f"sqlite:///{tmp_path / 'intake.db'}")
    monkeypatch.setattr(wi, "engine", engine)
    monkeypatch.setattr(wi, "_linked_scope_error", lambda payload: "")
    monkeypatch.setattr(of, "load_settings", lambda: {
        "initiative_level": "operate", "initiative_allow_telegram": True,
    })
    monkeypatch.setattr(of, "_intake_context", lambda token: {
        "client": "Client", "source": "whatsapp", "source_label": "WhatsApp", "summary": "Fix checkout",
    })
    manager = SimpleNamespace(telegram_user_id=OWNER, edit_telegram_message=Mock(return_value=True),
                              send_to_telegram=Mock(return_value=True))
    monkeypatch.setattr(of, "_telegram_manager", lambda: manager)
    pending = wi.stage_whatsapp_intake(
        intake_payload={"source": "whatsapp", "user_text": "Fix checkout"},
        classified_action="run_workflow", draft_text="Fix checkout",
    )
    decision = SimpleNamespace(ticket_id=42, workflow_run_id=52, diagnostics={"development_chat_id": 62},
                               status="workflow_started", response_text="Started the work.")
    ingest = Mock(return_value=decision)
    monkeypatch.setattr("distr.core.work_intake.get_work_intake_service", lambda: SimpleNamespace(ingest=ingest))
    monkeypatch.setattr(wi, "_mark_batch_snapshot", lambda *a: None)
    yield SimpleNamespace(token=pending["token"], pending=pending, manager=manager,
                          decision=decision, ingest=ingest)
    engine.dispose()


@pytest.mark.parametrize("action,status", [("yes", "created"), ("no", "discarded"), ("add", "awaiting_add")])
def test_intake_buttons_edit_tapped_card(card, action, status):
    result = of.handle_telegram_text(f"wi:{card.token}:{action}", chat_id=OWNER, telegram_message_id=19520)
    assert result["suppress"] is True
    assert result["edit_message_id"] == 19520
    details = card.manager.edit_telegram_message.call_args.kwargs
    assert details == {"message_id": 19520, "chat_id": OWNER, "reply_markup": {"inline_keyboard": []}}
    assert wi._row(card.token)["status"] == status
    if action == "add":
        assert "reply with the note" in result["text"]
    card.manager.send_to_telegram.assert_not_called()


@pytest.mark.parametrize("callback_message_id", [None, 19522])
def test_intake_receipt_edits_card_without_callback_message_id(card, monkeypatch, callback_message_id):
    monkeypatch.setattr("distr.core.utils.load_settings_from_db", lambda: {
        "initiative_level": "operate", "initiative_allow_telegram": True,
    })
    monkeypatch.setattr("distr.core.kanban.ticket_workflow_engagement._telegram_manager_from_app",
                        lambda: card.manager)

    def sent(body, *, reply_markup, interaction_token):
        assert interaction_token.startswith(of.OC_CARD_PREFIX)
        key = interaction_token.removeprefix(of.OC_CARD_PREFIX)
        assert of.get_flow(key)["kind"] == "intake"
        of.record_card_message(key, 19520, OWNER)
        return True

    card.manager.send_to_telegram.side_effect = sent
    assert wi.notify_telegram_approval(card.pending)
    card.manager.send_to_telegram.reset_mock()
    result = of.handle_telegram_text(f"wi:{card.token}:yes", chat_id=OWNER,
                                     telegram_message_id=callback_message_id)
    assert result["suppress"] and result["edit_message_id"] == (callback_message_id or 19520)
    assert card.manager.edit_telegram_message.call_args.kwargs["reply_markup"] == {"inline_keyboard": []}
    card.manager.send_to_telegram.assert_not_called()


@pytest.mark.parametrize("status", ["needs_info", "scope_rejected", "failed"])
def test_blocked_accept_is_honest_and_retryable(card, status):
    card.decision.ticket_id = card.decision.workflow_run_id = None
    card.decision.status = status
    card.decision.response_text = "Which project or board should run it?"
    result = of.handle_telegram_text(f"wi:{card.token}:yes", chat_id=OWNER, telegram_message_id=19520)
    assert result["action"] != "ready"
    assert result["text"] == card.decision.response_text
    assert result["suppress"]
    assert wi._row(card.token)["status"] == "pending"
    assert card.manager.edit_telegram_message.call_args.args == (card.decision.response_text,)
    assert card.manager.edit_telegram_message.call_args.kwargs["reply_markup"] == {"inline_keyboard": []}
    of.handle_telegram_text(f"wi:{card.token}:yes", chat_id=OWNER, telegram_message_id=19520)
    assert card.ingest.call_count == 2


def test_foreign_callback_cannot_mutate_intake(card):
    from distr.core.integrations.telegram.messages import TelegramMessagesMixin

    TelegramMessagesMixin._handle_telegram_message(card.manager, {"data": {
        "chat_id": OWNER, "from": {"id": 123}, "callback_data": f"wi:{card.token}:yes",
        "message_id": "foreign-callback", "telegram_message_id": 19520,
    }})
    assert wi._row(card.token)["status"] == "pending"
    card.ingest.assert_not_called()
    card.manager.edit_telegram_message.assert_not_called()
    assert "Only the paired owner" in card.manager.send_to_telegram.call_args.args[0]


@pytest.mark.parametrize("callback", ["ip:proposal:accept", "oc:flow:cancel"])
def test_other_flow_buttons_edit_card(card, monkeypatch, callback):
    monkeypatch.setattr(of, "decide_proposal", lambda *a, **kw: {"text": "Set aside."})
    monkeypatch.setattr(of, "_handle_flow_action", lambda *a, **kw: {"text": "Set aside."})
    result = of.handle_telegram_text(callback, chat_id=OWNER, telegram_message_id=19520)
    assert result["suppress"]
    assert card.manager.edit_telegram_message.call_args.kwargs["reply_markup"] == {"inline_keyboard": []}


def test_ticket_without_execution_does_not_claim_started(card):
    card.decision.workflow_run_id = None
    card.decision.diagnostics = {}
    card.decision.response_text = "Created ticket #42."
    result = of.handle_telegram_text(f"wi:{card.token}:yes", chat_id=OWNER, telegram_message_id=19520)
    assert "started it" not in result["text"]
    assert result["suppress"]


def test_pi_write_failure_edits_card(card, monkeypatch):
    from distr.core.initiative import pi_write_proposals as pw

    monkeypatch.setattr(pw, "decide", lambda *a, **kw: {"text": "Approved, but could not start."})
    monkeypatch.setattr(pw, "get", lambda *a: {"telegram_message_id": 19520, "telegram_chat_id": OWNER})
    monkeypatch.setattr("distr.core.incoming.telegram_updates._recipient_id", lambda value: OWNER)
    result = of.handle_telegram_text("pw:42:approve", chat_id=OWNER)
    assert result["suppress"] and result["edit_message_id"] == 19520
    assert card.manager.edit_telegram_message.call_args.kwargs["reply_markup"] == {"inline_keyboard": []}
