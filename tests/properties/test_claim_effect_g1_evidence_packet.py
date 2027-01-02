"""Claim-versus-effect properties for the G1 close-out gate.

A complete run evidence packet (tests executed and passed, diff present, exit
codes recorded) lets G1 pass. Missing or failed evidence still blocks. Protected
tickets keep the full independent packet path.
"""
from __future__ import annotations

from types import SimpleNamespace

import uuid

import pytest
from hypothesis import HealthCheck, given, settings as hyp_settings
from hypothesis import strategies as st

from distr.core.kanban import validation
from distr.core.kanban.run_evidence import (
    build_canonical_evidence_packet,
    collect_run_evidence,
    ensure_canonical_evidence_packet,
    evidence_is_complete,
)

_HYP = dict(
    max_examples=40,
    deadline=None,
    database=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)


def _ticket(**fields):
    base = {"title": "Fix widget export", "description": "Implement the export.", "context_notes": "{}"}
    base.update(fields)
    return SimpleNamespace(**base)


def _complete_packet():
    return {
        "status": "completed",
        "verification": {
            "status": "passed",
            "checks": [{"check": "pytest -q", "status": "passed", "exit_code": 0}],
        },
        "workspace_state_delta": {"changed": True},
        "changes": {"files": ["app.py"]},
    }


@hyp_settings(**_HYP)
@given(
    tests_passed=st.booleans(),
    diff_present=st.booleans(),
    exit_recorded=st.booleans(),
    tests_ran=st.booleans(),
)
def test_g1_complete_evidence_passes_incomplete_blocks(
    tmp_path, monkeypatch, tests_passed, diff_present, exit_recorded, tests_ran,
):
    evidence_dir = tmp_path / f"ev-{uuid.uuid4().hex}"
    evidence_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DECISIONS_EVIDENCE_DIR", str(evidence_dir))
    ticket_id = 91
    output = {
        "status": "completed",
        "verification": {
            "status": "passed" if tests_passed and tests_ran else ("failed" if tests_ran else "not_run"),
            "checks": (
                [{
                    "check": "pytest -q",
                    "status": "passed" if tests_passed else "failed",
                    "exit_code": (0 if tests_passed else 1) if exit_recorded else None,
                }]
                if tests_ran
                else []
            ),
        },
        "workspace_state_delta": {"changed": bool(diff_present)},
        "changes": {"files": ["app.py"] if diff_present else []},
    }
    evidence = collect_run_evidence(ticket_id, output_packet=output)
    complete = bool(tests_ran and tests_passed and diff_present and exit_recorded)
    assert evidence_is_complete(evidence) is complete
    ticket = _ticket()
    if complete:
        packet = build_canonical_evidence_packet(ticket_id, ticket=ticket, evidence=evidence)
        assert packet is not None
        assert validation.require_validation_lane(ticket_id, "QA", ticket=ticket) is True
    else:
        with pytest.raises(validation.ValidationBlocked, match="canonical evidence packet"):
            validation.require_validation_lane(ticket_id, "QA", ticket=ticket)


def test_g1_protected_ticket_is_not_bypassed_by_run_evidence(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_EVIDENCE_DIR", str(tmp_path))
    ticket = _ticket(context_notes='{"contract": {"defect": true, "visual": false, "high_risk": true, "read_only": false}}')
    evidence = collect_run_evidence(12, output_packet=_complete_packet())
    assert evidence_is_complete(evidence)
    assert ensure_canonical_evidence_packet(12, ticket=ticket) is None
    with pytest.raises(validation.ValidationBlocked, match="canonical evidence packet"):
        validation.require_validation_lane(12, "QA", ticket=ticket)


def test_g1_failed_tests_still_block(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_EVIDENCE_DIR", str(tmp_path))
    output = _complete_packet()
    output["verification"] = {
        "status": "failed",
        "checks": [{"check": "pytest -q", "status": "failed", "exit_code": 1}],
    }
    evidence = collect_run_evidence(44, output_packet=output)
    assert evidence_is_complete(evidence) is False
    with pytest.raises(validation.ValidationBlocked, match="canonical evidence packet"):
        validation.require_validation_lane(44, "QA", ticket=_ticket())
