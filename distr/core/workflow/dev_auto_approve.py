"""Routine auto-approval policy for Development file actions.

Only ordinary ``files`` overwrite / move / copy operations that resolve inside
the linked project folder are eligible. Every other action (trash, calendar,
browser, client replies, anything outside the project) keeps the normal
one-shot approval gate.

The Development composer permission profile decides the scope:
- ``careful``  -> ask for everything, never auto-approve
- ``standard`` -> routine file auto-approve when the project is on the
                  ``dev_routine_auto_approve_projects`` allowlist
- ``trusted``  -> routine file auto-approve for this thread's linked project
                  without needing the project allowlist

Autonomy ``plan`` / ``approval`` always keeps asking. Repeated failed or blocked
ticket audit entries pause auto-approval so iterative trouble comes back to the
owner instead of looping behind the scenes.
"""

from __future__ import annotations

import json
import os
from datetime import timedelta
from pathlib import Path
from typing import Any

POLICY_NAME = "routine_files"
ALLOWED_ACTIONS = frozenset({"overwrite", "move", "copy"})
PROTECTED_SEGMENTS = frozenset({
    ".git", ".decisions", ".decisionsai", ".ssh", ".gnupg", ".aws", ".config",
    ".docker", ".kube", ".cursor", ".codex", ".claude",
})
PROTECTED_NAMES = frozenset({
    "settings.db", "internal_api_token", "mcp_server_token", "id_rsa", "id_ed25519",
})
FAILURE_WINDOW = timedelta(hours=2)
FAILURE_THRESHOLD = 2


def _now():
    from distr.core.db.time import utc_now_naive

    return utc_now_naive()


def _settings() -> dict[str, Any]:
    try:
        from distr.core.settings import load_settings_from_db

        return load_settings_from_db() or {}
    except Exception:
        return {}


def routine_project_ids(settings: dict[str, Any] | None = None) -> set[int]:
    raw = (settings if settings is not None else _settings()).get("dev_routine_auto_approve_projects")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            raw = []
    ids: set[int] = set()
    if isinstance(raw, (list, tuple, set)):
        for value in raw:
            try:
                number = int(value)
            except (TypeError, ValueError):
                continue
            if number > 0:
                ids.add(number)
    return ids


def _thread_mode(chat: Any) -> str:
    try:
        params = json.loads(getattr(chat, "params", None) or "{}")
        development = params.get("development") if isinstance(params, dict) else {}
        profile = development.get("permission_profile") if isinstance(development, dict) else {}
        if isinstance(profile, dict):
            return str(profile.get("mode") or "").strip().lower()
        return str(profile or "").strip().lower()
    except Exception:
        return ""


def _targets(action: str, details: dict[str, Any], project_root: Path) -> list[Path] | None:
    if action == "overwrite":
        raw = [details.get("path")]
    elif action in {"move", "copy"}:
        raw = [details.get("from"), details.get("to")]
    else:
        return None
    resolved: list[Path] = []
    for value in raw:
        text = str(value or "").strip()
        if not text or "\x00" in text:
            return None
        candidate = Path(os.path.expanduser(text))
        if not candidate.is_absolute():
            candidate = project_root / candidate
        try:
            resolved.append(candidate.resolve(strict=False))
        except OSError:
            return None
    return resolved


def _inside_project(path: Path, project_root: Path) -> bool:
    try:
        relative = path.relative_to(project_root)
    except ValueError:
        return False
    if not relative.parts:
        return False
    if any(part in PROTECTED_SEGMENTS for part in relative.parts):
        return False
    if path.name in PROTECTED_NAMES:
        return False
    return True


def _repeated_failures(session: Any, work_item: Any, now) -> bool:
    ticket_id = getattr(work_item, "local_ticket_id", None) if work_item is not None else None
    if not ticket_id:
        return False
    try:
        from distr.core.db.kanban import KanbanTicketAuditEntry

        rows = (
            session.query(KanbanTicketAuditEntry)
            .filter(
                KanbanTicketAuditEntry.ticket_id == int(ticket_id),
                KanbanTicketAuditEntry.created_date >= now - FAILURE_WINDOW,
            )
            .all()
        )
    except Exception:
        return False
    failures = sum(
        1
        for row in rows
        if str(row.status or "").strip().lower() in {"failed", "blocked"}
        or str(row.final_verdict or "").strip().lower() in {"failed", "blocked"}
    )
    return failures >= FAILURE_THRESHOLD


def evaluate_routine_auto_approval(
    session: Any,
    *,
    tool: str,
    action: str,
    details: dict[str, Any] | None,
    chat_id: int | None,
    now=None,
) -> dict[str, Any]:
    """Return whether this Development tool request may be auto-approved."""
    denied = {"allowed": False, "reason": "", "project_id": None, "targets": []}
    if str(tool or "") != "files" or str(action or "") not in ALLOWED_ACTIONS:
        return {**denied, "reason": "not a routine file action"}
    if not chat_id:
        return {**denied, "reason": "no Development thread context"}
    details = details if isinstance(details, dict) else {}
    if not details.get("path") and not (details.get("from") and details.get("to")):
        return {**denied, "reason": "target path is missing"}

    from distr.core.db import Chat
    from distr.core.db.projects import Project
    from distr.core.db.workflow import DevelopmentWorkItem

    chat = session.get(Chat, int(chat_id))
    if chat is None:
        return {**denied, "reason": "Development thread not found"}
    root = chat
    seen: set[int] = set()
    while root is not None and root.parent_id is not None and int(root.id) not in seen:
        seen.add(int(root.id))
        root = session.get(Chat, int(root.parent_id))
    if root is None:
        return {**denied, "reason": "Development thread not found"}

    modes = set()
    for row in (chat, root):
        mode = _thread_mode(row)
        if mode:
            modes.add(mode)
        if mode == "careful":
            return {**denied, "reason": "thread is set to ask first"}
        if str(getattr(row, "autonomy_level", None) or "").strip().lower() in {"plan", "approval"}:
            return {**denied, "reason": "thread autonomy is ask-first"}
    trusted = "trusted" in modes

    work_item = session.query(DevelopmentWorkItem).filter_by(chat_id=int(root.id)).first()
    project_id = root.project_id or (work_item.project_id if work_item is not None else None)
    if not project_id:
        return {**denied, "reason": "no linked project"}
    if not trusted and int(project_id) not in routine_project_ids():
        return {**denied, "reason": "project is not opted in to routine auto-approve"}

    project = session.get(Project, int(project_id))
    folder = str(getattr(project, "folder_location", "") or "").strip() if project is not None else ""
    if not folder:
        return {**denied, "reason": "project folder is not set"}
    try:
        project_root = Path(folder).expanduser().resolve()
    except OSError:
        return {**denied, "reason": "project folder is unavailable"}
    home = Path(os.path.expanduser("~")).resolve()
    if project_root == home or len(project_root.parts) < 3:
        return {**denied, "reason": "project folder is not a safe auto-approve root"}

    targets = _targets(str(action), details, project_root)
    if not targets:
        return {**denied, "reason": "target path is missing or invalid"}
    for path in targets:
        if not _inside_project(path, project_root):
            return {**denied, "reason": "target is outside the project folder or protected"}

    now = now or _now()
    if _repeated_failures(session, work_item, now):
        return {**denied, "reason": "repeated failed or blocked attempts need your review"}
    return {
        "allowed": True,
        "reason": "routine file change inside the project folder",
        "project_id": int(project_id),
        "targets": [str(path) for path in targets],
    }


def auto_approval_marker(decision: dict[str, Any]) -> dict[str, Any]:
    """Details payload kept on the audit row for an auto-approved request."""
    return {
        "policy": POLICY_NAME,
        "reason": str(decision.get("reason") or ""),
        "project_id": decision.get("project_id"),
        "targets": list(decision.get("targets") or []),
    }
