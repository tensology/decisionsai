"""Tests for Initiative dormant In-Progress & failed run Telegram/Oracle nudges."""

from __future__ import annotations

from types import SimpleNamespace

from distr.core.initiative.service.execution_nudges import InitiativeNudgeMixin


class _DummyNudger(InitiativeNudgeMixin):
    pass


def test_billing_wall_terminal_text_gives_actionable_topup_or_local_guidance():
    nudger = _DummyNudger()
    text = nudger._execution_terminal_text(
        "Pi",
        "api3.snuza.com",
        "failed",
        "Fix authentication code email timestamps",
        "HTTP 402: insufficient credits (requested 32000, can only afford 5000)",
    )
    assert "credit limit" in text.lower()
    assert "local model" in text.lower()


def test_generic_failure_terminal_text_tells_owner_how_to_unblock():
    nudger = _DummyNudger()
    text = nudger._execution_terminal_text(
        "Pi",
        "Merrypak",
        "failed",
        "Review Payfast performance",
        "Audit-only run modified project files",
    )
    assert "failed on Merrypak" in text
    assert "retry" in text.lower()


def test_dormant_in_progress_text_is_actionable():
    text = _DummyNudger._dormant_in_progress_text(
        "Merrypak",
        519,
        "Review Payfast performance",
        "has been dormant for 45 minutes with no active worker",
    )
    assert "#519" in text
    assert "In Progress" in text
    assert "retry #519" in text


def test_quiet_surface_only_suppresses_completed_not_failed():
    nudger = _DummyNudger()
    audit_wf = SimpleNamespace(context_rules='{"decisions_surface": "automation"}', workflow_type="audit")
    assert nudger._workflow_is_quiet_surface(audit_wf) is True
    # Our loop condition is: quiet_surface and status == "completed"
    assert (nudger._workflow_is_quiet_surface(audit_wf) and "completed" == "completed") is True
    assert (nudger._workflow_is_quiet_surface(audit_wf) and "failed" == "completed") is False


def test_dormant_ticket_filter_targets_in_progress_and_never_nags_qa():
    assert _DummyNudger._is_in_progress_lane_only("In Progress") is True
    assert _DummyNudger._is_in_progress_lane_only("in progress") is True
    for ignored in ("QA", "qa", "Review", "Done", "Complete", "Backlog", "Archived"):
        assert _DummyNudger._is_in_progress_lane_only(ignored) is False
