"""Inbound approval simplification: Settings toggle, linked-batch bypass, allowlist editor."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest


def test_whatsapp_intake_gate_reads_setting_and_env_override(monkeypatch):
    from distr.core.kanban import whatsapp_intake_approval as wi

    monkeypatch.delenv("DECISIONSAI_WHATSAPP_INTAKE_APPROVAL", raising=False)
    monkeypatch.setattr("distr.core.settings.load_settings_from_db", lambda: {"whatsapp_intake_approval_enabled": False})
    assert wi.whatsapp_intake_approval_enabled() is False

    monkeypatch.setattr("distr.core.settings.load_settings_from_db", lambda: {"whatsapp_intake_approval_enabled": True})
    assert wi.whatsapp_intake_approval_enabled() is True

    monkeypatch.setenv("DECISIONSAI_WHATSAPP_INTAKE_APPROVAL", "0")
    assert wi.whatsapp_intake_approval_enabled() is False
    monkeypatch.setenv("DECISIONSAI_WHATSAPP_INTAKE_APPROVAL", "1")
    assert wi.whatsapp_intake_approval_enabled() is True


def test_linked_batch_is_routine_unless_money_or_risk(monkeypatch):
    from distr.core.kanban import whatsapp_intake_approval as wi

    monkeypatch.setattr(wi, "whatsapp_intake_approval_enabled", lambda: True)
    assert wi.linked_intake_needs_approval({"draft_text": "Ava: Checkout fails on mobile"}) is False
    assert wi.linked_intake_needs_approval({"draft_text": "Client: Please fix the payment bug urgently"}) is False
    assert wi.linked_intake_needs_approval({"draft_text": "Client: Drop the old orders table in production"}) is True
    assert wi.linked_intake_needs_approval({"draft_text": "Client: Please refund the R1,500 invoice"}) is True

    monkeypatch.setattr(wi, "whatsapp_intake_approval_enabled", lambda: False)
    assert wi.linked_intake_needs_approval({"draft_text": "Drop the production database"}) is False


def _linked_action():
    from distr.core.initiative.proposed_action import ProposedAction

    return ProposedAction(
        action_type="message_triage",
        description="Linked messages are ready.",
        draft="Client: Checkout fails on mobile",
        telegram_message="Linked WhatsApp batch needs review.",
        payload={"approval_flow": "linked_intake_create_execute", "source": "whatsapp"},
    )


def test_routine_linked_batch_executes_without_approval_card(monkeypatch):
    from distr.core.initiative.service import InitiativeService

    service = InitiativeService.__new__(InitiativeService)
    service._log_to_chat = MagicMock()
    executed, notified = [], []

    monkeypatch.setattr(
        "distr.core.kanban.whatsapp_intake_approval.stage_linked_whatsapp_batch",
        lambda payload: {"token": "tok1", "deduplicated": False, "draft_text": "Checkout fails",
                         "classified_reason": "linked", "text": "approval prompt"},
    )
    monkeypatch.setattr("distr.core.kanban.whatsapp_intake_approval.linked_intake_needs_approval", lambda pending: False)
    monkeypatch.setattr(
        "distr.core.kanban.whatsapp_intake_approval.execute_linked_intake",
        lambda pending: executed.append(pending["token"]) or {"text": "Created ticket #7 and started workflow run #3."},
    )
    monkeypatch.setattr(
        "distr.core.kanban.whatsapp_intake_approval.notify_telegram_approval",
        lambda pending: notified.append(pending) or True,
    )

    service._deliver_suggestion(_linked_action(), {})

    assert executed == ["tok1"]
    assert notified == []
    service._log_to_chat.assert_called_once_with("Created ticket #7 and started workflow run #3.", {})


def test_risky_linked_batch_still_asks_and_never_executes(monkeypatch):
    from distr.core.initiative.service import InitiativeService

    service = InitiativeService.__new__(InitiativeService)
    service._log_to_chat = MagicMock()
    notified = []

    monkeypatch.setattr(
        "distr.core.kanban.whatsapp_intake_approval.stage_linked_whatsapp_batch",
        lambda payload: {"token": "tok2", "deduplicated": False, "draft_text": "Drop the production table",
                         "classified_reason": "linked", "text": "approval prompt"},
    )
    monkeypatch.setattr("distr.core.kanban.whatsapp_intake_approval.linked_intake_needs_approval", lambda pending: True)
    monkeypatch.setattr(
        "distr.core.kanban.whatsapp_intake_approval.execute_linked_intake",
        lambda pending: (_ for _ in ()).throw(AssertionError("risky batch must not auto-execute")),
    )
    monkeypatch.setattr(
        "distr.core.kanban.whatsapp_intake_approval.notify_telegram_approval",
        lambda pending: notified.append(pending["token"]) or True,
    )

    service._deliver_suggestion(_linked_action(), {})

    assert notified == ["tok2"]
    service._log_to_chat.assert_called_once()


def test_auto_accept_allowlist_accepts_project_ids_and_names():
    from distr.core.incoming.proposals import auto_accept_skip_reason

    proposal = {"origin": "local", "project_id": 7, "project_name": "Some Client Co", "title": "Fix login"}
    assert auto_accept_skip_reason(proposal, {"incoming_proposals_auto_accept_projects": [7]}) == ""
    assert auto_accept_skip_reason(proposal, {"incoming_proposals_auto_accept_projects": ["Some Client Co"]}) == ""
    reason = auto_accept_skip_reason(proposal, {"incoming_proposals_auto_accept_projects": [8]})
    assert "not on the own-projects allowlist" in reason


def test_auto_accept_projects_endpoint_persists_allowlist():
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient
    from distr.core.db import Settings, get_session
    from distr.gui.web.routes.development.incoming import register_routes

    with get_session() as db:
        if db.query(Settings).first() is None:
            db.add(Settings())
            db.commit()
    app, router = FastAPI(), APIRouter()
    register_routes(router, None)
    app.include_router(router)
    client = TestClient(app)
    url = "/workflows/studio/incoming/proposals/auto-accept"

    response = client.put(url, json={"enabled": True, "projects": [7, "9", 7, ""]})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["auto_accept"] is True
    assert data["auto_accept_projects"] == [7, 9]

    with get_session() as db:
        settings = db.query(Settings).one()
        assert settings.incoming_proposals_auto_accept is True
        assert json.loads(settings.incoming_proposals_auto_accept_projects) == [7, 9]

    assert client.put(url, json={"enabled": True, "projects": "nope"}).status_code == 422
