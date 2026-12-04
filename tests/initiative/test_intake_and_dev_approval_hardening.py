"""Regression tests for Mailshot/Gmail/WhatsApp intake hardening and Development approval notifications."""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from distr.core.db import Base, Chat, DevApprovalRequest, WhatsAppMessage, WhatsAppPhoneLink
from distr.core.db.kanban import KanbanBoard
from distr.core.db.projects import Project
from distr.core.initiative import work_scanner
from distr.core.kanban import jira_intake
from distr.gui.web.routes import dev_approvals as dev_approvals_route


def _make_db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return engine, sessionmaker(bind=engine, expire_on_commit=False)


@contextlib.contextmanager
def _session_ctx(factory):
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def test_fetch_gmail_intake_messages_supports_general_and_jira_only_queries(monkeypatch):
    captured_queries = []

    class FakeConnector:
        def is_connected(self):
            return True

        def check_inbox(self, *, max_results=20, query=""):
            captured_queries.append((max_results, query))
            return [{"id": "gm-1", "from": "client@example.com", "subject": "Fix checkout"}]

    monkeypatch.setattr(
        "distr.core.agent.services.integrations.google_workspace.GoogleWorkspaceConnector",
        FakeConnector,
    )

    general = jira_intake.fetch_gmail_intake_messages(max_results=15, jira_only=False)
    assert len(general) == 1
    assert general[0]["source"] == "gmail"
    assert captured_queries[-1] == (15, "in:inbox newer_than:7d")

    jira_only = jira_intake.fetch_gmail_intake_messages(max_results=10, jira_only=True)
    assert len(jira_only) == 1
    assert "atlassian.net" in captured_queries[-1][1]


def test_scan_email_preserves_gmail_source_and_emits_multiple_client_proposals(monkeypatch):
    gmail_msgs = [
        {
            "id": "g1",
            "thread_id": "t1",
            "from": "alice@storefront.example",
            "subject": "Bug on voucher checkout page",
            "snippet": "Please fix the broken voucher error in production",
            "body": "Please fix the broken voucher error in production",
            "date": "2026-12-04T08:00:00Z",
        },
        {
            "id": "g2",
            "thread_id": "t2",
            "from": "bob@fieldops.example",
            "subject": "Urgent API sync issue",
            "snippet": "Please investigate the failing device sync bug",
            "body": "Please investigate the failing device sync bug",
            "date": "2026-12-04T08:05:00Z",
        },
    ]

    monkeypatch.setattr(jira_intake, "fetch_mailshot_intake_messages", lambda **kwargs: [])
    monkeypatch.setattr(jira_intake, "fetch_gmail_intake_messages", lambda **kwargs: list(gmail_msgs))
    monkeypatch.setattr(
        "distr.core.kanban.email_intake_rules.resolve_email_link",
        lambda sender: SimpleNamespace(
            board_id=10 if "storefront" in sender else 20,
            project_id=1 if "storefront" in sender else 2,
            board_name="Storefront" if "storefront" in sender else "FieldOps",
            project_name="Storefront" if "storefront" in sender else "FieldOps",
            sender_email=sender,
        ),
    )

    scan = {"messages": {"email": []}, "proposals": [], "unavailable_sources": []}
    work_scanner._scan_email_uncached(scan)

    assert len(scan["messages"]["email"]) == 2
    assert all(m["source"] == "gmail" for m in scan["messages"]["email"])
    assert len(scan["proposals"]) == 2
    projects = {p["payload"]["linked_project_name"] for p in scan["proposals"]}
    assert projects == {"Storefront", "FieldOps"}


def test_scan_whatsapp_matches_group_and_lid_links_and_emits_multiple_proposals(monkeypatch):
    engine, factory = _make_db()
    try:
        now = datetime.utcnow()
        old = now - timedelta(minutes=10)
        with factory() as s:
            p1 = Project(name="MobileApp", folder_location="/tmp/p1")
            p2 = Project(name="Storefront", folder_location="/tmp/p2")
            s.add_all([p1, p2])
            s.flush()
            b1 = KanbanBoard(name="MobileApp Web", default_project_id=p1.id)
            b2 = KanbanBoard(name="Storefront Board", default_project_id=p2.id)
            s.add_all([b1, b2])
            s.flush()
            s.add_all([
                WhatsAppPhoneLink(
                    board_id=b1.id,
                    phone_jid="120363418271339124@g.us",
                    phone_number="",
                    contact_name="MobileApp Web",
                ),
                WhatsAppPhoneLink(
                    board_id=b2.id,
                    phone_jid="248726002126904@lid",
                    phone_number="248726002126904",
                    contact_name="Greg Gallagher",
                ),
            ])
            s.add_all([
                WhatsAppMessage(
                    message_id="wa-group-1",
                    jid="120363418271339124@g.us",
                    jid_phone="120363418271339124",
                    chat_type="group",
                    sender_push_name="Client A",
                    text="Please fix the broken login bug on the dashboard",
                    from_me=False,
                    processed=False,
                    created_date=old,
                ),
                WhatsAppMessage(
                    message_id="wa-lid-1",
                    jid="248726002126904@lid",
                    jid_phone="248726002126904",
                    chat_type="private",
                    sender_push_name="Greg",
                    text="Please deploy the urgent invoice fix for Storefront",
                    from_me=False,
                    processed=False,
                    created_date=old,
                ),
            ])
            s.commit()

        monkeypatch.setattr("distr.core.db.get_session", lambda: _session_ctx(factory))
        scan = {"messages": {"whatsapp": []}, "proposals": [], "unavailable_sources": []}
        work_scanner._scan_whatsapp(scan)

        assert len(scan["proposals"]) == 2
        projects = {p["payload"]["linked_project_name"] for p in scan["proposals"]}
        assert projects == {"MobileApp", "Storefront"}
    finally:
        engine.dispose()


def test_dev_approval_request_notifies_active_surface_and_posts_thread_card(monkeypatch):
    engine, factory = _make_db()
    try:
        with factory() as s:
            root = Chat(title="Fix checkout", provider="Ollama", model_name="test")
            s.add(root)
            s.commit()
            chat_id = root.id

        monkeypatch.setattr("distr.core.db.get_session", lambda: _session_ctx(factory))
        monkeypatch.setattr(dev_approvals_route, "_require_token", lambda req: None)
        monkeypatch.setattr(dev_approvals_route, "_post_card", lambda row: "ev_test_1")

        ask_calls = []
        monkeypatch.setattr(
            "distr.core.initiative.approval_notice.ask_once",
            lambda **kwargs: ask_calls.append(kwargs) or {"surface": "desktop", "sent": True, "first": True},
        )

        app = FastAPI()
        app.include_router(dev_approvals_route.router)
        client = TestClient(app)

        resp = client.post(
            "/api/dev-approvals/request",
            json={
                "tool": "shell",
                "action": "deploy",
                "args_hash": "abc123",
                "chat_id": chat_id,
                "summary": "Run production database migration",
                "details": {"command": "python manage.py migrate"},
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "pending"
        assert len(ask_calls) == 1
        assert ask_calls[0]["key"] == f"dev_approval:{body['request_id']}"
        assert "Run production database migration" in ask_calls[0]["text"]
    finally:
        engine.dispose()
