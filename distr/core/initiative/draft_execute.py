"""
Execute queued draft payloads after user approval (R11).

``approve_draft_in_queue`` runs ``execute_payload`` then removes the row — shared by
``InitiativeService.approve_draft``, Web Settings approve, and voice approve paths.
Tools enqueue drafts only; disk is not mutated until approval.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

from distr.core.initiative.draft_queue import DraftQueue
from distr.core.mcp.config import (
    document_to_dict,
    load_mcp_config,
    parse_config_dict,
    save_mcp_config,
    default_config_path,
)

logger = logging.getLogger(__name__)


def approve_draft_in_queue(queue: DraftQueue, draft_id: str) -> bool:
    """
    Run ``execute_payload`` if present, then remove the draft.

    Used by InitiativeService, Web UI, and voice approve paths so behaviour stays consistent.
    """
    entry = queue.get_by_id(draft_id)
    payload = getattr(entry, "execute_payload", None)
    if isinstance(payload, dict) and payload.get("kind") == "initiative_action":
        with queue.initiative_decision():
            approved = _approve_pending_draft(queue, draft_id)
        if approved:
            from distr.core.initiative.outcome_flow import settle_draft_card

            settle_draft_card(draft_id, approved=True)
        return approved
    return _approve_pending_draft(queue, draft_id)


def _approve_pending_draft(queue: DraftQueue, draft_id: str) -> bool:
    queue.expire_old()
    entry = queue.get_by_id(draft_id)
    if entry is None:
        return False
    from distr.core.initiative.approval_notice import draft_stale_reason

    reason = draft_stale_reason(entry)
    if reason:
        logger.info("Expiring pending initiative draft %s: %s", draft_id, reason)
        queue.remove(draft_id)
        return False
    payload = entry.execute_payload
    if payload:
        try:
            run_execute_payload(payload)
        except Exception as exc:
            logger.exception(
                "approve_draft_in_queue: execute_payload failed draft_id=%s",
                draft_id,
            )
            queue.set_failure_reason(draft_id, str(exc) if isinstance(exc, ValueError) else "An approval step did not finish. This draft is retained; review its outcome before retrying.")
            return False
    return queue.remove(draft_id)


def bundled_skills_directory() -> Path:
    """``DecisionsAI/skills`` (repo root one level above ``distr``)."""
    return Path(__file__).resolve().parent.parent.parent.parent / "skills"


def skills_registry_path() -> Path:
    """``skills/skills_registry.json`` alongside bundled skill folders."""
    return bundled_skills_directory() / "skills_registry.json"


def run_execute_payload(payload: dict[str, Any]) -> None:
    """Dispatch a persisted execute_payload dict."""
    from distr.core.orchestrator_daily_triage import recommendation_provenance
    if recommendation_provenance(payload):
        raise ValueError("This item is a read-only project recommendation. Review it and explicitly choose separate work before executing it.")
    kind = payload.get("kind")
    if kind == "mcp_install":
        server = payload.get("server")
        if not isinstance(server, dict):
            raise ValueError("mcp_install payload missing server dict")
        merge_mcp_server_into_config(server)
        return
    if kind == "skill_install":
        url = payload.get("repo_url")
        folder = payload.get("folder_name")
        if not isinstance(url, str) or not isinstance(folder, str):
            raise ValueError("skill_install payload missing repo_url or folder_name")
        execute_skill_clone(url.strip(), folder.strip())
        return
    if kind == "initiative_action":
        from distr.core.initiative.action_handlers import execute_initiative_action
        from distr.core.settings import load_settings_from_db

        action = payload.get("action") or {}
        if not isinstance(action, dict):
            raise ValueError("initiative_action payload missing action dict")
        settings = load_settings_from_db()
        result = execute_initiative_action(
            action_type=str(action.get("action_type") or "none"),
            description=str(action.get("description") or ""),
            payload=action.get("payload") if isinstance(action.get("payload"), dict) else {},
            draft=str(action.get("draft") or ""),
            settings=settings,
        )
        if isinstance(result, dict) and result.get("success") is False:
            raise ValueError(str(result.get("message") or "The approved action did not start."))
        return
    if kind == "automation_preset_install":
        preset_id = str(payload.get("preset_id") or "").strip()
        install_automation_preset(preset_id)
        return
    if kind == "orchestrator_triage_ack":
        from distr.core.orchestrator import emit_event

        candidate = payload.get("candidate") if isinstance(payload.get("candidate"), dict) else {}
        execution_result = _execute_orchestrator_triage_candidate(candidate)
        if execution_result.get("status") not in {"created_ticket", "existing_ticket", "acknowledged"}:
            raise ValueError(str(execution_result.get("reason") or "The requested work was not performed. Review this draft before approving it again."))
        emit_event(
            source="orchestrator",
            event_type="daily_triage_candidate_approved",
            status="approved",
            summary=str(candidate.get("question") or candidate.get("title") or "Work-scan item approved"),
            payload={"candidate": candidate, "execution_result": execution_result},
        )
        return
    raise ValueError(f"unknown execute_payload kind: {kind!r}")


def install_automation_preset(preset_id: str) -> dict[str, Any]:
    """Create an active automation from a preset unless it already exists."""
    from distr.core.automation_resolver import find_automations_by_preset
    from distr.core.automation.store import create_automation
    from distr.core.automation_presets import get_automation_preset

    preset_id = str(preset_id or "").strip()
    preset = get_automation_preset(preset_id)
    if not preset:
        raise ValueError(f"unknown automation preset: {preset_id!r}")

    existing = find_automations_by_preset(preset_id, active_only=True)
    if existing:
        return {"status": "exists", "automation": existing[0]}

    automation = create_automation(
        name=str(preset.get("name") or "New Automation"),
        automation_type=str(preset.get("automation_type") or "scheduled_instruction"),
        status="active",
        instruction=str(preset.get("instruction") or ""),
        preset_id=preset_id,
        schedule=preset.get("schedule") if isinstance(preset.get("schedule"), dict) else {"kind": "daily", "time": "09:00"},
        action_config=preset.get("action_config") if isinstance(preset.get("action_config"), dict) else {},
    )
    return {"status": "created", "automation": automation}


def _execute_orchestrator_triage_candidate(candidate: dict[str, Any]) -> dict[str, Any]:
    """Perform the safest concrete action for an approved Hermes triage item."""
    if not isinstance(candidate, dict):
        return {"status": "noop", "reason": "candidate missing"}
    action_type = str(candidate.get("action_type") or "").strip().lower()
    source = str(candidate.get("source") or "").strip().lower()
    proposal_payload = _triage_source_payload(candidate)

    if action_type == "create_ticket" and source == "whatsapp":
        board_id = proposal_payload.get("linked_board_id")
        message_ids = proposal_payload.get("message_ids")
        if board_id and isinstance(message_ids, list) and message_ids:
            return _create_whatsapp_snapshot_ticket(
                board_id=board_id,
                message_ids=message_ids,
                candidate=candidate,
            )
        return {
            "status": "needs_input",
            "reason": "WhatsApp candidate has no linked board/message ids yet",
        }

    if action_type == "ask_owner":
        return {"status": "acknowledged", "reason": "Informational decision acknowledged; no work was requested."}
    return {"status": "needs_input", "reason": f"This approval cannot perform {action_type or 'the requested action'} yet. Choose a supported scoped action; no work was started and this draft is retained."}


def _triage_source_payload(candidate: dict[str, Any]) -> dict[str, Any]:
    payload = candidate.get("payload")
    if not isinstance(payload, dict):
        return {}
    proposal = payload.get("proposal")
    return proposal["payload"] if isinstance(proposal, dict) and isinstance(proposal.get("payload"), dict) else payload


def _positive_id(value):
    if type(value) is int and 0 < value < 2**63:
        return value
    if isinstance(value, str) and value.isascii() and value.isdigit() and 0 < len(value) <= 19 and not value.startswith("0"):
        return _positive_id(int(value))
    return None


def _create_whatsapp_snapshot_ticket(
    *,
    board_id: int,
    message_ids: list[int],
    candidate: dict[str, Any],
) -> dict[str, Any]:
    from distr.core.db import WhatsAppMessage, get_session
    from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
    from distr.core.db.projects import Project
    from distr.core.kanban.whatsapp_intake_rules import resolve_whatsapp_link

    scope = _triage_source_payload(candidate)
    board_id = _positive_id(board_id)
    project_values = [scope[key] for key in ("project_id", "linked_project_id") if scope.get(key) is not None]
    project_ids = {_positive_id(value) for value in project_values}
    project_id = next(iter(project_ids)) if len(project_ids) == 1 and None not in project_ids else None
    thread = scope.get("source_thread_id") or scope.get("jid")
    normalized_ids = [_positive_id(value) for value in message_ids] if isinstance(message_ids, list) else []
    if (not board_id or not project_id or not isinstance(thread, str) or not thread.strip()
            or not normalized_ids or len(normalized_ids) > 100 or None in normalized_ids):
        return {"status": "needs_input", "reason": "This WhatsApp approval needs an explicit project, board, conversation and valid message IDs. Rescan the linked conversation."}
    message_ids = sorted(set(normalized_ids))

    with get_session() as session:
        # Revalidate ownership and deduplicate the source batch atomically.
        # Canonical link resolution below is read-only while this reservation
        # prevents another approval or relink write overtaking the check.
        if session.get_bind().dialect.name == "sqlite":
            from sqlalchemy import text
            session.execute(text("BEGIN IMMEDIATE"))
        board = session.query(KanbanBoard).filter(KanbanBoard.id == board_id).first()
        project = session.get(Project, project_id)
        if not board or board.archived or not project or project.deleted_at is not None or board.default_project_id != project_id:
            return {"status": "needs_input", "reason": "The approved board or project is no longer active or has changed ownership. Rescan before approving."}
        lane = (
            session.query(KanbanLane)
            .filter(KanbanLane.board_id == board.id)
            .order_by(KanbanLane.position.asc(), KanbanLane.id.asc())
            .first()
        )
        if not lane:
            return {"status": "failed", "reason": f"board {board_id} has no lanes"}
        messages = (
            session.query(WhatsAppMessage)
            .filter(WhatsAppMessage.id.in_(message_ids))
            .order_by(WhatsAppMessage.whatsapp_timestamp.asc(), WhatsAppMessage.id.asc())
            .all()
        )
        if len(messages) != len(message_ids) or any(message.jid != thread for message in messages):
            return {"status": "needs_input", "reason": "The approved messages are missing or no longer match one conversation. Rescan before approving."}
        link = resolve_whatsapp_link(thread, jid_phone=str(messages[-1].jid_phone or ""))
        if link.board_id != board_id or link.project_id != project_id:
            return {"status": "needs_input", "reason": "This WhatsApp conversation changed its linked board or project. Rescan before approving."}

        groups = {message.snapshot_group for message in messages if message.snapshot_group}
        if groups:
            if len(groups) == 1 and all(message.snapshot_group in groups for message in messages):
                group = next(iter(groups))
                existing_id = _positive_id(str(group).split("_", 1)[0])
                existing = session.get(KanbanTicket, existing_id) if existing_id else None
                existing_lane = session.get(KanbanLane, existing.lane_id) if existing else None
                if (existing and existing_lane and existing_lane.board_id == board_id
                        and (existing.linked_project_id if existing.linked_project_id is not None else board.default_project_id) == project_id):
                    return {"status": "existing_ticket", "ticket_id": existing.id, "board_id": board_id, "message_count": len(messages)}
            return {"status": "needs_input", "reason": "Some approved messages already belong to another snapshot or ticket. Review existing work before creating another ticket."}
        # Legacy snapshots may have ticket source identity but no message group.
        from sqlalchemy import or_
        existing_sources = session.query(KanbanTicket).filter(or_(
            KanbanTicket.whatsapp_message_id.in_(message_ids),
            (KanbanTicket.source_provider == "whatsapp") & KanbanTicket.source_external_id.in_([message.message_id for message in messages]),
        )).first()
        if existing_sources or any(message.processed for message in messages):
            return {"status": "needs_input", "reason": "These messages were already processed or linked to existing work. Review that work before approving a new ticket."}

        latest = messages[-1]
        contact = (
            getattr(latest, "sender_push_name", None)
            or getattr(latest, "sender_phone", None)
            or getattr(latest, "jid_phone", None)
            or "WhatsApp"
        )
        title = str(candidate.get("title") or "").strip()
        if not title or len(title) > 120:
            title = f"WhatsApp follow-up: {contact}"
        lines = [
            str(candidate.get("question") or candidate.get("title") or "Approved WhatsApp follow-up."),
            "",
            "Source messages:",
        ]
        for msg in messages:
            who = "Me" if getattr(msg, "from_me", False) else (
                getattr(msg, "sender_push_name", None)
                or getattr(msg, "sender_phone", None)
                or "Unknown"
            )
            lines.extend([
                "", f"### Source message #{msg.id}",
                f"WhatsApp message ID: {msg.message_id}",
                f"Conversation: {msg.jid}", f"Sender: {who}",
            ])
            # Both columns are durable source material: cached voice/video
            # transcripts live in caption even when a separate text is present.
            # Approval must not silently turn the first 500 characters into the
            # task's complete scope or suppress an existing transcript.
            text = str(msg.text or "")
            caption = str(msg.caption or "")
            if text.strip():
                lines.extend(["", "Message text:", text])
            if caption.strip() and caption != text:
                lines.extend(["", "Saved caption / transcript:", caption])
            if not text.strip() and not caption.strip():
                lines.append("No saved message text or transcript is available.")
            media_fields = [("Media type", msg.media_type), ("MIME type", msg.media_mime_type),
                            ("Filename", msg.media_filename), ("Cached local reference", msg.media_local_path)]
            if any(value for _, value in media_fields):
                lines.extend(["", "Media reference (not fetched or inspected by this approval):"])
                lines.extend(f"- {label}: {value}" for label, value in media_fields if value)

        max_pos = max((int(t.position or 0) for t in lane.tickets), default=-1)
        ticket = KanbanTicket(
            lane_id=lane.id,
            title=title[:250],
            description="\n".join(lines),
            priority="medium",
            complexity="medium",
            linked_project_id=project_id,
            position=max_pos + 1,
            whatsapp_message_id=getattr(latest, "id", None),
            whatsapp_message_wa_id=getattr(latest, "message_id", None),
            source_provider="whatsapp",
            source_external_id=getattr(latest, "message_id", None),
            source_thread_id=getattr(latest, "jid", None) or getattr(latest, "jid_phone", None),
            source_contact=contact,
            source_label="WhatsApp",
        )
        session.add(ticket)
        session.flush()
        snapshot_group = f"{ticket.id}_{lane.id}"
        for msg in messages:
            msg.processed = True
            msg.snapshot_group = snapshot_group
        ticket_id = ticket.id
        board_name = board.name or f"Board {board.id}"

    return {
        "status": "created_ticket",
        "ticket_id": ticket_id,
        "board_id": board_id,
        "board_name": board_name,
        "message_count": len(messages),
    }


def validated_mcp_server_for_install(
    server: dict[str, Any], *, config_path: Path | None = None
) -> dict[str, Any]:
    """
    Normalize ``server`` and ensure it merges cleanly with the current on-disk config.

    Raises ``ValueError`` if invalid or duplicate name. Does **not** write.
    """
    norm = _normalize_mcp_server_row(server)
    if norm is None:
        raise ValueError("invalid MCP server definition")

    path = config_path or default_config_path()
    doc = load_mcp_config(path)
    data = document_to_dict(doc)
    servers: list[dict[str, Any]] = list(data.get("servers") or [])
    key = norm["name"].strip().lower()
    for s in servers:
        if str(s.get("name", "")).strip().lower() == key:
            raise ValueError(f"duplicate MCP server name: {norm['name']!r}")

    trial = servers + [norm]
    new_doc = parse_config_dict({"servers": trial})
    if len(new_doc.servers) != len(trial):
        raise ValueError("MCP server failed validation")
    return norm


def merge_mcp_server_into_config(server: dict[str, Any], *, config_path: Path | None = None) -> None:
    """Append one validated MCP server row and save (duplicate names rejected)."""
    norm = validated_mcp_server_for_install(server, config_path=config_path)

    path = config_path or default_config_path()
    doc = load_mcp_config(path)
    data = document_to_dict(doc)
    servers: list[dict[str, Any]] = list(data.get("servers") or [])
    servers.append(norm)
    new_doc = parse_config_dict({"servers": servers})
    if len(new_doc.servers) != len(servers):
        raise ValueError("MCP server failed validation after merge")
    save_mcp_config(new_doc, path)


def validate_skill_install_queue(repo_url: str, folder_name: str = "") -> tuple[str, str]:
    """
    Validate https URL and destination folder name for a queued skill install.

    Does **not** require git, clone, or write. Raises ``ValueError`` if the folder exists.
    """
    url = repo_url.strip()
    if not _is_safe_https_clone_url(url):
        raise ValueError("only https:// clone URLs are allowed (no file:// or ssh)")

    derived = _folder_name_from_git_url(url) if not folder_name.strip() else folder_name.strip()
    safe_folder = _sanitize_skill_folder_name(derived)
    if not safe_folder:
        raise ValueError("invalid folder name for skill install")

    root = bundled_skills_directory()
    dest = root / safe_folder
    if dest.exists():
        raise ValueError(f"skill folder already exists: {safe_folder!r}")

    return url, safe_folder


def execute_skill_clone(repo_url: str, folder_name: str) -> None:
    """Clone ``repo_url`` into ``skills/<folder_name>/``; remove partial dir on failure."""
    url, safe_folder = validate_skill_install_queue(repo_url, folder_name)

    if shutil.which("git") is None:
        raise RuntimeError("git is not available on PATH")

    root = bundled_skills_directory()
    root.mkdir(parents=True, exist_ok=True)
    dest = root / safe_folder

    try:
        subprocess.run(
            ["git", "clone", "--depth", "1", url, str(dest)],
            check=True,
            capture_output=True,
            text=True,
            timeout=600,
        )
    except subprocess.CalledProcessError as e:
        logger.warning("skill_install git clone failed (exit %s)", e.returncode)
        shutil.rmtree(dest, ignore_errors=True)
        raise RuntimeError("git clone failed") from e

    if not (dest / "SKILL.md").is_file() and not (dest / "skill.md").is_file():
        shutil.rmtree(dest, ignore_errors=True)
        raise RuntimeError("cloned repository has no SKILL.md at root")

    try:
        append_installed_skill_to_registry(safe_folder, repo_source_url=url)
    except Exception:
        logger.exception(
            "skill_install: bundled clone succeeded but skills_registry.json append failed",
        )


def append_installed_skill_to_registry(
    skill_folder: str,
    *,
    repo_source_url: str = "",
    registry_file: Path | None = None,
    skills_root: Path | None = None,
) -> bool:
    """
    Append one entry to ``skills_registry.json`` if ``skill_folder`` is not already listed.

    Uses ``skill_folder`` as registry ``id`` and ``path`` (matches on-disk layout). ``name`` /
    ``description`` come from SKILL.md YAML frontmatter when present. Never raises — returns
    ``False`` if skipped or on error (clone already succeeded).
    """
    folder = skill_folder.strip()
    if not folder:
        return False

    root = skills_root or bundled_skills_directory()
    reg_path = registry_file or skills_registry_path()
    skill_dir = root / folder

    meta = _skill_registry_metadata(skill_dir, folder_id=folder, repo_url=repo_source_url)

    try:
        entries = _load_skills_registry_list(reg_path)
    except OSError:
        logger.warning("skills_registry.json unreadable — skip append for %s", folder)
        return False
    if entries is None:
        logger.warning(
            "skills_registry.json exists but is invalid JSON — skip append for %s (fix file manually)",
            folder,
        )
        return False

    key = meta["id"].strip().lower()
    for row in entries:
        rid = str(row.get("id") or "").strip().lower()
        if rid == key:
            logger.info("skills_registry.json already contains id %r — skip append", meta["id"])
            return False

    entries.append(
        {
            "id": meta["id"],
            "name": meta["name"],
            "description": meta["description"],
            "path": meta["path"],
        }
    )
    entries.sort(key=lambda r: str(r.get("id") or "").lower())

    try:
        _atomic_write_json(reg_path, entries)
    except OSError:
        logger.warning("skills_registry.json write failed — skip append for %s", folder, exc_info=True)
        return False

    logger.info("skills_registry.json appended skill %r", meta["id"])
    return True


def _load_skills_registry_list(path: Path) -> Optional[list[dict[str, Any]]]:
    """Return rows, ``[]`` if missing, or ``None`` if file exists but is not valid JSON."""
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    if not isinstance(raw, list):
        return None
    return [x for x in raw if isinstance(x, dict)]


def _atomic_write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _skill_registry_metadata(skill_dir: Path, folder_id: str, repo_url: str) -> dict[str, str]:
    """Derive registry row fields from SKILL.md frontmatter (best-effort)."""
    name = folder_id
    description = (
        f"Bundled skill installed from git. Source: {repo_url}"
        if repo_url.strip()
        else "Bundled skill (installed via approve flow)."
    )

    md_path = skill_dir / "SKILL.md"
    if not md_path.is_file():
        md_path = skill_dir / "skill.md"
    if md_path.is_file():
        try:
            text = md_path.read_text(encoding="utf-8")
        except OSError:
            text = ""
        if text.startswith("---"):
            end = text.find("---", 3)
            if end > 0:
                fm = text[3:end]
                fm_id = ""
                for line in fm.split("\n"):
                    line = line.strip()
                    if line.lower().startswith("id:"):
                        fm_id = line.split(":", 1)[1].strip().strip('"').strip("'")
                    elif line.lower().startswith("name:"):
                        v = line.split(":", 1)[1].strip().strip('"').strip("'")
                        if v:
                            name = v
                    elif line.lower().startswith("description:"):
                        v = line.split(":", 1)[1].strip().strip('"').strip("'")
                        if v:
                            description = v
                if fm_id and fm_id.strip().lower() != folder_id.strip().lower():
                    logger.debug(
                        "SKILL frontmatter id %r differs from folder %r — registry id uses folder",
                        fm_id,
                        folder_id,
                    )

    return {"id": folder_id, "name": name, "description": description, "path": folder_id}


def _normalize_mcp_server_row(raw: dict[str, Any]) -> dict[str, Any] | None:
    """Mirror Web MCP route normalization for one server object."""
    name = str(raw.get("name") or "").strip()
    if not name:
        return None
    transport = str(raw.get("transport") or "stdio").strip().lower()
    if transport not in ("stdio", "sse"):
        return None
    entry: dict[str, Any] = {
        "name": name,
        "enabled": bool(raw.get("enabled", True)),
        "transport": transport,
    }
    if transport == "stdio":
        cmd = raw.get("command") or []
        if isinstance(cmd, list):
            entry["command"] = [str(x) for x in cmd]
        env = raw.get("env") or {}
        if isinstance(env, dict) and env:
            entry["env"] = {str(k): str(v) for k, v in env.items()}
        if not entry.get("command"):
            return None
    else:
        entry["url"] = str(raw.get("url") or "").strip()
        hdr = raw.get("headers") or {}
        if isinstance(hdr, dict) and hdr:
            entry["headers"] = {str(k): str(v) for k, v in hdr.items()}
        if not entry["url"]:
            return None
    return entry


def _is_safe_https_clone_url(url: str) -> bool:
    p = urlparse(url.strip())
    if p.scheme != "https":
        return False
    if not p.netloc:
        return False
    if ".." in url:
        return False
    return True


def _folder_name_from_git_url(url: str) -> str:
    path = urlparse(url.strip()).path.strip("/")
    if not path:
        return ""
    base = path.rsplit("/", 1)[-1]
    if base.endswith(".git"):
        base = base[: -len(".git")]
    return base


def _sanitize_skill_folder_name(name: str) -> str:
    s = name.strip()
    if not s:
        return ""
    s = re.sub(r"[^a-zA-Z0-9._-]+", "-", s).strip("-_.")
    return s[:128] if s else ""
