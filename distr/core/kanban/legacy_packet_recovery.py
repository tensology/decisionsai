"""Authorize preservation of legacy evidence when a fresh QA run starts."""
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

from distr.core.db import Chat
from distr.core.db.kanban import ProjectExecutionSession
from .validation import CanonicalPacketConflict, ticket_evidence_dir


def _approval_words(ticket_id, digest):
    return f"Preserve validation {digest} and prepare a fresh run for ticket #{ticket_id}"


def _legacy_scope(db, ticket, board_id, project_id, raw):
    try:
        packet = json.loads(raw)
        if (packet["ticket_id"], packet["board_id"], packet["project_id"]) != (ticket.id, board_id, project_id):
            raise ValueError
        session = db.get(ProjectExecutionSession, packet["launch"]["session_id"])
        if (not session or session.ticket_id != ticket.id or session.project_id != project_id
                or session.completed_at is None
                or session.status not in {"completed", "blocked", "failed", "cancelled", "interrupted"}
                or json.loads(session.input_packet or "{}").get("canonical_packet")):
            raise ValueError
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise CanonicalPacketConflict("The legacy packet does not identify a finished unowned execution for this ticket.") from exc


def _check_turn(ticket, turn, digest):
    words = _approval_words(ticket.id, digest)
    if (not ticket.source_chat_id or turn is None or turn.parent_id != ticket.source_chat_id
            or turn.is_hidden or (turn.input or "").strip() != words):
        raise CanonicalPacketConflict(f"The linked owner turn must explicitly say: {words}")


def authorize_legacy_packet_recovery(db, ticket, *, board_id, project_id, turn, packet_sha256):
    """Bind an owner decision to the exact old bytes without changing the active packet."""
    directory = ticket_evidence_dir(ticket.id)
    path = directory / "validation.json"
    if path.is_symlink() or not path.is_file():
        raise CanonicalPacketConflict("There is no regular legacy validation packet to preserve.")
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if packet_sha256 != digest:
        raise CanonicalPacketConflict("The validation packet changed. Review its current digest before approving a fresh run.")
    _legacy_scope(db, ticket, board_id, project_id, raw)
    _check_turn(ticket, turn, digest)
    target = directory / f"legacy-retry-{digest}.json"
    record = {"ticket_id": ticket.id, "board_id": board_id, "project_id": project_id,
              "packet_sha256": digest, "turn_id": turn.id,
              "approved_at_utc": datetime.now(timezone.utc).isoformat()}
    with NamedTemporaryFile(dir=directory, mode="w", encoding="utf-8", delete=False) as output:
        json.dump(record, output, sort_keys=True)
    temporary = Path(output.name)
    try:
        from .evidence_files import replace_evidence_bytes

        if target.exists():
            raise FileExistsError(str(target))
        replace_evidence_bytes(target, temporary.read_bytes())
    except FileExistsError as exc:
        if target.is_symlink():
            raise CanonicalPacketConflict("The recovery authorization is not a regular record.") from exc
        try:
            previous = json.loads(target.read_bytes())
            if not isinstance(previous, dict):
                raise ValueError
        except (OSError, ValueError) as error:
            raise CanonicalPacketConflict("The recovery authorization is unreadable.") from error
        if any(previous.get(key) != record[key] for key in ("ticket_id", "board_id", "project_id", "packet_sha256", "turn_id")):
            raise CanonicalPacketConflict("This legacy packet already has a different recovery authorization.") from exc
    finally:
        temporary.unlink()
    return {"packet_sha256": digest, "turn_id": turn.id}


def read_legacy_packet_recovery(db, ticket, project_id, path, raw):
    """Recheck the owner turn and ticket binding at the moment of a fresh launch."""
    digest = hashlib.sha256(raw).hexdigest()
    receipt = path.with_name(f"legacy-retry-{digest}.json")
    if not receipt.exists():
        return None
    if receipt.is_symlink():
        raise CanonicalPacketConflict("The recovery authorization is not a regular record.")
    try:
        stored = receipt.read_bytes()
        record = json.loads(stored)
        if not isinstance(record, dict):
            raise ValueError
    except (OSError, ValueError) as exc:
        raise CanonicalPacketConflict("The recovery authorization is unreadable.") from exc
    if (not ticket or not ticket.lane or
            (record.get("ticket_id"), record.get("board_id"), record.get("project_id"), record.get("packet_sha256"))
            != (ticket.id, ticket.lane.board_id, project_id, digest)
            or type(record.get("turn_id")) is not int):
        raise CanonicalPacketConflict("The recovery authorization does not match this ticket and packet.")
    _legacy_scope(db, ticket, ticket.lane.board_id, project_id, raw)
    _check_turn(ticket, db.get(Chat, record["turn_id"]), digest)
    return {"file": receipt.name, "sha256": hashlib.sha256(stored).hexdigest()}


def describe_legacy_packet_recovery(db, ticket, *, board_id, project_id, packet_sha256):
    """Return the board action state for the exact currently displayed packet."""
    if not ticket.source_chat_id or not packet_sha256 or not project_id:
        return None
    path = ticket_evidence_dir(ticket.id) / "validation.json"
    if path.is_symlink() or not path.is_file():
        return None
    try:
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != packet_sha256:
            return None
        _legacy_scope(db, ticket, board_id, project_id, raw)
        prepared = read_legacy_packet_recovery(db, ticket, project_id, path, raw) is not None
    except (OSError, ValueError):
        return None
    words = _approval_words(ticket.id, packet_sha256)
    turn = db.query(Chat.id).filter_by(
        parent_id=ticket.source_chat_id, is_hidden=False, input=words,
    ).order_by(Chat.id.desc()).first()
    return {"packet_sha256": packet_sha256, "source_chat_id": ticket.source_chat_id,
            "approval_text": words, "turn_id": turn.id if turn else None, "prepared": prepared}
