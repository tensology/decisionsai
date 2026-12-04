"""Ticket thread-draft attachment extraction and prompt preparation."""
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
    kanban_attr,
    logger,
    yaml_scalar as _yaml_scalar,
)
from distr.gui.web.routes.kanban.schemas import TicketThreadDraftRequest
from distr.gui.web.routes.kanban.external_sync import (
    _html_to_plain_ticket_description,
    _load_json_connected_accounts,
    _parse_jira_description,
    _safe_attachment_basename,
)

def _ticket_thread_attachment_root(
    project_id: Optional[int], provider: str, board_id: str, ticket_id: str
) -> Path:
    """Return an organised path accepted by the Development attachment guard."""
    scope = str(int(project_id)) if project_id else "inbox"
    safe_parts = [
        re.sub(r"[^A-Za-z0-9._-]+", "-", str(value or "unknown")).strip(".-") or "unknown"
        for value in (provider, board_id, ticket_id)
    ]
    root = Path.home() / ".decisions" / "workspaces" / "projects" / scope / "attachments" / "tickets"
    destination = root.joinpath(*safe_parts)
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    return destination


def _thread_draft_attachment_payload(path: Path, name: str = "", mime_type: str = "") -> dict:
    guessed = mimetypes.guess_type(name or path.name)[0] or "application/octet-stream"
    return {
        "name": name or path.name,
        "path": str(path.resolve()),
        "mime_type": mime_type or guessed,
        "size": path.stat().st_size,
    }


def _transcribe_ticket_media(path: Path, mime_type: str) -> tuple[Optional[dict], Optional[str]]:
    """Create a sibling text attachment for audio or video while retaining the source file."""
    media_type = str(mime_type or mimetypes.guess_type(path.name)[0] or "").lower()
    if not (media_type.startswith("audio/") or media_type.startswith("video/")):
        return None, None
    try:
        from distr.core.audio.voice_cloning import transcribe_audio_file

        source_path = str(path)
        wav_path = ""
        if media_type.startswith("video/"):
            ffmpeg_path = shutil.which("ffmpeg")
            if not ffmpeg_path:
                return None, f"Could not transcribe {path.name}: ffmpeg is not installed."
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp_wav:
                wav_path = tmp_wav.name
            subprocess.run(
                [ffmpeg_path, "-y", "-i", source_path, "-ar", "16000", "-ac", "1", wav_path],
                capture_output=True,
                timeout=300,
                check=True,
            )
            source_path = wav_path
        try:
            transcript = (transcribe_audio_file(source_path) or "").strip()
        finally:
            if wav_path:
                Path(wav_path).unlink(missing_ok=True)
        if not transcript:
            return None, f"No speech was found in {path.name}."
        transcript_path = path.with_name(f"{path.name}.transcript.txt")
        transcript_path.write_text(transcript + "\n", encoding="utf-8")
        return _thread_draft_attachment_payload(transcript_path, mime_type="text/plain"), None
    except Exception as exc:
        logger.warning("Ticket media transcription failed for %s: %s", path, exc)
        return None, f"Could not transcribe {path.name}."


def _write_ticket_comments(root: Path, comments: list[dict]) -> Optional[dict]:
    if not comments:
        return None
    blocks = []
    for index, comment in enumerate(comments, start=1):
        author = str(comment.get("author") or "Unknown")
        created = str(comment.get("created_at") or "")
        body = str(comment.get("body") or "").strip()
        if not body:
            continue
        heading = f"Comment {index} by {author}"
        if created:
            heading += f" at {created}"
        blocks.append(f"{heading}\n{'=' * len(heading)}\n{body}")
    if not blocks:
        return None
    path = root / "ticket-comments.txt"
    path.write_text("\n\n".join(blocks) + "\n", encoding="utf-8")
    return _thread_draft_attachment_payload(path, mime_type="text/plain")


def _ticket_prompt_plain_text(value: Any) -> str:
    """Turn provider-rendered rich text into the plain text expected in the composer."""
    text = str(value or "")
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</(?:p|div|li|h[1-6])>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text).replace("\u200b", "")
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _download_ticket_attachment(
    *, root: Path, name: str, url: str, mime_type: str, auth=None, params: Optional[dict] = None
) -> tuple[Optional[dict], Optional[str]]:
    import requests as req_lib

    safe_name = _safe_attachment_basename(name or "attachment", set())
    destination = root / safe_name
    max_mb = max(1, int(os.environ.get("DECISIONS_STUDIO_ATTACHMENT_MAX_MB", "512")))
    max_bytes = max_mb * 1024 * 1024
    try:
        response = req_lib.get(url, auth=auth, params=params, timeout=120, stream=True)
        if response.status_code != 200:
            return None, f"Could not download {name}: HTTP {response.status_code}."
        declared = int(response.headers.get("content-length") or 0)
        if declared > max_bytes:
            return None, f"Could not attach {name}: file exceeds {max_mb} MB."
        written = 0
        with destination.open("wb") as output:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                if not chunk:
                    continue
                written += len(chunk)
                if written > max_bytes:
                    output.close()
                    destination.unlink(missing_ok=True)
                    return None, f"Could not attach {name}: file exceeds {max_mb} MB."
                output.write(chunk)
        resolved_mime = mime_type or response.headers.get("content-type", "").split(";", 1)[0]
        return _thread_draft_attachment_payload(destination, name=name, mime_type=resolved_mime), None
    except Exception as exc:
        logger.warning("Ticket attachment download failed for %s: %s", url, exc)
        destination.unlink(missing_ok=True)
        return None, f"Could not download {name}."


def _prepare_external_ticket_thread_draft(body: TicketThreadDraftRequest) -> dict:
    import requests as req_lib

    provider = body.provider.lower().strip()
    root = kanban_attr("_ticket_thread_attachment_root", _ticket_thread_attachment_root)(
        body.project_id, provider, body.board_id, body.ticket_id
    )
    attachments: list[dict] = []
    comments: list[dict] = []
    warnings: list[str] = []
    title = ""
    description = ""
    accounts = kanban_attr("_load_json_connected_accounts", _load_json_connected_accounts)()

    if provider == "jira":
        from requests.auth import HTTPBasicAuth

        for account in accounts:
            if account.get("provider", "").lower() != "jira" or not account.get("email") or not account.get("api_token"):
                continue
            domain = account.get("domain") or ""
            if not domain:
                server_url = str(account.get("server_url") or "").strip().rstrip("/")
                domain = server_url.replace("https://", "").replace("http://", "").split("/")[0] if server_url else ""
            if not domain:
                continue
            base_url = f"https://{domain}" if not domain.startswith("http") else domain
            auth = HTTPBasicAuth(account["email"], account["api_token"])
            response = req_lib.get(
                f"{base_url}/rest/api/3/issue/{body.ticket_id}",
                params={"fields": "summary,description,attachment,comment"},
                auth=auth,
                headers={"Accept": "application/json"},
                timeout=20,
            )
            if response.status_code != 200:
                continue
            issue = response.json() if response.content else {}
            fields = issue.get("fields") if isinstance(issue, dict) else {}
            fields = fields if isinstance(fields, dict) else {}
            raw_attachments = fields.get("attachment") or []
            title = str(fields.get("summary") or body.ticket_id)
            description = _ticket_prompt_plain_text(_parse_jira_description(fields.get("description") or "", raw_attachments))
            raw_comments = []
            comment_start = 0
            while True:
                comment_response = req_lib.get(
                    f"{base_url}/rest/api/3/issue/{body.ticket_id}/comment",
                    params={"startAt": comment_start, "maxResults": 100},
                    auth=auth,
                    headers={"Accept": "application/json"},
                    timeout=20,
                )
                comment_body = comment_response.json() if comment_response.status_code == 200 and comment_response.content else {}
                batch = comment_body.get("comments") if isinstance(comment_body, dict) else []
                batch = batch if isinstance(batch, list) else []
                raw_comments.extend(batch)
                comment_start += len(batch)
                if not batch or comment_start >= int(comment_body.get("total") or comment_start):
                    break
            comments = [
                {
                    "author": ((item.get("author") or {}).get("displayName") or "Unknown"),
                    "created_at": item.get("created") or "",
                    "body": _ticket_prompt_plain_text(_parse_jira_description(item.get("body") or "")),
                }
                for item in raw_comments if isinstance(item, dict)
            ]
            for item in raw_attachments:
                if not isinstance(item, dict) or not item.get("content"):
                    continue
                payload, warning = _download_ticket_attachment(
                    root=root,
                    name=str(item.get("filename") or "attachment"),
                    url=str(item["content"]),
                    mime_type=str(item.get("mimeType") or ""),
                    auth=auth,
                )
                if payload:
                    attachments.append(payload)
                    transcript, transcript_warning = _transcribe_ticket_media(Path(payload["path"]), payload["mime_type"])
                    if transcript:
                        attachments.append(transcript)
                    if transcript_warning:
                        warnings.append(transcript_warning)
                if warning:
                    warnings.append(warning)
            break
    elif provider == "trello":
        for account in accounts:
            if account.get("provider", "").lower() != "trello" or not account.get("api_key") or not account.get("api_token"):
                continue
            params = {"key": account["api_key"], "token": account["api_token"]}
            card_response = req_lib.get(
                f"https://api.trello.com/1/cards/{body.ticket_id}",
                params={**params, "fields": "name,desc,url"},
                timeout=20,
            )
            if card_response.status_code != 200:
                continue
            card = card_response.json() if card_response.content else {}
            title = str(card.get("name") or body.ticket_id)
            description = str(card.get("desc") or "")
            attachment_response = req_lib.get(
                f"https://api.trello.com/1/cards/{body.ticket_id}/attachments",
                params={**params, "fields": "name,url,mimeType,isUpload"},
                timeout=20,
            )
            raw_attachments = attachment_response.json() if attachment_response.status_code == 200 else []
            for item in raw_attachments if isinstance(raw_attachments, list) else []:
                if not isinstance(item, dict) or not item.get("url") or not item.get("isUpload", False):
                    continue
                payload, warning = _download_ticket_attachment(
                    root=root,
                    name=str(item.get("name") or "attachment"),
                    url=str(item["url"]),
                    mime_type=str(item.get("mimeType") or ""),
                    params=params,
                )
                if payload:
                    attachments.append(payload)
                    transcript, transcript_warning = _transcribe_ticket_media(Path(payload["path"]), payload["mime_type"])
                    if transcript:
                        attachments.append(transcript)
                    if transcript_warning:
                        warnings.append(transcript_warning)
                if warning:
                    warnings.append(warning)
            comments_response = req_lib.get(
                f"https://api.trello.com/1/cards/{body.ticket_id}/actions",
                params={**params, "filter": "commentCard", "limit": 1000},
                timeout=20,
            )
            raw_comments = comments_response.json() if comments_response.status_code == 200 else []
            comments = [
                {
                    "author": ((item.get("memberCreator") or {}).get("fullName") or "Unknown"),
                    "created_at": item.get("date") or "",
                    "body": ((item.get("data") or {}).get("text") or ""),
                }
                for item in raw_comments if isinstance(item, dict)
            ] if isinstance(raw_comments, list) else []
            break
    else:
        raise HTTPException(400, "Provider must be Jira, Trello, or Decisions")

    if not title:
        raise HTTPException(404, "Could not load the ticket from its provider")
    comments_payload = _write_ticket_comments(root, comments)
    if comments_payload:
        attachments.append(comments_payload)
    prompt = title.strip()
    if description.strip() and description.strip() != prompt:
        prompt = f"{prompt}\n\n{description.strip()}"
    return {
        "title": title,
        "description": description,
        "prompt": prompt,
        "attachments": attachments,
        "comments_count": len(comments),
        "warnings": warnings,
    }


def _prepare_local_ticket_thread_draft(body: TicketThreadDraftRequest) -> dict:
    try:
        board_id = int(body.board_id)
        ticket_id = int(body.ticket_id)
    except (TypeError, ValueError):
        raise HTTPException(400, "A valid local board and ticket are required")
    from distr.core.workflow.development_threads import DevelopmentThreadConflict, require_unlinked_local_ticket_scope

    with get_session() as session:
        try:
            ticket, project_id = require_unlinked_local_ticket_scope(session, ticket_id, f"decisions:{board_id}")
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except DevelopmentThreadConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        if body.project_id is not None and body.project_id != project_id:
            raise HTTPException(409, "The ticket's project changed. Refresh the board and reopen the ticket.")
        title = ticket.title or f"Ticket {ticket.id}"
        description = ticket.description or ""
        file_rows = [
            (record.filename or Path(record.file_path or "attachment").name, record.file_path or "")
            for record in ticket.files
        ]

    root = kanban_attr("_ticket_thread_attachment_root", _ticket_thread_attachment_root)(
        project_id, "decisions", str(board_id), str(ticket_id)
    )
    attachments: list[dict] = []
    warnings: list[str] = []
    used_names: set[str] = set()
    for raw_name, raw_path in file_rows:
        source = Path(raw_path).expanduser()
        if not source.is_file():
            warnings.append(f"Could not find {raw_name} on disk.")
            continue
        name = _safe_attachment_basename(raw_name, used_names)
        destination = root / name
        try:
            shutil.copy2(source, destination)
        except OSError:
            warnings.append(f"Could not prepare {raw_name}.")
            continue
        payload = _thread_draft_attachment_payload(destination, name=raw_name)
        attachments.append(payload)
        transcript, transcript_warning = _transcribe_ticket_media(destination, payload["mime_type"])
        if transcript:
            attachments.append(transcript)
        if transcript_warning:
            warnings.append(transcript_warning)
    prompt = title.strip()
    if description.strip() and description.strip() != prompt:
        prompt = f"{prompt}\n\n{description.strip()}"
    return {
        "title": title,
        "description": description,
        "prompt": prompt,
        "attachments": attachments,
        "comments_count": 0,
        "warnings": warnings,
        "project_id": project_id,
    }


def register_thread_draft_routes(router: APIRouter) -> None:
    @router.post("/tickets/thread-draft")
    async def prepare_ticket_thread_draft(body: TicketThreadDraftRequest):
        """Prepare a reviewable Development draft from a ticket without starting the agent."""
        provider = body.provider.lower().strip()
        if provider == "decisions":
            payload = await asyncio.to_thread(_prepare_local_ticket_thread_draft, body)
        elif provider in ("jira", "trello"):
            payload = await asyncio.to_thread(_prepare_external_ticket_thread_draft, body)
        else:
            raise HTTPException(400, "Provider must be Jira, Trello, or Decisions")
        return JSONResponse(payload)
