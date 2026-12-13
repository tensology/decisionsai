"""Explicit orchestrator access to the Development workspace.

This tool never reads an ambient current Chat id. Every mutating thread action
requires a Development thread id, and each list response declares its surface.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import time
from typing import Any, Optional

from langchain.tools import BaseTool
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


_DELETE_CONFIRMATIONS: dict[str, tuple[float, str, str, bool]] = {}
_DELETE_CONFIRMATION_TTL_SECONDS = 120.0


class DevelopmentControlInput(BaseModel):
    action: str = Field(
        default="list_threads",
        description=(
            "Action: list_threads, get_thread, create_thread, send_instruction, fork_thread, "
            "archive_thread, delete_thread, thread_state, set_thread_state, run_status, run_control, list_workflows, list_automations, "
            "get_automation, create_automation, update_automation, pause_automation, resume_automation, "
            "run_automation, delete_automation, import_automations, check_incoming, harvest_proposals, list_proposals, "
            "list_dismissed_proposals, accept_proposal, queue_proposal, run_proposal, dismiss_proposal, "
            "restore_proposal, or list_reports."
        ),
    )
    thread_id: Optional[int] = None
    workflow_id: Optional[int] = None
    run_id: Optional[int] = None
    operation: str = ""
    project_id: Optional[int] = None
    title: str = ""
    instruction: str = ""
    automation_id: Optional[str] = None
    proposal_id: str = Field(default="", description="Proposal id, dismissal key, or numeric request id (e.g. 'tensology:182' or '182').")
    query: str = Field(default="", description="Optional search text to match a proposal by title, project, or summary (e.g. 'Storefront').")
    refresh: bool = Field(default=False, description="list_proposals: force a fresh remote + local scan before listing.")
    accept: bool = Field(default=False, description="restore_proposal: immediately accept/open a Development thread after restoring.")
    start_work: bool = Field(default=False, description="accept_proposal / restore_proposal: start Development execution immediately after opening the proposal thread.")
    schedule: dict[str, Any] = Field(default_factory=dict)
    status: str = ""
    provider: str = ""
    model: str = ""
    reasoning_effort: str = ""
    fallback_provider: str = ""
    fallback_model: str = ""
    sources: list[str] = Field(default_factory=list)
    archived: bool = True
    delete_linked_ticket: bool = True
    confirm: bool = False
    confirmation_token: str = ""
    start: bool = Field(default=True, description="create_thread: also start running the instruction (default true).")
    limit: int = Field(default=50, ge=1, le=200)


class DevelopmentControlTool(BaseTool):
    name: str = "development_control"
    description: str = (
        "Inspect and manage the DecisionsAI Development workspace from desktop, remote app, or Telegram. "
        "Use this for Development threads, workflows, automations, Incoming messages, Incoming proposals, and Reports. "
        "You HAVE full permission and controls to manage Incoming proposals directly on the user's instruction: "
        "harvest_proposals (scan/refresh fresh proposals), list_proposals (read out pending proposals), "
        "list_dismissed_proposals (find dismissed proposals), accept_proposal / queue_proposal (create thread/ticket), "
        "run_proposal (accept and start work immediately with start_work=true), dismiss_proposal (dismiss an active proposal), "
        "and restore_proposal (restore a dismissed proposal, optionally with accept=true or start_work=true to run it immediately). "
        "Never tell the user that proposals can only be dismissed or accepted by tapping a UI card. "
        "For scheduled or recurring agent tasks, use this tool to create, inspect, edit, pause, resume, run, or delete the automation. "
        "Automation deletion is completed from the three-dot UI or the automation-owned thread after verified later-turn user confirmation. "
        "Use kanban_ticket for boards/tickets and terminal_overview for project terminals. "
        "For thread and workflow run controls, first inspect the exact target. Use thread_state or run_status. "
        "To clear or cancel, request explicit confirmation naming the action and target ID. "
        "Never use Chat load/send endpoints for a Development thread. "
        "Create a Development thread only for an instruction that changes or produces project work. "
        "To continue an EXISTING Development thread (e.g. 'put this in the Decisions thread'), call "
        "send_instruction with its thread_id (use the current Development thread from the Oracle context, or list_threads). "
        "create_thread with an instruction starts the run immediately. Never use new_agent_conversation for Development threads. "
        "Questions, stories, and status checks stay in the current chat, even when they mention a project."
    )
    args_schema: type[BaseModel] = DevelopmentControlInput

    def _json(self, payload: Any) -> str:
        return json.dumps(payload, ensure_ascii=False, default=str)

    def _require_thread_id(self, thread_id: Optional[int]) -> int:
        if thread_id is None or int(thread_id) <= 0:
            raise ValueError("An explicit Development thread_id is required.")
        return int(thread_id)

    def _deletion_challenge(self, action: str, target: str, delete_linked_ticket: bool) -> str:
        now = time.monotonic()
        for token, record in list(_DELETE_CONFIRMATIONS.items()):
            if record[0] <= now:
                _DELETE_CONFIRMATIONS.pop(token, None)
        token = secrets.token_urlsafe(24)
        _DELETE_CONFIRMATIONS[token] = (
            now + _DELETE_CONFIRMATION_TTL_SECONDS,
            action,
            target,
            bool(delete_linked_ticket),
        )
        return token

    def _consume_deletion_challenge(
        self,
        token: str,
        action: str,
        target: str,
        delete_linked_ticket: bool,
    ) -> bool:
        record = _DELETE_CONFIRMATIONS.pop(str(token or ""), None)
        if record is None:
            return False
        expires_at, expected_action, expected_target, expected_delete_ticket = record
        return (
            expires_at > time.monotonic()
            and expected_action == action
            and expected_target == target
            and expected_delete_ticket == bool(delete_linked_ticket)
        )

    @staticmethod
    def _normalize_proposal_ref(value: str) -> str:
        raw = str(value or "").strip()
        if not raw:
            return ""
        cleaned = re.sub(r"^(?:proposal|request|ticket)\s*#?\s*", "", raw, flags=re.IGNORECASE).strip()
        return cleaned.lstrip("#").strip()

    @classmethod
    def _proposal_row_matches_id(cls, row: dict[str, Any], target_id: str) -> bool:
        raw = str(target_id or "").strip()
        norm = cls._normalize_proposal_ref(raw)
        if not norm:
            return False
        candidates = {
            str(row.get("id") or "").strip(),
            str(row.get("review_key") or "").strip(),
            str(row.get("dedupe_key") or "").strip(),
            str(row.get("tensology_request_id") or "").strip(),
            str(row.get("request_id") or "").strip(),
        }
        candidates.discard("")
        if raw in candidates or norm in candidates:
            return True
        if norm.isdigit() and f"tensology:{norm}" in candidates:
            return True
        return False

    @staticmethod
    def _proposal_haystack(row: dict[str, Any]) -> str:
        parts = [
            row.get("id"),
            row.get("key"),
            row.get("project_name"),
            row.get("project"),
            row.get("title"),
            row.get("summary"),
            row.get("description"),
            row.get("source"),
            row.get("sender"),
            row.get("conversation_key"),
        ]
        return " ".join(str(p or "") for p in parts).lower()

    def _resolve_active_proposal(
        self,
        list_fn,
        *,
        target_id: str = "",
        query_text: str = "",
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        anaphoric = {"it", "this", "that", "one", "latest", "current", "the proposal"}
        raw_id = str(target_id or "").strip()
        if raw_id.lower() in anaphoric:
            raw_id = ""
        search_text = str(query_text or "").strip()

        last_proposals: list[dict[str, Any]] = []
        for refresh_local in (False, True):
            listing = list_fn(limit=200, refresh_local=refresh_local)
            proposals = [row for row in (listing.get("proposals") or []) if isinstance(row, dict)]
            last_proposals = proposals
            if not proposals:
                continue

            if raw_id:
                exact = next((row for row in proposals if self._proposal_row_matches_id(row, raw_id)), None)
                if exact is not None:
                    return exact, []

            effective_query = search_text or (raw_id if raw_id and not self._normalize_proposal_ref(raw_id).isdigit() else "")
            if effective_query:
                tokens = [tok for tok in re.findall(r"[a-z0-9]+", effective_query.lower()) if len(tok) >= 2]
                if tokens:
                    matches = [
                        row for row in proposals
                        if all(tok in self._proposal_haystack(row) for tok in tokens)
                    ]
                    if len(matches) == 1:
                        return matches[0], []
                    if len(matches) > 1:
                        return None, matches
            elif not raw_id:
                if len(proposals) == 1:
                    return proposals[0], []
                return None, proposals

        return None, last_proposals if (not raw_id and not search_text and len(last_proposals) > 1) else []

    def _resolve_dismissed_proposal_key(
        self,
        list_dismissed_fn,
        *,
        target_id: str = "",
        query_text: str = "",
    ) -> tuple[str | None, list[dict[str, Any]]]:
        rows = [row for row in (list_dismissed_fn(limit=100) or []) if isinstance(row, dict)]
        if not rows:
            return None, []
        anaphoric = {"it", "this", "that", "one", "latest", "last"}
        raw_id = str(target_id or "").strip()
        if raw_id.lower() in anaphoric:
            raw_id = ""
        norm_id = self._normalize_proposal_ref(raw_id)
        search_text = str(query_text or "").strip()

        if raw_id:
            for row in rows:
                key = str(row.get("key") or "").strip()
                if key == raw_id or key == norm_id or (norm_id.isdigit() and key == f"tensology:{norm_id}"):
                    return key, []

        effective_query = search_text or (raw_id if raw_id and not norm_id.isdigit() else "")
        if effective_query:
            tokens = [tok for tok in re.findall(r"[a-z0-9]+", effective_query.lower()) if len(tok) >= 2]
            if tokens:
                matches = [
                    row for row in rows
                    if all(tok in self._proposal_haystack(row) for tok in tokens)
                ]
                if len(matches) == 1:
                    return str(matches[0].get("key") or "").strip() or None, []
                if len(matches) > 1:
                    return None, matches
            return None, []

        if len(rows) == 1:
            return str(rows[0].get("key") or "").strip() or None, []
        return None, rows

    def _operator_action(self, action, thread_id, workflow_id, run_id, operation, user_text):
        from distr.core.workflow import run_control, thread_lifecycle

        if action in {"thread_state", "set_thread_state"}:
            target = self._require_thread_id(thread_id)
            if action == "thread_state":
                return thread_lifecycle.thread_status(target)
            noun = "thread"
            verbs = {"active": "activate", "idle": "clear", "cancelled": "(?:cancel|kill)"}
        else:
            if not workflow_id or not run_id or min(workflow_id, run_id) < 1:
                raise ValueError("A workflow ID and exact run ID are required.")
            target = run_id
            if action == "run_status":
                return run_control.status(workflow_id, run_id)
            noun = "run"
            verbs = {"pause": "(?:pause|stall)", "resume": "resume", "cancel": "cancel"}
        verb = verbs.get(operation)
        if not verb:
            raise ValueError("Choose an explicit control action.")
        confirmed = operation in {"idle", "cancelled", "cancel"}
        prefix = "confirm " if confirmed else "(?:please )?"
        pattern = rf"{prefix}{verb} (?:development )?{noun} #?{target}(?: because (?P<reason>.+?))?[.!]?"
        match = re.fullmatch(pattern, str(user_text or "").strip(), flags=re.IGNORECASE)
        if not match:
            example = {"idle": "clear", "cancelled": "cancel", "pause": "stall", "active": "activate"}.get(operation, operation)
            return {"confirmation_required": confirmed, "message": (
                f"Say '{'Confirm ' if confirmed else ''}{example} {noun} {target} because <reason>' to proceed."
            )}
        reason = match.group("reason") or f"Operator requested {operation}."
        if noun == "thread":
            return thread_lifecycle.set_thread_state(target, operation, actor="operator via agent", reason=reason)
        return run_control.apply_run_action(workflow_id, target, operation, actor="operator via agent", reason=reason)

    def _list_threads(self, limit: int) -> dict[str, Any]:
        from distr.core.db import Chat, get_session
        from distr.core.db.workflow import DevelopmentWorkItem, StudioArtifact
        from distr.core.workflow.development_threads import development_thread_record

        with get_session() as db:
            items = (
                db.query(DevelopmentWorkItem)
                .order_by(DevelopmentWorkItem.modified_at.desc(), DevelopmentWorkItem.id.desc())
                .limit(limit)
                .all()
            )
            rows = []
            for item in items:
                chat = db.get(Chat, int(item.chat_id))
                if chat is None or chat.parent_id is not None:
                    continue
                metadata = development_thread_record(db, chat)
                artifact_count = db.query(StudioArtifact.id).filter_by(chat_id=int(chat.id)).count()
                rows.append({
                    "thread_id": int(chat.id),
                    "title": chat.title or "Development",
                    "project_id": chat.project_id,
                    "archived": bool(chat.is_archived),
                    "ticket_id": item.local_ticket_id,
                    "workflow_id": item.workflow_id,
                    "execution": metadata.get("execution") or {},
                    "artifact_count": int(artifact_count),
                    "modified_at": chat.modified_date.isoformat() if chat.modified_date else None,
                })
        return {"surface": "development", "threads": rows}

    def _list_reports(self, limit: int) -> dict[str, Any]:
        from distr.core.chat_turns import redact_text
        from distr.core.db import Chat, get_session
        from distr.core.db.kanban import ProjectExecutionSession
        from distr.core.db.workflow import DevelopmentWorkItem, StudioArtifact

        with get_session() as db:
            owned_ids = {
                int(row.chat_id)
                for row in db.query(DevelopmentWorkItem.chat_id).all()
            }
            reports = []
            for chat_id in list(owned_ids):
                chat = db.get(Chat, chat_id)
                if chat is None:
                    continue
                execution = (
                    db.query(ProjectExecutionSession)
                    .filter(ProjectExecutionSession.input_packet.contains(f'"chat_id": {chat_id}'))
                    .order_by(ProjectExecutionSession.updated_at.desc(), ProjectExecutionSession.id.desc())
                    .first()
                )
                artifacts = (
                    db.query(StudioArtifact)
                    .filter(StudioArtifact.chat_id == chat_id)
                    .order_by(StudioArtifact.sort_order, StudioArtifact.id)
                    .all()
                )
                reports.append({
                    "thread_id": chat_id,
                    "title": chat.title or "Development",
                    "status": getattr(execution, "status", None) or "idle",
                    "summary": (
                        redact_text(
                            str(getattr(execution, "output_packet", None) or ""),
                            limit=2000,
                            preserve_paths=False,
                        )
                        if execution is not None
                        else ""
                    ),
                    "artifacts": [
                        {"id": int(row.id), "type": row.artifact_type, "title": row.title, "status": row.status}
                        for row in artifacts
                    ],
                    "modified_at": chat.modified_date.isoformat() if chat.modified_date else None,
                })
            reports.sort(key=lambda item: item.get("modified_at") or "", reverse=True)
        return {"surface": "development", "reports": reports[:limit]}

    def _run(
        self,
        action: str = "list_threads",
        thread_id: Optional[int] = None,
        project_id: Optional[int] = None,
        title: str = "",
        instruction: str = "",
        automation_id: Optional[str] = None,
        schedule: Optional[dict[str, Any]] = None,
        status: str = "",
        provider: str = "",
        model: str = "",
        reasoning_effort: str = "",
        fallback_provider: str = "",
        fallback_model: str = "",
        sources: Optional[list[str]] = None,
        archived: bool = True,
        delete_linked_ticket: bool = True,
        confirm: bool = False,
        confirmation_token: str = "",
        limit: int = 50,
        start: bool = True,
        **kwargs,
    ) -> str:
        action = str(action or "list_threads").strip().lower()
        limit = max(1, min(int(limit), 200))
        try:
            if action in {"thread_state", "set_thread_state", "run_status", "run_control"}:
                return self._json(self._operator_action(
                    action, thread_id, kwargs.get("workflow_id"), kwargs.get("run_id"),
                    kwargs.get("operation", ""), kwargs.get("last_user_message", ""),
                ))
            if action == "list_threads":
                return self._json(self._list_threads(limit))
            if action == "get_thread":
                from distr.core.workflow.development_control import thread_export

                return self._json(thread_export(self._require_thread_id(thread_id), redacted=True))
            if action in ("create_thread", "send_instruction"):
                from distr.core.workflow.development_threads import is_kanban_request, kanban_redirect

                user_text = str(kwargs.get("last_user_message") or "")
                if is_kanban_request(user_text):
                    # kanbanroute 2026-10-22: ticket/board requests use the Kanban tools.
                    from distr.core.workflow.oracle_routing_rule import resolve_named_project

                    pname = ""
                    try:
                        pid = resolve_named_project(user_text)
                        if pid is not None:
                            from distr.core.workflow.oracle_routing_rule import _project_names

                            pname = dict(_project_names()).get(pid, "")
                    except Exception:
                        pname = ""
                    return self._json({
                        "surface": "kanban",
                        "created": False,
                        "redirect": kanban_redirect(user_text, pname),
                        "reason": (
                            "This is a ticket/board request: call the create_ticket tool with the redirect "
                            "action now (use the current project's board when no project is named). "
                            "This is a redirect, not an outage."
                        ),
                    })
            if action == "create_thread":
                from distr.core.workflow.development_threads import (
                    ensure_development_thread,
                    orchestrator_surface,
                )
                from distr.core.workflow.oracle_routing_rule import explicit_new_thread_request

                request_text = str(instruction or title or "").strip()
                # refusal fix 2026-10-22: "create a new chat in the DecisionsAI project and ask
                # what the point of this project is" was refused because the *instruction* is a
                # question. When the user's own message explicitly asks for a new chat/thread in a
                # named project, honour it; the conversational guard still stops the model from
                # spawning threads on its own initiative.
                if orchestrator_surface(request_text) == "chat" and not explicit_new_thread_request(
                    str(kwargs.get("last_user_message") or "")
                ):
                    return self._json({
                        "surface": "chat",
                        "created": False,
                        "reason": (
                            "This is a conversation, not project work. "
                            "Answer the user's question fully in the current chat now; do not refuse."
                        ),
                    })
                # Deterministic project resolution (routee2e 2026-10-22: "create a new thread in
                # DecisionsAI" landed in project 7 because the model guessed the id). A project the
                # user names in their own message wins over the model's project_id.
                from distr.core.workflow.oracle_routing_rule import resolve_named_project

                named_project = None
                for source_text in (kwargs.get("last_user_message"), instruction, title):
                    named_project = resolve_named_project(str(source_text or ""))
                    if named_project is not None:
                        break
                if named_project is not None:
                    project_id = named_project
                # A thread created to run an existing ticket (e.g. the agent
                # just made ticket #330, then opened a thread titled the same)
                # must adopt that ticket, or it sits in Backlog forever while the
                # thread does the work.
                matched_ticket_id = None
                try:
                    from distr.core.db import get_session as _gs, Chat as _Chat
                    from distr.core.db.kanban import (
                        KanbanBoard as _KB, KanbanLane as _KL, KanbanTicket as _KT,
                    )
                    from distr.core.db.projects import Project as _P
                    from distr.core.workflow.development_threads import is_development_thread as _is_dev

                    _want = str(title or "").strip().lower()
                    if project_id and _want:
                        with _gs() as _db:
                            _proj = _db.get(_P, int(project_id))
                            _board = None
                            if _proj is not None and _proj.kanban_board_id:
                                _board = _db.get(_KB, int(_proj.kanban_board_id))
                            if _board is None:
                                _board = (
                                    _db.query(_KB)
                                    .filter(_KB.default_project_id == int(project_id), _KB.source == "database")
                                    .first()
                                )
                            if _board is not None:
                                for _t in (
                                    _db.query(_KT).join(_KL)
                                    .filter(_KL.board_id == int(_board.id))
                                    .all()
                                ):
                                    if str(_t.title or "").strip().lower() != _want:
                                        continue
                                    _owner = _t.source_chat_id
                                    if _owner is None:
                                        matched_ticket_id = int(_t.id)
                                        break
                                    _owner_chat = _db.get(_Chat, int(_owner))
                                    # Owned by a plain chat (the agent chat), not a
                                    # Development thread: hand it to the new thread.
                                    if _owner_chat is not None and not _is_dev(_db, _owner_chat):
                                        _t.source_chat_id = None
                                        _db.flush()
                                        matched_ticket_id = int(_t.id)
                                        break
                except Exception:
                    logger.debug("create_thread: ticket match lookup failed", exc_info=True)

                created = ensure_development_thread(
                    title=str(title or "Development work").strip(),
                    project_id=project_id,
                    ticket_id=matched_ticket_id,
                    # When starting, the instruction becomes the first user turn via
                    # send_instruction_to_thread; seeding it here too would make the
                    # duplicate-input guard swallow the dispatch.
                    starting_question=None if (start and str(instruction or "").strip()) else (str(instruction or "").strip() or None),
                    source_type="orchestrator",
                )
                result = {"surface": "development", "created": True, "thread_id": int(created),
                          "project_id": project_id}
                if start and str(instruction or "").strip():
                    from distr.core.workflow.oracle_thread_handoff import send_instruction_to_thread

                    result["run"] = send_instruction_to_thread(int(created), str(instruction))
                return self._json(result)
            if action == "send_instruction":
                from distr.core.workflow.oracle_thread_handoff import send_instruction_to_thread

                return self._json({"surface": "development", **send_instruction_to_thread(
                    self._require_thread_id(thread_id), str(instruction or ""))})
            if action == "fork_thread":
                from distr.core.workflow.development_control import fork_thread

                return self._json(fork_thread(self._require_thread_id(thread_id), title=title or None))
            if action == "archive_thread":
                from distr.core.workflow.development_control import archive_thread

                return self._json(archive_thread(self._require_thread_id(thread_id), archived=archived))
            if action == "delete_thread":
                target_thread_id = self._require_thread_id(thread_id)
                if not confirm or not self._consume_deletion_challenge(
                    confirmation_token,
                    action,
                    str(target_thread_id),
                    delete_linked_ticket,
                ):
                    return self._json({
                        "surface": "development",
                        "confirmation_required": True,
                        "confirmation_token": self._deletion_challenge(
                            action,
                            str(target_thread_id),
                            delete_linked_ticket,
                        ),
                        "thread_id": target_thread_id,
                        "delete_linked_ticket": bool(delete_linked_ticket),
                    })
                from distr.core.workflow.development_control import delete_thread

                return self._json(delete_thread(
                    target_thread_id,
                    delete_linked_ticket=delete_linked_ticket,
                ))
            if action == "list_workflows":
                from distr.core.workflow.service import list_workflows

                return self._json({"surface": "development", "workflows": list_workflows(limit=limit)})
            if action == "list_automations":
                from distr.core.automation.store import list_automations

                return self._json({"surface": "development", "automations": list_automations()[:limit]})
            if action == "get_automation":
                from distr.core.automation.store import get_automation

                if not automation_id:
                    raise ValueError("An explicit automation_id is required.")
                automation = get_automation(automation_id)
                if not automation:
                    raise ValueError("Automation not found.")
                return self._json({"surface": "development", "automation": automation})
            if action == "create_automation":
                from distr.core.automation.store import create_automation, get_automation, normalize_schedule

                clean_schedule = normalize_schedule(schedule or {"kind": "daily", "time": "09:00"}, strict=True)
                created = create_automation(
                    name=str(title or "New Automation").strip(),
                    automation_type="scheduled_instruction",
                    status=str(status or "active").strip().lower(),
                    instruction=str(instruction or "").strip(),
                    preset_id="",
                    schedule=clean_schedule,
                    action_config={
                        "run_in_new_thread": True,
                        "linked_project_id": int(project_id) if project_id is not None else None,
                        "model_provider": str(provider or "").strip().lower(),
                        "model": str(model or "").strip(),
                        "reasoning_effort": str(reasoning_effort or "medium").strip().lower(),
                        "fallback_model_provider": str(fallback_provider or "").strip().lower(),
                        "fallback_model": str(fallback_model or "").strip(),
                    },
                )
                from distr.core.automation_orchestrator import ensure_automation_thread

                try:
                    thread_id = ensure_automation_thread(created)
                except Exception:
                    from distr.core.automation.store import delete_automation

                    delete_automation(created["id"])
                    raise
                created = get_automation(created["id"]) or created
                return self._json({
                    "surface": "development",
                    "created": True,
                    "thread_id": int(thread_id),
                    "automation": created,
                })
            if action == "update_automation":
                from distr.core.automation.store import get_automation, update_automation

                if not automation_id:
                    raise ValueError("An explicit automation_id is required.")
                existing = get_automation(automation_id)
                if not existing:
                    raise ValueError("Automation not found.")
                fields: dict[str, Any] = {}
                if title:
                    fields["name"] = title.strip()
                if instruction:
                    fields["instruction"] = instruction.strip()
                if schedule:
                    from distr.core.automation.store import normalize_schedule
                    fields["schedule"] = normalize_schedule(schedule, strict=True)
                if project_id:
                    fields["project_id"] = int(project_id)
                if status:
                    fields["status"] = status.strip().lower()
                config = dict(existing.get("action_config") or {})
                for key, value in {
                    "model_provider": provider,
                    "model": model,
                    "reasoning_effort": reasoning_effort,
                    "fallback_model_provider": fallback_provider,
                    "fallback_model": fallback_model,
                }.items():
                    if str(value or "").strip():
                        config[key] = str(value).strip()
                config["run_in_new_thread"] = True
                fields["action_config"] = config
                updated = update_automation(automation_id, **fields)
                from distr.core.automation_orchestrator import ensure_automation_thread

                thread_id = ensure_automation_thread(updated)
                updated = get_automation(automation_id) or updated
                return self._json({
                    "surface": "development",
                    "updated": True,
                    "thread_id": int(thread_id),
                    "automation": updated,
                })
            if action in {"pause_automation", "resume_automation"}:
                from distr.core.automation.store import update_automation

                if not automation_id:
                    raise ValueError("An explicit automation_id is required.")
                next_status = "paused" if action == "pause_automation" else "active"
                return self._json({"surface": "development", "automation": update_automation(automation_id, status=next_status)})
            if action == "run_automation":
                from distr.core.automation.store import get_automation
                from distr.core.automation_orchestrator import dispatch_automation_to_current_chat

                if not automation_id:
                    raise ValueError("An explicit automation_id is required.")
                automation = get_automation(automation_id)
                if not automation:
                    raise ValueError("Automation not found.")
                return self._json({"surface": "development", "run": dispatch_automation_to_current_chat(automation, manual=True)})
            if action == "delete_automation":
                if not automation_id:
                    raise ValueError("An explicit automation_id is required.")
                return self._json({
                    "surface": "development",
                    "confirmation_required": True,
                    "ui_confirmation_required": True,
                    "automation_id": automation_id,
                    "message": "Delete this automation from its three-dot menu or its owned thread after a later user confirmation.",
                })
            if action == "import_automations":
                from distr.core.automation.imports import import_automations

                return self._json({"surface": "development", **import_automations(sources or None)})
            if action == "check_incoming":
                from distr.core.incoming.service import list_development_incoming

                return self._json({"surface": "development", **list_development_incoming(limit=limit)})
            if action == "harvest_proposals":
                from distr.core.incoming.proposals import list_incoming_proposals, request_forced_triage

                request_forced_triage()
                listing = list_incoming_proposals(limit=limit, refresh_local=True, force=True)
                return self._json({"surface": "development", "action": "harvested", **listing})
            if action == "list_proposals":
                from distr.core.incoming.proposals import list_incoming_proposals

                force_refresh = bool(kwargs.get("refresh", False))
                return self._json({
                    "surface": "development",
                    **list_incoming_proposals(limit=limit, refresh_local=force_refresh, force=force_refresh),
                })
            if action == "list_dismissed_proposals":
                from distr.core.incoming.proposals import list_dismissed_proposals

                rows = list_dismissed_proposals(limit=limit)
                query_text = str(kwargs.get("query") or title or "").strip().lower()
                if query_text:
                    tokens = [tok for tok in re.findall(r"[a-z0-9]+", query_text) if len(tok) >= 2]
                    rows = [
                        row for row in rows
                        if all(
                            tok in f"{row.get('key') or ''} {row.get('title') or ''} {row.get('summary') or ''} {row.get('conversation_key') or ''}".lower()
                            for tok in tokens
                        )
                    ]
                return self._json({"surface": "development", "dismissed_proposals": rows, "count": len(rows)})
            if action in {"accept_proposal", "queue_proposal", "run_proposal", "dismiss_proposal"}:
                from distr.core.incoming.proposals import (
                    create_proposal_thread,
                    dismiss_proposal,
                    list_incoming_proposals,
                )

                target_id = str(kwargs.get("proposal_id") or "").strip()
                query_text = str(kwargs.get("query") or title or "").strip()
                match, candidates = self._resolve_active_proposal(
                    list_incoming_proposals,
                    target_id=target_id,
                    query_text=query_text,
                )
                if match is None:
                    if candidates:
                        return self._json({
                            "surface": "development",
                            "error": "Multiple active proposals match. Specify which proposal_id to act on.",
                            "candidates": [
                                {
                                    "id": row.get("id"),
                                    "request_id": row.get("tensology_request_id") or row.get("request_id"),
                                    "project": row.get("project_name") or row.get("project"),
                                    "title": row.get("title"),
                                }
                                for row in candidates[:10]
                            ],
                        })
                    label = target_id or query_text or "requested proposal"
                    raise LookupError(f"Proposal {label!r} was not found among active incoming proposals.")
                resolved_id = str(match.get("id") or target_id).strip()
                if action in {"accept_proposal", "queue_proposal", "run_proposal"}:
                    should_start = True if action == "run_proposal" else (False if action == "queue_proposal" else bool(kwargs.get("start_work", False)))
                    result = create_proposal_thread(
                        match,
                        start_work=should_start,
                    )
                    return self._json({
                        "surface": "development",
                        "action": "started" if should_start else "accepted",
                        "proposal_id": resolved_id,
                        **result,
                    })
                dismissed = bool(dismiss_proposal(match))
                return self._json({
                    "surface": "development",
                    "action": "dismissed",
                    "proposal_id": resolved_id,
                    "title": match.get("title"),
                    "dismissed": dismissed,
                })
            if action == "restore_proposal":
                from distr.core.incoming.proposals import (
                    create_proposal_thread,
                    list_dismissed_proposals,
                    undismiss_proposal,
                )

                target_id = str(kwargs.get("proposal_id") or "").strip()
                query_text = str(kwargs.get("query") or title or "").strip()
                matched_key, candidates = self._resolve_dismissed_proposal_key(
                    list_dismissed_proposals,
                    target_id=target_id,
                    query_text=query_text,
                )
                if not matched_key:
                    if candidates:
                        return self._json({
                            "surface": "development",
                            "error": "Multiple dismissed proposals match. Specify which proposal_id/key to restore.",
                            "candidates": [
                                {
                                    "key": row.get("key"),
                                    "title": row.get("title"),
                                    "summary": row.get("summary"),
                                    "created_at": row.get("created_at"),
                                }
                                for row in candidates[:10]
                            ],
                        })
                    label = target_id or query_text or "requested proposal"
                    raise LookupError(f"Dismissed proposal {label!r} was not found.")
                restored_result = undismiss_proposal(matched_key)
                should_start = bool(kwargs.get("start_work", False))
                should_accept = bool(kwargs.get("accept", False)) or should_start
                payload: dict[str, Any] = {
                    "surface": "development",
                    "action": "restored",
                    **restored_result,
                }
                if should_accept and isinstance(restored_result.get("proposal"), dict):
                    thread_result = create_proposal_thread(
                        restored_result["proposal"],
                        start_work=should_start,
                    )
                    payload["action"] = "restored_and_started" if should_start else "restored_and_accepted"
                    payload["thread_handoff"] = thread_result
                return self._json(payload)
            if action == "list_reports":
                return self._json(self._list_reports(limit))
            return self._json({"error": f"Unknown Development action: {action}"})
        except (LookupError, ValueError) as error:
            return self._json({"surface": "development", "error": str(error)})

    async def _arun(self, **kwargs) -> str:
        return self._run(**kwargs)
