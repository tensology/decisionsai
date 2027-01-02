"""
Workflow tools for the agent — CRUD and execution for AutoWorkflow definitions.
"""

import json
import logging
import re
from typing import Any, List, Optional, Type

from distr.core.agent.tool_voice_format import voice_then_reference
from langchain.tools import BaseTool
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator

logger = logging.getLogger(__name__)

# Lightweight in-process workflow context memory for ambiguous follow-ups
# like "continue", "that workflow", or "what's running".
_last_workflow_context: dict[str, Optional[int]] = {
    "workflow_id": None,
    "run_id": None,
}


def _remember_workflow_context(
    workflow_id: Optional[int] = None,
    run_id: Optional[int] = None,
) -> None:
    if workflow_id is not None:
        _last_workflow_context["workflow_id"] = int(workflow_id)
    if run_id is not None:
        _last_workflow_context["run_id"] = int(run_id)


def _get_remembered_workflow_id() -> Optional[int]:
    return _last_workflow_context.get("workflow_id")


def _get_remembered_run_id() -> Optional[int]:
    return _last_workflow_context.get("run_id")


# Spoken-first summaries for TTS: avoid brackets, snake_case action types, and digit-heavy lists.

_CARDINAL_WORDS = (
    "zero",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
    "thirteen",
    "fourteen",
    "fifteen",
    "sixteen",
    "seventeen",
    "eighteen",
    "nineteen",
    "twenty",
)


def _cardinal_word(n: int) -> str:
    """Small integers as words for friendlier tool text (aligns with TTS guidance)."""
    if n < 0:
        return "several"
    if n < len(_CARDINAL_WORDS):
        return _CARDINAL_WORDS[n]
    return str(n)


def _humanize_action_phrase(action_type: str) -> str:
    return {
        "agent_instruction": "hands-on agent work",
        "playwright": "browser automation",
        "execute_code": "scripted code",
        "run_command": "a shell command",
        "send_to_project_cli": "your project terminal",
        "http_request": "a web request",
        "play_recording": "replaying a recording",
        "set_variable": "updating workflow variables",
    }.get((action_type or "").strip().lower(), "automation")


def _tts_workflow_summary(wf: dict) -> str:
    """Plain-language paragraph(s) safe to read aloud — no technical markup."""
    name = (wf.get("name") or "Workflow").strip()
    steps = wf.get("steps") or []
    n = len(steps)
    if n == 0:
        return (
            f"I opened {name}. There are no steps yet — you can add them anytime "
            "from the Workflows page."
        )

    parts = [f"I opened {name}. It has {_cardinal_word(n)} steps."]
    if n <= 4:
        flow_bits = []
        for s in steps:
            nm = (s.get("name") or "step").strip()
            kind = _humanize_action_phrase(str(s.get("action_type") or ""))
            flow_bits.append(f"{nm}, which uses {kind}")
        parts.append("In order, those are: " + "; ".join(flow_bits) + ".")
    else:
        first = (steps[0].get("name") or "the first step").strip()
        mid = (steps[n // 2].get("name") or "a middle step").strip()
        last = (steps[-1].get("name") or "the last step").strip()
        parts.append(
            f"They start with {first}, include work such as {mid}, and finish with {last}. "
            "If you want every title read out, say so and I will walk through them slowly."
        )
    parts.append("It is all saved — open Workflows whenever you want to fine-tune wording.")
    return " ".join(parts)


def _reference_workflow_block(wf: dict, *, header: str = "") -> str:
    """Technical dump after REFERENCE — model must not read aloud (system prompt)."""
    lines = []
    if header:
        lines.append(header)
    lines.append(f"Workflow: {wf.get('name', 'Untitled')} (ID {wf.get('id', '?')})")
    if wf.get("description"):
        lines.append(f"Description: {wf['description']}")
    steps = wf.get("steps", [])
    if steps:
        lines.append(f"Steps ({len(steps)}):")
        for s in steps:
            action = s.get("action_type", "agent_instruction")
            status = s.get("status", "pending")
            nm = s.get("name", "Unnamed")
            sid = s.get("id")
            sid_tag = f" (step_id={sid})" if sid is not None else ""
            lines.append(f"  {int(s.get('position', 0)) + 1}. {nm}{sid_tag} [{action}] — {status}")
            ins = s.get("instruction")
            if ins:
                lines.append(f"     Instruction: {ins[:180]}...")
    runs = wf.get("runs", [])
    if runs:
        lines.append(f"Recent runs ({len(runs)}):")
        for r in runs[:5]:
            lines.append(f"  Run {r['id']}: {r['status']} (started {r.get('started_at', '?')})")
    return "\n".join(lines)


def _tts_list_workflows_summary(workflows: list) -> str:
    n = len(workflows)
    if n == 0:
        return "You do not have any workflows saved yet."
    if n == 1:
        w = workflows[0]
        return (
            f"You have one workflow saved: {w.get('name', 'Untitled')}. "
            "Say if you want me to walk through its steps."
        )
    names = [str(w.get("name") or "Untitled").strip() for w in workflows[:5]]
    tail = ""
    if n > 5:
        tail = f" There are {_cardinal_word(n)} total; showing the first five names."
    joined = ", ".join(names[:-1]) + f", and {names[-1]}" if len(names) > 1 else names[0]
    return f"You have {_cardinal_word(n)} workflows: {joined}.{tail}"


def _reference_list_block(workflows: list) -> str:
    lines = ["Workflows:"]
    for w in workflows:
        sched = ""
        if w.get("schedule_enabled"):
            sched = f" [scheduled: {w.get('schedule_preset', '?')}"
            if w.get("schedule_time"):
                sched += f" at {w['schedule_time']}"
            sched += "]"
        lines.append(f"- ID {w['id']}: {w['name']} ({w['step_count']} steps){sched}")
    return "\n".join(lines)


def _scheduled_schedule_from_workflow(wf: Any) -> dict[str, Any]:
    preset = (getattr(wf, "schedule_preset", "") or "").strip().lower()
    days = (getattr(wf, "schedule_days", "") or "").strip()
    if preset == "once":
        return {
            "kind": "once",
            "run_at": getattr(wf, "schedule_time", "") or "",
            "timezone": getattr(wf, "schedule_timezone", "") or "",
        }
    if preset == "daily":
        return {
            "kind": "daily",
            "time": getattr(wf, "schedule_time", "") or "",
            "timezone": getattr(wf, "schedule_timezone", "") or "",
        }
    if preset == "weekly" and days == "1,2,3,4,5":
        return {
            "kind": "weekdays",
            "time": getattr(wf, "schedule_time", "") or "",
            "timezone": getattr(wf, "schedule_timezone", "") or "",
        }
    return {
        "kind": "weekly",
        "weekday": days or "1",
        "time": getattr(wf, "schedule_time", "") or "",
        "timezone": getattr(wf, "schedule_timezone", "") or "",
    }


def _scheduled_action_from_step(step: Any) -> dict[str, Any]:
    if not step:
        return {"type": "keypress", "key": "enter"}
    if getattr(step, "action_type", "") == "play_recording":
        return {"type": "play_recording", "recording_name": getattr(step, "recording_filename", "") or ""}
    config = {}
    raw_config = getattr(step, "config", None)
    if isinstance(raw_config, dict):
        config = raw_config
    elif raw_config:
        try:
            config = json.loads(raw_config)
        except Exception:
            config = {}
    action = config.get("scheduled_action")
    if isinstance(action, dict) and action.get("type"):
        return action
    return {"type": "type_text", "text": getattr(step, "instruction", "") or ""}


def _next_run_for_scheduled_workflow(workflow_data: dict[str, Any]) -> Any:
    from distr.core.workflow.scheduler import _next_run_from_cron, schedule_to_cron

    cron = schedule_to_cron(
        workflow_data.get("schedule_preset"),
        workflow_data.get("schedule_time"),
        workflow_data.get("schedule_timezone"),
        workflow_data.get("schedule_days"),
    )
    return (
        _next_run_from_cron(
            cron,
            timezone=workflow_data.get("schedule_timezone"),
            allow_current_minute=True,
        )
        if cron
        else None
    )


def _scheduled_action_reference(items: list[dict[str, Any]]) -> str:
    lines = ["Scheduled actions:"]
    for item in items:
        status = "enabled" if item.get("enabled") else "disabled"
        schedule = item.get("schedule") or {}
        if schedule.get("kind") == "once":
            when = f"once at {schedule.get('run_at') or '?'}"
        elif schedule.get("kind") == "weekdays":
            when = f"weekdays at {schedule.get('time') or '?'}"
        elif schedule.get("kind") == "daily":
            when = f"daily at {schedule.get('time') or '?'}"
        else:
            when = f"{schedule.get('weekday') or 'weekly'} at {schedule.get('time') or '?'}"
        kind = item.get("kind") or "desktop_action"
        lines.append(
            f"- [{kind}] ID {item.get('workflow_id')}: {item.get('title')} — {status}, {when}, "
            f"next_run_at={item.get('next_run_at') or 'none'}"
        )
    return "\n".join(lines)


# --- List workflows ---
class ListWorkflowsInput(BaseModel):
    limit: int = Field(default=20, description="Max workflows to return")
    search: Optional[str] = Field(default=None, description="Search by workflow name")


class ListWorkflowsTool(BaseTool):
    name: str = "list_workflows"
    description: str = (
        "List all workflows from the workflow automation engine. "
        "Use when user asks 'what workflows do I have', 'show my workflows', "
        "'list workflows', 'what workflows are available'. "
        "Returns workflow definitions (templates with steps), NOT run history."
    )
    args_schema: Type[BaseModel] = ListWorkflowsInput

    def _run(self, limit: int = 20, search: Optional[str] = None, **kwargs) -> str:
        try:
            from distr.core.workflow.service import list_workflows
            workflows = list_workflows(limit=limit, search=search)
            if not workflows:
                return voice_then_reference(
                    "You do not have any workflows saved yet.",
                    "No workflows found.",
                )
            spoken = _tts_list_workflows_summary(workflows)
            return voice_then_reference(spoken, _reference_list_block(workflows))
        except Exception as e:
            logger.error("list_workflows failed: %s", e, exc_info=True)
            return f"Error: {str(e)}"

    async def _arun(self, **kwargs) -> str:
        return self._run(**kwargs)



# --- Get workflow details ---
class GetWorkflowInput(BaseModel):
    workflow_id: Optional[int] = Field(default=None, description="Workflow ID to retrieve")
    workflow_name: Optional[str] = Field(default=None, description="Workflow name (fuzzy match) if workflow_id omitted")


class GetWorkflowTool(BaseTool):
    name: str = "get_workflow"
    description: str = (
        "Get details of a specific workflow including all its steps, variables, and recent run history. "
        "Use when user asks 'show me workflow X', 'what steps does Development have', "
        "'show the Development workflow', 'what's in workflow 3'."
    )
    args_schema: Type[BaseModel] = GetWorkflowInput

    def _run(self, workflow_id: Optional[int] = None, workflow_name: Optional[str] = None, **kwargs) -> str:
        try:
            from distr.core.workflow.workflow_resolve import resolve_workflow_id

            resolved_id, err = resolve_workflow_id(workflow_id=workflow_id, workflow_name=workflow_name)
            if err or resolved_id is None:
                return voice_then_reference(
                    "I could not find that workflow.",
                    err or "Workflow not found.",
                )
            workflow_id = resolved_id
            from distr.core.workflow.service import get_workflow
            wf = get_workflow(workflow_id)
            if not wf:
                return voice_then_reference(
                    "I could not find a workflow with that ID.",
                    f"Workflow {workflow_id} not found.",
                )
            _remember_workflow_context(workflow_id=workflow_id)
            spoken = _tts_workflow_summary(wf)
            ref = _reference_workflow_block(wf)
            return voice_then_reference(spoken, ref)
        except Exception as e:
            logger.error("get_workflow failed: %s", e, exc_info=True)
            return f"Error: {str(e)}"

    async def _arun(self, **kwargs) -> str:
        return self._run(**kwargs)


# --- Run a workflow ---
class RunWorkflowInput(BaseModel):
    workflow_id: Optional[int] = Field(default=None, description="Workflow ID to run")
    workflow_name: Optional[str] = Field(default=None, description="Workflow name if workflow_id omitted")
    context: Optional[str] = Field(default=None, description="Optional context to prepend to the first step instruction")
    ticket_ids: List[int] = Field(default_factory=list, description="Ordered board ticket IDs to run as one verified sequential/parallel group")
    append_to_run_id: Optional[int] = Field(default=None, description="Active sequential run ID whose ticket group should receive these ticket_ids")


class RunWorkflowTool(BaseTool):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    _chat_manager: Any = PrivateAttr(default=None)

    name: str = "run_workflow"
    description: str = (
        "Start a workflow run. Executes all steps in sequence using the workflow engine. "
        "Use when user asks 'run the Development workflow', 'start workflow X', "
        "'execute that workflow', 'run it'. When work is already scoped into tickets, "
        "pass ticket_ids so the engine preserves ticket/project context and the workflow queue policy. "
        "When called inside a Development thread, the workflow orchestrator remains a sub-agent of that same thread."
    )
    args_schema: Type[BaseModel] = RunWorkflowInput

    def __init__(self, chat_manager=None, **kwargs):
        super().__init__(**kwargs)
        self._chat_manager = chat_manager

    def _current_chat_id(self) -> Optional[int]:
        if self._chat_manager is None:
            return None
        try:
            value = self._chat_manager.get_current_chat()
            return int(value) if value is not None else None
        except (TypeError, ValueError, AttributeError):
            return None

    def _run(self, workflow_id: Optional[int] = None, workflow_name: Optional[str] = None, context: Optional[str] = None, ticket_ids: Optional[List[int]] = None, append_to_run_id: Optional[int] = None, **kwargs) -> str:
        try:
            from distr.core.workflow.workflow_resolve import resolve_workflow_id

            resolved_id, err = resolve_workflow_id(workflow_id=workflow_id, workflow_name=workflow_name)
            if err or resolved_id is None:
                return f"Failed to start workflow: {err or 'not found'}"
            workflow_id = resolved_id
            ticket_ids = list(dict.fromkeys(int(ticket_id) for ticket_id in (ticket_ids or [])))
            if ticket_ids:
                if len(ticket_ids) > 100:
                    return "Failed to start workflow: a ticket group may contain at most 100 tickets"
                from distr.core.workflow.dispatcher import start_workflow_ticket_group
                from distr.core.workflow.ticket_dispatch import build_ticket_run_item

                items = [build_ticket_run_item(ticket_id, workflow_id) for ticket_id in ticket_ids]
                if append_to_run_id:
                    from distr.core.workflow.dispatcher import append_workflow_ticket_group

                    result = append_workflow_ticket_group(append_to_run_id, items)
                    if result.get("error"):
                        return f"Failed to extend workflow ticket group: {result['error']}"
                    return (
                        f"I added {len(result.get('appended_ticket_ids') or [])} tickets to the active Development queue. "
                        f"There are {int(result.get('queued_count') or 0)} tickets waiting behind the current one. "
                        f"The current work keeps running; the queued tickets will follow in order."
                    )
                result = start_workflow_ticket_group(workflow_id, items, dispatch_async=True)
                if result.get("error"):
                    return f"Failed to start workflow ticket group: {result['error']}"
                started = result.get("started") or []
                first_run_id = started[0].get("run_id") if started else None
                _remember_workflow_context(workflow_id=workflow_id, run_id=first_run_id)
                queued = int(result.get("queued_count") or 0)
                return (
                    f"I started the first of {len(ticket_ids)} selected tickets. "
                    f"The remaining {queued} will follow in order through the same workflow. "
                    f"You can keep working; I will report progress and any decision that needs you. "
                    f"REFERENCE: group_id={result.get('group_id')}; first_run_id={first_run_id}; "
                    f"ticket_ids={','.join(str(ticket_id) for ticket_id in ticket_ids)}"
                )
            from distr.core.workflow.work_dispatch import dispatch_work_item

            host_chat_id = self._current_chat_id()
            if host_chat_id is None:
                return (
                    "Failed to start workflow: no open Development thread. "
                    "Open or continue a thread, then call run_workflow so the steps run inside that conversation."
                )
            result = dispatch_work_item(
                workflow_id=int(workflow_id),
                chat_id=int(host_chat_id),
                context=context or "",
                source_type="agent_tool",
                dispatch_async=True,
            )
            if "error" in result:
                return f"Failed to start workflow: {result['error']}"
            run_id = result.get("run_id")
            _remember_workflow_context(workflow_id=workflow_id, run_id=run_id)
            return (
                f"Workflow run started in this Development thread "
                f"(run ID {run_id}, thread {result.get('chat_id') or host_chat_id}). "
                f"Steps are executing in sequence inside the conversation."
            )
        except Exception as e:
            logger.error("run_workflow failed: %s", e, exc_info=True)
            return f"Error: {str(e)}"

    async def _arun(self, **kwargs) -> str:
        return self._run(**kwargs)


# --- Cancel a workflow run ---
class CancelWorkflowRunInput(BaseModel):
    run_id: int = Field(description="Workflow run ID to cancel")


class CancelWorkflowRunTool(BaseTool):
    name: str = "cancel_workflow_run"
    description: str = (
        "Cancel an active workflow run. Stops the current step and shuts down the agent. "
        "Use when user asks 'stop that workflow', 'cancel the run', 'stop the Development workflow'."
    )
    args_schema: Type[BaseModel] = CancelWorkflowRunInput

    def _run(self, run_id: int, **kwargs) -> str:
        try:
            from distr.core.workflow.service import cancel_run
            success = cancel_run(run_id, cancel_source="operator")
            if success:
                _remember_workflow_context(run_id=run_id)
                return f"Workflow run {run_id} cancelled."
            return f"Could not cancel run {run_id} — it may not exist or already finished."
        except Exception as e:
            logger.error("cancel_workflow_run failed: %s", e, exc_info=True)
            return f"Error: {str(e)}"

    async def _arun(self, **kwargs) -> str:
        return self._run(**kwargs)



# --- Get project status (meshes workflow runs + CLI results + ticket board) ---
_STATUS_FILLER_RE = re.compile(
    r"\b(?:what(?:'s|\s+is|\s+are)|whats|please|tell\s+me|show\s+me|give\s+me|"
    r"the|a|an|any|all|current(?:ly)?|right\s+now|at\s+the\s+moment|"
    r"in\s+flight|in\s+progress|on\s+the\s+go|running|going\s+on|happening|"
    r"status|progress|update|summary)\b",
    re.IGNORECASE,
)


def _extract_project_name_from_status_text(text: str) -> str:
    """Pull a project name out of a free-text status question when one is named."""
    raw = re.sub(r"[?!.,;:]+", " ", str(text or "")).strip()
    if not raw:
        return ""
    named = re.search(
        r"\b(?:status|progress|update|latest)\s+(?:on|of|for)\s+(?:the\s+)?(.+)$",
        raw,
        re.IGNORECASE,
    )
    if named:
        candidate = _STATUS_FILLER_RE.sub(" ", named.group(1))
        candidate = re.sub(r"\s+", " ", candidate).strip(" -")
        if candidate and candidate.lower() not in {"project", "work", "job", "jobs"}:
            return candidate
    leftover = _STATUS_FILLER_RE.sub(" ", raw)
    leftover = re.sub(r"\s+", " ", leftover).strip(" -")
    if leftover and leftover.lower() not in {"project", "work", "job", "jobs", "me"}:
        # Bare leftovers like "Tensology" after stripping status filler.
        if len(leftover.split()) <= 4:
            return leftover
    return ""


def _wants_older_failures(text: str) -> bool:
    return bool(re.search(r"\b(?:older|all|previous|past)\s+fail", str(text or ""), re.IGNORECASE))


def _wants_stale_details(text: str) -> bool:
    return bool(re.search(r"\b(?:stale|stuck|hung|no activity)\b", str(text or ""), re.IGNORECASE))


def _cli_progress_item(db, workflow) -> dict[str, Any]:
    """Build a liveness snapshot for one in-progress CLI/pi workflow."""
    from distr.core.db.kanban import ProjectExecutionEvent, ProjectExecutionSession
    from distr.core.db.workflow import AutoWorkflowRun, AutoWorkflowStep

    latest_step = (
        db.query(AutoWorkflowStep)
        .filter(AutoWorkflowStep.workflow_id == workflow.id)
        .order_by(AutoWorkflowStep.modified_date.desc())
        .first()
    )
    latest_run = (
        db.query(AutoWorkflowRun)
        .filter(AutoWorkflowRun.workflow_id == workflow.id)
        .order_by(AutoWorkflowRun.started_at.desc(), AutoWorkflowRun.id.desc())
        .first()
    )
    session = (
        db.query(ProjectExecutionSession)
        .filter(ProjectExecutionSession.workflow_id == workflow.id)
        .order_by(ProjectExecutionSession.updated_at.desc())
        .first()
    )
    heartbeat_at = None
    session_updated = getattr(session, "updated_at", None) if session is not None else None
    if session is not None:
        event = (
            db.query(ProjectExecutionEvent)
            .filter(ProjectExecutionEvent.session_id == session.id)
            .order_by(ProjectExecutionEvent.created_at.desc())
            .first()
        )
        if event is not None:
            heartbeat_at = event.created_at
    return {
        "label": f"CLI: {(workflow.name or 'unnamed')[:120]}",
        "status": "in_progress",
        "modified_date": workflow.modified_date,
        "created_date": workflow.created_date,
        "step_activity_at": getattr(latest_step, "modified_date", None),
        "started_at": getattr(latest_run, "started_at", None),
        "session_updated_at": session_updated,
        "heartbeat_at": heartbeat_at,
    }


def _run_progress_item(db, run) -> dict[str, Any]:
    from distr.core.db.kanban import ProjectExecutionEvent, ProjectExecutionSession
    from distr.core.db.workflow import AutoWorkflow, AutoWorkflowStep

    wf = db.query(AutoWorkflow).filter(AutoWorkflow.id == run.workflow_id).first()
    label = wf.name if wf and wf.name else f"Workflow {run.workflow_id}"
    latest_step = None
    if run.current_step_id:
        latest_step = db.query(AutoWorkflowStep).filter(AutoWorkflowStep.id == run.current_step_id).first()
    session = (
        db.query(ProjectExecutionSession)
        .filter(ProjectExecutionSession.run_id == run.id)
        .order_by(ProjectExecutionSession.updated_at.desc())
        .first()
    )
    heartbeat_at = None
    if session is not None:
        event = (
            db.query(ProjectExecutionEvent)
            .filter(ProjectExecutionEvent.session_id == session.id)
            .order_by(ProjectExecutionEvent.created_at.desc())
            .first()
        )
        if event is not None:
            heartbeat_at = event.created_at
    from distr.core.workflow.checkpoint_gate import parse_run_data, presented_checkpoint_status

    run_data = parse_run_data(getattr(run, "run_data", None))
    return {
        "label": f"{label} (run {run.id})",
        "status": presented_checkpoint_status(run.status, run_data) or (run.status or ""),
        "started_at": run.started_at,
        "completed_at": run.completed_at,
        "created_at": run.started_at,
        "step_activity_at": getattr(latest_step, "modified_date", None),
        "session_updated_at": getattr(session, "updated_at", None) if session is not None else None,
        "heartbeat_at": heartbeat_at,
    }


def _all_projects_in_progress_summary(
    text: str = "",
    *,
    include_older_failures: bool = False,
    include_stale: bool = False,
) -> str:
    """Concise live running/queued summary; stale and old failures stay out of the counts."""
    from distr.core.db import get_session
    from distr.core.db.projects import Project
    from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun
    from distr.core.work_status_reconcile import summarize_progress_items

    include_older_failures = include_older_failures or _wants_older_failures(text)
    include_stale = include_stale or _wants_stale_details(text)
    items: list[dict[str, Any]] = []
    project_names: list[str] = []

    with get_session() as db:
        projects = (
            db.query(Project)
            .filter(Project.deleted_at.is_(None))
            .order_by(Project.modified_date.desc())
            .all()
        )
        project_names = [p.name for p in projects if p.name]
        active_cli = (
            db.query(AutoWorkflow)
            .filter(
                AutoWorkflow.workflow_type.in_(["pi_agent", "project_cli"]),
                AutoWorkflow.status == "in_progress",
            )
            .order_by(AutoWorkflow.modified_date.desc())
            .all()
        )
        for workflow in active_cli:
            items.append(_cli_progress_item(db, workflow))
        runs = (
            db.query(AutoWorkflowRun)
            .filter(AutoWorkflowRun.status.in_(["running", "waiting", "failed", "queued"]))
            .order_by(AutoWorkflowRun.started_at.desc())
            .all()
        )
        for run in runs:
            items.append(_run_progress_item(db, run))

    try:
        from distr.core.agent.job_queue import get_agent_job_queue

        for job in get_agent_job_queue().snapshot(limit=40):
            status = str(job.get("status") or "").lower()
            title = str(job.get("title") or job.get("job_id") or "job")[:120]
            items.append({
                "label": f"Job: {title}",
                "status": status,
                "created_at": job.get("created_at"),
                "started_at": job.get("started_at") or job.get("created_at"),
                "completed_at": job.get("finished_at") or job.get("stopped_at"),
                "last_activity_at": job.get("started_at") or job.get("created_at"),
                "job_queue_live": status == "running",
            })
    except Exception:
        logger.debug("get_project_status: job queue snapshot unavailable", exc_info=True)

    summary = summarize_progress_items(
        items,
        include_older_failures=include_older_failures,
        include_stale=include_stale,
    )
    counts = summary["counts"]
    sections = ["All projects — in-progress summary"]
    if project_names:
        sections.append("Projects: " + ", ".join(project_names[:12]))

    def _emit(title: str, rows: list[dict[str, Any]], limit: int) -> None:
        sections.append(f"{title}:" if rows else f"{title}: none")
        for row in rows[:limit]:
            sections.append(f"  • {row['line']}")

    _emit("RUNNING", summary["running"], 12)
    _emit("WAITING", summary["waiting"], 8)
    _emit("QUEUED", summary["queued"], 8)
    _emit("FAILED", summary["failed"], 8)
    if summary["visible_stale"]:
        _emit("STALE", summary["visible_stale"], 8)
    elif counts["stale"]:
        sections.append(
            f"STALE: {counts['stale']} item(s) marked in progress or waiting have no recent activity. "
            "Ask to include stale work for the list."
        )
    if counts["older_failed"]:
        sections.append(
            f"OLDER FAILURES: {counts['older_failed']} outside the recent window. "
            "Ask to include older failures for the list."
        )

    spoken = (
        "Here is what is in progress across projects. "
        f"{counts['running']} running, {counts['queued']} queued, {counts['failed']} failed"
        + (f", {counts['waiting']} waiting" if counts["waiting"] else "")
        + "."
    )
    if counts["stale"]:
        spoken += f" {counts['stale']} stale (no recent activity)."
    if counts["older_failed"]:
        spoken += f" {counts['older_failed']} older failures are hidden unless you ask for them."
    if not any(counts[key] for key in ("running", "queued", "failed", "waiting", "stale")):
        spoken = "Nothing is running, queued, or recently failed."
    return voice_then_reference(spoken, "\n".join(sections))


class GetProjectStatusInput(BaseModel):
    project_name: str = Field(
        default="",
        description=(
            "Optional project name. Omit or leave empty to get an all-projects "
            "summary of running, failed, and queued work."
        ),
    )
    text: str = Field(
        default="",
        description="Optional free-text status question, used when project_name is omitted.",
    )
    include_older_failures: bool = Field(
        default=False,
        description="When true, include failures older than the default recent window.",
    )
    include_stale: bool = Field(
        default=False,
        description="When true, list stale in-progress items instead of only a short count.",
    )


class GetProjectStatusTool(BaseTool):
    name: str = "get_project_status"
    description: str = (
        "Get a comprehensive status update on a project by pulling together: "
        "actively running tasks, latest workflow run results, recent pi agent output, "
        "and ticket board status. Shows what is IN PROGRESS right now first. "
        "project_name is optional: omit it, or pass the user's free-text question as text, "
        "to get a concise all-projects summary of running, failed, and queued work. "
        "Use when user asks 'what's the status on X', 'update me on the project', "
        "'what's happening with Tensology', 'how's the project going', "
        "'what's the latest on X', 'is anything running on X', "
        "'what's in flight', 'what's running', 'what's in progress', 'what's on the go'."
    )
    args_schema: Type[BaseModel] = GetProjectStatusInput

    def get_triggers(self) -> list[str]:
        return [
            "what's in flight",
            "whats in flight",
            "what's running",
            "what's in progress",
            "what's on the go",
            "project status",
            "what is running",
        ]

    def _run(
        self,
        project_name: str = "",
        text: str = "",
        include_older_failures: bool = False,
        include_stale: bool = False,
        **kwargs,
    ) -> str:
        try:
            from distr.core.db import get_session
            from distr.core.db.projects import Project
            from distr.core.db.kanban import KanbanBoard
            from distr.core.db.workflow import (
                AutoWorkflow, AutoWorkflowRun, AutoWorkflowStep,
                AutoWorkflowStepResult,
            )

            sections = []
            requested_project = (project_name or "").strip()
            free_text = (text or str(kwargs.get("text") or "")).strip()
            if not requested_project and free_text:
                requested_project = _extract_project_name_from_status_text(free_text)
            if not requested_project:
                return _all_projects_in_progress_summary(
                    free_text,
                    include_older_failures=include_older_failures,
                    include_stale=include_stale,
                )

            with get_session() as db:
                # 1. Find the project
                project = db.query(Project).filter(
                    Project.deleted_at.is_(None),
                    Project.name.ilike(f"%{requested_project}%"),
                ).first()
                if not project:
                    return voice_then_reference(
                        "I could not find a project with that name.",
                        f"Project '{requested_project}' not found. Retry with a known project name, or omit project_name for an all-projects summary.",
                    )

                project_display_name = project.name or "the active project"
                sections.append(f"Project: {project_display_name}")
                if project.description:
                    sections.append(f"Description: {project.description}")

                # ── ACTIVE RIGHT NOW ──────────────────────────────

                # 2a. CLI tasks currently in progress for this project
                active_cli = (
                    db.query(AutoWorkflow)
                    .filter(
                        AutoWorkflow.workflow_type.in_(["pi_agent", "project_cli"]),
                        AutoWorkflow.status == "in_progress",
                        AutoWorkflow.name.ilike(f"%{project_display_name}%"),
                    )
                    .order_by(AutoWorkflow.modified_date.desc())
                    .all()
                )

                # 2b. Workflow runs currently running for workflows linked to this project
                active_workflow_runs = []
                # Check ticket boards linked to this project for their default workflow
                boards = (
                    db.query(KanbanBoard)
                    .filter(KanbanBoard.default_project_id == project.id)
                    .all()
                )
                board_wf_ids = set()
                for board in boards:
                    if board.default_workflow_id:
                        board_wf_ids.add(board.default_workflow_id)
                # Also check workflow steps linked to this project
                linked_steps = (
                    db.query(AutoWorkflowStep)
                    .filter(AutoWorkflowStep.linked_project_id == project.id)
                    .all()
                )
                for s in linked_steps:
                    board_wf_ids.add(s.workflow_id)
                # Query running/waiting runs for those workflows
                if board_wf_ids:
                    active_workflow_runs = (
                        db.query(AutoWorkflowRun)
                        .filter(
                            AutoWorkflowRun.workflow_id.in_(board_wf_ids),
                            AutoWorkflowRun.status.in_(["running", "waiting"]),
                        )
                        .order_by(AutoWorkflowRun.started_at.desc())
                        .all()
                    )

                if active_cli or active_workflow_runs:
                    sections.append("\nCURRENTLY RUNNING:")
                    for cs in active_cli:
                        instr = (cs.name or "")[:120]
                        sections.append(f"  • CLI: {instr}")
                        for step in sorted(cs.steps, key=lambda s: s.position):
                            if step.status == "running":
                                sections.append(f"    Step '{step.name}' is executing now")
                    for run in active_workflow_runs:
                        wf = db.query(AutoWorkflow).filter(AutoWorkflow.id == run.workflow_id).first()
                        wf_name = wf.name if wf else f"Workflow {run.workflow_id}"
                        current_step = None
                        if run.current_step_id:
                            current_step = db.query(AutoWorkflowStep).filter(
                                AutoWorkflowStep.id == run.current_step_id
                            ).first()
                        step_info = f" → currently on '{current_step.name}'" if current_step else ""
                        status_label = "WAITING for input" if run.status == "waiting" else "RUNNING"
                        sections.append(f"  • Workflow '{wf_name}': {status_label}{step_info} (run {run.id})")
                else:
                    sections.append("\nNothing actively running right now.")

                # ── LATEST CLI RESULTS ────────────────────────────

                cli_sessions = (
                    db.query(AutoWorkflow)
                    .filter(
                        AutoWorkflow.workflow_type == "pi_agent",
                        AutoWorkflow.name.ilike(f"%{project_display_name}%"),
                        AutoWorkflow.status != "in_progress",
                    )
                    .order_by(AutoWorkflow.modified_date.desc())
                    .limit(3)
                    .all()
                )
                if cli_sessions:
                    sections.append("\n--- Recent CLI Activity ---")
                    for cs in cli_sessions:
                        instr = (cs.name or "")[:120]
                        ts = cs.modified_date.strftime("%Y-%m-%d %H:%M") if cs.modified_date else "?"
                        sections.append(f"  • {instr} [{cs.status}, {ts}]")
                        for step in sorted(cs.steps, key=lambda s: s.position):
                            if step.result:
                                sections.append(f"    Output: {step.result[:300]}")

                # ── LATEST WORKFLOW RUNS ──────────────────────────

                if board_wf_ids:
                    for wf_id in board_wf_ids:
                        wf = db.query(AutoWorkflow).filter(AutoWorkflow.id == wf_id).first()
                        if not wf:
                            continue
                        latest_run = (
                            db.query(AutoWorkflowRun)
                            .filter(
                                AutoWorkflowRun.workflow_id == wf.id,
                                AutoWorkflowRun.status.notin_(["running", "waiting"]),
                            )
                            .order_by(AutoWorkflowRun.started_at.desc())
                            .first()
                        )
                        if latest_run:
                            ts = latest_run.started_at.strftime("%Y-%m-%d %H:%M") if latest_run.started_at else "?"
                            sections.append(f"\n--- Workflow: {wf.name} (last run: {latest_run.status}, {ts}) ---")
                            step_results = (
                                db.query(AutoWorkflowStepResult)
                                .filter(AutoWorkflowStepResult.run_id == latest_run.id)
                                .order_by(AutoWorkflowStepResult.created_at)
                                .all()
                            )
                            if step_results:
                                for sr in step_results:
                                    step_name = sr.step.name if sr.step else f"Step {sr.step_id}"
                                    response_preview = (sr.agent_response or "")[:200]
                                    sections.append(f"  {step_name}: {sr.status}")
                                    if response_preview:
                                        sections.append(f"    Result: {response_preview}")
                            else:
                                for step in sorted(wf.steps, key=lambda s: s.position):
                                    result_preview = (step.result or "")[:200]
                                    sections.append(f"  {step.name}: {step.status}")
                                    if result_preview:
                                        sections.append(f"    Result: {result_preview}")

                # ── KANBAN TICKETS ────────────────────────────────

                has_boards = bool(boards)
                if boards:
                    for board in boards:
                        sections.append(f"\n--- Ticket Board: {board.name} ---")
                        for lane in sorted(board.lanes, key=lambda l: l.position):
                            tickets = sorted(lane.tickets, key=lambda t: t.position)
                            if tickets:
                                sections.append(f"  Lane '{lane.name}': {len(tickets)} ticket(s)")
                                for t in tickets[:5]:
                                    sections.append(f"    - #{t.id} {t.title} [{t.priority}]")
                                if len(tickets) > 5:
                                    sections.append(f"    ... (+{len(tickets) - 5} more)")

            if len(sections) <= 2:
                sections.append("\nNo recent workflow runs, CLI activity, or ticket board entries found for this project.")

            body = "\n".join(sections)
            running_now = bool(active_cli or active_workflow_runs)
            spoken = (
                f"I pulled status for {project_display_name}. "
                + (
                    "Something is running right now, either on the project terminal or in a workflow."
                    if running_now
                    else "Nothing is actively running at the moment."
                )
            )
            if has_boards:
                spoken += " Ticket boards linked to this project are summarized below."
            return voice_then_reference(spoken.strip(), body)
        except Exception as e:
            logger.error("get_project_status failed: %s", e, exc_info=True)
            return f"Error: {str(e)}"

    async def _arun(self, **kwargs) -> str:
        return self._run(**kwargs)



# --- Add step to a workflow ---
def _merge_step_execution_config(base: Optional[dict] = None, **values: Any) -> dict:
    """Merge the full per-step execution contract used by the workflow UI/runtime."""
    config = dict(base or {})
    for key in (
        "backend_id", "model", "model_provider", "complexity", "skills", "tools",
        "guardrail", "failure_checklist", "context", "required_context",
        "expected_outputs", "other_tool", "model_policy", "execution_route",
    ):
        value = values.get(key)
        if value is not None:
            config[key] = value
    return config


def _read_step_execution_config(step_id: int) -> dict:
    from distr.core.db import get_session
    from distr.core.db.workflow import AutoWorkflowStep

    with get_session() as db:
        step = db.query(AutoWorkflowStep).filter(AutoWorkflowStep.id == int(step_id)).first()
        if not step or not step.config:
            return {}
        try:
            parsed = json.loads(step.config)
        except Exception:
            return {}
        return parsed if isinstance(parsed, dict) else {}


class AddWorkflowStepInput(BaseModel):
    workflow_id: int = Field(description="Workflow ID to add the step to")
    name: str = Field(description="Step name")
    action_type: str = Field(
        default="agent_instruction",
        description=(
            "Step type. Valid values: "
            "agent_instruction (LLM agent executes an instruction), "
            "computer_use (local vision-action loop for mechanical GUI tasks), "
            "execute_code (run Python code), "
            "playwright (browser automation script — takes screenshots and returns results), "
            "play_recording (replay a recorded mouse/keyboard action), "
            "set_variable (set a workflow variable)"
        ),
    )
    instruction: Optional[str] = Field(default=None, description="Instruction text for agent_instruction steps")
    code: Optional[str] = Field(default=None, description="Python/Playwright code for execute_code or playwright steps")
    validation_type: Optional[str] = Field(
        default=None,
        description="Validation after step runs: none, text_match, rule_based, llm_judgment, screenshot_compare, playwright",
    )
    validation_prompt: Optional[str] = Field(default=None, description="What passes validation (prompt for the validator)")
    on_pass_goto_position: Optional[int] = Field(default=None, description="Position of next step on pass (null = end workflow)")
    on_fail_goto_position: Optional[int] = Field(default=None, description="Position of next step on fail (null = end workflow)")
    wait_for_continue: bool = Field(default=False, description="If true, step pauses after execution and waits for user input")
    config: Optional[dict] = Field(default=None, description="Complete advanced step config; merged with the explicit execution fields below")
    backend_id: Optional[str] = Field(default=None, description="Executor backend/vendor adapter for this step, such as codex, claude_code, cursor, or pi")
    model: Optional[str] = Field(default=None, description="Concrete model ID for this step, or auto")
    model_provider: Optional[str] = Field(default=None, description="Provider/vendor identity for the selected model")
    complexity: Optional[str] = Field(default=None, description="Step routing complexity: low, medium, or high")
    skills: Optional[List[str]] = Field(default=None, description="Skill IDs provisioned and required for this step")
    tools: Optional[List[str]] = Field(default=None, description="Required workflow tool capability IDs")
    guardrail: Optional[str] = Field(default=None, description="Step-specific scope and safety guardrails")
    failure_checklist: Optional[List[str]] = Field(default=None, description="Conditions that must prevent the step from passing")
    context: Optional[List[str]] = Field(default=None, description="Context sources visible to this step")
    required_context: Optional[List[str]] = Field(default=None, description="Context artifacts that must be loaded before execution")
    expected_outputs: Optional[List[str]] = Field(default=None, description="Named artifacts/results the step must return")
    other_tool: Optional[str] = Field(default=None, description="Human-readable additional tool requirement")
    model_policy: Optional[dict] = Field(default=None, description="Auto-routing policy such as free_only, prefer_local, and auto_route_models")
    execution_route: Optional[dict] = Field(default=None, description="Scoped route snapshot used to switch backend/provider/model at this step")
    max_retries: Optional[int] = Field(default=None, ge=0, le=20)
    timeout_seconds: Optional[int] = Field(default=None, ge=1, le=86400)
    require_approval: Optional[bool] = Field(default=None)


class AddWorkflowStepTool(BaseTool):
    name: str = "add_workflow_step"
    description: str = (
        "Add a step to a workflow. Supports all step types: "
        "agent_instruction (LLM does a task), computer_use (local vision-action GUI loop), execute_code (run Python), "
        "playwright (browser automation with screenshots), play_recording (replay recorded actions), "
        "set_variable. For playwright steps, write the code with screenshots baked in — "
        "use page.screenshot() to capture results for the workflow agent to review. "
        "Use when user says 'add a step to the Development workflow', "
        "'I want a playwright step that checks the homepage', "
        "'add a validation step'."
    )
    args_schema: Type[BaseModel] = AddWorkflowStepInput

    def _run(self, workflow_id: int, name: str, action_type: str = "agent_instruction",
             instruction: Optional[str] = None, code: Optional[str] = None,
             validation_type: Optional[str] = None, validation_prompt: Optional[str] = None,
             on_pass_goto_position: Optional[int] = None, on_fail_goto_position: Optional[int] = None,
             wait_for_continue: bool = False, config: Optional[dict] = None, **kwargs) -> str:
        try:
            from distr.core.workflow.service import add_step, update_step, get_workflow

            step_config = _merge_step_execution_config(config, **kwargs)
            step_id = add_step(
                workflow_id,
                name=name,
                action_type=action_type,
                instruction=instruction or "",
                config=step_config,
                validation_type=validation_type or "none",
                validation_prompt=validation_prompt or "",
                wait_for_continue=wait_for_continue,
            )
            if not step_id:
                return f"Workflow {workflow_id} not found."

            # Configure the step with additional fields
            updates = {}
            if code:
                updates["code"] = code
            for field in ("max_retries", "timeout_seconds", "require_approval"):
                if kwargs.get(field) is not None:
                    updates[field] = kwargs[field]

            # Resolve position-based goto to step IDs
            if on_pass_goto_position is not None or on_fail_goto_position is not None:
                wf = get_workflow(workflow_id)
                if wf:
                    steps = sorted(wf.get("steps", []), key=lambda s: s["position"])
                    pos_to_id = {s["position"]: s["id"] for s in steps}
                    if on_pass_goto_position is not None:
                        updates["on_pass_goto"] = pos_to_id.get(on_pass_goto_position)
                    if on_fail_goto_position is not None:
                        updates["on_fail_goto"] = pos_to_id.get(on_fail_goto_position)

            if updates:
                update_step(step_id, **updates)

            return f"Added step '{name}' (ID {step_id}, type: {action_type}) to workflow {workflow_id}."
        except Exception as e:
            logger.error("add_workflow_step failed: %s", e, exc_info=True)
            return f"Error: {str(e)}"

    async def _arun(self, **kwargs) -> str:
        return self._run(**kwargs)


# --- Update a workflow step ---
class UpdateWorkflowStepInput(BaseModel):
    step_id: int = Field(description="Step ID to update")
    name: Optional[str] = Field(default=None, description="New step name")
    action_type: Optional[str] = Field(default=None, description="New action type")
    instruction: Optional[str] = Field(default=None, description="New instruction text")
    code: Optional[str] = Field(default=None, description="New code for execute_code/playwright steps")
    validation_type: Optional[str] = Field(default=None, description="New validation type")
    validation_prompt: Optional[str] = Field(default=None, description="New validation prompt")
    status: Optional[str] = Field(default=None, description="New status: pending, running, passed, failed, cancelled, waiting")
    wait_for_continue: Optional[bool] = Field(default=None, description="Whether to pause after execution")
    config: Optional[dict] = Field(default=None, description="Complete advanced step config merged into the existing config")
    backend_id: Optional[str] = None
    model: Optional[str] = None
    model_provider: Optional[str] = None
    complexity: Optional[str] = None
    skills: Optional[List[str]] = None
    tools: Optional[List[str]] = None
    guardrail: Optional[str] = None
    failure_checklist: Optional[List[str]] = None
    context: Optional[List[str]] = None
    required_context: Optional[List[str]] = None
    expected_outputs: Optional[List[str]] = None
    other_tool: Optional[str] = None
    model_policy: Optional[dict] = None
    execution_route: Optional[dict] = None
    max_retries: Optional[int] = Field(default=None, ge=0, le=20)
    timeout_seconds: Optional[int] = Field(default=None, ge=1, le=86400)
    require_approval: Optional[bool] = None


class UpdateWorkflowStepTool(BaseTool):
    name: str = "update_workflow_step"
    description: str = (
        "Update a step in a workflow. Can change the name, type, instruction, code, "
        "validation, or status. Use when user says 'change step 2 to playwright', "
        "'update the instruction on the Build step', 'mark the Validate step as passed'."
    )
    args_schema: Type[BaseModel] = UpdateWorkflowStepInput

    def _run(self, step_id: int, **kwargs) -> str:
        try:
            from distr.core.workflow.service import update_step
            config_keys = {
                "config", "backend_id", "model", "model_provider", "complexity", "skills", "tools",
                "guardrail", "failure_checklist", "context", "required_context", "expected_outputs",
                "other_tool", "model_policy", "execution_route",
            }
            config_values = {key: kwargs.pop(key, None) for key in config_keys}
            updates = {k: v for k, v in kwargs.items() if v is not None}
            if any(value is not None for value in config_values.values()):
                supplied_config = config_values.pop("config", None)
                merged = _read_step_execution_config(step_id)
                if supplied_config is not None:
                    merged.update(supplied_config)
                updates["config"] = _merge_step_execution_config(merged, **config_values)
            if not updates:
                return "No updates provided."
            if not update_step(step_id, **updates):
                return f"Step {step_id} not found."
            return f"Updated step {step_id}: {', '.join(f'{k}={v!r}' for k, v in updates.items())}"
        except Exception as e:
            logger.error("update_workflow_step failed: %s", e, exc_info=True)
            return f"Error: {str(e)}"

    async def _arun(self, **kwargs) -> str:
        return self._run(**kwargs)


# --- Generate a workflow from description ---
class GenerateWorkflowInput(BaseModel):
    description: str = Field(description="Natural language description of the workflow to generate")


class GenerateWorkflowTool(BaseTool):
    name: str = "generate_workflow"
    description: str = (
        "Select an existing complete workflow for a request, creating a new specialized workflow only when no "
        "existing workflow passes the scope and execution-contract audit. New workflow creation is the last resort, "
        "even when the user describes a large ticket group or product build. When creation is required, every step "
        "must include scoped instructions, context, skills, tools, model policy, validation, evidence outputs, "
        "failure routing, and memory. "
        "Valid step types: agent_instruction, computer_use, execute_code, playwright, "
        "play_recording, set_variable."
    )
    args_schema: Type[BaseModel] = GenerateWorkflowInput

    def _run(self, description: str, **kwargs) -> str:
        try:
            import json
            import re
            from distr.core.workflow_engine.code_generator import CodeGeneratorService
            from distr.core.workflow.service import import_workflow, get_workflow
            from distr.core.workflow.selection import (
                select_workflow_for_request,
                validate_generated_workflow_payload,
            )

            selection = select_workflow_for_request(description)
            selected = selection.get("selected") or {}
            if selected.get("workflow_id"):
                wf_id = int(selected["workflow_id"])
                wf = get_workflow(wf_id)
                if not wf:
                    return "The selected workflow could not be reloaded."
                _remember_workflow_context(workflow_id=wf_id)
                spoken = (
                    f"I found that {wf.get('name') or 'the existing workflow'} already covers this work, "
                    "so I selected it instead of creating another workflow."
                )
                return voice_then_reference(
                    spoken,
                    _reference_workflow_block(
                        wf,
                        header=f"Existing workflow selected after contract audit: {selection.get('reason')}",
                    ),
                )

            prompt = (
                "No existing DecisionsAI workflow safely covers this request. You are designing a durable, reusable "
                "workflow as the last resort. Produce a complete JSON object "
                "representing a workflow compatible with the following schema:\n"
                "{\n"
                '  "format_version": "2.0",\n'
                '  "name": "Workflow Name",\n'
                '  "description": "...",\n'
                '  "workflow_type": "manual",\n'
                '  "context_rules": "What every step must know, scope boundaries, memory sources, and evidence rules",\n'
                '  "run_settings": {"execution_mode":"sequential","auto_route_models":true,'
                '"memory_enabled":true,"load_project_memory":true,"load_workflow_memory":true,'
                '"capture_memory_deltas":true,"capture_failures_and_lessons":true},\n'
                '  "steps": [\n'
                "    {\n"
                '      "position": 0,\n'
                '      "name": "Step 1",\n'
                '      "action_type": "agent_instruction",\n'
                '      "instruction": "...",\n'
                '      "validation_type": "llm_judgment",\n'
                '      "validation_prompt": "Specific observable pass criteria and required evidence",\n'
                '      "config": {\n'
                '        "execution_scope": "ticket",\n'
                '        "step_role": "planning|implementation|review|reporting",\n'
                '        "backend_id": "auto",\n'
                '        "model": "auto",\n'
                '        "model_provider": "",\n'
                '        "skills": ["specific-skill-id"],\n'
                '        "tools": ["specific-tool-capability"],\n'
                '        "guardrail": "Concrete scope, safety, and non-goal rules",\n'
                '        "failure_checklist": ["Observable condition that prevents passage"],\n'
                '        "required_context": ["ticket", "board", "project", "project_memory", "workflow_memory"],\n'
                '        "expected_outputs": ["named_artifact", "validation_evidence", "memory_delta"],\n'
                '        "model_policy": {"mode":"auto","free_only":false,"prefer_local":true}\n'
                "      },\n"
                '      "max_retries": 1,\n'
                '      "timeout_seconds": 600,\n'
                '      "require_approval": false,\n'
                '      "routing_mode": "static",\n'
                '      "on_pass_goto_position": 1,\n'
                '      "on_fail_goto_position": null,\n'
                '      "wait_for_continue": false\n'
                "    }\n"
                "  ],\n"
                '  "context_rules": ""\n'
                "}\n\n"
                "Valid action_type values: agent_instruction, computer_use, execute_code, playwright, "
                "play_recording, set_variable.\n\n"
                "For playwright steps, include complete browser automation code in a 'code' field "
                "that uses page.screenshot() to capture visual results.\n\n"
                "Do not make a minimal or skeletal workflow. For software work use at least five purposeful steps covering "
                "context and acceptance criteria, planning, implementation, independent validation, correction/re-validation, "
                "and final reporting/memory. Give every executable step all specifically relevant skills, tools, context, "
                "guardrails, failure checks, named outputs, and an explicit model policy. The instruction must explain the "
                "work, non-goals, evidence, and stopping conditions well enough for a CLI/model with no chat history. "
                "Use different step backends/models when independence, capability, or validation quality benefits. "
                "Keep provider/model values in config so the runtime can swap routes at step boundaries.\n\n"
                "Use explicit pass and failure routing for every step. A review failure must route to correction; a successful "
                "correction must route back to independent review; successful review must route to reporting. All loops must "
                "be bounded by run_settings/loop context. The last step's on_pass_goto_position should be null.\n"
                "Return ONLY valid JSON, no markdown fences or explanations.\n\n"
                f"User description:\n{description}"
            )

            svc = CodeGeneratorService()
            raw = svc._call_coding_llm(prompt)

            cleaned = raw.strip()
            if cleaned.startswith("```"):
                cleaned = re.sub(r"^```[\w]*\s*\n?", "", cleaned)
                cleaned = re.sub(r"\n?```\s*$", "", cleaned)
                cleaned = cleaned.strip()

            workflow_data = json.loads(cleaned)
            audit = validate_generated_workflow_payload(workflow_data, request_text=description)
            if not audit.get("viable"):
                gaps = "; ".join((audit.get("missing") or [])[:12])
                return (
                    "I did not create that workflow because the generated definition was incomplete. "
                    f"It still needs: {gaps}."
                )
            wf_id = import_workflow(workflow_data)
            wf = get_workflow(wf_id)
            if not wf:
                return "The workflow was generated but could not be reloaded."
            _remember_workflow_context(workflow_id=wf_id)
            spoken = (
                _tts_workflow_summary(wf)
                + " This specialized workflow was created only because no existing workflow passed the contract audit."
            )
            ref = _reference_workflow_block(
                wf,
                header=f"New workflow ID {wf_id} (imported from generate_workflow).",
            )
            return voice_then_reference(spoken, ref)
        except json.JSONDecodeError as je:
            return f"Failed to parse generated workflow: {je}"
        except Exception as e:
            logger.error("generate_workflow failed: %s", e, exc_info=True)
            return f"Error: {str(e)}"

    async def _arun(self, **kwargs) -> str:
        return self._run(**kwargs)


class SpawnTicketWorkflowInput(BaseModel):
    ticket_id: int = Field(description="Kanban ticket ID to spawn a workflow for")
    preset_slug: Optional[str] = Field(
        default=None,
        description="Optional preferred preset. Existing viable workflows are still selected before creation.",
    )
    start_run: bool = Field(default=True, description="Start the workflow run immediately after spawning")
    force: bool = Field(
        default=False,
        description="Ignore an unsuitable existing ticket link and re-run workflow selection; does not force creation",
    )


class SpawnTicketWorkflowTool(BaseTool):
    name: str = "spawn_ticket_workflow"
    description: str = (
        "Select the strongest viable existing workflow for a ticket, link it, and start the run. "
        "A missing workflow link must not trigger ad-hoc creation. Development is the default for normal software work; "
        "a complete UI/backend-specialized workflow may outrank it when its scope genuinely matches. "
        "Workflow creation is a separately audited last resort. "
        "Use when a ticket needs execution but no workflow is linked; "
        "tell the user about progress on the feature, not about workflow IDs."
    )
    args_schema: Type[BaseModel] = SpawnTicketWorkflowInput

    def _run(
        self,
        ticket_id: int,
        preset_slug: Optional[str] = None,
        start_run: bool = True,
        force: bool = False,
        **kwargs,
    ) -> str:
        try:
            from distr.core.workflow.spawn_workflow import spawn_workflow_for_ticket
            from distr.core.db import get_session
            from distr.core.db.kanban import KanbanTicket

            title = ""
            with get_session() as db:
                ticket = db.query(KanbanTicket).filter(KanbanTicket.id == int(ticket_id)).first()
                if ticket:
                    title = (ticket.title or "").strip()

            result = spawn_workflow_for_ticket(
                int(ticket_id),
                preset_slug=preset_slug,
                start_run=bool(start_run),
                skip_human_checkpoints=False,
                force=bool(force),
                dispatch_async=True,
            )
            if not result.get("success"):
                return f"Could not start work on the ticket: {result.get('error') or 'unknown error'}"

            wf_id = int(result["workflow_id"])
            _remember_workflow_context(workflow_id=wf_id, run_id=result.get("run_id"))
            subject = title or f"ticket {ticket_id}"
            if result.get("reused"):
                spoken = f"I picked up {subject} on the existing workflow and started the run."
            else:
                spoken = f"I set up the work loop for {subject} and started on it."
            ref = (
                f"Spawned workflow #{wf_id} for ticket #{ticket_id} "
                f"(preset={result.get('preset_slug')}, steps={result.get('step_count')}, "
                f"run_id={result.get('run_id')}, reused={result.get('reused')})."
            )
            routing = result.get("project_routing") or {}
            if routing.get("flagged"):
                ref += "\n" + routing["warning"]
            return voice_then_reference(spoken, ref)
        except Exception as e:
            logger.error("spawn_ticket_workflow failed: %s", e, exc_info=True)
            return f"Error: {str(e)}"

    async def _arun(self, **kwargs) -> str:
        return self._run(**kwargs)


class CreateStepRunnerInput(BaseModel):
    instruction: str = Field(description="Natural language task or automation to turn into a workflow")


class CreateStepRunnerTool(BaseTool):
    name: str = "create_step_runner"
    description: str = (
        "Create a workflow/step runner automation from a natural language instruction. "
        "Use when the user says 'create a step runner', 'build a workflow', or asks to break a task into executable workflow steps. "
        "Do not use this for scheduled or recurring tasks; those belong to development_control. "
        "This is a compatibility alias for generate_workflow."
    )
    args_schema: Type[BaseModel] = CreateStepRunnerInput

    def _run(self, instruction: str = "", **kwargs) -> str:
        description = instruction or kwargs.get("description") or kwargs.get("text") or ""
        if not description:
            return "Error: No automation instruction provided."
        return GenerateWorkflowTool()._run(description=description)

    async def _arun(self, **kwargs) -> str:
        return self._run(**kwargs)


class ScheduledActionInput(BaseModel):
    action: str = Field(
        default="list",
        description="Operation: preview, create, list, cancel, disable, enable, or reschedule.",
    )
    workflow_id: Optional[int] = Field(
        default=None,
        description="Scheduled action workflow ID for cancel, disable, enable, or reschedule.",
    )
    title: Optional[str] = Field(default=None, description="Scheduled action title for create or rename.")
    schedule: Optional[dict[str, Any]] = Field(
        default=None,
        description=(
            "Schedule object. Examples: {'kind':'once','run_at':'2026-06-02T13:05:00+02:00'}, "
            "{'kind':'daily','time':'09:00'}, {'kind':'weekdays','time':'08:30'}, "
            "{'kind':'weekly','weekday':'monday','time':'10:15'}."
        ),
    )
    desktop_action: Optional[dict[str, Any]] = Field(
        default=None,
        description=(
            "Desktop action object. Examples: {'type':'keypress','key':'enter'}, "
            "{'type':'type_text','text':'hello','press_enter':true}, "
            "{'type':'open_app','app_name':'Chrome'}, {'type':'play_recording','recording_name':'login-flow'}."
        ),
    )
    target_context: Optional[dict[str, Any]] = Field(
        default=None,
        description="Optional target context: {'app_name':'Chrome','window_title_hint':'Inbox'}.",
    )
    safety: Optional[dict[str, Any]] = Field(
        default=None,
        description="Optional safety flags: {'require_app_in_foreground':true,'bring_app_to_front':true}.",
    )
    limit: int = Field(default=20, description="Maximum scheduled actions to list.")

    @field_validator("schedule", "desktop_action", "target_context", "safety", mode="before")
    @classmethod
    def _normalize_nested_json_objects(cls, value: Any, info):
        if value is None or isinstance(value, dict):
            return value
        field_name = str(info.field_name or "value")
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
            except (json.JSONDecodeError, ValueError) as exc:
                raise ValueError(
                    f"{field_name} must be a valid JSON object"
                ) from exc
            if not isinstance(parsed, dict):
                raise ValueError(f"{field_name} must be a JSON object")
            return parsed
        raise ValueError(
            f"{field_name} must be a dictionary or JSON object string"
        )


class ScheduledActionTool(BaseTool):
    name: str = "scheduled_action"
    description: str = (
        "Create, preview, list, cancel, disable, enable, and reschedule simple scheduled desktop actions. "
        "Use for voice commands like 'schedule Chrome to open every weekday at eight thirty', "
        "'list my scheduled actions', 'cancel scheduled action 12', 'disable action 12', "
        "or 'reschedule action 12 for weekdays at ten fifteen'. "
        "Supported desktop actions: keypress, type_text, open_app, and play_recording."
    )
    args_schema: Type[BaseModel] = ScheduledActionInput

    def _list_payload(self, limit: int = 20) -> list[dict[str, Any]]:
        from distr.core.db.workflow import AutoWorkflow
        from distr.core.workflow import service as workflow_service

        with workflow_service.get_session() as db:
            rows = (
                db.query(AutoWorkflow)
                .filter(AutoWorkflow.workflow_type == "scheduled")
                .order_by(AutoWorkflow.modified_date.desc())
                .limit(max(1, min(int(limit or 20), 100)))
                .all()
            )
            payload = []
            for wf in rows:
                step = sorted(list(wf.steps or []), key=lambda s: s.position or 0)[0] if wf.steps else None
                payload.append({
                    "workflow_id": wf.id,
                    "title": wf.name or "Scheduled action",
                    "description": wf.description or "",
                    "enabled": bool(wf.schedule_enabled),
                    "schedule": _scheduled_schedule_from_workflow(wf),
                    "action": _scheduled_action_from_step(step),
                    "next_run_at": wf.next_run_at.isoformat() if wf.next_run_at else None,
                    "last_run_at": wf.last_run_at.isoformat() if wf.last_run_at else None,
                    "kind": "desktop_action",
                })
        try:
            from distr.core.automation.store import list_automations

            seen_workflow_ids = {item.get("workflow_id") for item in payload if item.get("workflow_id")}
            for automation in list_automations():
                status = str(automation.get("status") or "active").strip().lower()
                if status in {"archived", "deleted", "cancelled", "canceled"}:
                    continue
                workflow_id = automation.get("workflow_id")
                if workflow_id and workflow_id in seen_workflow_ids:
                    continue
                schedule = automation.get("schedule") or {}
                payload.append({
                    "workflow_id": automation.get("id") or automation.get("record_id"),
                    "title": automation.get("name") or "Automation",
                    "description": automation.get("instruction") or "",
                    "enabled": status == "active",
                    "schedule": schedule,
                    "action": {"type": automation.get("automation_type") or "automation"},
                    "next_run_at": automation.get("next_run_at"),
                    "last_run_at": automation.get("last_run_at"),
                    "kind": "automation",
                    "status": status or "active",
                })
        except Exception:
            logger.debug("scheduled_action list could not load automations", exc_info=True)
        return payload[: max(1, min(int(limit or 20) + 40, 140))]

    def _create(self, spec: dict[str, Any]) -> tuple[int, str]:
        from distr.core.db.workflow import AutoWorkflow, AutoWorkflowStep
        from distr.core.harness.scheduled_actions import compile_scheduled_action_workflow
        from distr.core.workflow import service as workflow_service

        compiled = compile_scheduled_action_workflow(spec)
        workflow_data = compiled["workflow"]
        step_data = compiled["steps"][0]
        next_run_at = _next_run_for_scheduled_workflow(workflow_data)
        with workflow_service.get_session() as db:
            wf = AutoWorkflow(
                name=workflow_data["name"],
                description=workflow_data.get("description", ""),
                status=workflow_data.get("status", "active"),
                workflow_type=workflow_data.get("workflow_type", "scheduled"),
                schedule_enabled=bool(workflow_data.get("schedule_enabled", True)),
                schedule_preset=workflow_data.get("schedule_preset"),
                schedule_time=workflow_data.get("schedule_time"),
                schedule_days=workflow_data.get("schedule_days"),
                schedule_timezone=workflow_data.get("schedule_timezone"),
                next_run_at=next_run_at,
            )
            db.add(wf)
            db.flush()
            db.add(AutoWorkflowStep(
                workflow_id=wf.id,
                position=int(step_data.get("position") or 0),
                name=step_data.get("name") or workflow_data["name"],
                action_type=step_data.get("action_type") or "computer_use",
                step_type=step_data.get("step_type") or step_data.get("action_type") or "computer_use",
                instruction=step_data.get("instruction") or "",
                config=json.dumps(step_data.get("config") or {}),
                validation_type=step_data.get("validation_type") or "none",
                recording_filename=step_data.get("recording_filename"),
            ))
            db.commit()
            workflow_id = int(wf.id)
        return workflow_id, compiled["preview"]

    def _resolve_workflow_id(self, workflow_id: Optional[int] = None, title: Optional[str] = None) -> Optional[dict[str, Any]]:
        from distr.core.db.workflow import AutoWorkflow
        from distr.core.workflow import service as workflow_service

        title_query = (title or "").strip()
        remembered_id = _get_remembered_workflow_id()
        with workflow_service.get_session() as db:
            query = db.query(AutoWorkflow).filter(AutoWorkflow.workflow_type == "scheduled")
            wf = None
            if workflow_id is not None:
                wf = query.filter(AutoWorkflow.id == int(workflow_id)).first()
            elif title_query:
                wf = (
                    query.filter(AutoWorkflow.name.ilike(f"%{title_query}%"))
                    .order_by(AutoWorkflow.modified_date.desc(), AutoWorkflow.id.desc())
                    .first()
                )
            elif remembered_id is not None:
                wf = query.filter(AutoWorkflow.id == int(remembered_id)).first()
            if not wf:
                return None
            return {"workflow_id": int(wf.id), "title": wf.name or "Scheduled action"}

    def _update_existing(
        self,
        workflow_id: int,
        *,
        title: Optional[str] = None,
        schedule: Optional[dict[str, Any]] = None,
        desktop_action: Optional[dict[str, Any]] = None,
        target_context: Optional[dict[str, Any]] = None,
        safety: Optional[dict[str, Any]] = None,
        enabled: Optional[bool] = None,
    ) -> Optional[dict[str, Any]]:
        from distr.core.db.workflow import AutoWorkflow
        from distr.core.harness.scheduled_actions import compile_scheduled_action_workflow
        from distr.core.workflow import service as workflow_service

        with workflow_service.get_session() as db:
            wf = db.query(AutoWorkflow).filter(AutoWorkflow.id == workflow_id).first()
            if not wf or wf.workflow_type != "scheduled":
                return None
            step = sorted(list(wf.steps or []), key=lambda s: s.position or 0)[0] if wf.steps else None
            existing_cfg: dict[str, Any] = {}
            if step and getattr(step, "config", None):
                try:
                    parsed_cfg = json.loads(step.config) if isinstance(step.config, str) else step.config
                    if isinstance(parsed_cfg, dict):
                        existing_cfg = parsed_cfg
                except Exception:
                    existing_cfg = {}
            existing_target_ctx = existing_cfg.get("target_context") if isinstance(existing_cfg.get("target_context"), dict) else {}
            existing_safety = existing_cfg.get("safety") if isinstance(existing_cfg.get("safety"), dict) else {}
            spec = {
                "title": title if title is not None else (wf.name or "Scheduled action"),
                "schedule": schedule if schedule is not None else _scheduled_schedule_from_workflow(wf),
                "action": desktop_action if desktop_action is not None else _scheduled_action_from_step(step),
                "target_context": target_context if target_context is not None else existing_target_ctx,
                "safety": safety if safety is not None else existing_safety,
            }
            compiled = compile_scheduled_action_workflow(spec)
            workflow_data = compiled["workflow"]
            step_data = compiled["steps"][0]
            wf.name = workflow_data["name"]
            wf.description = workflow_data.get("description", "")
            wf.status = workflow_data.get("status", wf.status or "active")
            if enabled is not None:
                wf.schedule_enabled = bool(enabled)
            else:
                wf.schedule_enabled = bool(workflow_data.get("schedule_enabled", True))
            wf.schedule_preset = workflow_data.get("schedule_preset")
            wf.schedule_time = workflow_data.get("schedule_time")
            wf.schedule_days = workflow_data.get("schedule_days")
            wf.schedule_timezone = workflow_data.get("schedule_timezone")
            wf.next_run_at = _next_run_for_scheduled_workflow(workflow_data) if wf.schedule_enabled else None
            if step:
                step.name = step_data.get("name") or wf.name
                step.action_type = step_data.get("action_type") or "computer_use"
                step.step_type = step_data.get("step_type") or step.action_type
                step.instruction = step_data.get("instruction") or ""
                step.config = json.dumps(step_data.get("config") or {})
                step.validation_type = step_data.get("validation_type") or "none"
                step.recording_filename = step_data.get("recording_filename")
            db.commit()
            db.refresh(wf)
            return {
                "workflow_id": wf.id,
                "title": wf.name or "Scheduled action",
                "enabled": bool(wf.schedule_enabled),
                "schedule": _scheduled_schedule_from_workflow(wf),
                "next_run_at": wf.next_run_at.isoformat() if wf.next_run_at else None,
                "preview": compiled["preview"],
            }

    def _run(
        self,
        action: str = "list",
        workflow_id: Optional[int] = None,
        title: Optional[str] = None,
        schedule: Optional[dict[str, Any]] = None,
        desktop_action: Optional[dict[str, Any]] = None,
        target_context: Optional[dict[str, Any]] = None,
        safety: Optional[dict[str, Any]] = None,
        limit: int = 20,
        **kwargs,
    ) -> str:
        try:
            operation = (action or "list").strip().lower()
            if operation in {"preview", "create"}:
                spec = {
                    "title": title or "Scheduled action",
                    "schedule": schedule or {},
                    "action": desktop_action or kwargs.get("desktop_action") or kwargs.get("scheduled_action") or {},
                    "target_context": target_context or {},
                    "safety": safety or {},
                }
                if operation == "preview":
                    from distr.core.harness.scheduled_actions import preview_scheduled_action
                    preview = preview_scheduled_action(spec)
                    return voice_then_reference(
                        f"Preview: {preview}",
                        f"Scheduled action preview:\n{json.dumps(spec, indent=2, sort_keys=True)}",
                    )
                new_id, preview = self._create(spec)
                _remember_workflow_context(workflow_id=new_id)
                return voice_then_reference(
                    f"Scheduled action {title or 'Scheduled action'} is saved. {preview}",
                    f"Created scheduled action workflow ID {new_id}.\nPreview: {preview}",
                )

            if operation == "list":
                items = self._list_payload(limit=limit)
                if not items:
                    return voice_then_reference(
                        "You do not have any scheduled desktop actions or automations saved yet.",
                        "No scheduled actions found.",
                    )
                desktop = [item for item in items if item.get("kind") != "automation"]
                automations = [item for item in items if item.get("kind") == "automation"]
                names = [str(item.get("title") or "Scheduled action") for item in items[:5]]
                joined = ", ".join(names[:-1]) + f", and {names[-1]}" if len(names) > 1 else names[0]
                spoken = (
                    f"You have {_cardinal_word(len(desktop))} scheduled desktop action(s) "
                    f"and {_cardinal_word(len(automations))} automation(s): {joined}."
                )
                return voice_then_reference(spoken, _scheduled_action_reference(items))

            if operation == "cancel":
                if workflow_id is None and not (title or "").strip():
                    return "Error: workflow_id or title is required to cancel a scheduled action."
                resolved = self._resolve_workflow_id(workflow_id=workflow_id, title=title)
                if not resolved:
                    return "Error: I could not find that scheduled action to cancel."
                from distr.core.workflow import service as workflow_service
                resolved_id = int(resolved["workflow_id"])
                if workflow_service.delete_workflow(resolved_id):
                    return f"Scheduled action {resolved.get('title') or resolved_id} cancelled."
                return f"Scheduled action {resolved.get('title') or resolved_id} was not found."

            if operation in {"disable", "enable", "reschedule"}:
                resolved = self._resolve_workflow_id(workflow_id=workflow_id, title=title)
                if not resolved:
                    return f"Error: I could not find that scheduled action to {operation}."
                resolved_id = int(resolved["workflow_id"])
                enabled = False if operation == "disable" else True if operation == "enable" else None
                # Only rename if workflow_id was explicitly provided alongside a new title (or new_title in kwargs);
                # when title was used to look up the action, keep the existing workflow name.
                new_title = kwargs.get("new_title")
                if new_title is None and workflow_id is not None and title is not None:
                    new_title = title
                updated = self._update_existing(
                    resolved_id,
                    title=new_title,
                    schedule=schedule,
                    desktop_action=desktop_action,
                    target_context=target_context,
                    safety=safety,
                    enabled=enabled,
                )
                if not updated:
                    return f"Scheduled action {resolved.get('title') or resolved_id} was not found."
                verb = "rescheduled" if operation == "reschedule" else ("enabled" if updated["enabled"] else "disabled")
                return voice_then_reference(
                    f"Scheduled action {updated.get('title') or resolved.get('title') or resolved_id} {verb}.",
                    f"Scheduled action {resolved_id} {verb}.\n{json.dumps(updated, indent=2, sort_keys=True)}",
                )

            return "Error: action must be preview, create, list, cancel, disable, enable, or reschedule."
        except Exception as e:
            logger.error("scheduled_action failed: %s", e, exc_info=True)
            return f"Error: {str(e)}"

    async def _arun(self, **kwargs) -> str:
        return self._run(**kwargs)


class VisualBaselineInput(BaseModel):
    action: str = Field(default="list", description="Operation: create, list, get, or readiness.")
    name: Optional[str] = Field(default=None, description="Baseline set name for create or get.")
    baseline_id: Optional[int] = Field(default=None, description="Baseline set ID for get.")
    board_id: Optional[int] = Field(default=None, description="Optional board scope.")
    project_id: Optional[int] = Field(default=None, description="Optional project scope.")
    description: str = Field(default="", description="Optional baseline description.")
    version: str = Field(default="v1", description="Baseline version label.")
    screens: Optional[list[dict[str, Any]]] = Field(
        default=None,
        description=(
            "Reference screens for create. Each requires screen_name and screenshot_path; "
            "optional flow_name, notes, and metadata are preserved."
        ),
    )
    copy_screenshots: bool = Field(
        default=False,
        description="When true, copy existing screenshot files into Hermes-owned visual baseline storage.",
    )
    storage_dir: Optional[str] = Field(
        default=None,
        description="Optional storage directory for copied baseline screenshot files.",
    )
    limit: int = Field(default=20, description="Maximum baselines to list.")


def _reference_visual_baseline_block(baselines: list[dict[str, Any]]) -> str:
    lines = ["Visual baselines:"]
    for baseline in baselines:
        screens = baseline.get("screens") or []
        lines.append(
            f"- ID {baseline.get('id')}: {baseline.get('name')} "
            f"({baseline.get('scope') or 'global'}:{baseline.get('scope_id') or 'all'}, "
            f"{len(screens)} screen(s), {baseline.get('version') or 'v1'})"
        )
        for screen in screens:
            detail = f"  - {screen.get('screen_name')}: {screen.get('screenshot_path')}"
            if screen.get("flow_name"):
                detail += f" [{screen.get('flow_name')}]"
            if screen.get("notes"):
                detail += f" — {screen.get('notes')}"
            lines.append(detail)
    return "\n".join(lines)


def _reference_visual_baseline_readiness_block(readiness: dict[str, Any]) -> str:
    lines = [
        "Visual baseline readiness:",
        f"- Verdict: {readiness.get('verdict')}",
        f"- Baselines checked: {readiness.get('baseline_count', 0)}",
        f"- Screens checked: {readiness.get('screen_count', 0)}",
        f"- Existing screenshot files: {readiness.get('existing_screen_count', 0)}",
        f"- Missing screenshot files: {readiness.get('missing_screen_count', 0)}",
    ]
    missing = readiness.get("missing") or []
    if missing:
        lines.append("Missing screens:")
        for item in missing:
            lines.append(
                f"- {item.get('baseline_name') or 'Visual baseline'} / "
                f"{item.get('screen_name') or 'screen'}: {item.get('screenshot_path') or '(blank path)'}"
            )
    return "\n".join(lines)


class VisualBaselineTool(BaseTool):
    name: str = "visual_baseline"
    description: str = (
        "Create, list, retrieve, or readiness-check Orchestrator visual baseline sets used by UI quality validation. "
        "Use when the user says to save a screenshot as a gold standard, create a visual baseline, "
        "list visual baselines, inspect a baseline's reference screens, or check whether baselines are usable."
    )
    args_schema: Type[BaseModel] = VisualBaselineInput

    def _run(
        self,
        action: str = "list",
        name: Optional[str] = None,
        baseline_id: Optional[int] = None,
        board_id: Optional[int] = None,
        project_id: Optional[int] = None,
        description: str = "",
        version: str = "v1",
        screens: Optional[list[dict[str, Any]]] = None,
        copy_screenshots: bool = False,
        storage_dir: Optional[str] = None,
        limit: int = 20,
        **kwargs,
    ) -> str:
        try:
            operation = (action or "list").strip().lower()
            if operation == "create":
                if not name:
                    return "Error: name is required to create a visual baseline."
                if not screens:
                    return "Error: at least one reference screen is required."
                from distr.core.orchestrator import create_visual_baseline_set, get_visual_baseline_set

                baseline_id = create_visual_baseline_set(
                    name=name,
                    screens=screens,
                    board_id=board_id,
                    project_id=project_id,
                    description=description,
                    version=version,
                    copy_screenshots=copy_screenshots,
                    storage_dir=storage_dir,
                )
                baseline = get_visual_baseline_set(baseline_set_id=baseline_id)
                count = len((baseline or {}).get("screens") or [])
                return voice_then_reference(
                    f"Visual baseline {name} saved with {_cardinal_word(count)} reference screen{'s' if count != 1 else ''}.",
                    _reference_visual_baseline_block([baseline or {"id": baseline_id, "name": name, "screens": screens or []}]),
                )

            if operation == "get":
                from distr.core.orchestrator import get_visual_baseline_set

                baseline = get_visual_baseline_set(
                    baseline_set_id=baseline_id,
                    name=name,
                    board_id=board_id,
                    project_id=project_id,
                )
                if not baseline:
                    return "I could not find that visual baseline."
                screens_count = len(baseline.get("screens") or [])
                return voice_then_reference(
                    f"Visual baseline {baseline.get('name')} has {_cardinal_word(screens_count)} reference screen{'s' if screens_count != 1 else ''}.",
                    _reference_visual_baseline_block([baseline]),
                )

            if operation == "list":
                from distr.core.orchestrator import list_visual_baseline_sets

                baselines = list_visual_baseline_sets(
                    board_id=board_id,
                    project_id=project_id,
                    include_global=True,
                    limit=limit,
                )
                if not baselines:
                    return voice_then_reference(
                        "There are no visual baselines saved yet.",
                        "No visual baselines found.",
                    )
                names = [str(item.get("name") or "Visual baseline") for item in baselines[:5]]
                joined = ", ".join(names[:-1]) + f", and {names[-1]}" if len(names) > 1 else names[0]
                return voice_then_reference(
                    f"You have {_cardinal_word(len(baselines))} visual baseline sets: {joined}.",
                    _reference_visual_baseline_block(baselines),
                )

            if operation in {"readiness", "ready", "audit", "check"}:
                from distr.core.orchestrator import inspect_visual_baseline_readiness

                readiness = inspect_visual_baseline_readiness(
                    baseline_set_id=baseline_id,
                    name=name,
                    board_id=board_id,
                    project_id=project_id,
                    include_global=True,
                    limit=limit,
                )
                if readiness.get("ready"):
                    return voice_then_reference(
                        "Your visual baselines are ready. Every referenced screenshot file exists.",
                        _reference_visual_baseline_readiness_block(readiness),
                    )
                missing_count = int(readiness.get("missing_screen_count") or 0)
                if int(readiness.get("baseline_count") or 0) == 0:
                    voice = "No visual baselines are saved yet, so the UI quality harness is not ready for baseline comparison."
                else:
                    voice = (
                        "Your visual baselines are not ready. "
                        f"{_cardinal_word(missing_count)} referenced screenshot file"
                        f"{' is' if missing_count == 1 else 's are'} missing."
                    )
                return voice_then_reference(voice, _reference_visual_baseline_readiness_block(readiness))

            return "Error: action must be create, list, get, or readiness."
        except Exception as e:
            logger.error("visual_baseline failed: %s", e, exc_info=True)
            return f"Error: {str(e)}"

    async def _arun(self, **kwargs) -> str:
        return self._run(**kwargs)



# --- Reset / stop a workflow ---
class ResetWorkflowInput(BaseModel):
    workflow_id: int = Field(description="Workflow ID to reset")


class ResetWorkflowTool(BaseTool):
    name: str = "reset_workflow"
    description: str = (
        "Stop and reset a workflow. Cancels any active runs, shuts down agents, "
        "and resets ALL step statuses back to pending. "
        "ONLY use when user explicitly refers to a workflow by name or context. "
        "Use when user says 'stop the Development workflow', 'reset that workflow', "
        "'stop all tasks in workflow X', 'cancel everything on that workflow', "
        "'reset the workflow'. Do NOT use for 'stop' without workflow context "
        "(that's media control)."
    )
    args_schema: Type[BaseModel] = ResetWorkflowInput

    def _run(self, workflow_id: int, **kwargs) -> str:
        try:
            from distr.core.workflow.service import reset_workflow_steps
            result = reset_workflow_steps(workflow_id)
            if "error" in result:
                return f"Failed: {result['error']}"
            cancelled = result.get("cancelled_runs", 0)
            reset = result.get("steps_reset", 0)
            parts = [f"Workflow reset. {reset} step(s) set back to pending."]
            if cancelled:
                parts.append(f"{cancelled} active run(s) cancelled.")
            return " ".join(parts)
        except Exception as e:
            logger.error("reset_workflow failed: %s", e, exc_info=True)
            return f"Error: {str(e)}"

    async def _arun(self, **kwargs) -> str:
        return self._run(**kwargs)



# --- Clear workflow history ---
class ClearWorkflowHistoryInput(BaseModel):
    workflow_id: int = Field(description="Workflow ID to clear history for")


class ClearWorkflowHistoryTool(BaseTool):
    name: str = "clear_workflow_history"
    description: str = (
        "Clear all run history and step results for a workflow. "
        "Deletes all past runs, step results, and resets steps to pending. "
        "Use when user says 'clear the history on that workflow', "
        "'clear workflow history', 'wipe the run history', "
        "'delete all runs for the Development workflow'."
    )
    args_schema: Type[BaseModel] = ClearWorkflowHistoryInput

    def _run(self, workflow_id: int, **kwargs) -> str:
        try:
            from distr.core.workflow.service import clear_workflow_history
            result = clear_workflow_history(workflow_id)
            if "error" in result:
                return f"Failed: {result['error']}"
            runs = result.get("deleted_runs", 0)
            results = result.get("deleted_results", 0)
            return f"Cleared workflow history. Deleted {runs} run(s) and {results} step result(s). All steps reset to pending."
        except Exception as e:
            logger.error("clear_workflow_history failed: %s", e, exc_info=True)
            return f"Error: {str(e)}"

    async def _arun(self, **kwargs) -> str:
        return self._run(**kwargs)



# --- Continue a waiting workflow ---
class ContinueWorkflowInput(BaseModel):
    run_id: Optional[int] = Field(default=None, description="Workflow run ID to continue or steer. If omitted, auto-resolve the latest waiting or steerable run.")
    workflow_id: Optional[int] = Field(default=None, description="Optional workflow ID to narrow auto-resolution when run_id is omitted.")
    workflow_name: Optional[str] = Field(default=None, description="Workflow name if workflow_id omitted")
    user_input: str = Field(default="", description="Optional user input/feedback to pass to the next step or steer the active backend run")


class ContinueWorkflowTool(BaseTool):
    name: str = "continue_workflow"
    description: str = (
        "Resume a workflow that is waiting for you. "
        "Use when the user confirms starting a run, wants to continue after a step, "
        "steers running Codex, Hermes, Cursor, or Pi work with new direction, or says to stop. "
        "Pass their exact words as user_input when they steer or refine the plan."
    )
    args_schema: Type[BaseModel] = ContinueWorkflowInput

    def _resolve_run_target(
        self,
        run_id: Optional[int],
        workflow_id: Optional[int],
        workflow_name: Optional[str] = None,
        *,
        allow_steer: bool = False,
    ) -> tuple[Optional[int], Optional[str], str]:
        """Resolve a run target and whether it should be continued or steered."""
        if run_id is not None:
            if not allow_steer:
                return int(run_id), None, "continue"
            try:
                from distr.core.workflow.service import get_active_runs

                candidates = get_active_runs(limit=50, workflow_id=workflow_id)
                match = next((r for r in candidates if int(r.get("id") or 0) == int(run_id)), None)
                if match and str(match.get("status", "")).lower() == "running" and bool(match.get("steerable")):
                    return int(run_id), None, "steer"
            except Exception:
                logger.debug("continue_workflow explicit run steer probe failed", exc_info=True)
            return int(run_id), None, "continue"
        try:
            from distr.core.workflow.workflow_resolve import resolve_workflow_id
            from distr.core.workflow.service import get_active_runs

            effective_workflow_id = workflow_id
            if effective_workflow_id is None and workflow_name:
                resolved, err = resolve_workflow_id(workflow_name=workflow_name)
                if err:
                    return None, err, "continue"
                effective_workflow_id = resolved
            if effective_workflow_id is None:
                effective_workflow_id = _get_remembered_workflow_id()
            candidates = get_active_runs(limit=50, workflow_id=effective_workflow_id)
            waiting_runs = [r for r in candidates if str(r.get("status")) == "waiting"]
            if waiting_runs:
                selected = waiting_runs[0]
                _remember_workflow_context(
                    workflow_id=selected.get("workflow_id"),
                    run_id=selected.get("id"),
                )
                return int(selected["id"]), None, "continue"
            running_runs = [r for r in candidates if str(r.get("status")) == "running"]
            if running_runs:
                steerable_runs = [r for r in running_runs if bool(r.get("steerable"))]
                if allow_steer and steerable_runs:
                    selected = steerable_runs[0]
                    _remember_workflow_context(
                        workflow_id=selected.get("workflow_id"),
                        run_id=selected.get("id"),
                    )
                    return int(selected["id"]), None, "steer"
                return None, (
                    "I found active workflow runs, but none are waiting for input yet. "
                    "Send steering text if you want me to redirect the active backend run."
                ), "continue"
            remembered_run = _get_remembered_run_id()
            if remembered_run is not None:
                active_ids = {int(r["id"]) for r in candidates if r.get("id") is not None}
                if remembered_run in active_ids:
                    remembered = next((r for r in candidates if int(r.get("id") or 0) == int(remembered_run)), None)
                    if allow_steer and remembered and bool(remembered.get("steerable")) and str(remembered.get("status", "")).lower() == "running":
                        return remembered_run, None, "steer"
                    return remembered_run, None, "continue"
                return None, (
                    f"Remembered run #{remembered_run} is not active (running/waiting). "
                    "Pass an explicit run_id or start a new run."
                ), "continue"
            return None, "No active workflow runs found to continue.", "continue"
        except Exception as e:
            logger.error("continue_workflow auto-resolve failed: %s", e, exc_info=True)
            return None, f"Failed to resolve an active run automatically: {str(e)}", "continue"

    def _resolve_run_id(self, run_id: Optional[int], workflow_id: Optional[int], workflow_name: Optional[str] = None) -> tuple[Optional[int], Optional[str]]:
        """Resolve a run_id for continue operations when not provided explicitly."""
        resolved_run_id, error, _mode = self._resolve_run_target(
            run_id,
            workflow_id,
            workflow_name,
            allow_steer=False,
        )
        return resolved_run_id, error

    def _run(self, run_id: Optional[int] = None, workflow_id: Optional[int] = None, workflow_name: Optional[str] = None, user_input: str = "", **kwargs) -> str:
        try:
            from distr.core.workflow.dispatcher import continue_waiting_step
            steering_text = str(user_input or "").strip()
            resolved_run_id, resolve_error, mode = self._resolve_run_target(
                run_id,
                workflow_id,
                workflow_name,
                allow_steer=bool(steering_text),
            )
            if resolve_error:
                return f"Failed: {resolve_error}"
            if mode == "steer":
                from distr.core.workflow.service import apply_run_harness_steer

                result = apply_run_harness_steer(
                    int(resolved_run_id),
                    steering_text,
                    source="agent_tool",
                )
                if "error" in result:
                    return f"Failed: {result['error']}"
                _remember_workflow_context(workflow_id=workflow_id, run_id=resolved_run_id)
                method = result.get("method") or "queued"
                backend = result.get("backend_id") or "backend"
                delivery = "delivered" if result.get("delivered") else "queued"
                return f"Workflow run {resolved_run_id} steered for {backend}; message {delivery} via {method}."
            result = continue_waiting_step(int(resolved_run_id), user_input)
            if "error" in result:
                return f"Failed: {result['error']}"
            _remember_workflow_context(workflow_id=workflow_id, run_id=resolved_run_id)
            return f"Workflow run {resolved_run_id} resumed with your input. Execution continuing."
        except Exception as e:
            logger.error("continue_workflow failed: %s", e, exc_info=True)
            return f"Error: {str(e)}"

    async def _arun(self, **kwargs) -> str:
        return self._run(**kwargs)


# --- Active workflow run context ---
class GetActiveWorkflowRunsInput(BaseModel):
    workflow_id: Optional[int] = Field(default=None, description="Optional workflow ID filter")
    status: Optional[str] = Field(default=None, description="Optional status filter: running or waiting")
    limit: int = Field(default=20, description="Max active runs to return")


class GetActiveWorkflowRunsTool(BaseTool):
    name: str = "get_active_workflow_runs"
    description: str = (
        "List currently active workflow runs with run IDs, status, and current step context. "
        "Use this first when user asks 'what workflow is running', 'what is waiting', "
        "'which run should we continue', or 'what step is active right now'."
    )
    args_schema: Type[BaseModel] = GetActiveWorkflowRunsInput

    def _run(
        self,
        workflow_id: Optional[int] = None,
        status: Optional[str] = None,
        limit: int = 20,
        **kwargs,
    ) -> str:
        try:
            from distr.core.workflow.service import get_active_runs
            runs = get_active_runs(limit=limit, workflow_id=workflow_id)
            if status:
                status_l = str(status).strip().lower()
                runs = [r for r in runs if str(r.get("status", "")).lower() == status_l]
            if not runs:
                return "No active workflow runs found."
            # Sort waiting first so "continue" follow-ups naturally target the
            # run that needs user input before pure running states.
            runs = sorted(
                runs,
                key=lambda r: (0 if str(r.get("status", "")).lower() == "waiting" else 1, -(int(r.get("id") or 0))),
            )

            lines = [f"Active workflow run count: {len(runs)}"]
            for r in runs:
                wf_name = r.get("workflow_name") or f"Workflow {r.get('workflow_id')}"
                step_name = r.get("current_step_name") or "unknown step"
                run_status = r.get("status") or "unknown"
                run_id = r.get("id")
                board_name = r.get("board_name") or (f"Board {r.get('board_id')}" if r.get("board_id") else None)
                ticket_title = r.get("ticket_title") or (f"Ticket {r.get('ticket_id')}" if r.get("ticket_id") else None)
                project_name = r.get("project_name") or (f"Project {r.get('project_id')}" if r.get("project_id") else None)
                elapsed = int(r.get("elapsed_seconds") or 0)

                line = (
                    f"- run_id={run_id}; workflow='{wf_name}'; status={run_status}; "
                    f"current_step='{step_name}'; elapsed_seconds={elapsed}"
                )
                if board_name:
                    line += f"; board='{board_name}'"
                if ticket_title:
                    line += f"; ticket='{ticket_title}'"
                if project_name:
                    line += f"; project='{project_name}'"
                lines.append(line)

            waiting_run = next((r for r in runs if str(r.get("status", "")).lower() == "waiting"), None)
            if waiting_run:
                lines.append(f"Recommended continue target: run_id={waiting_run.get('id')}")
            # Store latest visible run context to improve follow-up disambiguation.
            top = runs[0]
            _remember_workflow_context(
                workflow_id=top.get("workflow_id"),
                run_id=top.get("id"),
            )
            return "\n".join(lines)
        except Exception as e:
            logger.error("get_active_workflow_runs failed: %s", e, exc_info=True)
            return f"Error: {str(e)}"

    async def _arun(self, **kwargs) -> str:
        return self._run(**kwargs)
