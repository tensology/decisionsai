"""External board catalog, detail cache, image proxy, and copy helpers."""
from fastapi import APIRouter, HTTPException, File, UploadFile, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, or_
from sqlalchemy.orm import selectinload
from typing import Optional, List, Tuple, Any
from urllib.parse import quote, urlparse, unquote
from datetime import datetime, timezone
import html
import json
import logging
import mimetypes
import re
import os
import shutil
import subprocess
import tempfile
import threading
import asyncio
import secrets
import time
import base64
from pathlib import Path
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives import serialization

from distr.core.paths import DB_DIR
from distr.gui.web.pagination import clamp_limit, clamp_offset
from distr.core.integrations.telegram.utils import relay_internal_token
from distr.core.integrations.whatsapp.paths import resolve_whatsapp_media_disk_path
from distr.core.kanban.ticket_policy import (
    infer_ticket_complexity,
    normalize_source_provider,
    normalize_ticket_complexity,
    resolve_ticket_complexity,
)
from distr.core.kanban.lifecycle import ensure_delivery_lanes, ensure_project_boards
from distr.core.kanban.validation import (
    ValidationBlocked, inspect_ticket_validation, record_ticket_acceptance, require_validation_lane,
)
from distr.core.db.orm_compat import orm_get_by_id
from distr.core.db import WhatsAppMessage
from distr.core.db.kanban import (
    KanbanBoard, KanbanLane, KanbanTicket,
    KanbanTicketFile, KanbanTicketLink, KanbanTicketTodo, KanbanTicketAuditEntry,
)
from distr.core.db.projects import Project
from distr.gui.web.routes.kanban._runtime import (
    KANBAN_UPLOADS_DIR,
    get_session,
    logger,
    ticket_file_payload as _ticket_file_payload,
)
from distr.gui.web.routes.kanban.thread_drafts import (
    _ticket_prompt_plain_text,
)
from distr.gui.web.routes.kanban.external_sync import (
    _apply_ticket_source_fields,
    _find_jira_attachment,
    _jira_board_column_config_columns,
    _jira_proxy_src_attr,
    _jira_url_should_proxy,
    _jira_wiki_attachments_to_html,
    _load_json_connected_accounts,
    _parse_jira_description,
    _project_context_payload,
    _ticket_source_payload,
    esc_html,
)

# ── External board detail cache (keep until reload or a cache miss after create) ──
_BOARD_DETAIL_LOCK = threading.Lock()
_BOARD_DETAIL_CACHE: dict = {}
_BOARD_DETAIL_REFRESHING: set = set()

_EXTERNAL_BOARD_LIST_LOCK = threading.Lock()
_EXTERNAL_BOARD_LIST_CACHE: dict = {}
_EXTERNAL_BOARD_LIST_REFRESHING = False
_EXTERNAL_BOARD_LIST_STALE_AFTER_SEC = 120.0

_PROXY_IMAGE_LOCK = threading.Lock()
_PROXY_IMAGE_CACHE: dict = {}
_PROXY_IMAGE_TTL_SEC = 300.0
_PROXY_IMAGE_MAX_BYTES = 12 * 1024 * 1024
_PROXY_IMAGE_MAX_ENTRIES = 128


def _external_board_detail_cache_key(provider: str, board_id: str) -> str:
    return f"{(provider or '').lower()}:{board_id}"


def _invalidate_external_board_detail_cache(provider: str, board_id: str) -> None:
    key = _external_board_detail_cache_key(provider, board_id)
    with _BOARD_DETAIL_LOCK:
        _BOARD_DETAIL_CACHE.pop(key, None)
        _BOARD_DETAIL_REFRESHING.discard(key)


def _move_external_board_detail_cache_ticket(
    provider: str,
    board_id: str,
    ticket_id: str,
    target_lane_id: str,
    position: int,
) -> bool:
    """Apply a confirmed provider move to the cached board without discarding the snapshot."""
    key = _external_board_detail_cache_key(provider, board_id)
    with _BOARD_DETAIL_LOCK:
        entry = _BOARD_DETAIL_CACHE.get(key)
        body = entry.get("body") if entry else None
        lanes = body.get("lanes") if isinstance(body, dict) else None
        if not isinstance(lanes, list):
            return False
        moved = None
        for lane in lanes:
            if not isinstance(lane, dict):
                continue
            cards = lane.get("tickets") if isinstance(lane.get("tickets"), list) else lane.get("cards")
            if not isinstance(cards, list):
                continue
            for index, card in enumerate(cards):
                if isinstance(card, dict) and str(card.get("id") or card.get("key") or "") == str(ticket_id):
                    moved = cards.pop(index)
                    break
            if moved is not None:
                break
        target = next(
            (
                lane
                for lane in lanes
                if isinstance(lane, dict)
                and any(str(lane.get(field) or "") == str(target_lane_id) for field in ("id", "key", "name"))
            ),
            None,
        )
        if moved is None or target is None:
            return False
        cards = target.get("tickets") if isinstance(target.get("tickets"), list) else target.get("cards")
        if not isinstance(cards, list):
            cards = []
            target["tickets"] = cards
        cards.insert(max(0, min(int(position), len(cards))), moved)
        entry["t"] = time.time()
        return True


def _load_external_board_remote_catalog() -> dict:
    """Fetch remote Jira/Trello board catalogs without local DB config."""
    trello_boards: list[dict] = []
    jira_boards: list[dict] = []
    try:
        from distr.core.settings import load_settings_from_db
        import json as _json

        settings = load_settings_from_db()
        raw = settings.get("connected_accounts") or "[]"
        if isinstance(raw, str):
            try:
                accounts = _json.loads(raw)
            except Exception:
                accounts = []
        else:
            accounts = raw if isinstance(raw, list) else []
        if not accounts:
            logger.info("External boards: no connected accounts found")
            return {"trello": [], "jira": []}
        logger.info("External boards: found %d connected accounts", len(accounts))
        for acct in accounts:
            provider = acct.get("provider", "").lower()
            if provider == "trello" and acct.get("api_key") and acct.get("api_token") and acct.get("is_valid", True):
                try:
                    import requests

                    resp = requests.get(
                        "https://api.trello.com/1/members/me/boards",
                        params={"key": acct["api_key"], "token": acct["api_token"], "fields": "name,url,closed"},
                        timeout=10,
                    )
                    if resp.status_code == 200:
                        for b in resp.json():
                            if not b.get("closed", False):
                                trello_boards.append({
                                    "id": b["id"],
                                    "name": b["name"],
                                    "url": b.get("url", ""),
                                    "can_create_ticket": True,
                                })
                except Exception as e:
                    logger.warning("Trello board fetch failed: %s", e)
            elif provider == "jira" and acct.get("email") and acct.get("api_token") and acct.get("is_valid", True):
                domain = acct.get("domain") or ""
                if not domain:
                    server_url = (acct.get("server_url") or "").strip().rstrip("/")
                    if server_url:
                        domain = server_url.replace("https://", "").replace("http://", "").split("/")[0]
                if not domain:
                    continue
                try:
                    import requests
                    from requests.auth import HTTPBasicAuth

                    base_url = f"https://{domain}"
                    start_at = 0
                    for _ in range(5):
                        resp = requests.get(
                            f"{base_url}/rest/agile/1.0/board",
                            params={"startAt": start_at, "maxResults": 100},
                            auth=HTTPBasicAuth(acct["email"], acct["api_token"]),
                            headers={"Accept": "application/json"},
                            timeout=10,
                        )
                        if resp.status_code != 200:
                            break
                        payload = resp.json() or {}
                        values = payload.get("values", [])
                        for b in values:
                            location = b.get("location") or {}
                            jira_boards.append({
                                "id": str(b["id"]),
                                "name": b["name"],
                                "url": f"https://{domain}/jira/software/projects/{location.get('projectKey', '')}/boards/{b['id']}",
                                "project_name": location.get("projectName") or "",
                                "project_key": location.get("projectKey") or "",
                                "can_create_ticket": True,
                            })
                        if payload.get("isLast", True) or not values:
                            break
                        start_at += len(values)
                except Exception as e:
                    logger.warning("Jira board fetch failed: %s", e)
    except Exception as e:
        logger.warning("External board fetch error: %s", e)
    return {"trello": trello_boards, "jira": jira_boards}

def _external_board_local_config_index() -> dict[str, dict]:
    with get_session() as s:
        external_config_boards = s.query(KanbanBoard).filter(KanbanBoard.source.in_(["trello", "jira"])).all()
        project_ids = {int(b.default_project_id) for b in external_config_boards if b.default_project_id}
        projects = {
            p.id: p
            for p in s.query(Project).filter(Project.id.in_(project_ids)).all()
        } if project_ids else {}
        out: dict[str, dict] = {}
        for b in external_config_boards:
            key = f"{b.source}:{b.external_board_id}"
            default_project = projects.get(b.default_project_id)
            out[key] = {
                "local_id": b.id,
                "has_local_config": True,
                "modified_date": _external_board_activity_iso(b.modified_date),
                "default_project_id": b.default_project_id,
                **_project_context_payload(default_project, "default"),
                "default_workflow_id": b.default_workflow_id,
                "color": b.color,
                "can_create_ticket": True,
            }
        return out

def _merge_external_board_local_configs(remote_payload: dict | None) -> dict:
    remote_payload = remote_payload or {"trello": [], "jira": []}
    local_configs = _external_board_local_config_index()
    merged: dict[str, list[dict]] = {"trello": [], "jira": []}
    for provider in ("trello", "jira"):
        rows: list[dict] = []
        for board in remote_payload.get(provider) or []:
            if not isinstance(board, dict):
                continue
            row = dict(board)
            row.update(local_configs.get(f"{provider}:{board.get('id')}", {}))
            rows.append(row)
        merged[provider] = _sort_external_board_list(rows)
    return merged

def _external_board_list_fetch_worker() -> None:
    global _EXTERNAL_BOARD_LIST_REFRESHING
    body = _load_external_board_remote_catalog()
    with _EXTERNAL_BOARD_LIST_LOCK:
        _EXTERNAL_BOARD_LIST_CACHE.clear()
        _EXTERNAL_BOARD_LIST_CACHE.update({"ready": True, "t": time.time(), "body": body})
        _EXTERNAL_BOARD_LIST_REFRESHING = False

def _schedule_external_board_list_refresh() -> None:
    global _EXTERNAL_BOARD_LIST_REFRESHING
    with _EXTERNAL_BOARD_LIST_LOCK:
        if _EXTERNAL_BOARD_LIST_REFRESHING:
            return
        _EXTERNAL_BOARD_LIST_REFRESHING = True
    threading.Thread(
        target=_external_board_list_fetch_worker,
        name="kanban-external-board-list",
        daemon=True,
    ).start()

def external_board_catalog(force_refresh: bool = False) -> dict:
    """Return cached Jira/Trello board catalogs immediately and refresh in the background when stale."""
    if force_refresh:
        _invalidate_external_board_list_cache()
    now = time.time()
    with _EXTERNAL_BOARD_LIST_LOCK:
        ent = dict(_EXTERNAL_BOARD_LIST_CACHE) if _EXTERNAL_BOARD_LIST_CACHE else None
    if ent and ent.get("ready"):
        age = now - float(ent.get("t") or 0.0)
        stale = age > _EXTERNAL_BOARD_LIST_STALE_AFTER_SEC
        if stale:
            _schedule_external_board_list_refresh()
        payload = _merge_external_board_local_configs(ent.get("body") or {})
        payload["cache_ready"] = True
        payload["cache_stale"] = stale
        return payload
    _schedule_external_board_list_refresh()
    payload = _merge_external_board_local_configs({"trello": [], "jira": []})
    payload["cache_ready"] = False
    payload["cache_stale"] = False
    return payload

def _invalidate_external_board_list_cache() -> None:
    global _EXTERNAL_BOARD_LIST_REFRESHING
    with _EXTERNAL_BOARD_LIST_LOCK:
        _EXTERNAL_BOARD_LIST_CACHE.clear()
        _EXTERNAL_BOARD_LIST_REFRESHING = False


def _resolve_local_destination_lane(session, board_id: int, lane_id: Optional[int] = None):
    """Return (board, lane) for a local database board and optional destination lane."""
    board = session.query(KanbanBoard).filter_by(id=board_id, source="database").first()
    if not board:
        return None, None
    if lane_id is not None:
        lane = (
            session.query(KanbanLane)
            .filter(KanbanLane.id == lane_id, KanbanLane.board_id == board.id)
            .first()
        )
        if not lane:
            return board, None
        return board, lane
    lane = (
        session.query(KanbanLane)
        .filter_by(board_id=board.id)
        .order_by(KanbanLane.position)
        .first()
    )
    return board, lane


def _find_existing_external_copy(
    session,
    external_source: Optional[str],
    external_id: Optional[str],
    *,
    board_id: Optional[int] = None,
    workflow_id: Optional[int] = None,
):
    if not external_source or not external_id:
        return None
    def _scope(query):
        if board_id is not None:
            query = (
                query.join(KanbanLane, KanbanTicket.lane_id == KanbanLane.id)
                .filter(KanbanLane.board_id == int(board_id))
            )
        if workflow_id is not None:
            query = query.filter(KanbanTicket.linked_workflow_id == int(workflow_id))
        return query

    existing = (
        _scope(session.query(KanbanTicket))
        .filter(
            KanbanTicket.external_source == external_source,
            KanbanTicket.external_id == external_id,
        )
        .order_by(KanbanTicket.id.desc())
        .first()
    )
    if existing:
        return existing
    return (
        _scope(session.query(KanbanTicket))
        .filter(
            KanbanTicket.source_provider == normalize_source_provider(external_source),
            KanbanTicket.source_external_id == external_id,
        )
        .order_by(KanbanTicket.id.desc())
        .first()
    )


def _copy_external_ticket_into_lane(
    session,
    board: KanbanBoard,
    dest_lane: KanbanLane,
    *,
    title: str,
    description: str = "",
    priority: str = "medium",
    complexity: Optional[str] = None,
    time_estimate: str = "",
    time_spent: str = "",
    external_source: Optional[str] = None,
    external_id: Optional[str] = None,
    external_url: Optional[str] = None,
    linked_project_id: Optional[int] = None,
    linked_workflow_id: Optional[int] = None,
    source_chat_id: Optional[int] = None,
    media: Optional[List[dict]] = None,
    todos: Optional[List[dict]] = None,
    position: Optional[int] = None,
    skip_workflow_linked: bool = False,
) -> dict:
    """Insert or reuse a copied external ticket on a local lane."""
    effective_project_id = linked_project_id if linked_project_id is not None else board.default_project_id
    # ponytail: workflows attach in-thread via run_workflow; boards do not own a default
    effective_workflow_id = linked_workflow_id
    existing_external_ticket = _find_existing_external_copy(
        session,
        external_source,
        external_id,
        board_id=board.id,
        workflow_id=effective_workflow_id,
    )
    if existing_external_ticket:
        if (
            existing_external_ticket.linked_workflow_id
            and effective_workflow_id
            and int(existing_external_ticket.linked_workflow_id) != int(effective_workflow_id)
        ):
            if skip_workflow_linked:
                return {
                    "id": existing_external_ticket.id,
                    "reused": True,
                    "skipped": True,
                    "skip_reason": "already_linked_to_workflow",
                }
            raise HTTPException(409, "Ticket is already linked to a workflow")
        existing_external_ticket.linked_workflow_id = effective_workflow_id
        existing_external_ticket.linked_project_id = (
            effective_project_id or existing_external_ticket.linked_project_id
        )
        if not existing_external_ticket.workflow_queue_position and effective_workflow_id:
            max_queue_pos = (
                session.query(KanbanTicket.workflow_queue_position)
                .filter(KanbanTicket.linked_workflow_id == effective_workflow_id)
                .order_by(KanbanTicket.workflow_queue_position.desc())
                .first()
            )
            existing_external_ticket.workflow_queue_position = (
                (max_queue_pos[0] if max_queue_pos and max_queue_pos[0] is not None else -1) + 1
            )
        _attach_external_media_links(session, existing_external_ticket.id, external_source, media or [])
        _attach_external_todos(session, existing_external_ticket.id, todos or [])
        return {"id": existing_external_ticket.id, "reused": True, "skipped": False}
    if position is None:
        max_pos = max([t.position for t in dest_lane.tickets], default=-1)
        position = max_pos + 1
    ticket = KanbanTicket(
        lane_id=dest_lane.id,
        title=title,
        description=description or "",
        priority=priority or "medium",
        complexity=resolve_ticket_complexity(title, description or "", requested=complexity),
        time_estimate=time_estimate or "",
        time_spent=time_spent or "",
        position=position,
        external_source=external_source,
        external_id=external_id,
        external_url=external_url,
        source_provider=normalize_source_provider(external_source) or None,
        source_external_id=external_id,
        source_url=external_url,
        source_label=external_source,
        linked_workflow_id=effective_workflow_id,
        linked_project_id=effective_project_id,
        source_chat_id=source_chat_id,
    )
    session.add(ticket)
    session.flush()
    _attach_external_media_links(session, ticket.id, external_source, media or [])
    _attach_external_todos(session, ticket.id, todos or [])
    return {"id": ticket.id, "reused": False, "skipped": False}


def _external_media_link_url(source: Optional[str], media: dict) -> str:
    url = str((media or {}).get("url") or (media or {}).get("download_url") or (media or {}).get("content") or "").strip()
    thumb = str((media or {}).get("thumbnail") or "").strip()
    link = url or thumb
    if (source or "").lower().strip() == "jira" and link and _jira_url_should_proxy(link):
        return _jira_proxy_src_attr(link)
    return link


def _attach_external_media_links(session, ticket_id: int, source: Optional[str], media_rows: List[dict]) -> None:
    seen: set[str] = {
        str(row[0] or "").strip()
        for row in session.query(KanbanTicketLink.url).filter(KanbanTicketLink.ticket_id == ticket_id).all()
        if str(row[0] or "").strip()
    }
    for idx, media in enumerate(media_rows or [], start=1):
        if not isinstance(media, dict):
            continue
        url = _external_media_link_url(source, media)
        if not url or url in seen:
            continue
        seen.add(url)
        name = (
            str(media.get("name") or media.get("filename") or media.get("title") or "").strip()
            or f"Attachment {idx}"
        )
        session.add(KanbanTicketLink(ticket_id=ticket_id, title=f"Attachment: {name}", url=url))


def _attach_external_todos(session, ticket_id: int, todo_rows: List[dict]) -> None:
    existing: set[str] = {
        str(row[0] or "").strip().lower()
        for row in session.query(KanbanTicketTodo.text).filter(KanbanTicketTodo.ticket_id == ticket_id).all()
        if str(row[0] or "").strip()
    }
    max_pos_row = (
        session.query(KanbanTicketTodo.position)
        .filter(KanbanTicketTodo.ticket_id == ticket_id)
        .order_by(KanbanTicketTodo.position.desc())
        .first()
    )
    next_pos = (max_pos_row[0] if max_pos_row and max_pos_row[0] is not None else -1) + 1
    for todo in todo_rows or []:
        if not isinstance(todo, dict):
            continue
        text = str(todo.get("text") or todo.get("title") or todo.get("name") or "").strip()
        if not text or text.lower() in existing:
            continue
        existing.add(text.lower())
        session.add(KanbanTicketTodo(
            ticket_id=ticket_id,
            text=text,
            done=bool(todo.get("done") or todo.get("completed") or False),
            position=next_pos,
        ))
        next_pos += 1


def _overlay_external_board_local_ticket_cache(provider: str, lanes: list[dict]) -> None:
    external_ids: set[str] = set()
    for lane in lanes or []:
        if not isinstance(lane, dict):
            continue
        for card in lane.get("tickets", []):
            if isinstance(card, dict) and card.get("id"):
                external_ids.add(str(card.get("id")))
    if not external_ids:
        return
    with get_session() as s:
        rows = (
            s.query(KanbanTicket)
            .filter(
                KanbanTicket.external_source == provider,
                KanbanTicket.external_id.in_(external_ids),
            )
            .order_by(KanbanTicket.modified_date.desc(), KanbanTicket.id.desc())
            .all()
        )
        by_external_id: dict[str, KanbanTicket] = {}
        for row in rows:
            key = str(row.external_id or "")
            if key and key not in by_external_id:
                by_external_id[key] = row
        for lane in lanes or []:
            if not isinstance(lane, dict):
                continue
            for card in lane.get("tickets", []):
                if not isinstance(card, dict):
                    continue
                cached = by_external_id.get(str(card.get("id") or ""))
                if not cached:
                    continue
                local_todos = [
                    {"id": td.id, "text": td.text, "done": td.done, "position": td.position}
                    for td in cached.todos
                ]
                card["local_cache_id"] = cached.id
                card["context_notes"] = cached.context_notes or ""
                card["priority"] = cached.priority or card.get("priority") or "medium"
                card["complexity"] = normalize_ticket_complexity(cached.complexity)
                card["links"] = [{"id": l.id, "title": l.title, "url": l.url} for l in cached.links]
                card["files"] = [_ticket_file_payload(cached.id, f) for f in cached.files]
                if local_todos:
                    card["todos"] = local_todos


def _external_board_detail_fetch_worker(provider: str, board_id: str, key: str) -> None:
    try:
        body = _build_external_board_detail_payload(provider, board_id)
    except Exception as e:
        logger.exception("Background external board fetch failed (%s)", key)
        body = {
            "name": "",
            "url": "",
            "lanes": [],
            "can_create_ticket": True,
            "cache_error": str(e) or type(e).__name__,
        }
    with _BOARD_DETAIL_LOCK:
        _BOARD_DETAIL_CACHE[key] = {"ready": True, "t": time.time(), "body": body}
        _BOARD_DETAIL_REFRESHING.discard(key)


def _schedule_external_board_detail_refresh(provider: str, board_id: str, key: str) -> None:
    with _BOARD_DETAIL_LOCK:
        if key in _BOARD_DETAIL_REFRESHING:
            return
        _BOARD_DETAIL_REFRESHING.add(key)
    threading.Thread(
        target=_external_board_detail_fetch_worker,
        args=(provider, board_id, key),
        name=f"kanban-board-{key}",
        daemon=True,
    ).start()


def _jira_proxy_url_allowed(url: str, accounts: list) -> bool:
    try:
        p = urlparse(url)
        host = (p.hostname or "").lower()
    except Exception:
        return False
    if not host or p.scheme not in ("https", "http"):
        return False
    if host.endswith(".atlassian.net") or host.endswith(".atlassian.com"):
        return True
    for acct in accounts:
        if (acct.get("provider") or "").lower() != "jira":
            continue
        d = (acct.get("domain") or "").strip().lower()
        if not d:
            su = (acct.get("server_url") or "").strip().rstrip("/")
            if su:
                d = su.replace("https://", "").replace("http://", "").split("/")[0].lower()
        if not d:
            continue
        if host == d or host.endswith("." + d):
            return True
    return False


def _proxy_external_image_sync(provider: str, url: str) -> Tuple[bytes, str]:
    """Fetch binary image for Jira/Trello; returns (body, content_type). Raises HTTPException."""
    if not url:
        raise HTTPException(400, "Missing url parameter")
    if provider not in ("trello", "jira"):
        raise HTTPException(400, "Provider must be 'trello' or 'jira'")
    try:
        raw_url = unquote(url)
    except Exception:
        raw_url = url
    try:
        accounts = _load_json_connected_accounts()
    except Exception:
        accounts = []

    import hashlib
    ckey = hashlib.sha256(f"{provider}:{raw_url}".encode("utf-8", errors="replace")).hexdigest()
    now = time.time()
    with _PROXY_IMAGE_LOCK:
        hit = _PROXY_IMAGE_CACHE.get(ckey)
        if hit and (now - hit[0] < _PROXY_IMAGE_TTL_SEC):
            return hit[1], hit[2]

    import requests as req_lib

    if provider == "trello":
        for acct in accounts:
            if acct.get("provider", "").lower() == "trello" and acct.get("api_key") and acct.get("api_token"):
                sep = "&" if "?" in raw_url else "?"
                authed_url = (
                    f"{raw_url}{sep}key={acct['api_key']}&token={acct['api_token']}"
                    if "key=" not in raw_url
                    else raw_url
                )
                try:
                    r = req_lib.get(authed_url, timeout=15, stream=True)
                except req_lib.exceptions.RequestException as e:
                    logger.warning("Trello proxy-image request failed: %s", e)
                    continue
                if r.status_code == 200:
                    data = r.content
                    if len(data) > _PROXY_IMAGE_MAX_BYTES:
                        raise HTTPException(413, "Image too large")
                    content_type = r.headers.get("content-type", "image/png")
                    with _PROXY_IMAGE_LOCK:
                        if len(_PROXY_IMAGE_CACHE) >= _PROXY_IMAGE_MAX_ENTRIES:
                            oldest = min(_PROXY_IMAGE_CACHE, key=lambda k: _PROXY_IMAGE_CACHE[k][0])
                            _PROXY_IMAGE_CACHE.pop(oldest, None)
                        _PROXY_IMAGE_CACHE[ckey] = (now, data, content_type)
                    return data, content_type
                logger.warning("Trello proxy-image HTTP %s", r.status_code)
                continue
        raise HTTPException(404, "No valid Trello account or image not found")

    if not _jira_proxy_url_allowed(raw_url, accounts):
        raise HTTPException(400, "URL not allowed for Jira image proxy")

    from requests.auth import HTTPBasicAuth

    last_status: Optional[int] = None
    last_detail = ""
    for acct in accounts:
        if acct.get("provider", "").lower() != "jira" or not acct.get("email") or not acct.get("api_token"):
            continue
        auth = HTTPBasicAuth(acct["email"], acct["api_token"])
        try:
            r = req_lib.get(raw_url, auth=auth, timeout=15, stream=True)
        except req_lib.exceptions.RequestException as e:
            logger.warning("Jira proxy-image request failed: %s", e)
            continue
        last_status = r.status_code
        last_detail = (r.text or "")[:200]
        if r.status_code == 200:
            try:
                data = r.content
            except Exception as e:
                logger.warning("Jira proxy-image read body failed: %s", e)
                continue
            if len(data) > _PROXY_IMAGE_MAX_BYTES:
                raise HTTPException(413, "Image too large")
            content_type = r.headers.get("content-type", "image/png")
            if "image/" not in content_type and "octet-stream" not in content_type:
                content_type = "image/png"
            with _PROXY_IMAGE_LOCK:
                if len(_PROXY_IMAGE_CACHE) >= _PROXY_IMAGE_MAX_ENTRIES:
                    oldest = min(_PROXY_IMAGE_CACHE, key=lambda k: _PROXY_IMAGE_CACHE[k][0])
                    _PROXY_IMAGE_CACHE.pop(oldest, None)
                _PROXY_IMAGE_CACHE[ckey] = (now, data, content_type)
            return data, content_type
        continue

    if last_status and 400 <= last_status < 600:
        raise HTTPException(last_status, f"Jira image fetch error: {last_detail}")
    raise HTTPException(404, "No valid Jira account for image proxy")


def _build_external_board_detail_payload(provider: str, board_id: str) -> dict:
    """Build lanes/tickets dict for an external Trello or Jira board (blocking HTTP; used by cache refresh)."""
    lanes = []
    board_name = ""
    board_url = ""
    active_sprint = None
    local_config = {}
    with get_session() as s:
        local_board = s.query(KanbanBoard).filter(
            KanbanBoard.source == provider,
            KanbanBoard.external_board_id == board_id
        ).first()
        if local_board:
            local_config = {
                "local_id": local_board.id,
                "default_project_id": local_board.default_project_id,
                "default_workflow_id": local_board.default_workflow_id,
                "color": local_board.color,
                "can_create_ticket": True,
            }
    try:
        from distr.core.settings import load_settings_from_db
        import json as _json
        settings = load_settings_from_db()
        raw = settings.get("connected_accounts") or "[]"
        if isinstance(raw, str):
            try:
                accounts = _json.loads(raw)
            except Exception:
                accounts = []
        else:
            accounts = raw if isinstance(raw, list) else []
        if provider == "trello":
            for acct in accounts:
                if acct.get("provider", "").lower() == "trello" and acct.get("api_key") and acct.get("api_token"):
                    import requests
                    br = requests.get(f"https://api.trello.com/1/boards/{board_id}",
                                      params={"key": acct["api_key"], "token": acct["api_token"], "fields": "name,url"}, timeout=10)
                    if br.status_code == 200:
                        try:
                            bd = br.json()
                        except Exception:
                            bd = {}
                        if isinstance(bd, dict):
                            board_name = bd.get("name", "")
                            board_url = bd.get("url", "")
                    lr = requests.get(f"https://api.trello.com/1/boards/{board_id}/lists",
                                      params={"key": acct["api_key"], "token": acct["api_token"], "cards": "open", "card_fields": "name,desc,url,labels,checklists,due"}, timeout=10)
                    if lr.status_code == 200:
                        try:
                            lists_raw = lr.json()
                        except Exception:
                            lists_raw = []
                        if not isinstance(lists_raw, list):
                            lists_raw = []
                        for lst in lists_raw:
                            if not isinstance(lst, dict):
                                continue
                            cards = []
                            for c in lst.get("cards", []):
                                if not isinstance(c, dict):
                                    continue
                                desc_text = c.get("desc", "") or ""
                                est_match = None
                                spent_match = None
                                try:
                                    import re as _re
                                    est_match = _re.search(r"(?:^|\n)Estimate:\s*(.+)", desc_text)
                                    spent_match = _re.search(r"(?:^|\n)Duration:\s*(.+)", desc_text)
                                except Exception:
                                    est_match = None
                                    spent_match = None
                                card_data = {
                                    "id": c["id"], "title": c["name"],
                                    "description": desc_text,
                                    "url": c.get("url", ""),
                                }
                                if est_match:
                                    card_data["time_estimate"] = (est_match.group(1) or "").strip()
                                if spent_match:
                                    card_data["time_spent"] = (spent_match.group(1) or "").strip()
                                # Fetch card details (labels, checklists, members)
                                try:
                                    cd = requests.get(f"https://api.trello.com/1/cards/{c['id']}",
                                                      params={"key": acct["api_key"], "token": acct["api_token"],
                                                               "fields": "name,desc,url,labels,checklists,due,members,shortUrl"},
                                                      timeout=5)
                                    if cd.status_code == 200:
                                        try:
                                            cd_data = cd.json()
                                        except Exception:
                                            cd_data = {}
                                        if not isinstance(cd_data, dict):
                                            cd_data = {}
                                        card_data["labels"] = [lb.get("name", lb.get("color", "")) for lb in cd_data.get("labels", [])]
                                        card_data["todos"] = [{"text": cl_item.get("name", ""), "done": cl_item.get("state", "") == "complete"}
                                                                 for cl in cd_data.get("checklists", [])
                                                                 for cl_item in cl.get("checkItems", [])]
                                        card_data["due"] = cd_data.get("due")
                                        card_data["members"] = [m.get("fullName", m.get("username", "")) for m in cd_data.get("members", [])]
                                        # Keep every uploaded file visible. Image previews are a separate view concern.
                                        try:
                                            att = requests.get(f"https://api.trello.com/1/cards/{c['id']}/attachments",
                                                               params={"key": acct["api_key"], "token": acct["api_token"],
                                                                        "fields": "name,url,previews,mimeType,isUpload"},
                                                               timeout=5)
                                            if att.status_code == 200:
                                                try:
                                                    att_list = att.json()
                                                except Exception:
                                                    att_list = []
                                                if not isinstance(att_list, list):
                                                    att_list = []
                                                media = []
                                                attachment_rows = []
                                                for a in att_list:
                                                    if not isinstance(a, dict):
                                                        continue
                                                    attachment_rows.append({
                                                        "id": a.get("id", ""),
                                                        "name": a.get("name", "") or "Attachment",
                                                        "url": a.get("url", ""),
                                                        "mime_type": a.get("mimeType", "") or "application/octet-stream",
                                                        "is_upload": bool(a.get("isUpload", False)),
                                                    })
                                                    if a.get("mimeType", "").startswith("image/"):
                                                        # Use preview if available (smaller), otherwise full URL
                                                        previews = a.get("previews", [])
                                                        img_url = None
                                                        if previews and len(previews) > 0:
                                                            # Find the largest preview
                                                            for prev in reversed(previews):
                                                                if prev.get("width", 0) <= 1200:
                                                                    img_url = prev.get("url")
                                                                    break
                                                            if not img_url:
                                                                img_url = previews[-1].get("url")
                                                        if not img_url:
                                                            img_url = a.get("url", "")
                                                        media.append({"url": img_url, "name": a.get("name", ""), "type": a.get("mimeType", "")})
                                                if media:
                                                    card_data["media"] = media
                                                if attachment_rows:
                                                    card_data["attachments"] = attachment_rows
                                        except Exception:
                                            pass
                                        try:
                                            actions = requests.get(
                                                f"https://api.trello.com/1/cards/{c['id']}/actions",
                                                params={"key": acct["api_key"], "token": acct["api_token"], "filter": "commentCard", "limit": 100},
                                                timeout=5,
                                            )
                                            action_rows = actions.json() if actions.status_code == 200 else []
                                            if isinstance(action_rows, list):
                                                card_data["comments"] = [{
                                                    "author": ((row.get("memberCreator") or {}).get("fullName") or "Unknown"),
                                                    "created_at": row.get("date") or "",
                                                    "body": ((row.get("data") or {}).get("text") or ""),
                                                } for row in action_rows if isinstance(row, dict)]
                                        except Exception:
                                            pass
                                except Exception:
                                    pass
                                cards.append(card_data)
                            lanes.append({"id": lst["id"], "name": lst["name"], "tickets": cards})
                    break
        elif provider == "jira":
            for acct in accounts:
                if acct.get("provider", "").lower() == "jira" and acct.get("email") and acct.get("api_token"):
                    import requests
                    from requests.auth import HTTPBasicAuth
                    domain = acct.get("domain") or ""
                    if not domain:
                        server_url = (acct.get("server_url") or "").strip().rstrip("/")
                        if server_url:
                            domain = server_url.replace("https://", "").replace("http://", "").split("/")[0]
                    if not domain:
                        continue
                    auth = HTTPBasicAuth(acct["email"], acct["api_token"])
                    base_url = f"https://{domain}" if not domain.startswith("http") else domain
                    issue_url = f"{base_url}/rest/agile/1.0/board/{board_id}/issue"
                    active_sprint = None
                    cr = requests.get(f"{base_url}/rest/agile/1.0/board/{board_id}/configuration",
                                      auth=auth, headers={"Accept": "application/json"}, timeout=10)
                    if cr.status_code == 200:
                        try:
                            cfg = cr.json()
                        except Exception:
                            cfg = {}
                        if not isinstance(cfg, dict):
                            cfg = {}
                        board_name = cfg.get("name", "")
                        loc = cfg.get("location")
                        project_key = (loc.get("projectKey") or loc.get("key") or "") if isinstance(loc, dict) else ""
                        board_url = f"https://{domain}/jira/software/projects/{project_key}/boards/{board_id}"
                        for col in _jira_board_column_config_columns(cfg):
                            if not isinstance(col, dict):
                                continue
                            cn = (col.get("name") or "").strip()
                            if not cn:
                                continue
                            lanes.append({"id": cn, "name": cn, "tickets": []})
                        # Determine per-board create permission for Jira (CREATE_ISSUES on board project).
                        can_create = True
                        if project_key:
                            perm_params = {"projectKey": project_key, "permissions": "CREATE_ISSUES"}
                            pr = requests.get(
                                f"{base_url}/rest/api/3/mypermissions",
                                auth=auth,
                                headers={"Accept": "application/json"},
                                params=perm_params,
                                timeout=10,
                            )
                            if pr.status_code != 200:
                                pr = requests.get(
                                    f"{base_url}/rest/api/2/mypermissions",
                                    auth=auth,
                                    headers={"Accept": "application/json"},
                                    params=perm_params,
                                    timeout=10,
                                )
                            if pr.status_code == 200:
                                try:
                                    prj = pr.json()
                                except Exception:
                                    prj = {}
                                perms = prj.get("permissions", {}) if isinstance(prj, dict) else {}
                                create_issue = perms.get("CREATE_ISSUES", {}) if isinstance(perms, dict) else {}
                                can_create = bool(create_issue.get("havePermission", True))
                        local_config["can_create_ticket"] = can_create
                        if (cfg.get("type") or "").lower() == "scrum":
                            sr = requests.get(
                                f"{base_url}/rest/agile/1.0/board/{board_id}/sprint",
                                auth=auth,
                                headers={"Accept": "application/json"},
                                params={"state": "active", "maxResults": 1},
                                timeout=10,
                            )
                            if sr.status_code == 200:
                                try:
                                    sprint_body = sr.json()
                                except Exception:
                                    sprint_body = {}
                                sprints = sprint_body.get("values", []) if isinstance(sprint_body, dict) else []
                                if sprints and isinstance(sprints[0], dict) and sprints[0].get("id") is not None:
                                    active_sprint = sprints[0]
                                    issue_url = f"{base_url}/rest/agile/1.0/sprint/{active_sprint['id']}/issue"
                    ir = requests.get(
                        issue_url,
                        auth=auth,
                        headers={"Accept": "application/json"},
                        params={
                            "maxResults": 100,
                            "fields": "summary,status,description,assignee,reporter,timetracking,labels,subtasks,priority,attachment,comment",
                        },
                        timeout=10,
                    )
                    if ir.status_code == 200:
                        try:
                            ir_body = ir.json()
                        except Exception:
                            ir_body = {}
                        issues = ir_body.get("issues", []) if isinstance(ir_body, dict) else []
                        if not isinstance(issues, list):
                            issues = []
                        for issue in issues:
                            if not isinstance(issue, dict):
                                continue
                            fields = issue.get("fields", {})
                            if not isinstance(fields, dict):
                                fields = {}
                            status_name = fields.get("status", {}).get("name", "")
                            raw_desc = fields.get("description", "") or ""
                            attachments = fields.get("attachment") or []
                            if not isinstance(attachments, list):
                                attachments = []
                            description_text = _ticket_prompt_plain_text(_parse_jira_description(raw_desc, attachments))
                            card = {
                                "id": issue.get("key", ""), "title": fields.get("summary", ""),
                                "description": description_text,
                                "url": f"https://{domain}/browse/{issue.get('key', '')}",
                            }
                            card["attachments"] = [{
                                "id": a.get("id", ""),
                                "name": a.get("filename", "") or "Attachment",
                                "url": a.get("content", ""),
                                "preview_url": _jira_proxy_src_attr(a.get("thumbnail") or a.get("content") or "") if (a.get("thumbnail") or a.get("content")) else "",
                                "mime_type": a.get("mimeType", "") or "application/octet-stream",
                                "size": int(a.get("size") or 0),
                            } for a in attachments if isinstance(a, dict)]
                            raw_comments = (fields.get("comment") or {}).get("comments") or []
                            card["comments"] = [{
                                "author": ((comment.get("author") or {}).get("displayName") or "Unknown"),
                                "created_at": comment.get("created") or "",
                                "body": _ticket_prompt_plain_text(_parse_jira_description(comment.get("body") or "")),
                            } for comment in raw_comments if isinstance(comment, dict)]
                            # Enrich with Jira-specific fields
                            assignee = fields.get("assignee")
                            if assignee:
                                card["members"] = [assignee.get("displayName", assignee.get("name", ""))]
                            reporter = fields.get("reporter")
                            if reporter:
                                card["reporter"] = reporter.get("displayName", reporter.get("name", ""))
                            # Time tracking
                            timetracking = fields.get("timetracking")
                            if timetracking:
                                card["time_estimate"] = timetracking.get("originalEstimate", "")
                                card["time_spent"] = timetracking.get("timeSpent", "")
                            # Priority
                            priority = fields.get("priority")
                            if priority:
                                card["priority"] = priority.get("name", "medium").lower()
                            # Labels
                            labels = fields.get("labels", [])
                            if labels:
                                card["labels"] = labels
                            # Subtasks
                            subtasks = fields.get("subtasks", [])
                            if subtasks:
                                card["todos"] = [{"text": st.get("fields", {}).get("summary", ""), "done": st.get("fields", {}).get("status", {}).get("name", "").lower() in ("done", "closed")} for st in subtasks]
                            # Images for card strip / modal gallery (same as issue attachment list)
                            media = []
                            for a in attachments:
                                ct = a.get("mimeType", "") or ""
                                if ct.startswith("image/") and a.get("content"):
                                    media.append({
                                        "url": a.get("content", ""),
                                        "name": a.get("filename", ""),
                                        "type": ct,
                                        "thumbnail": a.get("thumbnail", "") or "",
                                    })
                            if media:
                                card["media"] = media
                            for lane in lanes:
                                if lane["name"].lower() == status_name.lower():
                                    lane["tickets"].append(card)
                                    break
                    break
    except Exception as e:
        logger.warning("External board detail fetch error: %s", e)
    _overlay_external_board_local_ticket_cache(provider, lanes)
    response_data = {"name": board_name, "url": board_url, "lanes": lanes, "can_create_ticket": True}
    if active_sprint:
        response_data["active_sprint_id"] = active_sprint.get("id")
        response_data["active_sprint_name"] = active_sprint.get("name") or ""
    response_data.update(local_config)
    return response_data


def _external_board_activity_iso(value: datetime | None) -> str | None:
    if not value:
        return None
    return value.isoformat() + "Z"


def _sort_external_board_list(boards: list[dict]) -> list[dict]:
    """Configured external boards first (most recently touched), then untouched boards by name."""
    configured = [b for b in boards if b.get("local_id")]
    unconfigured = [b for b in boards if not b.get("local_id")]
    configured.sort(
        key=lambda b: (
            b.get("modified_date") or "",
            (b.get("name") or "").lower(),
        ),
        reverse=True,
    )
    unconfigured.sort(key=lambda b: (b.get("name") or "").lower())
    return configured + unconfigured
