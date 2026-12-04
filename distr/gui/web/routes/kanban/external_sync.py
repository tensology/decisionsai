"""External provider (Jira/Trello) attachment, description, and ticket payload helpers."""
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

_JIRA_WIKI_IMG = re.compile(r"!([^|\n\r!]+)(?:\|[^\n\r!]*)?!")

def _find_jira_attachment(
    attachments: Optional[List], filename: Optional[str] = None, att_id: Optional[str] = None
):
    """Match a Jira REST attachment dict by Cloud media id or filename."""
    if not attachments:
        return None
    if att_id is not None and str(att_id).strip():
        sid = str(att_id).strip()
        for a in attachments:
            if str(a.get("id", "")) == sid:
                return a
    if filename and str(filename).strip():
        fn = str(filename).strip().lower()
        for a in attachments:
            if (a.get("filename") or "").strip().lower() == fn:
                return a
    return None


def _jira_proxy_src_attr(full_content_url: str) -> str:
    """Frontend (or markdown note) uses this path; proxy adds auth when loading."""
    return "/api/tickets/external-boards/jira/proxy-image?url=" + quote(full_content_url, safe="")


def _jira_url_should_proxy(url: str) -> bool:
    u = (url or "").lower()
    return bool(
        url
        and (
            "/secure/attachment/" in u
            or "/rest/api/" in u
            or "api.atlassian.com/ex/jira/" in u
            or "/download/resources/" in u
        )
    )


def _jira_wiki_attachments_to_html(text: str, attachments: List) -> str:
    """Replace Jira wiki image syntax !file.png|opts! with <img> or links using the attachment list."""

    def repl(m):
        fn = m.group(1).strip()
        att = _find_jira_attachment(attachments, filename=fn)
        if att:
            content_url = att.get("content") or ""
            mime = (att.get("mimeType") or "").lower()
            if content_url and mime.startswith("image/"):
                src = _jira_proxy_src_attr(content_url)
                return (
                    f'<img src="{html.escape(src, quote=True)}" alt="{esc_html(fn)}" '
                    'style="max-width:100%;border-radius:4px;margin:4px 0" loading="lazy">'
                )
            if content_url:
                href = _jira_proxy_src_attr(content_url)
                disp = att.get("filename") or fn
                return (
                    f'<a href="{html.escape(href, quote=True)}" target="_blank" rel="noopener noreferrer" '
                    f'style="color:#5b9bd5">📎 {esc_html(disp)}</a>'
                )
        return f'<span style="color:#888;font-size:12px">📎 {esc_html(fn)} (not found on issue)</span>'

    out: List[str] = []
    pos = 0
    for m in _JIRA_WIKI_IMG.finditer(text):
        out.append(html.escape(text[pos:m.start()], quote=False))
        out.append(repl(m))
        pos = m.end()
    out.append(html.escape(text[pos:], quote=False))
    return "".join(out)


def _html_to_plain_ticket_description(html: str) -> str:
    """Strip tags for .tickets markdown body; preserve rough line breaks."""
    if not html:
        return ""
    t = re.sub(r"(?i)<br\s*/?>", "\n", html)
    t = re.sub(r"</p\s*>", "\n\n", t)
    t = re.sub(r"</(h[1-6]|div|li|tr)\s*>", "\n", t)
    t = re.sub(r"<[^>]+>", "", t)
    return html.unescape(t).strip()


def _safe_attachment_basename(name: str, used: set) -> str:
    base = re.sub(r"[^\w\.\-]+", "_", (name or "file").strip()) or "file"
    base = base.replace("..", "_").strip("._") or "file"
    cand = base
    n = 2
    while cand.lower() in used:
        stem, dot, ext = base.rpartition(".")
        if dot:
            cand = f"{stem}_{n}.{ext}"
        else:
            cand = f"{base}_{n}"
        n += 1
    used.add(cand.lower())
    return cand


def _load_json_connected_accounts() -> List:
    try:
        from distr.core.settings import load_settings_from_db

        settings = load_settings_from_db()
        raw = settings.get("connected_accounts") or "[]"
        return json.loads(raw) if isinstance(raw, str) else (raw if isinstance(raw, list) else [])
    except Exception:
        logger.debug("_load_json_connected_accounts failed", exc_info=True)
        return []


def _download_jira_issue_attachments_for_project(
    project_folder: str, ticket_stamp: str, issue_key: str
) -> Tuple[str, Optional[str]]:
    """Save Jira attachments under .tickets/_imported/{ticket_stamp}/. Returns (markdown_block, error)."""
    import requests as req_lib
    from requests.auth import HTTPBasicAuth

    accounts = _load_json_connected_accounts()
    issue_key = (issue_key or "").strip()
    if not issue_key:
        return "", "missing issue key"

    for acct in accounts:
        if acct.get("provider", "").lower() != "jira" or not acct.get("email") or not acct.get("api_token"):
            continue
        domain = acct.get("domain") or ""
        if not domain:
            server_url = (acct.get("server_url") or "").strip().rstrip("/")
            if server_url:
                domain = server_url.replace("https://", "").replace("http://", "").split("/")[0]
        if not domain:
            continue
        auth = HTTPBasicAuth(acct["email"], acct["api_token"])
        base_url = f"https://{domain}" if not domain.startswith("http") else domain
        ir = req_lib.get(
            f"{base_url}/rest/api/2/issue/{issue_key}",
            params={"fields": "attachment"},
            auth=auth,
            headers={"Accept": "application/json"},
            timeout=15,
        )
        if ir.status_code != 200:
            continue
        try:
            ir_body = ir.json()
        except Exception:
            continue
        if not isinstance(ir_body, dict):
            continue
        fields = ir_body.get("fields")
        if not isinstance(fields, dict):
            fields = {}
        atts = fields.get("attachment") or []
        if not isinstance(atts, list) or not atts:
            return "\n## Attachments (imported)\n_No files on this issue._\n", None
        imp_dir = os.path.join(project_folder, ".tickets", "_imported", ticket_stamp)
        os.makedirs(imp_dir, exist_ok=True)
        lines = ["\n## Attachments (imported from Jira)\n"]
        used_names: set = set()
        for a in atts:
            if not isinstance(a, dict):
                continue
            url = a.get("content") or ""
            if not url:
                continue
            raw_name = a.get("filename") or "attachment"
            fname = _safe_attachment_basename(raw_name, used_names)
            dest = os.path.join(imp_dir, fname)
            try:
                gr = req_lib.get(url, auth=auth, timeout=120, stream=True)
                if gr.status_code != 200:
                    lines.append(f"- (download failed: {raw_name!r} — HTTP {gr.status_code})\n")
                    continue
                with open(dest, "wb") as wf:
                    for chunk in gr.iter_content(chunk_size=65536):
                        if chunk:
                            wf.write(chunk)
            except OSError as e:
                lines.append(f"- (write failed: {raw_name!r} — {e})\n")
                continue
            rel = f".tickets/_imported/{ticket_stamp}/{fname}"
            mime = (a.get("mimeType") or "").lower()
            if mime.startswith("image/"):
                lines.append(f"![{fname}]({rel})\n")
            else:
                lines.append(f"- [{raw_name}]({rel})\n")
        return "".join(lines), None

    return "", "could not download Jira attachments (check credentials or issue key)"


def _download_trello_card_attachments_for_project(
    project_folder: str, ticket_stamp: str, card_id: str
) -> Tuple[str, Optional[str]]:
    """Save Trello card attachments under .tickets/_imported/{ticket_stamp}/."""
    import requests as req_lib

    accounts = _load_json_connected_accounts()
    card_id = (card_id or "").strip()
    if not card_id:
        return "", "missing card id"

    for acct in accounts:
        if acct.get("provider", "").lower() != "trello" or not acct.get("api_key") or not acct.get("api_token"):
            continue
        key, token = acct["api_key"], acct["api_token"]
        lr = req_lib.get(
            f"https://api.trello.com/1/cards/{card_id}/attachments",
            params={"key": key, "token": token, "fields": "name,url,mimeType,isUpload"},
            timeout=20,
        )
        if lr.status_code != 200:
            continue
        try:
            rows = lr.json()
        except Exception:
            continue
        if not isinstance(rows, list) or not rows:
            return "\n## Attachments (imported)\n_No files on this card._\n", None
        imp_dir = os.path.join(project_folder, ".tickets", "_imported", ticket_stamp)
        os.makedirs(imp_dir, exist_ok=True)
        lines = ["\n## Attachments (imported from Trello)\n"]
        used_names: set = set()
        for a in rows:
            if not isinstance(a, dict):
                continue
            url = a.get("url") or ""
            if not url:
                continue
            raw_name = a.get("name") or "attachment"
            fname = _safe_attachment_basename(raw_name, used_names)
            dest = os.path.join(imp_dir, fname)
            try:
                sep = "&" if "?" in url else "?"
                dl_url = url if "key=" in url else f"{url}{sep}key={key}&token={token}"
                gr = req_lib.get(dl_url, timeout=120, stream=True)
                if gr.status_code != 200:
                    lines.append(f"- (download failed: {raw_name!r} — HTTP {gr.status_code})\n")
                    continue
                with open(dest, "wb") as wf:
                    for chunk in gr.iter_content(chunk_size=65536):
                        if chunk:
                            wf.write(chunk)
            except OSError as e:
                lines.append(f"- (write failed: {raw_name!r} — {e})\n")
                continue
            rel = f".tickets/_imported/{ticket_stamp}/{fname}"
            mime = (a.get("mimeType") or "").lower()
            if mime.startswith("image/"):
                lines.append(f"![{fname}]({rel})\n")
            else:
                lines.append(f"- [{raw_name}]({rel})\n")
        return "".join(lines), None

    return "", "could not download Trello attachments (check credentials or card id)"


def _resolve_ticket_external_link_for_import(
    ticket: dict, *, is_local: bool, source: str = "", session=None
) -> Tuple[str, str]:
    """Resolve Jira/Trello issue key for attachment import during orchestrator handoff."""
    ticket = ticket or {}
    ext_src = (ticket.get("external_source") or ticket.get("source_provider") or "").lower().strip()
    ext_id = (ticket.get("external_id") or ticket.get("source_external_id") or "").strip()

    if is_local and ticket.get("id") and (not ext_src or not ext_id):
        try:
            from distr.core.db.kanban import KanbanTicket
            from distr.core.db.orm_compat import orm_get_by_id

            def _load(sess):
                row = orm_get_by_id(sess, KanbanTicket, int(ticket["id"]))
                if not row:
                    return "", ""
                src = (row.external_source or row.source_provider or "").lower().strip()
                eid = (row.external_id or row.source_external_id or "").strip()
                return src, eid

            if session is not None:
                loaded_src, loaded_id = _load(session)
            else:
                with get_session() as sess:
                    loaded_src, loaded_id = _load(sess)
            ext_src = ext_src or loaded_src
            ext_id = ext_id or loaded_id
        except Exception:
            logger.debug("resolve external link from DB failed", exc_info=True)

    if not is_local:
        board_src = (source or "").lower().strip()
        if board_src in ("jira", "trello"):
            ext_src = ext_src or board_src
            if not ext_id and ticket.get("id") is not None:
                ext_id = str(ticket["id"]).strip()

    return ext_src, ext_id


def _import_attachments_for_orchestrator_engagement(
    ticket: dict,
    project_folder: str,
    *,
    is_local: bool,
    source: str = "",
) -> Tuple[str, Optional[str]]:
    """Download Jira/Trello attachments into the project .tickets/_imported folder."""
    ext_src, ext_id = _resolve_ticket_external_link_for_import(
        ticket, is_local=is_local, source=source
    )
    if ext_src not in ("jira", "trello") or not ext_id:
        logger.info(
            "engage-orchestrator: skip attachment import (no external link) is_local=%s ticket_id=%s",
            is_local,
            ticket.get("id"),
        )
        return "", None
    folder = (project_folder or "").strip()
    if not folder:
        logger.warning(
            "engage-orchestrator: skip attachment import (no project folder) ext=%s/%s",
            ext_src,
            ext_id,
        )
        return "", "no project folder for attachment import"
    proj_root = os.path.abspath(os.path.expanduser(folder))
    if not os.path.isdir(proj_root):
        logger.warning(
            "engage-orchestrator: skip attachment import (bad folder) path=%r ext=%s/%s",
            proj_root,
            ext_src,
            ext_id,
        )
        return "", f"project folder not found: {proj_root}"

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    try:
        if ext_src == "jira":
            import_md, warn = _download_jira_issue_attachments_for_project(proj_root, timestamp, ext_id)
        else:
            import_md, warn = _download_trello_card_attachments_for_project(proj_root, timestamp, ext_id)
        logger.info(
            "engage-orchestrator: attachment import ext=%s/%s stamp=%s warn=%r md_len=%s",
            ext_src,
            ext_id,
            timestamp,
            warn,
            len(import_md or ""),
        )
        return import_md or "", warn
    except Exception:
        logger.exception("engage-orchestrator: attachment import failed ext=%s/%s", ext_src, ext_id)
        return "", "attachment import failed (see server log)"


def _schedule_orchestrator_attachment_followup(
    *,
    chat_id: int,
    ticket: dict,
    project_folder: str,
    is_local: bool,
    source: str,
    board_label: str,
) -> None:
    """Retry attachment import in the background and notify the agent when files land."""
    import threading

    def _worker() -> None:
        try:
            import_md, warn = _import_attachments_for_orchestrator_engagement(
                ticket, project_folder, is_local=is_local, source=source
            )
            if warn or not import_md or "_No files on this issue._" in import_md:
                return
            from distr.core.kanban.ticket_orchestrator_engagement import (
                send_ticket_engagement_to_agent,
            )

            title = (ticket.get("title") or "").strip() or "(untitled)"
            agent_text = (
                f"[Ticket attachments ready]\n"
                f'Jira/Trello attachments for "{title}" are now on disk in the linked project:\n'
                f"{import_md}\n"
                "Use document_extractor or pdf_page_extractor on these paths before answering "
                "questions about spec or feedback documents."
            )
            send_ticket_engagement_to_agent(
                int(chat_id),
                f'Attachments for "{title}" are ready to read.',
                agent_text,
                speak=False,
                board_label=board_label,
            )
        except Exception:
            logger.exception("engage-orchestrator: background attachment followup failed")

    threading.Thread(
        target=_worker, daemon=True, name="orchestrator-attachment-import"
    ).start()


def _parse_jira_description(desc, attachments: Optional[List] = None):
    """Convert a Jira description field to simple HTML (wiki images, ADF, attachment-backed media).

    Jira returns descriptions as either:
    - A plain string (wiki markup, HTML, or plain text)
    - An Atlassian Document Format (ADF) dict/list (Jira Cloud)

    ``attachments`` should be the issue's ``fields.attachment`` list when available.
    """
    atts = attachments if isinstance(attachments, list) else []
    if not desc:
        return ""
    # Plain string
    if isinstance(desc, str):
        if atts and _JIRA_WIKI_IMG.search(desc):
            return _jira_wiki_attachments_to_html(desc, atts)
        return desc
    # ADF format
    if isinstance(desc, (dict, list)):
        parts: List[str] = []

        def _walk(node, in_list=False):
            if isinstance(node, list):
                for item in node:
                    _walk(item, in_list)
                return
            if not isinstance(node, dict):
                return
            ntype = node.get("type", "")
            attrs = node.get("attrs", {})
            content = node.get("content", [])
            marks = node.get("marks", [])

            if ntype == "text":
                text = node.get("text", "")
                # Apply marks (bold, italic, code, links)
                is_bold = any(m.get("type") == "strong" for m in marks)
                is_italic = any(m.get("type") == "em" for m in marks)
                is_code = any(m.get("type") == "code" for m in marks)
                is_link = any(m.get("type") == "link" for m in marks)
                link_url = ""
                for m in marks:
                    if m.get("type") == "link":
                        link_url = m.get("attrs", {}).get("href", "")
                if is_link and link_url:
                    inner = esc_html(text)
                    if is_bold:
                        inner = "<b>" + inner + "</b>"
                    if is_italic:
                        inner = "<i>" + inner + "</i>"
                    parts.append(f'<a href="{esc_html(link_url)}" target="_blank" style="color:#5b9bd5">{inner}</a>')
                else:
                    inner = esc_html(text)
                    if is_bold:
                        inner = "<b>" + inner + "</b>"
                    if is_italic:
                        inner = "<i>" + inner + "</i>"
                    if is_code:
                        inner = f'<code style="background:#1a1f3a;padding:1px 4px;border-radius:3px">{inner}</code>'
                    parts.append(inner)

            elif ntype == "paragraph":
                parts.append("<p>")
                for child in content:
                    _walk(child, False)
                parts.append("</p>")

            elif ntype == "heading":
                level = attrs.get("level", 2)
                parts.append(f"<h{level}>")
                for child in content:
                    _walk(child, False)
                parts.append(f"</h{level}>")

            elif ntype == "bulletList":
                parts.append("<ul>")
                for child in content:
                    _walk(child, True)
                parts.append("</ul>")

            elif ntype == "orderedList":
                parts.append("<ol>")
                for child in content:
                    _walk(child, True)
                parts.append("</ol>")

            elif ntype == "listItem":
                parts.append("<li>")
                for child in content:
                    _walk(child, False)
                parts.append("</li>")

            elif ntype == "codeBlock":
                parts.append('<pre style="background:#1a1f3a;padding:8px;border-radius:4px;overflow-x:auto;font-size:12px">')
                for child in content:
                    _walk(child, False)
                parts.append("</pre>")

            elif ntype == "hardBreak":
                parts.append("<br>")

            elif ntype == "inlineCard":
                url = attrs.get("url", "")
                if url:
                    parts.append(f'<a href="{esc_html(url)}" target="_blank" style="color:#5b9bd5">{esc_html(url)}</a>')

            elif ntype == "image":
                img_url = attrs.get("url", "") or attrs.get("src", "")
                alt = attrs.get("alt", "")
                if img_url:
                    src = _jira_proxy_src_attr(img_url) if _jira_url_should_proxy(img_url) else img_url
                    parts.append(
                        f'<img src="{html.escape(src, quote=True)}" alt="{esc_html(alt)}" '
                        'style="max-width:100%;border-radius:4px;margin:4px 0" loading="lazy">'
                    )

            elif ntype == "media":
                mid = attrs.get("id")
                att = _find_jira_attachment(atts, att_id=str(mid) if mid is not None else None)
                alt = attrs.get("alt") or (att.get("filename") if att else None) or f"media-{mid}"
                if att:
                    content_url = att.get("content") or ""
                    mime = (att.get("mimeType") or "").lower()
                    if content_url and mime.startswith("image/"):
                        src = _jira_proxy_src_attr(content_url)
                        parts.append(
                            f'<img src="{html.escape(src, quote=True)}" alt="{esc_html(str(alt))}" '
                            'style="max-width:100%;border-radius:4px;margin:4px 0" loading="lazy">'
                        )
                    elif content_url:
                        href = _jira_proxy_src_attr(content_url)
                        disp = att.get("filename") or str(alt)
                        parts.append(
                            f'<a href="{html.escape(href, quote=True)}" target="_blank" rel="noopener noreferrer" '
                            f'style="color:#5b9bd5">📎 {esc_html(disp)}</a>'
                        )
                    else:
                        parts.append(f'<span style="color:#888;font-size:12px">📎 {esc_html(str(alt))}</span>')
                else:
                    parts.append(f'<span style="color:#888;font-size:12px">📎 {esc_html(str(alt))}</span>')

            else:
                # Unknown node type — recurse into content
                for child in content:
                    _walk(child, in_list)

        _walk(desc)
        result = "".join(parts).strip()
        result = re.sub(r"<p>\s*</p>", "", result)
        return result

    return str(desc)


def esc_html(s):
    """Escape HTML special characters."""
    if not s:
        return ""
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _jira_board_column_config_columns(cfg) -> list:
    """Columns from agile board configuration. ``columnConfig`` is often present but may be ``null``."""
    if not isinstance(cfg, dict):
        return []
    cc = cfg.get("columnConfig")
    if not isinstance(cc, dict):
        return []
    cols = cc.get("columns")
    return cols if isinstance(cols, list) else []


def _trello_with_time_block(description: str, time_estimate: Optional[str], time_spent: Optional[str]) -> str:
    """Attach/update a structured time block in Trello description text."""
    import re as _re

    base = (description or "").strip()
    base = _re.sub(r"\n?---\nEstimate:.*?\nDuration:.*?$", "", base, flags=_re.S).rstrip()
    est = (time_estimate or "").strip() or "-"
    spent = (time_spent or "").strip() or "-"
    block = f"---\nEstimate: {est}\nDuration: {spent}"
    return f"{base}\n\n{block}" if base else block


def _jira_priority_name(priority: Optional[str]) -> Optional[str]:
    """Map Decisions priority values to Jira priority names."""
    if priority is None:
        return None
    raw = str(priority or "").strip()
    if not raw:
        return None
    pri_map = {
        "low": "Low",
        "medium": "Medium",
        "high": "High",
        "critical": "Highest",
        "highest": "Highest",
        "lowest": "Lowest",
    }
    return pri_map.get(raw.lower(), raw)


def _sync_local_ticket_to_external(
    source: Optional[str],
    external_id: Optional[str],
    title: str,
    description: str,
    time_estimate: Optional[str],
    time_spent: Optional[str],
    priority: Optional[str] = None,
) -> None:
    """Push local ticket updates to external providers when the ticket is linked."""
    src = (source or "").lower().strip()
    ext_id = (external_id or "").strip()
    if src not in ("trello", "jira") or not ext_id:
        return

    try:
        from distr.core.settings import load_settings_from_db
        settings = load_settings_from_db()
        raw = settings.get("connected_accounts") or "[]"
        accounts = json.loads(raw) if isinstance(raw, str) else (raw if isinstance(raw, list) else [])
    except Exception:
        accounts = []

    if src == "trello":
        for acct in accounts:
            if acct.get("provider", "").lower() == "trello" and acct.get("api_key") and acct.get("api_token"):
                import requests as req_lib
                card_desc = _trello_with_time_block(description or "", time_estimate, time_spent)
                r = req_lib.put(
                    f"https://api.trello.com/1/cards/{ext_id}",
                    params={
                        "key": acct["api_key"],
                        "token": acct["api_token"],
                        "name": title or "",
                        "desc": card_desc,
                    },
                    timeout=15,
                )
                if r.status_code >= 300:
                    raise HTTPException(502, f"Trello update failed: {r.text[:300]}")
                return
        raise HTTPException(400, "No valid Trello account connected for ticket sync")

    # Jira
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
            fields = {
                "summary": title or "",
                "description": description or "",
            }
            jira_priority = _jira_priority_name(priority)
            if jira_priority:
                fields["priority"] = {"name": jira_priority}
            timetracking = {}
            if (time_estimate or "").strip():
                timetracking["originalEstimate"] = (time_estimate or "").strip()
            if (time_spent or "").strip():
                timetracking["timeSpent"] = (time_spent or "").strip()
            if timetracking:
                fields["timetracking"] = timetracking
            r = req_lib.put(
                f"{base_url}/rest/api/2/issue/{ext_id}",
                auth=auth,
                headers={"Accept": "application/json", "Content-Type": "application/json"},
                json={"fields": fields},
                timeout=15,
            )
            if r.status_code >= 300:
                raise HTTPException(502, f"Jira update failed: {r.text[:300]}")
            return
    raise HTTPException(400, "No valid Jira account connected for ticket sync")


def _is_valid_time_tracking_value(value: Optional[str]) -> bool:
    """Validate Jira-style duration values: 30m, 2h, 1d 3h, 1w 2d 4h 30m."""
    import re as _re

    if value is None:
        return True
    if not isinstance(value, str):
        return False
    v = value.strip()
    if not v:
        return True
    return bool(_re.match(r"^\d+\s*[wdhms](\s+\d+\s*[wdhms])*$", v, _re.I))


def _ticket_source_payload(t: KanbanTicket) -> dict:
    return {
        "source_provider": t.source_provider or "",
        "source_external_id": t.source_external_id or "",
        "source_thread_id": t.source_thread_id or "",
        "source_contact": t.source_contact or "",
        "source_url": t.source_url or "",
        "source_label": t.source_label or "",
    }


def _project_context_payload(project: Optional[Project], prefix: str) -> dict:
    return {
        f"{prefix}_project_name": project.name if project else None,
        f"{prefix}_project_folder": project.folder_location if project else None,
    }


def _workflow_board_ticket_payload(
    ticket: KanbanTicket,
    *,
    linked_project: Optional[Project] = None,
) -> dict:
    payload = {
        "id": ticket.id,
        "title": ticket.title,
        "description": ticket.description or "",
        "priority": ticket.priority or "medium",
        "position": ticket.position,
        "complexity": normalize_ticket_complexity(ticket.complexity),
        "time_estimate": ticket.time_estimate or "",
        "time_spent": ticket.time_spent or "",
        "external_source": ticket.external_source,
        "external_id": ticket.external_id,
        "external_url": ticket.external_url,
        "linked_workflow_id": ticket.linked_workflow_id,
        "workflow_queue_position": ticket.workflow_queue_position or 0,
        "linked_project_id": ticket.linked_project_id,
        **_project_context_payload(linked_project, "linked"),
        "workflow_status": ticket.workflow_status,
        "whatsapp_message_id": ticket.whatsapp_message_id,
        "whatsapp_message_wa_id": ticket.whatsapp_message_wa_id,
        "source_chat_id": ticket.source_chat_id,
        **_ticket_source_payload(ticket),
    }
    # Routing policy and spend, so a ticket shows which policy ran it and what it
    # cost. Never let either lookup break ticket serialization.
    try:
        from distr.core.db.workflow import AutoWorkflow
        from distr.core.workflow.phases import workflow_weight_class

        if ticket.linked_workflow_id:
            with get_session() as db:
                wf = (
                    db.query(AutoWorkflow)
                    .filter(AutoWorkflow.id == int(ticket.linked_workflow_id))
                    .first()
                )
                # Read inside the session; a detached row raises on attribute access.
                if wf is not None:
                    payload["workflow_name"] = wf.name or ""
                    weight = workflow_weight_class(wf.run_settings)
                    if weight:
                        payload["weight_class"] = weight
    except Exception:
        logger.debug("Ticket weight class lookup failed", exc_info=True)
    try:
        from sqlalchemy import text

        with get_session() as db:
            row = db.execute(
                text(
                    "SELECT COALESCE(SUM(tokens_total), 0) "
                    "FROM cost_ledger_entries WHERE ticket_id = :tid"
                ),
                {"tid": int(ticket.id)},
            ).fetchone()
            payload["tokens_total"] = int(row[0] or 0) if row else 0
    except Exception:
        logger.debug("Ticket cost lookup failed", exc_info=True)
    # Minimal live Jira status surface for board/thread/Incoming consumers.
    if str(ticket.external_source or "").lower() == "jira" or str(ticket.source_provider or "").lower() == "jira":
        try:
            from distr.core.kanban.jira_work_lifecycle import jira_status_surface_for_ticket

            payload.update(jira_status_surface_for_ticket(int(ticket.id)))
        except Exception:
            pass
    return payload


def _apply_ticket_source_fields(t: KanbanTicket, payload: BaseModel) -> None:
    fields_set = getattr(payload, "model_fields_set", set())
    if "source_provider" in fields_set:
        t.source_provider = normalize_source_provider(getattr(payload, "source_provider", None)) or None
    for attr in ("source_external_id", "source_thread_id", "source_contact", "source_url", "source_label"):
        if attr in fields_set:
            value = getattr(payload, attr, None)
            t.__setattr__(attr, (value or "").strip() or None)


def _emit_ticket_channel_intake(
    ticket: KanbanTicket,
    *,
    board: KanbanBoard | None = None,
    channel: str = "",
    extra_payload: dict | None = None,
) -> None:
    """Emit an orchestrator channel intake event when a ticket enters from a channel."""
    provider = normalize_source_provider(channel or ticket.source_provider or "")
    if not provider:
        return
    if provider not in {"whatsapp", "telegram", "gmail"}:
        return
    try:
        from distr.core.orchestrator import emit_channel_intake_event

        board_id = board.id if board else None
        if board_id is None and ticket.lane_id:
            with get_session() as session:
                lane = session.query(KanbanLane).filter(KanbanLane.id == ticket.lane_id).first()
                board_id = lane.board_id if lane else None
        emit_channel_intake_event(
            channel=provider,
            ticket_id=int(ticket.id),
            board_id=board_id,
            workflow_id=ticket.linked_workflow_id,
            project_id=ticket.linked_project_id,
            summary=f"Ticket '{ticket.title}' created from {provider} intake.",
            payload={
                "title": ticket.title or "",
                "priority": ticket.priority or "",
                "complexity": ticket.complexity or "",
                "source_contact": ticket.source_contact or "",
                "source_external_id": ticket.source_external_id or "",
                **(extra_payload or {}),
            },
        )
    except Exception:
        logger.debug("Could not emit channel intake orchestrator event", exc_info=True)
