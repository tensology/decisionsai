"""Durable identity for Development harness threads.

A Development thread represents one piece of work. Workflow definitions are
optional reusable tools, not the identity or default execution path of a
thread.
"""

from __future__ import annotations

import json
import re
from hashlib import sha256
from typing import Any

from sqlalchemy import func

from distr.core.chat import ChatService, _chat_params
from distr.core.db import Chat, get_session
from distr.core.db.time import utc_now_naive
from distr.core.db.workflow import DevelopmentWorkItem


class DevelopmentThreadConflict(ValueError):
    """Raised when current Development ownership prevents a scope change."""


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _provider(value: Any) -> str:
    provider = _clean(value).lower()
    if provider in {"database", "decisions", "local"}:
        return "local"
    return provider


def development_identity_key(
    *,
    chat_id: int | None = None,
    source_type: str | None = None,
    source_ref: str | None = None,
    ticket_id: int | None = None,
    board_provider: str | None = None,
    board_key: str | None = None,
    board_ticket_key: str | None = None,
) -> str:
    """Return the stable idempotency key for a Development work item.

    External ticket identity includes both provider and board. Local ticket
    IDs are database-global. Open-ended work is intentionally chat-scoped so
    two prompts using the same workflow never collapse into one conversation.
    """
    provider = _provider(board_provider)
    raw_board = _clean(board_key)
    clean_board = raw_board.lower()
    clean_ticket = _clean(board_ticket_key).lower()
    if provider and provider != "local" and clean_board and clean_ticket:
        return f"ticket:{provider}:{clean_board}:{clean_ticket}"
    if ticket_id is not None:
        return f"ticket:local:{int(ticket_id)}"
    if provider and clean_board and clean_ticket:
        return f"ticket:{provider}:{clean_board}:{clean_ticket}"
    clean_source = _clean(source_type).lower()
    clean_ref = _clean(source_ref).lower()
    if clean_source and clean_ref:
        return f"source:{clean_source}:{clean_ref}"
    if chat_id is not None:
        return f"chat:{int(chat_id)}"
    return ""


def development_thread_metadata(chat: Chat) -> dict[str, Any]:
    params = _chat_params(getattr(chat, "params", None))
    value = params.get("development")
    return value if isinstance(value, dict) else {}


_NON_OWNERSHIP_DEV_KEYS = frozenset({"steps", "steps_focus", "steps_started_at"})


def is_development_thread(db, chat_or_id: Chat | int | None) -> bool:
    """Return authoritative surface ownership for a root or child chat row.

    ``DevelopmentWorkItem`` is the source of truth. The legacy JSON projection
    remains a migration fallback for older rows that have not yet been
    backfilled, but it is never required for an authoritative work item to be
    recognized.
    """
    if chat_or_id is None:
        return False
    if isinstance(chat_or_id, Chat) or hasattr(chat_or_id, "id"):
        chat = chat_or_id
    else:
        chat = db.get(Chat, int(chat_or_id))
    if chat is None:
        return False
    root_id = int(chat.id)
    seen: set[int] = set()
    while getattr(chat, "parent_id", None) is not None and root_id not in seen:
        seen.add(root_id)
        root_id = int(chat.parent_id)
        chat = db.get(Chat, root_id)
        if chat is None:
            return False
    if db.query(DevelopmentWorkItem.id).filter(
        DevelopmentWorkItem.chat_id == root_id
    ).first() is not None:
        return True
    dev_meta = development_thread_metadata(chat)
    return any(
        key not in _NON_OWNERSHIP_DEV_KEYS and val not in (None, "", [], {})
        for key, val in dev_meta.items()
    )


def resolve_conversational_chat_id(db, *candidates: Any) -> int | None:
    """Return the first existing root owned by Chat, never Development."""
    for candidate in candidates:
        try:
            chat_id = int(candidate)
        except (TypeError, ValueError):
            continue
        chat = db.get(Chat, chat_id)
        if chat is None or chat.parent_id is not None:
            continue
        if not is_development_thread(db, chat):
            return chat_id
    return None


def development_thread_record(db, chat: Chat) -> dict[str, Any]:
    """Return the compatibility payload hydrated from authoritative ownership."""
    metadata = dict(development_thread_metadata(chat))
    item = db.query(DevelopmentWorkItem).filter(
        DevelopmentWorkItem.chat_id == int(chat.id)
    ).first()
    if item is None:
        return metadata
    seconds = max(0, int(item.time_accumulated_seconds or 0))
    if not item.time_paused and item.time_started_at:
        seconds += max(0, int((utc_now_naive() - item.time_started_at).total_seconds()))
    authoritative = {
        "workflow_id": item.workflow_id,
        "ticket_id": item.local_ticket_id,
        "source_type": item.source_type,
        "board_provider": item.board_provider,
        "board_key": item.board_key,
        "board_ticket_key": item.ticket_key,
        "board_ticket_title": item.ticket_title,
        "board_ticket_lane": item.ticket_lane,
        "time_running": not bool(item.time_paused),
        "time_seconds": seconds,
    }
    for key, value in authoritative.items():
        if value is not None and value != "":
            metadata[key] = value
    return metadata


def synchronize_linked_ticket_title(db, ticket, *, title: str | None = None) -> str | None:
    """Keep a local ticket and its one Development thread on one title."""
    chat_id = getattr(ticket, "source_chat_id", None)
    if not chat_id:
        return None
    root = db.get(Chat, int(chat_id))
    if root is None or root.parent_id is not None or not is_development_thread(db, root):
        return None
    clean_title = _clean(title if title is not None else getattr(ticket, "title", None))
    if not clean_title:
        return None
    ticket.title = clean_title
    root.title = clean_title
    item = (
        db.query(DevelopmentWorkItem)
        .filter(DevelopmentWorkItem.chat_id == int(root.id))
        .first()
    )
    if item is not None:
        item.ticket_title = clean_title
    params = _chat_params(getattr(root, "params", None))
    development = params.get("development") if isinstance(params.get("development"), dict) else {}
    development["ticket_id"] = int(ticket.id)
    development["board_ticket_title"] = clean_title
    params["development"] = development
    root.params = json.dumps(params)
    return clean_title


def update_development_model_route(
    chat_id: int,
    *,
    route_mode: str,
    backend: str | None = None,
    provider: str | None = None,
    model_name: str | None = None,
    reasoning_effort: str | None = None,
    service_tier: str | None = None,
    _session_provider=None,
) -> dict[str, Any]:
    """Persist one thread's model route without mutating its reusable workflow."""
    from distr.core.project_cli_backends import normalize_backend_id
    from distr.core.workflow.development_harness import (
        hosted_cli_model_or_auto,
        local_ollama_worker_id,
        parse_local_ollama_worker,
    )

    session_provider = _session_provider or get_session
    mode = _clean(route_mode).lower() or "auto"
    if mode not in {"auto", "manual"}:
        raise ValueError("route_mode must be auto or manual")
    raw_backend = _clean(backend)
    local_tag = parse_local_ollama_worker(raw_backend)
    if local_tag:
        # Preserve dynamic/local Ollama worker ids (do not normalize away to pi).
        clean_backend = local_ollama_worker_id(local_tag)
        clean_provider = "ollama"
        clean_model = local_tag
    else:
        clean_backend = normalize_backend_id(backend) if raw_backend else ""
        if mode == "manual" and clean_backend not in {"pi", "cursor", "codex", "claude_code"}:
            # Empty or unknown pin defaults to Pi (same product default as Auto fallback).
            clean_backend = "pi"
        clean_provider = _clean(provider).lower()
        clean_model = _clean(model_name) or ("auto" if mode == "manual" and clean_backend != "pi" else "")
    if mode == "auto":
        clean_backend = ""
    if mode == "manual" and clean_backend == "pi" and (not clean_provider or not clean_model):
        raise ValueError("Pi needs a provider and model.")
    if mode == "manual" and clean_backend in {"codex", "claude_code"} and not clean_provider:
        clean_provider = "openai" if clean_backend == "codex" else "anthropic"
    if mode == "manual" and not local_tag:
        clean_model = hosted_cli_model_or_auto(clean_backend, clean_provider, clean_model)
    effort = _clean(reasoning_effort).lower()
    tier = _clean(service_tier).lower()
    if effort and effort not in {"low", "medium", "high", "xhigh"}:
        raise ValueError("Unsupported reasoning effort.")
    if tier and tier not in {"standard", "priority"}:
        raise ValueError("Unsupported speed tier.")

    with session_provider() as db:
        root = db.get(Chat, int(chat_id))
        if root is None or root.parent_id is not None:
            raise LookupError("Chat not found.")
        metadata = development_thread_metadata(root)
        workflow_id = int(metadata.get("workflow_id") or 0) or None
        route = {
            "route_mode": mode,
            "backend": clean_backend if mode == "manual" else "",
            "provider": clean_provider if mode == "manual" else "",
            "model_name": clean_model if mode == "manual" else "",
            "reasoning_effort": effort,
            "service_tier": tier,
        }
        params = _chat_params(getattr(root, "params", None))
        development = params.get("development") if isinstance(params.get("development"), dict) else {}
        development["model_route"] = route
        params["development"] = development
        root.params = json.dumps(params)
        root.route_mode = mode
        if mode == "manual":
            root.provider = clean_provider or clean_backend
            root.model_name = clean_model or "auto"
        db.commit()

    return {
        "id": int(chat_id),
        **route,
        "workflow_id": workflow_id,
    }


def _identity_from_legacy(chat: Chat) -> str:
    metadata = development_thread_metadata(chat)
    return development_identity_key(
        chat_id=int(chat.id),
        source_type=metadata.get("source_type"),
        source_ref=metadata.get("source_ref"),
        ticket_id=metadata.get("ticket_id"),
        board_provider=metadata.get("board_provider"),
        board_key=metadata.get("board_key"),
        board_ticket_key=metadata.get("board_ticket_key"),
    )


def _write_legacy_projection(
    root: Chat,
    *,
    workflow_id: int | None,
    ticket_id: int | None,
    source_type: str,
    source_ref: str | None,
    board_key: str | None,
    board_provider: str | None,
    board_ticket_key: str | None,
    board_ticket_title: str | None,
    board_ticket_lane: str | None,
) -> None:
    params = _chat_params(getattr(root, "params", None))
    existing = params.get("development") if isinstance(params.get("development"), dict) else {}
    development = {
        **existing,
        "ticket_id": int(ticket_id) if ticket_id is not None else None,
    }
    if workflow_id is not None:
        development["workflow_id"] = int(workflow_id)
    else:
        development.pop("workflow_id", None)
    values = {
        # Keep the compatibility projection compact. ``prompt`` is the
        # default in the authoritative row and need not pollute older JSON.
        "source_type": source_type if source_type != "prompt" or source_ref else None,
        "source_ref": source_ref,
        "board_key": board_key,
        "board_provider": board_provider,
        "board_ticket_key": board_ticket_key,
        "board_ticket_title": board_ticket_title,
        "board_ticket_lane": board_ticket_lane,
    }
    for key, value in values.items():
        clean = _clean(value)
        if clean:
            development[key] = clean
        else:
            development.pop(key, None)
    params["development"] = development
    root.params = json.dumps(params)


def development_board(db, *, ticket_id: int | None = None, board_key: str | None = None):
    """Resolve the ticket's current board or a ticketless thread's board key."""
    from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
    from distr.core.workflow.development_sidebar import board_key_for

    if ticket_id is not None:
        ticket = db.get(KanbanTicket, int(ticket_id))
        lane = db.get(KanbanLane, ticket.lane_id) if ticket and ticket.lane_id else None
        return db.get(KanbanBoard, lane.board_id) if lane else None
    provider, _, identity = _clean(board_key).partition(":")
    if provider.lower() == "decisions":
        try:
            board_id = int(identity)
        except ValueError:
            raise ValueError("Invalid local board identity.") from None
        if not 0 < board_id < 2**63:
            raise ValueError("Invalid local board identity.")
        board = db.get(KanbanBoard, board_id)
        return board if board_key_for(board) == f"decisions:{board_id}" else None
    if provider and identity:
        return db.query(KanbanBoard).filter(
            KanbanBoard.source == provider.lower(), KanbanBoard.external_board_id == identity,
        ).first()
    return None


def require_unlinked_local_ticket_scope(db, ticket_id: int, board_key: str):
    from distr.core.db.kanban import KanbanTicket
    from distr.core.db.projects import Project
    from distr.core.workflow.development_sidebar import board_key_for

    ticket = db.get(KanbanTicket, ticket_id)
    board = development_board(db, ticket_id=ticket_id) if ticket else None
    if not board or board.archived or board_key_for(board) != board_key:
        raise LookupError("Ticket not found on the selected board.")
    if ticket.source_chat_id is not None or db.query(DevelopmentWorkItem.id).filter_by(local_ticket_id=ticket_id).first():
        raise DevelopmentThreadConflict("The ticket now has a Development thread. Refresh the board and reopen the ticket.")
    project_id = ticket.linked_project_id if ticket.linked_project_id is not None else board.default_project_id
    project = db.get(Project, project_id) if project_id is not None else None
    if project_id is not None and (not project or project.deleted_at is not None):
        raise DevelopmentThreadConflict("The ticket's project is unavailable.")
    return ticket, project_id


def _ensure_local_ticket_for_thread(
    db,
    root: Chat,
    *,
    board_key: str | None,
    ticket_id: int | None,
    title: str | None,
) -> tuple[int | None, str | None, str | None]:
    """Create the one ticket owned by a thread when it joins a local board."""
    from distr.core.db.kanban import KanbanLane, KanbanTicket

    existing = (
        db.query(KanbanTicket)
        .filter(
            KanbanTicket.source_chat_id == int(root.id),
            KanbanTicket.merged_into_ticket_id.is_(None),
        )
        .order_by(KanbanTicket.id.desc())
        .first()
    )
    target_board = development_board(db, board_key=board_key)

    def _thread_is_running():
        try:
            metadata = development_thread_metadata(root)
            return _scope_execution_active(db, root, metadata)
        except Exception:
            return False

    def target_delivery_lane(*, prefer_progress: bool = False):
        """New cards go to Backlog. Already-running threads stay in In Progress."""
        if target_board is None:
            return None
        from distr.core.kanban.lifecycle import DELIVERY_SOURCE_LANE, ensure_delivery_lanes

        lanes = ensure_delivery_lanes(db, int(target_board.id))
        if prefer_progress:
            return lanes["In Progress"]
        return lanes[DELIVERY_SOURCE_LANE]

    if ticket_id is not None:
        owner = (
            db.query(DevelopmentWorkItem)
            .filter(
                DevelopmentWorkItem.local_ticket_id == int(ticket_id),
                DevelopmentWorkItem.chat_id != int(root.id),
            )
            .first()
        )
        if owner is not None:
            raise DevelopmentThreadConflict(
                f"Ticket #{ticket_id} already belongs to Development thread #{owner.chat_id}."
            )
        ticket = db.get(KanbanTicket, int(ticket_id))
        if ticket is None:
            raise ValueError("Selected ticket was not found.")
        if ticket.source_chat_id not in (None, int(root.id)):
            raise DevelopmentThreadConflict(
                f"Ticket #{ticket.id} already belongs to Development thread #{ticket.source_chat_id}."
            )
        if existing is not None and int(existing.id) != int(ticket.id):
            existing.source_chat_id = None
        ticket.source_chat_id = int(root.id)
        lane = db.get(KanbanLane, int(ticket.lane_id)) if ticket.lane_id else None
        return int(ticket.id), str(ticket.id), lane.name if lane else None
    if existing is not None:
        lane = db.get(KanbanLane, int(existing.lane_id)) if existing.lane_id else None
        if target_board is not None and (lane is None or int(lane.board_id) != int(target_board.id)):
            # Keep the current canonical lane when the ticket already exists;
            # fall back to In Progress only if the thread is already executing,
            # otherwise Backlog for work that has not started.
            current_name = lane.name if lane is not None else None
            prefer_progress = _thread_is_running() or (
                str(current_name or "").strip() in {"In Progress", "QA"}
            )
            if current_name == "Complete":
                prefer_progress = False
            from distr.core.kanban.lifecycle import ensure_delivery_lanes
            lanes = ensure_delivery_lanes(db, int(target_board.id))
            if current_name in lanes:
                lane = lanes[current_name]
            else:
                lane = target_delivery_lane(prefer_progress=prefer_progress)
            max_position = db.query(func.coalesce(func.max(KanbanTicket.position), -1)).filter(
                KanbanTicket.lane_id == int(lane.id)
            ).scalar()
            existing.lane_id = int(lane.id)
            existing.position = int(max_position if max_position is not None else -1) + 1
            existing.linked_project_id = target_board.default_project_id
            existing.linked_workflow_id = target_board.default_workflow_id or existing.linked_workflow_id
        return int(existing.id), str(existing.id), lane.name if lane else None

    # A thread raised to run an existing ticket usually carries that ticket in
    # its title (e.g. "Ticket #329 on the Booking Portal board — …"). Reuse the
    # referenced ticket instead of minting a duplicate tracking ticket.
    if ticket_id is None and target_board is not None:
        import re as _re
        source_text = _clean(title) or _clean(root.title)
        _match = _re.search(r"ticket\s*#\s*(\d+)\b", source_text, _re.IGNORECASE)
        if _match:
            referenced = db.get(KanbanTicket, int(_match.group(1)))
            ref_lane = db.get(KanbanLane, int(referenced.lane_id)) if (referenced is not None and referenced.lane_id) else None
            if (
                referenced is not None
                and ref_lane is not None
                and int(ref_lane.board_id) == int(target_board.id)
                and referenced.source_chat_id in (None, int(root.id))
            ):
                referenced.source_chat_id = int(root.id)
                return int(referenced.id), str(referenced.id), ref_lane.name

    if target_board is None:
        if _clean(board_key).lower().startswith("decisions:"):
            raise ValueError("Selected board was not found.")
        return None, None, None
    board = target_board
    board_id = int(board.id)
    # New tickets land in Backlog unless this thread is already executing, in
    # which case In Progress matches the work that is already underway.
    lane = target_delivery_lane(prefer_progress=_thread_is_running())
    max_position = db.query(func.coalesce(func.max(KanbanTicket.position), -1)).filter(
        KanbanTicket.lane_id == int(lane.id)
    ).scalar()
    ticket = KanbanTicket(
        lane_id=int(lane.id),
        title=_clean(title) or root.title or "Development work",
        description="Created from a Development thread.",
        position=int(max_position if max_position is not None else -1) + 1,
        linked_project_id=board.default_project_id,
        linked_workflow_id=board.default_workflow_id,
        source_chat_id=int(root.id),
        source_provider="development",
        source_external_id=f"thread:{int(root.id)}",
        source_label="Development",
    )
    db.add(ticket)
    db.flush()
    try:
        from distr.core.kanban.lane_history import record_lane_change
        record_lane_change(
            db, int(ticket.id), from_lane=None, to_lane=lane.name,
            actor="system", reason="created", source="development_thread",
        )
    except Exception:
        pass
    from distr.core.kanban.ticket_chat_notify import queue_source_chat_ticket_notice
    queue_source_chat_ticket_notice(db, int(ticket.id), to_lane=lane.name, reason="created")
    return int(ticket.id), str(ticket.id), lane.name


def _upsert_work_item(
    db,
    root: Chat,
    *,
    workflow_id: int | None,
    ticket_id: int | None,
    source_type: str,
    source_ref: str | None,
    board_key: str | None,
    board_provider: str | None,
    board_ticket_key: str | None,
    board_ticket_title: str | None,
    board_ticket_lane: str | None,
) -> DevelopmentWorkItem:
    identity_key = development_identity_key(
        chat_id=int(root.id),
        source_type=source_type,
        source_ref=source_ref,
        ticket_id=ticket_id,
        board_provider=board_provider,
        board_key=board_key,
        board_ticket_key=board_ticket_key,
    )
    conflict = (
        db.query(DevelopmentWorkItem)
        .filter(
            DevelopmentWorkItem.identity_key == identity_key,
            DevelopmentWorkItem.chat_id != int(root.id),
        )
        .first()
    )
    if conflict is not None:
        raise DevelopmentThreadConflict(
            f"Work item {identity_key} already belongs to Development thread #{conflict.chat_id}."
        )
    item = (
        db.query(DevelopmentWorkItem)
        .filter(DevelopmentWorkItem.chat_id == int(root.id))
        .first()
    )
    if item is None:
        item = DevelopmentWorkItem(chat_id=int(root.id), identity_key=identity_key)
        db.add(item)
    item.identity_key = identity_key
    item.source_type = _clean(source_type).lower() or "prompt"
    item.board_provider = _provider(board_provider) or None
    item.board_key = _clean(board_key) or None
    item.ticket_key = _clean(board_ticket_key) or None
    item.local_ticket_id = int(ticket_id) if ticket_id is not None else None
    item.project_id = int(root.project_id) if root.project_id is not None else None
    item.workflow_id = int(workflow_id) if workflow_id is not None else None
    item.ticket_title = _clean(board_ticket_title) or None
    item.ticket_lane = _clean(board_ticket_lane) or None
    _write_legacy_projection(
        root,
        workflow_id=workflow_id,
        ticket_id=ticket_id,
        source_type=item.source_type,
        source_ref=source_ref,
        board_key=item.board_key,
        board_provider=item.board_provider,
        board_ticket_key=item.ticket_key,
        board_ticket_title=item.ticket_title,
        board_ticket_lane=item.ticket_lane,
    )
    return item


_EXPLICIT_DEVELOPMENT = re.compile(
    r"\b(development thread|in development|new thread|under the project)\b",
    re.IGNORECASE,
)
_EXPLICIT_CHAT = re.compile(
    r"\b(new chat|just chat|in chat|stay in chat)\b",
    re.IGNORECASE,
)
_IMPERATIVE_WORK = re.compile(
    r"(?:^|please\s+|can you\s+|could you\s+|i need you to\s+|^(?:then|and then|next|also)\s+)"
    r"(build|implement|fix|edit|verify|add|create|define|refactor|write|ship|"
    r"deploy|scratch|change|prepare|develop|patch|debug|make|run|update|document|rename|remove)\b",
    re.IGNORECASE,
)
_WORK_WORD = re.compile(
    r"\b(build|implement|fix|edit|verify|refactor|scratch|patch|debug|deploy)\b",
    re.IGNORECASE,
)
# refusal fix 2026-10-22: "create a new chat in the DecisionsAI project and ask ..." must open
# a project thread; this is checked before _EXPLICIT_CHAT so "new chat" no longer wins.
_EXPLICIT_NEW_PROJECT_CHAT = re.compile(
    r"\b(?:create|start|open|make|spin\s+up|begin|add)\s+(?:a\s+|an\s+)?(?:(?:new|fresh)\s+)?"
    r"(?:chat|conversation|thread)\s+(?:to|in|for|under|on)\s+(?:the\s+)?[a-z0-9]",
    re.IGNORECASE,
)
# kanbanroute 2026-10-22: ticket/board language belongs to the Kanban tools (create_ticket),
# never to a Development thread. Only fires when tickets/board/kanban are named (or "move that
# to done"); vague phrasings like "track this" are left alone.
_KANBAN_REQUEST = re.compile(
    r"\b(?:create|add|make|open|log|file|raise|list|show|move|update|close|delete|archive|assign|reopen)\s+"
    r"(?:[\w'-]+\s+){0,4}?(?:tickets?|cards?|board|backlog)\b"
    r"|\bwhat(?:'s|\s+is|\s+are)?\s+(?:tickets?\s+)?(?:\w+\s+){0,3}?(?:on|in)\s+(?:the\s+|my\s+)?(?:\w+\s+)?(?:board|backlog)\b"
    r"|\bwhat\s+tickets\b"
    r"|\bmove\s+(?:that|it|this|them)\s+to\s+(?:done|backlog|review|todo|to\s+do|in\s+progress|testing|qa)\b",
    re.IGNORECASE,
)
_THREAD_WORD = re.compile(r"\bthread\b", re.IGNORECASE)
_DEV_LEAD = re.compile(
    r"^(?:please\s+|can you\s+|could you\s+)?(?:fix|implement|build|debug|refactor|patch|deploy|verify|work on)\b",
    re.IGNORECASE,
)


def is_kanban_request(text: str) -> bool:
    raw = _clean(text)
    return bool(raw and _KANBAN_REQUEST.search(raw) and not _THREAD_WORD.search(raw) and not _DEV_LEAD.search(raw))


def kanban_redirect(text: str, project_name: str = "") -> dict:
    """Name the create_ticket call for a ticket/board request (tool name is create_ticket)."""
    low = _clean(text).lower()
    if re.search(r"\bmove\b", low):
        action = "move_ticket"
    elif re.search(r"\b(update|close|archive|assign|reopen)\b", low):
        action = "update_ticket"
    elif re.search(r"\bdelete\b", low):
        action = "delete_ticket"
    elif re.search(r"\b(open|show)\b.*\b(board|kanban)\b", low):
        action = "open_board"
    elif re.search(r"\b(list|what)\b", low):
        action = "list_tickets"
    elif re.search(r"\btickets\b|\b(two|three|four|five|several|some)\b", low):
        action = "create_ticket_batch"
    else:
        action = "create_ticket"
    call = {"tool": "create_ticket", "action": action}
    if project_name:
        call["project_name"] = project_name
    return call


_CHAT_QUESTION = re.compile(
    r"\b(what's|whats|what|who's|who|why|how's|how|when|where|tell me|explain|describe|are you|can you tell)\b",
    re.IGNORECASE,
)


def orchestrator_surface(text: str) -> str:
    """Choose chat or development for a new orchestrator request.

    Development is an instruction to change or produce project work.
    Chat is a question, story, or status check, including questions about a project.
    Empty text stays unspecified so an explicit create_thread call can proceed.
    """
    raw = _clean(text)
    if not raw:
        return "unspecified"
    if is_kanban_request(raw):
        return "kanban"
    if _EXPLICIT_NEW_PROJECT_CHAT.search(raw):
        return "development"
    if _EXPLICIT_CHAT.search(raw):
        return "chat"
    if _EXPLICIT_DEVELOPMENT.search(raw) or _IMPERATIVE_WORK.search(raw):
        return "development"
    if _CHAT_QUESTION.search(raw):
        return "chat"
    if _WORK_WORD.search(raw):
        return "development"
    return "unspecified"


def ticket_development_thread_ids(db, ticket_id: int, source_chat_id: int | None) -> list[int]:
    owners = db.query(DevelopmentWorkItem.chat_id).filter_by(local_ticket_id=ticket_id)
    chat_ids = {chat_id for (chat_id,) in owners}
    if source_chat_id is not None:
        chat_ids.add(source_chat_id)
    return sorted(chat_ids)


def bind_ticket_development_thread(db, ticket, *, project_id: int, board_id: int, lane_name: str,
                                   approved_workflow_id: int | None = None) -> Chat:
    """Resolve a ticket's exact thread inside the caller's write transaction."""
    if ticket.linked_workflow_id not in (None, approved_workflow_id):
        raise DevelopmentThreadConflict("Open the ticket to run it with its selected workflow.")
    chat_ids = ticket_development_thread_ids(db, ticket.id, ticket.source_chat_id)
    if len(chat_ids) > 1:
        raise DevelopmentThreadConflict("The ticket has conflicting Development thread links.")
    if chat_ids:
        root = db.get(Chat, chat_ids[0])
        if root is None or root.parent_id is not None or root.project_id != project_id:
            raise DevelopmentThreadConflict("The ticket's Development thread is outside the approved project.")
        metadata = development_thread_metadata(root)
        item = db.query(DevelopmentWorkItem).filter_by(chat_id=root.id).first()
        matches_ticket = (
            item.local_ticket_id == ticket.id and item.project_id == project_id
            if item else metadata.get("ticket_id") == ticket.id
        )
        if not matches_ticket:
            raise DevelopmentThreadConflict("The Development thread belongs to another work item.")
        workflow_id = item.workflow_id if item else metadata.get("workflow_id")
        if ((workflow_id and workflow_id != approved_workflow_id)
                or str(root.autonomy_level or "").strip().lower() in {"plan", "approval"}):
            raise DevelopmentThreadConflict("Open the Development thread to run this ticket with its current workflow or approval settings.")
        if _scope_execution_active(db, root, metadata):
            raise DevelopmentThreadConflict("The ticket's Development thread already has active work.")
        if item is None:
            _upsert_work_item(
                db, root, workflow_id=None, ticket_id=ticket.id,
                source_type=metadata.get("source_type") or "prompt",
                source_ref=metadata.get("source_ref"),
                board_key=metadata.get("board_key"), board_provider=metadata.get("board_provider"),
                board_ticket_key=metadata.get("board_ticket_key"),
                board_ticket_title=metadata.get("board_ticket_title"), board_ticket_lane=metadata.get("board_ticket_lane"),
            )
    else:
        from distr.core.chat import cleanup_chat_dependencies

        root = Chat(project_id=project_id, title=ticket.title or "Development work", provider="ollama")
        db.add(root)
        db.flush()
        cleanup_chat_dependencies(db, root.id, delete_owned_ticket=True, delete_owned_workflows=True)
        _upsert_work_item(
            db, root, workflow_id=None, ticket_id=ticket.id, source_type="proactive_orchestrator", source_ref=None,
            board_key=f"decisions:{board_id}", board_provider="local", board_ticket_key=str(ticket.id),
            board_ticket_title=ticket.title, board_ticket_lane=lane_name,
        )
    root.is_archived = False
    if ticket.source_chat_id != root.id:
        from sqlalchemy.orm.attributes import flag_modified

        ticket.source_chat_id = root.id
        # Linking the approved work does not revise the ticket's request.
        flag_modified(ticket, "modified_date")
    return root


def ensure_development_thread(
    *,
    workflow_id: int | None = None,
    title: str,
    project_id: int | None = None,
    ticket_id: int | None = None,
    starting_question: str | None = None,
    source_type: str = "prompt",
    source_ref: str | None = None,
    board_key: str | None = None,
    board_provider: str | None = None,
    board_ticket_key: str | None = None,
    board_ticket_title: str | None = None,
    board_ticket_lane: str | None = None,
    _session_provider=None,
) -> int:
    """Return the stable Development thread for a workflow/ticket work item."""
    identity_key = development_identity_key(
        source_type=source_type,
        source_ref=source_ref,
        ticket_id=ticket_id,
        board_provider=board_provider,
        board_key=board_key,
        board_ticket_key=board_ticket_key,
    )
    session_provider = _session_provider or get_session
    with session_provider() as db:
        if identity_key:
            item = (
                db.query(DevelopmentWorkItem)
                .filter(DevelopmentWorkItem.identity_key == identity_key)
                .first()
            )
            if item is not None:
                root = db.get(Chat, int(item.chat_id))
                if root is not None:
                    if root.is_archived:
                        root.is_archived = False
                        db.commit()
                    return int(root.id)

            # Compatibility discovery for installations created before the
            # authoritative table existed. Promote an exact legacy match.
            roots = db.query(Chat).filter(Chat.parent_id.is_(None)).all()
            for root in roots:
                if _identity_from_legacy(root) != identity_key:
                    continue
                metadata = development_thread_metadata(root)
                _upsert_work_item(
                    db,
                    root,
                    workflow_id=(
                        int(metadata["workflow_id"])
                        if metadata.get("workflow_id") is not None
                        else int(workflow_id)
                        if workflow_id is not None
                        else None
                    ),
                    ticket_id=metadata.get("ticket_id"),
                    source_type=metadata.get("source_type") or source_type,
                    source_ref=metadata.get("source_ref") or source_ref,
                    board_key=metadata.get("board_key") or board_key,
                    board_provider=metadata.get("board_provider") or board_provider,
                    board_ticket_key=metadata.get("board_ticket_key") or board_ticket_key,
                    board_ticket_title=metadata.get("board_ticket_title") or board_ticket_title,
                    board_ticket_lane=metadata.get("board_ticket_lane") or board_ticket_lane,
                )
                if root.is_archived:
                    root.is_archived = False
                db.commit()
                return int(root.id)

    chat_id, _ = ChatService.create_new_chat(
        title=(title or "Development work").strip(),
        starting_question=(starting_question or "").strip() or None,
        project_id=project_id,
        route_mode="auto",
        execution_profile="code",
        autonomy_level="full",
        activate=False,
        _session_provider=session_provider,
    )
    with session_provider() as db:
        root = db.get(Chat, int(chat_id))
        _write_legacy_projection(
            root, workflow_id=workflow_id, ticket_id=ticket_id,
            source_type=source_type, source_ref=source_ref, board_key=board_key,
            board_provider=board_provider, board_ticket_key=board_ticket_key,
            board_ticket_title=board_ticket_title, board_ticket_lane=board_ticket_lane,
        )
        # Ensure a newly created prompt-based Development thread is recognized as
        # Development-owned before mark_development_thread runs (even when
        # workflow_id, ticket_id, and source_ref are all None).
        params = _chat_params(getattr(root, "params", None))
        dev_proj = params.get("development") if isinstance(params.get("development"), dict) else {}
        dev_proj.setdefault("surface", "development")
        params["development"] = dev_proj
        root.params = json.dumps(params)
        db.commit()
    mark_development_thread(
        chat_id,
        workflow_id=workflow_id,
        ticket_id=ticket_id,
        source_type=source_type,
        source_ref=source_ref,
        board_key=board_key,
        board_provider=board_provider,
        board_ticket_key=board_ticket_key,
        board_ticket_title=board_ticket_title,
        board_ticket_lane=board_ticket_lane,
        _session_provider=session_provider,
    )
    try:
        from distr.core.initiative.job_progress import report

        report(f"ticket:{int(ticket_id)}" if ticket_id is not None else f"thread:{int(chat_id)}", "thread",
               f"#{int(chat_id)}", title=(title or "").strip() or None)
    except Exception:
        pass  # narration must never affect thread creation
    return int(chat_id)


def mark_development_thread(
    chat_id: int,
    *,
    workflow_id: int | None = None,
    ticket_id: int | None = None,
    source_type: str = "prompt",
    source_ref: str | None = None,
    board_key: str | None = None,
    board_provider: str | None = None,
    board_ticket_key: str | None = None,
    board_ticket_title: str | None = None,
    board_ticket_lane: str | None = None,
    require_current_local_ticket: bool = False,
    expected_workflow_project: tuple[int, int | None] | None = None,
    worktree_path: str | None = None,
    _session_provider=None,
) -> None:
    session_provider = _session_provider or get_session
    with session_provider() as db:
        if (require_current_local_ticket or expected_workflow_project is not None) and db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        root = (db.get(Chat, int(chat_id), with_for_update=True)
                if expected_workflow_project is not None else db.get(Chat, int(chat_id)))
        if root is None:
            raise ValueError(f"Development thread #{chat_id} was not found.")
        if root.parent_id is not None or not is_development_thread(db, root):
            raise DevelopmentThreadConflict("A main conversation cannot be converted to a Development thread.")
        existing_worktree = development_thread_metadata(root).get("worktree")
        if existing_worktree is not None and workflow_id is not None:
            raise DevelopmentThreadConflict("A thread bound to a Git worktree cannot run a workflow.")
        worktree = None
        if worktree_path is not None:
            from distr.core.db.projects import Project
            from distr.core.workflow.development_worktree import validate_development_worktree

            project = db.get(Project, int(root.project_id)) if root.project_id else None
            if not require_current_local_ticket or workflow_id is not None or project is None:
                raise DevelopmentThreadConflict("A separate worktree requires a direct Development thread linked to a local ticket.")
            worktree = validate_development_worktree(project.folder_location, worktree_path)
            if existing_worktree is not None and worktree != existing_worktree:
                raise DevelopmentThreadConflict("The thread is already bound to a different Git worktree.")
        if expected_workflow_project is not None:
            expected_workflow_id, expected_project_id = expected_workflow_project
            if (root.parent_id is not None or root.project_id != expected_project_id
                    or str(development_thread_metadata(root).get("workflow_id")) != str(expected_workflow_id)):
                raise DevelopmentThreadConflict("The Development thread's project or workflow changed. Refresh and retry.")
        if ticket_id is not None:
            from distr.core.db.kanban import KanbanTicket

            if require_current_local_ticket:
                try:
                    ticket, project_id = require_unlinked_local_ticket_scope(db, int(ticket_id), board_key)
                except LookupError as exc:
                    raise DevelopmentThreadConflict(str(exc)) from exc
                if root.project_id != project_id:
                    raise DevelopmentThreadConflict("The ticket's project changed. Refresh the board and reopen the ticket.")
                ticket.linked_project_id = project_id
            else:
                ticket = db.get(KanbanTicket, int(ticket_id))
            if ticket is not None:
                source_is_development = is_development_thread(db, ticket.source_chat_id)
                if ticket.source_chat_id not in (None, int(root.id)) and source_is_development:
                    raise DevelopmentThreadConflict(
                        f"Ticket #{ticket.id} already belongs to Development thread #{ticket.source_chat_id}."
                    )
                prior_owners = (
                    db.query(KanbanTicket)
                    .filter(
                        KanbanTicket.source_chat_id == int(root.id),
                        KanbanTicket.id != int(ticket.id),
                    )
                    .all()
                )
                for owned in prior_owners:
                    owned.source_chat_id = None
                if prior_owners:
                    db.flush()
                # Keep an ordinary conversation link as provenance; ownership is in DevelopmentWorkItem.
                if ticket.source_chat_id is None or source_is_development:
                    ticket.source_chat_id = int(root.id)
                board_ticket_title = synchronize_linked_ticket_title(db, ticket) or board_ticket_title
        _upsert_work_item(
            db,
            root,
            workflow_id=workflow_id,
            ticket_id=ticket_id,
            source_type=source_type,
            source_ref=source_ref,
            board_key=board_key,
            board_provider=board_provider,
            board_ticket_key=board_ticket_key,
            board_ticket_title=board_ticket_title,
            board_ticket_lane=board_ticket_lane,
        )
        if worktree is not None:
            params = _chat_params(root.params)
            params["development"]["worktree"] = worktree
            root.params = json.dumps(params)
        db.commit()
    # A ticket linked to this thread shows the thread's files in its Files tab.
    if ticket_id is not None:
        from distr.core.incoming.media import sync_thread_files_safely
        sync_thread_files_safely(int(chat_id), int(ticket_id))


def development_thread_receipt_identity(root: Chat) -> str | None:
    """Distinguish separately created threads that share a local numeric ID."""
    if root.created_date is None:
        return None
    return sha256(f"{root.id}:{root.created_date.isoformat()}".encode()).hexdigest()


def development_scope_identity(project_id, metadata: dict, *, chat_id: int) -> tuple:
    """The immutable work scope captured by a direct dispatch claim."""
    scope = (
        int(project_id) if project_id is not None else -int(chat_id),
        _clean(metadata.get('board_key')), _provider(metadata.get('board_provider')),
        int(metadata['ticket_id']) if metadata.get('ticket_id') is not None else None,
        _clean(metadata.get('board_ticket_key')),
    )
    worktree = metadata.get("worktree")
    if isinstance(worktree, dict):
        scope += (worktree.get("path"), worktree.get("git_dir"))
    return scope


def _scope_execution_active(db, root, metadata: dict) -> bool:
    from distr.core.workflow.development_harness import ACTIVE_EXECUTION_STATUSES
    from distr.core.db.kanban import ProjectExecutionSession
    from distr.core.db.workflow import AutoWorkflowRun, DevelopmentCommand
    active = set(ACTIVE_EXECUTION_STATUSES) | {'pending', 'dispatching', 'paused'}
    if metadata.get("proactive_dispatch"):
        return True
    execution = metadata.get('execution') or {}
    if not isinstance(execution,dict):
        raise ValueError('Review the invalid Development execution state before changing its project, board or ticket.')
    if str(execution.get('status') or '').strip().lower() in active:
        return True
    if db.query(AutoWorkflowRun.id).filter(AutoWorkflowRun.chat_id == root.id,
            func.lower(AutoWorkflowRun.status).in_(active)).first():
        return True
    if db.query(DevelopmentCommand.id).filter(DevelopmentCommand.chat_id == root.id,
            DevelopmentCommand.status == 'dispatching').first():
        return True
    session_id = execution.get('execution_session_id')
    ticket_id = metadata.get('ticket_id')
    if session_id is not None or ticket_id is not None:
        from sqlalchemy import or_
        scopes = []
        if session_id is not None: scopes.append(ProjectExecutionSession.id == int(session_id))
        if ticket_id is not None: scopes.append(ProjectExecutionSession.ticket_id == int(ticket_id))
        if db.query(ProjectExecutionSession.id).filter(or_(*scopes),
                func.lower(ProjectExecutionSession.status).in_(active)).first():
            return True
    return False


def _require_idle_scope_change(db, root, metadata, requested_scope) -> None:
    if requested_scope == development_scope_identity(root.project_id, metadata, chat_id=root.id):
        return
    if metadata.get("worktree") is not None:
        raise DevelopmentThreadConflict("A thread bound to a Git worktree cannot change its project, board or ticket.")
    if _scope_execution_active(db, root, metadata):
        raise DevelopmentThreadConflict(
            "Stop or finish the active Development work before changing its project, board or ticket."
        )


def _release_local_ticket_link(db, chat_id: int) -> None:
    from distr.core.db.kanban import KanbanTicket

    db.query(KanbanTicket).filter_by(source_chat_id=chat_id).update(
        {KanbanTicket.source_chat_id: None}, synchronize_session="fetch",
    )


def rebind_development_thread(
    chat_id: int,
    *,
    project_id: int | None,
    board_key: str | None,
    board_provider: str | None,
    title: str | None = None,
    ticket_id: int | None = None,
    board_ticket_key: str | None = None,
    board_ticket_title: str | None = None,
    board_ticket_lane: str | None = None,
    permission_profile: dict[str, Any] | None = None,
    remote_continuation: bool | None = None,
    _scope_fields: set[str] | None = None,
) -> dict[str, Any]:
    """Atomically move a Development thread and clear stale scope fields."""
    from distr.core import db as db_mod

    with db_mod.get_session() as db:
        if db.get_bind().dialect.name == 'sqlite':
            # Serialize with the dispatcher's initial scope claim, before read.
            db.connection().exec_driver_sql('BEGIN IMMEDIATE')
        root = db.get(Chat, int(chat_id))
        if root is None or root.parent_id is not None:
            raise ValueError(f"Development thread #{chat_id} was not found.")
        metadata = development_thread_metadata(root)
        previous_ticket_id = metadata.get("ticket_id")
        item = (
            db.query(DevelopmentWorkItem)
            .filter(DevelopmentWorkItem.chat_id == int(chat_id))
            .first()
        )
        workflow_id = metadata.get("workflow_id")
        if workflow_id is None and item is not None:
            workflow_id = item.workflow_id
        if not metadata and item is None:
            raise ValueError("This conversation is not a Development thread.")
        if _scope_fields is not None and "project_id" not in _scope_fields:
            project_id = root.project_id
        preserve_scope = (
            _scope_fields is not None and not (_scope_fields - {"project_id"})
            and project_id == root.project_id
        )
        if preserve_scope:
            project_id = root.project_id
            board_key = metadata.get("board_key")
            board_provider = metadata.get("board_provider")
            ticket_id = metadata.get("ticket_id")
            board_ticket_key = metadata.get("board_ticket_key")
            board_ticket_title = metadata.get("board_ticket_title")
            board_ticket_lane = metadata.get("board_ticket_lane")
        from distr.core.db.kanban import KanbanTicket
        owned_ticket = (
            db.query(KanbanTicket)
            .filter(
                KanbanTicket.source_chat_id == root.id,
                KanbanTicket.merged_into_ticket_id.is_(None),
            )
            .order_by(KanbanTicket.id.desc())
            .first()
        )
        clear_binding = not preserve_scope and not any((board_key, board_provider, ticket_id, board_ticket_key))
        next_ticket_id = int(ticket_id) if ticket_id is not None else (
            owned_ticket.id if owned_ticket is not None and not clear_binding else None
        )
        requested_scope = development_scope_identity(project_id, {
            'board_key':board_key, 'board_provider':board_provider, 'ticket_id':next_ticket_id,
            'board_ticket_key':board_ticket_key or (str(next_ticket_id) if next_ticket_id is not None else None),
            'worktree': metadata.get('worktree'),
        }, chat_id=root.id)
        _require_idle_scope_change(db, root, metadata, requested_scope)
        if title is not None:
            clean_title = _clean(title)
            if not clean_title:
                raise ValueError("Thread title cannot be empty.")
            root.title = clean_title
            try:
                context = json.loads(root.additional_context or "{}")
            except (TypeError, ValueError):
                context = {}
            title_auto = context.get("title_auto") if isinstance(context.get("title_auto"), dict) else {}
            title_auto["manual"] = True
            context["title_auto"] = title_auto
            root.additional_context = json.dumps(context)
        root.project_id = int(project_id) if project_id is not None else None
        if clear_binding:
            _release_local_ticket_link(db, root.id)
            board_ticket_title = board_ticket_lane = None
        else:
            ticket_id, created_ticket_key, created_ticket_lane = _ensure_local_ticket_for_thread(
                db, root, board_key=board_key, ticket_id=ticket_id,
                title=board_ticket_title or root.title,
            )
        if ticket_id is not None:
            board_ticket_key = board_ticket_key or created_ticket_key
            board_ticket_lane = board_ticket_lane or created_ticket_lane
            from distr.core.db.kanban import KanbanTicket

            ticket = db.get(KanbanTicket, int(ticket_id))
            same_ticket = previous_ticket_id is not None and int(previous_ticket_id) == int(ticket_id)
            local_ticket = ticket is not None and not _clean(ticket.external_source)
            if ticket is not None and title is not None and same_ticket and local_ticket:
                board_ticket_title = synchronize_linked_ticket_title(db, ticket, title=root.title)
            elif ticket is not None:
                board_ticket_title = synchronize_linked_ticket_title(db, ticket)
            else:
                board_ticket_title = board_ticket_title or root.title
        item = _upsert_work_item(
            db,
            root,
            workflow_id=int(workflow_id) if workflow_id is not None else None,
            ticket_id=ticket_id,
            source_type=metadata.get("source_type") or "prompt",
            source_ref=metadata.get("source_ref"),
            board_key=board_key,
            board_provider=board_provider,
            board_ticket_key=board_ticket_key,
            board_ticket_title=board_ticket_title,
            board_ticket_lane=board_ticket_lane,
        )
        if permission_profile is not None or remote_continuation is not None:
            params = _chat_params(getattr(root, "params", None))
            development = params.get("development") if isinstance(params.get("development"), dict) else {}
            if permission_profile is not None:
                development["permission_profile"] = dict(permission_profile)
            if remote_continuation is not None:
                development["remote_continuation"] = bool(remote_continuation)
            params["development"] = development
            root.params = json.dumps(params)
        db.commit()
        if ticket_id is not None:
            from distr.core.incoming.media import sync_thread_files_safely
            sync_thread_files_safely(int(root.id), int(ticket_id))
        return {
            "chat_id": int(root.id),
            "title": root.title or "New Chat",
            "project_id": root.project_id,
            "identity_key": item.identity_key,
            "board_key": item.board_key,
            "board_provider": item.board_provider,
            "ticket_id": item.local_ticket_id,
            "board_ticket_key": item.ticket_key,
            "permission_profile": permission_profile,
            "remote_continuation": remote_continuation,
        }


def update_development_thread_settings(
    chat_id: int,
    *,
    title: str,
    permission_profile: dict[str, Any] | None = None,
    remote_continuation: bool | None = None,
) -> dict[str, Any]:
    """Update mutable thread settings while preserving its creation-time scope."""
    return rebind_development_thread(
        int(chat_id),
        title=title,
        project_id=None,
        board_key=None,
        board_provider=None,
        permission_profile=permission_profile,
        remote_continuation=remote_continuation,
        _scope_fields=set(),
    )


def workflow_id_for_development_chat(chat: Chat) -> int | None:
    metadata = development_thread_metadata(chat)
    try:
        return int(metadata.get("workflow_id")) if metadata.get("workflow_id") is not None else None
    except (TypeError, ValueError):
        return None


def repair_development_ownership_integrity(*, _session_provider=None) -> dict[str, int]:
    """Repair stale cross-surface references without deleting user transcripts.

    Missing-root ownership rows are removed, invalid ticket links are detached,
    legacy Development projections are backfilled where identity is unambiguous,
    and conversational pointers are cleared when they target Development.
    """
    from distr.core.db import Settings
    from distr.core.db.kanban import KanbanTicket

    counts = {
        "orphan_work_items_removed": 0,
        "ticket_links_detached": 0,
        "work_items_backfilled": 0,
        "backfill_conflicts": 0,
        "chat_pointers_cleared": 0,
    }
    session_provider = _session_provider or get_session
    with session_provider() as db:
        for item in db.query(DevelopmentWorkItem).all():
            chat = db.get(Chat, int(item.chat_id))
            if chat is None or chat.parent_id is not None:
                db.delete(item)
                counts["orphan_work_items_removed"] += 1

        db.flush()
        for ticket in db.query(KanbanTicket).filter(KanbanTicket.source_chat_id.isnot(None)).all():
            chat = db.get(Chat, int(ticket.source_chat_id))
            if chat is None or chat.parent_id is not None or not is_development_thread(db, chat):
                ticket.source_chat_id = None
                counts["ticket_links_detached"] += 1

        roots = db.query(Chat).filter(Chat.parent_id.is_(None)).all()
        for root in roots:
            metadata = development_thread_metadata(root)
            if not metadata:
                continue
            if db.query(DevelopmentWorkItem.id).filter_by(chat_id=int(root.id)).first():
                continue
            try:
                _upsert_work_item(
                    db,
                    root,
                    workflow_id=metadata.get("workflow_id"),
                    ticket_id=metadata.get("ticket_id"),
                    source_type=metadata.get("source_type") or "prompt",
                    source_ref=metadata.get("source_ref"),
                    board_key=metadata.get("board_key"),
                    board_provider=metadata.get("board_provider"),
                    board_ticket_key=metadata.get("board_ticket_key"),
                    board_ticket_title=metadata.get("board_ticket_title") or root.title,
                    board_ticket_lane=metadata.get("board_ticket_lane"),
                )
                counts["work_items_backfilled"] += 1
            except DevelopmentThreadConflict:
                counts["backfill_conflicts"] += 1

        settings = db.query(Settings).first()
        if settings is not None:
            for key in ("agent_current_chat_id", "last_chat_id"):
                candidate = getattr(settings, key, None)
                if candidate is not None and resolve_conversational_chat_id(db, candidate) is None:
                    setattr(settings, key, None)
                    counts["chat_pointers_cleared"] += 1
        db.commit()
    return counts


# thread1836 2026-10-22: agent-created project threads (Laya submit) were plain chats with no
# DevelopmentWorkItem/params, so /chats?surface=development (sidebar project group, Recent,
# board) never listed them. These helpers give such threads the same metadata + local board
# ticket a UI-created thread gets.
def project_board_key(project_id: int | None, *, _session_provider=None) -> str | None:
    """Return "decisions:<board id>" for the project's active local board, if any."""
    if project_id is None:
        return None
    from distr.core.db.kanban import KanbanBoard

    with (_session_provider or get_session)() as db:
        board = (
            db.query(KanbanBoard)
            .filter(KanbanBoard.default_project_id == int(project_id), KanbanBoard.archived == False)  # noqa: E712
            .order_by(KanbanBoard.id.asc())
            .first()
        )
        return f"decisions:{int(board.id)}" if board is not None else None


def promote_project_thread_to_development(chat_id: int, *, source_type: str = "laya") -> dict[str, Any]:
    """Idempotently make a root project chat a Development thread with a board ticket."""
    with get_session() as db:
        root = db.get(Chat, int(chat_id))
        if root is None or root.parent_id is not None or root.project_id is None:
            return {"chat_id": int(chat_id), "changed": False, "reason": "not a root project chat"}
        project_id = int(root.project_id)
        title = root.title
        already = is_development_thread(db, root)
        has_ticket = development_thread_metadata(root).get("ticket_id") is not None
    if already and has_ticket:
        return {"chat_id": int(chat_id), "changed": False, "reason": "already a development thread"}
    if not already:
        mark_development_thread(int(chat_id), source_type=source_type)
    board_key = project_board_key(project_id)
    binding: dict[str, Any] = {}
    if board_key:
        binding = rebind_development_thread(
            int(chat_id), project_id=project_id, board_key=board_key, board_provider="local",
            board_ticket_title=title,
        )
    return {"chat_id": int(chat_id), "changed": True, "board_key": board_key, "ticket_id": binding.get("ticket_id")}


def find_unpromoted_project_threads(*, since: str = "2026-10-01") -> list[int]:
    """Root, visible, unarchived project chats created since `since` with no Development record."""
    with get_session() as db:
        rows = (
            db.query(Chat)
            .filter(Chat.parent_id == None, Chat.project_id != None, Chat.is_archived == False,  # noqa: E711,E712
                    Chat.is_hidden == False, Chat.created_date >= since)  # noqa: E712
            .order_by(Chat.id.asc())
            .all()
        )
        return [int(c.id) for c in rows if not is_development_thread(db, c)]


# --- fix2 (2026-10-23): autonomy normalisation + thread route inheritance ---
_AUTONOMY_ALIASES = {
    "full": "full", "work": "full", "auto": "full", "trusted": "full",
    "read_write": "full", "read-write": "full", "read/write": "full", "readwrite": "full",
    "goal": "goal",
    "orchestrate": "orchestrate", "orchestrator": "orchestrate",
    "plan": "plan", "planning": "plan",
    "approval": "approval", "approve": "approval", "ask": "approval",
}


def normalize_autonomy_level(value: Any, default: str = "full") -> str | None:
    """Map UI/API autonomy spellings onto full|goal|orchestrate|plan|approval (None if unknown)."""
    clean = str(value if value is not None else "").strip().lower()
    if not clean:
        return default
    return _AUTONOMY_ALIASES.get(clean.replace(" ", "_"))


def execution_route_from_model_route(model_route: Any) -> dict[str, Any]:
    """Build the run execution route for a thread composer *manual* selection."""
    route = model_route if isinstance(model_route, dict) else {}
    if str(route.get("route_mode") or "").strip().lower() != "manual":
        return {}
    backend = str(route.get("backend") or "").strip().lower()
    if not backend:
        return {}
    model = str(route.get("model_name") or route.get("model") or "").strip() or "auto"
    provider = str(route.get("provider") or route.get("model_provider") or "").strip()
    if backend == "pi" and model != "auto":
        try:
            from distr.core.project_cli_backends.timing import resolve_pi_model_provider

            provider = resolve_pi_model_provider(model, provider) or provider
        except Exception:
            pass
    result: dict[str, Any] = {
        "backend": backend,
        "model": model,
        "model_provider": provider,
        "route_mode": "manual",
        "source": "thread_model_route",
        "rationale": f"Inherited the thread composer route {backend} / {provider or 'default'} / {model}.",
    }
    effort = str(route.get("reasoning_effort") or "").strip()
    if effort and backend == "codex":
        result["codex_reasoning_effort"] = effort
    return result


def thread_execution_route(chat_id: int | None, *, _session_provider=None) -> dict[str, Any]:
    """Return the manual composer route of a Development thread, or {}."""
    if chat_id is None:
        return {}
    from distr.core.db import get_session

    with (_session_provider or get_session)() as db:
        chat = db.get(Chat, int(chat_id))
        if chat is None:
            return {}
        if chat.parent_id is not None:
            chat = db.get(Chat, int(chat.parent_id)) or chat
        metadata = development_thread_metadata(chat)
    return execution_route_from_model_route(metadata.get("model_route"))
