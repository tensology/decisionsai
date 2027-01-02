"""Build a canonical evidence packet from a finished Development run.

G1 still blocks when tests were not run, tests failed, no diff is present, or
exit codes were not recorded. Protected and approval-gated tickets keep the
full independent close-out path.
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

RUN_EVIDENCE_SCHEMA = "run_evidence_v1"


def _json(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    try:
        payload = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _ticket_notes(ticket: Any) -> dict[str, Any]:
    raw = ticket.get("context_notes") if isinstance(ticket, dict) else getattr(ticket, "context_notes", None)
    return _json(raw)


def ticket_is_protected_closeout(ticket: Any) -> bool:
    """Protected or approval-gated work must keep the full independent packet path."""
    if ticket is None:
        return False
    try:
        from distr.core.kanban.canonical_launch import has_canonical_contract

        if has_canonical_contract(ticket):
            return True
    except Exception:
        pass
    notes = _ticket_notes(ticket)
    contract = notes.get("contract") if isinstance(notes.get("contract"), dict) else {}
    if contract.get("high_risk") is True or notes.get("high_risk") is True:
        return True
    if notes.get("approval_required") is True or notes.get("requires_approval") is True:
        return True
    policy = notes.get("requested_execution_policy") if isinstance(notes.get("requested_execution_policy"), dict) else {}
    if policy.get("approval_required") is True or policy.get("requires_approval") is True:
        return True
    source = str(
        (ticket.get("external_source") if isinstance(ticket, dict) else getattr(ticket, "external_source", ""))
        or ""
    ).strip().lower()
    if source == "tensology":
        return True
    return False


def _checks_from_verification(verification: Any) -> list[dict[str, Any]]:
    if not isinstance(verification, dict):
        return []
    rows = verification.get("checks") or verification.get("history") or []
    checks = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        checks.append({
            "check": str(row.get("check") or row.get("command") or ""),
            "status": str(row.get("status") or ""),
            "exit_code": row.get("exit_code"),
        })
    return checks


def _diff_present(packet: dict[str, Any]) -> bool:
    delta = packet.get("workspace_state_delta")
    if isinstance(delta, dict) and delta.get("changed"):
        return True
    changes = packet.get("changes")
    if isinstance(changes, dict):
        files = changes.get("files") or changes.get("changed") or []
        if files:
            return True
        if changes.get("diff") or changes.get("patch"):
            return True
    if packet.get("diff") or packet.get("patch"):
        return True
    outcome = packet.get("completion_review") if isinstance(packet.get("completion_review"), dict) else {}
    if int(outcome.get("git_change_count") or 0) > 0:
        return True
    before, after = packet.get("git_status_before"), packet.get("git_status_after")
    return bool(after) and before != after


def collect_run_evidence(
    ticket_id: int,
    *,
    session_row: Any = None,
    output_packet: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Collect tests, diff, and exit codes from the latest finished run."""
    packet = dict(output_packet or {})
    if session_row is not None and not packet:
        packet = _json(getattr(session_row, "output_packet", None))
    if session_row is None and not packet:
        try:
            from distr.core.db import get_session
            from distr.core.db.kanban import ProjectExecutionSession

            with get_session() as db:
                session_row = (
                    db.query(ProjectExecutionSession)
                    .filter(ProjectExecutionSession.ticket_id == int(ticket_id))
                    .order_by(ProjectExecutionSession.id.desc())
                    .first()
                )
                if session_row is not None:
                    packet = _json(session_row.output_packet)
        except Exception:
            logger.debug("Could not load execution evidence for ticket %s", ticket_id, exc_info=True)
            packet = {}

    review = packet.get("completion_review") if isinstance(packet.get("completion_review"), dict) else {}
    verification = packet.get("verification") or review.get("verification") or {}
    checks = _checks_from_verification(verification)
    tests_executed = bool(checks)
    exit_codes_recorded = tests_executed and all(type(row.get("exit_code")) is int for row in checks)
    tests_passed = bool(
        tests_executed
        and str((verification or {}).get("status") or "") == "passed"
        and all(row.get("status") == "passed" and row.get("exit_code") == 0 for row in checks)
    )
    tests_failed = any(row.get("status") == "failed" or (type(row.get("exit_code")) is int and row.get("exit_code") != 0) for row in checks)
    diff_present = _diff_present(packet) or _diff_present(review)
    return {
        "ticket_id": int(ticket_id),
        "session_id": getattr(session_row, "id", None) if session_row is not None else packet.get("execution_session_id"),
        "tests_executed": tests_executed,
        "tests_passed": tests_passed,
        "tests_failed": tests_failed,
        "exit_codes_recorded": exit_codes_recorded,
        "diff_present": diff_present,
        "checks": checks,
        "verification_status": str((verification or {}).get("status") or ""),
        "run_status": str(getattr(session_row, "status", "") or packet.get("status") or ""),
    }


def evidence_is_complete(evidence: dict[str, Any] | None) -> bool:
    """Complete evidence means tests ran and passed, a diff exists, and exit codes were recorded."""
    evidence = evidence or {}
    return bool(
        evidence.get("tests_executed")
        and evidence.get("tests_passed")
        and not evidence.get("tests_failed")
        and evidence.get("exit_codes_recorded")
        and evidence.get("diff_present")
    )


def build_canonical_evidence_packet(
    ticket_id: int,
    *,
    ticket: Any = None,
    board_id: int | None = None,
    project_id: int | None = None,
    evidence: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Write validation.json from complete run evidence. Returns the packet or None."""
    from distr.core.kanban.validation import ticket_evidence_dir

    evidence = evidence or collect_run_evidence(ticket_id)
    if not evidence_is_complete(evidence):
        return None
    directory = ticket_evidence_dir(ticket_id)
    directory.mkdir(parents=True, exist_ok=True)
    packet = {
        "schema_version": RUN_EVIDENCE_SCHEMA,
        "ticket_id": int(ticket_id),
        "board_id": board_id,
        "project_id": project_id,
        "built_from_run": True,
        "built_at_utc": datetime.now(timezone.utc).isoformat(),
        "tests_executed": True,
        "tests_passed": True,
        "exit_codes_recorded": True,
        "diff_present": True,
        "checks": list(evidence.get("checks") or []),
        "session_id": evidence.get("session_id"),
        "run_status": evidence.get("run_status") or "completed",
    }
    raw = json.dumps(packet, ensure_ascii=False, sort_keys=True).encode()
    path = directory / "validation.json"
    if path.exists():
        try:
            existing = json.loads(path.read_bytes())
        except (OSError, ValueError):
            existing = None
        if isinstance(existing, dict) and existing.get("schema_version") != RUN_EVIDENCE_SCHEMA:
            # A full independent packet already owns this ticket.
            return existing
    from distr.core.kanban.evidence_files import replace_evidence_bytes

    replace_evidence_bytes(path, raw)
    digest = hashlib.sha256(raw).hexdigest()
    packet["packet_sha256"] = digest
    logger.info("Built canonical run-evidence packet for ticket %s", ticket_id)
    return packet


def inspect_run_evidence_packet(packet: dict[str, Any], *, ticket_id: int) -> dict[str, Any]:
    """Evaluate a run-evidence packet for G1."""
    gates = dict.fromkeys(("G1", "G2", "G3", "G4", "G5", "G6"), "pending")
    if packet.get("ticket_id") != ticket_id:
        return {
            "gates": gates,
            "state": "blocked",
            "stopped_at": "G1",
            "reason": "The evidence packet belongs to a different ticket.",
            "packet_kind": "run_evidence",
        }
    complete = bool(
        packet.get("tests_executed")
        and packet.get("tests_passed")
        and packet.get("exit_codes_recorded")
        and packet.get("diff_present")
        and packet.get("checks")
    )
    if not complete:
        gates["G1"] = "blocked"
        return {
            "gates": gates,
            "state": "blocked",
            "stopped_at": "G1",
            "reason": "G1: Implementation close-out requires a canonical evidence packet.",
            "packet_kind": "run_evidence",
        }
    for gate in ("G1", "G2", "G3", "G4", "G5"):
        gates[gate] = "pass"
    return {
        "gates": gates,
        "state": "ready_for_qa",
        "stopped_at": "G6",
        "reason": "",
        "run_status": packet.get("run_status"),
        "execution_session_id": packet.get("session_id"),
        "packet_kind": "run_evidence",
    }


def ensure_canonical_evidence_packet(
    ticket_id: int,
    *,
    ticket: Any = None,
    board_id: int | None = None,
    project_id: int | None = None,
) -> dict[str, Any] | None:
    """Build a packet from the run when evidence is complete and the ticket is not protected."""
    if ticket_is_protected_closeout(ticket):
        return None
    evidence = collect_run_evidence(ticket_id)
    if not evidence_is_complete(evidence):
        return None
    return build_canonical_evidence_packet(
        ticket_id,
        ticket=ticket,
        board_id=board_id,
        project_id=project_id,
        evidence=evidence,
    )
