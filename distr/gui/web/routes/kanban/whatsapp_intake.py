"""WhatsApp intake snapshot helpers and routes for kanban boards."""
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
from distr.core.db import WhatsAppMessage, WhatsAppPhoneLink
from distr.core.db.kanban import (
    KanbanBoard, KanbanLane, KanbanTicket,
    KanbanTicketFile, KanbanTicketLink, KanbanTicketTodo, KanbanTicketAuditEntry,
)
from distr.core.db.projects import Project
from distr.gui.web.routes.kanban._runtime import (
    KANBAN_UPLOADS_DIR,
    get_session,
    kanban_mod,
    logger,
    ticket_file_payload as _ticket_file_payload,
)
from distr.gui.web.routes.kanban.external_sync import (
    _apply_ticket_source_fields,
    _emit_ticket_channel_intake,
)
from distr.gui.web.routes.kanban.thread_drafts import (
    _thread_draft_attachment_payload,
)

def _whatsapp_message_sender(message) -> str:
    if getattr(message, "from_me", False):
        return "Me"
    return (
        getattr(message, "sender_push_name", None)
        or getattr(message, "sender_phone", None)
        or getattr(message, "jid_phone", None)
        or "Unknown"
    )


def _whatsapp_message_timestamp(message) -> str:
    value = getattr(message, "whatsapp_timestamp", None)
    if value:
        try:
            return datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M")
        except Exception:
            pass
    created = getattr(message, "created_date", None)
    if created:
        try:
            return created.strftime("%Y-%m-%d %H:%M")
        except Exception:
            pass
    return ""


_WHATSAPP_INTERNAL_MEDIA_BLOCK_RE = re.compile(
    r"\[(?:OCR|Image analysis|Image Analysis|Visual analysis|Visual Analysis)\][\s\S]*?(?:\n\s*\n|$)",
    re.S,
)


def _whatsapp_snapshot_group_for_ticket(board_id: int, ticket_id: int) -> str:
    """Durable WhatsApp message batch marker for a created ticket."""
    return f"board_{int(board_id)}_ticket_{int(ticket_id)}"


def _whatsapp_snapshot_group_filter(ticket_id: int):
    """Match current and older WhatsApp ticket batch markers for cleanup."""
    ticket_token = f"ticket_{int(ticket_id)}"
    legacy_prefix = f"{int(ticket_id)}_%"
    return or_(
        WhatsAppMessage.snapshot_group == ticket_token,
        WhatsAppMessage.snapshot_group.like(f"%_{ticket_token}"),
        WhatsAppMessage.snapshot_group.like(legacy_prefix),
    )


def _clean_whatsapp_caption_for_ticket(caption: str, *, keep_transcription: bool = True) -> str:
    """Return client-visible caption/transcript text, without internal extraction notes."""
    cleaned = (caption or "").strip()
    if not cleaned:
        return ""
    cleaned = _WHATSAPP_INTERNAL_MEDIA_BLOCK_RE.sub("", cleaned).strip()
    if not keep_transcription:
        cleaned = re.sub(r"\[Transcription\][\s\S]*?(?:\n\s*\n|$)", "", cleaned, flags=re.S).strip()
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned


def _whatsapp_message_body(message) -> str:
    parts = []
    text = (getattr(message, "text", None) or "").strip()
    media_type = (getattr(message, "media_type", None) or "").strip()
    media_mime_type = (getattr(message, "media_mime_type", None) or "").strip()
    is_audio_or_video = _is_whatsapp_voice_type(media_type, media_mime_type) or _is_whatsapp_video_type(media_type, media_mime_type)
    caption = _clean_whatsapp_caption_for_ticket(
        getattr(message, "caption", None) or "",
        keep_transcription=is_audio_or_video,
    )
    if text:
        parts.append(text)
    if caption and caption != text:
        parts.append(caption)
    if media_type:
        filename = (getattr(message, "media_filename", None) or "").strip()
        label = f"[{media_type}"
        if filename:
            label += f": {filename}"
        label += "]"
        parts.append(label)
    return "\n".join(parts).strip() or "[message]"


def _is_whatsapp_voice_type(media_type: str, media_mime_type: str) -> bool:
    t = str(media_type or "").lower()
    m = str(media_mime_type or "").lower()
    return t in ("voice", "audio", "ptt") or m.startswith("audio/")


def _is_whatsapp_video_type(media_type: str, media_mime_type: str) -> bool:
    t = str(media_type or "").lower()
    m = str(media_mime_type or "").lower()
    return t == "video" or m.startswith("video/")


def _is_whatsapp_image_type(media_type: str, media_mime_type: str) -> bool:
    t = str(media_type or "").lower()
    m = str(media_mime_type or "").lower()
    return t in ("photo", "image") or m.startswith("image/")


def _upsert_whatsapp_extracted_block(existing_caption: str, label: str, extracted_text: str) -> str:
    text = (extracted_text or "").strip()
    if not text:
        return existing_caption or ""
    block = f"[{label}] {text}"
    existing = (existing_caption or "").strip()
    if not existing:
        return block
    pattern = re.compile(rf"\[{re.escape(label)}\]\s.*?(?=\n\n\[[A-Za-z ]+\]\s|\Z)", re.S)
    if pattern.search(existing):
        return pattern.sub(block, existing).strip()
    return f"{block}\n\n{existing}".strip()


def _ensure_whatsapp_media_text(message, *, transcribe_missing: bool = True) -> dict:
    """Ensure cached WhatsApp media has text extraction available for ticket drafting."""
    media_type = (getattr(message, "media_type", None) or "").strip()
    media_mime_type = (getattr(message, "media_mime_type", None) or "").strip()
    if not media_type:
        return {"status": "not_media", "analysis_type": "", "text": "", "error": ""}

    caption = getattr(message, "caption", None) or ""
    if "[Transcription]" in caption:
        return {"status": "ready", "analysis_type": "transcription", "text": caption, "error": ""}

    stored_path = (getattr(message, "media_local_path", None) or "").strip()
    local_path = resolve_whatsapp_media_disk_path(stored_path)
    if not local_path or not os.path.exists(local_path):
        return {"status": "missing_media", "analysis_type": "", "text": "", "error": "Media file not cached"}

    if not transcribe_missing and (
        _is_whatsapp_voice_type(media_type, media_mime_type)
        or _is_whatsapp_video_type(media_type, media_mime_type)
    ):
        return {
            "status": "pending",
            "analysis_type": "transcription",
            "text": "",
            "error": "",
        }

    extracted = ""
    label = ""
    try:
        if _is_whatsapp_voice_type(media_type, media_mime_type):
            from distr.core.audio.voice_cloning import transcribe_audio_file

            extracted = (transcribe_audio_file(local_path) or "").strip()
            label = "Transcription"
        elif _is_whatsapp_video_type(media_type, media_mime_type):
            from distr.core.audio.voice_cloning import transcribe_audio_file

            ffmpeg_path = shutil.which("ffmpeg")
            if ffmpeg_path:
                with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp_wav:
                    wav_path = tmp_wav.name
                try:
                    subprocess.run(
                        [ffmpeg_path, "-y", "-i", local_path, "-ar", "16000", "-ac", "1", wav_path],
                        capture_output=True,
                        timeout=180,
                        check=True,
                    )
                    extracted = (transcribe_audio_file(wav_path) or "").strip()
                finally:
                    try:
                        os.unlink(wav_path)
                    except Exception:
                        pass
            else:
                extracted = (transcribe_audio_file(local_path) or "").strip()
            label = "Transcription"
        elif _is_whatsapp_image_type(media_type, media_mime_type):
            return {"status": "attached", "analysis_type": "attachment", "text": "", "error": ""}
        else:
            return {"status": "unsupported", "analysis_type": "", "text": "", "error": "Unsupported media type for text extraction"}
    except Exception as exc:
        logger.warning("WhatsApp media text extraction failed for message %s: %s", getattr(message, "id", ""), exc)
        return {"status": "failed", "analysis_type": label.lower() if label else "", "text": "", "error": str(exc)}

    if not extracted:
        return {"status": "empty", "analysis_type": label.lower() if label else "", "text": "", "error": "No text extracted from media"}

    message.caption = _upsert_whatsapp_extracted_block(caption, label, extracted)
    return {"status": "ready", "analysis_type": label.lower(), "text": extracted, "error": ""}


def _ensure_whatsapp_messages_enriched(messages, *, transcribe_missing: bool = True) -> dict:
    media = []
    counts = {"media": 0, "analyzed": 0, "pending": 0, "missing": 0, "failed": 0, "unsupported": 0}
    for msg in messages:
        if not getattr(msg, "media_type", None):
            continue
        counts["media"] += 1
        result = _ensure_whatsapp_media_text(msg, transcribe_missing=transcribe_missing)
        status = result.get("status") or ""
        if status == "ready":
            counts["analyzed"] += 1
        elif status == "pending":
            counts["pending"] += 1
        elif status == "missing_media":
            counts["missing"] += 1
        elif status == "failed":
            counts["failed"] += 1
        elif status in ("unsupported", "attached"):
            counts["unsupported"] += 1
        media.append({
            "message_id": msg.id,
            "media_type": msg.media_type or "",
            "filename": msg.media_filename or "",
            "analysis_status": status,
            "analysis_type": result.get("analysis_type") or "",
            "error": result.get("error") or "",
        })
    return {"counts": counts, "media": media}


def _infer_whatsapp_ticket_priority(title: str, description: str) -> str:
    text = f"{title}\n{description}".lower()
    if re.search(r"\b(critical|blocker|blocked|production down|urgent|asap|immediately|emergency|cannot work)\b", text):
        return "critical"
    if re.search(r"\b(high priority|important|today|tomorrow|deadline|broken|failing|can't|cannot)\b", text):
        return "high"
    if re.search(r"\b(low priority|when you can|no rush|nice to have|minor)\b", text):
        return "low"
    return "medium"


def _validate_whatsapp_ticket_quality(title: str, description: str, messages, enrichment: dict | None = None) -> dict:
    title = (title or "").strip()
    description = (description or "").strip()
    enrichment = enrichment or {}
    media_counts = (enrichment.get("counts") or {})
    issues = []
    warnings = []
    score = 100

    if len(title) < 12:
        issues.append("Title is too vague.")
        score -= 20
    if len(title) > 90:
        warnings.append("Title is long; keep it scannable.")
        score -= 5
    if len(description) < 180:
        issues.append("Description is too thin for a client-ready ticket.")
        score -= 25
    if "Source chat:" not in description:
        issues.append("Missing source chat context.")
        score -= 10
    if "Transcript:" not in description and "Client request:" not in description:
        issues.append("Missing transcript or client request section.")
        score -= 15
    if "Acceptance criteria" not in description:
        issues.append("Missing acceptance criteria.")
        score -= 15
    if "Questions / ambiguities" not in description:
        warnings.append("Questions / ambiguities section is missing.")
        score -= 5
    if messages and f"Messages included: {len(messages)}" not in description:
        warnings.append("Message count is not explicitly recorded.")
        score -= 5
    if int(media_counts.get("media") or 0) and "Attachments" not in description and "Media evidence" not in description:
        issues.append("Media is attached but not described in the ticket.")
        score -= 15
    if int(media_counts.get("missing") or 0):
        warnings.append(f"{media_counts.get('missing')} media file(s) were not cached locally.")
        score -= 5
    if int(media_counts.get("failed") or 0):
        warnings.append(f"{media_counts.get('failed')} media analysis attempt(s) failed.")
        score -= 5
    passed = score >= 75 and not issues
    return {
        "passed": passed,
        "score": max(0, min(100, score)),
        "issues": issues,
        "warnings": warnings,
        "metrics": {
            "title_chars": len(title),
            "description_chars": len(description),
            "message_count": len(messages or []),
            "media_count": int(media_counts.get("media") or 0),
            "media_analyzed_count": int(media_counts.get("analyzed") or 0),
            "media_missing_count": int(media_counts.get("missing") or 0),
            "media_failed_count": int(media_counts.get("failed") or 0),
        },
    }


def _whatsapp_ticket_quality_instructions(message_count: int, media_count: int) -> str:
    return f"""Quality bar before you answer:
- The ticket must be written for someone who has not seen the WhatsApp thread.
- Preserve the client's concrete request, names, dates, numbers, constraints, and expected outcome.
- Include a short "Client request" section.
- Include "Source chat:" and "Messages included: {message_count}" exactly once.
- Include "Acceptance criteria" with measurable bullets.
- Include "Questions / ambiguities" if anything is unclear; write "None identified" only if truly clear.
- If media is present ({media_count} item(s)), include "Media evidence" as a clean attachment list. Use human captions and voice/video transcriptions when available; do not mention OCR, bounding boxes, extraction status, or internal processing.
- Do not invent facts that are not in the messages."""


def _whatsapp_snapshot_title(messages, contact: str) -> str:
    """Choose a concise work request instead of blindly using the first message."""
    candidates: list[tuple[int, int, str, str]] = []
    request_terms = re.compile(
        r"\b(?:can you|could you|please|would like|need(?:s|ed)?|should|must|fix|change|modify|remove|add|delete|check|review|issue|error|broken|not working|doesn.t work|unable)\b",
        re.IGNORECASE,
    )
    acknowledgements = re.compile(
        r"^(?:ok(?:ay)?|thanks?|thank you|all good|will do|got it|yes|no|its working now|it.s working now)[.! ]*$",
        re.IGNORECASE,
    )
    for index, message in enumerate(messages or []):
        raw_body = _whatsapp_message_body(message).strip()
        body = re.sub(r"\s+", " ", raw_body).strip()
        if not body or body == "[message]" or acknowledgements.match(body):
            continue
        if re.fullmatch(r"https?://\S+", body, flags=re.IGNORECASE):
            continue
        score = len(request_terms.findall(body)) * 4
        if "?" in body:
            score += 2
        if 25 <= len(body) <= 240:
            score += 2
        if getattr(message, "media_type", None):
            score += 1
        candidates.append((score, index, body, raw_body))

    if not candidates or max(item[0] for item in candidates) < 4:
        start = _whatsapp_message_timestamp(messages[0]) if messages else ""
        end = _whatsapp_message_timestamp(messages[-1]) if messages else ""
        date_range = f" ({start} to {end})" if start and end and start != end else ""
        return f"Review WhatsApp work requests from {contact}{date_range}"[:90].rstrip()

    selected = max(candidates, key=lambda item: (item[0], item[1]))
    body = selected[2]
    numbered_headings = [
        re.sub(r"\s+", " ", heading).strip(" .:-")
        for heading in re.findall(r"(?m)^\s*\d+\.\s+([^\n]{4,80})\s*$", selected[3])
    ]
    if len(numbered_headings) >= 2:
        headings = numbered_headings[:3]
        body = (
            f"{headings[0]} and {headings[1]}"
            if len(headings) == 2
            else f"{headings[0]}, {headings[1]}, and {headings[2]}"
        )
    body = re.sub(r"^@[0-9]+[,:]?\s*", "", body).strip()
    body = re.sub(r"^(?:hi|hello|morning|afternoon|evening)\s+[^,.!?]+[,.!?]?\s*", "", body, flags=re.IGNORECASE)
    body = re.sub(
        r"^(?:can|could) you (?:please )?|^please |^i(?:'d| would) like to |^we(?:'ll| will)? need (?:it )?to ",
        "",
        body,
        flags=re.IGNORECASE,
    ).strip()
    if len(body) > 90:
        body = body[:87].rsplit(" ", 1)[0].rstrip(" ,.;:-") + "..."
    return (body[:1].upper() + body[1:]) or f"Review WhatsApp work requests from {contact}"


def _build_whatsapp_ticket_draft(messages) -> dict:
    count = len(messages)
    first = messages[0] if messages else None
    phone = (getattr(first, "jid_phone", None) or getattr(first, "sender_phone", None) or "WhatsApp").strip() if first else "WhatsApp"
    contact = next(
        (
            _whatsapp_message_sender(m)
            for m in messages
            if not getattr(m, "from_me", False) and _whatsapp_message_sender(m) != "Unknown"
        ),
        phone,
    )
    first_body = next(
        (
            re.sub(r"\s+", " ", _whatsapp_message_body(m)).strip()
            for m in messages
            if _whatsapp_message_body(m) and _whatsapp_message_body(m) != "[message]"
        ),
        "",
    )
    title = _whatsapp_snapshot_title(messages, contact)

    raw_lines = []
    transcript_lines = []
    attachment_lines = []
    media_count = 0
    for m in messages:
        sender = _whatsapp_message_sender(m)
        ts = _whatsapp_message_timestamp(m)
        body = _whatsapp_message_body(m)
        prefix = f"[{ts}] {sender}" if ts else sender
        raw_lines.append(f"{prefix}: {body}")
        transcript_lines.append(f"- {prefix}: {body}")
        if getattr(m, "media_type", None):
            media_count += 1
            filename = getattr(m, "media_filename", None) or getattr(m, "media_type", None) or "media"
            caption = _clean_whatsapp_caption_for_ticket(
                getattr(m, "caption", None) or "",
                keep_transcription=_is_whatsapp_voice_type(getattr(m, "media_type", "") or "", getattr(m, "media_mime_type", "") or "")
                or _is_whatsapp_video_type(getattr(m, "media_type", "") or "", getattr(m, "media_mime_type", "") or ""),
            )
            detail = f"- Message #{getattr(m, 'id', '')}: {filename}"
            if caption:
                detail += f" — {caption}"
            attachment_lines.append(detail)

    description_parts = [
        "WhatsApp conversation snapshot",
        "",
        f"Source chat: {contact} ({phone})",
        f"Messages included: {count}",
        "",
        "Client request:",
        first_body or "Review the WhatsApp transcript and attached media, then complete the requested work.",
        "",
        "Transcript:",
        *(transcript_lines or ["- No message text was available."]),
    ]
    if attachment_lines:
        description_parts.extend(["", "Media evidence:", *attachment_lines])
    description_parts.extend([
        "",
        "Acceptance criteria:",
        "- Confirm the request has been understood from the full WhatsApp context.",
        "- Use the transcript and media evidence when completing the work.",
        "- Flag missing information before marking the ticket complete.",
        "",
        "Questions / ambiguities:",
        "- Review required; no additional questions identified automatically.",
    ])

    description = "\n".join(description_parts).strip()
    priority = _infer_whatsapp_ticket_priority(title, description)
    complexity = infer_ticket_complexity(title, description, file_count=media_count)
    return {
        "title": title,
        "description": description,
        "priority": priority,
        "complexity": complexity,
        "raw_text": "\n".join(raw_lines).strip(),
    }


def _whatsapp_link_message_filter(identifiers: List[str]):
    """SQLAlchemy filter matching WhatsApp messages for a linked chat."""
    return or_(
        WhatsAppMessage.jid.in_(identifiers),
        WhatsAppMessage.jid_phone.in_(identifiers),
        WhatsAppMessage.sender_jid.in_(identifiers),
        WhatsAppMessage.sender_phone.in_(identifiers),
    )


def _whatsapp_unticketed_query(s, identifiers: List[str]):
    """Base query for messages not yet assigned to a ticket batch."""
    existing_ticket_message_ids = {
        row[0]
        for row in s.query(KanbanTicket.whatsapp_message_id)
        .filter(KanbanTicket.whatsapp_message_id.isnot(None))
        .all()
        if row[0]
    }
    query = s.query(WhatsAppMessage).filter(
        _whatsapp_link_message_filter(identifiers),
        WhatsAppMessage.snapshot_group.is_(None),
    )
    if existing_ticket_message_ids:
        query = query.filter(~WhatsAppMessage.id.in_(existing_ticket_message_ids))
    return query


def _whatsapp_last_ticketed_timestamp(s, identifiers: List[str]) -> Optional[int]:
    """Unix timestamp of the newest WhatsApp message already consumed into a ticket."""
    return s.query(func.max(WhatsAppMessage.whatsapp_timestamp)).filter(
        _whatsapp_link_message_filter(identifiers),
        WhatsAppMessage.snapshot_group.isnot(None),
    ).scalar()


def _whatsapp_snapshot_intake_stats(s, identifiers: List[str], scope: str, since_hours: int) -> dict:
    """Counts and timestamps to explain WhatsApp intake selection."""
    unticketed_query = _whatsapp_unticketed_query(s, identifiers)
    total_unticketed = unticketed_query.count()
    total_ticketed = s.query(WhatsAppMessage).filter(
        _whatsapp_link_message_filter(identifiers),
        WhatsAppMessage.snapshot_group.isnot(None),
    ).count()
    last_ticketed_at = _whatsapp_last_ticketed_timestamp(s, identifiers)
    stats = {
        "scope": scope,
        "since_hours": since_hours,
        "total_unticketed": total_unticketed,
        "total_ticketed": total_ticketed,
        "last_ticketed_at": last_ticketed_at,
        "older_unticketed_available": False,
    }
    if scope == "new_since_last_ticket" and last_ticketed_at:
        newer_count = unticketed_query.filter(
            WhatsAppMessage.whatsapp_timestamp > last_ticketed_at,
        ).count()
        stats["new_since_last_ticket_count"] = newer_count
        stats["older_unticketed_available"] = total_unticketed > newer_count
    elif scope == "new_since_last_ticket" and since_hours > 0:
        cutoff = int(datetime.now(timezone.utc).timestamp()) - (since_hours * 3600)
        recent_count = unticketed_query.filter(
            WhatsAppMessage.whatsapp_timestamp >= cutoff,
        ).count()
        stats["recent_window_count"] = recent_count
        stats["older_unticketed_available"] = total_unticketed > recent_count
    return stats


def _whatsapp_message_day(message) -> Optional[str]:
    ts = getattr(message, "whatsapp_timestamp", None)
    if ts:
        try:
            return datetime.fromtimestamp(int(ts), timezone.utc).date().isoformat()
        except Exception:
            pass
    created = getattr(message, "created_date", None)
    if created:
        try:
            return created.date().isoformat()
        except Exception:
            pass
    return None


def _latest_visible_whatsapp_message_days(messages, *, day_count: int = 2) -> list[str]:
    days: list[str] = []
    for message in messages:
        day = _whatsapp_message_day(message)
        if day and day not in days:
            days.append(day)
        if len(days) >= day_count:
            break
    return days


def _whatsapp_message_identifier_values(link) -> List[str]:
    raw_identifiers = [
        (getattr(link, "phone_jid", "") or "").strip(),
        (getattr(link, "phone_number", "") or "").strip(),
    ]
    identifiers = []
    for value in raw_identifiers:
        if not value:
            continue
        identifiers.append(value)
        bare_phone = value.split("@")[0].split(":")[0].strip()
        if bare_phone:
            identifiers.append(bare_phone)
            identifiers.append(f"{bare_phone}@s.whatsapp.net")
    return sorted({v for v in identifiers if v})


def _whatsapp_media_items(messages, enrichment: dict | None = None) -> List[dict]:
    enrichment_by_id = {
        int(row.get("message_id")): row
        for row in ((enrichment or {}).get("media") or [])
        if row.get("message_id") is not None
    }
    media_items = []
    for m in messages:
        if getattr(m, "media_type", None):
            enrich = enrichment_by_id.get(int(m.id)) or {}
            wa_key = (getattr(m, "message_id", None) or "").strip()
            preview_url = f"/api/tickets/whatsapp/relay-media/{int(m.id)}"
            if wa_key:
                preview_url += f"?wa_key={quote(wa_key, safe='')}"
            local_url = ""
            if getattr(m, "media_local_path", None):
                local_url = f"/api/tickets/whatsapp/media?path={quote(os.path.basename(m.media_local_path or ''), safe='')}"
            media_items.append({
                "message_id": m.id,
                "whatsapp_message_id": wa_key,
                "media_type": m.media_type,
                "media_mime_type": getattr(m, "media_mime_type", None) or "",
                "media_filename": m.media_filename or f"{m.media_type}",
                "media_path": preview_url,
                "download_url": preview_url,
                "local_preview_url": local_url,
                "analysis_status": enrich.get("analysis_status") or "",
                "analysis_type": enrich.get("analysis_type") or "",
                "analysis_error": enrich.get("error") or "",
                "preview_url": preview_url,
                "caption": _clean_whatsapp_caption_for_ticket(
                    getattr(m, "caption", None) or "",
                    keep_transcription=_is_whatsapp_voice_type(m.media_type or "", getattr(m, "media_mime_type", "") or "")
                    or _is_whatsapp_video_type(m.media_type or "", getattr(m, "media_mime_type", "") or ""),
                ),
                "sender": _whatsapp_message_sender(m),
                "timestamp": _whatsapp_message_timestamp(m),
            })
    return media_items


def _resolve_board_whatsapp_snapshot(
    s,
    board_id: int,
    link_id=None,
    limit: int = 500,
    message_ids: Optional[List[int]] = None,
    scope: str = "new_since_last_ticket",
    since_hours: int = 48,
    allow_empty: bool = False,
) -> dict:
    """Resolve a board's linked WhatsApp chat, unticketed messages, and target lane."""
    from distr.core.db import WhatsAppPhoneLink

    board = orm_get_by_id(s, KanbanBoard, board_id)
    if not board:
        raise HTTPException(404, "Board not found")

    link_query = s.query(WhatsAppPhoneLink).filter_by(board_id=board_id)
    if link_id:
        link_query = link_query.filter_by(id=link_id)
    link = link_query.order_by(WhatsAppPhoneLink.auto_snapshot.desc(), WhatsAppPhoneLink.id.asc()).first()
    if not link:
        raise HTTPException(404, "No WhatsApp link is configured for this board")

    identifiers = _whatsapp_message_identifier_values(link)
    if not identifiers:
        raise HTTPException(400, "The linked WhatsApp chat has no stored phone or JID")

    scope = (scope or "new_since_last_ticket").strip().lower()
    if scope not in ("new_since_last_ticket", "all_unticketed", "latest_week"):
        scope = "new_since_last_ticket"
    try:
        since_hours = max(0, min(int(since_hours or 48), 24 * 30))
    except Exception:
        since_hours = 48

    message_query = _whatsapp_unticketed_query(s, identifiers)
    intake_stats = _whatsapp_snapshot_intake_stats(s, identifiers, scope, since_hours)
    clean_message_ids = []
    for raw_id in message_ids or []:
        try:
            clean_message_ids.append(int(raw_id))
        except Exception:
            pass

    if clean_message_ids:
        messages = message_query.filter(WhatsAppMessage.id.in_(clean_message_ids)).order_by(
            WhatsAppMessage.whatsapp_timestamp.asc(),
            WhatsAppMessage.id.asc(),
        ).all()
        found_ids = {int(m.id) for m in messages}
        missing_ids = [mid for mid in clean_message_ids if mid not in found_ids]
        if missing_ids:
            raise HTTPException(409, f"Some reviewed WhatsApp messages are no longer available for ticketing: {missing_ids}")
    else:
        if scope == "new_since_last_ticket":
            last_ticketed_at = intake_stats.get("last_ticketed_at")
            if last_ticketed_at:
                message_query = message_query.filter(WhatsAppMessage.whatsapp_timestamp > last_ticketed_at)
            else:
                scope = "latest_week"
        messages_desc = message_query.order_by(
            WhatsAppMessage.whatsapp_timestamp.desc(),
            WhatsAppMessage.id.desc(),
        ).limit(limit).all()
        if scope == "latest_week":
            cutoff = int(datetime.now(timezone.utc).timestamp()) - (since_hours * 3600)
            messages_desc = [
                message for message in messages_desc
                if int(getattr(message, "whatsapp_timestamp", 0) or 0) >= cutoff
            ]
            intake_stats["scope"] = "latest_week"
            intake_stats["since_hours"] = since_hours
        messages = list(reversed(messages_desc))

    if not messages:
        if allow_empty:
            source_lane_name = (getattr(board, "agent_source_lane", None) or "").strip()
            if not source_lane_name:
                try:
                    from distr.core.utils import load_settings_from_db

                    source_lane_name = (load_settings_from_db().get("kanban_agent_source_lane") or "").strip()
                except Exception:
                    source_lane_name = ""
            lane = None
            if source_lane_name:
                lane = s.query(KanbanLane).filter_by(board_id=board_id, name=source_lane_name).first()
            if not lane:
                lane = s.query(KanbanLane).filter(
                    KanbanLane.board_id == board_id,
                    KanbanLane.name.ilike("%backlog%"),
                ).first()
            if not lane:
                lane = s.query(KanbanLane).filter_by(board_id=board_id).order_by(KanbanLane.position.asc()).first()
            empty_reason = "no_unticketed_messages"
            if intake_stats.get("total_unticketed", 0) > 0 and scope == "new_since_last_ticket":
                if intake_stats.get("last_ticketed_at"):
                    empty_reason = "no_new_messages_since_last_ticket"
                else:
                    empty_reason = "no_unticketed_in_recent_window"
            return {
                "board": board,
                "link": link,
                "messages": [],
                "lane": lane,
                "empty": True,
                "empty_reason": empty_reason,
                "intake_stats": intake_stats,
            }
        raise HTTPException(404, "No unticketed WhatsApp messages found for this board link")

    source_lane_name = (getattr(board, "agent_source_lane", None) or "").strip()
    if not source_lane_name:
        try:
            from distr.core.utils import load_settings_from_db

            source_lane_name = (load_settings_from_db().get("kanban_agent_source_lane") or "").strip()
        except Exception:
            source_lane_name = ""
    lane = None
    if source_lane_name:
        lane = s.query(KanbanLane).filter_by(board_id=board_id, name=source_lane_name).first()
    if not lane:
        lane = s.query(KanbanLane).filter(
            KanbanLane.board_id == board_id,
            KanbanLane.name.ilike("%backlog%"),
        ).first()
    if not lane:
        lane = s.query(KanbanLane).filter_by(board_id=board_id).order_by(KanbanLane.position.asc()).first()
    if not lane:
        raise HTTPException(400, "Board has no columns")

    return {
        "board": board,
        "link": link,
        "messages": messages,
        "lane": lane,
        "empty": False,
        "intake_stats": intake_stats,
    }


def _whatsapp_snapshot_directory(board: KanbanBoard, project: Optional[Project], ticket_id: int) -> Path:
    # Intake snapshots are Decisions-owned artifacts. Keep them outside the
    # linked repository and outside ~/development, even when a project folder
    # is available for the ticket.
    root = Path.home() / ".decisions" / "workspaces" / "boards" / str(board.id) / "intake"
    target = root / f"ticket-{int(ticket_id)}"
    target.mkdir(parents=True, exist_ok=True)
    return target


def _write_whatsapp_snapshot_files(
    board: KanbanBoard,
    project: Optional[Project],
    ticket: KanbanTicket,
    messages: list[WhatsAppMessage],
) -> list[dict[str, str]]:
    mod = kanban_mod()
    snap_dir_fn = getattr(mod, "_whatsapp_snapshot_directory", _whatsapp_snapshot_directory) if mod else _whatsapp_snapshot_directory
    target = snap_dir_fn(board, project, int(ticket.id))
    lines = [f"# {ticket.title}", "", f"WhatsApp snapshot for {board.name}.", ""]
    copied: list[dict[str, str]] = []
    for message in messages:
        sender = _whatsapp_message_sender(message)
        timestamp = _whatsapp_message_timestamp(message)
        content = str(message.text or message.caption or "").strip()
        lines.extend([f"## {timestamp} - {sender}", "", content or "(attachment)", ""])
        source = resolve_whatsapp_media_disk_path(message.media_local_path or "")
        if source and os.path.isfile(source):
            filename = Path(message.media_filename or source).name
            destination = target / filename
            if destination.exists():
                destination = target / f"{message.id}-{filename}"
            try:
                # Snapshot media normally lives on the same local volume.
                # A hard link is immediate, organised under the ticket, and
                # remains valid even if the relay cache entry is later removed.
                os.link(source, destination)
            except OSError:
                shutil.copy2(source, destination)
            copied.append({
                "filename": destination.name,
                "path": str(destination),
                "description": f"WhatsApp {message.media_type or 'attachment'}",
            })
            lines.extend([f"Attachment: {destination.name}", ""])
    transcript = target / "transcript.md"
    transcript.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return [{"filename": "transcript.md", "path": str(transcript), "description": "WhatsApp snapshot transcript"}, *copied]


def _ensure_whatsapp_snapshot_thread(
    *,
    board,
    ticket,
    lane,
    title: str,
    description: str,
    snapshot_group: str,
    thread_factory=None,
) -> dict:
    """Create the ticket's thread without turning a thread failure into snapshot failure."""
    workflow_id = int(getattr(board, "default_workflow_id", 0) or 0) or None
    if thread_factory is None:
        from distr.core.workflow.development_threads import ensure_development_thread

        thread_factory = ensure_development_thread
    try:
        chat_id = thread_factory(
            workflow_id=workflow_id,
            title=title,
            project_id=getattr(board, "default_project_id", None),
            ticket_id=int(ticket.id),
            # A snapshot prepares a draft. It must not create a user turn or
            # start the Development agent before the user reviews and sends it.
            starting_question=None,
            source_type="whatsapp_snapshot",
            source_ref=snapshot_group,
            board_key=f"decisions:{int(board.id)}",
            board_provider="local",
            board_ticket_key=str(ticket.id),
            board_ticket_title=title,
            board_ticket_lane=lane.name,
        )
        return {"chat_id": int(chat_id), "workflow_id": workflow_id, "thread_error": ""}
    except Exception as exc:
        logger.error(
            "WhatsApp snapshot ticket %s was created, but its Development thread failed: %s",
            getattr(ticket, "id", ""),
            exc,
            exc_info=True,
        )
        return {"chat_id": None, "workflow_id": workflow_id, "thread_error": str(exc)}


def _yaml_scalar(s: str) -> str:
    """YAML front-matter safe string (JSON double-quoted string is valid YAML 1.2)."""
    return json.dumps(s if s is not None else "", ensure_ascii=False)


def register_whatsapp_intake_routes(router: APIRouter) -> None:
    @router.get("/tickets/boards/{board_id}/whatsapp-links")
    async def get_whatsapp_links(board_id: int):
        """Get WhatsApp phone numbers linked to this board."""
        from distr.core.db import WhatsAppPhoneLink
        with get_session() as s:
            links = s.query(WhatsAppPhoneLink).filter_by(board_id=board_id).all()
            return JSONResponse([{
                "id": l.id,
                "board_id": l.board_id,
                "phone_jid": l.phone_jid,
                "phone_number": l.phone_number or "",
                "contact_name": l.contact_name or "",
                "auto_snapshot": l.auto_snapshot or False,
            } for l in links])

    @router.post("/tickets/boards/{board_id}/whatsapp-snapshot-ticket")
    def create_board_whatsapp_snapshot_ticket(board_id: int, payload: dict):
        """Create a board ticket from the unticketed messages in its linked WhatsApp chat."""
        link_id = payload.get("link_id")
        message_ids = payload.get("message_ids") if isinstance(payload.get("message_ids"), list) else None
        scope = payload.get("scope") or "new_since_last_ticket"
        try:
            limit = max(1, min(int(payload.get("limit") or 500), 500))
        except Exception:
            limit = 500
        try:
            since_hours = max(0, min(int(payload.get("since_hours") or 48), 24 * 30))
        except Exception:
            since_hours = 48

        with get_session() as s:
            snapshot = _resolve_board_whatsapp_snapshot(
                s,
                board_id,
                link_id=link_id,
                limit=limit,
                message_ids=message_ids,
                scope=scope,
                since_hours=since_hours,
            )
            board = snapshot["board"]
            link = snapshot["link"]
            messages = snapshot["messages"]
            lane = snapshot["lane"]
            requested_lane_id = payload.get("lane_id")
            if requested_lane_id:
                try:
                    requested_lane_id = int(requested_lane_id)
                except Exception:
                    requested_lane_id = None
                if requested_lane_id:
                    requested_lane = s.query(KanbanLane).filter_by(id=requested_lane_id, board_id=board.id).first()
                    if requested_lane:
                        lane = requested_lane

            # Snapshot creation must remain deterministic and responsive. Use
            # cached transcriptions when present, but never make the browser
            # wait for ffmpeg, remote STT, or a local Whisper model.
            enrichment = _ensure_whatsapp_messages_enriched(messages, transcribe_missing=False)
            draft = _build_whatsapp_ticket_draft(messages)
            media_count = len([m for m in messages if getattr(m, "media_type", None)])
            title = (payload.get("title") or draft.get("title") or "WhatsApp request").strip()
            description = (payload.get("description") or draft.get("description") or "").strip()
            priority = (payload.get("priority") or draft.get("priority") or _infer_whatsapp_ticket_priority(title, description)).strip()
            complexity = resolve_ticket_complexity(
                title,
                description,
                requested=payload.get("complexity") or draft.get("complexity"),
                file_count=media_count,
            )
            quality = _validate_whatsapp_ticket_quality(title, description, messages, enrichment)
            if not quality["passed"]:
                return JSONResponse({
                    "success": False,
                    "detail": "WhatsApp ticket draft does not meet intake quality standards.",
                    "quality": quality,
                }, status_code=422)
            max_pos = max([t.position for t in lane.tickets], default=-1)
            first_msg = messages[0]
            last_msg = messages[-1]
            source_contact = (
                link.contact_name
                or _whatsapp_message_sender(first_msg)
                or link.phone_number
                or link.phone_jid
                or "WhatsApp"
            )
            ticket = KanbanTicket(
                lane_id=lane.id,
                title=title,
                description=description,
                priority=priority,
                complexity=complexity,
                position=max_pos + 1,
                linked_workflow_id=None,
                linked_project_id=board.default_project_id,
                linked_snippet_id=board.default_snippet_id,
                linked_action_id=board.default_action_id,
                whatsapp_message_id=last_msg.id,
                whatsapp_message_wa_id=last_msg.message_id,
                source_provider="whatsapp",
                source_external_id=last_msg.message_id,
                source_thread_id=last_msg.jid or link.phone_jid or link.phone_number,
                source_contact=source_contact,
                source_label="WhatsApp",
            )
            s.add(ticket)
            s.flush()

            snapshot_group = _whatsapp_snapshot_group_for_ticket(board.id, ticket.id)
            project = s.get(Project, int(board.default_project_id)) if board.default_project_id else None
            snapshot_files = _write_whatsapp_snapshot_files(board, project, ticket, messages)
            for snapshot_file in snapshot_files:
                s.add(KanbanTicketFile(
                    ticket_id=ticket.id,
                    filename=snapshot_file["filename"],
                    file_path=snapshot_file["path"],
                    description=snapshot_file["description"],
                ))
            attached_count = len(snapshot_files)
            source_message_ids = []
            for msg in messages:
                source_message_ids.append(int(msg.id))
                msg.processed = True
                msg.processed_date = datetime.utcnow()
                msg.snapshot_group = snapshot_group
            s.add(KanbanTicketAuditEntry(
                ticket_id=ticket.id,
                execution_lane="whatsapp",
                status="created",
                final_verdict="passed" if quality["passed"] else "failed",
                summary=f"WhatsApp intake ticket created from {len(messages)} message(s).",
                details=json.dumps({
                    "source": "whatsapp",
                    "board_id": board.id,
                    "board_name": board.name,
                    "link_id": link.id,
                    "source_message_ids": source_message_ids,
                    "snapshot_group": snapshot_group,
                    "quality": quality,
                    "media_enrichment": enrichment,
                }, ensure_ascii=False),
            ))
            s.flush()
            _emit_ticket_channel_intake(
                ticket,
                board=board,
                channel="whatsapp",
                extra_payload={
                    "link_id": link.id,
                    "message_count": len(messages),
                    "source_message_ids": source_message_ids,
                },
            )
            # Commit the ticket and message batch before the lifecycle service
            # opens its own short transaction.
            s.commit()
            thread_result = _ensure_whatsapp_snapshot_thread(
                board=board,
                ticket=ticket,
                lane=lane,
                title=title,
                description=description,
                snapshot_group=snapshot_group,
            )
            chat_id = thread_result["chat_id"]
            if chat_id:
                from distr.core.incoming.media import register_thread_attachments

                register_thread_attachments(int(chat_id), [
                    {'name': item['filename'], 'path': item['path'],
                     'mime_type': mimetypes.guess_type(item['filename'])[0] or 'application/octet-stream'}
                    for item in snapshot_files
                ])
            try:
                from distr.core.kanban.whatsapp_work_lifecycle import record_ticket_created

                record_ticket_created(
                    ticket_id=int(ticket.id),
                    board_id=int(board.id),
                    project_id=board.default_project_id,
                    source_jid=last_msg.jid or link.phone_jid or "",
                    source_phone=last_msg.jid_phone or link.phone_number or "",
                    source_contact=source_contact,
                    message_ids=source_message_ids,
                )
            except Exception:
                logger.warning("Could not persist WhatsApp work lifecycle", exc_info=True)
            return JSONResponse({
                "success": True,
                "id": ticket.id,
                "lane_id": lane.id,
                "lane_name": lane.name,
                "board_id": board.id,
                "message_count": len(messages),
                "message_ids": source_message_ids,
                "file_count": attached_count,
                "contact_name": source_contact,
                "chat_id": chat_id,
                "development_url": f"/development/threads/{int(chat_id)}/" if chat_id else None,
                "thread_pending": chat_id is None,
                "thread_error": thread_result["thread_error"],
                "prepared_prompt": description,
                "attachments": [
                    _thread_draft_attachment_payload(
                        Path(item["path"]),
                        name=str(item.get("filename") or ""),
                    )
                    for item in snapshot_files
                    if Path(item["path"]).is_file()
                ],
                "quality": quality,
            })

    @router.post("/tickets/boards/{board_id}/whatsapp-snapshot-preview")
    def preview_board_whatsapp_snapshot_ticket(board_id: int, payload: dict):
        """Preview the unticketed WhatsApp messages that would become a board ticket."""
        link_id = payload.get("link_id")
        message_ids = payload.get("message_ids") if isinstance(payload.get("message_ids"), list) else None
        scope = payload.get("scope") or "new_since_last_ticket"
        try:
            limit = max(1, min(int(payload.get("limit") or 500), 500))
        except Exception:
            limit = 500
        try:
            since_hours = max(0, min(int(payload.get("since_hours") or 48), 24 * 30))
        except Exception:
            since_hours = 48

        with get_session() as s:
            snapshot = _resolve_board_whatsapp_snapshot(
                s,
                board_id,
                link_id=link_id,
                limit=limit,
                message_ids=message_ids,
                scope=scope,
                since_hours=since_hours,
                allow_empty=True,
            )
            board = snapshot["board"]
            link = snapshot["link"]
            messages = snapshot["messages"]
            lane = snapshot["lane"]
            intake_stats = snapshot.get("intake_stats") or {}
            if snapshot.get("empty"):
                return JSONResponse({
                    "success": True,
                    "empty": True,
                    "empty_reason": snapshot.get("empty_reason") or "no_unticketed_messages",
                    "board_id": board.id,
                    "board_name": board.name,
                    "lane_id": lane.id if lane else None,
                    "lane_name": lane.name if lane else "",
                    "link_id": link.id,
                    "contact_name": link.contact_name or link.phone_number or link.phone_jid or "WhatsApp",
                    "message_count": 0,
                    "message_ids": [],
                    "title": "",
                    "description": "",
                    "priority": "medium",
                    "complexity": "medium",
                    "media": [],
                    "quality": {"passed": False, "score": 0, "issues": [], "warnings": []},
                    "intake_stats": intake_stats,
                })
            enrichment = _ensure_whatsapp_messages_enriched(messages, transcribe_missing=False)
            draft = _build_whatsapp_ticket_draft(messages)
            quality = _validate_whatsapp_ticket_quality(
                draft.get("title") or "WhatsApp request",
                draft.get("description") or "",
                messages,
                enrichment,
            )
            s.flush()
            return JSONResponse({
                "success": True,
                "empty": False,
                "board_id": board.id,
                "board_name": board.name,
                "lane_id": lane.id,
                "lane_name": lane.name,
                "link_id": link.id,
                "contact_name": link.contact_name or link.phone_number or link.phone_jid or "WhatsApp",
                "message_count": len(messages),
                "message_ids": [m.id for m in messages],
                "title": draft.get("title") or "WhatsApp request",
                "description": draft.get("description") or "",
                "priority": draft.get("priority") or "medium",
                "complexity": normalize_ticket_complexity(draft.get("complexity") or "medium"),
                "media": _whatsapp_media_items(messages, enrichment),
                "media_enrichment": enrichment,
                "quality": quality,
                "raw_text": draft.get("raw_text") or "",
                "intake_stats": intake_stats,
            })

    @router.post("/tickets/boards/{board_id}/whatsapp-links")
    async def add_whatsapp_link(board_id: int, payload: dict):
        """Link a WhatsApp conversation to this board without moving other project links."""
        from distr.core.kanban.whatsapp_jid import upsert_whatsapp_phone_link
        from distr.core.incoming.project_links import sync_whatsapp_project_link
        from distr.core.tensology_client import TensologyApiError
        phone_jid = payload.get("phone_jid", "")
        if not isinstance(phone_jid, str) or not phone_jid.strip():
            raise HTTPException(400, "phone_jid is required")
        phone_jid = phone_jid.strip()
        with get_session() as s:
            if s.get(KanbanBoard, board_id) is None:
                raise HTTPException(404, "Board not found")
        try:
            synced = await asyncio.to_thread(sync_whatsapp_project_link, board_id, phone_jid)
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        except TensologyApiError as error:
            raise HTTPException(409 if error.status == 409 else 502, str(error)) from error
        with get_session() as s:
            if s.get(KanbanBoard, board_id) is None:
                raise HTTPException(409, "The board changed while syncing. Refresh before linking it.")
            link, created = upsert_whatsapp_phone_link(
                s,
                board_id=board_id,
                phone_jid=phone_jid,
                phone_number=payload.get("phone_number"),
                contact_name=payload.get("contact_name", ""),
                auto_snapshot=payload.get("auto_snapshot", False),
                move_board=True,
                board_scoped=True,
            )
            return JSONResponse({
                "success": True,
                "id": link.id,
                "created": created,
                "synced": synced,
                "message": "Linked" if created else "Updated existing link",
            })

    @router.delete("/tickets/boards/{board_id}/whatsapp-links/{link_id}")
    async def delete_whatsapp_link(board_id: int, link_id: int):
        """Unlink a WhatsApp phone number from this board."""
        from distr.core.db import WhatsAppPhoneLink
        from distr.core.incoming.project_links import sync_whatsapp_project_link
        from distr.core.tensology_client import TensologyApiError
        with get_session() as s:
            link = s.query(WhatsAppPhoneLink).filter_by(id=link_id, board_id=board_id).first()
            if not link:
                raise HTTPException(404, "Link not found")
            phone_jid = link.phone_jid
        try:
            synced = await asyncio.to_thread(sync_whatsapp_project_link, board_id, phone_jid, remove=True)
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        except TensologyApiError as error:
            raise HTTPException(409 if error.status == 409 else 502, str(error)) from error
        with get_session() as s:
            link = s.query(WhatsAppPhoneLink).filter_by(id=link_id, board_id=board_id).first()
            if not link:
                return JSONResponse({"success": True, "synced": synced})
            if link.phone_jid != phone_jid:
                raise HTTPException(409, "The conversation link changed. Refresh before removing it.")
            s.delete(link)
            return JSONResponse({"success": True, "synced": synced})

    @router.patch("/tickets/boards/{board_id}/whatsapp-links/{link_id}")
    async def update_whatsapp_link(board_id: int, link_id: int, payload: dict):
        """Update a WhatsApp link (e.g. toggle auto_snapshot)."""
        from distr.core.db import WhatsAppPhoneLink
        with get_session() as s:
            link = s.query(WhatsAppPhoneLink).filter_by(id=link_id, board_id=board_id).first()
            if not link:
                raise HTTPException(404, "Link not found")
            if "auto_snapshot" in payload:
                link.auto_snapshot = payload["auto_snapshot"]
            if "contact_name" in payload:
                link.contact_name = payload["contact_name"]
            return JSONResponse({"success": True})

    @router.get("/tickets/whatsapp/messages")
    async def get_whatsapp_messages(jid_phone: str = "", limit: int = 50, offset: int = 0, unprocessed_only: bool = False, sort: str = "asc"):
        """Get WhatsApp messages stored in the local database."""
        try:
            from PySide6.QtWidgets import QApplication
            _app = QApplication.instance()
            whatsapp_manager = getattr(_app, 'whatsapp_manager', None) if _app else None
            if not whatsapp_manager:
                return JSONResponse({"messages": [], "total": 0, "error": "WhatsApp not connected"})
            result = whatsapp_manager.get_stored_messages(
                jid_phone=jid_phone or None,
                limit=clamp_limit(limit, default=50),
                offset=clamp_offset(offset),
                unprocessed_only=unprocessed_only,
                sort=sort,
            )
            return JSONResponse(result)
        except Exception as e:
            logger.error(f"WhatsApp message query error: {e}")
            return JSONResponse({"messages": [], "total": 0, "error": str(e)})

    @router.post("/tickets/whatsapp/sync")
    async def sync_whatsapp_messages():
        """Sync messages from the relay server into the local DB."""
        try:
            from distr.core.kanban.whatsapp_relay_sync import sync_whatsapp_from_relay

            result = sync_whatsapp_from_relay(mark_processed=False)
            status = 500 if result.get("error") and not int(result.get("synced") or 0) else 200
            return JSONResponse(result, status_code=status)
        except Exception as e:
            logger.error(f"WhatsApp sync error: {e}")
            return JSONResponse({"synced": 0, "error": str(e)}, status_code=500)
    @router.get("/tickets/whatsapp/linked-board")
    async def get_whatsapp_linked_board(phone: str):
        """Return the board linked to this WhatsApp phone number, if any."""
        with get_session() as s:
            link = s.query(WhatsAppPhoneLink).filter(
                WhatsAppPhoneLink.phone_number == phone
            ).first()
            if link:
                board = s.query(KanbanBoard).filter(KanbanBoard.id == link.board_id).first()
                board_name = board.name if board else None
                return JSONResponse({"board_id": link.board_id, "board_name": board_name})
            return JSONResponse({"board_id": None, "board_name": None})



    @router.post("/tickets/whatsapp/compose-ticket")
    async def compose_whatsapp_ticket(request: Request):
        """Use the configured LLM to compose a detailed, actionable ticket from WhatsApp messages, voice transcriptions, and media."""
        body = await request.json()
        message_ids = body.get("message_ids", [])
        if not message_ids:
            return JSONResponse({"error": "No message IDs provided"}, status_code=400)

        with get_session() as s:
            messages = s.query(WhatsAppMessage).filter(
                WhatsAppMessage.id.in_(message_ids)
            ).order_by(WhatsAppMessage.whatsapp_timestamp.asc()).all()

            if not messages:
                return JSONResponse({"error": "No messages found"}, status_code=404)

            enrichment = _ensure_whatsapp_messages_enriched(messages)
            draft = _build_whatsapp_ticket_draft(messages)
            raw_text = draft["raw_text"]
            media_items = _whatsapp_media_items(messages, enrichment)
            s.flush()

        # Call the LLM to polish the deterministic draft. If this fails, the
        # modal still gets the draft immediately instead of blocking creation.
        try:
            from distr.core.utils import load_settings_from_db
            from distr.core.llm_factory import resolve_settings_keys, create_stream

            settings = load_settings_from_db()
            provider, model = resolve_settings_keys(settings)
            quality_instructions = _whatsapp_ticket_quality_instructions(len(messages), len(media_items))

            prompt = f"""You are a project manager writing a detailed, actionable ticket from WhatsApp messages, voice notes, and media.

Here are the messages and transcriptions:
---
{raw_text}
---

{quality_instructions}

Write a thorough ticket with:
1. TITLE: A clear, specific title (max 80 chars) that captures exactly what needs to happen
2. DESCRIPTION: A comprehensive, detailed description that:
   - States exactly what the user needs done — be explicit and specific
   - Weaves in every detail from voice transcriptions ([Transcription] sections) as if the user said it directly
   - Includes all names, dates, numbers, places, and specifics mentioned
   - Breaks down complex requests into numbered steps or bullet points
   - Notes media attachments as evidence linked to the relevant message or caption
   - Flags any ambiguity or missing info that should be clarified
   - Is written so someone who has NEVER seen these messages can pick up the work immediately
   - Do NOT just paraphrase — write full, complete sentences that explain the what, why, and how
   - Include context: who sent it, what they were responding to, what outcome they expect
   - Do NOT mention OCR, bounding boxes, extraction status, image processing, or internal analysis. Images are attachments; voice/video transcriptions are usable message text.

The description should be long enough that a developer or team member can start working without needing to read the original messages.

Respond in this exact format:
TITLE: [your title here]
DESCRIPTION: [your full description here]"""

            # Collect the full response from the stream
            full_response = ""
            for token in create_stream(provider, model, [
                {"role": "system", "content": "You are a project manager who writes thorough, actionable tickets from messages and voice notes. Be detailed and specific."},
                {"role": "user", "content": prompt}
            ], settings):
                full_response += token

            # Parse title and description from the response
            title = ""
            description = ""
            lines = full_response.strip().split("\n")
            in_desc = False
            for line in lines:
                if line.startswith("TITLE:"):
                    title = line[6:].strip()
                elif line.startswith("DESCRIPTION:"):
                    in_desc = True
                    description = line[12:].strip()
                elif in_desc:
                    description += "\n" + line

            if not title:
                # Fallback: use first line as title
                title = lines[0].strip() if lines else "WhatsApp Ticket"
                description = "\n".join(lines[1:]) if len(lines) > 1 else full_response
            priority = _infer_whatsapp_ticket_priority(title, description)
            complexity = infer_ticket_complexity(title, description, file_count=len(media_items))
            quality = _validate_whatsapp_ticket_quality(title, description, messages, enrichment)

            return JSONResponse({
                "title": title,
                "description": description,
                "priority": priority,
                "complexity": complexity,
                "media": media_items,
                "media_enrichment": enrichment,
                "quality": quality,
                "raw_text": raw_text,
                "success": True
            })
        except Exception as e:
            from distr.core.llm_errors import format_model_error

            compose_error = format_model_error(
                e,
                provider=provider if "provider" in locals() else "",
                model=model if "model" in locals() else "",
                operation="compose a WhatsApp ticket",
            )
            logger.error(f"LLM distill error: {compose_error}", exc_info=True)
            return JSONResponse({
                "title": draft["title"],
                "description": draft["description"],
                "priority": draft["priority"],
                "complexity": draft["complexity"],
                "media": media_items,
                "media_enrichment": enrichment if "enrichment" in locals() else {},
                "quality": _validate_whatsapp_ticket_quality(
                    draft["title"],
                    draft["description"],
                    messages if "messages" in locals() else [],
                    enrichment if "enrichment" in locals() else {},
                ),
                "raw_text": raw_text,
                "success": True,
                "fallback": True,
                "error": compose_error,
                "compose_error": compose_error,
            })
