"""Ticket #473 loop: initiative must not re-propose tickets whose previous
execution is marked failed (request_precondition: review before retrying) or
that carry an explicit automatic-dispatch hold."""
import json
from types import SimpleNamespace

from distr.core.initiative import work_scanner as ws


def _cli_ticket(tid, status="", hold=""):
    return {
        "id": tid,
        "title": f"Ticket {tid}",
        "workflow_status": status,
        "dispatch_hold": hold,
        "linked_workflow_id": None,
        "linked_project_id": 2,
        "send_to_cli": True,
    }


def _board(current=None, backlog=None):
    return {
        "id": 2,
        "name": "Storefront",
        "description": "",
        "source_lane": "In Progress",
        "lanes": [
            {"id": 65, "name": "Backlog", "tickets": backlog or []},
            {"id": 66, "name": "In Progress", "tickets": current or []},
        ],
    }


def _proposals(board):
    scan = {"proposals": []}
    ws._add_board_proposals(scan, board)
    return scan["proposals"]


def _cli_ids(board):
    return [p["payload"]["ticket_ids"] for p in _proposals(board) if p["action_type"] == "project_cli_task"]


def test_failed_ticket_in_progress_is_not_proposed():
    assert _cli_ids(_board(current=[_cli_ticket(473, "failed")])) == []


def test_failed_ticket_in_backlog_is_not_proposed():
    assert _cli_ids(_board(backlog=[_cli_ticket(473, "Failed")])) == []


def test_failed_ticket_does_not_starve_next_runnable_ticket():
    board = _board(current=[_cli_ticket(473, "failed")], backlog=[_cli_ticket(480, "")])
    assert _cli_ids(board) == [[480]]


def test_held_ticket_is_not_proposed():
    hold = "Awaiting verified replacement addresses for two bounced vouchers."
    assert _cli_ids(_board(backlog=[_cli_ticket(473, "", hold)])) == []


def test_cleared_failed_state_is_proposed_again():
    # Once a human reviews and clears the failed state, the ticket is eligible.
    assert _cli_ids(_board(current=[_cli_ticket(473, "")])) == [[473]]


def test_ticket_row_carries_recorded_dispatch_hold():
    notes = json.dumps({"automatic_dispatch_hold": {"reason": "Awaiting verified replacement addresses."}})
    ticket = SimpleNamespace(
        id=473, title="t", description="", priority="medium", workflow_status="failed",
        linked_workflow_id=None, linked_project_id=2, send_to_cli=True, created_date=None,
        context_notes=notes,
    )
    board = SimpleNamespace(default_workflow_id=None, default_project_id=2, send_to_cli=False)
    row = ws._ticket_row(ticket, "In Progress", board)
    assert row["dispatch_hold"] == "Awaiting verified replacement addresses."
    ticket.context_notes = "{}"
    assert ws._ticket_row(ticket, "In Progress", board)["dispatch_hold"] == ""


def test_fresh_scan_after_restart_still_skips_failed_ticket(monkeypatch):
    # The proposal cooldown is in-memory, so a restart forgets it. Candidate
    # selection itself must exclude the failed ticket on a fresh scan.
    board = _board(current=[_cli_ticket(473, "failed")])
    monkeypatch.setattr(ws, "_scan_local_boards", lambda scan, settings: (
        scan["boards"].append(board), ws._add_board_proposals(scan, board)))
    for name in ("_scan_external_boards", "_scan_whatsapp", "_scan_telegram", "_scan_email",
                 "_scan_advanced_work_connectors"):
        if hasattr(ws, name):
            monkeypatch.setattr(ws, name, lambda *a, **k: None)
    monkeypatch.setattr(ws, "_apply_project_scope", lambda scan: None)
    scan = ws.build_work_scan({})
    assert not [p for p in scan["proposals"] if p.get("action_type") == "project_cli_task"]
