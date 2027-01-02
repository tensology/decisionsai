"""Regression tests for automation write-lease queueing, text-me-that Telegram routing,
and conversational progress / checks-skipped wrapper fixes."""
from __future__ import annotations

from contextlib import contextmanager
import queue
import threading
import time

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from distr.core import conversational_progress as cp
from distr.core.agent.tool_intents import forced_tool_names_for_text
from distr.core.agent.tools.integrations.send_message_to_telegram import SendMessageToTelegramTool
from distr.core.agent.tools.loader import TOOL_DESCRIPTIONS, TOOL_REGISTRY
from distr.core.db import Base
from distr.core.db.kanban import ProjectExecutionSession
from distr.core.db.projects import Project
from distr.core.db.time import utc_now_naive
from distr.core.kanban import project_execution


def _make_sqlite_db(tmp_path, monkeypatch):
    db_path = tmp_path / "lease_test.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    @contextmanager
    def _get_session():
        session = Session()
        try:
            yield session
        finally:
            session.close()

    monkeypatch.setattr(project_execution, "get_session", _get_session)
    monkeypatch.setattr(project_execution, "ensure_project_execution_tables", lambda: None)
    monkeypatch.setattr(project_execution, "_start_thread_timer", lambda _sid: None)

    project_dir = tmp_path / "repo"
    project_dir.mkdir(exist_ok=True)
    with _get_session() as db:
        proj = Project(name="Brightside", folder_location=str(project_dir))
        db.add(proj)
        db.commit()
        project_id = int(proj.id)
    return _get_session, project_id, str(project_dir)


def test_automation_waits_for_competing_write_lease_and_succeeds(tmp_path, monkeypatch):
    get_session, project_id, project_dir = _make_sqlite_db(tmp_path, monkeypatch)

    first_id = project_execution.create_execution_session(
        project_id=project_id,
        route_type="project_cli",
        route_backend="codex",
        origin="development",
        input_packet={"chat_id": 580, "folder": project_dir},
    )

    def _finish_first():
        time.sleep(0.15)
        with get_session() as db:
            row = db.get(ProjectExecutionSession, first_id)
            row.status = "completed"
            row.completed_at = utc_now_naive()
            db.commit()

    worker = threading.Thread(target=_finish_first, daemon=True)
    worker.start()

    second_id = project_execution.create_execution_session(
        project_id=project_id,
        route_type="project_cli",
        route_backend="codex",
        origin="development",
        input_packet={"chat_id": 581, "folder": project_dir, "automation_id": "auto-brightside-1"},
        wait_for_lease_seconds=2.0,
        lease_poll_seconds=0.05,
    )
    worker.join(timeout=2.0)
    assert second_id > first_id


def test_automation_times_out_cleanly_when_lease_stays_busy(tmp_path, monkeypatch):
    _get_session, project_id, project_dir = _make_sqlite_db(tmp_path, monkeypatch)

    project_execution.create_execution_session(
        project_id=project_id,
        route_type="project_cli",
        route_backend="codex",
        origin="development",
        input_packet={"chat_id": 580, "folder": project_dir},
    )

    with pytest.raises(ValueError, match="Another mutating execution"):
        project_execution.create_execution_session(
            project_id=project_id,
            route_type="project_cli",
            route_backend="codex",
            origin="automation",
            input_packet={"chat_id": 582, "folder": project_dir},
            wait_for_lease_seconds=0.15,
            lease_poll_seconds=0.05,
        )


def test_interactive_development_run_fails_immediately_on_lease_conflict(tmp_path, monkeypatch):
    _get_session, project_id, project_dir = _make_sqlite_db(tmp_path, monkeypatch)

    project_execution.create_execution_session(
        project_id=project_id,
        route_type="project_cli",
        route_backend="codex",
        origin="development",
        input_packet={"chat_id": 580, "folder": project_dir},
    )

    started = time.monotonic()
    with pytest.raises(ValueError, match="Another mutating execution"):
        project_execution.create_execution_session(
            project_id=project_id,
            route_type="project_cli",
            route_backend="codex",
            origin="development",
            input_packet={"chat_id": 583, "folder": project_dir},
        )
    assert time.monotonic() - started < 0.5


def test_send_message_to_telegram_tool_enqueues_explicit_text_delivery(monkeypatch):
    q: queue.Queue = queue.Queue()
    tool = SendMessageToTelegramTool(event_queue=q)
    monkeypatch.setattr(
        "distr.core.actions.ipc_ack.wait_for_ack",
        lambda *_a, **_k: {"ok": True, "message_id": "321"},
    )
    out = tool._run("Your flight departs at 14:30 from Gate B4.")
    assert "Message sent:" in out
    assert "message_id=321" in out
    event_name, payload = q.get_nowait()
    assert event_name == "send_to_telegram"
    assert payload["text"] == "Your flight departs at 14:30 from Gate B4."
    assert payload["explicit_notification_intent"] is True
    assert payload["provider"] == "tool"
    assert payload["engagement_subject_id"] == "send_message_to_telegram"
    assert payload["ack_id"]


def test_send_message_to_telegram_rejects_empty_text():
    q: queue.Queue = queue.Queue()
    tool = SendMessageToTelegramTool(event_queue=q)
    out = tool._run("   ")
    assert "empty" in out.lower()
    assert q.empty()


def test_send_message_to_telegram_is_registered_and_routed():
    assert "SendMessageToTelegramTool" in TOOL_REGISTRY
    assert "SendMessageToTelegramTool" in TOOL_DESCRIPTIONS
    for phrase in (
        "Text me that",
        "Can you send that to my phone?",
        "Telegram me that summary",
        "Ping me that link",
        "Send me a text with the address",
    ):
        assert "send_message_to_telegram" in forced_tool_names_for_text(phrase), phrase
    assert "whatsapp_toolkit" in forced_tool_names_for_text("WhatsApp me that")


def test_blocked_reply_never_claims_no_checks_were_required():
    raw = (
        "Verification incomplete: Required verification has not passed. Inspect the recorded checks and rerun them."
        "\n\nAgent report (not independently verified):\n"
        "Here are three ideas for the landing page."
    )
    reply = cp.conversational_development_reply(
        raw,
        status="blocked",
        success=False,
        change_expected=True,
        changed_files=0,
        verification={"status": "not_run", "checks": [], "required": [], "missing": []},
    )
    assert "no checks were required" not in reply.lower()
    assert "no verification checks ran yet to confirm the changes" in reply


def test_non_code_completed_reply_omits_checks_skipped_noise_and_collapses_stacked_percents():
    reply = cp.conversational_development_reply(
        "100% done.\n\n40% done. Synced 3 unread messages from Mailshot.",
        status="completed",
        success=True,
        change_expected=False,
        changed_files=0,
        verification={"status": "skipped", "checks": [], "required": [], "missing": []},
    )
    assert reply == "100% done. Synced 3 unread messages from Mailshot."
    assert "Checks were skipped" not in reply
    assert "40% done" not in reply
