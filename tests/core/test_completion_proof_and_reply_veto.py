"""Tests for Phase 1 (CompletionProof) and Phase 2 (Risk-calibrated reply + veto countdown)."""

from __future__ import annotations

import time
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import distr.core.db.kanban  # noqa: F401
import distr.core.db.orchestrator  # noqa: F401
import distr.core.db.workflow  # noqa: F401
from distr.core.db import Base
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
from distr.core.workflow import completion_proof, reply_delivery, reply_veto


@pytest.fixture(autouse=True)
def _cleanup_vetos_and_ask_first(monkeypatch):
    monkeypatch.setattr(
        "distr.core.initiative.outcome_flow.ask_before_client_messages",
        lambda settings=None: False,
    )
    reply_veto.clear_reply_vetos_for_tests()
    yield
    reply_veto.clear_reply_vetos_for_tests()


@pytest.fixture()
def db_factory(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=True)
    monkeypatch.setattr("distr.core.db.get_session", lambda: factory())
    return factory


def _ticket(factory, *, title="Fix the checkout button", **overrides) -> int:
    with factory() as db:
        board = KanbanBoard(name="Proof board")
        db.add(board)
        db.flush()
        lane = KanbanLane(board_id=board.id, name="Ready", position=0)
        db.add(lane)
        db.flush()
        values = {
            "lane_id": lane.id,
            "title": title,
            "source_provider": "whatsapp",
            "source_thread_id": "12025550142",
        }
        values.update(overrides)
        ticket = KanbanTicket(**values)
        db.add(ticket)
        db.commit()
        return int(ticket.id)


@pytest.fixture()
def sent(monkeypatch):
    calls: list[dict] = []

    def _adapter(*, target, body, subject=""):
        calls.append({"target": target, "body": body, "subject": subject})
        return {"success": True, "target": target}

    monkeypatch.setitem(reply_delivery.ADAPTERS, "whatsapp", _adapter)
    monkeypatch.setitem(reply_delivery.ADAPTERS, "email", _adapter)
    return calls


# ---------------------------------------------------------------------------
# Phase 1: CompletionProof & hindrance_score
# ---------------------------------------------------------------------------


def test_green_completion_proof_has_zero_hindrance():
    proof = completion_proof.build_completion_proof(
        run_status="completed",
        steps=[
            {"title": "Implement", "status": "completed", "agent_response": "status: completed\nblockers: none"},
            {"title": "Verify", "status": "passed", "agent_response": "status: completed\nreply_text: All fixed."},
        ],
        validation_records=[{"check_type": "pytest", "status": "passed", "passed": True}],
        turn_evidence={
            "last_file": {"path": "app.py", "mtime_ns": 1_700_000_000_000_000_000},
            "last_test": {"name": "pytest", "status": "completed", "exit_code": 0, "timestamp": "2026-12-22T10:00:00+00:00"},
        },
        tool_failures=0,
    )

    assert proof.hindrance_score == 0
    assert proof.ready_for_autonomous_reply is True
    assert proof.primary_blocker == ""
    assert proof.checks["tests_verified"] is True


def test_failed_test_or_stale_test_after_file_edit_blocks_autonomy():
    failed = completion_proof.build_completion_proof(
        run_status="completed",
        steps=[{"title": "Implement", "status": "completed", "agent_response": "status: completed"}],
        turn_evidence={
            "last_test": {"name": "pytest", "status": "failed", "exit_code": 1, "timestamp": "2026-12-22T10:00:00+00:00"},
        },
    )
    assert failed.hindrance_score >= 35
    assert failed.ready_for_autonomous_reply is False
    assert "pytest" in failed.primary_blocker

    # File modified AFTER the last passing test
    stale = completion_proof.build_completion_proof(
        run_status="completed",
        steps=[{"title": "Implement", "status": "completed", "agent_response": "status: completed"}],
        turn_evidence={
            "last_file": {"path": "checkout.py", "mtime_ns": 1_800_000_000_000_000_000},
            "last_test": {"name": "pytest", "status": "completed", "exit_code": 0, "timestamp": "2026-01-01T10:00:00+00:00"},
        },
    )
    assert stale.hindrance_score >= 35
    assert stale.checks["tests_verified"] is False
    assert "modified after the last passing test" in stale.primary_blocker


def test_worker_blocker_and_tool_failures_and_warnings_raise_hindrance():
    proof = completion_proof.build_completion_proof(
        run_status="completed",
        steps=[
            {
                "title": "Build",
                "status": "completed",
                "agent_response": "status: completed\nblockers: Missing staging API key",
            }
        ],
        tool_failures=2,
        terminal_warning="Playwright timed out on mobile viewport",
    )

    assert proof.hindrance_score == 30 + 25 + 40
    assert proof.ready_for_autonomous_reply is False
    assert "Missing staging API key" in proof.primary_blocker
    codes = {h["code"] for h in proof.hindrances}
    assert codes == {"worker_blocker", "terminal_warning", "tool_failures"}


def test_recovered_tool_failure_is_forgiven_when_later_test_passes():
    proof = completion_proof.build_completion_proof(
        run_status="completed",
        steps=[{"title": "Build", "status": "completed", "agent_response": "status: completed\nblockers: none"}],
        turn_evidence={
            "last_test": {"name": "pytest", "status": "completed", "exit_code": 0, "timestamp": "2026-12-22T10:00:00+00:00"},
        },
        tool_failures=1,
    )

    assert proof.hindrance_score == 0
    assert proof.ready_for_autonomous_reply is True


# ---------------------------------------------------------------------------
# Phase 2: Risk-calibrated reply policy + 15s veto countdown
# ---------------------------------------------------------------------------


def test_green_proof_low_risk_auto_sends_immediately(db_factory, sent):
    ticket_id = _ticket(db_factory, title="Fix the checkout button")
    green = completion_proof.build_completion_proof(run_status="completed").to_dict()

    result = reply_delivery.deliver_ticket_reply(
        ticket_id,
        "Fixed and checked.",
        completion_proof=green,
    )

    assert result["delivered"] is True
    assert len(sent) == 1


def test_hindrance_proof_blocks_even_short_normal_reply(db_factory, sent, monkeypatch):
    ticket_id = _ticket(db_factory, title="Fix the checkout button")
    captured: list[str] = []

    def _gate(_tool, _channel, _args, _approval_id, summary, **_kwargs):
        captured.append(summary)
        return {"ok": False, "needs_approval": True}

    monkeypatch.setattr("distr.core.workflow.dev_approvals.gate", _gate)
    blocked = completion_proof.build_completion_proof(
        run_status="completed",
        terminal_warning="Database migration dry-run skipped",
    ).to_dict()

    result = reply_delivery.deliver_ticket_reply(
        ticket_id,
        "All done.",
        completion_proof=blocked,
    )

    assert result["delivered"] is False
    assert result["pending_approval"] is True
    assert result["policy_action"] == "gate"
    assert sent == []
    assert any("Database migration dry-run skipped" in s for s in captured)


def test_green_proof_medium_risk_enters_veto_countdown_and_can_be_cancelled(db_factory, sent):
    ticket_id = _ticket(db_factory, title="Fix the checkout button")
    green = completion_proof.build_completion_proof(run_status="completed").to_dict()

    result = reply_delivery.deliver_ticket_reply(
        ticket_id,
        "It is now live in production.",
        completion_proof=green,
        veto_seconds=15,
        start_veto_timer=False,
    )

    assert result["delivered"] is False
    assert result["veto_pending"] is True
    assert result["policy_action"] == "veto_countdown"
    assert sent == []

    cancelled = reply_veto.cancel_reply_veto(result["veto_id"], reason="the owner held it")
    assert cancelled["cancelled"] is True
    assert reply_veto.flush_reply_veto(result["veto_id"])["delivered"] is False
    assert sent == []


def test_green_proof_veto_countdown_flushes_and_delivers_automatically(db_factory, sent):
    ticket_id = _ticket(db_factory, title="Fix the checkout button")
    green = completion_proof.build_completion_proof(run_status="completed").to_dict()

    result = reply_delivery.deliver_ticket_reply(
        ticket_id,
        "It is now live in production.",
        completion_proof=green,
        veto_seconds=0.05,
        start_veto_timer=True,
    )

    assert result["veto_pending"] is True
    veto_id = result["veto_id"]

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and not sent:
        time.sleep(0.02)

    assert len(sent) == 1
    state = reply_veto.get_reply_veto(veto_id)
    assert state is not None and state["status"] == "sent"


def test_critical_ticket_still_gates_even_with_green_proof(db_factory, sent, monkeypatch):
    ticket_id = _ticket(db_factory, title="Add a schema migration for invoices")
    monkeypatch.setattr(
        "distr.core.workflow.dev_approvals.gate",
        lambda *args, **kwargs: {"ok": False, "needs_approval": True},
    )
    green = completion_proof.build_completion_proof(run_status="completed").to_dict()

    result = reply_delivery.deliver_ticket_reply(
        ticket_id,
        "Done.",
        completion_proof=green,
    )

    assert result["delivered"] is False
    assert result["pending_approval"] is True
    assert result["policy_action"] == "gate"
    assert sent == []
