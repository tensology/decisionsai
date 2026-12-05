"""Phase 9 regression tests: Pi PATH enrichment, AutomationRun terminal sync,
Telegram rate-limit backoff, base.html UI stall reset, and QA validation gate."""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import subprocess
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from distr.core.automation import store as automation_store
from distr.core.db import Base, Chat, utc_now_naive
from distr.core.db.automation import Automation, AutomationRun
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
from distr.core.db.projects import Project
from distr.core.kanban.lifecycle import move_ticket_to_delivery_lane, require_automation_lane
from distr.core.project_cli_backends.registry.mcp_and_env import _enriched_cli_env, _first_executable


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


def test_enriched_cli_env_recovers_stripped_launchd_path(monkeypatch):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    env = _enriched_cli_env({"TERM": "dumb"})
    assert env["TERM"] == "dumb"
    path_parts = env["PATH"].split(os.pathsep)
    assert path_parts[0] == "/usr/bin"
    if os.path.isdir("/opt/homebrew/bin"):
        assert "/opt/homebrew/bin" in path_parts
    pi_bin = os.path.expanduser("~/.pi/agent/bin")
    if os.path.isdir(pi_bin):
        assert pi_bin in path_parts
        found = _first_executable(["pi"])
        assert found and found.endswith("/pi")
        proc = subprocess.run([found, "--version"], env=env, capture_output=True, text=True, timeout=10)
        assert proc.returncode == 0, f"Pi failed under enriched PATH: {proc.stderr}"


def test_sync_finished_development_automation_run_updates_running_row(monkeypatch):
    engine, factory = _make_db()
    try:
        with factory() as s:
            auto = Automation(
                name="Daily work declaration",
                instruction="Check work",
                status="active",
            )
            s.add(auto)
            s.flush()
            run = AutomationRun(
                automation_id=auto.id,
                status="running",
                started_at=utc_now_naive(),
                run_data=json.dumps({
                    "execution_mode": "development_harness",
                    "chat_id": 598,
                    "development_run_id": "run_abc123",
                    "development_workflow_id": None,
                }),
            )
            s.add(run)
            s.commit()
            run_id = run.id

        monkeypatch.setattr(automation_store, "get_session", lambda: _session_ctx(factory))
        monkeypatch.setattr(
            "distr.core.workflow.development_harness.development_execution_state",
            lambda chat_id: {
                "job_id": "run_abc123",
                "status": "failed",
                "error": "Pi exited with code 127.",
                "completed_at": utc_now_naive().isoformat(),
            },
        )

        synced = automation_store.sync_finished_development_automation_run(598)
        assert synced == 1

        with factory() as s:
            refreshed = s.get(AutomationRun, run_id)
            assert refreshed.status == "failed"
            assert refreshed.completed_at is not None
    finally:
        engine.dispose()


def test_telegram_rate_limit_and_immediate_close_escalate_backoff():
    from distr.core.integrations.telegram.manager import TelegramWebSocketManager

    mgr = SimpleNamespace(
        _reconnect_delay_ms=3000,
        _reconnect_delay_max_ms=60000,
        _reconnect_delay_current_ms=3000,
        _reconnect_attempts=0,
        _immediate_close_count=0,
        _rate_limited_backoff_until=0.0,
        _active_disconnect=False,
        _planned_token_refresh=False,
        _connected_at=time.time(),
        _outage_announced=True,
        _connect_failure_reason=None,
        _last_connection_status=None,
        _stop_relay_token_refresh=MagicMock(),
        _release_sleep=MagicMock(),
        _stop_socket_heartbeat=MagicMock(),
        _schedule_reconnect=MagicMock(),
        _reset_reconnect_state=MagicMock(),
        _relay_endpoint_label=MagicMock(return_value="decisions.tensology.com"),
        _send_websocket_message=MagicMock(),
        _log_detailed=MagicMock(),
        _mark_socket_heartbeat_seen=MagicMock(),
        _last_message_time=0.0,
    )

    # Simulate relay sending Rate limited error
    TelegramWebSocketManager._on_message(
        mgr, json.dumps({"type": "error", "message": "Rate limited"})
    )
    assert mgr._reconnect_delay_current_ms >= 30000
    assert mgr._rate_limited_backoff_until > time.time()

    # Immediate disconnect keeps elevated backoff instead of dropping to 3s
    TelegramWebSocketManager._on_disconnected(mgr)
    assert mgr._immediate_close_count == 1
    assert mgr._reconnect_delay_current_ms >= 30000
    mgr._schedule_reconnect.assert_called_once_with("Telegram")


def test_base_html_ui_stall_detector_resets_after_background_tab():
    base_html = Path(__file__).resolve().parents[2] / "distr/gui/web/templates/base.html"
    src = base_html.read_text(encoding="utf-8")
    assert "resetDriftBaseline" in src
    assert "visibilitychange" in src
    assert "wasHidden" in src


def test_delivery_lane_qa_transition_with_validation_pass_and_complete_guard(monkeypatch):
    engine, factory = _make_db()
    try:
        with factory() as s:
            proj = Project(name="QA Test Project", folder_location="/tmp/qa-test")
            s.add(proj)
            s.flush()
            board = KanbanBoard(name="QA Test Board", default_project_id=proj.id)
            s.add(board)
            s.flush()
            backlog = KanbanLane(board_id=board.id, name="Backlog", position=0)
            in_prog = KanbanLane(board_id=board.id, name="In Progress", position=1)
            qa = KanbanLane(board_id=board.id, name="QA", position=2)
            complete = KanbanLane(board_id=board.id, name="Complete", position=3)
            s.add_all([backlog, in_prog, qa, complete])
            s.flush()
            ticket = KanbanTicket(lane_id=backlog.id, title="Verify QA move", description="Test", position=0)
            s.add(ticket)
            s.commit()
            ticket_id = ticket.id

        # Backlog -> In Progress succeeds
        with factory() as s:
            moved = move_ticket_to_delivery_lane(s, ticket_id, "In Progress", reason="worker_started")
            assert moved is True
            s.commit()

        # In Progress -> QA with a passing validation gate succeeds
        monkeypatch.setattr("distr.core.kanban.validation.require_validation_lane", lambda *a, **k: None)
        with factory() as s:
            moved_qa = move_ticket_to_delivery_lane(s, ticket_id, "QA", reason="validated")
            assert moved_qa is True
            s.commit()
            t = s.get(KanbanTicket, ticket_id)
            assert t.lane.name == "QA"

        # QA -> Complete remains human-only
        with pytest.raises(ValueError, match="Only a human"):
            require_automation_lane("Complete")
    finally:
        engine.dispose()
