"""Operator-reviewed evidence for changes already shipped outside a Decisions launch."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def _signature(payload):
    from distr.gui.web.security import get_internal_api_token

    return hmac.new(
        get_internal_api_token().encode(), b"verified-release-v1\0" + _canonical(payload), hashlib.sha256,
    ).hexdigest()


def _scope(ticket, board_id, project_id):
    return {
        "ticket_id": ticket.id,
        "board_id": board_id,
        "project_id": project_id,
        "created_at": ticket.created_date.isoformat() if ticket.created_date else None,
        "brief_sha256": hashlib.sha256(_canonical([ticket.title, ticket.description])).hexdigest(),
    }


def _receipt_path(ticket_id, target):
    from .validation import ticket_evidence_dir

    return ticket_evidence_dir(ticket_id) / f"verified-release-{target}.json"


def _reviewed_notes(ticket, keys):
    notes = json.loads(ticket.context_notes or "{}")
    if not isinstance(keys, list) or not keys or not all(isinstance(key, str) and key in notes for key in keys):
        raise ValueError("Select existing evidence notes on this ticket.")
    return {key: notes[key] for key in keys}


def read_verified_release(ticket, *, board_id, project_id, target="complete"):
    """Verify the operator receipt still describes this exact ticket and evidence."""
    if ticket is None or board_id is None or project_id is None or target not in {"qa", "complete"}:
        return None
    try:
        receipt = json.loads(_receipt_path(ticket.id, target).read_bytes())
        payload = receipt["payload"]
        if not hmac.compare_digest(receipt["signature"], _signature(payload)):
            return None
        if payload["target"] != target or payload["scope"] != _scope(ticket, board_id, project_id):
            return None
        if payload["notes_sha256"] != hashlib.sha256(
            _canonical(_reviewed_notes(ticket, payload["note_keys"])),
        ).hexdigest():
            return None
        return payload
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def record_verified_release(ticket, project, *, board_id, revision, target, note_keys, review, owner_request):
    """Record a local operator's release review through a separate, immutable evidence path."""
    from .validation import _COMMIT

    if target not in {"qa", "complete"} or not _COMMIT.fullmatch(revision):
        raise ValueError("Use a full deployed Git revision and a QA or Complete outcome.")
    if not all(isinstance(value, str) and value.strip() for value in (review, owner_request)):
        raise ValueError("The operator review and the owner's instruction are required.")
    if project is None or not project.folder_location or not Path(project.folder_location).is_dir():
        raise ValueError("The ticket must have a resolvable project checkout.")
    board = ticket.lane.board if ticket.lane else None
    if (not board or board.archived or board.id != board_id or ticket.merged_into_ticket_id
            or (ticket.linked_project_id or board.default_project_id) != project.id):
        raise ValueError("The review must match the active ticket's board and project.")
    result = subprocess.run(
        ["git", "-C", project.folder_location, "cat-file", "-t", revision],
        capture_output=True, text=True, timeout=8, check=False,
    )
    if result.returncode or result.stdout.strip() != "commit":
        raise ValueError("The deployed revision cannot be verified in this project's Git history.")
    notes = _reviewed_notes(ticket, note_keys)
    payload = {
        "scope": _scope(ticket, board_id, project.id),
        "revision": revision,
        "target": target,
        "note_keys": sorted(notes),
        "notes_sha256": hashlib.sha256(_canonical(notes)).hexdigest(),
        "review": review.strip(),
        "owner_request": owner_request.strip(),
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    }
    path = _receipt_path(ticket.id, target)
    if existing := read_verified_release(ticket, board_id=board_id, project_id=project.id, target=target):
        if all(value == existing.get(key) for key, value in payload.items() if key != "recorded_at"):
            return existing
    path.parent.mkdir(parents=True, exist_ok=True)
    data = _canonical({"payload": payload, "signature": _signature(payload)}) + b"\n"
    if path.exists() and not path.is_symlink():
        from .evidence_files import archive_previous

        archive_previous(path)
    with NamedTemporaryFile(dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        output.write(data)
    try:
        os.replace(temporary, path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return payload


def move_reviewed_release(db, ticket, *, target):
    """Apply an explicitly reviewed release using the standard validation and lane history."""
    from sqlalchemy import func

    from distr.core.db.kanban import KanbanTicket
    from .lane_history import record_lane_change
    from .project_watchdog import active_ticket_ids
    from .validation import _COMPLETE_NAMES, _QA_NAMES, ValidationBlocked, require_validation_lane

    if target not in {"qa", "complete"}:
        raise ValueError("Use a QA or Complete outcome.")
    current = ticket.lane
    board = current.board if current else None
    if not board or board.archived or ticket.merged_into_ticket_id:
        raise ValidationBlocked("Only an active, unmerged board ticket can move.")
    if ticket.id in active_ticket_ids(db, board.id):
        raise ValidationBlocked("Wait for the active ticket execution before changing its lane.")
    project_id = ticket.linked_project_id or board.default_project_id
    receipt = read_verified_release(ticket, board_id=board.id, project_id=project_id, target=target)
    if not receipt:
        raise ValidationBlocked("The requested lane has no matching operator release review.")
    names = _QA_NAMES if target == "qa" else _COMPLETE_NAMES
    lane = next((candidate for candidate in board.lanes if candidate.name.strip().lower() in names), None)
    if lane is None:
        raise ValidationBlocked("The board does not have the requested lane.")
    require_validation_lane(ticket.id, lane.name, previous_lane=current.name,
                            board_id=board.id, project_id=project_id, ticket=ticket)
    if lane.id == current.id:
        return lane.name
    max_position = db.query(func.max(KanbanTicket.position)).filter(KanbanTicket.lane_id == lane.id).scalar()
    ticket.lane_id = lane.id
    ticket.position = (max_position + 1) if max_position is not None else 0
    lane_change = record_lane_change(
        db, ticket.id, from_lane=current.name, to_lane=lane.name, actor="operator",
        reason=f"Owner-authorized review of deployed release {receipt['revision'][:12]}",
        source="verified_release", publish_change=False,
    )
    if target == "qa":
        from distr.core.incoming.telegram_updates import retain_qa_handoff

        retain_qa_handoff(db, ticket, lane_change)
    return lane.name
