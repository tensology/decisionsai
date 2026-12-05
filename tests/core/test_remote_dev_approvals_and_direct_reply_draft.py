"""Tests for Remote App dev_approvals proxy/listing/events and direct proposal reply auto-draft."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from distr.core.db import Chat, DevApprovalRequest, SourceReplyDraft, get_session
from distr.core.db.projects import Project
from distr.gui.web.routes import dev_approvals as dev_approvals_route
from distr.gui.web.security import INTERNAL_AUTH_HEADER, get_internal_api_token


def _make_client() -> TestClient:
    app = FastAPI()
    app.include_router(dev_approvals_route.router)
    return TestClient(app)


def _auth_headers(**extra: str) -> dict[str, str]:
    return {INTERNAL_AUTH_HEADER: get_internal_api_token(), **extra}


def test_dev_approvals_list_all_pending_and_signed_remote_relay_click(monkeypatch):
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        "distr.core.integrations.telegram.remote_chat_events.forward_topic_event",
        lambda topic, payload: events.append((topic, dict(payload))),
    )
    monkeypatch.setattr(dev_approvals_route, "_notify_dev_approval_request", lambda row: None)
    monkeypatch.setattr(dev_approvals_route, "_forget_dev_approval_notice", lambda rid: None)

    with get_session() as db:
        chat = Chat(title="Proposal Alpha Thread", response="")
        db.add(chat)
        db.commit()
        chat_id = chat.id

    client = _make_client()
    created = client.post(
        "/api/dev-approvals/request",
        headers=_auth_headers(),
        json={
            "tool": "files",
            "action": "overwrite",
            "args_hash": "hash_alpha_1",
            "chat_id": chat_id,
            "summary": "Overwrite deployment config",
            "details": {"path": "/tmp/config.yml"},
        },
    )
    assert created.status_code == 200
    rid = created.json()["request_id"]
    assert any(t == "approvals" and p.get("event") == "dev_approval_created" and p.get("request_id") == rid for t, p in events)

    # Listing without chat_id returns pending approvals across threads with chat_title.
    listed = client.get("/api/dev-approvals", headers=_auth_headers())
    assert listed.status_code == 200
    items = listed.json()["approvals"]
    match = next((item for item in items if item["request_id"] == rid), None)
    assert match is not None
    assert match["chat_title"] == "Proposal Alpha Thread"
    assert match["status"] == "pending"

    # Unauthenticated/script call or forged relay header MUST be rejected (403).
    assert client.post(f"/api/dev-approvals/{rid}/approve", headers=_auth_headers(), json={}).status_code == 403
    assert client.post(
        f"/api/dev-approvals/{rid}/approve",
        headers=_auth_headers(**{
            dev_approvals_route.USER_ACTION_HEADER: "click",
            dev_approvals_route.REMOTE_RELAY_HEADER: "forged-sig",
        }),
        json={},
    ).status_code == 403

    # Signature bound to a different path MUST be rejected (403).
    wrong_path_headers = dev_approvals_route.remote_relay_click_headers(f"/api/dev-approvals/{rid}/deny")
    assert client.post(
        f"/api/dev-approvals/{rid}/approve",
        headers=_auth_headers(**wrong_path_headers),
        json={},
    ).status_code == 403

    # Properly signed in-process remote relay click approves cleanly and emits update event.
    approve_path = f"/api/dev-approvals/{rid}/approve"
    good_headers = dev_approvals_route.remote_relay_click_headers(approve_path)
    approved = client.post(approve_path, headers=_auth_headers(**good_headers), json={})
    assert approved.status_code == 200
    assert approved.json()["status"] == "approved"
    assert any(
        t == "approvals" and p.get("event") == "dev_approval_updated" and p.get("request_id") == rid and p.get("status") == "approved"
        for t, p in events
    )

    # Once approved, default pending list no longer returns it.
    listed_after = client.get("/api/dev-approvals", headers=_auth_headers())
    assert listed_after.status_code == 200
    assert all(item["request_id"] != rid for item in listed_after.json()["approvals"])


def test_remote_api_relay_only_signs_dev_approval_decide_with_click(monkeypatch):
    from distr.core.integrations.telegram.remote_control import TelegramRemoteControlMixin

    captured: list[dict] = []
    sent_ws: list[dict] = []

    class DummyResp:
        status_code = 200
        headers = {"content-type": "application/json"}
        content = b'{"status":"approved"}'
        text = '{"status":"approved"}'

        def json(self):
            return {"status": "approved"}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured.append({"url": url, "headers": dict(headers or {}), "timeout": timeout})
        return DummyResp()

    class DummyRelay(TelegramRemoteControlMixin):
        def _send_websocket_message(self, payload):
            sent_ws.append(payload)

    monkeypatch.setattr("requests.post", fake_post)
    monkeypatch.setattr("distr.gui.web.server.get_unified_server", lambda: None)

    relay = DummyRelay()
    rid = "req_0123456789abcdef0123"
    # Without user_action == "click", NO signed relay header is attached.
    relay._dispatch_api_relay({
        "request_id": "r1",
        "data": {"method": "POST", "path": f"/api/dev-approvals/{rid}/approve", "body": {}},
    })
    assert dev_approvals_route.REMOTE_RELAY_HEADER not in captured[-1]["headers"]

    # With user_action == "click" on a valid decide path, signed relay headers + 30s timeout are attached.
    relay._dispatch_api_relay({
        "request_id": "r2",
        "data": {
            "method": "POST",
            "path": f"/api/dev-approvals/{rid}/approve",
            "body": {},
            "user_action": "click",
        },
    })
    assert captured[-1]["headers"].get(dev_approvals_route.USER_ACTION_HEADER) == "click"
    assert captured[-1]["headers"].get(dev_approvals_route.REMOTE_RELAY_HEADER) == (
        dev_approvals_route._sign_remote_relay(f"/api/dev-approvals/{rid}/approve")
    )
    assert captured[-1]["timeout"] == 30


def test_maybe_auto_draft_direct_reply_drafts_once_and_never_sends(monkeypatch):
    from distr.core.incoming import source_reply

    sent_calls: list[tuple] = []
    confirm_cards: list[tuple] = []
    topic_events: list[tuple[str, dict]] = []

    monkeypatch.setattr(source_reply, "send_reply", lambda *a, **k: sent_calls.append((a, k)))
    monkeypatch.setattr(source_reply, "_confirm_card", lambda chat_id, draft, proposal, source: confirm_cards.append((chat_id, draft["id"])))
    monkeypatch.setattr(
        "distr.core.integrations.telegram.remote_chat_events.forward_topic_event",
        lambda topic, payload: topic_events.append((topic, dict(payload))),
    )
    monkeypatch.setattr(
        source_reply,
        "resolve_target",
        lambda source: {
            "channel": "whatsapp",
            "jid": "27821234567@s.whatsapp.net",
            "label": "Client Jane",
            "recipient_names": ["Jane"],
            "source_message_ids": list(source.get("message_ids") or []),
        },
    )
    monkeypatch.setattr(
        source_reply,
        "generate_draft",
        lambda proposal, source, response, **kwargs: (
            "Hi Jane, I fixed the checkout rounding bug and verified it is working now.",
            {"provider": "test", "model": "fixture"},
        ),
    )

    proposal = {
        "source": "whatsapp",
        "source_thread_id": "27821234567@s.whatsapp.net",
        "participant": "Client Jane",
        "message_ids": ["wamid_101"],
        "title": "Fix checkout rounding bug",
        "summary": "Checkout total was off by 1 cent.",
        "latest_message": "Hey the owner, checkout is off by 1 cent.",
    }
    with get_session() as db:
        proj = Project(name="AutoDraft Test Project", folder_location="/tmp")
        db.add(proj)
        db.commit()
        proj_id = proj.id
        proposal["project_id"] = proj_id

        root = Chat(
            title="Fix checkout rounding bug",
            project_id=proj_id,
            params=json.dumps({"incoming_reply_context": proposal}),
        )
        db.add(root)
        db.commit()
        chat_id = root.id

        turn = Chat(
            parent_id=chat_id,
            title="Fix checkout rounding bug",
            input="Fix the checkout rounding bug.",
            response="100% done. I fixed the checkout rounding bug in totals.py and verified the tests pass.",
        )
        db.add(turn)
        db.commit()
        response_id = turn.id

    drafts = source_reply.maybe_auto_draft_direct_reply(chat_id, response_id)
    assert len(drafts) == 1
    draft = drafts[0]
    assert draft["status"] == "draft"
    assert "checkout rounding bug" in draft["text"]
    assert sent_calls == []
    assert confirm_cards == [(chat_id, draft["id"])]
    assert any(
        t == "source_replies" and p.get("event") == "source_reply_drafted" and p.get("draft_id") == draft["id"]
        for t, p in topic_events
    )

    # Persisted as draft (never sent) in DB.
    with get_session() as db:
        row = db.get(SourceReplyDraft, draft["id"])
        assert row is not None
        assert row.status == "draft"

    # Calling again is idempotent: no duplicate draft created.
    again = source_reply.maybe_auto_draft_direct_reply(chat_id, response_id)
    assert again == []
    assert sent_calls == []


def test_maybe_auto_draft_direct_reply_skips_non_proposal_threads():
    from distr.core.incoming import source_reply

    with get_session() as db:
        root = Chat(title="Normal thread", params=json.dumps({}))
        db.add(root)
        db.commit()
        chat_id = root.id
        turn = Chat(parent_id=chat_id, input="Hi", response="Done.")
        db.add(turn)
        db.commit()
        response_id = turn.id

    assert source_reply.maybe_auto_draft_direct_reply(chat_id, response_id) == []


def test_schedule_direct_proposal_reply_draft_runs_for_proposal_thread_only(monkeypatch):
    import threading
    from distr.core.incoming import source_reply
    from distr.core.workflow.development_harness import execution

    done = threading.Event()
    called: list[tuple[int, int]] = []

    def fake_auto_draft(chat_id: int, response_id: int):
        called.append((chat_id, response_id))
        done.set()
        return []

    monkeypatch.setattr(source_reply, "maybe_auto_draft_direct_reply", fake_auto_draft)

    with get_session() as db:
        proj = Project(name="Schedule Draft Project", folder_location="/tmp")
        db.add(proj)
        db.commit()
        plain = Chat(title="No proposal", project_id=proj.id, params=json.dumps({}))
        db.add(plain)
        db.commit()
        plain_id = plain.id

        proposal = {
            "source": "gmail",
            "source_thread_id": "thread_xyz",
            "message_ids": ["msg_1"],
            "project_id": proj.id,
            "title": "Invoice question",
        }
        prop_chat = Chat(
            title="Invoice question",
            project_id=proj.id,
            params=json.dumps({"incoming_reply_context": proposal}),
        )
        db.add(prop_chat)
        db.commit()
        prop_chat_id = prop_chat.id

    # Non-proposal thread: does not spawn or invoke auto-draft.
    execution._schedule_direct_proposal_reply_draft(plain_id, 999)
    assert called == []

    # Proposal thread: schedules and runs auto-draft asynchronously.
    execution._schedule_direct_proposal_reply_draft(prop_chat_id, 1234)
    assert done.wait(timeout=3.0)
    assert called == [(prop_chat_id, 1234)]


def test_full_proposal_e2e_remote_approval_to_auto_drafted_reply(monkeypatch):
    """End-to-end lifecycle: proposal thread -> dev approval via Remote App relay -> consume -> auto-draft reply (draft-only)."""
    import threading
    from distr.core.incoming import source_reply
    from distr.core.integrations.telegram.remote_control import TelegramRemoteControlMixin
    from distr.core.workflow import dev_approvals as dev_approvals_client
    from distr.core.workflow.development_harness import execution

    client = _make_client()
    ws_messages: list[dict] = []
    topic_events: list[tuple[str, dict]] = []
    confirm_cards: list[tuple[int, str]] = []
    outbound_sends: list[tuple] = []
    draft_done = threading.Event()

    monkeypatch.setattr(
        "distr.core.integrations.telegram.remote_chat_events.forward_topic_event",
        lambda topic, payload: topic_events.append((topic, dict(payload))),
    )
    monkeypatch.setattr(dev_approvals_route, "_notify_dev_approval_request", lambda row: None)
    monkeypatch.setattr(dev_approvals_route, "_forget_dev_approval_notice", lambda rid: None)
    monkeypatch.setattr(source_reply, "send_reply", lambda *a, **k: outbound_sends.append((a, k)))
    monkeypatch.setattr(
        source_reply,
        "_confirm_card",
        lambda cid, draft, proposal, source: confirm_cards.append((cid, draft["id"])),
    )
    monkeypatch.setattr(
        source_reply,
        "resolve_target",
        lambda source: {
            "channel": "whatsapp",
            "jid": "27829990000@s.whatsapp.net",
            "label": "Client Sam",
            "recipient_names": ["Sam"],
            "source_message_ids": list(source.get("message_ids") or []),
        },
    )
    monkeypatch.setattr(
        source_reply,
        "generate_draft",
        lambda proposal, source, response, **kwargs: (
            "Hi Sam, I fixed the invoice export issue and verified it is working now.",
            {"provider": "test", "model": "fixture"},
        ),
    )

    real_auto_draft = source_reply.maybe_auto_draft_direct_reply

    def traced_auto_draft(cid: int, rid: int):
        try:
            return real_auto_draft(cid, rid)
        finally:
            draft_done.set()

    monkeypatch.setattr(source_reply, "maybe_auto_draft_direct_reply", traced_auto_draft)

    # Bridge TelegramRemoteControlMixin._dispatch_api_relay directly to our in-process FastAPI TestClient.
    class _ShimResp:
        def __init__(self, r):
            self.status_code = r.status_code
            self.headers = r.headers
            self.content = r.content
            self.text = r.text
            self._r = r

        def json(self):
            return self._r.json()

    def _relayed_get(url, headers=None, timeout=None):
        path = url.split("http://127.0.0.1:8765", 1)[-1]
        return _ShimResp(client.get(path, headers=headers))

    def _relayed_post(url, json=None, headers=None, timeout=None):
        path = url.split("http://127.0.0.1:8765", 1)[-1]
        return _ShimResp(client.post(path, json=json, headers=headers))

    monkeypatch.setattr("requests.get", _relayed_get)
    monkeypatch.setattr("requests.post", _relayed_post)
    monkeypatch.setattr("distr.gui.web.server.get_unified_server", lambda: None)

    class _Relay(TelegramRemoteControlMixin):
        def _send_websocket_message(self, payload):
            ws_messages.append(payload)

    relay = _Relay()

    # 1. Create proposal-backed Development thread
    with get_session() as db:
        proj = Project(name="E2E Proposal Project", folder_location="/tmp")
        db.add(proj)
        db.commit()
        proj_id = proj.id

        proposal = {
            "source": "whatsapp",
            "source_thread_id": "27829990000@s.whatsapp.net",
            "participant": "Client Sam",
            "message_ids": ["wamid_e2e_1"],
            "project_id": proj_id,
            "title": "Fix invoice export",
            "summary": "PDF export fails on empty rows.",
            "latest_message": "Hey the owner, invoice PDF export is failing.",
        }
        root = Chat(
            title="Fix invoice export",
            project_id=proj_id,
            params=json.dumps({"incoming_reply_context": proposal}),
        )
        db.add(root)
        db.commit()
        chat_id = root.id

        turn = Chat(
            parent_id=chat_id,
            title="Fix invoice export",
            input="Fix the invoice PDF export bug.",
            response="100% done. Fixed empty-row handling in pdf_export.py and verified tests pass.",
        )
        db.add(turn)
        db.commit()
        turn_id = turn.id

    # 2. Agent requests permission during execution
    args = {"path": "/tmp/pdf_export.py"}
    ahash = dev_approvals_client.args_hash(args)
    req_resp = client.post(
        "/api/dev-approvals/request",
        headers=_auth_headers(),
        json={
            "tool": "files",
            "action": "overwrite",
            "args_hash": ahash,
            "chat_id": chat_id,
            "turn_id": turn_id,
            "summary": "Overwrite pdf_export.py to guard empty rows",
            "details": args,
        },
    )
    assert req_resp.status_code == 200
    request_id = req_resp.json()["request_id"]

    # 3. Remote App lists pending approvals via relay and sees the card
    relay._dispatch_api_relay({"request_id": "list_1", "data": {"method": "GET", "path": "/api/dev-approvals"}})
    list_msg = ws_messages[-1]
    assert list_msg["data"]["status"] == 200
    pending = list_msg["data"]["response"]["approvals"]
    assert any(a["request_id"] == request_id and a["chat_title"] == "Fix invoice export" for a in pending)

    # 4. Remote App taps Approve (with user_action="click") via relay -> signed HMAC passes
    relay._dispatch_api_relay({
        "request_id": "approve_1",
        "data": {
            "method": "POST",
            "path": f"/api/dev-approvals/{request_id}/approve",
            "body": {},
            "user_action": "click",
        },
    })
    approve_msg = ws_messages[-1]
    assert approve_msg["data"]["status"] == 200
    assert approve_msg["data"]["response"]["status"] == "approved"

    # 5. Agent polls approval_id once and consumes it exactly once
    polled = client.get(f"/api/dev-approvals/{request_id}", headers=_auth_headers())
    assert polled.status_code == 200
    approval_id = polled.json().get("approval_id")
    assert approval_id and approval_id.startswith("apr_")

    consume_payload = {
        "approval_id": approval_id,
        "tool": "files",
        "action": "overwrite",
        "args_hash": ahash,
        "chat_id": chat_id,
        "turn_id": turn_id,
    }
    first_consume = client.post("/api/dev-approvals/consume", headers=_auth_headers(), json=consume_payload)
    second_consume = client.post("/api/dev-approvals/consume", headers=_auth_headers(), json=consume_payload)
    assert first_consume.json()["ok"] is True
    assert second_consume.json()["ok"] is False

    # 6. Direct proposal turn completes -> auto-drafts client reply asynchronously (draft-only)
    execution._schedule_direct_proposal_reply_draft(chat_id, turn_id)
    assert draft_done.wait(timeout=3.0)

    drafts, _blocked = source_reply.reply_review(chat_id, turn_id)
    assert len(drafts) == 1
    draft = drafts[0]
    assert draft["status"] == "draft"
    assert "invoice export" in draft["text"]
    assert confirm_cards == [(chat_id, draft["id"])]
    assert outbound_sends == []
    assert any(t == "approvals" and p.get("event") == "dev_approval_created" for t, p in topic_events)
    assert any(t == "approvals" and p.get("event") == "dev_approval_updated" and p.get("status") == "approved" for t, p in topic_events)
    assert any(t == "source_replies" and p.get("event") == "source_reply_drafted" and p.get("draft_id") == draft["id"] for t, p in topic_events)

    # 7. Cancel draft cleanly (still zero outbound sends)
    cancelled = source_reply.act_on_draft(chat_id, draft["id"], "cancel")
    assert cancelled["status"] == "cancelled"
    assert outbound_sends == []
