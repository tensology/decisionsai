"""Provider usage status, context window estimation, and chat compaction helpers."""
from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect, UploadFile, File
from fastapi.responses import JSONResponse, FileResponse
from starlette.requests import ClientDisconnect, Request
from pydantic import BaseModel, ConfigDict, Field
from pathlib import Path
from typing import Optional, List, Dict, Any, Set, Iterable
from collections import defaultdict
import logging
import json
import re
import asyncio
import threading
import time
import urllib.parse
import urllib.request
from datetime import UTC, datetime

from distr.core.db import Chat
from distr.core.chat import ChatService, record_chat_audit_event
from distr.core.chat_sidebar import (
    chat_appearance, chat_skin, set_chat_oracle_background, set_chat_sidebar_rank,
    set_chat_skin, sidebar_state, validate_chat_skin, validate_oracle_background,
)
from distr.core.chat_agents import agent_identity
from distr.core.settings import load_settings_from_db
from distr.core.agent.service_factory import resolve_voice_to_display_name
from distr.core.agent.constants import normalize_voice_provider
from distr.core.agent.services.tts.registry import tts_registry
from distr.core.chat_title_auto import (
    TITLE_REFRESH_MESSAGE_INTERVAL,
    public_conversation_title,
    maybe_refresh_chat_title as _maybe_refresh_chat_title,
    _title_auto_meta,
)
from distr.core.planning.chats import is_plan_chat
from distr.core.workflow.development_threads import (
    development_scope_identity, development_thread_metadata, development_thread_receipt_identity, is_development_thread,
)
from distr.gui.web.security import (
    is_allowed_local_origin,
    websocket_has_valid_internal_token,
    rate_limiter,
    require_internal_token_dependency,
)
from distr.gui.web.routes.chat._runtime import (
    chat_attr,
    get_session,
    is_development_thread,
    load_settings_from_db,
    logger,
)
from distr.gui.web.routes.chat.timeline import (
    _append_row_messages,
    _chat_additional_context,
    _divider_message_from_row,
    _effective_context_messages,
    _row_chat_marker,
    _safe_json_obj,
)

_usage_status_cache: Dict[str, tuple[float, Dict[str, Any]]] = {}
_usage_status_lock = threading.Lock()
_USAGE_STATUS_TTL_SEC = 90.0


def _estimate_tokens(text: str) -> int:
    """Cheap context estimate for UI pressure. Avoids provider tokenizers on hot paths."""
    cleaned = " ".join(str(text or "").split())
    if not cleaned:
        return 0
    return max(1, int(len(cleaned) / 4))


def _context_window_for_model(provider: str, model_name: str) -> int:
    """Best-effort context window used for the header ring."""
    from distr.core.services.context_window import context_window_for_model

    return context_window_for_model(provider, model_name)


def _context_stats(messages: List[Dict[str, Any]], provider: str, model_name: str) -> Dict[str, Any]:
    token_estimate = sum(_estimate_tokens(m.get("content") or "") for m in messages)
    window = _context_window_for_model(provider, model_name)
    percent = min(100, round((token_estimate / max(window, 1)) * 100))
    if token_estimate > 0 and percent == 0:
        percent = 1
    return {
        "estimated_tokens": token_estimate,
        "context_window": window,
        "percent_used": percent,
        "message_count": len([m for m in messages if m.get("role") in {"user", "assistant"}]),
        "auto_compact_threshold": 75,
    }


def _cached_usage_status(cache_key: str, fetch_fn) -> Dict[str, Any]:
    now = time.time()
    with _usage_status_lock:
        cached = _usage_status_cache.get(cache_key)
        if cached and now - cached[0] < _USAGE_STATUS_TTL_SEC:
            return dict(cached[1])
    payload = fetch_fn()
    with _usage_status_lock:
        _usage_status_cache[cache_key] = (now, dict(payload))
    return payload


def _request_json(url: str, headers: Dict[str, str], timeout: float = 8.0) -> Dict[str, Any]:
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace")
    parsed = json.loads(raw or "{}")
    return parsed if isinstance(parsed, dict) else {}


def _elevenlabs_usage_status(settings: Dict[str, Any]) -> Dict[str, Any]:
    key = (settings.get("elevenlabs_key") or "").strip()
    if not key:
        return {"available": False, "provider": "elevenlabs", "error": "ElevenLabs API key is not configured."}

    def _fetch() -> Dict[str, Any]:
        try:
            data = _request_json(
                "https://api.elevenlabs.io/v1/user/subscription",
                {"xi-api-key": key},
            )
            used = int(data.get("character_count") or 0)
            limit = int(data.get("character_limit") or 0)
            remaining = max(limit - used, 0) if limit else None
            percent = round((used / limit) * 100) if limit else 0
            reset = data.get("next_character_count_reset_unix")
            return {
                "available": True,
                "provider": "elevenlabs",
                "label": "ElevenLabs",
                "used": used,
                "limit": limit,
                "remaining": remaining,
                "percent_used": max(0, min(100, percent)),
                "tier": data.get("tier") or "",
                "status": data.get("status") or "",
                "max_credit_limit_extension": data.get("max_credit_limit_extension"),
                "current_overage": data.get("current_overage") or {},
                "billing_period": data.get("billing_period") or "",
                "character_refresh_period": data.get("character_refresh_period") or "",
                "next_reset_unix": reset,
            }
        except Exception as exc:
            logger.debug("ElevenLabs usage status unavailable: %s", exc)
            return {"available": False, "provider": "elevenlabs", "error": "ElevenLabs usage unavailable."}

    return _cached_usage_status("elevenlabs", _fetch)


def _openai_usage_status(settings: Dict[str, Any]) -> Dict[str, Any]:
    key = (settings.get("openai_key") or "").strip()
    if not key:
        return {"available": False, "provider": "openai", "error": "OpenAI API key is not configured."}

    def _fetch() -> Dict[str, Any]:
        end = int(time.time())
        start_dt = datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        start = int(start_dt.timestamp())
        qs = urllib.parse.urlencode({"start_time": start, "end_time": end, "limit": 31})
        try:
            data = _request_json(
                f"https://api.openai.com/v1/organization/costs?{qs}",
                {"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            )
            total = 0.0
            currency = "usd"
            for bucket in data.get("data") or []:
                for result in bucket.get("results") or []:
                    amount = result.get("amount") or {}
                    try:
                        total += float(amount.get("value") or 0)
                    except (TypeError, ValueError):
                        pass
                    currency = amount.get("currency") or currency
            return {
                "available": True,
                "provider": "openai",
                "label": "OpenAI",
                "period_cost": round(total, 4),
                "currency": currency,
                "period_start_unix": start,
                "period_end_unix": end,
                "note": "Costs endpoint does not expose remaining balance/cap for every account.",
            }
        except Exception as exc:
            logger.debug("OpenAI usage status unavailable: %s", exc)
            return {"available": False, "provider": "openai", "error": "OpenAI billing usage unavailable for this key."}

    return _cached_usage_status("openai-costs", _fetch)


def _thread_rows_for_compaction(session, chat_id: int):
    from sqlalchemy import text

    thread_query = text("""
        WITH RECURSIVE chat_thread AS (
            SELECT id, parent_id, input, response, created_date, modified_date, is_hidden, additional_context
            FROM chats
            WHERE id = :root_id
            UNION ALL
            SELECT c.id, c.parent_id, c.input, c.response, c.created_date, c.modified_date, c.is_hidden, c.additional_context
            FROM chats c
            INNER JOIN chat_thread ct ON c.parent_id = ct.id
        )
        SELECT * FROM chat_thread ORDER BY created_date ASC
    """)
    return session.execute(thread_query, {"root_id": chat_id}).fetchall()


def _messages_from_rows(rows) -> List[Dict[str, Any]]:
    messages: List[Dict[str, Any]] = []
    for row in rows:
        _append_row_messages(messages, row)
    return messages


def _fallback_compact_summary(messages: List[Dict[str, Any]]) -> str:
    if not messages:
        return "No prior conversation content."
    first = messages[:4]
    last = messages[-8:]
    lines = [
        "Conversation checkpoint:",
        f"- Compacted {len(messages)} visible message(s).",
    ]
    if first:
        lines.append("- Opening context:")
        for msg in first:
            lines.append(f"  - {msg.get('role')}: {str(msg.get('content') or '').strip()[:240]}")
    if last:
        lines.append("- Most recent context:")
        for msg in last:
            lines.append(f"  - {msg.get('role')}: {str(msg.get('content') or '').strip()[:320]}")
    return "\n".join(lines)


def _summarize_chat_with_model(
    messages: List[Dict[str, Any]],
    *,
    provider: str,
    model_name: str,
    settings: dict,
) -> tuple[str, str]:
    transcript = []
    for msg in messages[-80:]:
        role = msg.get("role") or "message"
        content = str(msg.get("content") or "").strip()
        if content:
            transcript.append(f"{role.upper()}: {content}")
    transcript_text = "\n\n".join(transcript)
    if not transcript_text:
        return "No prior conversation content.", "empty"
    try:
        import litellm
        from distr.core.workflow.planning import _litellm_model

        response = litellm.completion(
            model=_litellm_model((provider or "").strip().lower(), model_name or "", settings),
            messages=[
                {
                    "role": "system",
                    "content": (
                        "Create a compact checkpoint for an AI chat. Preserve user goals, "
                        "decisions, constraints, unresolved work, current settings, and any "
                        "facts the next agent turn needs. Do not add filler."
                    ),
                },
                {"role": "user", "content": transcript_text[:120_000]},
            ],
            max_tokens=1800,
            temperature=0.2,
        )
        summary = (response.choices[0].message.content or "").strip()
        if summary:
            return summary, "llm"
    except Exception:
        logger.warning("Chat compaction LLM summary failed; using fallback", exc_info=True)
    return _fallback_compact_summary(messages), "fallback"


def _chat_header_stats_payload(
    *,
    root_chat: Chat,
    messages: List[Dict[str, Any]],
    provider: str,
    model_name: str,
) -> Dict[str, Any]:
    additional_context = _chat_additional_context(root_chat.additional_context)
    compact_checkpoint = additional_context.get("compact_checkpoint")
    context_stats = _context_stats(
        _effective_context_messages(messages, compact_checkpoint),
        provider,
        model_name,
    )
    title_auto = _title_auto_meta(additional_context)
    return {
        "title": public_conversation_title(root_chat.title),
        "context_stats": context_stats,
        "compact_checkpoint": compact_checkpoint,
        "title_auto": {
            "manual": bool(title_auto.get("manual")),
            "last_refresh_message_count": int(title_auto.get("last_refresh_message_count") or 0),
            "interval": TITLE_REFRESH_MESSAGE_INTERVAL,
        },
    }

