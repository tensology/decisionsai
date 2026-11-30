"""Canonical orchestration event contract over the orchestrator ledger."""

from __future__ import annotations

import json
import re
from typing import Any


STANDARD_EVENT_TYPES = {
    "run_started",
    "route_decided",
    "worker_dispatched",
    "worker_progress",
    "needs_input",
    "approval_requested",
    "worker_completed",
    "worker_failed",
    "memory_written",
    "user_notified",
}

WORKER_SOURCES = {"codex", "cursor", "pi", "executor", "claude_code", "browser", "automation"}

LEGACY_EVENT_TYPE_MAP = {
    "workflow_run_started": "run_started",
    "workflow_run_resumed": "run_started",
    "workflow_run_completed": "worker_completed",
    "workflow_run_cancelled": "worker_failed",
    "route_decided": "route_decided",
    "route_approval_requested": "approval_requested",
    "approval_requested": "approval_requested",
    "route_approval_granted": "worker_progress",
    "route_approval_rejected": "worker_progress",
    "execution_session_created": "worker_dispatched",
    "execution_executor_start": "worker_dispatched",
    "execution_session_completed": "worker_completed",
    "session_created": "worker_dispatched",
    "executor_start": "worker_dispatched",
    "session_completed": "worker_completed",
    "session_failed": "worker_failed",
    "session_blocked": "needs_input",
    "session_cancelled": "worker_failed",
    "message_update": "worker_progress",
    "message_start": "worker_progress",
    "message_end": "worker_progress",
    "command_start": "worker_progress",
    "codex_started": "worker_dispatched",
    "codex_progress": "worker_progress",
    "user_steer": "needs_input",
    "codex_waiting": "needs_input",
    "codex_needs_input": "needs_input",
    "codex_interrupted": "needs_input",
    "codex_completed": "worker_completed",
    "codex_failed": "worker_failed",
    "cursor_started": "worker_dispatched",
    "cursor_progress": "worker_progress",
    "cursor_prompt_submitted": "worker_progress",
    "cursor_completed": "worker_completed",
    "cursor_failed": "worker_failed",
    "ide_session_started": "worker_dispatched",
    "browser_snapshot_captured": "worker_progress",
    "browser_run_started": "worker_dispatched",
    "browser_run_completed": "worker_completed",
    "browser_run_failed": "worker_failed",
    "initiative_notification_routed": "user_notified",
    "project_runtime_snapshot": "worker_progress",
    "project_handoff_dispatched": "worker_dispatched",
    "human_intervention_recorded": "needs_input",
    "learned_rule_updated": "memory_written",
    "user_memory_written": "memory_written",
    "machine_activity_recorded": "worker_progress",
    "validation_recorded": "worker_progress",
}


# CLI/backend protocol frames and callback plumbing are never user-facing prose.
_CALLBACK_BLOCK_RE = re.compile(
    r"\[DECISIONS[^\]]*CALLBACK\][\s\S]*?\[/DECISIONS[^\]]*CALLBACK\]",
    re.IGNORECASE,
)
_CALLBACK_NARRATION_RE = re.compile(
    r"\bcallback report(?:ing)?\b[^.\n]*(?:\.|$)"
    r"|\bcallback report was (?:rejected|accepted|sent)\b[^.\n]*(?:\.|$)",
    re.IGNORECASE,
)
_PROTOCOL_FRAME_TYPES = {"system", "tool", "tool_use", "tool_result", "init", "result", "user"}


def _strip_callback_artifacts(text: str) -> str:
    text = _CALLBACK_BLOCK_RE.sub(" ", text)
    text = _CALLBACK_NARRATION_RE.sub(" ", text)
    return text


def _clean_user_text(value: Any) -> str:
    raw = str(value or "").strip()
    # A whole-message JSON frame (e.g. {"type":"system","subtype":"init",...}) is
    # CLI telemetry, not something a person should hear. Recurse into a human
    # field if one exists, otherwise drop it entirely.
    if raw[:1] in "{[":
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            for key in ("summary", "message", "text", "result", "output"):
                inner = parsed.get(key)
                if isinstance(inner, str) and inner.strip():
                    return _clean_user_text(inner)
            if str(parsed.get("type") or "").strip().lower() in _PROTOCOL_FRAME_TYPES:
                return ""
            return ""
        if isinstance(parsed, list):
            return ""
    text = _strip_callback_artifacts(raw)
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"\bHermes\s+says\b", "I", text, flags=re.IGNORECASE)
    text = re.sub(r"\bHermes\s+said\b", "I", text, flags=re.IGNORECASE)
    text = re.sub(r"\bHermes\b", "the orchestrator", text, flags=re.IGNORECASE)
    return _strip_callback_artifacts(text).strip()


def clean_user_text(value: Any) -> str:
    """Strip internal branding, callback plumbing, and raw CLI frames from user text."""
    return _clean_user_text(value)


def _is_meaningful_progress(text: str) -> bool:
    """Keep prose progress; drop one-word stream fragments and empty frames."""
    clean = str(text or "").strip()
    if not clean:
        return False
    words = [w for w in re.split(r"\s+", clean) if w]
    return len(words) >= 3


def normalize_orchestration_event_type(
    event_type: str,
    *,
    source: str = "",
    status: str | None = None,
) -> str:
    """Map legacy workflow/worker names onto the shared orchestration vocabulary."""
    raw = (event_type or "worker_progress").strip().lower() or "worker_progress"
    raw = raw.replace("-", "_").replace(" ", "_")
    if raw in STANDARD_EVENT_TYPES:
        return raw
    if raw == "execution_dispatched":
        normalized_status = str(status or "").strip().lower()
        if normalized_status in {"done", "completed", "success"}:
            return "worker_completed"
        if normalized_status in {"failed", "error", "cancelled", "canceled"}:
            return "worker_failed"
        return "worker_dispatched"
    if raw in LEGACY_EVENT_TYPE_MAP:
        mapped = LEGACY_EVENT_TYPE_MAP[raw]
    elif raw.startswith("execution_"):
        mapped = "worker_progress"
    elif (source or "").strip().lower() in WORKER_SOURCES:
        mapped = "worker_progress"
    else:
        mapped = "worker_progress"
    if mapped == "worker_completed" and str(status or "").lower() in {"failed", "error", "cancelled", "canceled"}:
        return "worker_failed"
    return mapped


def _source_label(source: Any) -> str:
    raw = str(source or "").strip().lower()
    labels = {
        "codex": "Codex",
        "cursor": "Cursor",
        "pi": "Pi",
        "executor": "The project worker",
        "workflow": "The workflow",
        "telegram": "Telegram",
        "chat": "Chat",
        "voice": "Voice",
        "notification": "I",
        "claude_code": "Claude Code",
    }
    return labels.get(raw, raw.replace("_", " ").title() if raw else "The worker")


def _notification_text(entry: dict[str, Any]) -> tuple[bool, str]:
    event_type = str(entry.get("event_type") or "").strip()
    status = str(entry.get("status") or "").strip()
    source = str(entry.get("source") or "").strip()
    source_label = _source_label(source)
    summary = _clean_user_text(entry.get("summary") or "")
    payload = entry.get("payload") if isinstance(entry.get("payload"), dict) else {}

    if event_type == "run_started":
        return True, summary or "Workflow started."
    if event_type == "route_decided":
        decision = payload.get("decision") if isinstance(payload.get("decision"), dict) else {}
        backend = _source_label(decision.get("backend") or payload.get("backend") or "")
        text = summary or f"I chose {backend} for this work."
        readiness = payload.get("visual_baseline_readiness")
        if isinstance(readiness, dict) and readiness and not readiness.get("ready"):
            missing_count = int(readiness.get("missing_screen_count") or 0)
            detail = (
                f"visual baseline not ready ({missing_count} missing reference screen"
                f"{'s' if missing_count != 1 else ''})"
                if missing_count
                else "visual baseline not ready"
            )
            if detail.lower() not in text.lower():
                text = f"{text}; {detail}"
        return False, text
    if event_type == "worker_dispatched":
        return False, summary or f"{source_label} started on the work."
    if event_type == "worker_progress":
        # Stream fragments ("UI", "no", "not") and raw CLI frames must not
        # become timeline/voice entries; they carry no user-facing meaning.
        if not _is_meaningful_progress(summary):
            return False, ""
        return False, summary
    if event_type == "needs_input":
        detail = f": {summary}" if summary else "."
        return True, f"{source_label} needs input{detail}"
    if event_type == "approval_requested":
        detail = f": {summary}" if summary else "."
        return True, f"I need your approval{detail}"
    if event_type == "worker_completed":
        subtype = str(entry.get("subtype") or payload.get("subtype") or "").strip().lower()
        terminal = subtype in {"workflow_run_completed", "run_completed"} or (
            source == "workflow" and entry.get("step_id") in (None, "")
        )
        return terminal, summary or f"{source_label} finished the work."
    if event_type == "worker_failed":
        subtype = str(entry.get("subtype") or payload.get("subtype") or "").strip().lower()
        terminal = subtype in {
            "workflow_run_failed",
            "workflow_run_cancelled",
            "run_failed",
            "run_cancelled",
        }
        return terminal, summary or f"{source_label} hit a problem."
    if event_type == "memory_written":
        return False, summary or "I saved a useful learning from that run."
    if event_type == "user_notified":
        return False, summary or "I sent the update."
    return False, summary


def build_orchestration_notification(entry: dict[str, Any]) -> dict[str, Any]:
    """Return user-facing notification text for an event without internal branding."""
    should_notify, text = _notification_text(entry or {})
    return {
        "should_notify": bool(should_notify),
        "text": _clean_user_text(text),
        "channels": list((entry or {}).get("notify_channels") or []),
    }


def emit_orchestration_event(
    *,
    source: str,
    event_type: str,
    status: str | None = None,
    workflow_id: int | None = None,
    run_id: int | None = None,
    step_id: int | None = None,
    ticket_id: int | None = None,
    board_id: int | None = None,
    project_id: int | None = None,
    execution_session_id: int | None = None,
    parent_event_id: int | None = None,
    summary: str = "",
    payload: dict[str, Any] | None = None,
    evidence: dict[str, Any] | None = None,
    notify_channels: list[str] | None = None,
) -> int | None:
    """Emit one canonical event into the orchestrator ledger."""
    legacy_event_type = (event_type or "worker_progress").strip() or "worker_progress"
    standard_event_type = normalize_orchestration_event_type(
        legacy_event_type,
        source=source,
        status=status,
    )
    enriched_payload = dict(payload or {})
    surface = str(enriched_payload.get("surface") or source or "system").strip().lower()
    subtype = str(enriched_payload.get("subtype") or legacy_event_type).strip()
    is_workflow_attached = enriched_payload.get("is_workflow_attached")
    if is_workflow_attached is None:
        is_workflow_attached = bool(workflow_id or run_id or step_id)
    enriched_payload["orchestration"] = {
        "event_type": standard_event_type,
        "legacy_event_type": "" if legacy_event_type == standard_event_type else legacy_event_type,
        "source": (source or "system").strip() or "system",
        "surface": surface,
        "subtype": subtype,
        "correlation_id": str(enriched_payload.get("correlation_id") or ""),
        "thread_id": str(enriched_payload.get("thread_id") or ""),
        "is_workflow_attached": bool(is_workflow_attached),
        "notify_channels": list(notify_channels or []),
    }
    try:
        from distr.core.notification_routing import record_surface_activity

        record_surface_activity(surface)
    except Exception:
        pass

    from distr.core.telegram_run_record import record_run_update
    record_run_update(run_id=run_id, execution_session_id=execution_session_id,
                      event_type=legacy_event_type, status=status, summary=_clean_user_text(summary))
    from distr.core.orchestrator import emit_event

    event_id = emit_event(
        source=source,
        event_type=standard_event_type,
        status=status,
        workflow_id=workflow_id,
        run_id=run_id,
        step_id=step_id,
        ticket_id=ticket_id,
        board_id=board_id,
        project_id=project_id,
        execution_session_id=execution_session_id,
        parent_event_id=parent_event_id,
        summary=_clean_user_text(summary),
        payload=enriched_payload,
        evidence=evidence or {},
    )
    return event_id


def emit_user_notification(
    *,
    channel: str,
    text: str,
    workflow_id: int | None = None,
    run_id: int | None = None,
    step_id: int | None = None,
    ticket_id: int | None = None,
    board_id: int | None = None,
    project_id: int | None = None,
    execution_session_id: int | None = None,
    payload: dict[str, Any] | None = None,
) -> int | None:
    """Record that a user-facing channel was notified."""
    clean_text = _clean_user_text(text)
    data = {"channel": (channel or "chat").strip().lower(), **(payload or {})}
    return emit_orchestration_event(
        source="notification",
        event_type="user_notified",
        status="sent",
        workflow_id=workflow_id,
        run_id=run_id,
        step_id=step_id,
        ticket_id=ticket_id,
        board_id=board_id,
        project_id=project_id,
        execution_session_id=execution_session_id,
        summary=clean_text,
        payload=data,
        notify_channels=[data["channel"]],
    )


def _timeline_entry(event: dict[str, Any]) -> dict[str, Any]:
    payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
    orchestration = payload.get("orchestration") if isinstance(payload.get("orchestration"), dict) else {}
    event_type = orchestration.get("event_type") or normalize_orchestration_event_type(
        str(event.get("event_type") or ""),
        source=str(event.get("source") or ""),
        status=event.get("status"),
    )
    legacy_event_type = orchestration.get("legacy_event_type") or (
        str(event.get("event_type") or "") if str(event.get("event_type") or "") != event_type else ""
    )
    entry = {
        "id": event.get("id"),
        "event_uid": event.get("event_uid"),
        "event_type": event_type,
        "legacy_event_type": legacy_event_type,
        "source": event.get("source") or "",
        "status": event.get("status") or "",
        "workflow_id": event.get("workflow_id"),
        "run_id": event.get("run_id"),
        "step_id": event.get("step_id"),
        "ticket_id": event.get("ticket_id"),
        "board_id": event.get("board_id"),
        "project_id": event.get("project_id"),
        "execution_session_id": event.get("execution_session_id"),
        "summary": _clean_user_text(event.get("summary") or ""),
        "payload": payload,
        "evidence": event.get("evidence") or {},
        "created_at": event.get("created_at"),
        "notify_channels": orchestration.get("notify_channels") or [],
        "surface": orchestration.get("surface") or payload.get("surface") or "",
        "subtype": orchestration.get("subtype") or payload.get("subtype") or legacy_event_type or event_type,
        "correlation_id": orchestration.get("correlation_id") or payload.get("correlation_id") or "",
        "thread_id": orchestration.get("thread_id") or payload.get("thread_id") or "",
        "is_workflow_attached": bool(orchestration.get("is_workflow_attached")),
    }
    entry["notification"] = build_orchestration_notification(entry)
    return entry


def list_orchestration_timeline(
    *,
    workflow_id: int | None = None,
    run_id: int | None = None,
    project_id: int | None = None,
    execution_session_id: int | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Return a chronological conversation timeline from orchestrator events."""
    from distr.core.orchestrator import list_events

    events = list_events(
        workflow_id=workflow_id,
        run_id=run_id,
        project_id=project_id,
        execution_session_id=execution_session_id,
        limit=limit,
    )
    return [_timeline_entry(event) for event in reversed(events)]


def list_mission_control_timeline(
    *,
    workflow_id: int,
    run_id: int,
    current_step_id: int | None,
    current_activity_limit: int = 80,
) -> list[dict[str, Any]]:
    """Return full step lifecycle history without returning the full raw ledger.

    Heartbeat-heavy local model runs can exceed the general 500-event query
    limit. Query lifecycle rows independently so early completed steps never
    disappear from Mission Control, then merge a small current-step activity
    tail for live feedback.
    """
    from sqlalchemy import or_

    from distr.core.db import get_session
    from distr.core.db.orchestrator import OrchestratorEvent
    from distr.core.orchestrator import serialize_event
    from distr.core.workflow.runtime_contract import (
        MISSION_CONTROL_LIFECYCLE_TYPES,
        mission_control_timeline,
    )

    lifecycle_predicates = [
        OrchestratorEvent.payload.like(f"%{subtype}%")
        for subtype in sorted(MISSION_CONTROL_LIFECYCLE_TYPES)
    ]
    with get_session() as session:
        lifecycle_rows = (
            session.query(OrchestratorEvent)
            .filter(OrchestratorEvent.workflow_id == int(workflow_id))
            .filter(OrchestratorEvent.run_id == int(run_id))
            .filter(
                or_(
                    OrchestratorEvent.event_type.in_(sorted(MISSION_CONTROL_LIFECYCLE_TYPES)),
                    *lifecycle_predicates,
                )
            )
            .order_by(OrchestratorEvent.created_at.asc(), OrchestratorEvent.id.asc())
            .all()
        )
        current_query = (
            session.query(OrchestratorEvent)
            .filter(OrchestratorEvent.workflow_id == int(workflow_id))
            .filter(OrchestratorEvent.run_id == int(run_id))
        )
        if current_step_id:
            current_query = current_query.filter(
                or_(
                    OrchestratorEvent.step_id == int(current_step_id),
                    OrchestratorEvent.step_id.is_(None),
                )
            )
        current_rows = (
            current_query
            .order_by(OrchestratorEvent.created_at.desc(), OrchestratorEvent.id.desc())
            .limit(max(1, min(int(current_activity_limit or 80), 160)))
            .all()
        )
        serialized_by_id = {int(row.id): serialize_event(row) for row in lifecycle_rows}
        serialized_by_id.update({int(row.id): serialize_event(row) for row in current_rows})

    normalized = [_timeline_entry(event) for event in serialized_by_id.values()]
    normalized.sort(key=lambda event: (str(event.get("created_at") or ""), int(event.get("id") or 0)))
    return mission_control_timeline(
        normalized,
        current_step_id=current_step_id,
        current_activity_limit=min(current_activity_limit, 60),
    )
