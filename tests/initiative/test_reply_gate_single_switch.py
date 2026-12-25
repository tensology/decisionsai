"""One switch for client replies: Ask before messaging (plus set-aside/risk)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import distr.core.initiative.outcome_flow as of
from distr.core.initiative import attention
from distr.core.workflow import reply_delivery
from tests.initiative.test_initiative_phase4 import (  # noqa: F401  (pytest fixture)
    OWNER_CHAT,
    _audit,
    _ticket,
    env,
)

OPERATE_ASK_OFF = {
    "initiative_level": "operate",
    "initiative_allow_telegram": True,
    "initiative_scan_whatsapp": True,
    "initiative_scan_email": True,
    "initiative_ask_external_comms": False,
}
OPERATE_ASK_ON = {**OPERATE_ASK_OFF, "initiative_ask_external_comms": True}
ROUTINE_REPLY = "Hi Andy, that is sorted now."


def _wa_ticket(env, **extra) -> int:
    values = dict(
        source_provider="whatsapp",
        source_thread_id="27820000000@s.whatsapp.net",
        source_contact="Andy <27820000000@s.whatsapp.net>",
        source_external_id="wamid-1",
    )
    values.update(extra)
    return _ticket(env.factory, **values)


@pytest.fixture
def transport(env, monkeypatch):
    sent, gates = [], []

    def deliver(tid, body, envelope, adapter, workflow=None):
        sent.append({"ticket": tid, "body": body, "adapter": adapter})
        return {"delivered": True, "body": body}

    def gate(tool, channel, args, approval_id, summary, **kw):
        gates.append({"channel": channel, "approval_id": approval_id, "summary": summary})
        return None if approval_id == "approved-1" else {"approval_status": "pending", "approval_id": "a-1"}

    monkeypatch.setattr(reply_delivery, "_deliver_prepared", deliver)
    monkeypatch.setattr("distr.core.workflow.dev_approvals.gate", gate)
    monkeypatch.setattr(reply_delivery, "_prepare_mail_target", lambda *a, **k: None)
    monkeypatch.setitem(reply_delivery.ADAPTERS, "whatsapp", SimpleNamespace(name="whatsapp"))
    monkeypatch.setitem(reply_delivery.ADAPTERS, "email", SimpleNamespace(name="email"))
    return SimpleNamespace(sent=sent, gates=gates)


def _card_labels(sent):
    markup = sent[0]["reply_markup"] or {}
    return [b["text"] for row in markup.get("inline_keyboard", []) for b in row]


def test_operate_with_ask_off_sends_routine_reply_without_hold(env, transport):
    env.state.settings = dict(OPERATE_ASK_OFF)
    ticket_id = _wa_ticket(env)

    out = reply_delivery.deliver_ticket_reply(ticket_id, ROUTINE_REPLY)

    assert out["delivered"] is True
    assert len(transport.sent) == 1 and transport.sent[0]["ticket"] == ticket_id
    assert env.tg.sent == []
    assert transport.gates == []


def test_operate_with_ask_on_still_holds_the_exact_reply_in_telegram(env, transport):
    env.state.settings = dict(OPERATE_ASK_ON)
    ticket_id = _wa_ticket(env)

    out = reply_delivery.deliver_ticket_reply(ticket_id, ROUTINE_REPLY)

    assert out.get("pending_approval") is True and out.get("delivered") is not True
    assert transport.sent == []
    assert env.tg.sent, "ask-on should show the Telegram send card"
    assert "Send message to client" in _card_labels(env.tg.sent)


def test_ask_off_still_holds_a_promise_claim(env, transport):
    env.state.settings = dict(OPERATE_ASK_OFF)
    ticket_id = _wa_ticket(env)

    out = reply_delivery.deliver_ticket_reply(
        ticket_id, "I have deployed the fix, it is now live in production."
    )

    assert out.get("delivered") is not True
    assert transport.sent == []
    assert transport.gates and "claims work is live" in transport.gates[0]["summary"]


def test_ask_off_still_holds_completion_proof_hindrance(env, transport):
    env.state.settings = dict(OPERATE_ASK_OFF)
    ticket_id = _wa_ticket(env)

    out = reply_delivery.deliver_ticket_reply(
        ticket_id,
        ROUTINE_REPLY,
        completion_proof={"hindrance_score": 50, "primary_blocker": "tests failed"},
    )

    assert out.get("delivered") is not True
    assert transport.sent == []
    assert transport.gates and "tests failed" in transport.gates[0]["summary"]


def test_ask_off_still_holds_set_aside_client(env, transport):
    env.state.settings = dict(OPERATE_ASK_OFF)
    attention.ignore_client("Andy <27820000000@s.whatsapp.net>", label="Andy")
    ticket_id = _wa_ticket(env)

    out = reply_delivery.deliver_ticket_reply(ticket_id, ROUTINE_REPLY)

    assert out.get("pending_approval") is True and transport.sent == []
    assert env.tg.sent and "not to worry about Andy" in env.tg.sent[0]["text"]


def test_ask_off_own_posture_still_auto_sends(env, transport):
    env.state.settings = {
        "initiative_level": "own",
        "initiative_allow_telegram": True,
        "initiative_scan_whatsapp": True,
        "initiative_scan_email": True,
        "initiative_ask_external_comms": False,
    }
    ticket_id = _wa_ticket(env)

    out = reply_delivery.deliver_ticket_reply(ticket_id, ROUTINE_REPLY)

    assert out["delivered"] is True and len(transport.sent) == 1
    assert transport.gates == []
