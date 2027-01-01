"""Multi-agent chat: agent roster, primary/orchestrator, group threads, agent-to-agent.

Group threads are ordinary root ``chats`` rows with ``chat_group_members`` rows.
Each message is a child row: the owner's messages use ``input``; agent messages use
``response`` with ``params.group_speaker`` naming the agent.

Agents in groups and agent-to-agent exchanges run on each agent's own configured
provider/model through the provider API (llm_factory.create_stream). No fallbacks:
if an agent's model cannot run there, that agent reports the error.
Several agents generate at once (one thread each); the live desktop runtime keeps
running its loaded agent independently.
"""
from __future__ import annotations
import json
import logging
import queue
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from typing import Any, Callable, Iterable, Optional
from sqlalchemy.exc import OperationalError
from distr.core.db import (AgentConversation, Chat, ChatAgent, ChatAgentPrefs, ChatGroupMember,
                           PrimaryChatAgent, get_session)
from distr.core.db.time import utc_now_naive
from distr.core.skin_migration import migrate_selected_oracle
logger = logging.getLogger(__name__)
MAX_AGENT_REPLIES = 6      # agent replies per user message (loop guard)
MAX_DEPTH = 3              # delegation hops per user message
MAX_PER_AGENT = 2          # replies by one agent per user message
MAX_GROUP_TOOL_ROUNDS = 3  # bounded tool rounds per streamed agent reply
MAX_MESSAGE_CHARS = 6_000
MAX_TRANSCRIPT_CHARS = 36_000
MAX_TOOL_RESULT_CHARS = 8_000
_BROADCAST_MENTION_RE = re.compile(r"(?<![\w.])@(?:all|everyone|team)(?![\w])", re.IGNORECASE)
_FENCED_CODE_RE = re.compile(r"```[\s\S]*?```")
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_TOOL_TAG_RE = re.compile(r"\[\[TOOL:[a-z0-9_]+(?:\s*\{[\s\S]*?\})?\s*\]\]", re.IGNORECASE)
AGENT_REPLY_TIMEOUT_SECS = 120.0
TURN_BUDGET_SECS = 300.0
HISTORY_LIMIT = 40         # transcript rows sent to the model
_DB_WRITE_LOCK = threading.RLock()
_DIRECT_THREAD_LOCK = threading.Lock()
_STREAM_CTX = threading.local()
Emit = Callable[[dict], None]
class GroupError(ValueError):
    pass
def _owner(default: str) -> str:
    from distr.core.agent.owner_identity import owner_label
    return owner_label(default)
def _owner_who() -> str:
    name = _owner("")
    return f"{name} (the user)" if name else "the user"
def _prefs(session) -> dict[int, ChatAgentPrefs]:
    return {p.agent_id: p for p in session.query(ChatAgentPrefs).all()}
def _effective_order(agent: ChatAgent, prefs: dict) -> int:
    pref = prefs.get(agent.id)
    return int(pref.sort_order) if pref is not None else 10_000 + int(agent.id)
def next_sort_order(session) -> int:
    prefs = _prefs(session)
    agents = session.query(ChatAgent).all()
    orders = [_effective_order(a, prefs) for a in agents if a.id is not None]
    return (max(orders) + 1) if orders else 0
def ordered_agents(session) -> list[ChatAgent]:
    prefs = _prefs(session)
    agents = session.query(ChatAgent).all()
    chat_ids = [int(a.main_chat_id) for a in agents if a.main_chat_id is not None]
    live_chats: set[int] = set()
    if chat_ids:
        live_chats = {
            int(row[0])
            for row in session.query(Chat.id)
            .filter(Chat.id.in_(chat_ids), Chat.is_archived == False)  # noqa: E712
            .all()
        }
    active = [
        a for a in agents
        if a.main_chat_id is None or int(a.main_chat_id) in live_chats
    ]
    return sorted(active, key=lambda a: (_effective_order(a, prefs), a.id))
def primary_agent_id(session) -> Optional[int]:
    row = session.get(PrimaryChatAgent, 1)
    return int(row.agent_id) if row else None
def orchestrator_id(session) -> Optional[int]:
    """Use the loaded agent, or the starred agent when no agent is loaded."""
    from distr.core.chat_agents import appearance_owner
    from distr.core.db import Settings
    owner, _ = appearance_owner(session, session.query(Settings).first())
    return int(owner.id) if owner else primary_agent_id(session)
def agent_payload(agent: ChatAgent, *, primary_id=None, orch_id=None, order=None) -> dict:
    skin = migrate_selected_oracle(agent.skin_name) if agent.skin_name else agent.skin_name
    return {"id": agent.id, "name": agent.name, "role": agent.role or "", "skin_name": skin,
            "provider": agent.provider, "model_name": agent.model_name,
            "voice_provider": agent.voice_provider, "voice_model": agent.voice_model,
            "main_chat_id": agent.main_chat_id, "is_primary": agent.id == primary_id,
            "is_orchestrator": agent.id == orch_id, "sort_order": order}
def list_agents() -> list[dict]:
    with get_session() as session:
        prefs = _prefs(session)
        pid, oid = primary_agent_id(session), orchestrator_id(session)
        return [agent_payload(a, primary_id=pid, orch_id=oid, order=_effective_order(a, prefs))
                for a in ordered_agents(session)]
def reorder_agents(agent_ids: Iterable[int]) -> list[dict]:
    ids = [int(i) for i in agent_ids]
    with get_session() as session:
        known = {a.id for a in session.query(ChatAgent).all()}
        if len(set(ids)) != len(ids) or not set(ids) <= known:
            raise GroupError("Unknown or duplicate agent in order.")
        rest = [a.id for a in ordered_agents(session) if a.id not in set(ids)]
        prefs = _prefs(session)
        for index, agent_id in enumerate(ids + rest):
            pref = prefs.get(agent_id)
            if pref is None:
                session.add(ChatAgentPrefs(agent_id=agent_id, sort_order=index))
            else:
                pref.sort_order = index
        session.commit()
    return list_agents()
def set_primary(agent_id: int) -> dict:
    """Make this agent primary and persist its main conversation so restarts restore it."""
    from distr.core.chat_agents import primary_agent_payload
    from distr.core.settings import load_settings_from_db, save_settings_to_db
    with get_session() as session:
        agent = session.get(ChatAgent, int(agent_id))
        if not agent:
            raise GroupError("Agent not found.")
        if not agent.main_chat_id:
            raise GroupError("This agent has no conversation to load.")
        row = session.get(PrimaryChatAgent, 1)
        if row is None:
            session.add(PrimaryChatAgent(id=1, agent_id=agent.id))
        else:
            row.agent_id = agent.id
        session.commit()
        payload = primary_agent_payload(agent)
        main_chat_id = int(agent.main_chat_id)
        skin_name = payload.get("skin_name")
    try:
        settings = load_settings_from_db()
        settings["agent_current_chat_id"] = main_chat_id
        settings["last_chat_id"] = main_chat_id
        if skin_name:
            settings["selected_oracle"] = skin_name
        save_settings_to_db(settings)
    except Exception as exc:
        logger.warning("set_primary: could not persist settings for agent %s: %s", agent_id, exc)

    return payload


def update_agent(agent_id: int, *, name: Optional[str] = None, role: Optional[str] = None) -> dict:
    from distr.core.chat_agents import validate_agent_profile

    with get_session() as session:
        agent = session.get(ChatAgent, int(agent_id))
        if not agent:
            raise GroupError("Agent not found.")
        new_name, new_role = validate_agent_profile(agent.name if name is None else name,
                                                    agent.role if role is None else role)
        agent.name, agent.role = new_name, new_role
        session.commit()
    return next(a for a in list_agents() if a["id"] == int(agent_id))


def delete_agent(agent_id: int) -> dict:
    """Really delete an agent: its conversations, group seats, prefs and private memory.

    If the agent is currently primary and another agent exists, promotes the next
    remaining agent to primary before deleting so the user is never trapped.
    """
    from distr.core.chat import cleanup_chat_dependencies, remove_chat_transcript_audit_events

    agent_id = int(agent_id)
    promoted_agent_id = None
    promoted_chat_id = None
    with get_session() as session:
        agent = session.get(ChatAgent, agent_id)
        if not agent:
            raise GroupError("Agent not found.")
        if primary_agent_id(session) == agent_id:
            fallback = (
                session.query(ChatAgent)
                .outerjoin(ChatAgentPrefs, ChatAgentPrefs.agent_id == ChatAgent.id)
                .filter(ChatAgent.id != agent_id)
                .order_by(ChatAgentPrefs.sort_order.asc().nullslast(), ChatAgent.id.asc())
                .first()
            )
            if fallback is None:
                raise GroupError("Cannot delete the last remaining agent.")
            row = session.get(PrimaryChatAgent, 1)
            if row is not None:
                row.agent_id = fallback.id
            else:
                session.add(PrimaryChatAgent(id=1, agent_id=fallback.id))
            promoted_agent_id = int(fallback.id)
            promoted_chat_id = int(fallback.main_chat_id) if fallback.main_chat_id else None
            session.flush()
        chat_ids = {row.chat_id for row in session.query(AgentConversation).filter(AgentConversation.agent_id == agent_id)}
        if agent.main_chat_id:
            chat_ids.add(agent.main_chat_id)
        deleted = []
        for chat_id in sorted(chat_ids):
            chat = session.get(Chat, chat_id)
            if chat is None:
                continue
            cleanup_chat_dependencies(session, chat_id, delete_owned_ticket=True, delete_owned_workflows=True)
            session.delete(chat)
            deleted.append(chat_id)
        session.query(AgentConversation).filter(AgentConversation.agent_id == agent_id).delete(synchronize_session=False)
        affected_group_ids = {
            row.chat_id
            for row in session.query(ChatGroupMember).filter(ChatGroupMember.agent_id == agent_id).all()
        }
        session.query(ChatGroupMember).filter(ChatGroupMember.agent_id == agent_id).delete(synchronize_session=False)
        session.flush()
        for gid in sorted(affected_group_ids):
            remaining = (
                session.query(ChatGroupMember)
                .filter(ChatGroupMember.chat_id == gid)
                .count()
            )
            if remaining == 0:
                orphan_group = session.get(Chat, gid)
                if orphan_group is not None:
                    cleanup_chat_dependencies(session, gid, delete_owned_ticket=True, delete_owned_workflows=True)
                    session.delete(orphan_group)
                    deleted.append(gid)
        session.query(ChatAgentPrefs).filter(ChatAgentPrefs.agent_id == agent_id).delete(synchronize_session=False)
        session.flush()
        session.delete(session.get(ChatAgent, agent_id))
        session.commit()
    for chat_id in deleted:
        try:
            remove_chat_transcript_audit_events(chat_id)
        except Exception:
            logger.debug("transcript audit cleanup failed", exc_info=True)
    try:
        from distr.core.memory.files import delete_agent_memory
        from distr.core.orchestrator_memory import delete_agent_memories

        delete_agent_memory(agent_id)
        delete_agent_memories(agent_id)
    except Exception:
        logger.warning("Agent %s memory cleanup failed", agent_id, exc_info=True)
    if promoted_chat_id is not None:
        try:
            from distr.core.settings import load_settings_from_db, save_settings_to_db

            current_settings = load_settings_from_db() or {}
            updates = {}
            if current_settings.get("agent_current_chat_id") in deleted:
                updates["agent_current_chat_id"] = promoted_chat_id
            if current_settings.get("last_chat_id") in deleted:
                updates["last_chat_id"] = promoted_chat_id
            if updates:
                save_settings_to_db(updates)
        except Exception:
            logger.debug("Could not update active chat pointers after deleting primary agent", exc_info=True)
    return {
        "deleted_agent_id": agent_id,
        "deleted_chat_ids": deleted,
        "promoted_agent_id": promoted_agent_id,
        "promoted_chat_id": promoted_chat_id,
    }


def peer_summary(agent_id: int) -> str:
    with get_session() as session:
        oid = orchestrator_id(session)
        lines = []
        for agent in ordered_agents(session):
            if agent.id == agent_id:
                continue
            role = (agent.role or "").strip().splitlines()[0][:120] if (agent.role or "").strip() else ""
            tag = " (orchestrator)" if agent.id == oid else ""
            lines.append(f"- {agent.name}{tag}" + (f": {role}" if role else ""))
        return "\n".join(lines)


def group_summary(agent_id: int) -> str:
    """Compact list of active non-archived group threads this agent belongs to."""
    with get_session() as session:
        member_rows = (
            session.query(ChatGroupMember.chat_id)
            .filter(ChatGroupMember.agent_id == int(agent_id))
            .all()
        )
        chat_ids = sorted({int(r.chat_id) for r in member_rows})
        lines = []
        for cid in chat_ids:
            chat = session.get(Chat, cid)
            if not chat or chat.is_archived:
                continue
            meta = _params(chat).get("group") or {}
            if meta.get("kind") == "agents":
                continue
            members = _member_agents(session, cid)
            if not members:
                continue
            names = ", ".join(a.name for a in members)
            title = (chat.title or f"Group #{cid}").strip()
            lines.append(f"- Group #{cid} ({title}): {names}")
        return "\n".join(lines)


def resolve_agent(target: Any, *, exclude: Optional[int] = None) -> Optional[ChatAgent]:
    """Find an agent by id, full name, or unambiguous first name (case-insensitive)."""
    with get_session() as session:
        agents = [a for a in ordered_agents(session) if a.id != exclude]
        session.expunge_all()
    raw = str(target or "").strip().lstrip("@")
    if raw.isdigit():
        return next((a for a in agents if a.id == int(raw)), None)
    low = raw.lower()
    exact = [a for a in agents if a.name.lower() == low]
    if exact:
        return exact[0]
    first = [a for a in agents if a.name.lower().split()[0] == low or a.name.lower().startswith(low)]
    return first[0] if len(first) == 1 else None


# ---------------------------------------------------------------------------
# Group threads
# ---------------------------------------------------------------------------

def _params(chat) -> dict:
    try:
        value = json.loads(chat.params or "{}")
        return value if isinstance(value, dict) else {}
    except (TypeError, ValueError):
        return {}


def is_group_chat(session, chat_id: int) -> bool:
    return session.query(ChatGroupMember).filter(ChatGroupMember.chat_id == int(chat_id)).first() is not None


def group_chat_ids(session) -> set[int]:
    return {row.chat_id for row in session.query(ChatGroupMember.chat_id).distinct()}


def _member_agents(session, chat_id: int) -> list[ChatAgent]:
    rows = (session.query(ChatAgent).join(ChatGroupMember, ChatGroupMember.agent_id == ChatAgent.id)
            .filter(ChatGroupMember.chat_id == int(chat_id))
            .order_by(ChatGroupMember.position, ChatAgent.id).all())
    return rows


def _group_payload(session, root: Chat) -> dict:
    pid, oid = primary_agent_id(session), orchestrator_id(session)
    members = [agent_payload(a, primary_id=pid, orch_id=oid) for a in _member_agents(session, root.id)]
    meta = _params(root).get("group") or {}
    last = (session.query(Chat).filter(Chat.parent_id == root.id, Chat.is_hidden.is_(False))
            .order_by(Chat.id.desc()).first())
    preview = ((last.response or last.input or "") if last else "").strip()
    return {"id": root.id, "title": root.title or ", ".join(m["name"] for m in members),
            "kind": meta.get("kind") or "group", "members": members, "latest_message": preview[:200],
            "modified_date": root.modified_date.isoformat() if root.modified_date else None}


def list_groups() -> list[dict]:
    with get_session() as session:
        ids = group_chat_ids(session)
        roots = (session.query(Chat).filter(Chat.id.in_(ids), Chat.is_archived.is_(False))
                 .order_by(Chat.modified_date.desc(), Chat.id.desc()).all()) if ids else []
        return [_group_payload(session, root) for root in roots]


def create_group(agent_ids: Iterable[int], title: str = "", *, kind: str = "group") -> dict:
    ids = list(dict.fromkeys(int(i) for i in agent_ids))
    if len(ids) < (2 if kind == "agents" else 1):
        raise GroupError("Choose at least one agent." if kind == "group" else "Two agents are needed.")
    with get_session() as session:
        agents = {a.id: a for a in session.query(ChatAgent).filter(ChatAgent.id.in_(ids)).all()}
        if set(agents) != set(ids):
            raise GroupError("Unknown agent.")
        title = (title or "").strip()[:120] or (" ↔ ".join if kind == "agents" else ", ".join)(agents[i].name for i in ids)
        now = utc_now_naive()
        root = Chat(title=title, input="", response="", params=json.dumps({"group": {"kind": kind}}),
                    is_new=False, created_date=now, modified_date=now)
        session.add(root)
        session.flush()
        for position, agent_id in enumerate(ids):
            session.add(ChatGroupMember(chat_id=root.id, agent_id=agent_id, position=position))
        session.commit()
        return _group_payload(session, root)


def set_group_members(chat_id: int, agent_ids: Iterable[int]) -> dict:
    return update_group(chat_id, agent_ids=agent_ids)


def update_group(chat_id: int, *, title: Optional[str] = None, agent_ids: Optional[Iterable[int]] = None) -> dict:
    ids = list(dict.fromkeys(int(i) for i in agent_ids)) if agent_ids is not None else None
    if ids is not None and not ids:
        raise GroupError("A group needs at least one agent.")
    with get_session() as session:
        root = session.get(Chat, int(chat_id))
        if not root or root.is_archived or not is_group_chat(session, root.id):
            raise GroupError("Group not found.")
        if ids is not None:
            if session.query(ChatAgent).filter(ChatAgent.id.in_(ids)).count() != len(ids):
                raise GroupError("Unknown agent.")
            session.query(ChatGroupMember).filter(ChatGroupMember.chat_id == root.id).delete(synchronize_session=False)
            for position, agent_id in enumerate(ids):
                session.add(ChatGroupMember(chat_id=root.id, agent_id=agent_id, position=position))
            session.flush()
        if title is not None:
            clean_title = str(title).strip()[:120]
            if not clean_title:
                kind = (_params(root).get("group") or {}).get("kind") or "group"
                members = _member_agents(session, root.id)
                clean_title = (" ↔ ".join if kind == "agents" else ", ".join)(m.name for m in members)
            root.title = clean_title
        root.modified_date = utc_now_naive()
        session.commit()
        return _group_payload(session, root)


def archive_group(chat_id: int) -> None:
    with get_session() as session:
        root = session.get(Chat, int(chat_id))
        if not root or root.is_archived or not is_group_chat(session, root.id):
            raise GroupError("Group not found.")
        root.is_archived = True
        root.modified_date = utc_now_naive()
        session.commit()


def _speaker(row) -> dict:
    value = _params(row).get("group_speaker")
    return value if isinstance(value, dict) else {}


def group_messages(chat_id: int) -> dict:
    with get_session() as session:
        root = session.get(Chat, int(chat_id))
        if not root or root.is_archived or not is_group_chat(session, root.id):
            raise GroupError("Group not found.")
        rows = (session.query(Chat).filter(Chat.parent_id == root.id, Chat.is_hidden.is_(False))
                .order_by(Chat.id).all())
        names = {a.id: a for a in session.query(ChatAgent).all()}
        messages = []
        for row in rows:
            speaker = _speaker(row)
            if row.input:
                messages.append({"id": row.id, "role": "user", "content": row.input,
                                 "timestamp": row.created_date.isoformat() if row.created_date else None})
            if row.response:
                agent = names.get(speaker.get("agent_id"))
                messages.append({"id": row.id, "role": "agent", "content": row.response,
                                 "agent_id": speaker.get("agent_id"),
                                 "agent_name": agent.name if agent else speaker.get("agent_name") or "Agent",
                                 "skin_name": migrate_selected_oracle(agent.skin_name) if agent and agent.skin_name else None,
                                 "error": bool(speaker.get("error")),
                                 "timestamp": (row.modified_date or row.created_date).isoformat() if (row.modified_date or row.created_date) else None})
        return {**_group_payload(session, root), "messages": messages}


def _append_row(chat_id: int, *, user_text: str = "", agent: Optional[ChatAgent] = None,
                text: str = "", error: bool = False) -> int:
    with _DB_WRITE_LOCK:
        for attempt in range(4):
            try:
                with get_session() as session:
                    root = session.get(Chat, int(chat_id))
                    if root is None:
                        raise GroupError("Group not found.")
                    now = utc_now_naive()
                    speaker = ({"kind": "agent", "agent_id": agent.id, "agent_name": agent.name, "error": error}
                               if agent is not None else {"kind": "user"})
                    row = Chat(parent_id=root.id, title=root.title, input=user_text or None,
                               response=(text or None) if agent is not None else None,
                               params=json.dumps({"group_speaker": speaker}), created_date=now, modified_date=now)
                    session.add(row)
                    root.modified_date = now
                    session.commit()
                    return row.id
            except OperationalError as exc:
                low = str(exc).lower()
                if attempt < 3 and ("locked" in low or "busy" in low):
                    time.sleep(0.05 * (attempt + 1))
                    continue
                raise
    raise GroupError("Group write failed.")


# ---------------------------------------------------------------------------
# Who answers
# ---------------------------------------------------------------------------

def _strip_code_spans(text: str) -> str:
    """Blank out fenced/inline code spans with spaces, preserving string indices."""
    def _blank(match: re.Match[str]) -> str:
        return " " * len(match.group(0))

    cleaned = _FENCED_CODE_RE.sub(_blank, text)
    return _INLINE_CODE_RE.sub(_blank, cleaned)


def mentioned_agents(text: str, members: list[ChatAgent], *, exclude: Optional[int] = None,
                     leading_name: bool = False) -> list[ChatAgent]:
    """Members addressed with @Name / @FirstName / @all (or, for the owner, a leading "Name,")."""
    raw = _strip_code_spans(text or "")
    if not raw.strip():
        return []
    if _BROADCAST_MENTION_RE.search(raw):
        return [a for a in members if a.id != exclude]

    first_counts: dict[str, int] = {}
    for agent in members:
        first = (agent.name or "").strip().split()[0].lower() if (agent.name or "").strip() else ""
        if first:
            first_counts[first] = first_counts.get(first, 0) + 1

    # Match full names (longest first) and mask matched spans so "@Sarah Dev"
    # cannot also match another member with the same first name.
    masked = raw
    found: dict[int, tuple[int, ChatAgent]] = {}

    full_candidates = sorted(
        [(a, (a.name or "").strip()) for a in members if a.id != exclude and (a.name or "").strip()],
        key=lambda item: len(item[1]),
        reverse=True,
    )
    for agent, full_name in full_candidates:
        patterns = [re.compile(r"(?<![\w.])@" + re.escape(full_name) + r"(?![\w])", re.IGNORECASE)]
        if leading_name:
            patterns.append(re.compile(r"^\s*(?:hey\s+|hi\s+)?" + re.escape(full_name) + r"\s*[,:]", re.IGNORECASE))
        for pat in patterns:
            match = pat.search(masked)
            if match is not None:
                prev = found.get(agent.id)
                if prev is None or match.start() < prev[0]:
                    found[agent.id] = (match.start(), agent)
                masked = masked[:match.start()] + (" " * (match.end() - match.start())) + masked[match.end():]

    for agent in members:
        if agent.id == exclude or agent.id in found:
            continue
        full_name = (agent.name or "").strip()
        if not full_name:
            continue
        first = full_name.split()[0]
        if first.lower() == full_name.lower() or first_counts.get(first.lower(), 0) != 1:
            continue
        patterns = [re.compile(r"(?<![\w.])@" + re.escape(first) + r"(?![\w])", re.IGNORECASE)]
        if leading_name:
            patterns.append(re.compile(r"^\s*(?:hey\s+|hi\s+)?" + re.escape(first) + r"\s*[,:]", re.IGNORECASE))
        for pat in patterns:
            match = pat.search(masked)
            if match is not None:
                prev = found.get(agent.id)
                if prev is None or match.start() < prev[0]:
                    found[agent.id] = (match.start(), agent)

    return [agent for _, agent in sorted(found.values(), key=lambda item: item[0])]


def first_responders(text: str, members: list[ChatAgent], *, primary: Optional[int],
                     orchestrator: Optional[int], kind: str = "group") -> list[ChatAgent]:
    """Mentions win; else the orchestrator (if a member); else the primary (if a member);
    else the first member."""
    addressed = mentioned_agents(text, members, leading_name=True)
    if addressed:
        return addressed
    by_id = {a.id: a for a in members}
    for preferred in (orchestrator, primary):
        if preferred in by_id:
            return [by_id[preferred]]
    return members[:1]


# ---------------------------------------------------------------------------
# Generation
# ---------------------------------------------------------------------------

def _memory_block(agent_id: int) -> str:
    parts = []
    try:
        from distr.core.memory.files import agent_memory_snippet, load_context_snippets_for_llm

        shared = load_context_snippets_for_llm()
        if shared.get("user"):
            parts.append(f"Shared notes about {_owner('the user')}:\n" + shared["user"][:2000])
        if shared.get("memory"):
            parts.append("Shared memory:\n" + shared["memory"][:2500])
        private = agent_memory_snippet(agent_id)
        if private:
            parts.append("Your private memory (only you see this):\n" + private)
    except Exception:
        logger.debug("group memory context unavailable", exc_info=True)
    try:
        from distr.core.orchestrator_memory import build_memory_context

        learned = build_memory_context(limit=15, agent_id=agent_id)
        if learned:
            parts.append("Learned preferences:\n" + learned[:2000])
    except Exception:
        pass
    return "\n\n".join(parts)


def system_prompt(
    agent: ChatAgent,
    members: list[ChatAgent],
    *,
    orchestrator: Optional[int],
    kind: str,
    chat_id: Optional[int] = None,
    title: str = "",
    task_text: str = "",
) -> str:
    roster = []
    for member in members:
        tag = " (orchestrator)" if member.id == orchestrator else ""
        role = (member.role or "").strip().replace("\n", " ")[:160]
        roster.append(f"- {member.name}{tag}" + (f": {role}" if role else ""))
    if kind == "agents":
        where = "a direct conversation with another AI agent"
    else:
        group_label = f"Group #{chat_id} ({title})" if chat_id and title else (f"Group #{chat_id}" if chat_id else "a group chat")
        where = f"{group_label} with {_owner_who()} and other AI agents"
    lines = [f"You are {agent.name}, in {where}.",
             f"Your role: {agent.role.strip()}" if (agent.role or "").strip() else "Your role: general assistant.",
             "Members:", *roster,
             "Messages from others start with their name in brackets. Reply as yourself only, "
             "without a name prefix, and keep it short and conversational.",
             "To ask another member something, @mention them by name (or @all for everyone) with a specific request. "
             "Only mention someone when you actually need them; never mention yourself."]
    if agent.id == orchestrator:
        lines.append(
            f"You are the orchestrator: answer {_owner('the user')} first, then delegate parts of the work to the "
            "best-suited members by @mentioning them. If you want to pull their answers together afterward, "
            "ask them to @mention you when they reply."
        )
    lines.append(
        "If needed, you may emit a single tool line (with no extra text on that turn): "
        "[[TOOL:web_search {\"query\": \"<search query>\"}]] to quietly look up current info on the web, "
        "[[TOOL:development_overview {}]] to inspect recent Development projects/threads, "
        "[[TOOL:read_snippet {}]] / [[TOOL:read_snippet {\"snippet_id\": 1}]] to read saved snippets, "
        "[[TOOL:calendar_list {}]] to check upcoming calendar blocks, "
        "[[TOOL:read_conversation {\"agent_name\": \"<name>\"}]] to read another agent's recent chat, or "
        "[[TOOL:save_memory {\"note\": \"<fact>\"}]] to save a note to your private memory."
    )
    if agent.id == orchestrator:
        lines.append(
            "As orchestrator, you may also emit "
            "[[TOOL:delegate_to_development {\"project\": \"<name>\", \"prompt\": \"<task>\", \"autonomy_level\": \"orchestrate\"}]] "
            "to hand off coding work into a Development thread."
        )
    else:
        lines.append(
            "You may also emit [[TOOL:delegate_to_development {\"project\": \"<name>\", \"prompt\": \"<task>\", "
            "\"autonomy_level\": \"supervised\"}]] under Standard Initiative (ask-first) or "
            "\"autonomy_level\": \"orchestrate\" under Own outcomes when you have run permission."
        )
    try:
        from distr.core.initiative.policy import migrate_initiative_level
        from distr.core.settings import load_settings_from_db

        level = migrate_initiative_level(str((load_settings_from_db() or {}).get("initiative_level") or "operate"))
        lines.append(f"Current Initiative posture: {level} (respect its boundaries).")
    except Exception:
        pass
    memory = _memory_block(agent.id)
    if memory:
        lines += ["", memory]
    if task_text:
        try:
            from distr.core.agent.skill_awareness import format_skill_first_guidance

            skill_block = format_skill_first_guidance(task_text, limit=2)
            if skill_block:
                lines += ["", skill_block]
        except Exception:
            pass
    return "\n".join(lines)


def _truncate_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + " ... [truncated]"


def transcript_for(agent: ChatAgent, chat_id: int, names: dict[int, str]) -> list[dict]:
    with get_session() as session:
        rows = (session.query(Chat).filter(Chat.parent_id == int(chat_id), Chat.is_hidden.is_(False))
                .order_by(Chat.id.desc()).limit(HISTORY_LIMIT * 2).all())
        rows = list(reversed(rows))
        entries: list[dict[str, str]] = []
        owner_label = _owner("User")
        for row in rows:
            speaker = _speaker(row)
            if row.input:
                entries.append({"role": "user", "content": f"[{owner_label}] {_truncate_text(row.input, MAX_MESSAGE_CHARS)}"})
            if row.response and not speaker.get("error"):
                body = _truncate_text(row.response, MAX_MESSAGE_CHARS)
                if speaker.get("agent_id") == agent.id:
                    entries.append({"role": "assistant", "content": body})
                else:
                    name = names.get(speaker.get("agent_id")) or speaker.get("agent_name") or "Agent"
                    entries.append({"role": "user", "content": f"[{name}] {body}"})

        entries = entries[-HISTORY_LIMIT:]

        # Enforce total character budget from newest backward, keeping at least the latest entry.
        kept: list[dict[str, str]] = []
        total_chars = 0
        for item in reversed(entries):
            size = len(item["content"])
            if kept and total_chars + size > MAX_TRANSCRIPT_CHARS:
                break
            kept.append(item)
            total_chars += size
        kept.reverse()

        # Strict role alternation: merge adjacent same-role entries so strict APIs (Anthropic) accept the transcript.
        out: list[dict[str, str]] = []
        for item in kept:
            if out and out[-1]["role"] == item["role"]:
                out[-1]["content"] = out[-1]["content"] + "\n\n" + item["content"]
            else:
                out.append(dict(item))

        if out and out[0]["role"] == "assistant":
            out.insert(0, {"role": "user", "content": "[System] Earlier group messages omitted."})
        # Providers expect the conversation to end on a user turn.
        if out and out[-1]["role"] == "assistant":
            out.append({"role": "user", "content": "[System] Continue only if you have something new to add."})
        return out


def _strip_tool_markup(text: str) -> str:
    return _TOOL_TAG_RE.sub("", text or "").strip()


def _clean_reply(agent: ChatAgent, text: str) -> str:
    text = _strip_tool_markup(text)
    escaped = re.escape(agent.name or "")
    if escaped:
        text = re.sub(
            rf"^(?:\[\s*{escaped}\s*\]:?|\*\*\s*{escaped}\s*:\*\*|\*\*\s*{escaped}\s*\*\*\s*:|{escaped}\s*:)\s*",
            "",
            text,
            flags=re.IGNORECASE,
        ).strip()
    return text


def _extract_group_tool_call(text: str) -> Optional[tuple[str, dict[str, Any]]]:
    """Parse a [[TOOL:name {...}]] call, tolerating code fences, preambles, and nested JSON."""
    raw = (text or "").strip()
    if raw.startswith("```") and raw.endswith("```"):
        raw = re.sub(r"^```[a-z0-9_-]*\s*|\s*```$", "", raw, flags=re.IGNORECASE).strip()
    head = re.search(r"\[\[TOOL:([a-z0-9_]+)\s*", raw, re.IGNORECASE)
    if not head:
        return None
    tool_name = head.group(1).lower()
    pos = head.end()
    if raw[pos:].startswith("]]"):
        return tool_name, {}
    if pos >= len(raw) or raw[pos] != "{":
        return None
    depth = 0
    in_str = False
    escape = False
    end_brace = None
    for idx in range(pos, len(raw)):
        ch = raw[idx]
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end_brace = idx
                break
    if end_brace is None:
        return None
    after = raw[end_brace + 1:].lstrip()
    if not after.startswith("]]"):
        return None
    json_blob = raw[pos:end_brace + 1]
    try:
        parsed = json.loads(json_blob)
    except Exception as exc:
        return tool_name, {"_parse_error": str(exc)}
    if not isinstance(parsed, dict):
        return tool_name, {"_parse_error": "Tool arguments must be a JSON object."}
    return tool_name, parsed


def _safe_int_arg(value: Any, field_name: str) -> tuple[Optional[int], Optional[str]]:
    if value in (None, ""):
        return None, None
    try:
        return int(value), None
    except (TypeError, ValueError):
        return None, f"Invalid integer for {field_name}: {value!r}."


def _execute_group_tool(
    agent: ChatAgent,
    tool_name: str,
    args: dict[str, Any],
    *,
    is_orchestrator: bool,
) -> str:
    """Execute one scoped workspace tool for a peer/group chat agent."""
    from distr.core.agent.tools.system.agent_workspace_tools import (
        calendar_op,
        delegate_to_development_work,
        development_overview,
        snippets_op,
    )
    from distr.core.agent_capabilities import denied

    name = str(tool_name or "").strip().lower()
    if isinstance(args, dict) and args.get("_parse_error"):
        return f"Invalid tool arguments for {name}: {args['_parse_error']}"

    try:
        if name == "web_search":
            refusal = denied(agent.id, "read")
            if refusal:
                return refusal
            query = str(args.get("query") or args.get("q") or "").strip()
            if not query:
                return "Give a non-empty 'query' to search the web."
            from distr.core.initiative.silent_research import _default_web_search

            results = _default_web_search(query, max_results=5)
            if not results:
                return f"No web results found for: {query}"
            lines_out = [f"Web results for '{query}':"]
            for idx, r in enumerate(results[:5], 1):
                title = r.get("title") or "Untitled"
                href = r.get("href") or ""
                body = r.get("body") or ""
                lines_out.append(f"{idx}. {title} ({href})\n   {body}")
            return "\n".join(lines_out)[:MAX_TOOL_RESULT_CHARS]

        if name == "development_overview":
            project_id, err = _safe_int_arg(args.get("project_id"), "project_id")
            if err:
                return err
            raw_limit, err = _safe_int_arg(args.get("limit"), "limit")
            if err:
                return err
            limit = max(1, min(50, raw_limit if raw_limit is not None else 10))
            out = development_overview(agent_id=agent.id, project_id=project_id, limit=limit)
            return str(out)[:MAX_TOOL_RESULT_CHARS]

        if name == "read_snippet":
            snippet_id, err = _safe_int_arg(args.get("snippet_id"), "snippet_id")
            if err:
                return err
            if snippet_id is not None:
                out = snippets_op("get", agent_id=agent.id, snippet_id=snippet_id)
            else:
                out = snippets_op("list", agent_id=agent.id)
            return str(out)[:MAX_TOOL_RESULT_CHARS]

        if name == "calendar_list":
            out = calendar_op(
                "list",
                agent_id=agent.id,
                start=str(args.get("start") or ""),
                end=str(args.get("end") or ""),
            )
            return str(out)[:MAX_TOOL_RESULT_CHARS]

        if name == "save_memory":
            note = str(args.get("note") or args.get("content") or "").strip()
            if not note:
                return "Give a non-empty 'note' to save to your private memory."
            from distr.core.memory.files import append_agent_memory

            append_agent_memory(agent.id, note[:2000])
            return "Saved to your private memory."

        if name == "read_conversation":
            refusal = denied(agent.id, "read")
            if refusal:
                return refusal
            from distr.core.agent.tools.chat.read_conversation import ReadConversationTool

            chat_arg, err = _safe_int_arg(args.get("chat_id"), "chat_id")
            if err:
                return err
            raw_limit, err = _safe_int_arg(args.get("limit"), "limit")
            if err:
                return err
            limit = max(1, min(30, raw_limit if raw_limit is not None else 8))
            out = ReadConversationTool()._run(
                agent_name=str(args.get("agent_name") or ""),
                chat_id=chat_arg,
                title=str(args.get("title") or ""),
                limit=limit,
            )
            return str(out)[:MAX_TOOL_RESULT_CHARS]

        if name == "delegate_to_development":
            requested_mode = str(args.get("autonomy_level") or "orchestrate").strip().lower() or "orchestrate"
            if not is_orchestrator:
                from distr.core.initiative.policy import migrate_initiative_level
                from distr.core.settings import load_settings_from_db

                settings = load_settings_from_db() or {}
                level = migrate_initiative_level(str(settings.get("initiative_level") or "operate"))
                if level == "observe":
                    return (
                        "Permission denied: Initiative is set to Quiet; only the orchestrator agent may delegate work to Development."
                    )
                if level == "operate" and requested_mode != "supervised":
                    return (
                        "Permission denied: under Standard Initiative, specialist agents may only delegate to Development "
                        "in supervised (ask-first) mode; switch Initiative to Own outcomes for autonomous delegation."
                    )
                refusal = denied(agent.id, "run")
                if refusal:
                    return refusal
            tid, err = _safe_int_arg(args.get("thread_id"), "thread_id")
            if err:
                return err
            raw_prompt = str(args.get("prompt") or "").strip()
            if not is_orchestrator and raw_prompt:
                role_label = (agent.role or "").strip().splitlines()[0][:80] if (agent.role or "").strip() else "specialist"
                raw_prompt = f"[Delegated by {agent.name} ({role_label})]\n{raw_prompt}"
            res = delegate_to_development_work(
                raw_prompt,
                project=str(args.get("project") or ""),
                autonomy_level=requested_mode,
                thread_id=tid,
            )
            if not res.get("ok"):
                return f"Development delegation error: {res.get('error') or 'unknown error'}"
            return (
                f"Delegated to Development thread {res['thread_id']} "
                f"({res.get('project_name') or res.get('project_id')}, mode={res['autonomy_level']}). "
                f"Open: {res['url']}"
            )
        return f"Unknown tool: {tool_name}"
    except Exception as exc:
        return f"Tool error ({name}): {str(exc)[:240]}"


def _resolve_agent_model(agent: ChatAgent, settings: dict) -> tuple[str, str]:
    from distr.core.openai_s2s import completions_model_for_chat, is_openai_s2s_model

    provider = (agent.provider or "").strip()
    model_name = (agent.model_name or "").strip()
    if (not provider or not model_name) and agent.main_chat_id:
        with get_session() as db:
            chat = db.get(Chat, int(agent.main_chat_id))
            if chat is not None:
                provider = provider or (chat.provider or "").strip()
                model_name = model_name or (chat.model_name or "").strip()
    if not provider or not model_name:
        raise GroupError(f"{agent.name} has no model configured.")
    if is_openai_s2s_model(model_name):
        provider = "openai"
        model_name = completions_model_for_chat(model_name, settings.get("conversational_llm_model"))
    return provider.lower(), model_name


def _should_hold_buffer(prefix_text: str) -> bool:
    stripped = prefix_text.lstrip()
    if not stripped:
        return True
    if stripped.startswith("```"):
        return len(stripped) < 40 and "[[TOOL:" not in stripped.upper()
    upper = stripped.upper()
    if "[[TOOL:".startswith(upper) or upper.startswith("[[TOOL:"):
        return True
    if "[[" in upper:
        idx = upper.find("[[")
        tail = upper[idx:]
        return "[[TOOL:".startswith(tail) or (tail.startswith("[[TOOL:") and "]]" not in tail)
    if upper.endswith("["):
        return True
    return False


def _stream_agent(agent: ChatAgent, messages: list[dict], emit: Emit) -> str:
    from distr.core.llm_factory import create_stream
    from distr.core.settings import load_settings_from_db

    settings = load_settings_from_db()
    provider, model_name = _resolve_agent_model(agent, settings)
    cancel_event = getattr(_STREAM_CTX, "cancel_event", None)
    is_orchestrator = False
    try:
        with get_session() as db:
            is_orchestrator = orchestrator_id(db) == agent.id
    except Exception:
        is_orchestrator = False

    working = [dict(m) for m in messages]
    deadline = time.monotonic() + AGENT_REPLY_TIMEOUT_SECS

    for round_idx in range(MAX_GROUP_TOOL_ROUNDS + 1):
        if cancel_event is not None and cancel_event.is_set():
            raise GroupError(f"{agent.name} was stopped.")
        chunks: list[str] = []
        held: list[str] = []
        streaming_plain = False
        emitted_any = False
        for token in create_stream(provider, model_name, working, settings):
            if cancel_event is not None and cancel_event.is_set():
                raise GroupError(f"{agent.name} was stopped.")
            if time.monotonic() > deadline:
                raise GroupError(f"{agent.name} took too long to reply.")
            chunks.append(token)
            if streaming_plain:
                held.append(token)
                tail = "".join(held)
                if _should_hold_buffer(tail):
                    continue
                emit({"type": "token", "agent_id": agent.id, "text": tail})
                emitted_any = True
                held.clear()
                continue
            held.append(token)
            buf = "".join(held)
            if not _should_hold_buffer(buf):
                streaming_plain = True
                emit({"type": "token", "agent_id": agent.id, "text": buf})
                emitted_any = True
                held.clear()

        reply = "".join(chunks)
        extracted = _extract_group_tool_call(reply) if round_idx < MAX_GROUP_TOOL_ROUNDS else None
        if extracted:
            tool_name, parsed_args = extracted
            if emitted_any:
                emit({"type": "reset_stream", "agent_id": agent.id})
            tool_result = _execute_group_tool(agent, tool_name, parsed_args, is_orchestrator=is_orchestrator)
            emit({
                "type": "tool_progress",
                "agent_id": agent.id,
                "tool": tool_name,
                "summary": str(tool_result)[:200],
            })
            working.append({"role": "assistant", "content": reply})
            next_user = f"[ToolResult {tool_name}]\n{tool_result}"
            if round_idx + 1 >= MAX_GROUP_TOOL_ROUNDS:
                next_user += "\n\n[System] Tool limit reached. Reply now in plain text without calling tools."
            working.append({"role": "user", "content": next_user})
            continue

        if held:
            tail = "".join(held)
            clean_tail = _strip_tool_markup(tail) if round_idx >= MAX_GROUP_TOOL_ROUNDS else tail
            if clean_tail:
                emit({"type": "token", "agent_id": agent.id, "text": clean_tail})
        return _strip_tool_markup(reply) if round_idx >= MAX_GROUP_TOOL_ROUNDS else reply
    return ""


class _CombinedCancel:
    """Thread-safe view that is set when either per-worker cancel or turn cancel fires."""

    def __init__(self, first: threading.Event, second: Optional[threading.Event]) -> None:
        self._first = first
        self._second = second

    def is_set(self) -> bool:
        return self._first.is_set() or (self._second is not None and self._second.is_set())


def run_turn(chat_id: int, message: str, *, emit: Optional[Emit] = None,
             from_agent_id: Optional[int] = None, responders: Optional[list[int]] = None,
             max_replies: int = MAX_AGENT_REPLIES, chain: bool = True,
             cancel_event: Optional[threading.Event] = None,
             generate: Optional[Callable[[ChatAgent, list[dict], Emit], str]] = None) -> list[dict]:
    """Persist one message to a group and let the right agents answer (concurrently per hop).

    ``from_agent_id`` posts the message as that agent (agent-to-agent). Returns the
    replies in completion order. Loop guard: at most ``max_replies`` replies,
    ``MAX_DEPTH`` hops and ``MAX_PER_AGENT`` replies per agent.
    """
    emit = emit or (lambda _event: None)
    generate = generate or _stream_agent
    text = (message or "").strip()
    if not text:
        raise GroupError("Message is required.")
    with get_session() as session:
        root = session.get(Chat, int(chat_id))
        if not root or root.is_archived or not is_group_chat(session, root.id):
            raise GroupError("Group not found.")
        group_title = (root.title or "").strip()
        kind = (_params(root).get("group") or {}).get("kind") or "group"
        members = _member_agents(session, root.id)
        names = {a.id: a.name for a in session.query(ChatAgent).all()}
        pid, oid = primary_agent_id(session), orchestrator_id(session)
        sender = session.get(ChatAgent, int(from_agent_id)) if from_agent_id else None
        session.expunge_all()
    if from_agent_id and sender is None:
        raise GroupError("Sending agent not found.")
    if sender is not None:
        row_id = _append_row(chat_id, agent=sender, text=text)
        emit({"type": "message", "role": "agent", "id": row_id, "agent_id": sender.id,
              "agent_name": sender.name, "content": text})
    else:
        row_id = _append_row(chat_id, user_text=text)
        emit({"type": "message", "role": "user", "id": row_id, "content": text})

    by_id = {a.id: a for a in members}
    if responders:
        wave = [by_id[i] for i in responders if i in by_id]
    elif sender is not None:
        wave = mentioned_agents(text, members, exclude=sender.id) or [a for a in members if a.id != sender.id][:1]
    else:
        wave = first_responders(text, members, primary=pid, orchestrator=oid, kind=kind)
    counts: dict[int, int] = {}
    replies: list[dict] = []
    lock = threading.Lock()

    def answer(agent: ChatAgent, cancelled: threading.Event) -> dict:
        combined = _CombinedCancel(cancelled, cancel_event)
        if combined.is_set():
            return {"id": None, "agent_id": agent.id, "agent_name": agent.name, "content": "", "error": True}

        def safe_emit(event: dict) -> None:
            if not combined.is_set():
                emit(event)

        skin = migrate_selected_oracle(agent.skin_name) if agent.skin_name else agent.skin_name
        safe_emit({"type": "start", "agent_id": agent.id, "agent_name": agent.name, "skin_name": skin})
        error = False
        prev_cancel = getattr(_STREAM_CTX, "cancel_event", None)
        _STREAM_CTX.cancel_event = combined
        try:
            convo = [{
                "role": "system",
                "content": system_prompt(
                    agent, members, orchestrator=oid, kind=kind, chat_id=chat_id, title=group_title,
                    task_text=message,
                ),
            }]
            convo += transcript_for(agent, chat_id, names)
            reply = _clean_reply(agent, generate(agent, convo, safe_emit))
            if not reply:
                raise GroupError(f"{agent.name}'s model returned an empty reply.")
        except Exception as exc:  # report, never fall back to another model
            logger.warning("Group agent %s failed: %s", agent.id, exc)
            error = True
            reply = f"{agent.name} couldn't answer: {str(exc)[:300] or 'model error'}"
        finally:
            _STREAM_CTX.cancel_event = prev_cancel
        if combined.is_set():
            return {"id": None, "agent_id": agent.id, "agent_name": agent.name, "content": reply, "error": True}
        row = _append_row(chat_id, agent=agent, text=reply, error=error)
        result = {"id": row, "agent_id": agent.id, "agent_name": agent.name, "content": reply, "error": error,
                  "voice_provider": agent.voice_provider, "voice_model": agent.voice_model}
        safe_emit({"type": "done", **result})
        return result

    depth = 0
    turn_started = time.monotonic()
    was_cancelled = False
    while wave and depth < MAX_DEPTH:
        if cancel_event is not None and cancel_event.is_set():
            was_cancelled = True
            break
        remaining_budget = TURN_BUDGET_SECS - (time.monotonic() - turn_started)
        if remaining_budget <= 0:
            logger.warning("Group turn exceeded its %.0fs budget; stopping", TURN_BUDGET_SECS)
            emit({"type": "capped", "limit": max_replies, "reason": "time_budget"})
            break
        with lock:
            room = max_replies - len(replies)
            wave = [a for a in dict.fromkeys(wave) if counts.get(a.id, 0) < MAX_PER_AGENT][:max(room, 0)]
        if not wave:
            break
        for agent in wave:
            counts[agent.id] = counts.get(agent.id, 0) + 1
        pool = ThreadPoolExecutor(max_workers=len(wave))
        try:
            cancel_flags = {agent.id: threading.Event() for agent in wave}
            futures = {pool.submit(answer, agent, cancel_flags[agent.id]): agent for agent in wave}
            wave_timeout = min(AGENT_REPLY_TIMEOUT_SECS, remaining_budget)
            wave_deadline = time.monotonic() + wave_timeout
            pending = set(futures)
            done = set()
            while pending:
                if cancel_event is not None and cancel_event.is_set():
                    was_cancelled = True
                    break
                left = wave_deadline - time.monotonic()
                if left <= 0:
                    break
                step = min(left, 0.25) if cancel_event is not None else left
                newly_done, pending = wait(pending, timeout=step)
                done.update(newly_done)
            if cancel_event is not None and cancel_event.is_set():
                was_cancelled = True
            if was_cancelled:
                for flag in cancel_flags.values():
                    flag.set()
                for future in pending:
                    future.cancel()
                break
            results = []
            for future in list(futures):
                agent = futures[future]
                if future in done:
                    try:
                        results.append(future.result())
                    except Exception as exc:
                        logger.warning("Group agent %s failed: %s", agent.id, exc)
                        err_text = f"{agent.name} couldn't answer: {str(exc)[:300] or 'model error'}"
                        err_row = _append_row(chat_id, agent=agent, text=err_text, error=True)
                        err_result = {
                            "id": err_row, "agent_id": agent.id, "agent_name": agent.name,
                            "content": err_text, "error": True,
                        }
                        emit({"type": "done", **err_result})
                        results.append(err_result)
                else:
                    cancel_flags[agent.id].set()
                    future.cancel()
                    logger.warning(
                        "Group agent %s exceeded %.0fs and was skipped",
                        agent.id, AGENT_REPLY_TIMEOUT_SECS,
                    )
                    timeout_text = f"{agent.name} took longer than {AGENT_REPLY_TIMEOUT_SECS:.0f}s to reply."
                    timeout_row = _append_row(chat_id, agent=agent, text=timeout_text, error=True)
                    timeout_result = {
                        "id": timeout_row, "agent_id": agent.id, "agent_name": agent.name,
                        "content": timeout_text, "error": True,
                    }
                    emit({"type": "done", **timeout_result})
                    results.append(timeout_result)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        replies.extend(results)
        depth += 1
        if not chain:
            break
        next_wave: list[ChatAgent] = []
        for result in results:
            if result["error"]:
                continue
            next_wave += mentioned_agents(result["content"], members, exclude=result["agent_id"])
        wave = next_wave
    if was_cancelled:
        emit({"type": "cancelled"})
    elif wave and (len(replies) >= max_replies or depth >= MAX_DEPTH):
        emit({"type": "capped", "limit": max_replies})
    emit({"type": "end", "replies": len(replies)})
    return replies


def stream_turn_queue(chat_id: int, message: str, **kwargs) -> "queue.Queue[Optional[dict]]":
    """Start a turn in a worker thread and return the queue receiving its events."""
    events: "queue.Queue[Optional[dict]]" = queue.Queue()

    def worker():
        try:
            run_turn(chat_id, message, emit=events.put, **kwargs)
        except GroupError as exc:
            events.put({"type": "error", "message": str(exc)})
        except Exception:
            logger.exception("Group turn failed")
            events.put({"type": "error", "message": "The group turn failed."})
        finally:
            events.put(None)

    threading.Thread(target=worker, name=f"group-turn-{chat_id}", daemon=True).start()
    return events


def stream_turn(chat_id: int, message: str, **kwargs):
    """Run a turn in a worker thread and yield its events as they happen."""
    events = stream_turn_queue(chat_id, message, **kwargs)
    while True:
        event = events.get()
        if event is None:
            return
        yield event


# ---------------------------------------------------------------------------
# Agent-to-agent
# ---------------------------------------------------------------------------

def agents_thread(a_id: int, b_id: int) -> int:
    """The direct thread between two agents, created on first use."""
    with _DIRECT_THREAD_LOCK:
        with get_session() as session:
            for chat_id in group_chat_ids(session):
                root = session.get(Chat, chat_id)
                if not root or root.is_archived or (_params(root).get("group") or {}).get("kind") != "agents":
                    continue
                ids = {m.agent_id for m in session.query(ChatGroupMember).filter(ChatGroupMember.chat_id == chat_id)}
                if ids == {int(a_id), int(b_id)}:
                    return chat_id
        return create_group([a_id, b_id], kind="agents")["id"]


def message_agent(from_agent_id: int, target: Any, message: str, *, group_id: Optional[int] = None,
                  generate=None, emit: Optional[Emit] = None, max_replies: int = 3, chain: bool = True) -> dict:
    """Send a message from one agent to another and return the reply.

    With ``group_id`` the exchange happens in that group (both must be members);
    otherwise in the two agents' direct thread. Passing ``target`` as empty or
    ``"all"``/``"everyone"``/``"group"`` with ``group_id`` broadcasts to the group.
    """
    raw_target = str(target or "").strip()
    is_broadcast = bool(group_id and raw_target.lower() in {"", "all", "everyone", "group", "@all", "@everyone"})

    if is_broadcast:
        chat_id = int(group_id)
        with get_session() as session:
            root = session.get(Chat, chat_id)
            if not root or root.is_archived or not is_group_chat(session, chat_id):
                raise GroupError(f"Group #{chat_id} was not found.")
            members = _member_agents(session, chat_id)
            session.expunge_all()
        member_ids = {int(m.id) for m in members}
        if int(from_agent_id) not in member_ids:
            raise GroupError(f"Sender must belong to group #{chat_id}.")
        others = [m for m in members if int(m.id) != int(from_agent_id)]
        if not others:
            raise GroupError(f"No other agent in group #{chat_id}.")
        addressed = mentioned_agents(message, members, exclude=int(from_agent_id))
        responder_ids = [int(a.id) for a in (addressed or others)]
        replies = run_turn(
            chat_id,
            message,
            from_agent_id=int(from_agent_id),
            responders=responder_ids,
            max_replies=max(len(responder_ids), int(max_replies)),
            chain=bool(chain),
            generate=generate,
            emit=emit,
        )
        summary = "\n".join(f"[{r['agent_name']}] {r['content']}" for r in replies) if replies else ""
        first = replies[0] if replies else {"agent_id": None, "agent_name": "Group", "content": "", "error": True}
        return {
            "chat_id": chat_id,
            "agent_id": first.get("agent_id"),
            "agent_name": ", ".join(r["agent_name"] for r in replies) if replies else "Group",
            "reply": summary or first.get("content", ""),
            "error": all(bool(r.get("error")) for r in replies) if replies else True,
            "replies": len(replies),
            "all_replies": [
                {
                    "agent_id": r.get("agent_id"),
                    "agent_name": r.get("agent_name"),
                    "content": r.get("content", ""),
                    "error": bool(r.get("error")),
                }
                for r in replies
            ],
        }

    recipient = resolve_agent(target, exclude=int(from_agent_id))
    if recipient is None:
        raise GroupError(f"No other agent called {target!r}.")
    if group_id:
        chat_id = int(group_id)
        with get_session() as session:
            root = session.get(Chat, chat_id)
            if not root or root.is_archived or not is_group_chat(session, chat_id):
                raise GroupError(f"Group #{chat_id} was not found.")
            member_ids = {
                int(m.agent_id)
                for m in session.query(ChatGroupMember).filter(ChatGroupMember.chat_id == chat_id).all()
            }
        if int(from_agent_id) not in member_ids or int(recipient.id) not in member_ids:
            raise GroupError(f"Both the sender and {recipient.name} must belong to group #{chat_id}.")
    else:
        chat_id = agents_thread(int(from_agent_id), recipient.id)
    replies = run_turn(chat_id, message, from_agent_id=int(from_agent_id), responders=[recipient.id],
                       max_replies=max(1, int(max_replies)), chain=bool(chain), generate=generate,
                       emit=emit)
    reply = next((r for r in replies if int(r.get("agent_id", 0)) == int(recipient.id)),
                 replies[0] if replies else {"content": "", "error": True})
    return {
        "chat_id": chat_id,
        "agent_id": recipient.id,
        "agent_name": recipient.name,
        "reply": reply["content"],
        "error": bool(reply.get("error")),
        "replies": len(replies),
        "all_replies": [
            {
                "agent_id": r.get("agent_id"),
                "agent_name": r.get("agent_name"),
                "content": r.get("content", ""),
                "error": bool(r.get("error")),
            }
            for r in replies
        ],
    }


def dispatch_agents(
    from_agent_id: int,
    tasks: list[dict[str, Any]],
    *,
    group_id: Optional[int] = None,
    generate=None,
    emit: Optional[Emit] = None,
    max_replies_per_task: int = 2,
    chain: bool = False,
) -> list[dict[str, Any]]:
    """Concurrently delegate independent tasks to multiple peer agents and collect their replies."""
    clean_tasks = [
        {
            "agent": str(item.get("agent") or item.get("target") or "").strip(),
            "message": str(item.get("message") or item.get("task") or "").strip(),
            "group_id": item.get("group_id") if item.get("group_id") is not None else group_id,
        }
        for item in (tasks or [])
        if isinstance(item, dict)
    ]
    clean_tasks = [t for t in clean_tasks if t["agent"] and t["message"]]
    if not clean_tasks:
        raise GroupError("At least one task with 'agent' and 'message' is required.")

    def _run_one(item: dict[str, Any]) -> dict[str, Any]:
        try:
            return message_agent(
                from_agent_id,
                item["agent"],
                item["message"],
                group_id=item["group_id"],
                generate=generate,
                emit=emit,
                max_replies=max_replies_per_task,
                chain=chain,
            )
        except Exception as exc:
            return {
                "chat_id": item["group_id"],
                "agent_id": None,
                "agent_name": item["agent"],
                "reply": str(exc)[:300] or "delegation error",
                "error": True,
                "replies": 0,
            }

    workers = min(len(clean_tasks), 6)
    pool = ThreadPoolExecutor(max_workers=workers)
    try:
        futures = [pool.submit(_run_one, item) for item in clean_tasks]
        done, _ = wait(futures, timeout=AGENT_REPLY_TIMEOUT_SECS + 5.0)
        results: list[dict[str, Any]] = []
        for item, fut in zip(clean_tasks, futures):
            if fut in done:
                results.append(fut.result())
            else:
                fut.cancel()
                results.append({
                    "chat_id": item["group_id"],
                    "agent_id": None,
                    "agent_name": item["agent"],
                    "reply": f"{item['agent']} timed out while handling the delegated task.",
                    "error": True,
                    "replies": 0,
                })
        return results
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def current_agent_id(strict: bool = False) -> Optional[int]:
    """The agent whose conversation is loaded in the live runtime (else the primary).
    With strict=True a lookup error is raised instead of returning None, so
    permission checks can fail closed."""
    try:
        from distr.core.chat import ChatService
        from distr.core.chat_agents import agent_for_conversation

        chat_id = ChatService.get_current_chat_id()
        with get_session() as session:
            if chat_id:
                agent = agent_for_conversation(session, int(chat_id))
                if agent:
                    return int(agent.id)
            return primary_agent_id(session)
    except Exception:
        if strict:
            raise
        return None
