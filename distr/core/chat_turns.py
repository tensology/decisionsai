"""Durable lifecycle ledger for multi-stage chat turns.

This module is deliberately UI- and provider-agnostic.  A turn is identified
by the ``Chat`` row containing the user's message; providers, workflows and
tools all project concise activity into the same ordered ledger.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from pathlib import Path
from typing import Any, Iterable, Optional

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from distr.core.db import Chat, ChatTurnEvent, get_session
from distr.core.db.time import utc_now_naive

logger = logging.getLogger(__name__)

EVENT_TYPES = {
    "turn_started",
    "acknowledgment",
    "pre_tool_message",
    "tool_started",
    "tool_completed",
    "tool_failed",
    "synthesis_started",
    "turn_steered",
    "turn_completed",
    "turn_failed",
    "turn_cancelled",
}
TERMINAL_TURN_TYPES = {"turn_completed", "turn_failed", "turn_cancelled"}
TERMINAL_STATUSES = {"completed", "failed", "cancelled", "skipped", "passed"}

_SECRET_KEY_RE = re.compile(
    r"(?i)(api[_-]?key|authorization|token|secret|password|passwd|cookie|credential|private[_-]?key)"
)
_SECRET_VALUE_RE = re.compile(
    r"(?i)(bearer\s+)[a-z0-9._~+/=-]+|"
    r"\b(sk-[a-z0-9_-]{12,}|xox[baprs]-[a-z0-9-]{12,}|gh[pousr]_[a-z0-9]{12,})\b"
)
_ASSIGNMENT_RE = re.compile(
    r"(?i)\b(api[_-]?key|token|secret|password|passwd|authorization)\s*[:=]\s*([^\s,;]+)"
)
_ABS_PATH_RE = re.compile(r"(?<![\w.])(?:/Users|/home|/var|/tmp|/[A-Za-z][\w.-]*)/(?:[^\s'\"<>]+)")
_WIN_PATH_RE = re.compile(r"\b[A-Za-z]:\\(?:[^\s'\"<>]+)")


def _root_and_turn(session, chat_id: int, turn_id: Optional[int] = None) -> tuple[int, Optional[int]]:
    row = session.get(Chat, int(chat_id))
    if not row:
        return int(chat_id), None
    root = row
    guard = 0
    while root.parent_id is not None and guard < 64:
        guard += 1
        parent = session.get(Chat, int(root.parent_id))
        if not parent:
            break
        root = parent
    if turn_id is not None:
        candidate = session.get(Chat, int(turn_id))
        if candidate:
            candidate_root, _ = _root_and_turn(session, int(candidate.id), None)
            if candidate_root == int(root.id):
                return int(root.id), int(candidate.id)
        return int(root.id), None
    try:
        params = json.loads(root.params or "{}")
    except (TypeError, json.JSONDecodeError):
        params = {}
    active = params.get("active_turn_chat_row_id") if isinstance(params, dict) else None
    try:
        return int(root.id), int(active) if active is not None else None
    except (TypeError, ValueError):
        return int(root.id), None


def resolve_active_chat_turn_row_id(chat_id: int) -> Optional[int]:
    """Return the durable message-row identity for a chat's active turn.

    Browser delivery can arrive through WebSocket and polling in either order.
    Exposing the persisted row id lets the client reconcile those paths without
    treating message text as identity.
    """
    try:
        with get_session() as session:
            _root_id, turn_id = _root_and_turn(session, int(chat_id))
            return int(turn_id) if turn_id is not None else None
    except (TypeError, ValueError):
        return None


def redact_text(value: Any, *, limit: int = 8000, preserve_paths: bool = False) -> str:
    """Return a bounded human-readable value safe for persistence/broadcast."""
    if value is None:
        return ""
    text = str(value).replace("\x00", "").replace("\r\n", "\n").strip()
    from distr.core.secret_redaction import redact_secrets

    text = redact_secrets(text)
    text = _SECRET_VALUE_RE.sub(lambda m: ((m.group(1) or "") if m.lastindex else "") + "[redacted]", text)
    text = _ASSIGNMENT_RE.sub(lambda m: f"{m.group(1)}=[redacted]", text)
    if not preserve_paths:
        text = _ABS_PATH_RE.sub("[local path]", text)
        text = _WIN_PATH_RE.sub("[local path]", text)
    if len(text) > limit:
        text = text[: max(0, limit - 28)].rstrip() + "\n… [truncated for safety]"
    return text


def redact_metadata(value: Any, *, depth: int = 0) -> Any:
    if depth > 5:
        return "[truncated]"
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for raw_key, raw_value in list(value.items())[:80]:
            key = str(raw_key)[:120]
            if _SECRET_KEY_RE.search(key) or key.lower() in {"prompt", "raw_prompt", "system_prompt", "arguments", "args"}:
                result[key] = "[redacted]"
            else:
                result[key] = redact_metadata(raw_value, depth=depth + 1)
        return result
    if isinstance(value, (list, tuple, set)):
        return [redact_metadata(item, depth=depth + 1) for item in list(value)[:80]]
    if isinstance(value, (str, Path)):
        return redact_text(value, limit=1000)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact_text(value, limit=1000)


def _managed_review_id(metadata):
    request = metadata.get('approval_request') if isinstance(metadata, dict) else None
    details = request.get('details') if isinstance(request, dict) else None
    if (isinstance(details, dict) and isinstance(details.get('workflow'), dict)
            and request.get('tool') == 'reply_delivery'):
        return request.get('request_id')
    return None


def _project_managed_review(event, metadata, requests=None):
    """Approval content comes from its full review row, never a redacted log."""
    request_id = _managed_review_id(metadata)
    if not request_id:
        return metadata
    from distr.core.db import DevApprovalRequest
    from distr.core.workflow.dev_approvals import request_view
    from sqlalchemy.orm import object_session
    row = None
    if requests is not None:
        row = requests.get(request_id)
    else:
        session = object_session(event)
        if session is not None:
            row = session.query(DevApprovalRequest).filter_by(request_id=request_id).first()
    if (row is not None and row.tool == 'reply_delivery'
            and row.chat_id == event.chat_id and row.turn_id == event.turn_id):
        view = request_view(row, receipt_session=object_session(row))
        if _managed_review_id({'approval_request': view}) == request_id:
            return {**metadata, 'approval_request': view}
    # Never enable an approval based on truncated, missing or another chat's data.
    return {**metadata, 'approval_request': {**metadata['approval_request'], 'review_unavailable': True}}


def _event_payload(event: ChatTurnEvent, *, approval_requests=None) -> dict[str, Any]:
    try:
        metadata = json.loads(event.metadata_json or "{}")
    except (TypeError, json.JSONDecodeError):
        metadata = {}
    metadata = _project_managed_review(event, metadata, approval_requests)
    created = event.created_date.isoformat() if event.created_date else None
    modified = event.modified_date.isoformat() if event.modified_date else created
    completed = event.completed_date.isoformat() if event.completed_date else None
    return {
        "chat_id": int(event.chat_id),
        "turn_id": int(event.turn_id),
        "sequence": int(event.sequence),
        "event_id": event.event_id,
        "event_type": event.event_type,
        "status": event.status,
        "title": event.title or "",
        "summary": event.summary or "",
        "detail": event.detail or "",
        "metadata": metadata if isinstance(metadata, dict) else {},
        "timestamp": created,
        "updated_at": modified,
        "completed_at": completed,
    }


def _broadcast(payload: dict[str, Any]) -> None:
    envelope = {"type": "turn_event", "event": "turn_event", **payload}
    try:
        from distr.gui.web.routes.chat import publish_chat_event_threadsafe

        publish_chat_event_threadsafe(envelope)
    except Exception:
        # Persistence is authoritative. GET recovery handles a stopped web server,
        # startup races, dropped sockets and tests without an embedded server.
        logger.debug("Turn event persisted without live broadcast", exc_info=True)


def _report_turn_progress(payload: dict[str, Any], source_platform: str) -> None:
    from distr.core.initiative import job_progress
    from distr.core.signals import get_agent_event_queue

    if source_platform != "remote":
        job_progress.on_chat_turn_event(payload)
        return

    event_type = payload["event_type"]
    if event_type not in job_progress.REMOTE_CHAT_PROGRESS:
        return
    progress = {key: payload[key] for key in ("chat_id", "turn_id", "event_type")}
    queue = get_agent_event_queue()
    if queue is None:
        job_progress.on_remote_chat_turn_event(progress)
    else:
        queue.put(("remote_chat_turn_progress", progress), block=False)


def create_event(
    chat_id: int,
    event_type: str,
    *,
    turn_id: Optional[int] = None,
    status: str = "running",
    title: str = "",
    summary: str = "",
    detail: str = "",
    metadata: Optional[dict[str, Any]] = None,
    event_id: Optional[str] = None,
    broadcast: bool = True,
    transcript_notice: str = "",
    transcript_workflow_run_id: int | None = None,
    expected_root_scope: tuple[int, int | None] | None = None,
) -> Optional[dict[str, Any]]:
    if event_type not in EVENT_TYPES:
        raise ValueError(f"Unsupported chat turn event type: {event_type}")
    is_terminal = event_type in TERMINAL_TURN_TYPES
    if transcript_notice and not is_terminal:
        raise ValueError("A transcript notice requires a terminal turn event")
    for attempt in range(5):
        try:
            notice_id = None
            with get_session() as session:
                if is_terminal and session.get_bind().dialect.name == "sqlite":
                    session.connection().exec_driver_sql("BEGIN IMMEDIATE")
                root_id, resolved_turn_id = _root_and_turn(session, int(chat_id), turn_id)
                if resolved_turn_id is None:
                    return None
                if expected_root_scope is not None:
                    root = session.get(Chat, root_id)
                    turn = session.get(Chat, resolved_turn_id)
                    if (root is None or root.parent_id is not None
                            or (root_id, root.project_id) != expected_root_scope or turn is None
                            or (turn.id != root_id and turn.parent_id != root_id)):
                        return None
                if is_terminal:
                    existing = session.query(ChatTurnEvent).filter(
                        ChatTurnEvent.chat_id == root_id,
                        ChatTurnEvent.turn_id == resolved_turn_id,
                        ChatTurnEvent.event_type.in_(TERMINAL_TURN_TYPES),
                    ).first()
                    if existing:
                        return _event_payload(existing)
                    event_id = f"cte_terminal_{root_id}_{resolved_turn_id}"
                if event_id:
                    existing = (
                        session.query(ChatTurnEvent)
                        .filter(ChatTurnEvent.event_id == str(event_id))
                        .first()
                    )
                    if existing:
                        payload = _event_payload(existing)
                        return payload
                sequence = int(
                    session.query(func.coalesce(func.max(ChatTurnEvent.sequence), 0))
                    .filter(
                        ChatTurnEvent.chat_id == root_id,
                        ChatTurnEvent.turn_id == resolved_turn_id,
                    )
                    .scalar()
                    or 0
                ) + 1
                now = utc_now_naive()
                row = ChatTurnEvent(
                    chat_id=root_id,
                    turn_id=resolved_turn_id,
                    sequence=sequence,
                    event_id=str(event_id or f"cte_{uuid.uuid4().hex}"),
                    event_type=event_type,
                    status=(status or "running")[:24],
                    title=redact_text(title, limit=240),
                    summary=redact_text(summary, limit=1200),
                    detail=redact_text(detail, limit=8000),
                    metadata_json=json.dumps(redact_metadata(metadata or {}), ensure_ascii=False),
                    created_date=now,
                    modified_date=now,
                    completed_date=now if status in TERMINAL_STATUSES else None,
                )
                session.add(row)
                if is_terminal:
                    root = session.get(Chat, root_id)
                    if root is not None:
                        _clear_active_pointer(root, resolved_turn_id)
                        if transcript_notice.strip():
                            from distr.core.chat import _assistant_notice_row

                            notice = _assistant_notice_row(root, transcript_notice.strip())
                            if transcript_workflow_run_id is not None:
                                notice.params = json.dumps({"workflow_reply": {
                                    "run_id": transcript_workflow_run_id, "turn_id": resolved_turn_id,
                                }})
                            session.add(notice)
                            root.modified_date = notice.modified_date
                            session.flush()
                            notice_id = notice.id
                turn = session.get(Chat, resolved_turn_id)
                try:
                    source = json.loads(turn.params or "{}").get("source_platform", "")
                except (AttributeError, TypeError, json.JSONDecodeError):
                    source = ""
                session.commit()
                session.refresh(row)
                payload = _event_payload(row)
            if notice_id is not None:
                from distr.core.chat import record_chat_audit_event

                record_chat_audit_event(
                    chat_id=root_id, chat_row_id=notice_id, role="assistant",
                    content=transcript_notice.strip(),
                )
            if broadcast:
                _broadcast(payload)
            try:
                _report_turn_progress(payload, source)
            except Exception:
                logger.debug("Job progress narration skipped", exc_info=True)
            return payload
        except IntegrityError:
            if attempt == 4:
                raise
            continue
    return None


def update_event(
    event_id: str,
    *,
    event_type: Optional[str] = None,
    status: Optional[str] = None,
    title: Optional[str] = None,
    summary: Optional[str] = None,
    detail: Optional[str] = None,
    metadata: Optional[dict[str, Any]] = None,
    broadcast: bool = True,
) -> Optional[dict[str, Any]]:
    if event_type is not None and event_type not in EVENT_TYPES:
        raise ValueError(f"Unsupported chat turn event type: {event_type}")
    with get_session() as session:
        row = (
            session.query(ChatTurnEvent)
            .filter(ChatTurnEvent.event_id == str(event_id))
            .first()
        )
        if not row:
            return None
        if event_type is not None:
            row.event_type = event_type
        if status is not None:
            row.status = status[:24]
        if title is not None:
            row.title = redact_text(title, limit=240)
        if summary is not None:
            row.summary = redact_text(summary, limit=1200)
        if detail is not None:
            row.detail = redact_text(detail, limit=8000)
        if metadata is not None:
            try:
                prior = json.loads(row.metadata_json or "{}")
            except (TypeError, json.JSONDecodeError):
                prior = {}
            if not isinstance(prior, dict):
                prior = {}
            prior.update(redact_metadata(metadata))
            row.metadata_json = json.dumps(prior, ensure_ascii=False)
        row.modified_date = utc_now_naive()
        if row.status in TERMINAL_STATUSES:
            row.completed_date = row.completed_date or row.modified_date
        session.commit()
        session.refresh(row)
        payload = _event_payload(row)
    if broadcast:
        _broadcast(payload)
    return payload


def ensure_turn_started(chat_id: int, turn_id: Optional[int] = None) -> Optional[dict[str, Any]]:
    with get_session() as session:
        root_id, resolved = _root_and_turn(session, chat_id, turn_id)
        if resolved is None:
            return None
        existing = (
            session.query(ChatTurnEvent)
            .filter(
                ChatTurnEvent.chat_id == root_id,
                ChatTurnEvent.turn_id == resolved,
                ChatTurnEvent.event_type == "turn_started",
            )
            .first()
        )
        if existing:
            return _event_payload(existing)
    return create_event(
        chat_id,
        "turn_started",
        turn_id=resolved,
        title="Request received",
        summary="Preparing the response.",
    )


def _ack_text(tool_name: str) -> str:
    name = (tool_name or "").lower()
    if any(word in name for word in ("screenshot", "vision")):
        return "Checking your screen now."
    if any(word in name for word in ("search", "research", "browser", "web")):
        return "I’m checking that now."
    if any(word in name for word in ("workflow", "ticket", "project", "agent")):
        return "I’m getting that work underway."
    if any(word in name for word in ("file", "code", "shell", "execute")):
        return "I’m working through that now."
    return "Working on it."


def record_pre_tool_message(
    chat_id: int,
    text: str,
    *,
    turn_id: Optional[int] = None,
) -> Optional[dict[str, Any]]:
    """Persist an assistant message spoken before tool calls so it stacks above Activity."""
    cleaned = str(text or "").strip()
    if not cleaned:
        return None
    ensure_turn_started(chat_id, turn_id)
    with get_session() as session:
        root_id, resolved = _root_and_turn(session, chat_id, turn_id)
        if resolved is None:
            return None
        existing = (
            session.query(ChatTurnEvent)
            .filter(
                ChatTurnEvent.chat_id == root_id,
                ChatTurnEvent.turn_id == resolved,
                ChatTurnEvent.event_type == "pre_tool_message",
                ChatTurnEvent.summary == cleaned,
            )
            .first()
        )
        if existing:
            return _event_payload(existing)
    return create_event(
        root_id,
        "pre_tool_message",
        turn_id=resolved,
        status="completed",
        title="Spoken before tools",
        summary=cleaned,
    )


def ensure_acknowledgment(chat_id: int, turn_id: int, tool_name: str = "") -> tuple[Optional[dict[str, Any]], bool]:
    with get_session() as session:
        root_id, resolved = _root_and_turn(session, chat_id, turn_id)
        if resolved is None:
            return None, False
        existing = (
            session.query(ChatTurnEvent)
            .filter(
                ChatTurnEvent.chat_id == root_id,
                ChatTurnEvent.turn_id == resolved,
                ChatTurnEvent.event_type == "acknowledgment",
            )
            .first()
        )
        if existing:
            return _event_payload(existing), False
    text = _ack_text(tool_name)
    payload = create_event(
        chat_id,
        "acknowledgment",
        turn_id=turn_id,
        status="completed",
        title=text,
        summary=text,
        metadata={"speak": True},
    )
    return payload, payload is not None


def start_tool(
    chat_id: int,
    tool_name: str,
    *,
    turn_id: Optional[int] = None,
    title: str = "",
    summary: str = "",
    metadata: Optional[dict[str, Any]] = None,
) -> tuple[Optional[str], bool, Optional[str]]:
    ensure_turn_started(chat_id, turn_id)
    with get_session() as session:
        root_id, resolved = _root_and_turn(session, chat_id, turn_id)
    if resolved is None:
        return None, False, None
    ack, created_ack = ensure_acknowledgment(root_id, resolved, tool_name)
    label = title or tool_name.replace("_", " ").strip().title() or "Tool"
    payload = create_event(
        root_id,
        "tool_started",
        turn_id=resolved,
        title=label,
        summary=summary or "Running…",
        metadata={"tool_name": tool_name, **(metadata or {})},
    )
    return (
        payload.get("event_id") if payload else None,
        created_ack,
        ack.get("summary") if ack else None,
    )


def finish_tool(
    event_id: str,
    *,
    success: bool,
    summary: str,
    detail: str = "",
    metadata: Optional[dict[str, Any]] = None,
) -> Optional[dict[str, Any]]:
    return update_event(
        event_id,
        event_type="tool_completed" if success else "tool_failed",
        status="completed" if success else "failed",
        summary=summary,
        detail=detail,
        metadata=metadata,
    )


def find_running_tool_event(chat_id: int, tool_name: str, turn_id: Optional[int] = None) -> Optional[str]:
    """Return the newest unfinished event for this tool in the active turn."""
    with get_session() as session:
        root_id, resolved = _root_and_turn(session, chat_id, turn_id)
        if resolved is None:
            return None
        rows = (
            session.query(ChatTurnEvent)
            .filter(
                ChatTurnEvent.chat_id == root_id,
                ChatTurnEvent.turn_id == resolved,
                ChatTurnEvent.event_type == "tool_started",
                ChatTurnEvent.status == "running",
            )
            .order_by(ChatTurnEvent.sequence.desc())
            .all()
        )
        for row in rows:
            try:
                metadata = json.loads(row.metadata_json or "{}")
            except (TypeError, json.JSONDecodeError):
                metadata = {}
            if str((metadata or {}).get("tool_name") or "") == str(tool_name or ""):
                return str(row.event_id)
    return None


def recently_finished_tool_event(
    chat_id: int,
    tool_name: str,
    turn_id: Optional[int] = None,
    *,
    within_seconds: float = 3.0,
) -> Optional[str]:
    """Detect compatibility callers that report the same completed call twice."""
    with get_session() as session:
        root_id, resolved = _root_and_turn(session, chat_id, turn_id)
        if resolved is None:
            return None
        rows = (
            session.query(ChatTurnEvent)
            .filter(
                ChatTurnEvent.chat_id == root_id,
                ChatTurnEvent.turn_id == resolved,
                ChatTurnEvent.event_type.in_(("tool_completed", "tool_failed", "tool_waiting")),
            )
            .order_by(ChatTurnEvent.sequence.desc())
            .limit(8)
            .all()
        )
        now = utc_now_naive()
        for row in rows:
            try:
                metadata = json.loads(row.metadata_json or "{}")
            except (TypeError, json.JSONDecodeError):
                metadata = {}
            if str((metadata or {}).get("tool_name") or "") != str(tool_name or ""):
                continue
            changed = row.modified_date or row.created_date
            if changed and abs((now - changed).total_seconds()) <= within_seconds:
                return str(row.event_id)
    return None


def begin_synthesis(chat_id: int, turn_id: Optional[int] = None) -> Optional[dict[str, Any]]:
    with get_session() as session:
        root_id, resolved = _root_and_turn(session, chat_id, turn_id)
        if resolved is None:
            return None
        existing = (
            session.query(ChatTurnEvent)
            .filter(
                ChatTurnEvent.chat_id == root_id,
                ChatTurnEvent.turn_id == resolved,
                ChatTurnEvent.event_type == "synthesis_started",
                ChatTurnEvent.status == "running",
            )
            .order_by(ChatTurnEvent.sequence.desc())
            .first()
        )
        if existing:
            return _event_payload(existing)
    return create_event(
        root_id,
        "synthesis_started",
        turn_id=resolved,
        title="Preparing the answer",
        summary="Synthesizing the verified results.",
    )


def complete_turn(
    chat_id: int,
    *,
    turn_id: Optional[int] = None,
    display_text: str = "",
    speech_text: str = "",
    transcript_notice: str = "",
    transcript_workflow_run_id: int | None = None,
    expected_root_scope: tuple[int, int | None] | None = None,
) -> Optional[dict[str, Any]]:
    return create_event(
        chat_id,
        "turn_completed",
        turn_id=turn_id,
        status="completed",
        title="Answer ready",
        summary=display_text,
        metadata={"display_text": display_text, "speech_text": speech_text or display_text, "speak": True},
        transcript_notice=transcript_notice,
        transcript_workflow_run_id=transcript_workflow_run_id,
        expected_root_scope=expected_root_scope,
    )


def _clear_active_pointer(root: Chat, turn_id: int) -> None:
    try:
        params = json.loads(root.params or "{}")
        active = int(params.get("active_turn_chat_row_id") or 0) if isinstance(params, dict) else None
    except (TypeError, ValueError):
        return
    if active == turn_id:
        params.pop("active_turn_chat_row_id", None)
        root.params = json.dumps(params)


def terminal_turn(
    chat_id: int, event_type: str, *, turn_id: Optional[int] = None,
    summary: str = "", transcript_notice: str = "",
    expected_root_scope: tuple[int, int | None] | None = None,
) -> Optional[dict[str, Any]]:
    if event_type not in {"turn_failed", "turn_cancelled"}:
        raise ValueError("terminal_turn requires turn_failed or turn_cancelled")
    return create_event(
        chat_id,
        event_type,
        turn_id=turn_id,
        status="failed" if event_type == "turn_failed" else "cancelled",
        title="Request failed" if event_type == "turn_failed" else "Request stopped",
        summary=summary,
        transcript_notice=transcript_notice,
        expected_root_scope=expected_root_scope,
    )


def steer_turn(chat_id: int, turn_id: int, guidance: str) -> Optional[dict[str, Any]]:
    clean = redact_text(guidance, limit=4000, preserve_paths=True)
    if not clean:
        raise ValueError("Steering guidance is required")
    return create_event(
        chat_id,
        "turn_steered",
        turn_id=turn_id,
        status="completed",
        title="Guidance added",
        summary=clean,
        detail=clean,
        metadata={"guidance_hash": hashlib.sha256(clean.encode("utf-8")).hexdigest()[:16], "applied": False},
    )


def pending_steering(chat_id: int, turn_id: int) -> list[dict[str, Any]]:
    with get_session() as session:
        root_id, resolved = _root_and_turn(session, chat_id, turn_id)
        if resolved is None:
            return []
        rows = (
            session.query(ChatTurnEvent)
            .filter(
                ChatTurnEvent.chat_id == root_id,
                ChatTurnEvent.turn_id == resolved,
                ChatTurnEvent.event_type == "turn_steered",
                ChatTurnEvent.status != "cancelled",
            )
            .order_by(ChatTurnEvent.sequence.asc())
            .all()
        )
        return [p for row in rows if not (_event_payload(row).get("metadata") or {}).get("applied") for p in [_event_payload(row)]]


def mark_steering_applied(event_ids: Iterable[str]) -> None:
    for event_id in event_ids:
        update_event(str(event_id), metadata={"applied": True}, broadcast=False)


def apply_pending_steering_to_messages(service: Any, chat_id: Optional[int]) -> str:
    """Inject new human guidance once at a provider-safe boundary.

    The guidance is a user-authored instruction, not hidden reasoning.  It is
    appended as a system boundary note so providers do not mistake it for a
    second independent request while the current turn is still running.
    """
    if not chat_id:
        return ""
    turn_id = latest_active_turn_id(int(chat_id))
    if turn_id is None:
        return ""
    steers = pending_steering(int(chat_id), turn_id)
    if not steers:
        return ""
    guidance = "\n".join(
        f"- {item.get('detail') or item.get('summary')}" for item in steers
    ).strip()
    if not guidance:
        return ""
    messages = getattr(service, "_messages", None)
    if isinstance(messages, list):
        messages.append(
            {
                "role": "system",
                "content": (
                    "The user steered the active turn. Apply this guidance from the next safe "
                    f"boundary without repeating completed work:\n{guidance}"
                ),
            }
        )
    mark_steering_applied(item["event_id"] for item in steers)
    return guidance


def get_turns(chat_id: int) -> dict[str, Any]:
    with get_session() as session:
        root_id, active_turn_id = _root_and_turn(session, chat_id)
        rows = (
            session.query(ChatTurnEvent)
            .filter(ChatTurnEvent.chat_id == root_id)
            .order_by(ChatTurnEvent.turn_id.asc(), ChatTurnEvent.sequence.asc())
            .all()
        )
        grouped: dict[int, list[dict[str, Any]]] = {}
        request_ids = set()
        for row in rows:
            try:
                request_id = _managed_review_id(json.loads(row.metadata_json or '{}'))
                if isinstance(request_id, str) and request_id:
                    request_ids.add(request_id)
            except (TypeError, ValueError):
                continue
        requests = {}
        if request_ids:
            from distr.core.db import DevApprovalRequest
            requests = {row.request_id: row for row in session.query(DevApprovalRequest).filter(
                DevApprovalRequest.request_id.in_(request_ids), DevApprovalRequest.chat_id == root_id,
                DevApprovalRequest.tool == 'reply_delivery').all()}
        for row in rows:
            grouped.setdefault(int(row.turn_id), []).append(_event_payload(row, approval_requests=requests))
    turns: list[dict[str, Any]] = []
    active: Optional[dict[str, Any]] = None
    for turn, events in grouped.items():
        terminal = next((e for e in reversed(events) if e["event_type"] in TERMINAL_TURN_TYPES), None)
        reaped_terminal = (
            terminal is None
            and bool(events)
            and all(str(e.get("status") or "").lower() in {"cancelled", "failed"} for e in events)
        )
        status = terminal["status"] if terminal else (events[-1]["status"] if reaped_terminal else "running")
        item = {
            "turn_id": turn,
            "status": status,
            "active": terminal is None and not reaped_terminal and turn == active_turn_id,
            "last_sequence": events[-1]["sequence"] if events else 0,
            "started_at": events[0]["timestamp"] if events else None,
            "completed_at": (
                terminal.get("completed_at")
                if terminal
                else (events[-1].get("updated_at") if reaped_terminal else None)
            ),
            "events": events,
        }
        turns.append(item)
        if item["active"]:
            active = item
    turns.sort(key=lambda item: (item.get("started_at") or "", item["turn_id"]))
    return {"active_turn": active, "turns": turns}


def latest_active_turn_id(chat_id: int) -> Optional[int]:
    with get_session() as session:
        _, turn_id = _root_and_turn(session, chat_id)
        return turn_id
