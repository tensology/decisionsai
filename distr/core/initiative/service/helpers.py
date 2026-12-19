"""
Initiative Service — proactive agent behaviour based on initiative level.

Levels:
  observe  — fully passive, no proactive actions
  assist   — suggest next steps in chat when idle (no execution)
  operate  — follow up on stuck work, run approved routines, keep user updated
  own      — manage outcomes end-to-end, only pull user in when boundaries require it

The service runs two timers:
  idle_timer     — fires after 5 min of user inactivity
  schedule_timer — fires every 60 s for periodic checks

On each cycle it assembles context (chat history, ticket boards, workflows, etc.),
asks the LLM to propose ONE action, evaluates it against the policy gate,
and dispatches accordingly.
"""
import json
import hashlib
import logging
import dataclasses
import threading
import time
import uuid
import re
from collections import deque
from typing import Any, Optional
from datetime import datetime, timezone, timedelta

from PyQt6.QtCore import QObject, QTimer, pyqtSignal

from distr.core.initiative.context import ContextAssembler
from distr.core.initiative.draft_queue import DraftQueue, DraftEntry
from distr.core.initiative.proposed_action import (
    ProposedAction,
    parse_llm_response,
    serialize,
)
from distr.core.human_engagement import (
    EngagementIntent,
    HumanEngagementService,
    human_project_label,
)

from ._runtime import svc as _svc

logger = logging.getLogger("distr.core.initiative.service")

# Concrete action types that a ``sensitive`` proposal may name in
# ``payload.proposed_action_type``. Each one routes to the same executor an
# approved ``initiative_action`` draft uses (``execute_initiative_action``).
# Anything else stays notice-only when auto-executed.
DECISION_SUPPORT_PURPOSE = (
    "Your purpose is to help the user make good decisions: surface the options, your recommendation "
    "and the likely consequences of each in plain language, then act only as far as the posture allows "
    "(Quiet: answer when asked; Standard: ask before acting; Own outcomes: act within the boundaries "
    "and report back)."
)

SENSITIVE_AUTO_EXECUTABLE_ACTIONS = frozenset({
    "ticket_lane_move",
    "workflow_start",
    "development_thread_control",
    "project_cli_task",
    "jira_intake",
})


def _is_development_chat(chat_id: int) -> bool:
    from distr.core.db import Chat, get_session
    from distr.core.workflow.development_threads import development_thread_metadata

    with get_session() as db:
        chat = db.get(Chat, int(chat_id))
        return bool(chat is not None and development_thread_metadata(chat))


def _throwaway_action_text(*parts: object) -> bool:
    import re

    blob = " ".join(str(part or "") for part in parts)
    return bool(re.search(
        r"(?i)\b(?:safe to delete|e2e ux test|e2e board-tool|e2e move me|e2e merge|throwaway)\b",
        blob,
    ))


def _development_thread_for_action(action) -> int | None:
    """If the proposed action belongs to tickets created in a Development thread, return that thread id."""
    payload = getattr(action, "payload", None) or {}
    if not isinstance(payload, dict):
        return None
    ticket_ids = payload.get("ticket_ids") or []
    if payload.get("ticket_id"):
        ticket_ids = list(ticket_ids) + [payload.get("ticket_id")]
    ids = []
    for raw in ticket_ids:
        try:
            ids.append(int(raw))
        except (TypeError, ValueError):
            continue
    if not ids:
        return None
    from distr.core.db import get_session
    from distr.core.db.kanban import KanbanTicket
    from distr.core.workflow.development_threads import development_thread_metadata

    with get_session() as db:
        for ticket_id in ids:
            ticket = db.get(KanbanTicket, int(ticket_id))
            chat_id = getattr(ticket, "source_chat_id", None) if ticket is not None else None
            if not chat_id:
                continue
            from distr.core.db import Chat
            chat = db.get(Chat, int(chat_id))
            if chat is not None and development_thread_metadata(chat):
                return int(chat_id)
    return None


def _hash_initiative_payload(action_type: str, payload: dict | None) -> str:
    raw = json.dumps(payload or {}, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(f"{action_type}:{raw}".encode("utf-8")).hexdigest()


def _coerce_int(value) -> int | None:
    try:
        if value is None:
            return None
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _coerce_int_list(value) -> list[int]:
    items: list[int] = []
    if not isinstance(value, (list, tuple, set)):
        return items
    for item in value:
        parsed = _coerce_int(item)
        if parsed is not None:
            items.append(parsed)
    return items


def _derive_initiative_action_context(action: ProposedAction) -> dict[str, Any]:
    payload = action.payload if isinstance(action.payload, dict) else {}
    def _pick_first_nonempty(*values: Any) -> str:
        for value in values:
            candidate = str(value or "").strip()
            if candidate:
                return candidate
        return ""
    raw_goal = _pick_first_nonempty(
        payload.get("goal_hint"),
        payload.get("goal"),
        payload.get("goal_text"),
        payload.get("objective"),
        action.description,
    )
    if raw_goal and len(raw_goal) > 160:
        raw_goal = raw_goal[:157].rstrip() + "..."
    context: dict[str, Any] = {
        "action_type": action.action_type,
        "board_id": _coerce_int(payload.get("board_id")),
        "workflow_id": _coerce_int(payload.get("workflow_id")),
        "project_id": _coerce_int(payload.get("project_id")),
        "ticket_ids": _coerce_int_list(payload.get("ticket_ids")),
        "ticket_summaries": [],
        "goal_hint": raw_goal,
        "board_title": str(payload.get("board_title", "") or "").strip(),
        "workflow_title": str(payload.get("workflow_title", "") or "").strip(),
        "project_title": str(payload.get("project_title", "") or "").strip(),
        "ticket_title": str(payload.get("ticket_title", "") or "").strip(),
        "target_lane": str(
            payload.get("target_lane", "") or payload.get("lane", "") or ""
        ).strip(),
    }
    ticket_ids = context.get("ticket_ids") or []
    if not ticket_ids:
        single_ticket_id = _coerce_int(payload.get("ticket_id"))
        if single_ticket_id:
            ticket_ids = [single_ticket_id]
            context["ticket_ids"] = ticket_ids
    context["ticket_id"] = ticket_ids[0] if ticket_ids else None

    board_id = context.get("board_id")
    workflow_id = context.get("workflow_id")
    project_id = context.get("project_id")

    if board_id or ticket_ids:
        try:
            from distr.core.db import get_session
            from distr.core.db.kanban import KanbanBoard, KanbanTicket

            with get_session() as session:
                if board_id and not context["board_title"]:
                    board = session.query(KanbanBoard).filter(KanbanBoard.id == board_id).first()
                    if board:
                        context["board_title"] = str(board.name or "").strip()
                ticket_ids = context.get("ticket_ids") or []
                if ticket_ids:
                    tickets = (
                        session.query(KanbanTicket)
                        .filter(KanbanTicket.id.in_(ticket_ids))
                        .all()
                    )
                    ticket_map = {
                        int(row.id): (str(row.title or "").strip() or f"Ticket #{row.id}")
                        for row in tickets
                    }
                    summaries: list[str] = []
                    for tid in ticket_ids:
                        title = ticket_map.get(int(tid))
                        if title:
                            summaries.append(f"{tid}: {title}")
                    context["ticket_summaries"] = summaries
                    if context["ticket_id"] and not context["ticket_title"]:
                        context["ticket_title"] = ticket_map.get(int(context["ticket_id"]), "")
                elif context["ticket_id"] and not context["ticket_title"]:
                    ticket = session.query(KanbanTicket).filter(
                        KanbanTicket.id == context["ticket_id"]
                    ).first()
                    if ticket:
                        context["ticket_title"] = str(ticket.title or "").strip()
        except Exception:
            pass

    if not context["workflow_title"] and workflow_id:
        try:
            from distr.core.db import get_session
            from distr.core.db.workflow import AutoWorkflow

            with get_session() as session:
                workflow = session.query(AutoWorkflow).filter(
                    AutoWorkflow.id == workflow_id
                ).first()
                if workflow:
                    context["workflow_title"] = str(workflow.name or "").strip()
        except Exception:
            pass

    if not context["project_title"] and project_id:
        try:
            from distr.core.db import get_session
            from distr.core.db.projects import Project

            with get_session() as session:
                project = session.query(Project).filter(Project.id == project_id).first()
                if project:
                    context["project_title"] = str(project.name or "").strip()
        except Exception:
            pass

    return context


_INTERNAL_PROMPT_RE = re.compile(
    r"\[DECISIONS [A-Z ]+\]|\bDECISIONS DEVELOPMENT THREAD\b|\bWork as the active IDE coding agent\b|"
    r"\bUse the project tools directly\b|\bCompletion evidence:", re.I)
_USER_INSTRUCTION_RE = re.compile(r"Current user instruction:\s*\n(.*?)(?:\n\s*\nAttached files for this turn:|\Z)", re.S)


def _user_facing_instruction(raw: Any) -> str:
    """The user's own words from a harness prompt; never the internal preamble (audit 12 Nov, event 300185)."""
    text = str(raw or "").strip()
    if not text:
        return ""
    match = _USER_INSTRUCTION_RE.search(text)
    if match:
        return match.group(1).strip()
    if _INTERNAL_PROMPT_RE.search(text):
        return ""
    return text


def _initiative_context_line(context: dict[str, Any]) -> str:
    action_type = str(context.get("action_type") or "").strip()
    board = context.get("board_title") or (
        f"Board {context['board_id']}" if context.get("board_id") else "a board"
    )
    ticket_id = context.get("ticket_id")
    ticket_title = context.get("ticket_title") or ""
    ticket_count = len(context.get("ticket_ids") or [])
    ticket_summaries = [
        str(item).strip()
        for item in (context.get("ticket_summaries") or [])
        if str(item).strip()
    ]

    if action_type == "ticket_lane_move":
        lane = context.get("target_lane") or "In Progress"
        if ticket_count:
            noun = "ticket" if ticket_count == 1 else "tickets"
            if ticket_summaries:
                if ticket_count <= 3:
                    detail = ", ".join(ticket_summaries)
                else:
                    detail = ", ".join(ticket_summaries[:3]) + f" and {ticket_count - 3} more"
                return f"{ticket_count} {noun} on {board}: move to {lane} ({detail})"
            return f"{ticket_count} {noun} on {board}: move to {lane}"
        return f"Board change on {board}: move to {lane}"

    if action_type == "workflow_start":
        workflow = context.get("workflow_title") or f"Workflow {context.get('workflow_id')}"
        subject = f"{ticket_title}" if ticket_title else f"Ticket {ticket_id}"
        return f"Run {workflow} for {subject} on {board}"

    if action_type == "project_cli_task":
        project = context.get("project_title") or f"Project {context.get('project_id')}"
        subject = f"{ticket_title}" if ticket_title else f"Ticket {ticket_id}"
        return f"Run project task on {subject} for {project}"

    return f"Initiative action on {board}"


def _clean_telegram_line(text: str, max_len: int = 260) -> str:
    clean = re.sub(r"\s+", " ", str(text or "")).strip()
    clean = re.sub(r"\bPayload:\s*\{.*$", "", clean).strip()
    clean = clean.replace("[Initiative]", "").replace("[APPROVE]", "").replace("[ESCALATE]", "").strip()
    if len(clean) > max_len:
        clean = clean[: max_len - 3].rstrip() + "..."
    return clean


_WORKING_LANE_NAMES = {"in progress", "doing", "wip"}


def _lane_move_done_line(context: dict[str, Any]) -> str:
    """"Moved ticket 335, EFT banking details, to In Progress and started its timer." (single ticket only)"""
    from distr.core.initiative.approval_notice import ticket_label

    ids = context.get("ticket_ids") or []
    if len(ids) != 1:
        return ""
    lane = str(context.get("target_lane") or "").strip()
    if not lane:
        return ""
    timer = " and started its timer" if lane.lower() in _WORKING_LANE_NAMES else ""
    return f"Moved {ticket_label(ids[0], context.get('ticket_title') or '', closed=True)} to {lane}{timer}."


def _lane_move_ask(context: dict[str, Any], surface: str = "remote") -> str:
    """The plain-words ask for a lane move that does need approval (several tickets, or finishing work)."""
    from distr.core.initiative.approval_notice import compose_ask, ticket_label

    ids = context.get("ticket_ids") or []
    lane = str(context.get("target_lane") or "In Progress").strip()
    board = str(context.get("board_title") or "").strip()
    if len(ids) == 1:
        wants = f"move {ticket_label(ids[0], context.get('ticket_title') or '', closed=True)} to {lane}"
    elif ids:
        wants = f"move {len(ids)} tickets" + (f" on {board}" if board else "") + f" to {lane}"
    else:
        wants = f"move tickets" + (f" on {board}" if board else "") + f" to {lane}"
    return compose_ask(wants, why=("so I can start on it" if lane.lower() in _WORKING_LANE_NAMES else ""),
                       surface=surface)[0]


def _initiative_approval_text(
    action: ProposedAction,
    entry: DraftEntry,
    tier_name: str,
    context: dict[str, Any] | None = None,
) -> str:
    description = _svc()._clean_telegram_line(entry.description, 220)
    context = context or _svc()._derive_initiative_action_context(action)
    scope = _svc()._initiative_context_line(context)
    if entry.action_type == "ticket_lane_move":
        # Plain words: which ticket, what I want to do, how to answer. The scope line is the fallback.
        return _svc()._lane_move_ask(context, surface="telegram") if context.get("ticket_ids") else (
            "I found a board update that needs your approval:\n"
            f"- {scope}\n\n"
            f"Goal: {description}\n\n"
            "Reply approve or reject, or handle it in the app."
        )
    if entry.action_type == "workflow_start":
        return (
            "A workflow is ready to run, but I need your approval first:\n"
            f"- {scope}\n"
            f"- {description}\n\n"
            "Reply approve or reject, or handle it in the app."
        )
    if entry.action_type == "project_cli_task":
        return (
            "A project execution is ready, but I need your approval first:\n"
            f"- {scope}\n"
            f"- {description}\n\n"
            'You can say: "approve", "execute", or "run now".\n'
            "Reply approve or reject, or handle it in the app."
        )
    return (
        f"I need your approval before I do this ({tier_name}):\n"
        f"- {scope}\n"
        f"- {description}\n\n"
        "Reply approve or reject, or handle it in the app."
    )


def _initiative_update_text(text: str) -> str:
    clean = _svc()._clean_telegram_line(text, 360)
    if not clean:
        return ""
    clean = re.sub(r"(?i)^#+\s*quick check-?in\s*[-:]*\s*", "Quick check-in: ", clean).strip()
    if clean.lower().startswith(("i ", "i'", "i’ve", "i'll", "workflow", "ticket", "created", "started", "approved", "rejected")):
        return clean
    if clean.lower().startswith("quick check-in"):
        return clean
    return clean


def _planner_telegram_excerpt(markdown: str, max_len: int = 320) -> str:
    """Keep scheduled planner notifications readable in chat previews."""
    from distr.core.initiative.planners import tts_excerpt_from_markdown

    clean = tts_excerpt_from_markdown(markdown, max_len=max_len)
    clean = re.sub(r"\bHermes\b", "I", clean)
    return clean


def _planner_ready_text(scope_label: str, excerpt: str) -> str:
    if excerpt:
        return f"Your {scope_label} is ready in the app.\n\n{excerpt}"
    return f"Your {scope_label} is ready in the app."


def build_initiative_boundaries(settings: dict) -> dict:
    """Extract policy boundary flags from persisted Initiative settings."""
    return {
        "initiative_allow_telegram": settings.get("initiative_allow_telegram", False),
        "initiative_allow_routine_tasks": settings.get("initiative_allow_routine_tasks", False),
        "initiative_allow_ticket_lane_moves": settings.get("initiative_allow_ticket_lane_moves", False),
        "initiative_allow_workflow_start": settings.get("initiative_allow_workflow_start", False),
        "initiative_allow_project_cli": settings.get("initiative_allow_project_cli", False),
        "initiative_ask_external_comms": settings.get("initiative_ask_external_comms", True),
        "initiative_ask_file_changes": settings.get("initiative_ask_file_changes", True),
        "initiative_ask_sensitive": settings.get("initiative_ask_sensitive", True),
    }


def _seed_active_chat_with_thought(item: dict) -> None:
    """Seed the active conversational chat with a spoken initiative thought.

    Best-effort and fail-silent: lets the user immediately reply aloud ("tell me
    more about that") with the research context already in the thread.
    """
    try:
        from distr.core.initiative.service import get_initiative_service

        svc = get_initiative_service()
        chat_mgr = getattr(svc, "chat_manager", None) if svc is not None else None
        if chat_mgr is None:
            return
        current_chat = chat_mgr.get_current_chat()
        if not current_chat:
            return
        text = str(item.get("text") or "").strip()
        if not text:
            return
        rubric = item.get("rubric") if isinstance(item.get("rubric"), dict) else {}
        sources = [str(u).strip() for u in (rubric.get("sources") or []) if str(u).strip()]
        note = text
        if sources:
            note = f"{text}\n\nSources: " + ", ".join(sources[:3])
        chat_mgr.add_assistant_message(current_chat, note)
    except Exception:
        logger.debug("Initiative: could not seed active chat with spoken thought", exc_info=True)


def _deliver_suggestion(item: dict, settings: dict, *, interrupt: bool) -> str:
    """Show a suggestion in the assistant panel; speak it only when interrupting.

    Reuses the existing nudge store/panel so there is one place suggestions live,
    and the existing same-channel rule: if the interrupt channel cannot take it,
    it is kept in the app rather than pushed somewhere else.
    """
    from datetime import datetime

    from distr.core.initiative import channel_select

    now = datetime.now()
    ts = now.timestamp()
    kind = str(item.get("kind") or "idea")
    nudge = {
        "id": f"ambient-{int(ts)}-{abs(hash(kind)) % 100000}",
        "fp": f"ambient:{kind}",
        "area": "ambient",
        "project": "",
        "pinned": False,
        "kind": kind,
        "text": str(item.get("text") or "")[:300],
        "why": "noticed while you were working" if kind != "research-lead" else "researched quietly in the background",
        "created": now.astimezone().isoformat(timespec="minutes"),
        "created_ts": ts,
    }
    if interrupt:
        choice = channel_select.Choice("spoken", float(item.get("confidence") or 0), False, None,
                                       ["above the interrupt threshold"])
    else:
        choice = channel_select.Choice("in_app", float(item.get("confidence") or 0), False, None,
                                       ["quiet by default"])
    try:
        placed = channel_select.place([nudge], choice, settings, now=now, level="suggest")
        if interrupt and placed == "spoken":
            _seed_active_chat_with_thought(item)
        return placed
    except Exception:
        logger.warning("Initiative: could not place ambient suggestion", exc_info=True)
        return ""


def _maybe_suggest_from_desktop_awareness(settings: dict) -> None:
    """Ambient suggestions: observe -> assess -> speak. Fail-closed all the way."""
    if not bool(settings.get("initiative_recommendations")):
        return
    from distr.core.initiative.policy import migrate_initiative_level

    level = migrate_initiative_level(str(settings.get("initiative_level") or "operate"))
    if level == "observe":
        return
    try:
        from distr.core.initiative.value_monitor import _is_quiet_hours

        if _is_quiet_hours(settings):
            return
    except Exception:
        pass

    from distr.core.initiative import suggestion_store as store
    from distr.core.initiative.situation_log import summarise as situation_summary

    digest = situation_summary()
    if not digest:
        return

    # Visual tier: opt-in (initiative_awareness_depth == "visual") and rate-limited.
    # It only appends to the digest; a failure simply means no visual context.
    try:
        from distr.core.initiative import visual_context

        if visual_context.is_enabled(settings) and visual_context.due(settings):
            line = visual_context.visual_digest_line(settings)
            if line:
                digest = f"{digest}\n{line}"
    except Exception:
        logger.debug("Initiative: visual context skipped", exc_info=True)

    default_budget = 15 if level == "own" else 6
    try:
        budget = max(0, int(settings.get("initiative_suggestion_budget_per_day", default_budget)))
    except (TypeError, ValueError):
        budget = default_budget
    used_today = store.count_since(time.time() - 86400.0)
    budget_remaining = max(0, budget - used_today)
    default_threshold = 0.60 if level == "own" else 0.85
    try:
        threshold = float(settings.get("initiative_interrupt_threshold", default_threshold))
    except (TypeError, ValueError):
        threshold = default_threshold

    # Enrich the digest with compact personal/project context so the assessor
    # knows who the owner is and what they are pursuing, not just window titles.
    try:
        from distr.core.initiative.context import ContextAssembler

        ctx_summary = ContextAssembler().build_compact_owner_context(max_chars=600)
        if ctx_summary:
            digest = f"OWNER CONTEXT:\n{ctx_summary}\n\nCURRENT ACTIVITY:\n{digest}"
    except Exception:
        pass

    # Muted kinds go into the prompt AND are checked again below: the model is told
    # to avoid them, but a near-synonym kind must not sneak past on wording alone.
    muted = store.muted_kinds()

    from distr.core.initiative.assessor import assess

    assessment = assess(
        digest,
        settings=settings,
        recent_suggestions=store.recent_texts(limit=10),
        avoid_kinds=muted,
    )
    if assessment is None:
        return
    if store.is_muted(assessment.get("kind")):
        logger.info("Initiative: suggestion kind %r is muted; dropped", assessment.get("kind"))
        return

    # Dedup against the same store the rest of Initiative uses, so a suggestion is
    # not repeated inside the window even if the assessor words it differently.
    from distr.core.initiative.notice_dedup import should_post

    dedup_window_s = 4 * 60 * 60 if level == "own" else 24 * 60 * 60

    def known(key: str) -> bool:
        return not should_post(key, fingerprint=key, window_sec=dedup_window_s)

    from distr.core.initiative.suggestion_gate import MIN_SPEAK_CONFIDENCE, gate

    min_speak = 0.35 if level == "own" else MIN_SPEAK_CONFIDENCE
    inbox, interrupts = gate(
        [assessment],
        interrupt_threshold=threshold,
        budget_remaining=budget_remaining,
        seen=known,
        min_speak=min_speak,
    )
    if not inbox:
        return

    item = inbox[0]
    store.add(
        kind=item.get("kind"),
        text=item.get("text"),
        confidence=item.get("confidence"),
        rubric=item.get("rubric"),
        provider=str(item.get("provider") or ""),
        model=str(item.get("model") or ""),
    )
    store.prune()

    interrupting = bool(interrupts)
    channel = _svc()._deliver_suggestion(item, settings, interrupt=interrupting)
    logger.info(
        "Initiative suggestion (%s, kind=%s, confidence=%.2f, channel=%s): %s",
        "INTERRUPT" if interrupting else "inbox",
        item.get("kind"),
        float(item.get("confidence") or 0),
        channel or "none",
        str(item.get("text") or "")[:160],
    )


class _InitiativeQtBridge(QObject):
    """Bridge signals so timer mutations always execute on Qt thread."""
    reset_idle_timer_requested = pyqtSignal()


# ---------------------------------------------------------------------------
# LLM model resolution (shared with workflow/planning.py)
# ---------------------------------------------------------------------------

def _litellm_model(provider: str, model: str, settings: dict) -> str:
    """Map provider + model to a litellm model string."""
    p = provider.strip().lower()
    if p == "ollama":
        base = settings.get("ollama_url", "http://localhost:11434").rstrip("/")
        import os
        os.environ.setdefault("OLLAMA_API_BASE", base)
        return f"ollama/{model}" if model else "ollama/llama3.2"
    if p == "openai":
        return model or "gpt-4o-mini"
    if p == "anthropic":
        return model or "claude-3-5-sonnet-20241022"
    if p == "groq":
        return f"groq/{model}" if model else "groq/llama-3.1-70b-versatile"
    if p == "openrouter":
        return f"openrouter/{model}" if model else "openrouter/openai/gpt-4o-mini"
    if p in ("kilocode", "kilo"):
        return model or "kilocode/kilocode"
    if p == "gemini":
        return f"gemini/{model}" if model else "gemini/gemini-2.5-flash"
    if p == "nvidia":
        return f"nvidia/{model}" if model else "nvidia/meta/llama-3.3-70b-instruct"
    # Fallback
    return f"ollama/{model}" if model else "ollama/llama3.2"


# ---------------------------------------------------------------------------
# Initiative Service
# ---------------------------------------------------------------------------
