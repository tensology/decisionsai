"""Lightweight automatic chat title refresh from recent conversation."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import text

from distr.core.db import Chat, get_session
from distr.core.settings import load_settings_from_db

logger = logging.getLogger(__name__)

TITLE_REFRESH_MESSAGE_INTERVAL = 2
TITLE_CONTEXT_MESSAGE_COUNT = 5

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.IGNORECASE | re.DOTALL)
_TRIVIAL_ACKS = {
    "ok",
    "okay",
    "yes",
    "yep",
    "yeah",
    "no",
    "nope",
    "sure",
    "thanks",
    "thank you",
    "continue",
    "go",
    "go ahead",
    "done",
    "hi",
    "hello",
    "hey",
}
_LEADING_FILLER_RE = re.compile(
    r"^(?:[-•*]+\s*)?(?:(?:yeah|yep|well|so|um|uh|hey|hi|okay|ok|i mean|like)\b[\s,.:;-]*)+",
    re.IGNORECASE,
)
_PREFERRED_OLLAMA_TITLE_MODELS = (
    "llama3.2",
    "llama3.2:latest",
    "qwen3:0.6b",
    "qwen2.5:0.5b",
    "qwen4",
    "gemma4",
    "deepseek-v4.1-flash",
    "deepseek-v4-flash",
    "glm-5.3-flash",
    "minimax-m3.1-flash",
)
_EMBED_MODEL_TOKENS = ("embed", "bge-", "e5-", "rerank")

_ollama_tags_cache: Tuple[float, Optional[set[str]]] = (0.0, None)
_OLLAMA_TAGS_TTL_SECONDS = 60.0


def public_conversation_title(title: Optional[str]) -> str:
    title = (title or "").strip()
    return "New conversation" if title in ("", "New Chat", "New Conversation") else title


def _chat_additional_context(raw: Optional[str]) -> Dict[str, Any]:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _title_auto_meta(additional_context: Dict[str, Any]) -> Dict[str, Any]:
    raw = additional_context.get("title_auto")
    return raw if isinstance(raw, dict) else {}


def _conversation_messages(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [m for m in messages if m.get("role") in {"user", "assistant"}]


def _thread_rows(session, chat_id: int):
    thread_query = text(
        """
        WITH RECURSIVE chat_thread AS (
            SELECT id, parent_id, input, response, created_date, modified_date, is_hidden, additional_context
            FROM chats
            WHERE id = :root_id
            UNION ALL
            SELECT c.id, c.parent_id, c.input, c.response, c.created_date, c.modified_date, c.is_hidden, c.additional_context
            FROM chats c
            INNER JOIN chat_thread ct ON c.parent_id = ct.id
        )
        SELECT * FROM chat_thread ORDER BY id ASC
        """
    )
    return session.execute(thread_query, {"root_id": chat_id}).fetchall()


def _append_row_messages(messages: List[Dict[str, Any]], row: Any) -> None:
    if getattr(row, "is_hidden", False):
        return
    if row.input:
        messages.append({"role": "user", "content": row.input})
    if row.response:
        messages.append({"role": "assistant", "content": row.response})


def _messages_from_rows(rows) -> List[Dict[str, Any]]:
    messages: List[Dict[str, Any]] = []
    for row in rows:
        _append_row_messages(messages, row)
    return messages


def _load_chat_messages(session, chat_id: int) -> List[Dict[str, Any]]:
    rows = _thread_rows(session, chat_id)
    return _messages_from_rows(rows)


def _fallback_chat_title(messages: List[Dict[str, Any]]) -> str:
    user_messages = [
        str(msg.get("content") or "").strip()
        for msg in _conversation_messages(messages)
        if msg.get("role") == "user" and str(msg.get("content") or "").strip()
    ]
    if not user_messages:
        return "New conversation"

    chosen = ""
    for candidate in reversed(user_messages):
        first_line = candidate.split("\n", 1)[0].strip()
        normalized = re.sub(r"[^a-z0-9\s]", "", first_line.lower()).strip()
        if normalized and normalized not in _TRIVIAL_ACKS:
            chosen = first_line
            break
    if not chosen:
        chosen = user_messages[-1].split("\n", 1)[0].strip()

    cleaned = _LEADING_FILLER_RE.sub("", chosen).strip()
    if len(cleaned) >= 6:
        chosen = cleaned
    if len(chosen) > 60:
        return chosen[:57].rstrip() + "..."
    return chosen or "New conversation"


def _ollama_installed_models(settings: dict) -> set[str]:
    """Return model names available on the configured Ollama host (cached)."""
    global _ollama_tags_cache
    now = time.time()
    cached_at, cached = _ollama_tags_cache
    if cached is not None and now - cached_at < _OLLAMA_TAGS_TTL_SECONDS:
        return cached

    models: set[str] = set()
    base = (settings.get("ollama_url") or "http://localhost:11434/").strip().rstrip("/")
    if not base:
        _ollama_tags_cache = (now, models)
        return models

    try:
        import requests

        response = requests.get(f"{base}/api/tags", timeout=2)
        if response.ok:
            for item in response.json().get("models", []) or []:
                name = str(item.get("name") or "").strip()
                if name:
                    models.add(name)
                    models.add(name.split(":", 1)[0])
    except Exception:
        logger.debug("Ollama tag lookup failed for chat titles", exc_info=True)

    _ollama_tags_cache = (now, models)
    return models


def _lightweight_title_models(settings: dict) -> List[tuple[str, str]]:
    """Prefer fast configured cloud models across all providers, then installed Ollama."""
    from distr.core.agent.constants import DEFAULT_MODELS

    models: List[tuple[str, str]] = []

    if settings.get("openai_enabled") and (settings.get("openai_key") or "").strip():
        models.append(("openai", "gpt-6.1-luna"))
    if settings.get("groq_enabled") and (settings.get("groq_key") or "").strip():
        groq_model = (settings.get("groq_model") or "").strip() or DEFAULT_MODELS.get("groq", "qwen/qwen3.8-27b")
        models.append(("groq", groq_model))
    if settings.get("gemini_enabled") and (settings.get("gemini_key") or "").strip():
        gem_model = (settings.get("gemini_model") or "").strip() or DEFAULT_MODELS.get("gemini", "gemini-3.8-flash")
        models.append(("gemini", gem_model))
    if settings.get("openrouter_enabled") and (settings.get("openrouter_key") or "").strip():
        or_model = (settings.get("openrouter_model") or "").strip() or DEFAULT_MODELS.get(
            "openrouter", "deepseek/deepseek-v4.1-flash-1214"
        )
        models.append(("openrouter", or_model))
    if settings.get("anthropic_enabled") and (settings.get("anthropic_key") or "").strip():
        ant_model = (settings.get("anthropic_model") or "").strip() or DEFAULT_MODELS.get(
            "anthropic", "claude-sonnet-5-5"
        )
        models.append(("anthropic", ant_model))

    ollama_url = (settings.get("ollama_url") or "http://localhost:11434/").strip()
    if ollama_url:
        installed = _ollama_installed_models(settings)
        picked_ollama = None
        for candidate in _PREFERRED_OLLAMA_TITLE_MODELS:
            base_name = candidate.split(":", 1)[0]
            if candidate in installed or base_name in installed:
                picked_ollama = base_name
                break
        if picked_ollama is None and installed:
            for candidate in sorted(installed):
                lower = candidate.lower()
                if ":" in candidate or any(tok in lower for tok in _EMBED_MODEL_TOKENS):
                    continue
                picked_ollama = candidate
                break
        if picked_ollama:
            models.append(("ollama", picked_ollama))

    return models


def _clean_title(raw: str) -> str:
    text_value = _THINK_BLOCK_RE.sub("", raw or "")
    title = text_value.strip().split("\n", 1)[0].strip()
    title = re.sub(r"^[-•*]+\s*", "", title).strip().strip("\"'`*")
    for prefix in ("Title:", "title:", "Chat title:", "Short title:", "Topic:", "Subject:"):
        if title.lower().startswith(prefix.lower()):
            title = title[len(prefix) :].strip()
            break
    title = re.sub(r"^[-•*]+\s*", "", title).strip().strip("\"'`*")
    title = " ".join(title.split())
    if title.endswith("."):
        title = title[:-1].strip()
    return title[:80]


def _title_model_request_kwargs(provider: str, model_name: str, settings: dict) -> dict[str, Any]:
    """Build exact litellm model string + auth/base kwargs for each provider."""
    from distr.core.workflow.planning import _litellm_model

    key_map = {
        "openai": "openai_key",
        "groq": "groq_key",
        "gemini": "gemini_key",
        "openrouter": "openrouter_key",
        "anthropic": "anthropic_key",
    }
    if provider == "gemini":
        litellm_model = model_name if model_name.startswith("gemini/") else f"gemini/{model_name}"
    elif provider == "openrouter":
        litellm_model = model_name if model_name.startswith("openrouter/") else f"openrouter/{model_name}"
    elif provider == "groq":
        litellm_model = model_name if model_name.startswith("groq/") else f"groq/{model_name}"
    else:
        litellm_model = _litellm_model(provider, model_name, settings)

    kwargs: dict[str, Any] = {"model": litellm_model}
    key_field = key_map.get(provider)
    if key_field:
        api_key = (settings.get(key_field) or "").strip()
        if api_key:
            kwargs["api_key"] = api_key
    elif provider == "ollama":
        ollama_url = (settings.get("ollama_url") or "http://localhost:11434").strip().rstrip("/")
        if ollama_url:
            kwargs["api_base"] = ollama_url
    return kwargs


def suggest_chat_title(
    messages: List[Dict[str, Any]],
    *,
    settings: dict,
    return_source: bool = False,
):
    """Suggest a concise, topic-accurate title from the latest turns."""
    recent = _conversation_messages(messages)[-TITLE_CONTEXT_MESSAGE_COUNT:]
    transcript = []
    for msg in recent:
        role = msg.get("role") or "message"
        content = str(msg.get("content") or "").strip()
        if content:
            transcript.append(f"{role.upper()}: {content[:500]}")
    transcript_text = "\n".join(transcript)
    if not transcript_text:
        return ("New conversation", "fallback") if return_source else "New conversation"

    try:
        from distr.core.litellm_utils import litellm_completion

        for provider, model_name in _lightweight_title_models(settings):
            try:
                call_kwargs = _title_model_request_kwargs(provider, model_name, settings)
                response = litellm_completion(
                    messages=[
                        {
                            "role": "system",
                            "content": (
                                "Write a concise, natural topic title (3 to 5 words maximum) summarizing what this "
                                "conversation is currently about. Always reflect the latest active topic if "
                                "the subject has shifted from earlier messages. Never exceed 5 words, and never "
                                "copy raw conversational filler, profanity, or truncated sentences verbatim. "
                                "Output ONLY the title: no quotes, no leading bullets or hyphens, no trailing punctuation."
                            ),
                        },
                        {"role": "user", "content": transcript_text},
                    ],
                    max_tokens=512,
                    temperature=0.2,
                    timeout=12,
                    **call_kwargs,
                )
                title = _clean_title((response.choices[0].message.content or "").strip())
                if title:
                    return (title, "llm") if return_source else title
            except Exception:
                logger.debug(
                    "Lightweight title model failed (%s/%s)",
                    provider,
                    model_name,
                    exc_info=True,
                )
                continue
    except Exception:
        logger.warning("Chat title suggestion failed; using fallback", exc_info=True)
    fallback = _fallback_chat_title(messages)
    return (fallback, "fallback") if return_source else fallback


def maybe_refresh_chat_title(
    session,
    root_chat: Chat,
    messages: List[Dict[str, Any]],
    *,
    settings: Optional[dict] = None,
    force: bool = False,
) -> Optional[str]:
    """Update the chat title when enough new turns have accumulated."""
    settings = settings or load_settings_from_db()
    try:
        params = json.loads(getattr(root_chat, "params", None) or "{}")
    except (TypeError, ValueError):
        params = {}
    development = params.get("development") if isinstance(params.get("development"), dict) else {}
    ticket_id = development.get("ticket_id")
    if ticket_id is not None:
        from distr.core.db.kanban import KanbanTicket
        from distr.core.workflow.development_threads import synchronize_linked_ticket_title

        ticket = session.get(KanbanTicket, int(ticket_id))
        if ticket is not None:
            previous_title = root_chat.title
            canonical_title = synchronize_linked_ticket_title(session, ticket)
            session.commit()
            return canonical_title if canonical_title != previous_title else None
    additional_context = _chat_additional_context(root_chat.additional_context)
    title_auto = _title_auto_meta(additional_context)
    if title_auto.get("manual"):
        return None

    conversation = _conversation_messages(messages)
    message_count = len(conversation)
    last_refresh = int(title_auto.get("last_refresh_message_count") or 0)
    last_source = str(title_auto.get("source") or "")
    retry_fallback = last_source == "fallback" and message_count > last_refresh
    if not force and not retry_fallback and message_count - last_refresh < TITLE_REFRESH_MESSAGE_INTERVAL:
        return None
    if (message_count < 2 or conversation[-1].get("role") != "assistant") and not force:
        return None

    new_title = suggest_chat_title(messages, settings=settings)
    if not new_title:
        return None
    used_source = "llm" if _lightweight_title_models(settings) else "fallback"

    session.flush()
    session.refresh(root_chat, attribute_names=["additional_context"])
    additional_context = _chat_additional_context(root_chat.additional_context)
    title_auto = _title_auto_meta(additional_context)
    if title_auto.get("manual") or int(title_auto.get("last_refresh_message_count") or 0) > message_count:
        return None
    root_chat.title = new_title
    title_auto = {
        "manual": False,
        "last_refresh_message_count": message_count,
        "source": used_source,
        "updated_at": datetime.utcnow().isoformat(),
    }
    additional_context["title_auto"] = title_auto
    root_chat.additional_context = json.dumps(additional_context, ensure_ascii=False, default=str)
    root_chat.modified_date = datetime.utcnow()
    session.commit()
    return new_title


def maybe_refresh_chat_title_for_chat_id(chat_id: int, *, force: bool = False) -> Optional[str]:
    """Load a chat (walking to its root if a child ID was passed) and refresh its title if due."""
    settings = load_settings_from_db()
    with get_session() as session:
        chat = session.query(Chat).filter(Chat.id == chat_id).first()
        if not chat:
            return None
        root_chat = chat
        visited: set[int] = {int(root_chat.id)}
        while root_chat.parent_id is not None and int(root_chat.parent_id) not in visited:
            parent = session.query(Chat).filter(Chat.id == root_chat.parent_id).first()
            if not parent:
                break
            root_chat = parent
            visited.add(int(root_chat.id))
        messages = _load_chat_messages(session, int(root_chat.id))
        return maybe_refresh_chat_title(
            session,
            root_chat,
            messages,
            settings=settings,
            force=force,
        )


def schedule_chat_title_refresh(chat_id: int, *, force: bool = False, emit_update: bool = False) -> None:
    """Fire-and-forget title refresh so voice turns stay responsive."""

    def _run() -> None:
        try:
            new_title = maybe_refresh_chat_title_for_chat_id(chat_id, force=force)
            if new_title and emit_update:
                try:
                    from distr.core.signals import signal_manager

                    signal_manager.emit_chat_updated(chat_id)
                except Exception:
                    logger.debug("Could not emit chat_updated after title refresh", exc_info=True)
        except Exception:
            logger.debug("Background chat title refresh failed for chat %s", chat_id, exc_info=True)

    threading.Thread(
        target=_run,
        daemon=True,
        name=f"chat-title-{chat_id}",
    ).start()
