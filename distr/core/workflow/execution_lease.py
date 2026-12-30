"""Working-directory single-writer execution lease for multi-thread Development.

Generalizes single-writer workspace safety beyond Booking Portal to every
project while preserving safe parallelism:
- Read-only / audit / browser verification executions never block or get blocked.
- Concurrent threads operating in **separate git worktrees** have distinct
  canonical working directories and run in parallel without conflict.
- Follow-up steps belonging to the **same** ``chat_id`` or ``run_id`` do not
  conflict with themselves.
"""
from __future__ import annotations

import json
import os
from datetime import timedelta
from typing import Any

ACTIVE_WRITE_LEASE_STATUSES = ("initializing", "queued", "running")
STALE_LEASE_AGE_SECONDS = 30 * 60
_READ_ONLY_MODES = {"read_only", "readonly", "audit", "monitor", "verify", "verification", "inspect", "plan"}


def canonical_workspace_path(path: str | None) -> str:
    raw = str(path or "").strip()
    if not raw:
        return ""
    try:
        return os.path.realpath(os.path.expanduser(raw))
    except Exception:
        return os.path.normpath(raw)


def _packet_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def is_read_only_execution(input_packet: Any, route_type: str = "") -> bool:
    if str(route_type or "").strip().lower() == "local_browser_verification":
        return True
    packet = _packet_dict(input_packet)
    if packet.get("read_only") or packet.get("read_only_expected") or packet.get("audit_only") or packet.get("verification_only"):
        return True
    policy = packet.get("execution_policy") if isinstance(packet.get("execution_policy"), dict) else {}
    if policy.get("read_only") or policy.get("audit_only"):
        return True
    if str(packet.get("autonomy_level") or "").strip().lower() in _READ_ONLY_MODES:
        return True
    for key in ("execution_mode", "mode", "workflow_mode"):
        if str(packet.get(key) or "").strip().lower() in _READ_ONLY_MODES:
            return True
    if str(policy.get("mode") or policy.get("execution_mode") or "").strip().lower() in _READ_ONLY_MODES:
        return True
    return False


def _is_stale_lease_row(row: Any, now: Any = None) -> bool:
    """Treat orphaned uncompleted session rows older than STALE_LEASE_AGE_SECONDS as expired."""
    stamp = (
        getattr(row, "updated_at", None)
        or getattr(row, "modified_date", None)
        or getattr(row, "started_at", None)
        or getattr(row, "created_at", None)
        or getattr(row, "created_date", None)
    )
    if stamp is None:
        return False
    if now is None:
        from distr.core.db import utc_now_naive

        now = utc_now_naive()
    try:
        return (now - stamp) > timedelta(seconds=STALE_LEASE_AGE_SECONDS)
    except TypeError:
        return False


def resolve_execution_workspace(
    session,
    *,
    project_id: int | None,
    input_packet: Any = None,
) -> str:
    packet = _packet_dict(input_packet)
    worktree = str(packet.get("worktree_path") or "").strip()
    if worktree:
        return canonical_workspace_path(worktree)
    if project_id is None:
        return ""
    from distr.core.db.projects import Project

    project = session.get(Project, int(project_id))
    if project is None:
        return ""
    return canonical_workspace_path(getattr(project, "folder_location", "") or "")


def find_competing_workspace_execution(
    session,
    *,
    project_id: int | None,
    workspace_path: str,
    ticket_id: int | None = None,
    chat_id: int | None = None,
    run_id: int | None = None,
    read_only: bool = False,
) -> dict[str, Any] | None:
    """Return details of an active mutating execution holding the same workspace, or None."""
    target_path = canonical_workspace_path(workspace_path)
    if read_only or not target_path:
        return None

    from distr.core.db.kanban import ProjectExecutionSession

    active_rows = (
        session.query(ProjectExecutionSession)
        .filter(
            ProjectExecutionSession.status.in_(ACTIVE_WRITE_LEASE_STATUSES),
            ProjectExecutionSession.completed_at.is_(None),
        )
        .all()
    )
    for row in active_rows:
        if _is_stale_lease_row(row):
            continue
        if run_id is not None and row.run_id is not None and int(row.run_id) == int(run_id):
            continue
        row_packet = _packet_dict(row.input_packet)
        if is_read_only_execution(row_packet, row.route_type or ""):
            continue
        row_chat_id = row_packet.get("chat_id")
        if chat_id is not None and row_chat_id is not None:
            try:
                if int(row_chat_id) == int(chat_id):
                    continue
            except (TypeError, ValueError):
                pass
        if ticket_id is not None and row.ticket_id is not None and int(row.ticket_id) == int(ticket_id) and chat_id is None and run_id is None:
            continue
        row_workspace = resolve_execution_workspace(
            session,
            project_id=row.project_id,
            input_packet=row_packet,
        )
        if row_workspace and row_workspace == target_path:
            return {
                "session_id": int(row.id),
                "project_id": int(row.project_id) if row.project_id is not None else None,
                "ticket_id": int(row.ticket_id) if row.ticket_id is not None else None,
                "chat_id": int(row_chat_id) if row_chat_id is not None else None,
                "run_id": int(row.run_id) if row.run_id is not None else None,
                "workspace_path": target_path,
                "status": str(row.status or ""),
            }
    return None


def require_workspace_write_lease(
    session,
    *,
    project_id: int | None,
    input_packet: Any = None,
    route_type: str = "",
    ticket_id: int | None = None,
    run_id: int | None = None,
) -> str | None:
    """Return a human-readable conflict message if another writer holds the workspace, else None."""
    packet = _packet_dict(input_packet)
    if is_read_only_execution(packet, route_type):
        return None
    workspace = resolve_execution_workspace(session, project_id=project_id, input_packet=packet)
    if not workspace:
        return None
    raw_chat_id = packet.get("chat_id")
    try:
        chat_id = int(raw_chat_id) if raw_chat_id is not None else None
    except (TypeError, ValueError):
        chat_id = None
    conflict = find_competing_workspace_execution(
        session,
        project_id=project_id,
        workspace_path=workspace,
        ticket_id=ticket_id,
        chat_id=chat_id,
        run_id=run_id,
        read_only=False,
    )
    if not conflict:
        return None
    holder = (
        f"ticket #{conflict['ticket_id']}"
        if conflict.get("ticket_id")
        else (f"thread #{conflict['chat_id']}" if conflict.get("chat_id") else f"session #{conflict['session_id']}")
    )
    return (
        f"Another mutating execution ({holder}) is already running in {workspace}. "
        "Wait for it to finish, run read-only, or assign a separate git worktree for parallel work."
    )
