"""Bidirectional context and transcript bridge between Hayley's active chat and Basejump Live.

Responsibilities:
1. Context IN (Hayley -> Basejump Live):
   Resolve the active conversational agent chat (skipping Development threads), read the
   active persona/voice identity (for example Hayley Williams), compact checkpoint summary,
   and recent conversation turns, and format a bounded, secret-redacted context suffix for
   Basejump Live's ``system_instruction``.
2. Memory OUT (Basejump Live -> Hayley's brain):
   Buffer each live turn (user utterance + executed/blocked/interrupted actuator actions +
   on-screen prompt/caption reply) and persist completed turns atomically into the active
   ``chats`` thread so both the web chat transcript and the main conversational LLM
   (``llm_service._messages``) retain full continuity.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import json
import logging
import threading
from typing import Any, Optional

logger = logging.getLogger(__name__)

_SECRET_ARG_KEYS = frozenset(
    {"password", "secret", "token", "api_key", "apikey", "authorization", "cookie", "passcode", "pin"}
)


def _redact_clean(text: Any, *, limit: int = 360) -> str:
    raw = " ".join(str(text or "").split())
    if not raw:
        return ""
    try:
        from distr.core.chat_turns import redact_text

        return str(redact_text(raw, limit=limit) or "").strip()
    except Exception:
        if len(raw) <= limit:
            return raw
        return raw[: max(1, limit - 3)].rstrip() + "..."


def resolve_active_agent_chat_id(explicit_chat_id: Optional[int] = None) -> Optional[int]:
    """Return the root non-Development conversational chat ID currently owned by the assistant."""
    from distr.core.chat import ChatService, _thread_root_chat_id
    from distr.core.db import Chat, get_session
    from distr.core.workflow.development_threads import is_development_thread

    if explicit_chat_id is not None:
        try:
            cid = int(explicit_chat_id)
        except (TypeError, ValueError):
            cid = 0
        if cid > 0:
            try:
                with get_session() as session:
                    root_id = _thread_root_chat_id(session, cid)
                    root = session.get(Chat, root_id)
                    if root is not None and not is_development_thread(session, root):
                        return int(root.id)
            except Exception:
                logger.debug("Could not resolve explicit live chat_id=%s", explicit_chat_id, exc_info=True)

    try:
        current_id = ChatService.get_current_chat_id()
        if current_id:
            with get_session() as session:
                root_id = _thread_root_chat_id(session, int(current_id))
                root = session.get(Chat, root_id)
                if root is not None and not is_development_thread(session, root):
                    return int(root.id)
    except Exception:
        logger.debug("ChatService.get_current_chat_id lookup failed", exc_info=True)

    try:
        from distr.core.chat_agents import primary_agent

        with get_session() as session:
            prim = primary_agent(session)
            if prim is not None and getattr(prim, "main_chat_id", None):
                root = session.get(Chat, int(prim.main_chat_id))
                if root is not None and not getattr(root, "is_archived", False) and not is_development_thread(session, root):
                    return int(root.id)
    except Exception:
        logger.debug("Primary agent fallback chat lookup failed", exc_info=True)

    return None


def _resolve_agent_persona(session: Any, root_chat: Any) -> tuple[str, str, str]:
    """Return ``(display_name, role_summary, memory_snippet)`` for ``root_chat``."""
    agent_name = ""
    agent_role = ""
    memory_snippet = ""
    agent_id: Optional[int] = None

    try:
        from distr.core.chat_agents import agent_identity

        ident = agent_identity(session, int(root_chat.id)) or {}
        agent_name = str(ident.get("agent_name") or "").strip()
        agent_role = str(ident.get("agent_role") or "").strip()
        raw_aid = ident.get("agent_id")
        if raw_aid is not None:
            agent_id = int(raw_aid)
    except Exception:
        pass

    voice_display_name = ""
    try:
        from distr.core.agent.service_factory import resolve_voice_to_display_name
        from distr.core.settings import load_settings_from_db

        cfg = load_settings_from_db() or {}
        vp = str(getattr(root_chat, "voice_provider", None) or cfg.get("tts_provider") or "").strip()
        vm = str(getattr(root_chat, "voice_model", None) or "").strip()
        if vp or vm:
            voice_display_name = str(resolve_voice_to_display_name(vp, vm, cfg) or "").strip()
    except Exception:
        voice_display_name = ""

    if voice_display_name and (not agent_name or agent_name.lower() in {"oracle", "avatar", "assistant", "heart"}):
        display_name = voice_display_name
    else:
        display_name = agent_name or voice_display_name or "Assistant"

    if agent_id is not None:
        try:
            from distr.core.memory.files import agent_memory_snippet

            memory_snippet = str(agent_memory_snippet(agent_id) or "").strip()
        except Exception:
            memory_snippet = ""

    return display_name, agent_role, memory_snippet


def build_live_chat_context_block(
    chat_id: Optional[int] = None,
    *,
    max_turns: int = 8,
    max_chars: int = 2400,
) -> str:
    """Build a bounded context block from the active conversational agent chat."""
    root_id = resolve_active_agent_chat_id(chat_id)
    if not root_id:
        return ""

    from distr.core.chat import ChatService, get_compact_checkpoint_prompt
    from distr.core.db import Chat, get_session

    try:
        with get_session() as session:
            root = session.get(Chat, int(root_id))
            if root is None:
                return ""
            display_name, role_text, mem_text = _resolve_agent_persona(session, root)
            chat_title = _redact_clean(getattr(root, "title", "") or "", limit=90)
    except Exception:
        logger.debug("Could not load root chat %s for live context", root_id, exc_info=True)
        return ""

    try:
        checkpoint = _redact_clean(get_compact_checkpoint_prompt(int(root_id)), limit=520)
    except Exception:
        checkpoint = ""

    try:
        raw_history = ChatService.get_chat_history(int(root_id)) or []
    except Exception:
        raw_history = []

    visible_msgs = [
        m
        for m in raw_history
        if isinstance(m, Mapping)
        and str(m.get("role") or "") in ("user", "assistant")
        and str(m.get("content") or "").strip()
    ]
    recent_msgs = visible_msgs[-max(1, int(max_turns)) :] if max_turns > 0 else []

    header_lines = [
        "SHARED AGENT BRAIN & CONVERSATION CONTEXT:",
        (
            f"You are operating Basejump Live as the real-time screen eyes-and-hands of {display_name} "
            f"(active conversation #{root_id}"
            + (f", '{chat_title}'" if chat_title else "")
            + ")."
        ),
        (
            f"Use this recent context to resolve references (tabs, apps, files, tickets, or topics just discussed), "
            f"and stay concise. Everything you say and act on is synced back into {display_name}'s memory."
        ),
    ]
    if role_text and role_text.lower() != "i am the all seeing oracle.":
        header_lines.append(f"Persona note: {_redact_clean(role_text, limit=260)}")
    if mem_text:
        header_lines.append(f"Durable memory: {_redact_clean(mem_text, limit=320)}")
    if checkpoint:
        header_lines.append(f"Prior summary: {checkpoint}")

    turn_lines: list[str] = []
    for msg in recent_msgs:
        role = "User" if str(msg.get("role")) == "user" else display_name
        cleaned = _redact_clean(msg.get("content"), limit=280)
        if cleaned:
            turn_lines.append(f"- {role}: {cleaned}")

    block_parts = ["\n".join(header_lines)]
    if turn_lines:
        block_parts.append("Recent conversation turns (oldest to newest):\n" + "\n".join(turn_lines))
    full_block = "\n".join(block_parts).strip()

    if max_chars > 0 and len(full_block) > max_chars:
        # Trim oldest turn lines first while keeping the header + newest turns intact.
        while turn_lines and len("\n".join([block_parts[0], "Recent conversation turns (oldest to newest):\n" + "\n".join(turn_lines)])) > max_chars:
            turn_lines.pop(0)
        if turn_lines:
            full_block = "\n".join(
                [block_parts[0], "Recent conversation turns (oldest to newest):\n" + "\n".join(turn_lines)]
            )
        else:
            full_block = block_parts[0][: max(1, max_chars - 3)].rstrip() + "..."
    return full_block


def summarize_live_tool_action(
    tool_name: str,
    args: Optional[Mapping[str, Any]] = None,
    result: Optional[Mapping[str, Any]] = None,
    *,
    status: str = "executed",
    reason: str = "",
) -> str:
    """Format a safe, compact 1-line summary of one Basejump Live tool action."""
    tool = str(tool_name or "unknown").strip().lower()
    raw_args = dict(args) if isinstance(args, Mapping) else {}
    res = dict(result) if isinstance(result, Mapping) else {}

    target_desc = ""
    if tool == "act":
        lines = raw_args.get("lines")
        if isinstance(lines, Sequence) and not isinstance(lines, (str, bytes)):
            safe_lines: list[str] = []
            for ln in list(lines)[:4]:
                s = str(ln or "").strip()
                if s.lower().startswith("type "):
                    safe_lines.append(f"type ({max(0, len(s) - 5)} chars)")
                else:
                    safe_lines.append(_redact_clean(s, limit=60))
            target_desc = "; ".join(x for x in safe_lines if x)
    elif tool == "type_text":
        txt = str(raw_args.get("text") or "")
        target_desc = f"{len(txt)} chars"
    elif tool == "press_keys":
        target_desc = _redact_clean(raw_args.get("keys") or "", limit=40)
    elif tool == "select_browser_tab":
        tab_name = _redact_clean(raw_args.get("name") or raw_args.get("match") or "", limit=60)
        browser = _redact_clean(raw_args.get("browser") or "", limit=30)
        target_desc = f"{tab_name!r}" + (f" in {browser}" if browser else "")
    elif tool == "annotate_screen":
        kind = _redact_clean(raw_args.get("kind") or "annotation", limit=24)
        tgt = _redact_clean(raw_args.get("target") or "", limit=50)
        lbl = _redact_clean(raw_args.get("text") or "", limit=50)
        parts = [p for p in (kind, f"->{tgt!r}" if tgt else "", f"({lbl!r})" if lbl else "") if p]
        target_desc = " ".join(parts)
    elif tool == "check":
        target_desc = _redact_clean(raw_args.get("question") or "", limit=70)
    else:
        for k in ("target", "name", "process_name", "executable", "direction", "annotation_id"):
            if k in _SECRET_ARG_KEYS:
                continue
            val = raw_args.get(k)
            if val is not None and str(val).strip():
                target_desc = _redact_clean(val, limit=60)
                break

    call_head = f"{tool}({target_desc})" if target_desc else tool

    if status == "interrupted":
        why = _redact_clean(reason or "user_interrupt", limit=48)
        return f"{call_head} -> interrupted ({why})"
    if status == "blocked":
        why = _redact_clean(reason or res.get("error") or res.get("reason") or "blocked", limit=60)
        return f"{call_head} -> blocked ({why})"

    ok = bool(res.get("ok", True))
    if not ok:
        err = _redact_clean(res.get("error") or res.get("reason") or "failed", limit=80)
        return f"{call_head} -> failed ({err})"
    if tool == "check" and res.get("answer"):
        ans = _redact_clean(res.get("answer"), limit=24)
        det = _redact_clean(res.get("detail") or "", limit=70)
        return f"{call_head} -> {ans}" + (f" ({det})" if det else "")
    if tool in ("annotate_screen", "clear_annotations"):
        return f"{call_head} -> shown" if tool == "annotate_screen" else f"{call_head} -> cleared"
    if res.get("goal_verified") is True and res.get("state_changed") is True:
        return f"{call_head} -> verified"
    if res.get("verification") == "selected_tab_readback":
        return f"{call_head} -> verified"
    if "state_changed" in res and not bool(res.get("state_changed")) and tool not in ("find", "wait"):
        return f"{call_head} -> state unchanged"
    return f"{call_head} -> ok"


class LiveTurnMemoryBuffer:
    """Thread-safe accumulator for one Basejump Live interaction turn."""

    def __init__(self, *, provider: str = "", model: str = "") -> None:
        self._lock = threading.Lock()
        self.provider = str(provider or "").strip()
        self.model = str(model or "").strip()
        self._user_segments: list[str] = []
        self._actions: list[str] = []
        self._completed_model_segments: list[str] = []
        self._active_model_buffer: str = ""
        self._active_transcript_id: str = ""

    def configure(self, *, provider: str = "", model: str = "") -> None:
        with self._lock:
            self.provider = str(provider or "").strip()
            self.model = str(model or "").strip()
            self._reset_unlocked()

    def _reset_unlocked(self) -> None:
        self._user_segments.clear()
        self._actions.clear()
        self._completed_model_segments.clear()
        self._active_model_buffer = ""
        self._active_transcript_id = ""

    def _has_assistant_activity_unlocked(self) -> bool:
        return bool(
            self._actions
            or self._completed_model_segments
            or self._active_model_buffer.strip()
        )

    def _finalize_active_model_segment_unlocked(self) -> None:
        cleaned = " ".join(self._active_model_buffer.split()).strip()
        if cleaned:
            if not self._completed_model_segments or self._completed_model_segments[-1] != cleaned:
                self._completed_model_segments.append(cleaned)
        self._active_model_buffer = ""
        self._active_transcript_id = ""

    def note_user_final(self, text: str) -> Optional[dict[str, Any]]:
        """Record a finalized user speech segment; flushes any prior answered turn first."""
        cleaned = " ".join(str(text or "").split()).strip()
        if not cleaned:
            return None
        flushed: Optional[dict[str, Any]] = None
        with self._lock:
            if self._has_assistant_activity_unlocked():
                flushed = self._flush_unlocked(reason="next_user_turn")
            if not self._user_segments or self._user_segments[-1] != cleaned:
                self._user_segments.append(cleaned)
        return flushed

    def note_action(self, summary: str) -> None:
        cleaned = " ".join(str(summary or "").split()).strip()
        if not cleaned:
            return
        with self._lock:
            self._finalize_active_model_segment_unlocked()
            self._actions.append(cleaned)

    def note_model_transcript(
        self,
        text: str,
        *,
        final: bool = False,
        transcript_id: str = "",
    ) -> None:
        raw = str(text or "")
        tid = str(transcript_id or "")
        if not raw and not final:
            return
        with self._lock:
            if tid and self._active_transcript_id and tid != self._active_transcript_id:
                self._finalize_active_model_segment_unlocked()
            if tid:
                self._active_transcript_id = tid
            if final and raw.strip():
                self._active_model_buffer = raw
                self._finalize_active_model_segment_unlocked()
            else:
                self._active_model_buffer = self._active_model_buffer + raw
                if final:
                    self._finalize_active_model_segment_unlocked()

    def _flush_unlocked(self, *, reason: str) -> Optional[dict[str, Any]]:
        self._finalize_active_model_segment_unlocked()
        user_text = " ".join(self._user_segments).strip()
        caption_text = " ".join(self._completed_model_segments).strip()
        actions = list(self._actions)
        self._reset_unlocked()

        if not user_text and not caption_text and not actions:
            return None

        if not user_text:
            user_text = "[Basejump Live screen request]"

        action_note = f"[Basejump Live actions: {'; '.join(actions)}]" if actions else ""
        if caption_text and action_note:
            assistant_text = f"{caption_text}\n\n{action_note}"
        elif caption_text:
            assistant_text = caption_text
        elif action_note:
            assistant_text = action_note
        else:
            assistant_text = f"[Basejump Live turn ended ({reason}) with no spoken or caption reply.]"

        return {
            "user_text": user_text,
            "assistant_text": assistant_text,
            "caption_text": caption_text,
            "actions": actions,
            "reason": reason,
            "provider": self.provider,
            "model": self.model,
        }

    def flush(self, *, reason: str = "turn_complete") -> Optional[dict[str, Any]]:
        with self._lock:
            return self._flush_unlocked(reason=reason)


def persist_live_turn_to_chat(
    turn: Mapping[str, Any],
    *,
    chat_id: Optional[int] = None,
) -> Optional[dict[str, Any]]:
    """Atomically append a completed Basejump Live turn to the active conversational chat."""
    if not isinstance(turn, Mapping):
        return None
    user_text = str(turn.get("user_text") or "").strip()
    assistant_text = str(turn.get("assistant_text") or "").strip()
    if not user_text and not assistant_text:
        return None
    root_id = resolve_active_agent_chat_id(chat_id)
    if not root_id:
        return None

    from distr.core.chat import record_chat_audit_event
    from distr.core.db import Chat, get_session

    metadata = {
        "source_platform": "base_jump_live",
        "live_provider": str(turn.get("provider") or ""),
        "live_model": str(turn.get("model") or ""),
        "live_actions": list(turn.get("actions") or ()),
        "flush_reason": str(turn.get("reason") or "turn_complete"),
    }
    now = datetime.now(timezone.utc)
    row_id: Optional[int] = None

    with get_session() as session:
        if session.get_bind().dialect.name == "sqlite":
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        root = session.get(Chat, int(root_id))
        if root is None:
            return None

        has_children = (
            session.query(Chat.id)
            .filter(Chat.parent_id == int(root_id))
            .limit(1)
            .scalar()
            is not None
        )
        if not (root.input or "").strip() and not (root.response or "").strip() and root.parent_id is None and not has_children:
            root.input = user_text
            root.response = assistant_text
            root.is_new = False
            root.modified_date = now
            try:
                existing_params = json.loads(root.params or "{}")
                if not isinstance(existing_params, dict):
                    existing_params = {}
            except Exception:
                existing_params = {}
            root.params = json.dumps({**existing_params, **metadata}, ensure_ascii=False)
            session.commit()
            row_id = int(root.id)
        else:
            child = Chat(
                parent_id=int(root_id),
                title=user_text.split("\n")[0][:50],
                input=user_text,
                response=assistant_text,
                params=json.dumps(metadata, ensure_ascii=False),
                provider=root.provider,
                model_name=root.model_name,
                voice_provider=root.voice_provider,
                voice_model=root.voice_model,
                is_hidden=False,
                created_date=now,
                modified_date=now,
            )
            session.add(child)
            root.modified_date = now
            session.commit()
            row_id = int(child.id) if child.id is not None else None

    if row_id is not None:
        try:
            from distr.core.chat_turns import begin_synthesis, complete_turn, ensure_turn_started
            from distr.core.orchestrator_user_text import prepare_spoken_user_text

            ensure_turn_started(int(root_id), int(row_id))
            begin_synthesis(int(root_id), int(row_id))
            complete_turn(
                int(root_id),
                turn_id=int(row_id),
                display_text=assistant_text,
                speech_text=prepare_spoken_user_text(str(turn.get("caption_text") or assistant_text)),
            )
        except Exception:
            logger.debug("Could not mirror Basejump Live turn to durable chat_turns", exc_info=True)

        for role_name, content_val in (("user", user_text), ("assistant", assistant_text)):
            try:
                record_chat_audit_event(
                    chat_id=int(root_id),
                    chat_row_id=int(row_id),
                    role=role_name,
                    content=content_val,
                    source_platform="base_jump_live",
                )
            except Exception:
                logger.debug("Could not record Basejump Live audit event", exc_info=True)

    return {
        "chat_id": int(root_id),
        "chat_row_id": row_id,
        "user_text": user_text,
        "assistant_text": assistant_text,
        "caption_text": str(turn.get("caption_text") or ""),
        "actions": list(turn.get("actions") or ()),
    }
