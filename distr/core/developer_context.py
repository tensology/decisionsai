"""Shared developer workflow context for orchestration surfaces.

This module is the read-only spine for agentic developer workflows. It gathers
the active project, active ticket board, active tickets, workflow runs, and
skill recommendations into one compact object so chat, initiative, ticketing,
and workflow execution stop rebuilding different versions of "what is going
on?".
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import logging
import os
from typing import Any

logger = logging.getLogger(__name__)


def is_pickup_request(user_request: str) -> bool:
    from distr.core.workspace_memory.pickup_handoff import is_pickup_keyword

    return is_pickup_keyword(user_request or "")


def _handoff_request(user_request: str) -> bool:
    from distr.core.workspace_memory.pickup_handoff import is_handoff_keyword

    return is_handoff_keyword(user_request or "")


@dataclass(frozen=True)
class DeveloperProjectContext:
    id: int
    name: str
    description: str = ""
    folder_location: str = ""
    provider: str = ""
    board_id: str = ""
    board_name: str = ""
    kanban_board_id: int | None = None
    startup_instructions: str = ""
    context_items: list[dict[str, Any]] = field(default_factory=list)
    files: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class DeveloperBoardContext:
    id: int
    name: str
    source: str = "database"
    external_board_id: str = ""
    external_url: str = ""
    default_project_id: int | None = None
    default_workflow_id: int | None = None
    default_action_id: int | None = None
    send_to_cli: bool = False
    source_lane: str = ""
    done_lane: str = ""
    lanes: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class DeveloperTicketContext:
    id: int
    title: str
    lane: str
    priority: str = "medium"
    workflow_status: str = ""
    linked_project_id: int | None = None
    linked_workflow_id: int | None = None
    linked_action_id: int | None = None
    send_to_cli: bool = False
    source_chat_id: int | None = None
    parent_ticket_id: int | None = None
    description_preview: str = ""


@dataclass(frozen=True)
class DeveloperWorkflowContext:
    id: int
    name: str
    status: str
    workflow_type: str = "manual"
    workflow_id: int | None = None
    current_step_id: int | None = None
    current_step_name: str = ""
    board_id: int | None = None
    ticket_id: int | None = None
    parent_run_id: int | None = None
    started_at: str = ""
    modified_date: str = ""
    waiting_kind: str = ""
    elapsed_seconds: int | None = None
    live_agent_context: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DeveloperExecutionContext:
    id: int
    status: str
    backend: str = ""
    project_id: int | None = None
    project_name: str = ""
    origin: str = ""
    instruction_preview: str = ""
    output_preview: str = ""
    error_preview: str = ""
    started_at: str = ""
    updated_at: str = ""
    completed_at: str = ""


@dataclass(frozen=True)
class DeveloperRuntimeContext:
    cwd: str
    current_chat_id: int | None = None
    debug_mode: bool = False
    captured_at: str = ""


@dataclass(frozen=True)
class DeveloperSkillContext:
    name: str
    reason: str


@dataclass(frozen=True)
class DeveloperPlanContext:
    id: int
    board_key: str
    board_name: str
    project_id: int | None = None
    root_path: str = ""
    status: str = "draft"
    item_count: int = 0
    artifact_types: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class DeveloperWorkContext:
    runtime: DeveloperRuntimeContext
    active_project: DeveloperProjectContext | None = None
    active_board: DeveloperBoardContext | None = None
    active_thread: dict[str, Any] = field(default_factory=dict)
    ide_thread_locks: dict[str, Any] = field(default_factory=dict)
    active_plan: DeveloperPlanContext | None = None
    planning_snapshot: dict[str, Any] = field(default_factory=dict)
    # Rendered Plan sections (Interfaces, Data, Documents) with their own budget (2026-11-12).
    plan_sections_text: str = ""
    active_tickets: list[DeveloperTicketContext] = field(default_factory=list)
    active_workflows: list[DeveloperWorkflowContext] = field(default_factory=list)
    active_executions: list[DeveloperExecutionContext] = field(default_factory=list)
    external_agent_context: dict[str, Any] = field(default_factory=dict)
    user_memory_context: str = ""
    board_notes: list[dict[str, Any]] = field(default_factory=list)
    recommended_skills: list[DeveloperSkillContext] = field(default_factory=list)
    workspace: dict[str, Any] = field(default_factory=dict)
    ecosystem: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    # Where active_project came from: "thread" (Development thread scope),
    # "chat" (the chat row's own project) or "global_default" (the Settings
    # in_use flag, which is NOT tied to the conversation).
    project_source: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    # Fixed per-section budgets for the ~6,000 character chat context. Each
    # section is trimmed on its own, so a long plan can no longer squeeze
    # tickets and runs out of the prompt.
    SECTION_BUDGETS = {
        "header": 260,
        "project": 1000,
        "thread": 900,
        "tickets": 1000,
        "runs": 1000,
        "planning": 1450,
        "notes": 390,
    }

    def _section_view(self, keep: set[str]) -> "DeveloperWorkContext":
        from dataclasses import replace

        cleared = {
            "active_project": None,
            "active_board": None,
            "active_thread": {},
            "ide_thread_locks": {},
            "active_plan": None,
            "planning_snapshot": {},
            "plan_sections_text": "",
            "active_tickets": [],
            "active_workflows": [],
            "active_executions": [],
            "external_agent_context": {},
            "user_memory_context": "",
            "board_notes": [],
            "recommended_skills": [],
            "workspace": {},
            "ecosystem": {},
            "warnings": [],
        }
        for name in keep:
            cleared.pop(name, None)
        return replace(self, **cleared)

    @staticmethod
    def _strip_header(text: str) -> str:
        header_prefixes = ("Developer workflow context:", "- now:", "- cwd:", "- current_chat_id:", "- debug_mode:")
        return "\n".join(line for line in text.splitlines() if not line.startswith(header_prefixes)).strip()

    @staticmethod
    def _fit(text: str, budget: int) -> str:
        text = (text or "").strip()
        if len(text) <= budget:
            return text
        return text[: max(0, budget - 12)].rstrip() + " …(trimmed)"

    def to_sectioned_prompt_text(self, max_chars: int = 6000) -> str:
        """Render project, thread, tickets, runs and planning as fixed sections."""
        budgets = dict(self.SECTION_BUDGETS)
        scale = max_chars / float(sum(budgets.values()))
        budgets = {key: max(80, int(value * scale)) for key, value in budgets.items()}

        source = self.project_source or ("global_default" if self.active_project else "none")
        header = [
            "Developer workflow context (sectioned):",
            f"- captured_at: {self.runtime.captured_at or 'unknown'} (state may have changed since)",
            f"- current_chat_id: {self.runtime.current_chat_id}",
            f"- project_source: {source}",
        ]
        sections: list[tuple[str, str]] = [("header", "\n".join(header))]

        project_text = self._strip_header(
            self._section_view({"active_project", "active_board", "board_notes"}).to_prompt_text(max_chars=100000)
        )
        if source == "global_default" and self.active_project:
            project_text += (
                "\n  note: this is the global default project from Settings, not tied to this chat. "
                "Do not tell the user they are working on it without checking live state."
            )
        sections.append(("project", "## Project\n" + (project_text or "- none linked to this chat")))

        thread_text = self._strip_header(
            self._section_view({"active_thread", "ide_thread_locks"}).to_prompt_text(max_chars=100000)
        )
        sections.append(("thread", "## Thread\n" + (thread_text or "- no Development thread scope")))

        tickets_text = self._strip_header(
            self._section_view({"active_tickets"}).to_prompt_text(max_chars=100000)
        )
        if self.active_tickets and len(self.active_tickets) > 8:
            extra = "\n".join(
                f"  - #{t.id} {t.title} (lane={t.lane}, priority={t.priority})" for t in self.active_tickets[8:16]
            )
            tickets_text += "\n" + extra
        sections.append(("tickets", "## Tickets\n" + (tickets_text or "- no active tickets")))

        runs_text = self._strip_header(
            self._section_view({"active_workflows", "active_executions", "external_agent_context"}).to_prompt_text(
                max_chars=100000
            )
        )
        sections.append(("runs", "## Runs\n" + (runs_text or "- no active workflow runs or executions")))

        planning_parts: list[str] = []
        if self.active_plan:
            plan = self.active_plan
            planning_parts.append(
                f"- active_plan: #{plan.id} {plan.board_name} (board={plan.board_key}, status={plan.status}, items={plan.item_count})"
            )
        if self.planning_snapshot:
            try:
                from distr.core.planning.context import planning_prompt_text

                planning_parts.append(planning_prompt_text(self.planning_snapshot, max_chars=budgets["planning"]))
            except Exception:
                logger.warning("Could not render planning snapshot", exc_info=True)
        if self.plan_sections_text:
            planning_parts.append(self.plan_sections_text)
        sections.append(("planning", "## Planning\n" + ("\n".join(p for p in planning_parts if p) or "- no persisted plan")))

        notes_text = self._strip_header(
            self._section_view({"user_memory_context", "workspace", "recommended_skills", "warnings"}).to_prompt_text(
                max_chars=100000
            )
        )
        if notes_text:
            sections.append(("notes", "## Notes\n" + notes_text))

        return "\n\n".join(self._fit(text, budgets[name]) for name, text in sections)

    def to_prompt_text(self, max_chars: int = 4000) -> str:
        """Render compact, stable context for agent prompts."""
        if (self.planning_snapshot or self.plan_sections_text) and max_chars >= 1200:
            from dataclasses import replace
            from distr.core.planning.context import planning_prompt_text
            # Reserve room rather than letting later context clipping silently
            # discard the artifact coverage or the no-authority contract.
            # The inventory stays bounded (~1,500 chars). The Plan's Interfaces,
            # Data and Documents content is appended with its own fair
            # per-section budget (planning.sections), so it is never dropped
            # in favour of Brief.
            planning = (planning_prompt_text(self.planning_snapshot, max_chars=min(1500, max_chars - 700))
                        if self.planning_snapshot else "")
            prefix = replace(self, planning_snapshot={}, plan_sections_text="").to_prompt_text(
                max_chars=max(100, max_chars - len(planning) - 30))
            text = prefix + ("\nPersisted planning reference:\n" + planning if planning else "")
            if self.plan_sections_text:
                text += "\n" + self.plan_sections_text
            return text
        lines: list[str] = ["Developer workflow context:"]
        if self.runtime.captured_at:
            lines.append(f"- now: {self.runtime.captured_at}")
        lines.append(f"- cwd: {self.runtime.cwd}")
        if self.runtime.current_chat_id:
            lines.append(f"- current_chat_id: {self.runtime.current_chat_id}")
        lines.append(f"- debug_mode: {self.runtime.debug_mode}")

        if self.active_project:
            project = self.active_project
            folder = f" ({project.folder_location})" if project.folder_location else ""
            source = f" [source: {self.project_source}]" if self.project_source else ""
            lines.append(f"- active_project: #{project.id} {project.name}{folder}{source}")
            if project.description:
                lines.append(f"  description: {_one_line(project.description, 180)}")

        if self.active_thread:
            thread = self.active_thread
            thread_bits = [f"chat={thread.get('chat_id')}"]
            if thread.get("title"):
                thread_bits.append(f"title={_one_line(thread['title'], 120)}")
            if thread.get("ticket_id"):
                thread_bits.append(f"ticket={thread['ticket_id']}")
            if thread.get("ticket_lane"):
                thread_bits.append(f"lane={thread['ticket_lane']}")
            if thread.get("source_type"):
                thread_bits.append(f"source={thread['source_type']}")
            lines.append("- development_harness_thread: " + ", ".join(thread_bits))
            history = thread.get("ticket_lane_history") or []
            if history:
                recent = "; ".join(
                    f"{(row.get('from_lane') or 'created')}→{row.get('to_lane')}"
                    for row in history[:5]
                    if isinstance(row, dict)
                )
                if recent:
                    lines.append(f"  ticket_lane_history: {recent}")
            lines.append(
                "  Decisions Development section only. Separate from locked Cursor/Codex threads."
            )
            for item in (thread.get("attachments") or [])[:12]:
                if not isinstance(item, dict):
                    continue
                path_value = str(item.get("path") or "")
                name = str(item.get("name") or "attachment")
                mime = str(item.get("mime_type") or "")
                lines.append(f"  attachment: {name} ({mime}): {path_value}")
                excerpt = str(item.get("extracted_text") or item.get("transcript") or "").strip()
                if excerpt:
                    lines.append(f"    extracted_text: {_one_line(excerpt, 400)}")
        if self.ide_thread_locks:
            from distr.core.ide_threads.lock import format_locks_for_prompt

            lines.extend(format_locks_for_prompt(self.ide_thread_locks))

        if self.active_plan:
            plan = self.active_plan
            lines.append(
                f"- active_plan: #{plan.id} {plan.board_name} "
                f"(board={plan.board_key}, status={plan.status}, items={plan.item_count})"
            )
            if plan.root_path:
                lines.append(f"  plan_root: {plan.root_path}")
            if plan.artifact_types:
                lines.append(f"  plan_artifacts: {', '.join(plan.artifact_types[:12])}")

        if self.active_board:
            board = self.active_board
            lanes = ", ".join(
                f"{lane.get('name')}={lane.get('ticket_count', 0)}"
                for lane in board.lanes[:8]
            )
            lines.append(f"- active_board: #{board.id} {board.name} [{board.source}]")
            if lanes:
                lines.append(f"  lanes: {lanes}")
            if board.default_project_id or board.default_workflow_id or board.send_to_cli:
                lines.append(
                    "  defaults: "
                    f"project={board.default_project_id or 'none'}, "
                    f"workflow={board.default_workflow_id or 'none'}, "
                    f"send_to_cli={board.send_to_cli}"
                )

        # Board notes are user-authored operating context. Keep them near the
        # primary project/board identity so the max_chars guard does not trim
        # them behind lower-priority diagnostic sections.
        board_notes_block = ""
        if self.board_notes:
            from distr.core.kanban.board_notes import format_board_notes_for_prompt

            board_notes_block = format_board_notes_for_prompt(self.board_notes, max_notes=10, max_content_chars=320)
            if board_notes_block:
                lines.append(board_notes_block)

        if self.active_tickets:
            lines.append("- active_tickets:")
            for ticket in self.active_tickets[:8]:
                status = f", workflow={ticket.workflow_status}" if ticket.workflow_status else ""
                lines.append(
                    f"  - #{ticket.id} {ticket.title} "
                    f"(lane={ticket.lane}, priority={ticket.priority}{status})"
                )

        if self.active_workflows:
            lines.append("- active_workflows:")
            for workflow in self.active_workflows[:8]:
                step = f", step={workflow.current_step_name or workflow.current_step_id}" if workflow.current_step_id else ""
                ticket = f", ticket={workflow.ticket_id}" if workflow.ticket_id else ""
                lines.append(
                    f"  - run/workflow #{workflow.id} {workflow.name} "
                    f"({workflow.status}{step}{ticket})"
                )
                if workflow.waiting_kind:
                    lines.append(f"    waiting_kind={workflow.waiting_kind}")
                if workflow.elapsed_seconds is not None:
                    lines.append(f"    elapsed_s={workflow.elapsed_seconds}")
                live = workflow.live_agent_context or {}
                live_summary = _live_agent_context_line(live)
                if live_summary:
                    lines.append(f"    live_agent_context: {live_summary}")

        if self.active_executions:
            lines.append("- active_project_executions:")
            for execution in self.active_executions[:6]:
                detail = execution.instruction_preview or execution.output_preview or execution.error_preview
                suffix = f": {_one_line(detail, 180)}" if detail else ""
                lines.append(
                    f"  - session #{execution.id} {execution.backend} "
                    f"({execution.status}, origin={execution.origin or 'unknown'}, project={execution.project_name or execution.project_id}){suffix}"
                )

        if self.external_agent_context:
            try:
                from distr.core.external_agent_context import format_external_agent_context_for_prompt

                external_text = format_external_agent_context_for_prompt(self.external_agent_context, max_chars=1400)
                if external_text:
                    lines.append(external_text)
            except Exception:
                logger.warning("Could not render external agent context", exc_info=True)

        if self.user_memory_context:
            lines.append(self.user_memory_context)

        if self.workspace:
            preview = (self.workspace.get("handoff_preview") or "").strip()
            projection = (self.workspace.get("projection_path") or "").strip()
            if projection:
                lines.append(f"- workspace_projection: {projection}")
            if preview:
                lines.append(f"- workspace_handoff: {_one_line(preview, 220)}")
            pickup_brief = (self.workspace.get("pickup_brief") or "").strip()
            if pickup_brief:
                lines.append(pickup_brief[:2000])

        if self.recommended_skills:
            lines.append("- recommended_skills:")
            for skill in self.recommended_skills:
                lines.append(f"  - {skill.name}: {_one_line(skill.reason, 160)}")

        if self.warnings:
            lines.append("- context_warnings: " + "; ".join(self.warnings[:8]))

        eco = self.ecosystem or {}
        name_index = eco.get("name_index") or {}
        if name_index:
            wf_names = name_index.get("workflows") or {}
            board_names = name_index.get("boards") or {}
            if wf_names:
                bits = [f"{n}=#{i}" for n, i in list(wf_names.items())[:12]]
                lines.append("- workflow_name_index: " + ", ".join(bits))
            if board_names:
                bits = [f"{n}=#{i}" for n, i in list(board_names.items())[:12]]
                lines.append("- board_name_index: " + ", ".join(bits))
        for note in (eco.get("board_health") or [])[:6]:
            if isinstance(note, str) and note.strip():
                lines.append(f"  - board: {note.strip()}")
        for note in (eco.get("unscoped_tickets") or [])[:6]:
            if isinstance(note, str) and note.strip():
                lines.append(f"  - unscoped: {note.strip()}")
        for note in (eco.get("projects_missing_folder") or [])[:4]:
            if isinstance(note, str) and note.strip():
                lines.append(f"  - project: {note.strip()}")

        text = "\n".join(lines)
        if len(text) <= max_chars:
            return text
        if board_notes_block:
            # Preserve user-authored operating notes when the context budget
            # is tight. Diagnostic indexes are lower priority than the note
            # that explains the current board focus.
            prefix = text.split(board_notes_block, 1)[0].rstrip()
            available = max_chars - len(board_notes_block) - 2
            if available > 0:
                return prefix[:available].rstrip() + "\n\n" + board_notes_block
        return text[: max_chars - 1].rstrip() + "…"


class DeveloperContextAssembler:
    """Collect current developer workflow state for agent surfaces."""

    def build(
        self,
        settings: dict[str, Any] | None = None,
        user_request: str = "",
        chat_id: int | None = None,
    ) -> DeveloperWorkContext:
        settings = settings or {}
        warnings: list[str] = []
        if chat_id is not None:
            current_chat_id = _coerce_int(chat_id)
        else:
            try:
                from distr.core.chat import ChatService

                current_chat_id = ChatService.get_current_chat_id()
            except Exception:
                current_chat_id = None
        runtime = DeveloperRuntimeContext(
            cwd=os.getcwd(),
            current_chat_id=current_chat_id,
            debug_mode=_debug_mode(),
            captured_at=datetime.now(timezone.utc).isoformat(),
        )

        active_project = _safe_call("active project", warnings, self._fetch_active_project)
        active_thread = _safe_call(
            "active thread scope", warnings, self._fetch_active_thread_scope, current_chat_id
        ) or {}
        ide_thread_locks = _safe_call(
            "ide thread locks", warnings, self._fetch_ide_thread_locks, current_chat_id
        ) or {}
        scoped_project = _safe_call(
            "scoped project", warnings, self._fetch_project_for_scope, active_thread
        )
        if scoped_project is not None:
            active_project = scoped_project
            project_source = str(active_thread.get("project_source") or "thread")
        else:
            project_source = "global_default" if active_project is not None else ""
        active_board = _safe_call("active board", warnings, self._fetch_active_board, active_project)
        scoped_board = _safe_call(
            "scoped board", warnings, self._fetch_board_for_scope, active_thread, active_project
        )
        if scoped_board is not None:
            active_board = scoped_board
        active_plan = _safe_call(
            "active plan", warnings, self._fetch_active_plan, active_board, active_project
        )
        planning_snapshot = _safe_call(
            "persisted planning reference", warnings, self._fetch_planning_snapshot, active_project, active_thread
        ) or {}
        plan_sections_text = _safe_call(
            "plan sections", warnings, self._fetch_plan_sections_text, active_project, active_thread
        ) or ""
        active_tickets = _safe_call("active tickets", warnings, self._fetch_active_tickets, active_board, current_chat_id) or []
        active_workflows = _safe_call("active workflows", warnings, self._fetch_active_workflows, active_board, active_tickets) or []
        active_executions = _safe_call("active project executions", warnings, self._fetch_active_executions, active_project) or []
        external_agent_context = _safe_call("external agent context", warnings, self._fetch_external_agent_context) or {}
        user_memory_context = _safe_call(
            "Orchestrator user memory",
            warnings,
            self._fetch_user_memory_context,
            active_project,
            active_board,
            active_workflows,
        ) or ""
        board_notes = _safe_call("ticket board notes", warnings, self._fetch_board_notes, active_board) or []
        recommended_skills = _safe_call("skill recommendations", warnings, self._recommend_skills, user_request) or []
        workspace = _safe_call(
            "workspace memory",
            warnings,
            self._fetch_workspace,
            active_project,
            active_board,
            active_tickets,
            active_workflows,
            user_request,
        ) or {}
        ecosystem = _safe_call("ecosystem snapshot", warnings, self._fetch_ecosystem_snapshot) or {}

        if is_pickup_request(user_request) and not workspace.get("pickup_brief"):
            pickup_brief = _safe_call("pickup brief", warnings, self._build_pickup_brief, workspace) or ""
            if pickup_brief:
                workspace = {**workspace, "pickup_brief": pickup_brief}

        if _handoff_request(user_request):
            handoff_result = _safe_call("handoff", warnings, self._perform_handoff, workspace, user_request) or {}
            if handoff_result:
                workspace = {**workspace, "handoff_result": handoff_result}

        return DeveloperWorkContext(
            runtime=runtime,
            active_project=active_project,
            active_board=active_board,
            active_thread=active_thread,
            ide_thread_locks=ide_thread_locks,
            active_plan=active_plan,
            planning_snapshot=planning_snapshot,
            plan_sections_text=plan_sections_text,
            active_tickets=active_tickets,
            active_workflows=active_workflows,
            active_executions=active_executions,
            external_agent_context=external_agent_context,
            user_memory_context=user_memory_context,
            board_notes=board_notes,
            recommended_skills=recommended_skills,
            workspace=workspace,
            ecosystem=ecosystem,
            warnings=warnings,
            project_source=project_source,
        )

    def _fetch_planning_snapshot(self, active_project: DeveloperProjectContext | None, scope: dict[str, Any] | None = None) -> dict[str, Any]:
        if active_project is None:
            return {}
        from distr.core.planning.context import _id, planning_snapshot
        # Failed resolution of an explicit thread project must not import the
        # globally active project's plan as a fallback.
        declared_project = (scope or {}).get("project_id")
        if declared_project is not None and _id(declared_project) != active_project.id:
            return {}
        return planning_snapshot(active_project.id)

    def _fetch_plan_sections_text(self, active_project: DeveloperProjectContext | None, scope: dict[str, Any] | None = None) -> str:
        """Interfaces, Data and Documents of the scoped project, fairly budgeted (same scope rule as the snapshot)."""
        if active_project is None:
            return ""
        from distr.core.planning.context import _id
        from distr.core.planning.sections import plan_sections, plan_sections_prompt_text

        declared_project = (scope or {}).get("project_id")
        if declared_project is not None and _id(declared_project) != active_project.id:
            return ""
        return plan_sections_prompt_text(plan_sections(active_project.id))

    def _fetch_ide_thread_locks(self, chat_id: int | None) -> dict[str, Any]:
        """Cursor/Codex locks for follow-ups. Never the Development harness thread."""
        from distr.core.ide_threads.lock import load_state

        return load_state(chat_id=chat_id)

    def _fetch_active_thread_scope(self, chat_id: int | None) -> dict[str, Any]:
        """Return durable scope for the conversation currently controlling the agent."""
        if chat_id is None:
            return {}
        from distr.core.db import Chat, get_session
        from distr.core.workflow.development_threads import development_thread_record

        with get_session() as session:
            chat = session.get(Chat, int(chat_id))
            if chat is None:
                return {}
            metadata = development_thread_record(session, chat)
            params = _json_obj(getattr(chat, "params", None))
            scope = params.get("orchestrator_scope") if isinstance(params.get("orchestrator_scope"), dict) else {}
            result = {
                "chat_id": int(chat.id),
                "title": chat.title or "",
                **{key: value for key, value in metadata.items() if value not in (None, "")},
                **{key: value for key, value in scope.items() if value not in (None, "")},
            }
            if result.get("project_id"):
                result.setdefault("project_source", "thread")
            else:
                chat_project = getattr(chat, "project_id", None)
                if not chat_project and getattr(chat, "parent_id", None):
                    parent = session.get(Chat, int(chat.parent_id))
                    chat_project = getattr(parent, "project_id", None) if parent is not None else None
                if chat_project:
                    result["project_id"] = int(chat_project)
                    result["project_source"] = "chat"
            ticket_id = result.get("ticket_id")
            if ticket_id:
                from distr.core.kanban.lane_history import current_ticket_lane, recent_lane_history_for_ticket

                current = current_ticket_lane(int(ticket_id))
                if current:
                    result["ticket_lane"] = current
                history = recent_lane_history_for_ticket(int(ticket_id), limit=5)
                if history:
                    result["ticket_lane_history"] = history
            attachments = []
            for item in params.get("incoming_attachments") or []:
                if not isinstance(item, dict):
                    continue
                attachments.append({
                    "name": item.get("name") or item.get("filename") or "attachment",
                    "path": item.get("path") or "",
                    "mime_type": item.get("mime_type") or "",
                    "size": item.get("size") or 0,
                    "extracted_text": str(item.get("extracted_text") or item.get("transcript") or "")[:1500],
                })
            if attachments:
                result["attachments"] = attachments
            return result

    def _fetch_project_for_scope(self, scope: dict[str, Any]) -> DeveloperProjectContext | None:
        project_id = _coerce_int(scope.get("project_id")) if scope else None
        if not project_id:
            return None
        from distr.core.db import get_session
        from distr.core.db.projects import Project

        with get_session() as session:
            project = session.get(Project, project_id)
            return self._project_context(project)

    def _project_context(self, project: Any) -> DeveloperProjectContext | None:
        if project is None:
            return None
        return DeveloperProjectContext(
            id=int(project.id),
            name=project.name or "",
            description=project.description or "",
            folder_location=project.folder_location or "",
            provider=project.provider or "",
            board_id=project.board_id or "",
            board_name=project.board_name or "",
            kanban_board_id=project.kanban_board_id,
            startup_instructions=project.startup_instructions or "",
            context_items=[
                {"id": item.id, "title": item.title, "content_preview": _one_line(item.content or "", 500)}
                for item in list(project.context_items or [])[:8]
            ],
            files=[
                {"id": file.id, "filename": file.filename, "file_path": file.file_path, "description": file.description or ""}
                for file in list(project.files or [])[:12]
            ],
        )

    def _fetch_board_for_scope(
        self,
        scope: dict[str, Any],
        active_project: DeveloperProjectContext | None = None,
    ) -> DeveloperBoardContext | None:
        board_key = str(scope.get("board_key") or "").strip() if scope else ""
        ticket_id = _coerce_int(scope.get("ticket_id")) if scope else None
        if not board_key and not ticket_id:
            return None
        from distr.core.db import get_session
        from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket

        with get_session() as session:
            board = None
            if board_key.lower().startswith("decisions:"):
                board = session.get(KanbanBoard, _coerce_int(board_key.split(":", 1)[1]))
            if board is None and ticket_id:
                ticket = session.get(KanbanTicket, ticket_id)
                lane = session.get(KanbanLane, ticket.lane_id) if ticket and ticket.lane_id else None
                board = session.get(KanbanBoard, lane.board_id) if lane else None
            if board is None:
                return None
            # Reuse the canonical board serializer so scoped and default paths agree.
            return self._board_context(session, board)

    def _board_context(self, session: Any, board: Any) -> DeveloperBoardContext:
        from distr.core.db.kanban import KanbanTicket

        settings = {}
        try:
            from distr.core.utils import load_settings_from_db
            settings = load_settings_from_db()
        except Exception:
            pass
        source_lane = getattr(board, "agent_source_lane", None) or settings.get("kanban_agent_source_lane") or ""
        done_lane = getattr(board, "agent_done_lane", None) or settings.get("kanban_agent_done_lane") or ""
        lanes = []
        for lane in board.lanes or []:
            count = session.query(KanbanTicket).filter(KanbanTicket.lane_id == lane.id).count()
            lanes.append({"id": lane.id, "name": lane.name, "position": lane.position, "ticket_count": count})
        return DeveloperBoardContext(
            id=int(board.id), name=board.name or "", source=board.source or "database",
            external_board_id=board.external_board_id or "", external_url=board.external_url or "",
            default_project_id=board.default_project_id, default_workflow_id=board.default_workflow_id,
            default_action_id=board.default_action_id, send_to_cli=bool(board.send_to_cli),
            source_lane=source_lane, done_lane=done_lane, lanes=lanes,
        )

    def _fetch_active_plan(
        self,
        active_board: DeveloperBoardContext | None,
        active_project: DeveloperProjectContext | None,
    ) -> DeveloperPlanContext | None:
        if not active_board and not active_project:
            return None
        from distr.core.db import get_session
        from distr.core.db.workflow import PlanItem, PlanWorkspace

        board_key = (f"decisions:{active_board.id}" if active_board.source in {"database", "local", "decisions"} else active_board.external_board_id) if active_board else ""
        with get_session() as session:
            query = session.query(PlanWorkspace)
            if active_project:
                query = query.filter(PlanWorkspace.project_id == active_project.id)
            workspace = query.filter(PlanWorkspace.board_key == board_key).first() if board_key else None
            if workspace is None and active_project:
                workspace = session.query(PlanWorkspace).filter(PlanWorkspace.project_id == active_project.id).order_by(PlanWorkspace.modified_at.desc()).first()
            if workspace is None:
                return None
            items = session.query(PlanItem).filter(PlanItem.workspace_id == workspace.id, PlanItem.status != "archived").order_by(PlanItem.sort_order, PlanItem.id).all()
            return DeveloperPlanContext(
                id=int(workspace.id), board_key=workspace.board_key or board_key,
                board_name=workspace.board_name or (active_board.name if active_board else ""),
                project_id=workspace.project_id, root_path=workspace.root_path or "",
                status=workspace.status or "draft", item_count=len(items),
                artifact_types=[item.item_type for item in items if item.item_type],
            )

    def _fetch_active_project(self) -> DeveloperProjectContext | None:
        from distr.core.db import get_session
        from distr.core.db.projects import Project

        with get_session() as session:
            project = (
                session.query(Project).filter(Project.deleted_at.is_(None))
                .filter(Project.in_use == True)  # noqa: E712 - SQLAlchemy comparison
                .order_by(Project.modified_date.desc())
                .first()
            )
            if not project:
                return None

            context_items = [
                {
                    "id": item.id,
                    "title": item.title,
                    "content_preview": _one_line(item.content or "", 500),
                }
                for item in list(project.context_items or [])[:8]
            ]
            files = [
                {
                    "id": file.id,
                    "filename": file.filename,
                    "file_path": file.file_path,
                    "description": file.description or "",
                }
                for file in list(project.files or [])[:12]
            ]
            return DeveloperProjectContext(
                id=project.id,
                name=project.name or "",
                description=project.description or "",
                folder_location=project.folder_location or "",
                provider=project.provider or "",
                board_id=project.board_id or "",
                board_name=project.board_name or "",
                kanban_board_id=project.kanban_board_id,
                startup_instructions=project.startup_instructions or "",
                context_items=context_items,
                files=files,
            )

    def _fetch_active_board(
        self,
        active_project: DeveloperProjectContext | None = None,
    ) -> DeveloperBoardContext | None:
        from distr.core.db import get_session
        from distr.core.db.kanban import KanbanBoard, KanbanTicket

        with get_session() as session:
            board = None
            # The active project's board wins. Work intake routes by the active
            # project, so chat context must describe that same board instead of
            # whichever unrelated board happens to be flagged in_use. Otherwise
            # a question and a work request talk about two different projects.
            if active_project and active_project.kanban_board_id:
                board = (
                    session.query(KanbanBoard)
                    .filter(
                        KanbanBoard.id == active_project.kanban_board_id,
                        KanbanBoard.archived == False,  # noqa: E712
                    )
                    .first()
                )
            if not board:
                board = (
                    session.query(KanbanBoard)
                    .filter(KanbanBoard.in_use == True, KanbanBoard.archived == False)  # noqa: E712
                    .order_by(KanbanBoard.modified_date.desc())
                    .first()
                )
            if not board:
                board = (
                    session.query(KanbanBoard)
                    .filter(KanbanBoard.archived == False)  # noqa: E712
                    .order_by(KanbanBoard.position.asc(), KanbanBoard.id.asc())
                    .first()
                )
            if not board:
                return None

            settings = {}
            try:
                from distr.core.utils import load_settings_from_db

                settings = load_settings_from_db()
            except Exception:
                logger.debug("DeveloperContextAssembler: could not load kanban lane settings", exc_info=True)

            source_lane = (
                getattr(board, "agent_source_lane", None)
                or settings.get("kanban_agent_source_lane")
                or ""
            )
            done_lane = (
                getattr(board, "agent_done_lane", None)
                or settings.get("kanban_agent_done_lane")
                or ""
            )

            lanes: list[dict[str, Any]] = []
            for lane in board.lanes or []:
                ticket_count = (
                    session.query(KanbanTicket)
                    .filter(KanbanTicket.lane_id == lane.id)
                    .count()
                )
                lanes.append({
                    "id": lane.id,
                    "name": lane.name,
                    "position": lane.position,
                    "ticket_count": ticket_count,
                })

            return DeveloperBoardContext(
                id=board.id,
                name=board.name or "",
                source=board.source or "database",
                external_board_id=board.external_board_id or "",
                external_url=board.external_url or "",
                default_project_id=board.default_project_id,
                default_workflow_id=board.default_workflow_id,
                default_action_id=board.default_action_id,
                send_to_cli=bool(board.send_to_cli),
                source_lane=source_lane,
                done_lane=done_lane,
                lanes=lanes,
            )

    def _fetch_active_tickets(
        self,
        active_board: DeveloperBoardContext | None,
        chat_id: int | None = None,
    ) -> list[DeveloperTicketContext]:
        if not active_board:
            return []

        from distr.core.db import get_session
        from distr.core.db.kanban import KanbanLane, KanbanTicket

        terminal = {"completed", "cancelled"}
        with get_session() as session:
            rows = (
                session.query(KanbanTicket, KanbanLane)
                .join(KanbanLane, KanbanTicket.lane_id == KanbanLane.id)
                .filter(KanbanLane.board_id == active_board.id)
                .order_by(KanbanLane.position.asc(), KanbanTicket.position.asc(), KanbanTicket.modified_date.desc())
                .limit(50)
                .all()
            )

            selected: list[tuple[Any, Any]] = []
            for ticket, lane in rows:
                workflow_status = (ticket.workflow_status or "").lower()
                lane_name = (lane.name or "").strip().lower()
                source_lane = (active_board.source_lane or "").strip().lower()
                is_relevant = (
                    workflow_status not in terminal
                    and (
                        workflow_status in {"running", "waiting", "failed"}
                        or (source_lane and lane_name == source_lane)
                        or (not source_lane and _looks_active_lane(lane_name))
                        or (chat_id and ticket.source_chat_id == chat_id)
                    )
                )
                if is_relevant:
                    selected.append((ticket, lane))
                if len(selected) >= 10:
                    break

            return [
                DeveloperTicketContext(
                    id=ticket.id,
                    title=ticket.title or "",
                    lane=lane.name or "",
                    priority=ticket.priority or "medium",
                    workflow_status=ticket.workflow_status or "",
                    linked_project_id=ticket.linked_project_id,
                    linked_workflow_id=ticket.linked_workflow_id,
                    linked_action_id=ticket.linked_action_id,
                    send_to_cli=bool(ticket.send_to_cli),
                    source_chat_id=ticket.source_chat_id,
                    parent_ticket_id=ticket.parent_ticket_id,
                    description_preview=_one_line(ticket.description or "", 300),
                )
                for ticket, lane in selected
            ]

    def _fetch_active_workflows(
        self,
        active_board: DeveloperBoardContext | None,
        active_tickets: list[DeveloperTicketContext],
    ) -> list[DeveloperWorkflowContext]:
        from sqlalchemy import or_

        from distr.core.db import get_session
        from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun, AutoWorkflowStep

        ticket_ids = [ticket.id for ticket in active_tickets]
        with get_session() as session:
            filters = [AutoWorkflowRun.status.in_(["running", "waiting", "failed"])]
            scope_filters = []
            if active_board:
                scope_filters.append(AutoWorkflowRun.board_id == active_board.id)
            if ticket_ids:
                scope_filters.append(AutoWorkflowRun.ticket_id.in_(ticket_ids))
            if scope_filters:
                filters.append(or_(*scope_filters))

            query = (
                session.query(AutoWorkflowRun, AutoWorkflow)
                .join(AutoWorkflow, AutoWorkflowRun.workflow_id == AutoWorkflow.id)
                .filter(*filters)
            )

            rows = query.order_by(AutoWorkflowRun.started_at.desc()).limit(10).all()
            step_ids = [run.current_step_id for run, _workflow in rows if run.current_step_id]
            step_names: dict[int, str] = {}
            if step_ids:
                for step in session.query(AutoWorkflowStep).filter(AutoWorkflowStep.id.in_(step_ids)).all():
                    step_names[step.id] = step.name or ""

            return [
                DeveloperWorkflowContext(
                    id=run.id,
                    name=workflow.name or "",
                    status=run.status or workflow.status or "",
                    workflow_type=workflow.workflow_type or "manual",
                    workflow_id=workflow.id,
                    current_step_id=run.current_step_id,
                    current_step_name=step_names.get(run.current_step_id or 0, ""),
                    board_id=run.board_id,
                    ticket_id=run.ticket_id,
                    parent_run_id=run.parent_run_id,
                    started_at=run.started_at.isoformat() if run.started_at else "",
                    modified_date=workflow.modified_date.isoformat() if workflow.modified_date else "",
                    waiting_kind=_waiting_kind_from_run(run),
                    elapsed_seconds=_elapsed_seconds(run.started_at),
                    live_agent_context=_live_context_from_run_data(run.run_data),
                )
                for run, workflow in rows
            ]

    def _fetch_active_executions(
        self,
        active_project: DeveloperProjectContext | None = None,
    ) -> list[DeveloperExecutionContext]:
        from distr.core.db import get_session
        from distr.core.db.kanban import ProjectExecutionSession
        from distr.core.db.projects import Project

        with get_session() as session:
            query = (
                session.query(ProjectExecutionSession, Project)
                .outerjoin(Project, Project.id == ProjectExecutionSession.project_id)
            )
            if active_project:
                query = query.filter(ProjectExecutionSession.project_id == int(active_project.id))
            rows = (
                query.order_by(ProjectExecutionSession.updated_at.desc(), ProjectExecutionSession.started_at.desc())
                .limit(8)
                .all()
            )
            contexts: list[DeveloperExecutionContext] = []
            for row, project in rows:
                input_packet = _json_obj(row.input_packet)
                output_packet = _json_obj(row.output_packet)
                instruction = input_packet.get("instruction", "") if isinstance(input_packet, dict) else ""
                output = output_packet.get("output", "") if isinstance(output_packet, dict) else ""
                contexts.append(
                    DeveloperExecutionContext(
                        id=row.id,
                        status=row.status or "",
                        backend=row.route_backend or "",
                        project_id=row.project_id,
                        project_name=getattr(project, "name", "") or "",
                        origin=row.origin or "",
                        instruction_preview=_one_line(instruction, 220),
                        output_preview=_one_line(output, 220),
                        error_preview=_one_line(row.error or "", 220),
                        started_at=row.started_at.isoformat() if row.started_at else "",
                        updated_at=row.updated_at.isoformat() if row.updated_at else "",
                        completed_at=row.completed_at.isoformat() if row.completed_at else "",
                    )
                )
            return contexts

    def _fetch_external_agent_context(self) -> dict[str, Any]:
        from distr.core.external_agent_context import build_external_agent_context

        return build_external_agent_context(limit=8)

    def _fetch_user_memory_context(
        self,
        active_project: DeveloperProjectContext | None = None,
        active_board: DeveloperBoardContext | None = None,
        active_workflows: list[DeveloperWorkflowContext] | None = None,
    ) -> str:
        from distr.core.orchestrator_memory import build_memory_context

        workflow_id = None
        run_id = None
        if active_workflows:
            wf = active_workflows[0]
            workflow_id = wf.workflow_id
            run_id = wf.id
        return build_memory_context(
            limit=30,
            project_id=active_project.id if active_project else None,
            board_id=active_board.id if active_board else None,
            workflow_id=workflow_id,
            run_id=run_id,
        )

    def _fetch_board_notes(self, active_board: DeveloperBoardContext | None = None) -> list[dict[str, Any]]:
        from distr.core.kanban.board_notes import load_board_notes

        board_id = active_board.id if active_board else None
        return load_board_notes(board_id=board_id)

    def _fetch_workspace(
        self,
        active_project: DeveloperProjectContext | None,
        active_board: DeveloperBoardContext | None,
        active_tickets: list[DeveloperTicketContext],
        active_workflows: list[DeveloperWorkflowContext],
        user_request: str,
    ) -> dict[str, Any]:
        from distr.core.workspace_memory.reader import load_workspace_context

        project_id = active_project.id if active_project else None
        board_id = active_board.id if active_board else None
        workflow_id = None
        run_id = None
        ticket_id = None
        if active_workflows:
            wf = active_workflows[0]
            workflow_id = wf.workflow_id
            run_id = wf.id
            ticket_id = wf.ticket_id
        elif active_tickets:
            ticket_id = active_tickets[0].id
        folder = active_project.folder_location if active_project else ""
        ctx = load_workspace_context(
            project_id=project_id,
            board_id=board_id,
            workflow_id=workflow_id,
            run_id=run_id,
            ticket_id=ticket_id,
            folder_location=folder,
            ensure=True,
            include_pickup_brief=True,
            pickup_char_budget=2000,
        )
        return {
            "companion_paths": ctx.companion_paths,
            "projection_path": ctx.projection_path,
            "router_chain": ctx.router_chain,
            "handoff_preview": ctx.handoff_preview,
            "pickup_brief": ctx.pickup_brief,
            "org_router": ctx.org_router,
            "references_index": ctx.references_index,
        }

    def _build_pickup_brief(self, workspace: dict[str, Any]) -> str:
        from distr.core.workspace_memory.pickup_handoff import build_pickup_brief, load_decisions_json

        paths = workspace.get("companion_paths") or {}
        for key, entity_type in (
            ("run", "runs"),
            ("project", "projects"),
            ("board", "boards"),
            ("workflow", "workflows"),
        ):
            root = paths.get(key)
            if not root:
                continue
            entity_id = root.rstrip("/").split("/")[-1]
            decisions = load_decisions_json(entity_type, entity_id)
            return build_pickup_brief(
                entity_type=entity_type,
                entity_id=entity_id,
                decisions=decisions,
            )
        return ""

    def _perform_handoff(self, workspace: dict[str, Any], user_request: str) -> dict[str, str]:
        from distr.core.workspace_memory.pickup_handoff import load_decisions_json, perform_handoff

        paths = workspace.get("companion_paths") or {}
        summary = (user_request or "").strip() or "Session handoff requested."
        for key, entity_type in (
            ("run", "runs"),
            ("project", "projects"),
            ("board", "boards"),
            ("workflow", "workflows"),
        ):
            root = paths.get(key)
            if not root:
                continue
            entity_id = root.rstrip("/").split("/")[-1]
            decisions = load_decisions_json(entity_type, entity_id)
            return perform_handoff(
                entity_type,
                entity_id,
                summary=summary,
                source="chat_handoff",
                extra=decisions,
            )
        return {}

    def _recommend_skills(self, user_request: str) -> list[DeveloperSkillContext]:
        if not (user_request or "").strip():
            return []
        from distr.core.agent.ticket_intent import recommend_skills_for_ticket

        return [
            DeveloperSkillContext(name=rec.name, reason=rec.reason)
            for rec in recommend_skills_for_ticket(user_request)
        ]

    def _fetch_ecosystem_snapshot(self) -> dict[str, Any]:
        from distr.core.db import get_session
        from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
        from distr.core.db.projects import Project
        from distr.core.db.workflow import AutoWorkflow

        board_health: list[str] = []
        unscoped: list[str] = []
        projects_missing_folder: list[str] = []
        workflow_names: dict[str, int] = {}
        board_names: dict[str, int] = {}

        with get_session() as session:
            boards = (
                session.query(KanbanBoard)
                .filter(KanbanBoard.archived == False)  # noqa: E712
                .order_by(KanbanBoard.position.asc(), KanbanBoard.id.asc())
                .limit(30)
                .all()
            )
            for board in boards:
                name = (board.name or f"Board {board.id}").strip()
                board_names[name] = int(board.id)
                lanes = (
                    session.query(KanbanLane)
                    .filter(KanbanLane.board_id == board.id)
                    .order_by(KanbanLane.position.asc())
                    .all()
                )
                lane_counts = []
                backlog_count = current_count = 0
                for lane in lanes:
                    count = session.query(KanbanTicket).filter(KanbanTicket.lane_id == lane.id).count()
                    lane_counts.append(f"{lane.name}={count}")
                    lname = (lane.name or "").strip().lower()
                    if lname in {"backlog", "todo", "to do"}:
                        backlog_count += count
                    if lname in {"current", "active", "in progress", "in-progress", "doing"}:
                        current_count += count
                if backlog_count and not current_count:
                    board_health.append(
                        f"#{board.id} {name}: backlog has {backlog_count} ticket(s), current lane empty"
                    )
                if not board.default_project_id:
                    board_health.append(f"#{board.id} {name}: no default_project_id — harness dispatch may fail")
                if lane_counts:
                    board_health.append(f"#{board.id} {name} lanes: {', '.join(lane_counts[:8])}")

                rows = (
                    session.query(KanbanTicket, KanbanLane)
                    .join(KanbanLane, KanbanTicket.lane_id == KanbanLane.id)
                    .filter(KanbanLane.board_id == board.id)
                    .limit(80)
                    .all()
                )
                for ticket, lane in rows:
                    if not ticket.linked_project_id and not board.default_project_id:
                        unscoped.append(
                            f"ticket #{ticket.id} on board #{board.id} ({lane.name}): no linked project"
                        )

            projects = session.query(Project).filter(Project.deleted_at.is_(None)).order_by(Project.modified_date.desc()).limit(40).all()
            for project in projects:
                if not (project.folder_location or "").strip():
                    projects_missing_folder.append(f"#{project.id} {project.name or 'Project'}: no folder_location")

            workflows = (
                session.query(AutoWorkflow)
                .order_by(AutoWorkflow.modified_date.desc())
                .limit(40)
                .all()
            )
            for wf in workflows:
                wname = (wf.name or f"Workflow {wf.id}").strip()
                workflow_names[wname] = int(wf.id)

        return {
            "name_index": {
                "workflows": workflow_names,
                "boards": board_names,
            },
            "board_health": board_health[:20],
            "unscoped_tickets": unscoped[:20],
            "projects_missing_folder": projects_missing_folder[:15],
        }


def build_developer_context(
    settings: dict[str, Any] | None = None,
    user_request: str = "",
    chat_id: int | None = None,
) -> DeveloperWorkContext:
    return DeveloperContextAssembler().build(settings=settings, user_request=user_request, chat_id=chat_id)


def format_developer_context_dict_for_prompt(
    context: dict[str, Any] | None,
    max_chars: int = 2200,
) -> str:
    """Render a stored DeveloperWorkContext dict without requiring ORM access."""
    if not isinstance(context, dict):
        return ""

    runtime = context.get("runtime") or {}
    project = context.get("active_project") or {}
    board = context.get("active_board") or {}
    tickets = context.get("active_tickets") or []
    workflows = context.get("active_workflows") or []
    executions = context.get("active_executions") or []
    external_agent_context = context.get("external_agent_context") or {}
    user_memory_context = context.get("user_memory_context") or ""
    board_notes = context.get("board_notes") or []
    skills = context.get("recommended_skills") or []
    active_thread = context.get("active_thread") or {}
    ide_thread_locks = context.get("ide_thread_locks") or {}

    lines: list[str] = ["Developer workflow context:"]
    if runtime.get("cwd"):
        lines.append(f"- cwd: {runtime.get('cwd')}")
    if runtime.get("current_chat_id"):
        lines.append(f"- current_chat_id: {runtime.get('current_chat_id')}")
    if "debug_mode" in runtime:
        lines.append(f"- debug_mode: {bool(runtime.get('debug_mode'))}")

    if project:
        folder = f" ({project.get('folder_location')})" if project.get("folder_location") else ""
        lines.append(f"- active_project: #{project.get('id')} {project.get('name', '')}{folder}")

    if isinstance(active_thread, dict) and active_thread.get("chat_id"):
        thread_bits = [f"chat={active_thread.get('chat_id')}"]
        if active_thread.get("ticket_id"):
            thread_bits.append(f"ticket={active_thread.get('ticket_id')}")
        if active_thread.get("ticket_lane"):
            thread_bits.append(f"lane={active_thread.get('ticket_lane')}")
        lines.append("- development_harness_thread: " + ", ".join(thread_bits))
        history = active_thread.get("ticket_lane_history") or []
        if history:
            recent = "; ".join(
                f"{(row.get('from_lane') or 'created')}→{row.get('to_lane')}"
                for row in history[:5]
                if isinstance(row, dict)
            )
            if recent:
                lines.append(f"  ticket_lane_history: {recent}")
        for item in (active_thread.get("attachments") or [])[:12]:
            if not isinstance(item, dict):
                continue
            path_value = str(item.get("path") or "")
            name = str(item.get("name") or "attachment")
            mime = str(item.get("mime_type") or "")
            lines.append(f"  attachment: {name} ({mime}): {path_value}")
            excerpt = str(item.get("extracted_text") or item.get("transcript") or "").strip()
            if excerpt:
                lines.append(f"    extracted_text: {_one_line(excerpt, 400)}")
    if isinstance(ide_thread_locks, dict) and ide_thread_locks.get("by_surface"):
        from distr.core.ide_threads.lock import format_locks_for_prompt

        lines.extend(format_locks_for_prompt(ide_thread_locks))

    if board:
        lines.append(f"- active_board: #{board.get('id')} {board.get('name', '')} [{board.get('source') or 'database'}]")
        lane_bits = [
            f"{lane.get('name')}={lane.get('ticket_count', 0)}"
            for lane in (board.get("lanes") or [])[:8]
            if isinstance(lane, dict)
        ]
        if lane_bits:
            lines.append(f"  lanes: {', '.join(lane_bits)}")
        if board.get("default_project_id") or board.get("default_workflow_id") or board.get("send_to_cli"):
            lines.append(
                "  defaults: "
                f"project={board.get('default_project_id') or 'none'}, "
                f"workflow={board.get('default_workflow_id') or 'none'}, "
                f"send_to_cli={bool(board.get('send_to_cli'))}"
            )

    if tickets:
        lines.append("- active_tickets:")
        for ticket in [t for t in tickets if isinstance(t, dict)][:8]:
            status = f", workflow={ticket.get('workflow_status')}" if ticket.get("workflow_status") else ""
            lines.append(
                f"  - #{ticket.get('id')} {ticket.get('title', '')} "
                f"(lane={ticket.get('lane', '')}, priority={ticket.get('priority', 'medium')}{status})"
            )

    if workflows:
        lines.append("- active_workflows:")
        for workflow in [w for w in workflows if isinstance(w, dict)][:8]:
            step = f", step={workflow.get('current_step_name') or workflow.get('current_step_id')}" if workflow.get("current_step_id") else ""
            ticket = f", ticket={workflow.get('ticket_id')}" if workflow.get("ticket_id") else ""
            lines.append(
                f"  - run #{workflow.get('id')} {workflow.get('name', '')} "
                f"({workflow.get('status', '')}{step}{ticket})"
            )
            live_summary = _live_agent_context_line(workflow.get("live_agent_context") or {})
            if live_summary:
                lines.append(f"    live_agent_context: {live_summary}")

    if executions:
        lines.append("- active_project_executions:")
        for execution in [e for e in executions if isinstance(e, dict)][:6]:
            detail = execution.get("instruction_preview") or execution.get("output_preview") or execution.get("error_preview") or ""
            suffix = f": {_one_line(detail, 180)}" if detail else ""
            lines.append(
                f"  - session #{execution.get('id')} {execution.get('backend', '')} "
                f"({execution.get('status', '')}, origin={execution.get('origin') or 'unknown'}, "
                f"project={execution.get('project_name') or execution.get('project_id')}){suffix}"
            )

    if external_agent_context:
        try:
            from distr.core.external_agent_context import format_external_agent_context_for_prompt

            external_text = format_external_agent_context_for_prompt(external_agent_context, max_chars=1400)
            if external_text:
                lines.append(external_text)
        except Exception:
            pass

    if user_memory_context:
        lines.append(str(user_memory_context))

    workspace = context.get("workspace") or {}
    if workspace:
        preview = (workspace.get("handoff_preview") or "").strip()
        projection = (workspace.get("projection_path") or "").strip()
        if projection:
            lines.append(f"- workspace_projection: {projection}")
        if preview:
            lines.append(f"- workspace_handoff: {_one_line(preview, 220)}")
        pickup_brief = (workspace.get("pickup_brief") or "").strip()
        if pickup_brief:
            lines.append(pickup_brief[:2000])

    if board_notes:
        from distr.core.kanban.board_notes import format_board_notes_for_prompt

        notes_block = format_board_notes_for_prompt(board_notes, max_notes=10, max_content_chars=320)
        if notes_block:
            lines.append(notes_block)

    if skills:
        lines.append("- recommended_skills:")
        for skill in [s for s in skills if isinstance(s, dict)][:5]:
            lines.append(f"  - {skill.get('name', '')}: {_one_line(skill.get('reason', ''), 160)}")

    text = "\n".join(lines)
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 1].rstrip() + "…"


def _waiting_kind_from_run(run: Any) -> str:
    try:
        data = json.loads(run.run_data or "{}") or {}
    except Exception:
        return ""
    return str(data.get("waiting_kind") or "").strip()


def _elapsed_seconds(started_at: Any) -> int | None:
    if not started_at:
        return None
    try:
        if getattr(started_at, "tzinfo", None) is None:
            started = started_at.replace(tzinfo=timezone.utc)
        else:
            started = started_at
        delta = datetime.now(timezone.utc) - started.astimezone(timezone.utc)
        return max(0, int(delta.total_seconds()))
    except Exception:
        return None


def _safe_call(label: str, warnings: list[str], func, *args):
    try:
        return func(*args)
    except Exception:
        logger.warning("DeveloperContextAssembler: failed to fetch %s", label, exc_info=True)
        warnings.append(f"{label} unavailable")
        return None


def _live_context_from_run_data(raw: str | None) -> dict[str, Any]:
    try:
        data = json.loads(raw or "{}")
    except Exception:
        return {}
    live = data.get("live_agent_context")
    if isinstance(live, dict) and live:
        return live
    last = data.get("last_codex_bridge_state")
    if isinstance(last, dict) and last:
        return last
    events = data.get("codex_bridge_events")
    if isinstance(events, list) and events:
        tail = [event for event in events if isinstance(event, dict)][-10:]
        if tail:
            return {"recent_events": tail, **tail[-1]}
    return {}


def _json_obj(raw: str | None) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except Exception:
        return {}
    return value if isinstance(value, dict) else {}


def _live_agent_context_line(live: dict[str, Any] | None, max_chars: int = 360) -> str:
    if not isinstance(live, dict) or not live:
        return ""
    parts: list[str] = []
    event_type = live.get("last_event_type") or live.get("event_type")
    status = live.get("last_status") or live.get("status")
    if event_type:
        parts.append(f"event={event_type}")
    if status:
        parts.append(f"status={status}")
    steer = live.get("latest_user_steer")
    if steer:
        parts.append(f"user_steer={_one_line(steer, 140)}")
    terminal = live.get("latest_terminal_summary")
    if terminal:
        parts.append(f"summary={_one_line(terminal, 140)}")
    message = live.get("last_message") or live.get("message")
    if message and not steer and not terminal:
        parts.append(f"message={_one_line(message, 160)}")
    execution_session_id = live.get("execution_session_id")
    if execution_session_id:
        parts.append(f"execution_session={execution_session_id}")
    if not parts:
        recent = live.get("recent_events")
        if isinstance(recent, list) and recent:
            last = next((event for event in reversed(recent) if isinstance(event, dict)), None)
            if last:
                return _live_agent_context_line(last, max_chars=max_chars)
    text = "; ".join(parts)
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 1].rstrip() + "…"


def _coerce_int(value: Any) -> int | None:
    try:
        if value is None or value == "":
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _debug_mode() -> bool:
    try:
        from distr.core.agent.ticket_intent import is_debug_enabled

        return bool(is_debug_enabled())
    except Exception:
        return False


def _one_line(value: str, max_chars: int) -> str:
    text = " ".join((value or "").split())
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 1].rstrip() + "…"


def _looks_active_lane(name: str) -> bool:
    normalized = (name or "").strip().lower()
    return normalized in {
        "active",
        "current",
        "doing",
        "in progress",
        "in-progress",
        "next",
        "ready",
        "selected",
        "working",
    }
