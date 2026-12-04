"""External board registration, ticket copy, move, proxy, and detail routes."""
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
    yaml_scalar as _yaml_scalar,
)
from distr.gui.web.routes.kanban.schemas import (
    BulkCopyLaneToBoard,
    CopyExternalTicket,
    CopyToBoard,
    ExternalBoardMoveTicket,
    ExternalBoardRegister,
    ExternalTicketCreate,
    ExternalTicketUpdate,
)
from distr.gui.web.routes.kanban.external_sync import (
    _apply_ticket_source_fields,
    _download_jira_issue_attachments_for_project,
    _download_trello_card_attachments_for_project,
    _html_to_plain_ticket_description,
    _is_valid_time_tracking_value,
    _jira_board_column_config_columns,
    _jira_priority_name,
    _load_json_connected_accounts,
    _parse_jira_description,
    _project_context_payload,
    _sync_local_ticket_to_external,
    _trello_with_time_block,
)
from distr.gui.web.routes.kanban.external_board_cache import (
    _BOARD_DETAIL_CACHE,
    _BOARD_DETAIL_LOCK,
    _attach_external_media_links,
    _attach_external_todos,
    _build_external_board_detail_payload,
    _copy_external_ticket_into_lane,
    _external_board_activity_iso,
    _external_board_detail_cache_key,
    _external_board_local_config_index,
    _find_existing_external_copy,
    _invalidate_external_board_detail_cache,
    _invalidate_external_board_list_cache,
    _move_external_board_detail_cache_ticket,
    _overlay_external_board_local_ticket_cache,
    _proxy_external_image_sync,
    _resolve_local_destination_lane,
    _schedule_external_board_detail_refresh,
    _sort_external_board_list,
    external_board_catalog,
)


def register_external_board_routes(router: APIRouter) -> None:
    @router.post("/tickets/tickets/copy-to-board")
    async def copy_ticket_to_board(payload: CopyToBoard):
        if not _is_valid_time_tracking_value(payload.time_estimate):
            raise HTTPException(422, "Invalid time_estimate format. Use values like '30m', '2h', or '1d 3h'.")
        if not _is_valid_time_tracking_value(payload.time_spent):
            raise HTTPException(422, "Invalid time_spent format. Use values like '30m', '2h', or '1d 3h'.")
        with get_session() as s:
            board, dest_lane = _resolve_local_destination_lane(s, payload.board_id, payload.lane_id)
            if not board:
                raise HTTPException(404, "Database board not found")
            if not dest_lane:
                raise HTTPException(404, "Lane not found on board")
            max_pos = max([t.position for t in dest_lane.tickets], default=-1)
            ticket = KanbanTicket(
                lane_id=dest_lane.id, title=payload.title,
                description=payload.description or "", priority=payload.priority or "medium",
                complexity=resolve_ticket_complexity(payload.title, payload.description or "", requested=payload.complexity),
                time_estimate=(payload.time_estimate or ""),
                time_spent=(payload.time_spent or ""),
                position=max_pos + 1,
                external_source=payload.external_source,
                external_id=payload.external_id,
                external_url=payload.external_url,
                source_provider=normalize_source_provider(payload.external_source) or None,
                source_external_id=payload.external_id,
                source_url=payload.external_url,
                source_label=payload.external_source,
                linked_workflow_id=None,
                linked_project_id=board.default_project_id,
            )
            s.add(ticket)
            s.flush()
            # Inherit board project default only; workflows attach in-thread.
            if board.default_project_id:
                ticket.linked_project_id = board.default_project_id
            s.flush()
            return JSONResponse({"success": True, "id": ticket.id})

    @router.post("/tickets/tickets/copy-external-to-board")
    async def copy_external_ticket_to_board(payload: CopyExternalTicket):
        """Copy an external (Trello/Jira) ticket to a local board and optionally send to project/CLI."""
        if not _is_valid_time_tracking_value(payload.time_estimate):
            raise HTTPException(422, "Invalid time_estimate format. Use values like '30m', '2h', or '1d 3h'.")
        if not _is_valid_time_tracking_value(payload.time_spent):
            raise HTTPException(422, "Invalid time_spent format. Use values like '30m', '2h', or '1d 3h'.")
        from distr.core.db.projects import Project

        with get_session() as s:
            board = s.query(KanbanBoard).filter_by(id=payload.board_id, source="database").first()
            if not board:
                project_id = payload.linked_project_id
                if project_id:
                    board = (
                        s.query(KanbanBoard)
                        .filter(
                            KanbanBoard.source == "database",
                            KanbanBoard.default_project_id == project_id,
                        )
                        .order_by(KanbanBoard.position.asc(), KanbanBoard.id.asc())
                        .first()
                    )
                    if not board:
                        project = orm_get_by_id(s, Project, project_id)
                        if not project:
                            raise HTTPException(404, "Linked project not found")
                        board = KanbanBoard(
                            name=project.name or f"Project {project_id}",
                            description=f"Workflow intake board for project: {project.name or project_id}",
                            source="database",
                            default_project_id=project_id,
                        )
                        s.add(board)
                        s.flush()
                        project.kanban_board_id = board.id
                        ensure_delivery_lanes(s, board.id)
                        s.flush()
                if not board:
                    raise HTTPException(404, "Database board not found")
            board, dest_lane = _resolve_local_destination_lane(s, board.id, payload.lane_id)
            if not dest_lane:
                raise HTTPException(404, "Lane not found on board")
            copy_result = _copy_external_ticket_into_lane(
                s,
                board,
                dest_lane,
                title=payload.title,
                description=payload.description or "",
                priority=payload.priority or "medium",
                complexity=payload.complexity,
                time_estimate=payload.time_estimate or "",
                time_spent=payload.time_spent or "",
                external_source=payload.external_source,
                external_id=payload.external_id,
                external_url=payload.external_url,
                linked_project_id=payload.linked_project_id,
                linked_workflow_id=payload.linked_workflow_id,
                source_chat_id=payload.source_chat_id,
                media=payload.media or [],
                todos=payload.todos or [],
            )
            ticket = s.query(KanbanTicket).filter_by(id=copy_result["id"]).first()
            result = {
                "success": True,
                "id": copy_result["id"],
                "reused": copy_result.get("reused", False),
            }

            # Auto-send to project if requested
            if payload.auto_send_to_project:
                project_id = ticket.linked_project_id or board.default_project_id
                if project_id:
                    from distr.core.db.projects import Project
                    project = orm_get_by_id(s, Project, project_id)
                    if project and project.folder_location:
                        proj_root = os.path.abspath(os.path.expanduser(project.folder_location.strip()))
                        tickets_folder = None
                        if not os.path.isdir(proj_root):
                            result["sent_to_project"] = False
                            result["project_error"] = (
                                f"Project folder is missing or not a directory: {proj_root!r}"
                            )
                            logger.warning(
                                "copy-external: auto send skipped — bad project folder kanban_ticket_id=%s path=%r",
                                ticket.id,
                                proj_root,
                            )
                        else:
                            tickets_folder = os.path.join(proj_root, ".tickets")
                            try:
                                os.makedirs(tickets_folder, exist_ok=True)
                            except OSError as e:
                                result["sent_to_project"] = False
                                result["project_error"] = f"Cannot create .tickets folder: {e}"
                                tickets_folder = None
                                logger.warning(
                                    "copy-external: cannot mkdir .tickets kanban_ticket_id=%s under %r: %s",
                                    ticket.id,
                                    proj_root,
                                    e,
                                )
                        if tickets_folder:
                            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                            ticket_path = os.path.join(tickets_folder, f"ticket_{timestamp}.md")
                            desc_raw = ticket.description or ""
                            try:
                                desc_plain = (
                                    _html_to_plain_ticket_description(desc_raw)
                                    if "<" in desc_raw
                                    else (desc_raw.strip() or "(no description)")
                                )
                            except Exception as e:
                                logger.warning("copy-external: plain description failed: %s", e)
                                desc_plain = desc_raw.strip() or "(no description)"
                            import_md = ""
                            ext_src = (payload.external_source or "").lower().strip()
                            ext_id = (payload.external_id or "").strip()
                            if ext_src in ("jira", "trello") and ext_id:
                                try:
                                    if ext_src == "jira":
                                        import_md, iw = _download_jira_issue_attachments_for_project(
                                            proj_root, timestamp, ext_id
                                        )
                                    else:
                                        import_md, iw = _download_trello_card_attachments_for_project(
                                            proj_root, timestamp, ext_id
                                        )
                                    if iw:
                                        result["attachment_import_warning"] = iw
                                except Exception as e:
                                    logger.exception(
                                        "copy-external: attachment import failed (continuing without files)"
                                    )
                                    result["attachment_import_warning"] = str(e) or type(e).__name__
                                    import_md = "\n## Attachments\n_(import failed before ticket write)_\n"
                            content = (
                                f"---\nid: ticket_{timestamp}\ntitle: {_yaml_scalar(ticket.title or '')}\n"
                                f"project: {_yaml_scalar(project.name or '')}\n"
                                f"created: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
                                f"priority: {_yaml_scalar(ticket.priority or 'medium')}\n"
                                f"status: open\nsource: {payload.external_source or 'external'}_{payload.external_id or ''}\n"
                                f"---\n\n## Description\n{desc_plain}\n{import_md}\n---\n*Sent from Ticket Board via DecisionsAI*\n"
                            )
                            try:
                                with open(ticket_path, "w", encoding="utf-8") as f:
                                    f.write(content)
                                result["sent_to_project"] = True
                                result["project_name"] = project.name
                                logger.info(
                                    "copy-external: auto send ok kanban_ticket_id=%s project_id=%s path=%s bytes=%s",
                                    ticket.id,
                                    project.id,
                                    ticket_path,
                                    len(content.encode("utf-8")),
                                )
                            except Exception as e:
                                logger.exception("copy-external: failed to write %s", ticket_path)
                                result["sent_to_project"] = False
                                result["project_error"] = str(e)
            if payload.auto_send_to_workflow:
                workflow_id = ticket.linked_workflow_id
                if workflow_id:
                    try:
                        from distr.core.workflow.work_dispatch import dispatch_work_item

                        context = f"Ticket: {ticket.title}"
                        if ticket.description:
                            context += f"\n\nDescription: {ticket.description}"
                        run_metadata = {
                            "source_type": "ticket_copy_send_to_workflow",
                            "board_id": board.id,
                            "board_name": board.name,
                            "ticket_id": ticket.id,
                            "ticket_title": ticket.title or "",
                            "project_id": str(ticket.linked_project_id) if ticket.linked_project_id else None,
                            "project_name": None,
                            "phase": "planning",
                        }
                        run_result = dispatch_work_item(
                            workflow_id=int(workflow_id),
                            context=context,
                            board_id=board.id,
                            ticket_id=ticket.id,
                            title=ticket.title or f"Ticket #{ticket.id}",
                            project_id=int(ticket.linked_project_id) if ticket.linked_project_id else None,
                            source_type="ticket_copy_send_to_workflow",
                            source_ref=f"ticket:{int(ticket.id)}",
                            run_metadata=run_metadata,
                            _session_provider=get_session,
                        )
                        if "error" in run_result:
                            result["workflow_started"] = False
                            result["workflow_error"] = run_result["error"]
                        else:
                            result["workflow_started"] = True
                            result["workflow_id"] = workflow_id
                            result["workflow_run_id"] = run_result.get("run_id")
                    except Exception as e:
                        logger.exception("copy-external: auto send to workflow failed")
                        result["workflow_started"] = False
                        result["workflow_error"] = str(e)
                else:
                    result["workflow_started"] = False
                    result["workflow_error"] = "No workflow linked to ticket or board"

            return JSONResponse(result)

    @router.post("/tickets/tickets/bulk-copy-to-board")
    async def bulk_copy_lane_to_board(payload: BulkCopyLaneToBoard):
        """Copy multiple external tickets into one lane on a local board."""
        if not payload.tickets:
            return JSONResponse({"copied": 0, "reused": 0, "skipped": 0, "errors": []})
        with get_session() as s:
            board, dest_lane = _resolve_local_destination_lane(s, payload.board_id, payload.lane_id)
            if not board:
                raise HTTPException(404, "Database board not found")
            if not dest_lane:
                raise HTTPException(404, "Lane not found on board")
            max_pos = max([t.position for t in dest_lane.tickets], default=-1)
            copied = 0
            reused = 0
            skipped = 0
            errors: list[str] = []
            for idx, item in enumerate(payload.tickets):
                if not _is_valid_time_tracking_value(item.time_estimate):
                    errors.append(f"Ticket {idx + 1}: invalid time_estimate")
                    continue
                if not _is_valid_time_tracking_value(item.time_spent):
                    errors.append(f"Ticket {idx + 1}: invalid time_spent")
                    continue
                try:
                    copy_result = _copy_external_ticket_into_lane(
                        s,
                        board,
                        dest_lane,
                        title=item.title,
                        description=item.description or "",
                        priority=item.priority or "medium",
                        complexity=item.complexity,
                        time_estimate=item.time_estimate or "",
                        time_spent=item.time_spent or "",
                        external_source=item.external_source,
                        external_id=item.external_id,
                        external_url=item.external_url,
                        linked_project_id=payload.linked_project_id,
                        linked_workflow_id=payload.linked_workflow_id,
                        media=item.media or [],
                        todos=item.todos or [],
                        position=max_pos + 1 + idx,
                        skip_workflow_linked=True,
                    )
                except HTTPException as exc:
                    errors.append(f"Ticket {idx + 1}: {exc.detail}")
                    continue
                except Exception as exc:
                    errors.append(f"Ticket {idx + 1}: {exc}")
                    continue
                if copy_result.get("skipped"):
                    skipped += 1
                elif copy_result.get("reused"):
                    reused += 1
                else:
                    copied += 1
            return JSONResponse(
                {
                    "copied": copied,
                    "reused": reused,
                    "skipped": skipped,
                    "errors": errors,
                    "board_id": board.id,
                    "lane_id": dest_lane.id,
                }
            )

    @router.post("/tickets/external-boards/{provider}/{ext_board_id}/register")
    async def register_external_board(provider: str, ext_board_id: str, payload: ExternalBoardRegister):
        """Create or update a local KanbanBoard record for an external (Trello/Jira) board configuration."""
        if provider not in ("trello", "jira"):
            raise HTTPException(400, "Provider must be 'trello' or 'jira'")
        with get_session() as s:
            board = s.query(KanbanBoard).filter_by(source=provider, external_board_id=ext_board_id).first()
            if not board:
                # Get name from payload or use a default
                name = payload.name or f"{provider.title()} Board"
                board = KanbanBoard(
                    name=name,
                    source=provider,
                    external_board_id=ext_board_id,
                )
                s.add(board)
                s.flush()
                # Create default lanes
                ensure_delivery_lanes(s, board.id)
            else:
                if payload.name is not None:
                    board.name = payload.name
            if payload.default_project_id is not None:
                board.default_project_id = payload.default_project_id if payload.default_project_id else None
            if payload.default_workflow_id is not None:
                board.default_workflow_id = payload.default_workflow_id if payload.default_workflow_id else None
            if payload.color is not None:
                board.color = payload.color if payload.color else None
            s.flush()
            return JSONResponse({
                "success": True,
                "id": board.id,
                "name": board.name,
                "source": board.source,
                "external_board_id": board.external_board_id,
                "default_project_id": board.default_project_id,
                "default_workflow_id": board.default_workflow_id,
                "color": board.color,
            })

    # ── Create tickets on external boards (Trello / Jira) ──

    @router.post("/tickets/external-boards/{provider}/{ext_board_id}/create-ticket")
    async def create_external_ticket(provider: str, ext_board_id: str, payload: ExternalTicketCreate):
        """Create a ticket (card/issue) on an external Trello or Jira board."""
        if provider not in ("trello", "jira"):
            raise HTTPException(400, "Provider must be 'trello' or 'jira'")
        try:
            from distr.core.settings import load_settings_from_db
            settings = load_settings_from_db()
            raw = settings.get("connected_accounts") or "[]"
            import json
            accounts = json.loads(raw) if isinstance(raw, str) else (raw if isinstance(raw, list) else [])
        except Exception:
            accounts = []

        if provider == "trello":
            for acct in accounts:
                if acct.get("provider", "").lower() == "trello" and acct.get("api_key") and acct.get("api_token"):
                    import requests as req_lib
                    if not payload.lane_id:
                        raise HTTPException(400, "Please select a list/column for the Trello card")
                    card_data = {
                        "key": acct["api_key"],
                        "token": acct["api_token"],
                        "idList": payload.lane_id,
                        "name": payload.title,
                        "desc": payload.description or "",
                    }
                    r = req_lib.post("https://api.trello.com/1/cards", params=card_data, timeout=15)
                    if r.status_code not in (200, 201):
                        raise HTTPException(r.status_code, f"Trello API error: {r.text}")
                    card = r.json()
                    _invalidate_external_board_detail_cache(provider, ext_board_id)
                    return JSONResponse({
                        "success": True,
                        "ticket": {
                            "id": card.get("id", ""),
                            "title": card.get("name", payload.title),
                            "url": card.get("url", ""),
                        }
                    })
            raise HTTPException(404, "No valid Trello account found")

        elif provider == "jira":
            for acct in accounts:
                if acct.get("provider", "").lower() == "jira" and acct.get("email") and acct.get("api_token"):
                    import requests as req_lib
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
                    project_key = ""
                    try:
                        cr = req_lib.get(f"{base_url}/rest/agile/1.0/board/{ext_board_id}/configuration",
                                         auth=auth, headers={"Accept": "application/json"}, timeout=10)
                        if cr.status_code == 200:
                            project_key = cr.json().get("location", {}).get("projectKey", "") or cr.json().get("name", "")
                    except Exception:
                        pass
                    if not project_key:
                        raise HTTPException(400, "Could not determine Jira project key for this board")
                    issue_data = {
                        "fields": {
                            "project": {"key": project_key},
                            "summary": payload.title,
                            "description": {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [{"type": "text", "text": payload.description or ""}]}]},
                            "issuetype": {"name": "Task"},
                        }
                    }
                    pri_map = {"low": "Low", "medium": "Medium", "high": "High", "critical": "Highest"}
                    jira_pri = pri_map.get(payload.priority, "Medium")
                    issue_data["fields"]["priority"] = {"name": jira_pri}
                    r = req_lib.post(f"{base_url}/rest/api/2/issue",
                                     json=issue_data, auth=auth,
                                     headers={"Accept": "application/json", "Content-Type": "application/json"},
                                     timeout=15)
                    if r.status_code not in (200, 201):
                        raise HTTPException(r.status_code, f"Jira API error: {r.text}")
                    issue = r.json()
                    issue_key = issue.get("key", "")
                    if payload.lane_id:
                        try:
                            transitions = req_lib.get(f"{base_url}/rest/api/2/issue/{issue_key}/transitions",
                                                         auth=auth, headers={"Accept": "application/json"}, timeout=10)
                            if transitions.status_code == 200:
                                for t in transitions.json().get("transitions", []):
                                    if t.get("to", {}).get("name", "").lower() == payload.lane_id.lower():
                                        req_lib.post(f"{base_url}/rest/api/2/issue/{issue_key}/transitions",
                                                     json={"transition": {"id": t["id"]}}, auth=auth,
                                                     headers={"Accept": "application/json", "Content-Type": "application/json"},
                                                     timeout=10)
                                        break
                        except Exception:
                            pass
                    _invalidate_external_board_detail_cache(provider, ext_board_id)
                    return JSONResponse({
                        "success": True,
                        "ticket": {
                            "id": issue_key,
                            "title": payload.title,
                            "url": f"{base_url}/browse/{issue_key}",
                        }
                    })
            raise HTTPException(404, "No valid Jira account found")

        raise HTTPException(400, "Unsupported provider")

    @router.put("/tickets/external-boards/{provider}/{board_id}/update-ticket")
    async def update_external_ticket(provider: str, board_id: str, payload: ExternalTicketUpdate):
        """Update title/description/priority on an existing Trello card or Jira issue."""
        if provider not in ("trello", "jira"):
            raise HTTPException(400, "Provider must be 'trello' or 'jira'")
        ticket_id = (payload.ticket_id or "").strip()
        title = (payload.title or "").strip()
        if not ticket_id:
            raise HTTPException(400, "ticket_id is required")
        if not title:
            raise HTTPException(400, "title is required")
        try:
            _sync_local_ticket_to_external(
                provider,
                ticket_id,
                title,
                payload.description or "",
                None,
                None,
                priority=payload.priority,
            )
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(502, f"{provider.title()} update failed: {exc}") from exc
        _invalidate_external_board_detail_cache(provider, board_id)
        return JSONResponse({
            "success": True,
            "ticket": {
                "id": ticket_id,
                "title": title,
                "description": payload.description or "",
                "priority": payload.priority,
            },
        })

    @router.put("/tickets/external-boards/{provider}/{board_id}/move-ticket")
    async def move_external_board_ticket(provider: str, board_id: str, payload: ExternalBoardMoveTicket):
        """Move/reorder a ticket on Trello (list + pos) or Jira (workflow transition into target column)."""
        if provider not in ("trello", "jira"):
            raise HTTPException(400, "Provider must be 'trello' or 'jira'")
        ticket_id = (payload.ticket_id or "").strip()
        target_lane = (payload.target_lane_id or "").strip()
        if not ticket_id or not target_lane:
            raise HTTPException(400, "ticket_id and target_lane_id are required")
        accounts = _load_json_connected_accounts()

        if provider == "trello":
            import requests as req_lib

            for acct in accounts:
                if acct.get("provider", "").lower() != "trello" or not acct.get("api_key") or not acct.get("api_token"):
                    continue
                key, token = acct["api_key"], acct["api_token"]
                gc = req_lib.get(
                    f"https://api.trello.com/1/cards/{ticket_id}",
                    params={"key": key, "token": token, "fields": "idList,pos"},
                    timeout=10,
                )
                if gc.status_code != 200:
                    continue
                try:
                    card_json = gc.json()
                except Exception:
                    continue
                if not isinstance(card_json, dict):
                    continue
                source_list = card_json.get("idList") or ""
                lr = req_lib.get(
                    f"https://api.trello.com/1/lists/{target_lane}/cards",
                    params={"key": key, "token": token, "fields": "id,pos"},
                    timeout=15,
                )
                if lr.status_code != 200:
                    raise HTTPException(lr.status_code, f"Trello list cards failed: {lr.text[:500]}")
                try:
                    list_cards = lr.json()
                except Exception:
                    raise HTTPException(502, "Trello returned invalid JSON for list cards")
                if not isinstance(list_cards, list):
                    list_cards = []
                rows = []
                for c in list_cards:
                    if not isinstance(c, dict):
                        continue
                    cid = c.get("id")
                    if not cid:
                        continue
                    if cid == ticket_id and source_list == target_lane:
                        continue
                    try:
                        rows.append({"id": cid, "pos": float(c.get("pos", 0))})
                    except (TypeError, ValueError):
                        rows.append({"id": cid, "pos": 0.0})
                rows.sort(key=lambda x: x["pos"])
                n = len(rows)
                pos_idx = max(0, min(int(payload.position), n))
                if n == 0:
                    new_pos = 16384.0
                elif pos_idx == 0:
                    new_pos = max(0.5, rows[0]["pos"] / 2.0)
                elif pos_idx >= n:
                    new_pos = rows[-1]["pos"] + 16384.0
                else:
                    lo, hi = rows[pos_idx - 1]["pos"], rows[pos_idx]["pos"]
                    new_pos = (lo + hi) / 2.0 if hi > lo else lo + 1.0
                put_params = {"key": key, "token": token, "idList": target_lane, "pos": new_pos}
                pr = req_lib.put(
                    f"https://api.trello.com/1/cards/{ticket_id}",
                    params=put_params,
                    timeout=15,
                )
                if pr.status_code != 200:
                    raise HTTPException(pr.status_code, f"Trello move failed: {pr.text[:500]}")
                cache_updated = _move_external_board_detail_cache_ticket(provider, board_id, ticket_id, target_lane, payload.position)
                if not cache_updated:
                    _schedule_external_board_detail_refresh(provider, board_id, _external_board_detail_cache_key(provider, board_id))
                return JSONResponse({"success": True, "cache_updated": cache_updated})
            raise HTTPException(
                404,
                "No Trello account could access this card. Check that the correct Trello account is connected.",
            )

        # Jira
        import requests as req_lib
        from requests.auth import HTTPBasicAuth

        move_fail_http: Optional[Tuple[int, str]] = None

        for acct in accounts:
            if acct.get("provider", "").lower() != "jira" or not acct.get("email") or not acct.get("api_token"):
                continue
            try:
                domain = acct.get("domain") or ""
                if not domain:
                    server_url = (acct.get("server_url") or "").strip().rstrip("/")
                    if server_url:
                        domain = server_url.replace("https://", "").replace("http://", "").split("/")[0]
                if not domain:
                    continue
                auth = HTTPBasicAuth(acct["email"], acct["api_token"])
                base_url = f"https://{domain}" if not domain.startswith("http") else domain
                cr = req_lib.get(
                    f"{base_url}/rest/agile/1.0/board/{board_id}/configuration",
                    auth=auth,
                    headers={"Accept": "application/json"},
                    timeout=10,
                )
                if cr.status_code != 200:
                    continue
                try:
                    cfg = cr.json()
                except Exception:
                    logger.warning(
                        "Jira board configuration JSON parse failed (HTTP %s, body prefix=%r)",
                        cr.status_code,
                        (cr.text or "")[:200],
                        exc_info=True,
                    )
                    continue
                if not isinstance(cfg, dict):
                    continue
                target_status_ids = set()
                target_status_names_lower = set()
                column_found = False
                target_lower = target_lane.lower()
                for col in _jira_board_column_config_columns(cfg):
                    if not isinstance(col, dict):
                        continue
                    if (col.get("name") or "").strip().lower() != target_lower:
                        continue
                    column_found = True
                    statuses = col.get("statuses")
                    if not isinstance(statuses, list):
                        statuses = []
                    for st in statuses:
                        if not isinstance(st, dict):
                            continue
                        sid = st.get("id")
                        if sid is not None:
                            target_status_ids.add(str(sid))
                        sname = (st.get("name") or "").strip().lower()
                        if sname:
                            target_status_names_lower.add(sname)
                    break
                if not column_found:
                    move_fail_http = (400, f"Unknown board column: {target_lane}")
                    continue

                chosen_transition_id = None
                for api_ver in ("3", "2"):
                    tr = req_lib.get(
                        f"{base_url}/rest/api/{api_ver}/issue/{ticket_id}/transitions",
                        auth=auth,
                        headers={"Accept": "application/json"},
                        timeout=10,
                    )
                    if tr.status_code != 200:
                        continue
                    try:
                        tr_body = tr.json()
                    except Exception:
                        continue
                    if not isinstance(tr_body, dict):
                        continue
                    transitions = tr_body.get("transitions")
                    if not isinstance(transitions, list):
                        continue
                    for t in transitions:
                        if not isinstance(t, dict):
                            continue
                        to_raw = t.get("to")
                        to = to_raw if isinstance(to_raw, dict) else {}
                        tid = str(to.get("id", ""))
                        tnm = (to.get("name") or "").strip().lower()
                        if tid in target_status_ids or tnm in target_status_names_lower or tnm == target_lower:
                            chosen_transition_id = t.get("id")
                            break
                    if chosen_transition_id:
                        break
                if not chosen_transition_id:
                    move_fail_http = (
                        400,
                        "No workflow transition available into that column for this issue (check permissions or workflow).",
                    )
                    continue
                try:
                    pr = req_lib.post(
                        f"{base_url}/rest/api/2/issue/{ticket_id}/transitions",
                        json={"transition": {"id": str(chosen_transition_id)}},
                        auth=auth,
                        headers={"Accept": "application/json", "Content-Type": "application/json"},
                        timeout=15,
                    )
                except req_lib.exceptions.RequestException as e:
                    logger.warning("Jira transition request failed: %s", e)
                    continue
                if pr.status_code not in (200, 204):
                    move_fail_http = (pr.status_code, f"Jira transition failed: {pr.text[:500]}")
                    continue
                cache_updated = _move_external_board_detail_cache_ticket(provider, board_id, ticket_id, target_lane, payload.position)
                if not cache_updated:
                    _schedule_external_board_detail_refresh(provider, board_id, _external_board_detail_cache_key(provider, board_id))
                return JSONResponse({"success": True, "cache_updated": cache_updated})
            except HTTPException:
                raise
            except Exception:
                logger.exception(
                    "Jira move unexpected error (board_id=%s ticket_id=%s account=%s)",
                    board_id,
                    ticket_id,
                    acct.get("email"),
                )
                continue

        if move_fail_http:
            raise HTTPException(move_fail_http[0], move_fail_http[1])
        raise HTTPException(404, "No valid Jira account found")

    @router.post("/tickets/external-boards/{provider}/{ext_ticket_id}/attach")
    async def attach_to_external_ticket(provider: str, ext_ticket_id: str, file: UploadFile = File(...)):
        """Upload a file attachment to a Trello card or Jira issue."""
        if provider not in ("trello", "jira"):
            raise HTTPException(400, "Provider must be 'trello' or 'jira'")
        try:
            from distr.core.settings import load_settings_from_db
            settings = load_settings_from_db()
            raw = settings.get("connected_accounts") or "[]"
            import json
            accounts = json.loads(raw) if isinstance(raw, str) else (raw if isinstance(raw, list) else [])
        except Exception:
            accounts = []

        file_content = await file.read()
        file_name = file.filename or "attachment"

        if provider == "trello":
            for acct in accounts:
                if acct.get("provider", "").lower() == "trello" and acct.get("api_key") and acct.get("api_token"):
                    import requests as req_lib
                    r = req_lib.post(
                        f"https://api.trello.com/1/cards/{ext_ticket_id}/attachments",
                        params={"key": acct["api_key"], "token": acct["api_token"]},
                        files={"file": (file_name, file_content, file.content_type or "application/octet-stream")},
                        timeout=30
                    )
                    if r.status_code not in (200, 201):
                        raise HTTPException(r.status_code, f"Trello attachment error: {r.text}")
                    return JSONResponse({"success": True, "attachment": r.json()})
            raise HTTPException(404, "No valid Trello account found")

        elif provider == "jira":
            for acct in accounts:
                if acct.get("provider", "").lower() == "jira" and acct.get("email") and acct.get("api_token"):
                    import requests as req_lib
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
                    # Jira uses multipart for attachments
                    r = req_lib.post(
                        f"{base_url}/rest/api/2/issue/{ext_ticket_id}/attachments",
                        auth=auth,
                        headers={"X-Atlassian-Token": "no-check"},
                        files={"file": (file_name, file_content, file.content_type or "application/octet-stream")},
                        timeout=30
                    )
                    if r.status_code not in (200, 201):
                        raise HTTPException(r.status_code, f"Jira attachment error: {r.text}")
                    return JSONResponse({"success": True})
            raise HTTPException(404, "No valid Jira account found")

        raise HTTPException(400, "Unsupported provider")

    @router.get("/tickets/external-boards/{provider}/proxy-image")
    async def proxy_external_image(provider: str, url: str = ""):
        """Proxy an external image URL that requires authentication (Jira attachments)."""
        loop = asyncio.get_running_loop()
        try:
            body, content_type = await loop.run_in_executor(
                None,
                lambda: _proxy_external_image_sync(provider, url),
            )
        except HTTPException:
            raise
        return Response(content=body, media_type=content_type)

    # ── Linkable entities (for linking tickets to workflows/projects/etc.) ──

    @router.get("/tickets/linkable")
    async def get_linkable_entities():
        """Return lists of workflows, projects, actions for linking.

        Workflow options match **Workflows** page lists: same ``list_workflows`` helper,
        which excludes internal chat audit workflows (``workflow_type == 'audit'``).
        """
        from distr.core.workflow.service import list_workflows

        auto_rows = list_workflows(limit=500, search=None, workflow_type=None)
        workflows = [
            {"id": w["id"], "title": w["name"] or f"Workflow #{w['id']}"}
            for w in auto_rows
        ]
        with get_session() as s:
            from distr.core.db import Action
            from distr.core.db.projects import Project
            projects = [{"id": p.id, "name": p.name} for p in s.query(Project).filter(Project.deleted_at.is_(None)).all()]
            actions = [{"id": a.id, "title": a.title or f"Action #{a.id}"} for a in s.query(Action).all()]
            return JSONResponse({"workflows": workflows, "projects": projects, "actions": actions})

    # ── External boards (Trello / Jira) ──

    @router.get("/tickets/external-boards")
    async def get_external_boards(force_refresh: bool = False):
        return JSONResponse(external_board_catalog(force_refresh))

    @router.post("/tickets/external-boards/{provider}/{ext_board_id}/touch")
    async def touch_external_board(provider: str, ext_board_id: str):
        """Record recent activity for a configured external board (sidebar ordering)."""
        if provider not in ("trello", "jira"):
            raise HTTPException(400, "Provider must be 'trello' or 'jira'")
        with get_session() as s:
            board = (
                s.query(KanbanBoard)
                .filter(
                    KanbanBoard.source == provider,
                    KanbanBoard.external_board_id == ext_board_id,
                )
                .first()
            )
            if not board:
                return JSONResponse({"success": False})
            board.modified_date = datetime.utcnow()
            s.flush()
            return JSONResponse({
                "success": True,
                "local_id": board.id,
                "modified_date": _external_board_activity_iso(board.modified_date),
            })

    @router.get("/tickets/external-boards/{provider}/{board_id}/local-config")
    async def get_external_board_local_config(provider: str, board_id: str):
        """Return local DB config for an external board without remote API calls."""
        if provider not in ("trello", "jira"):
            raise HTTPException(400, "Provider must be 'trello' or 'jira'")

        with get_session() as s:
            local_board = (
                s.query(KanbanBoard)
                .filter(
                    KanbanBoard.source == provider,
                    KanbanBoard.external_board_id == board_id,
                )
                .first()
            )
            if not local_board:
                return JSONResponse(
                    {
                        "provider": provider,
                        "external_board_id": board_id,
                        "local_id": None,
                        "name": None,
                        "default_project_id": None,
                        "default_project_name": None,
                        "default_project_folder": None,
                        "default_workflow_id": None,
                        "color": None,
                    }
                )
            default_project = orm_get_by_id(s, Project, local_board.default_project_id) if local_board.default_project_id else None

            return JSONResponse(
                {
                    "provider": provider,
                    "external_board_id": board_id,
                    "local_id": local_board.id,
                    "name": local_board.name,
                    "default_project_id": local_board.default_project_id,
                    **_project_context_payload(default_project, "default"),
                    "default_workflow_id": local_board.default_workflow_id,
                    "color": local_board.color,
                }
            )

    def _merge_external_board_local_config(provider: str, board_id: str, body: dict) -> dict:
        out = dict(body or {})
        with get_session() as s:
            lb = (
                s.query(KanbanBoard)
                .filter(
                    KanbanBoard.source == provider,
                    KanbanBoard.external_board_id == board_id,
                )
                .first()
            )
            if lb:
                default_project = orm_get_by_id(s, Project, lb.default_project_id) if lb.default_project_id else None
                out.update(
                    {
                        "local_id": lb.id,
                        "default_project_id": lb.default_project_id,
                        **_project_context_payload(default_project, "default"),
                        "default_workflow_id": lb.default_workflow_id,
                        "color": lb.color,
                    }
                )
        return out

    @router.get("/tickets/external-boards/{provider}/{board_id}")
    async def get_external_board_detail(
        provider: str,
        board_id: str,
        force_refresh: bool = False,
    ):
        """Return the cached Jira/Trello board. Remote fetch only on first miss or force_refresh=true (Reload)."""
        if provider not in ("trello", "jira"):
            raise HTTPException(400, "Provider must be 'trello' or 'jira'")
        key = _external_board_detail_cache_key(provider, board_id)
        if force_refresh:
            _invalidate_external_board_detail_cache(provider, board_id)
            body = await asyncio.to_thread(_build_external_board_detail_payload, provider, board_id)
            with _BOARD_DETAIL_LOCK:
                _BOARD_DETAIL_CACHE[key] = {"ready": True, "t": time.time(), "body": body}
            out = _merge_external_board_local_config(provider, board_id, body)
            out["cache_ready"] = True
            out["cache_stale"] = False
            return JSONResponse(out)
        with _BOARD_DETAIL_LOCK:
            ent = _BOARD_DETAIL_CACHE.get(key)
        if ent and ent.get("ready"):
            out = _merge_external_board_local_config(provider, board_id, ent["body"])
            out["cache_ready"] = True
            out["cache_stale"] = False
            return JSONResponse(out)

        _schedule_external_board_detail_refresh(provider, board_id, key)
        loading = {"name": "", "url": "", "lanes": [], "can_create_ticket": True, "cache_ready": False}
        return JSONResponse(_merge_external_board_local_config(provider, board_id, loading))
