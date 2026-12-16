"""Workspace tools for chat agents: Calendar blocks, Snippets, Development overview, message_agent.

Every call is checked against the calling agent's capability set
(distr.core.agent_capabilities). Deletes always need the user's in-chat confirmation.
The calling agent is the one loaded in the live runtime (else the primary).
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from typing import Any, Literal, Optional

from langchain_core.tools import BaseTool
from pydantic import BaseModel, Field

from distr.core.agent_capabilities import confirm_destructive, denied

logger = logging.getLogger(__name__)

_ACTION_CAPABILITY = {"list": "read", "get": "read", "create": "create", "update": "update", "delete": "delete"}


def _caller(agent_id: Optional[int]) -> Optional[int]:
    if agent_id is not None:
        return agent_id
    from distr.core.agent_capabilities import UNKNOWN_AGENT
    from distr.core.agent_groups import current_agent_id

    try:
        return current_agent_id(strict=True)
    except Exception:
        return UNKNOWN_AGENT  # every capability check on it refuses


def _guard(action: str, agent_id: Optional[int]) -> str:
    capability = _ACTION_CAPABILITY.get(action)
    if capability is None:
        return f"Unknown action {action!r}."
    return denied(agent_id, capability)


def _dt(value: str) -> datetime:
    return datetime.fromisoformat(str(value).replace("Z", "")).replace(microsecond=0)


# ---------------------------------------------------------------------------
# Calendar (schedule blocks shown on /calendar)
# ---------------------------------------------------------------------------

def calendar_op(action: str, *, agent_id: Optional[int] = None, start: str = "", end: str = "",
                block_id: Optional[int] = None, title: Optional[str] = None, project_id: Optional[int] = None,
                confirm=None) -> str:
    from distr.core.db import get_session
    from distr.core.db.schedule_blocks import ScheduleBlock
    from distr.core.services import schedule_blocks as svc

    agent_id = _caller(agent_id)
    refusal = _guard(action, agent_id)
    if refusal:
        return refusal
    with get_session() as session:
        if action == "list":
            start_dt = _dt(start) if start else datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
            end_dt = _dt(end) if end else start_dt + timedelta(days=7)
            blocks = svc.blocks_for_range(session, start_dt, end_dt)
            rows = [svc.serialize_block(session, b, extend_running_end=True) for b in blocks]
            return json.dumps({"blocks": [{k: r.get(k) for k in ("id", "title", "start_at", "end_at", "project_id")}
                                          for r in rows]}, default=str)
        if action == "create":
            if not start or not end:
                return "Give start and end (ISO datetime) for the new block."
            block = svc.create_block(session, title=title or "Untitled block", start_at=start, end_at=end,
                                     board_id=None, board_provider="local", external_board_id=None,
                                     ticket_id=None, external_ticket_key=None, project_id=project_id)
            return f"Created calendar block {block.id}: {block.title} {block.start_at}–{block.end_at}."
        block = session.query(ScheduleBlock).filter(ScheduleBlock.id == int(block_id or 0)).first()
        if not block:
            return "Calendar block not found."
        if action == "get":
            return json.dumps(svc.serialize_block(session, block), default=str)
        if action == "update":
            changes = {k: v for k, v in {"title": title, "start_at": start or None, "end_at": end or None,
                                         "project_id": project_id}.items() if v is not None}
            svc.update_block(session, block, changes)
            return f"Updated calendar block {block.id}."
        if action == "delete":
            if not (confirm or (lambda _s: False))(f"Delete calendar block {block.id} “{block.title}”?"):
                return f"Not deleted: {_owner()} did not approve it (or did not answer within 15 minutes). Do not retry."
            session.delete(block)
            session.commit()
            return f"Deleted calendar block {block.id}."
    return f"Unknown action {action!r}."


# ---------------------------------------------------------------------------
# Snippets
# ---------------------------------------------------------------------------

def snippets_op(action: str, *, agent_id: Optional[int] = None, snippet_id: Optional[int] = None,
                title: Optional[str] = None, text: Optional[str] = None, confirm=None) -> str:
    from distr.core.db import Snippet, get_session

    agent_id = _caller(agent_id)
    refusal = _guard(action, agent_id)
    if refusal:
        return refusal
    with get_session() as session:
        if action == "list":
            rows = session.query(Snippet).order_by(Snippet.modified_date.desc()).limit(100).all()
            return json.dumps([{"id": s.id, "title": s.title or "", "preview": (s.description or "")[:120]} for s in rows])
        if action == "create":
            if not (text or "").strip():
                return "Give the snippet text."
            from distr.core.settings import load_settings_from_db
            from distr.gui.web.routes.settings.snippets import (
                _next_default_remote_hotkey, _notify_snippet_hotkeys_changed, _snippet_title,
                _validate_snippet_remote_hotkey)

            hotkey = _validate_snippet_remote_hotkey(_next_default_remote_hotkey(session, Snippet),
                                                     settings=load_settings_from_db(),
                                                     existing_snippets=session.query(Snippet).all())
            snippet = Snippet(title=title or _snippet_title(text), description=text,
                              additional_trigger_words="[]", remote_hotkey=hotkey)
            session.add(snippet)
            session.commit()
            _notify_snippet_hotkeys_changed()
            return f"Created snippet {snippet.id}: {snippet.title}."
        snippet = session.query(Snippet).filter(Snippet.id == int(snippet_id or 0)).first()
        if not snippet:
            return "Snippet not found."
        if action == "get":
            return json.dumps({"id": snippet.id, "title": snippet.title or "", "text": snippet.description or ""})
        if action == "update":
            if title is not None:
                snippet.title = title
            if text is not None:
                snippet.description = text
            session.commit()
            return f"Updated snippet {snippet.id}."
        if action == "delete":
            if not (confirm or (lambda _s: False))(f"Delete snippet {snippet.id} “{snippet.title}”?"):
                return f"Not deleted: {_owner()} did not approve it (or did not answer within 15 minutes). Do not retry."
            session.delete(snippet)
            session.commit()
            return f"Deleted snippet {snippet.id}."
    return f"Unknown action {action!r}."


# ---------------------------------------------------------------------------
# Development (read only)
# ---------------------------------------------------------------------------

def development_overview(*, agent_id: Optional[int] = None, project_id: Optional[int] = None, limit: int = 20) -> str:
    from distr.core.db import Chat, get_session
    from distr.core.db.projects import Project
    from distr.core.db.workflow import DevelopmentWorkItem

    refusal = denied(_caller(agent_id), "read")
    if refusal:
        return refusal
    limit = max(1, min(int(limit or 20), 50))
    with get_session() as session:
        projects = (session.query(Project).filter(Project.deleted_at.is_(None))
                    .order_by(Project.position, Project.id).all())
        items_q = session.query(DevelopmentWorkItem)
        if project_id:
            items_q = items_q.filter(DevelopmentWorkItem.project_id == int(project_id))
        items = items_q.order_by(DevelopmentWorkItem.modified_at.desc()).limit(limit).all()
        titles = {c.id: c.title for c in session.query(Chat.id, Chat.title)
                  .filter(Chat.id.in_([i.chat_id for i in items])).all()} if items else {}
        names = {p.id: p.name for p in projects}
        return json.dumps({
            "projects": [{"id": p.id, "name": p.name, "in_use": bool(p.in_use), "board": p.board_name or ""}
                         for p in projects],
            "threads": [{"thread_id": i.chat_id, "title": titles.get(i.chat_id) or i.ticket_title or "",
                         "project": names.get(i.project_id, ""), "ticket": i.ticket_key or "",
                         "lane": i.ticket_lane or "", "timer_running": not bool(i.time_paused),
                         "time_seconds": int(i.time_accumulated_seconds or 0),
                         "updated": i.modified_at.isoformat() if i.modified_at else None} for i in items],
        }, default=str)


# ---------------------------------------------------------------------------
# LangChain tools
# ---------------------------------------------------------------------------


def _owner() -> str:
    from distr.core.agent.owner_identity import owner_label

    return owner_label()

class _ConfirmingTool(BaseTool):
    event_queue: Optional[Any] = Field(default=None, exclude=True)
    command_queue: Optional[Any] = Field(default=None, exclude=True)
    confirmation_results_dict: Optional[Any] = Field(default=None, exclude=True)

    def __init__(self, event_queue=None, command_queue=None, confirmation_results_dict=None, **kwargs):
        super().__init__(**kwargs)
        self.event_queue = event_queue
        self.command_queue = command_queue
        self.confirmation_results_dict = confirmation_results_dict

    def _confirm(self, summary: str) -> bool:
        # In-chat Approve/Deny card; fails closed (no Qt dialog).
        return confirm_destructive(summary, tool=getattr(self, "name", "chat_agent"), action="delete")


class CalendarInput(BaseModel):
    action: Literal["list", "get", "create", "update", "delete"] = Field(description="What to do.")
    start: str = Field(default="", description="ISO start (list range start, or block start).")
    end: str = Field(default="", description="ISO end (list range end, or block end).")
    block_id: Optional[int] = Field(default=None, description="Block id for get/update/delete.")
    title: Optional[str] = Field(default=None, description="Block title for create/update.")
    project_id: Optional[int] = Field(default=None, description="Optional project to link.")


class CalendarBlocksTool(_ConfirmingTool):
    name: str = "calendar_blocks"
    description: str = ("Read and manage the user's Decisions Calendar (the /calendar time blocks): list a date range, "
                        "get, create, update or delete a block. Deletes ask the user to confirm.")
    args_schema: type[BaseModel] = CalendarInput

    def _run(self, action: str = "list", start: str = "", end: str = "", block_id: Optional[int] = None,
             title: Optional[str] = None, project_id: Optional[int] = None, **_: Any) -> str:
        try:
            return calendar_op(action, start=start, end=end, block_id=block_id, title=title,
                               project_id=project_id, confirm=self._confirm)
        except ValueError as exc:
            return f"Calendar error: {exc}"


class SnippetsInput(BaseModel):
    action: Literal["list", "get", "create", "update", "delete"] = Field(description="What to do.")
    snippet_id: Optional[int] = Field(default=None, description="Snippet id for get/update/delete.")
    title: Optional[str] = Field(default=None, description="Title (trigger word).")
    text: Optional[str] = Field(default=None, description="Snippet text.")


class SnippetsTool(_ConfirmingTool):
    name: str = "snippets"
    description: str = ("Read and manage the user's text Snippets: list, get, create, update or delete. "
                        "Deletes ask the user to confirm.")
    args_schema: type[BaseModel] = SnippetsInput

    def _run(self, action: str = "list", snippet_id: Optional[int] = None, title: Optional[str] = None,
             text: Optional[str] = None, **_: Any) -> str:
        try:
            return snippets_op(action, snippet_id=snippet_id, title=title, text=text, confirm=self._confirm)
        except Exception as exc:
            return f"Snippets error: {str(exc)[:200]}"


class DevelopmentOverviewInput(BaseModel):
    project_id: Optional[int] = Field(default=None, description="Limit threads to one project.")
    limit: int = Field(default=20, ge=1, le=50, description="How many recent threads.")


class DevelopmentOverviewTool(BaseTool):
    name: str = "development_overview"
    description: str = ("Read-only view of the Development environment: projects, recent Development threads "
                        "and their work items (ticket, lane, timer, time spent).")
    args_schema: type[BaseModel] = DevelopmentOverviewInput

    def _run(self, project_id: Optional[int] = None, limit: int = 20, **_: Any) -> str:
        return development_overview(project_id=project_id, limit=limit)


class MessageAgentInput(BaseModel):
    agent: str = Field(
        default="",
        description="The other agent's name (or id). Optional or 'all' when posting to a shared group_id.",
    )
    message: str = Field(default="", description="What to say or ask. Required for a single message.")
    group_id: Optional[int] = Field(
        default=None,
        description="Optional agent group chat id so the exchange happens inside that shared group.",
    )
    tasks: Optional[list[dict[str, Any]]] = Field(
        default=None,
        description=(
            "Optional list of parallel delegations [{'agent': '<name>', 'message': '<task>'}] "
            "to run multiple peer agents concurrently."
        ),
    )


class MessageAgentTool(BaseTool):
    name: str = "message_agent"
    description: str = ("Send a message to another Decisions agent (by name), post inside a shared group (with group_id), "
                        "or fan out multiple independent tasks concurrently across several peer agents (with tasks=[...]). "
                        "Exchanges are saved in the shared thread. Use when the user asks you to ask, tell, check with, "
                        "or delegate work to one or more other agents.")
    args_schema: type[BaseModel] = MessageAgentInput
    event_queue: Optional[Any] = Field(default=None, exclude=True)

    def __init__(self, event_queue=None, **kwargs):
        super().__init__(**kwargs)
        self._event_queue = event_queue

    def _emit(self, payload: dict) -> None:
        """Forward another agent's progress to the UI while we wait on it."""
        q = self._event_queue
        if q is None:
            return
        try:
            q.put(("agent_reply_progress", dict(payload)), block=False)
        except Exception:
            pass

    def _run(
        self,
        agent: str = "",
        message: str = "",
        group_id: Optional[int] = None,
        tasks: Optional[list[dict[str, Any]]] = None,
        **_: Any,
    ) -> str:
        from distr.core.agent_groups import GroupError, current_agent_id, dispatch_agents, message_agent

        sender = current_agent_id()
        if not sender:
            return "No current agent to send from."
        if tasks:
            try:
                results = dispatch_agents(sender, tasks, group_id=group_id, emit=self._emit)
            except GroupError as exc:
                return str(exc)
            lines = []
            for res in results:
                if res.get("error"):
                    lines.append(f"- {res['agent_name']} could not reply: {res['reply']}")
                else:
                    lines.append(f"- {res['agent_name']} replied: {res['reply']}")
            return "\n".join(lines)
        try:
            result = message_agent(sender, agent, message, group_id=group_id, emit=self._emit)
        except GroupError as exc:
            return str(exc)
        if result["error"]:
            return f"{result['agent_name']} could not reply: {result['reply']}"
        all_replies = result.get("all_replies") or []
        if len(all_replies) > 1:
            if not str(agent or "").strip() or str(agent or "").strip().lower() in {"all", "everyone", "group", "@all", "@everyone"}:
                return "\n".join(
                    f"- {r['agent_name']} {'could not reply' if r.get('error') else 'replied'}: {r['content']}"
                    for r in all_replies
                )
            lines = [f"{result['agent_name']} replied: {result['reply']}"]
            for extra in all_replies:
                if int(extra.get("agent_id") or 0) == int(result.get("agent_id") or 0) and extra.get("content") == result.get("reply"):
                    continue
                lines.append(
                    f"- {extra['agent_name']} {'could not reply' if extra.get('error') else 'also replied'}: {extra['content']}"
                )
            return "\n".join(lines)
        return f"{result['agent_name']} replied: {result['reply']}"


class DelegateToDevelopmentInput(BaseModel):
    prompt: str = Field(description="Complete task instruction for Development.")
    project: str = Field(
        default="",
        description="Optional target project ID or name. If omitted, inferred from the prompt.",
    )
    autonomy_level: str = Field(
        default="orchestrate",
        description="Development run mode: 'orchestrate' (default), 'full', 'plan', or 'goal'.",
    )
    thread_id: Optional[int] = Field(
        default=None,
        description="Optional existing Development thread ID to continue.",
    )


def delegate_to_development_work(
    prompt: str,
    *,
    project: str = "",
    autonomy_level: str = "orchestrate",
    thread_id: Optional[int] = None,
    _send: Any = None,
) -> dict[str, Any]:
    """Create or continue a Development thread and dispatch work into it."""
    clean_prompt = str(prompt or "").strip()
    if not clean_prompt:
        return {"ok": False, "error": "A non-empty prompt is required to delegate to Development."}

    from distr.core.db import Chat, get_session
    from distr.core.db.projects import Project
    from distr.core.laya_submissions import classify, load_project_candidates
    from distr.core.workflow.development_control import update_thread_controls
    from distr.core.workflow.development_threads import (
        development_thread_metadata,
        ensure_development_thread,
        normalize_autonomy_level,
    )
    from distr.core.workflow.oracle_thread_handoff import send_instruction_to_thread

    mode = normalize_autonomy_level(autonomy_level) or "orchestrate"
    if mode not in {"orchestrate", "full", "plan", "goal"}:
        mode = "orchestrate"

    resolved_project_id: Optional[int] = None
    resolved_project_name = ""
    tid = int(thread_id) if thread_id is not None else None

    with get_session() as db:
        if tid is not None:
            chat = db.get(Chat, tid)
            meta = development_thread_metadata(chat) if chat and chat.parent_id is None else {}
            if not meta:
                return {"ok": False, "error": f"Development thread {tid} not found."}
            resolved_project_id = int(chat.project_id) if chat.project_id is not None else None
            if resolved_project_id is not None:
                proj_obj = db.get(Project, resolved_project_id)
                resolved_project_name = str(getattr(proj_obj, "name", "") or "")
        else:
            raw_proj = str(project or "").strip()
            active_projects = db.query(Project).filter(Project.deleted_at.is_(None)).all()
            chosen: Optional[Project] = None
            if raw_proj:
                if raw_proj.isdigit():
                    chosen = next((p for p in active_projects if int(p.id) == int(raw_proj)), None)
                if chosen is None:
                    lowered = raw_proj.lower()
                    chosen = next((p for p in active_projects if str(p.name or "").strip().lower() == lowered), None)
                if chosen is None:
                    lowered = raw_proj.lower()
                    chosen = next((p for p in active_projects if lowered in str(p.name or "").strip().lower()), None)
                if chosen is None:
                    return {"ok": False, "error": f"No active project matched {raw_proj!r}."}
                resolved_project_id = int(chosen.id)
                resolved_project_name = str(chosen.name or "")
            else:
                candidates = load_project_candidates(db)
                if candidates:
                    route = classify(clean_prompt, candidates)
                    resolved_project_id = route.project_id
                    resolved_project_name = str(route.project_name or "")
            if resolved_project_id is None:
                return {
                    "ok": False,
                    "error": "Could not identify a target project for this task. Specify `project` by name or ID.",
                }

    if tid is None:
        title = clean_prompt.splitlines()[0][:72] or "Delegated Development Task"
        tid = ensure_development_thread(
            title=title,
            project_id=resolved_project_id,
            starting_question=None,
            source_type="prompt",
        )

    update_thread_controls(int(tid), autonomy_level=mode)
    sender = _send or send_instruction_to_thread
    dispatch = sender(int(tid), clean_prompt) or {}
    if dispatch.get("error"):
        return {
            "ok": False,
            "thread_id": int(tid),
            "project_name": resolved_project_name,
            "autonomy_level": mode,
            "error": str(dispatch["error"]),
        }
    return {
        "ok": True,
        "thread_id": int(tid),
        "project_id": resolved_project_id,
        "project_name": resolved_project_name,
        "autonomy_level": mode,
        "started": bool(dispatch.get("started", True)),
        "url": f"/development?chat_id={int(tid)}",
    }


class DelegateToDevelopmentTool(BaseTool):
    name: str = "delegate_to_development"
    description: str = (
        "Delegate a coding, debugging, review, or multi-step software task into a durable Development thread "
        "(defaulting to Thread Orchestrator Mode so coding subagents coordinate the work). Returns the thread ID and /development?chat_id=... link."
    )
    args_schema: type[BaseModel] = DelegateToDevelopmentInput

    def _run(
        self,
        prompt: str,
        project: str = "",
        autonomy_level: str = "orchestrate",
        thread_id: Optional[int] = None,
        **_: Any,
    ) -> str:
        res = delegate_to_development_work(
            prompt,
            project=project,
            autonomy_level=autonomy_level,
            thread_id=thread_id,
        )
        if not res.get("ok"):
            return f"Development delegation error: {res.get('error') or 'unknown error'}"
        proj_label = res.get("project_name") or f"project {res.get('project_id')}"
        return (
            f"Delegated to Development thread {res['thread_id']} ({proj_label}, mode={res['autonomy_level']}). "
            f"Open: {res['url']}"
        )


# ---------------------------------------------------------------------------
# Browser for Chat agents: the Development structured browser on the signed-in
# ~/.decisions/chrome-profile, headless unless asked. Never the Decisions app,
# never password fields; submits/purchase-like clicks need the user's confirmation.
# ---------------------------------------------------------------------------

BROWSER_READ_ACTIONS = {"open", "navigate", "extract", "screenshot", "close"}


def _plain_browser_summary(agent_name: str, action: str, kwargs: dict, page: Optional[str] = None) -> str:
    element = kwargs.get("selector") or "the page"
    where = page or kwargs.get("url") or "the current page"
    if action == "type":
        text = (kwargs.get("text") or "")[:200]
        tail = " and press Enter (submit)" if kwargs.get("submit") else ""
        return f"{agent_name} wants to type “{text}” into {element} on {where}{tail}."
    if action == "click":
        return f"{agent_name} wants to click {element} on {where}."
    return f"{agent_name} wants to {action} {element} on {where}."


def _agent_name(agent_id: Optional[int]) -> str:
    try:
        from distr.core.db import ChatAgent, get_session

        with get_session() as session:
            agent = session.get(ChatAgent, int(agent_id)) if agent_id and agent_id > 0 else None
            return agent.name if agent else "The agent"
    except Exception:
        return "The agent"


def chat_browser(action: str, *, agent_id: Optional[int] = None, approve=None, transport=None,
                 chat_id: Optional[int] = None, **kwargs) -> dict:
    """Structured browser for Chat agents.

    approve(tool, action, args, summary, details) -> Decision/bool; defaults to the
    in-chat Approve/Deny card. Any error or missing answer means no.
    """
    from distr.core.agent_capabilities import browser_policy
    from distr.core.chat_approvals import request_in_chat, sensitive_ask_enabled
    from distr.core.workflow import dev_browser_tools as dbt

    agent_id = _caller(agent_id)
    mutating = action not in BROWSER_READ_ACTIONS or bool(kwargs.get("submit"))
    policy = browser_policy(agent_id, mutating=mutating)
    if policy == "deny":
        return {"ok": False, "summary": denied(agent_id, "read") or "Not permitted: this agent cannot use the browser."}

    def ask(tool, act, args, summary, details):
        try:
            if approve is not None:
                result = approve(tool, act, args, summary, details)
            else:
                result = request_in_chat(tool, act, args, summary, details, chat_id=chat_id)
        except Exception:
            logger.warning("browser approval failed; refusing", exc_info=True)
            return False, f"Not done: the approval could not be completed ({summary}). Do not retry."
        ok = bool(getattr(result, "approved", result) is True)
        message = getattr(result, "message", "") or ("" if ok else f"{_owner()} did not approve: {summary}. Do not retry.")
        return ok, message

    name = _agent_name(agent_id)
    pre_approved = False
    if policy == "confirm":
        summary = _plain_browser_summary(name, action, kwargs)
        args = {k: kwargs.get(k) for k in ("url", "selector", "text", "submit") if kwargs.get(k) is not None}
        ok, message = ask("web_browser", action, {"agent_id": agent_id, **args}, summary,
                          {"agent": name, "action": action, **args})
        if not ok:
            return {"ok": False, "summary": message}
        pre_approved = True
    ask_sensitive = sensitive_ask_enabled()

    def gate(tool, act, args, approval_id, summary, details=None, **_):
        if pre_approved or not ask_sensitive:
            return None
        page = (details or {}).get("page") or (args or {}).get("page")
        element = (details or {}).get("element") or (details or {}).get("field") or {}
        label = (element.get("text") or (args or {}).get("selector") or "an element")[:80]
        if act == "submit":
            plain = f"{name} wants to type “{(args or {}).get('text') or ''}” into {label} and submit it on {page}."
        else:
            plain = f"{name} wants to click “{label}” on {page}."
        ok, message = ask(tool, act, {**(args or {}), "agent_id": agent_id}, plain, {"agent": name, **(details or {})})
        if ok:
            return None
        return {"ok": False, "tool": tool, "summary": message, "artifacts": [], "needs_approval": False}

    settings = dict(dbt._settings())
    settings["dev_browser_enabled"] = True  # Chat access only; the user's Development setting is unchanged
    from pathlib import Path

    previous = dbt.transport
    if transport is not None:
        dbt.transport = transport
    try:
        return dbt.browser(action, settings=settings, gate=gate, project_folder=str(Path.home()), **kwargs)
    except Exception as exc:
        logger.warning("chat browser failed", exc_info=True)
        return {"ok": False, "summary": f"Browser error: {exc}"}
    finally:
        dbt.transport = previous


class ChatBrowserInput(BaseModel):
    action: Literal["open", "navigate", "click", "type", "extract", "screenshot", "close"]
    url: Optional[str] = Field(default=None, description="For open/navigate.")
    selector: Optional[str] = Field(default=None, description="Playwright selector for click/type/extract.")
    text: Optional[str] = Field(default=None, description="Text to type.")
    submit: bool = Field(default=False, description="Press Enter after typing (needs approval).")
    mode: Literal["text", "links", "html"] = Field(default="text", description="extract mode")
    headed: bool = Field(default=False, description="Show the window. Only when the user asks to see it.")


class ChatBrowserTool(_ConfirmingTool):
    name: str = "web_browser"
    description: str = ("Use a real Chrome (the signed-in Decisions profile, so logins persist): open/navigate a URL, "
                        "extract text/links, screenshot, click, type, close. Headless unless the user asks to see it "
                        "(headed=true). Never types passwords; submits and purchase-like clicks ask the user first.")
    args_schema: type[BaseModel] = ChatBrowserInput

    def _run(self, action: str = "open", url: Optional[str] = None, selector: Optional[str] = None,
             text: Optional[str] = None, submit: bool = False, mode: str = "text", headed: bool = False,
             **_: Any) -> str:
        result = chat_browser(action, url=url, selector=selector, text=text,
                              submit=submit, mode=mode, headed=headed)
        body = {k: v for k, v in result.items() if k in ("summary", "url", "title", "text", "links", "artifacts")}
        return json.dumps(body, default=str)[:12000]

    def _confirm_action(self, summary: str) -> bool:
        from distr.core.agent_capabilities import request_confirmation

        return request_confirmation("Allow browser action", summary, tool="web_browser", action="confirm")
