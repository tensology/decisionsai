"""Phase 3 tests: Unified Telegram senders, cross-channel client voice gate, and commute briefing digest."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
import re

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from distr.core.comms import CommsEvent, find_robotic_leaks, get_comms_gateway
from distr.core.incoming import source_reply
from distr.core.incoming import telegram_updates
from distr.core.integrations.telegram.briefing import build_commute_briefing
from distr.core.kanban import jira_work_lifecycle as jira_lc
from distr.core.kanban import ticket_workflow_engagement as engagement
from distr.core.kanban import whatsapp_work_lifecycle as wa_lc
from distr.core.kanban.client_message_humanize import build_client_work_update
from distr.core.workflow import reply_delivery


def test_build_client_work_update_enforces_single_dev_voice_and_zero_jargon():
    msg = build_client_work_update(
        contact="Maya",
        work_title="ACME-42: Fix invoice PDF export",
        result_summary=(
            "Quick update — we fixed distr/core/invoices/pdf.py in commit a1b2c3d "
            "(14 unit tests passed) and checked our staging server."
        ),
        time_spent="45m",
    )
    assert "Maya" in msg
    assert "\u2014" not in msg
    assert "\u2013" not in msg
    assert "quick update" not in msg.lower()
    assert "distr/core/invoices/pdf.py" not in msg
    assert "a1b2c3d" not in msg
    assert "14 unit tests" not in msg.lower()
    assert re.search(r"\b(?:we|we've|we're|our|ours|us)\b", msg, re.I) is None
    assert re.search(r"\bI\b", msg) is not None
    assert find_robotic_leaks(msg) == []


def test_source_reply_generate_draft_sanitizes_client_channels(monkeypatch):
    monkeypatch.setattr("distr.core.settings.load_settings_from_db", lambda: {})
    monkeypatch.setattr("distr.core.read_response.resolve_oracle_model", lambda _s: ("local", "test-model"))

    def fake_complete(_provider, _model, _prompt, _settings):
        return (
            "Quick update — Sibo, we fixed distr/core/payments/checkout.py "
            "(9 tests passed) in commit deadbeef1 and our side is ready."
        )

    text, route = source_reply.generate_draft(
        proposal={"evidence": []},
        source={"channel": "whatsapp", "label": "Sibo", "recipient_names": ["Sibo"], "message_ids": []},
        response="Checkout fixed.",
        complete=fake_complete,
    )
    assert route == {"provider": "local", "model": "test-model"}
    assert "Sibo" in text
    assert "\u2014" not in text
    assert "\u2013" not in text
    assert "quick update" not in text.lower()
    assert "distr/core/payments/checkout.py" not in text
    assert "deadbeef1" not in text
    assert "9 tests passed" not in text.lower()
    assert re.search(r"\b(?:we|our|us)\b", text, re.I) is None
    assert find_robotic_leaks(text) == []


def test_reply_delivery_sanitizes_automated_client_reply_and_preserves_verbatim(monkeypatch):
    from sqlalchemy.pool import StaticPool

    import distr.core.db.kanban  # noqa: F401
    import distr.core.db.orchestrator  # noqa: F401
    import distr.core.db.workflow  # noqa: F401
    from distr.core.db import Base
    from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=True)

    monkeypatch.setattr("distr.core.db.get_session", lambda: factory())
    monkeypatch.setattr(reply_delivery, "_ask_first_reason", lambda *_a, **_k: (False, ""))
    monkeypatch.setattr("distr.core.initiative.outcome_flow.before_client_reply", lambda **_k: None)

    sent: list[dict] = []

    def fake_wa(*, target, body, subject="", before_send=None):
        if before_send:
            before_send()
        sent.append({"target": target, "body": body})
        return {"success": True}

    monkeypatch.setitem(reply_delivery.ADAPTERS, "whatsapp", fake_wa)

    with factory() as db:
        board = KanbanBoard(name="Client Board")
        lane = KanbanLane(name="QA", board=board)
        ticket = KanbanTicket(
            title="Fix footer link",
            lane=lane,
            source_provider="whatsapp",
            source_thread_id="27820001111@s.whatsapp.net",
            source_contact="Alex",
        )
        db.add_all([board, lane, ticket])
        db.commit()
        ticket_id = ticket.id

    res = reply_delivery.deliver_ticket_reply(
        ticket_id,
        "Quick update — we fixed the footer link in distr/core/web/footer.py (6 tests passed) in commit 1234abcd.",
    )
    assert res["delivered"] is True
    assert len(sent) == 1
    body = sent[0]["body"]
    assert "\u2014" not in body
    assert "quick update" not in body.lower()
    assert "distr/core/web/footer.py" not in body
    assert "1234abcd" not in body
    assert "footer link" in body.lower()
    assert re.search(r"\b(?:we|our|us)\b", body, re.I) is None
    assert find_robotic_leaks(body) == []

    # Verbatim flag skips format_client_message rewriting.
    res_verbatim = reply_delivery.deliver_ticket_reply(
        ticket_id,
        "Exact note with file distr/core/web/footer.py intact.",
        force=True,
        verbatim=True,
    )
    assert res_verbatim["delivered"] is True
    assert "distr/core/web/footer.py" in sent[1]["body"]


def test_whatsapp_and_jira_telegram_notifications_have_zero_robotic_leaks(monkeypatch):
    captured: list[dict] = []

    class FakeManager:
        def send_to_telegram(self, text, reply_markup=None):
            captured.append({"text": text, "reply_markup": reply_markup})
            return True

    monkeypatch.setattr(
        "distr.core.kanban.ticket_workflow_engagement._telegram_manager_from_app",
        lambda: FakeManager(),
    )

    assert wa_lc.notify_telegram_verification(
        {
            "token": "ver-tok",
            "text": (
                "Verification check for **Checkout** — Ticket #99 (Thread #12).\n\n"
                "Run INCOMPLETE. Checks were skipped: local only. Workflow completed successfully.\n\n"
                "Judge this finished work."
            ),
            "reply_markup": wa_lc.verification_markup("ver-tok"),
        }
    ) is True

    assert wa_lc.notify_telegram_deploy(
        {
            "token": "dep-tok",
            "suggestion": "production",
            "text": "Deploy assist for **Checkout** (local decision only — nothing will be deployed). Ticket #99.",
            "reply_markup": wa_lc.deploy_markup("dep-tok", suggestion="production"),
        }
    ) is True

    assert wa_lc.notify_telegram_review(
        {
            "token": "rev-tok",
            "contact": "Maya",
            "deploy_target": "production",
            "draft": "Quick update — we fixed distr/core/checkout.py for Ticket #99.",
        }
    ) is True

    assert jira_lc.notify_telegram_jira_review(
        {
            "token": "jira-tok",
            "outbound_channel": "jira_comment",
            "contact": "Maya",
            "issue_key": "ACME-99",
            "time_spent": "30m",
            "draft": "In plain English — we updated distr/core/api.py (8 tests passed) for Thread #44.",
        }
    ) is True

    assert len(captured) == 4
    for item in captured:
        text = item["text"]
        assert find_robotic_leaks(text) == [], f"Leaked tokens in: {text!r}"
        assert "\u2014" not in text
        assert "\u2013" not in text
        assert "Ticket #" not in text
        assert "Thread #" not in text
        assert "Run INCOMPLETE" not in text
        assert "Checks were skipped" not in text

    # Inline buttons and callback data remain 100% intact.
    assert captured[0]["reply_markup"] == wa_lc.verification_markup("ver-tok")
    assert captured[1]["reply_markup"] == wa_lc.deploy_markup("dep-tok", suggestion="production")
    assert captured[2]["reply_markup"] == wa_lc.review_markup("rev-tok")
    assert captured[3]["reply_markup"] == jira_lc.review_markup("jira-tok")

    # Jira _send_client_message also enforces format_client_message before sending.
    posted: list[str] = []
    send_res = jira_lc._send_client_message(
        {
            "outbound_channel": "jira_comment",
            "outbound_target": "ACME-99",
            "client_contact": "Maya",
            "comment_draft": "Quick update — we fixed distr/core/api.py (5 tests passed).",
        },
        comment_fn=lambda _acct, _key, body: posted.append(body) or {"success": True},
    )
    assert send_res["success"] is True
    assert len(posted) == 1
    assert "\u2014" not in posted[0]
    assert "distr/core/api.py" not in posted[0]
    assert re.search(r"\b(?:we|our|us)\b", posted[0], re.I) is None


def test_telegram_updates_and_workflow_engagement_strip_leaks_and_dashes():
    update_text = telegram_updates._execution_update_text(
        {"project_name": "Storefront", "reference": "PROJ-1", "title": "Fix checkout — urgent"},
        {
            "status": "completed",
            "output_packet": {
                "human_summary": "100% Done. Thread #77 Run INCOMPLETE. Checks were skipped: none. Checkout works now."
            },
        },
        "done",
    )
    assert find_robotic_leaks(update_text) == []
    assert "\u2014" not in update_text
    assert "Checkout works now." in update_text

    waiting_text = engagement.build_operator_waiting_message(
        workflow_name="Deploy flow",
        ticket_title="Checkout fix",
        step_name="Deploy",
        waiting_kind="deploy_assist",
        question="Ready to confirm?",
        chat_id=1843,
        run_id=159,
    )
    assert find_robotic_leaks(waiting_text) == []
    assert "\u2014" not in waiting_text
    assert "1843" in waiting_text


def test_build_commute_briefing_consumes_and_formats_gateway_digest():
    gateway = get_comms_gateway()
    # Clear any prior items from other tests.
    gateway.consume_digest_items()

    gateway.dispatch(
        CommsEvent(
            project="AuctionNow",
            job_name="Nightly invoice sync",
            kind="success",
            outcome="100% Done. Thread #12 — synced 42 invoices cleanly.",
            urgency="digest",
            channel="telegram",
            dedupe_key="briefing-test-1",
        )
    )
    gateway.dispatch(
        CommsEvent(
            project="Tensology",
            job_name="Backup check",
            kind="info",
            outcome="Checks were skipped: dry run. Snapshot verified on disk.",
            urgency="digest",
            channel="telegram",
            dedupe_key="briefing-test-2",
        )
    )

    fake_fm = SimpleNamespace(status=lambda: {"active_count": 0, "active": []})

    # include_digest=False leaves queued digest items untouched.
    skipped = build_commute_briefing(
        flight_manager=fake_fm,
        highlights=["Checkout fix — ready for review"],
        now=datetime(2026, 12, 28, 8, 30),
        include_digest=False,
    )
    assert skipped.metadata["digest_items"] == 0
    assert len(gateway.get_pending_digest_items()) == 2
    assert find_robotic_leaks(skipped.text) == []
    assert find_robotic_leaks(skipped.spoken_text) == []

    # include_digest=True consumes queued digest items and includes them cleanly.
    bundle = build_commute_briefing(
        flight_manager=fake_fm,
        highlights=["Checkout fix — ready for review"],
        now=datetime(2026, 12, 28, 8, 30),
        include_digest=True,
    )
    assert bundle.metadata["digest_items"] == 2
    assert gateway.get_pending_digest_items() == []
    assert "Background Digest:" in bundle.text
    assert "AuctionNow" in bundle.text
    assert "synced 42 invoices cleanly" in bundle.text
    assert "Snapshot verified on disk" in bundle.text
    assert "In the background:" in bundle.spoken_text
    assert find_robotic_leaks(bundle.text) == []
    assert find_robotic_leaks(bundle.spoken_text) == []
    assert "\u2014" not in bundle.text and "\u2013" not in bundle.text
    assert "\u2014" not in bundle.spoken_text and "\u2013" not in bundle.spoken_text
