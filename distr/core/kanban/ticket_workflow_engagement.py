"""Human-facing progress updates and time tracking for ticket workflow runs."""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from typing import Any, Optional

from distr.core.db.kanban import KanbanTicket
from distr.core.db.time import utc_now_naive
from distr.core.db.orchestrator import OrchestratorEvent
from distr.core.db.workflow import AutoWorkflowRun, AutoWorkflowStep
from distr.core.human_engagement import EngagementIntent, HumanEngagementService

logger = logging.getLogger(__name__)


def get_session():
    """Resolve the current DB session factory at call time.

    Workflow execution tests and isolated runtimes replace the canonical DB
    factory. Keeping a module-imported function here could read a production
    run with the same numeric ID, then write a notification into the isolated
    ledger with the wrong ticket context.
    """
    from distr.core.db import get_session as current_get_session

    return current_get_session()

from distr.core.kanban.ticket_time_tracking import (
    add_time_spent_seconds,
    format_time_tracking_seconds,
)


def _step_label(step_index: int | None, step_name: str) -> str:
    name = (step_name or "").strip()
    if step_index and step_index > 0:
        if name:
            return f"Step {step_index}: {name}"
        return f"Step {step_index}"
    return name or "Step"


def _brief_failure(result_text: str) -> str:
    clean = re.sub(r"\s+", " ", (result_text or "").strip())
    low = clean.lower()
    if "no linked project" in low:
        return "Link the ticket to a project first."
    if "llm judgment not available" in low:
        return "LLM validation is unavailable."
    if "usage limit" in low or "hit your usage" in low:
        return "Cursor usage limit reached - switch backend or wait for reset."
    if "timed out" in low or "time limit" in low:
        return "The worker reached its time limit before it could finish this step."
    if "bypassed" in low:
        return "No project was linked for this step."
    if "project cli backend" in low:
        return "The validation gate still needs clearer evidence; details are in the activity feed."
    sentence = re.split(r"[.!?\n]", clean, maxsplit=1)[0].strip()
    if len(sentence) > 100:
        sentence = sentence[:97] + "..."
    return sentence or "Check the activity feed for details."


def _ticket_subject(ticket_title: str, fallback: str = "the ticket") -> str:
    clean = re.sub(r"\s+", " ", (ticket_title or "").strip())
    return clean or fallback


_WAITING_REPLY_OPTIONS = {
    "provider_preflight": ("approve", "stop"),
    "route_approval": ("approve", "stop"),
    "step_review": ("approve", "stop"),
    "run_briefing": ("go ahead", "stop"),
    "pre_execution_approval": ("approve", "stop"),
    "verification_review": ("looks good", "describe what is wrong"),
    "deploy_assist": ("production", "development"),
}


def _operator_question_excerpt(question: str, *, max_chars: int = 420) -> str:
    """Return the actual question without tracebacks, paths, or secrets-like tokens."""
    text = str(question or "")
    text = re.sub(r"\[WAITING FOR INPUT\]", "", text, flags=re.I)
    text = re.split(r"(?i)traceback \(most recent call last\)", text, maxsplit=1)[0]
    text = re.sub(r"(?i)\b(?:sk|or|pk|rk)-[a-z0-9_\-]{12,}\b", "[redacted]", text)
    text = re.sub(r"(?i)(api[_-]?key|token|secret|password)\s*[:=]\s*\S+", r"\1=[redacted]", text)
    text = re.sub(r"(?<!\w)(?:~?/|[A-Za-z]:\\)[^\s,;]+/([^\s/,;]+)", r"\1", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_chars:
        text = text[: max_chars - 1].rsplit(" ", 1)[0].rstrip(" ,;:-") + "…"
    return text


def workflow_thread_url(chat_id: Any) -> str:
    try:
        chat = int(chat_id)
    except (TypeError, ValueError):
        return ""
    if chat <= 0:
        return ""
    return f"http://127.0.0.1:8765/development/threads/{chat}/"


def _operator_reply_footer(
    *,
    waiting_kind: str,
    options: Optional[list[str]] = None,
    chat_id: Any = None,
    run_id: Any = None,
) -> str:
    kind = (waiting_kind or "").strip().lower()
    choices = [str(item).strip() for item in (options or []) if str(item or "").strip()]
    if not choices:
        choices = list(_WAITING_REPLY_OPTIONS.get(kind, ("continue", "retry", "skip", "stop")))
    parts = ["Options: " + ", ".join(f"'{item}'" for item in choices[:6]) + "."]
    where = []
    url = workflow_thread_url(chat_id)
    if url:
        where.append(f"Decisions ({url})")
    try:
        if run_id is not None and int(run_id) > 0:
            where.append(f"run #{int(run_id)}")
    except (TypeError, ValueError):
        pass
    reply = "Reply here with one of the options"
    if where:
        reply += ", or answer in " + " / ".join(where)
    parts.append(reply + ".")
    return " ".join(parts)


def build_operator_waiting_message(
    *,
    workflow_name: str,
    ticket_title: str,
    step_name: str = "",
    waiting_kind: str = "",
    question: str = "",
    options: Optional[list[str]] = None,
    chat_id: Any = None,
    run_id: Any = None,
) -> str:
    """Return an actionable outbound status: what is asked, options, where to reply.

    Raw tracebacks, paths, and credential-like tokens are stripped. When
    ``question`` is empty the message falls back to the generic plain-language
    status (kept for callers that have no stored question).
    """
    base = _build_operator_waiting_status(
        workflow_name=workflow_name,
        ticket_title=ticket_title,
        step_name=step_name,
        waiting_kind=waiting_kind,
    )
    excerpt = _operator_question_excerpt(question)
    if not excerpt and chat_id is None and run_id is None and not options:
        return base
    pieces = [base]
    if excerpt:
        pieces.append(f"Question: {excerpt}")
    pieces.append(
        _operator_reply_footer(
            waiting_kind=waiting_kind, options=options, chat_id=chat_id, run_id=run_id
        )
    )
    return "\n".join(pieces)


def _build_operator_waiting_status(
    *,
    workflow_name: str,
    ticket_title: str,
    step_name: str = "",
    waiting_kind: str = "",
) -> str:
    """Plain-language status without provider, model, or traceback text."""
    subject = _ticket_subject(ticket_title, _ticket_subject(workflow_name))
    phase = _ticket_subject(step_name, "the current phase")
    kind = (waiting_kind or "").strip().lower()
    if kind == "provider_preflight":
        return (
            f"{subject} is paused before {phase}. The selected worker could not start this phase. "
            "The technical details are recorded in Decisions. No hosted fallback was used."
        )
    if kind == "route_approval":
        return (
            f"{subject} is waiting for approval before {phase}. "
            "Review the proposed route in Decisions, then approve or stop the run."
        )
    if kind in {"step_review", "run_briefing", "pre_execution_approval"}:
        return f"{subject} is waiting for your approval before {phase}. Reply to approve or stop the run."
    if kind == "verification_review":
        return (
            f"{subject} finished work and is waiting for your verification. "
            "Say it looks good to continue to deploy assist, or say what is wrong so I can learn."
        )
    if kind == "deploy_assist":
        return (
            f"{subject} is waiting for deploy assist. "
            "Confirm Production or Development (decision only - nothing will be deployed)."
        )
    if kind == "worker_needs_input":
        return f"{subject} needs a short clarification before it can continue with {phase}."
    return f"{subject} is waiting at {phase}. The current state and details are recorded in Decisions."


def prepare_workflow_voice_text(value: str, *, max_chars: int = 320) -> str:
    """Turn a useful workflow update into speech without reading telemetry aloud.

    The complete message remains in Mission Control and the activity feed. Voice
    is intentionally a compact human interruption layer, so run/ticket/step IDs,
    timestamps, elapsed-time bookkeeping, URLs, paths and Markdown are removed.
    """
    from distr.core.orchestrator_user_text import humanize_orchestrator_update

    # Template rewrite only here; ID/telemetry stripping below is the
    # speech-compaction pass and must see the original ticket/run numbers.
    text = humanize_orchestrator_update(value or "", drop_throwaway=True)
    if not text:
        return ""
    text = re.sub(r"[`*_#]+", "", text)
    text = re.sub(r"https?://\S+", "the link in Mission Control", text, flags=re.I)
    text = re.sub(r"\b(?:workflow\s+)?run\s*#?\d+\b", "this workflow", text, flags=re.I)
    text = re.sub(r"\bticket\s*#?\d+\b", "the ticket", text, flags=re.I)
    text = re.sub(r"\bstep\s+\d+(?:\s+of\s+\d+)?\b", "this phase", text, flags=re.I)
    text = re.sub(r"\b(?:run|ticket|step|workflow)\s+id\s*[:#]?\s*\d+\b", "", text, flags=re.I)
    text = re.sub(r"\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?Z?)?\b", "", text)
    text = re.sub(r"\b(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d)?\b", "", text)
    text = re.sub(
        r"(?i)\s*Elapsed\s+\d+(?:\.\d+)?(?:h|m|s|hours?|minutes?|seconds?)(?:\s+\d+(?:\.\d+)?(?:h|m|s))?\.?",
        "",
        text,
    )
    # Absolute paths and command-like internals are visible in the side panel,
    # where they are useful and copyable, but are noise when spoken.
    text = re.sub(r"(?<!\w)(?:~?/|[A-Za-z]:\\)[^\s,;]+", "the linked file", text)
    text = re.sub(r"\b(?:at|on)\s+(?=[.!?])", "", text, flags=re.I)
    text = re.sub(r"\s+([,.!?])", r"\1", text)
    text = re.sub(r"\s+", " ", text).strip(" ,;:-")
    if text:
        text = text[0].upper() + text[1:]
    sentences = [part.strip() for part in re.split(r"(?<=[.!?])\s+", text) if part.strip()]
    compact = " ".join(sentences[:2]) if sentences else text
    if len(compact) > max_chars:
        compact = compact[: max_chars - 1].rsplit(" ", 1)[0].rstrip(" ,;:-") + "…"
    return compact


def _spoken_step_action(step_name: str) -> str:
    """Translate workflow labels into a useful spoken description of the work."""
    clean = re.sub(r"\s+", " ", (step_name or "").strip())
    low = clean.lower()
    if any(term in low for term in (
        "ingest", "understand", "project context", "ticket context", "requirements", "acceptance criteria",
    )):
        return "reviewing the ticket requirements, project files, and existing constraints"
    if "plan" in low or "scope" in low:
        return "turning the requirements into a concrete implementation plan"
    if any(term in low for term in ("implement", "build", "write code", "make changes")):
        return "making the requested changes in the project"
    if any(term in low for term in ("test", "validate", "verification", "check")):
        return "checking the work against the ticket and running the relevant tests"
    if any(term in low for term in ("review", "critique", "audit")):
        return "having the result reviewed independently for defects and missed requirements"
    if any(term in low for term in ("report", "handoff", "memory", "attach")):
        return "recording the evidence, updating the ticket, and preparing the handoff"
    if clean:
        return clean[0].lower() + clean[1:]
    return "working through the next part of the ticket"


def _spoken_step_outcome(step_name: str, result_text: str) -> str:
    """Return a conservative outcome that never reads raw worker output aloud."""
    clean = re.sub(r"\s+", " ", (result_text or "").strip())
    low_name = (step_name or "").lower()
    low_result = clean.lower()

    failed = re.search(r"(?i)(?:\bfail(?:ed|ures?)?\b|\berrors?\b)\s*[:=]?\s*(\d+)", clean)
    if failed and int(failed.group(1)) > 0:
        return f"The checks found {int(failed.group(1))} failure{'s' if int(failed.group(1)) != 1 else ''}."
    if re.search(r"(?i)\b(?:0 failures|fail\s+0|all tests passed|validation passed|checks passed)\b", clean):
        return "The validation checks passed."
    if "plan" in low_name or "scope" in low_name:
        return "The implementation plan is ready for the next step."
    if any(term in low_name for term in ("ingest", "context", "requirements")):
        return "The requirements, constraints, and relevant project context are now captured."
    if any(term in low_name for term in ("implement", "build", "write code", "make changes")):
        return "The requested project changes are now in place."
    if any(term in low_name for term in ("test", "validate", "verification", "check")):
        return "The planned validation checks completed successfully."
    if any(term in low_name for term in ("review", "critique", "audit")):
        return "The independent review completed and its findings were recorded."
    if any(term in low_name for term in ("report", "handoff", "memory", "attach")):
        return "The evidence and next actions are now recorded on the ticket."
    if "attached" in low_result or "artifact" in low_result:
        return "The result and its supporting evidence were saved with the ticket."
    return "That part of the work completed successfully."


def _notification_cadence(
    state_fingerprints: list[str],
    *,
    step_id: int,
) -> tuple[bool, bool]:
    """Return whether the run started and whether the latest note announced this step."""
    clean = [str(value or "").strip() for value in state_fingerprints if str(value or "").strip()]
    run_start_announced = any(value.startswith("step_start:") for value in clean)
    latest_announced_this_step = bool(clean) and clean[0].endswith(f":next:{int(step_id)}")
    return run_start_announced, latest_announced_this_step


def _notification_state_fingerprints(db, run_id: int, *, limit: int = 100) -> list[str]:
    """Read voice cadence from the append-only ledger, not mutable worker payload."""
    events = (
        db.query(OrchestratorEvent)
        .filter(OrchestratorEvent.run_id == int(run_id))
        .filter(OrchestratorEvent.source == "notification")
        .filter(OrchestratorEvent.event_type == "user_notified")
        .order_by(OrchestratorEvent.id.desc())
        .limit(max(1, int(limit)))
        .all()
    )
    fingerprints: list[str] = []
    for event in events:
        try:
            payload = json.loads(event.payload or "{}") or {}
        except Exception:
            payload = {}
        fingerprints.append(str(payload.get("state_fingerprint") or ""))
    return fingerprints


def build_provider_failover_message(
    *,
    ticket_title: str,
    step_name: str,
    failed_backend: str,
    fallback_backend: str,
) -> str:
    """Explain an automatic provider change without exposing routing internals."""
    labels = {
        # Pi is a CLI harness and may be using Ollama, OpenRouter, Kilo, or
        # another provider. Calling every Pi failure "the local model" is
        # misleading in the user feed.
        "pi": "the selected model",
        "ollama": "the local model",
        "codex": "Codex",
        "claude_code": "Claude Code",
        "cursor": "Cursor",
        "kilo": "Kilo",
    }
    failed = labels.get((failed_backend or "").strip().lower(), "the first worker")
    fallback = labels.get(
        (fallback_backend or "").strip().lower(),
        (fallback_backend or "another worker").replace("_", " ").strip().title(),
    )
    subject = _ticket_subject(ticket_title)
    action = _spoken_step_action(step_name)
    return (
        f"{failed.capitalize()} couldn't finish this part of {subject}, so I've switched to "
        f"{fallback} and continued automatically. I'm still {action}. You don't need to do anything."
    )


def build_route_selection_message(
    *,
    ticket_title: str,
    step_name: str,
    step_role: str,
    backend: str,
    model: str = "",
    provider: str = "",
    reason: str = "",
) -> str:
    """Describe a selected worker in language useful over Telegram voice notes."""
    backend_key = (backend or "").strip().lower()
    model_key = (model or "").strip().lower()
    if model_key.startswith("qwen4"):
        size = model_key.split(":", 1)[1].upper() if ":" in model_key else ""
        worker = f"Qwen 4 {size}".strip() + ", running locally"
    elif model_key == "tencent/hy3-preview":
        worker = "Tencent HY3 Preview through OpenRouter"
    else:
        worker = {
            "codex": "Codex",
            "cursor": "Cursor",
            "claude_code": "Claude Code",
            "pi": model or (provider.title() if provider else "the configured local or free model"),
            "kilo": "Kilo Code",
        }.get(backend_key, (model or backend or "the selected worker").replace("_", " ").strip())
    role = (step_role or "work").strip().lower().replace("_", " ")
    rationale = re.sub(r"\s+", " ", (reason or "").strip()).rstrip(".")
    if rationale.lower().startswith((
        "workflow step selected scoped route",
        "explicit backend override",
        "explicit model override",
    )):
        rationale = ""
    why = f" because {rationale[0].lower() + rationale[1:]}" if rationale else ""
    return (
        f"For {_ticket_subject(ticket_title)}, I'm using {worker} for the {role}{why}. "
        f"I'm now {_spoken_step_action(step_name)}."
    )


def build_run_start_message(
    *,
    ticket_title: str,
    step_name: str,
    step_index: int | None = None,
) -> str:
    subject = _ticket_subject(ticket_title)
    position = f" This is step {step_index}." if step_index and step_index > 0 else ""
    return f"I've started work on {subject}. I'm now {_spoken_step_action(step_name)}.{position}"


def build_step_start_message(
    *,
    ticket_title: str,
    step_name: str,
    step_index: int | None = None,
) -> str:
    position = f"step {step_index}" if step_index and step_index > 0 else "the next step"
    return (
        f"For {_ticket_subject(ticket_title)}, I'm moving on to {position}. "
        f"I'm now {_spoken_step_action(step_name)}."
    )


def build_step_done_message(
    *,
    ticket_title: str,
    step_name: str,
    passed: bool,
    result_text: str,
    action_type: str = "",
    step_index: int | None = None,
) -> str:
    label = _step_label(step_index, step_name)
    if passed:
        return (
            f"I've finished {label.lower()} for {_ticket_subject(ticket_title)}. "
            f"{_spoken_step_outcome(step_name, result_text)}"
        )
    return (
        f"I couldn't complete this part of {_ticket_subject(ticket_title)} while "
        f"{_spoken_step_action(step_name)}. "
        f"{_brief_failure(result_text)}"
    )


def build_run_done_message(
    *,
    ticket_title: str,
    status: str,
    warning: str = "",
    elapsed_label: str = "",
) -> str:
    normalized = (status or "").strip().lower()
    warning_text = re.sub(r"\s+", " ", str(warning or "")).strip()
    if warning_text and ("loop" in warning_text.lower() or "repeated" in warning_text.lower()):
        base = "The workflow stopped because a routing rule repeated without a safe correction path."
    elif "bookkeeping_error" in warning_text.lower():
        base = (
            f"The workflow steps for {_ticket_subject(ticket_title)} passed, "
            f"but close-out bookkeeping did not finish. {warning_text}"
        )
    elif warning_text:
        base = f"The workflow stopped before sign-off. {warning_text}"
    elif normalized == "completed":
        base = (
            f"I've finished the workflow for {_ticket_subject(ticket_title)}. "
            "The result and its supporting evidence are recorded on the ticket."
        )
    elif normalized == "cancelled":
        base = f"I've stopped the workflow for {_ticket_subject(ticket_title)}."
    else:
        base = f"I couldn't finish the workflow for {_ticket_subject(ticket_title)}."
    if elapsed_label:
        base = f"{base} Elapsed {elapsed_label}."
    return base


def build_ide_handoff_waiting_message(
    *,
    ticket_title: str = "",
    project_name: str = "",
    backend_label: str = "Cursor",
) -> str:
    subject = (ticket_title or project_name or "your ticket").strip()
    return (
        f"I opened {backend_label} for {subject}. "
        "Work there, then let me know when you're ready to continue."
    )


def build_ide_handoff_waiting_voice(
    *,
    ticket_title: str = "",
    project_name: str = "",
    backend_label: str = "Cursor",
) -> str:
    subject = (ticket_title or project_name or "").strip()
    if subject:
        return f"I opened {backend_label} for {subject}."
    return f"I opened {backend_label}. Take a look when you're ready."


def build_workflow_waiting_message(
    *,
    run_id: int,
    step_id: int,
    result_text: str,
    ticket_title: str = "",
) -> str:
    clean = (result_text or "").strip()
    low = clean.lower()
    if "waiting in ide" in low or "ide opened" in low or "work packet" in low:
        backend = "Cursor"
        if "codex" in low:
            backend = "Codex"
        return build_ide_handoff_waiting_message(
            ticket_title=ticket_title,
            backend_label=backend,
        )
    summary = _brief_failure(clean) if "failed" in low else clean
    if len(summary) > 180:
        summary = summary[:177].rstrip() + "..."
    label = (ticket_title or "Workflow").strip()
    return (
        f"{label} needs your input. "
        f"{summary or 'It paused for a decision.'} "
        "Tell me if you want to adjust direction, or I'm ready to continue."
    )


def build_workflow_waiting_voice(
    *,
    step_id: int,
    result_text: str,
    ticket_title: str = "",
    step_name: str = "",
) -> str:
    from distr.core.workflow.wait_handoff import wait_handoff_voice_text

    return wait_handoff_voice_text(
        step_name=step_name or ticket_title,
        result_text=result_text,
        ticket_title=ticket_title,
    )


def build_workflow_waiting_nudge(
    *,
    workflow_name: str,
    ticket_title: str = "",
    step_name: str = "",
    waiting_kind: str = "",
    project_name: str = "",
    why: str = "",
    tried: str = "",
    need: str = "",
    ticket_id: int | str | None = None,
    surface: str = "remote",
) -> tuple[str, str]:
    """Actionable text + voice for initiative / background workflow-waiting alerts.

    Names the ticket (number + title). Approval-type waits say what I want to do and where the card is, in plain
    words. The response instructions match the active surface."""
    from distr.core.initiative.approval_notice import ticket_label, workflow_wait_ask

    subject = (ticket_title or workflow_name or "A workflow").strip()
    if ticket_id:
        subject = ticket_label(ticket_id, ticket_title or workflow_name)
    project = (project_name or "").strip()
    if project and project.lower() not in subject.lower():
        subject = f"{project}: {subject}"
    step = (step_name or "").strip()
    kind = (waiting_kind or "").strip().lower()

    ask = workflow_wait_ask(
        waiting_kind=kind, ticket_id=ticket_id, ticket_title=ticket_title, workflow_name=workflow_name,
        step_name=step, project_name=project, surface=surface,
    )
    if ask is not None:
        text, voice = ask
    elif kind == "step_review":
        step_bit = f" after {step}" if step else ""
        text = (
            f"{subject} paused{step_bit} for a quick checkpoint. "
            "Open Workflows → Active Runs, or tell me **continue** to proceed, **stop** to cancel."
        )
        voice = f"{subject} paused for a checkpoint. Say continue to proceed, or stop to cancel."
    elif kind == "provider_preflight":
        text = (
            f"{subject} paused before model dispatch because the provider preflight needs your decision. "
            "Tap Approve to use the proposed route, or Stop to cancel. No model work has started."
        )
        voice = f"{subject} paused before model work. Say approve to proceed, or stop to cancel."
    elif kind == "restart_recovery":
        text = (
            f"{subject} was safely paused because DecisionsAI restarted while its current step was running. "
            "The saved ticket, step, and context are intact. Tell me **continue** to retry that step, or **stop** to cancel."
        )
        voice = (
            f"{subject} was safely paused after a restart. "
            "Say continue to retry the saved step, or stop to cancel."
        )
    elif kind in {"ide_handoff", "needs_human_input", "worker_needs_input"} and (need or why):
        # One message: what is stuck, why, what was already tried, the exact ask.
        need_text = _operator_question_excerpt(need or why, max_chars=320).rstrip(". ")
        parts = [f"{subject} is stuck."]
        why_text = _operator_question_excerpt(why, max_chars=200).rstrip(". ") if why and why != need else ""
        if why_text:
            parts.append(f"Why: {why_text}.")
        if tried:
            parts.append(f"Already tried: {_operator_question_excerpt(tried, max_chars=200).rstrip('. ')}.")
        parts.append(f"I need: {need_text}.")
        parts.append("Reply here with it, or say stop.")
        text = " ".join(parts)
        voice = f"{subject} is stuck. It needs: {need_text}."
    elif kind in {"ide_handoff", "needs_human_input", "worker_needs_input"}:
        # "waiting in the linked IDE or harness" told the user nothing about what
        # was actually needed. Say what it is stuck on, then how to unblock it.
        text = (
            f"{subject} is stuck and needs something from you. "
            "Tell me what to do and I'll carry on, or open Workflows → Active Runs to see where it stopped."
        )
        voice = f"{subject} is stuck and needs you. Tell me what to do and I'll carry on."
    else:
        step_bit = f" at {step}" if step else ""
        text = (
            f"{subject} is paused{step_bit} and needs a decision. "
            "Open Workflows → Active Runs, or tell me **continue** to proceed, **stop** to cancel."
        )
        voice = f"{subject} is paused. Say continue to proceed, or stop to cancel."

    return text, voice


def _run_context(run_id: int) -> dict[str, Any]:
    with get_session() as db:
        run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
        if not run:
            return {}
        try:
            run_data = json.loads(run.run_data or "{}") or {}
        except Exception:
            run_data = {}
        ticket_title = (run_data.get("ticket_title") or "").strip()
        if run.ticket_id and not ticket_title:
            ticket = db.query(KanbanTicket).filter(KanbanTicket.id == int(run.ticket_id)).first()
            if ticket:
                ticket_title = (ticket.title or "").strip()
        return {
            "run": run,
            "run_data": run_data,
            "ticket_id": run.ticket_id,
            "board_id": run.board_id,
            "workflow_id": run.workflow_id,
            "ticket_title": ticket_title,
        }


def _telegram_manager_from_app():
    try:
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance()
        return getattr(app, "telegram_manager", None) if app else None
    except Exception:
        return None


def notify_ticket_workflow_progress(
    *,
    run_id: int,
    body: str,
    state_fingerprint: str,
    step_id: Optional[int] = None,
    priority: str = "normal",
    requires_response: bool = False,
    voice_body: Optional[str] = None,
    audible: bool = False,
    allow_voice: bool = True,
) -> None:
    """Record progress, speaking only interruptions and explicit milestones."""
    text = (body or "").strip()
    if not text:
        return
    spoken = prepare_workflow_voice_text(voice_body or text)

    ctx = _run_context(run_id)
    run_data = ctx.get("run_data") if isinstance(ctx.get("run_data"), dict) else {}
    linked_intake_text = bool(
        run_data.get("intake_execution_approved")
        and str(run_data.get("source_type") or "").lower() in {"whatsapp", "gmail", "email"}
    )
    requested_delivery = bool(audible or requires_response)
    # Apply the Project Communication Conductor 3-tier interrupt gate so
    # routine step transitions and route selections never enter voice/Telegram.
    if requested_delivery and not requires_response:
        try:
            from distr.core.project_comms_conductor import (
                classify_workflow_event,
                get_project_comms_mode,
            )

            fp = str(state_fingerprint or "").strip().lower()
            if fp.startswith("step_start:"):
                ev_kind = "step_start"
            elif fp.startswith("step_done:"):
                ev_kind = "step_done"
            elif fp.startswith("route_"):
                ev_kind = "route_selection"
            elif fp.startswith("run_done:"):
                ev_kind = "run_done"
            else:
                ev_kind = "progress"
            ev_status = "failed" if (priority == "high" and "fail" in fp) else ""
            pid = run_data.get("project_id")
            mode, _ = get_project_comms_mode(pid)
            if ev_kind in {"step_start", "step_done", "route_selection", "run_done"}:
                tier = classify_workflow_event(
                    event_kind=ev_kind,
                    requires_response=False,
                    status=ev_status,
                    mode=mode,
                )
                if tier == "silent_log":
                    requested_delivery = False
        except Exception:
            logger.debug("project_comms_conductor gate check failed", exc_info=True)
    if linked_intake_text:
        allow_voice = False
    audible = bool(requested_delivery and allow_voice)
    if not audible and not requires_response and not (linked_intake_text and requested_delivery):
        # Routine model choices, step transitions, retries, and automatic
        # failovers belong in Mission Control/chat, not in the voice queue.
        try:
            from distr.core.workflow.chat_trace import record_workflow_chat_event

            record_workflow_chat_event(
                run_id,
                "progress",
                status="running",
                step_id=step_id,
                summary=text,
                phase="workflow_progress",
            )
        except Exception:
            logger.debug("Could not write quiet workflow progress to chat", exc_info=True)
        try:
            from distr.core.orchestration_events import emit_user_notification

            emit_user_notification(
                channel="activity_feed",
                text=text,
                workflow_id=ctx.get("workflow_id"),
                run_id=run_id,
                step_id=step_id,
                ticket_id=ctx.get("ticket_id"),
                board_id=ctx.get("board_id"),
                payload={
                    "engagement_kind": "workflow_progress",
                    "ticket_title": ctx.get("ticket_title"),
                    "state_fingerprint": state_fingerprint,
                    "audible": False,
                },
            )
        except Exception:
            logger.debug("Could not write quiet workflow progress ledger event", exc_info=True)
        return
    interaction = None
    reply_markup = None
    if requires_response and ctx.get("workflow_id"):
        try:
            from distr.core.workflow.interactions import (
                create_workflow_interaction,
                telegram_reply_markup,
            )

            waiting_kind = str((ctx.get("run_data") or {}).get("waiting_kind") or "feedback")
            manager = _telegram_manager_from_app()
            telegram_chat_id = getattr(manager, "telegram_user_id", None) if manager else None
            interaction = create_workflow_interaction(
                workflow_id=int(ctx["workflow_id"]),
                run_id=run_id,
                step_id=step_id,
                kind=waiting_kind,
                telegram_chat_id=telegram_chat_id,
            )
            reply_markup = telegram_reply_markup(interaction)
        except Exception:
            logger.warning("Could not create durable workflow interaction for run %s", run_id, exc_info=True)
            return
    service = HumanEngagementService(
        allow_telegram=True,
        telegram_manager=_telegram_manager_from_app(),
    )
    decision = service.decide(
        EngagementIntent(
            source="workflow",
            # A response-required checkpoint carries Telegram controls. Recent
            # desktop/remote activity must not reroute it to a surface that
            # cannot render that keyboard and strand the durable interaction.
            surface="telegram" if (requires_response or linked_intake_text) else "proactive",
            kind="workflow_progress",
            priority=priority,  # type: ignore[arg-type]
            subject_type="ticket_workflow_run",
            subject_id=str(ctx.get("ticket_id") or run_id),
            state_fingerprint=state_fingerprint,
            body=text,
            voice_body=spoken,
            explicit_notification_intent=True,
            workflow_id=ctx.get("workflow_id"),
            run_id=run_id,
            step_id=step_id,
                requires_response=requires_response,
                allow_voice=bool(allow_voice),
        )
    )
    if not decision.should_send:
        logger.debug(
            "ticket workflow engagement suppressed (%s): %s",
            decision.suppress_reason,
            text[:120],
        )
        return

    voice_delivery = decision.format in {"voice", "desktop_tts", "remote_audio"} or decision.channel in {
        "desktop",
        "remote",
    }
    outbound = (
        prepare_workflow_voice_text(decision.final_voice_text or spoken)
        if voice_delivery
        else (decision.final_text or text)
    )
    try:
        if decision.channel == "desktop":
            from distr.core.signals import speak_text_directly_event_queue

            speak_text_directly_event_queue(outbound, source="background:ticket_workflow_engagement")
        elif decision.channel == "remote":
            from distr.core.integrations.telegram.remote_tts_delivery import enqueue_remote_tts_delivery

            if not enqueue_remote_tts_delivery(
                outbound,
                data={
                    "mode": "proactive", "speech_source": "background:ticket_workflow_engagement",
                    "source_command": "workflow_progress",
                    "engagement_kind": "workflow_progress",
                    "engagement_source": "workflow",
                    "engagement_priority": priority,
                    "run_id": run_id,
                    "step_id": step_id,
                    "state_fingerprint": state_fingerprint,
                    "workflow_id": ctx.get("workflow_id"),
                    "ticket_id": ctx.get("ticket_id"),
                    "board_id": ctx.get("board_id"),
                    "ticket_title": ctx.get("ticket_title"),
                    "explicit_notification_intent": True,
                    "requires_response": requires_response,
                    "interaction_token": interaction.get("token") if interaction else None,
                },
            ):
                from distr.core.signals import speak_text_directly_event_queue

                speak_text_directly_event_queue(outbound, source="background:ticket_workflow_engagement")
        elif decision.channel == "telegram":
            from distr.core.comms import sanitize_owner_text

            telegram_lines = [
                clean
                for line in str(outbound or "").splitlines()
                if (clean := sanitize_owner_text(line, max_chars=600))
            ]
            telegram_outbound = "\n".join(telegram_lines) or sanitize_owner_text(outbound, max_chars=600) or outbound
            manager = _telegram_manager_from_app()
            if reply_markup and manager:
                # Actionable workflow checkpoints must preserve the exact
                # question, keyboard, and correlation token as one atomic
                # Telegram payload.  The generic response/TTS event pipeline
                # is intentionally bypassed here because it may reformat or
                # split a message before the relay sees its controls.
                manager.send_to_telegram(
                    text=telegram_outbound,
                    reply_markup=reply_markup,
                    interaction_token=interaction.get("token") if interaction else None,
                )
            else:
                from distr.core.signals import get_agent_event_queue

                queue = get_agent_event_queue()
                if queue:
                    queue.put(
                        (
                            "send_to_telegram",
                            {
                                "text": telegram_outbound,
                                "is_done": False,
                                "explicit_notification_intent": True,
                                "engagement_kind": "workflow_progress",
                                "engagement_source": "workflow",
                                "engagement_priority": priority,
                                "run_id": run_id,
                                "step_id": step_id,
                                "state_fingerprint": state_fingerprint,
                                "workflow_id": ctx.get("workflow_id"),
                                "ticket_id": ctx.get("ticket_id"),
                                "board_id": ctx.get("board_id"),
                                "ticket_title": ctx.get("ticket_title"),
                                "requires_response": requires_response,
                                "interaction_token": interaction.get("token") if interaction else None,
                                "reply_markup": reply_markup,
                                "allow_voice": decision.format in {"voice", "desktop_tts", "remote_audio"},
                            },
                        ),
                        block=False,
                    )
                else:
                    from distr.core.signals import speak_text_directly_event_queue

                    speak_text_directly_event_queue(telegram_outbound, source="background:ticket_workflow_engagement")
        else:
            from distr.core.signals import speak_text_directly_event_queue

            speak_text_directly_event_queue(outbound, source="background:ticket_workflow_engagement")
    except Exception:
        logger.debug("ticket workflow engagement delivery failed", exc_info=True)

    if requires_response and decision.channel == "telegram":
        # The Telegram message above is the card. If the remote app or desktop is active, tell
        # him there too, in plain words, once. (Logged: "presence routing" / "approval ask".)
        try:
            from distr.core.initiative.approval_notice import ask_once

            ask_once(f"workflow:{run_id}:{step_id}:{state_fingerprint}", text, spoken)
        except Exception:
            logger.debug("presence ask failed", exc_info=True)

    try:
        from distr.core.orchestration_events import emit_user_notification

        emit_user_notification(
            channel=decision.channel or "chat",
            text=outbound,
            workflow_id=ctx.get("workflow_id"),
            run_id=run_id,
            step_id=step_id,
            ticket_id=ctx.get("ticket_id"),
            board_id=ctx.get("board_id"),
            payload={
                "engagement_kind": "workflow_progress",
                "ticket_title": ctx.get("ticket_title"),
                "state_fingerprint": state_fingerprint,
            },
        )
    except Exception:
        logger.debug("ticket workflow engagement ledger write failed", exc_info=True)


def record_ticket_workflow_elapsed(
    *,
    ticket_id: int,
    run_id: int,
    status: str = "",
    warning: str = "",
) -> Optional[str]:
    """Add elapsed run time to the ticket's time_spent field."""
    with get_session() as db:
        run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
        ticket = db.query(KanbanTicket).filter(KanbanTicket.id == ticket_id).first()
        if not run or not ticket:
            return None
        try:
            run_data = json.loads(run.run_data or "{}") or {}
        except Exception:
            run_data = {}
        if run_data.get("time_recorded_to_ticket"):
            return ticket.time_spent
        # The initial briefing clears this marker before dispatching the first step.
        if run_data.get("pending_first_step_id"):
            return ticket.time_spent

        started = run.started_at
        ended = run.completed_at or utc_now_naive()
        if not started or not ended:
            return ticket.time_spent
        if isinstance(started, datetime) and started.tzinfo is not None:
            started = started.replace(tzinfo=None)
        if isinstance(ended, datetime) and ended.tzinfo is not None:
            ended = ended.replace(tzinfo=None)
        elapsed_seconds = max(0, int((ended - started).total_seconds()))
        if elapsed_seconds <= 0:
            return ticket.time_spent

        linked_chat_id = ticket.source_chat_id or run_data.get("chat_id")
        has_work_item = False
        if linked_chat_id is not None:
            from distr.core.db.workflow import DevelopmentWorkItem

            has_work_item = (
                db.query(DevelopmentWorkItem.id)
                .filter(DevelopmentWorkItem.chat_id == int(linked_chat_id))
                .first()
                is not None
            )

        if not has_work_item:
            ticket.time_spent = add_time_spent_seconds(ticket.time_spent, elapsed_seconds)
        run_data["time_recorded_to_ticket"] = True
        run_data["elapsed_seconds_recorded"] = elapsed_seconds
        run.run_data = json.dumps(run_data)
        db.commit()

        if has_work_item and linked_chat_id is not None:
            try:
                from distr.core.workflow.development_control import settle_finished_thread_time

                settle_finished_thread_time(int(linked_chat_id))
            except Exception:
                logger.debug("Could not settle Development thread time for ticket %s", ticket_id, exc_info=True)
            db.refresh(ticket)

        elapsed_label = format_time_tracking_seconds(elapsed_seconds)
        norm_status = (status or (run.status or "")).strip().lower()
        title_text = ticket.title or run_data.get("ticket_title") or ""
        single_body = build_run_done_message(
            ticket_title=title_text,
            status=norm_status,
            warning=warning,
            elapsed_label=elapsed_label,
        )
        try:
            from distr.core.project_comms_conductor import record_project_outcome

            outcome_action = record_project_outcome(
                project_id=run_data.get("project_id"),
                board_id=getattr(run, "board_id", None),
                run_id=run_id,
                ticket_id=ticket_id,
                ticket_title=title_text,
                project_name=str(run_data.get("project_name") or ""),
                outcome=norm_status or "completed",
                summary_line=single_body,
            )
            if outcome_action.action == "deliver_now":
                delivery_body = (
                    outcome_action.brief_text
                    if outcome_action.item_count > 1 and outcome_action.brief_text
                    else single_body
                )
                notify_ticket_workflow_progress(
                    run_id=run_id,
                    body=delivery_body,
                    state_fingerprint=f"run_done:{run_id}:{status}:{warning}",
                    priority="high" if norm_status == "failed" else "normal",
                    audible=True,
                )
            else:
                notify_ticket_workflow_progress(
                    run_id=run_id,
                    body=single_body,
                    state_fingerprint=f"run_done:{run_id}:{status}:{warning}",
                    priority="normal",
                    audible=False,
                )
        except Exception:
            logger.debug("run-done engagement failed", exc_info=True)
        return ticket.time_spent


def notify_ticket_workflow_step_started(run_id: int, step_id: int) -> None:
    skip_redundant_announcement = False
    with get_session() as db:
        run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
        step = db.query(AutoWorkflowStep).filter(AutoWorkflowStep.id == step_id).first()
        if not run or not step or not run.ticket_id:
            return
        try:
            run_data = json.loads(run.run_data or "{}") or {}
        except Exception:
            run_data = {}
        ticket_title = (run_data.get("ticket_title") or "").strip()
        if not ticket_title:
            ticket = db.query(KanbanTicket).filter(KanbanTicket.id == int(run.ticket_id)).first()
            ticket_title = (ticket.title if ticket else "") or ""
        step_name = (step.name or "").strip() or f"step {step.position + 1}"
        action_type = (step.action_type or "").strip().lower()
        step_index = int(step.position) + 1
        run_start_announced, skip_redundant_announcement = _notification_cadence(
            _notification_state_fingerprints(db, run_id),
            step_id=step_id,
        )
        body = build_step_start_message(
            ticket_title=ticket_title,
            step_name=step_name,
            step_index=step_index,
        )
        if int(run.current_step_id or 0) == int(step_id) and not run_start_announced:
            body = build_run_start_message(
                ticket_title=ticket_title,
                step_name=step_name,
                step_index=step_index,
            )
    if skip_redundant_announcement:
        return
    notify_ticket_workflow_progress(
        run_id=run_id,
        step_id=step_id,
        body=body,
        state_fingerprint=f"step_start:{step_id}",
        priority="normal",
        audible=False,
    )


def notify_ticket_workflow_step_finished(
    *,
    run_id: int,
    step_id: int,
    passed: bool,
    result_text: str,
    requires_attention: bool = False,
) -> None:
    with get_session() as db:
        run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
        step = db.query(AutoWorkflowStep).filter(AutoWorkflowStep.id == step_id).first()
        if not run or not step or not run.ticket_id:
            return
        try:
            run_data = json.loads(run.run_data or "{}") or {}
        except Exception:
            run_data = {}
        ticket_title = (run_data.get("ticket_title") or "").strip()
        if not ticket_title:
            ticket = db.query(KanbanTicket).filter(KanbanTicket.id == int(run.ticket_id)).first()
            ticket_title = (ticket.title if ticket else "") or ""
        step_name = (step.name or "").strip() or f"step {step.position + 1}"
        action_type = (step.action_type or "").strip()
        step_index = int(step.position) + 1
        next_step = (
            db.query(AutoWorkflowStep)
            .filter(AutoWorkflowStep.workflow_id == int(run.workflow_id))
            .filter(AutoWorkflowStep.position > int(step.position))
            .order_by(AutoWorkflowStep.position.asc())
            .first()
        )
        next_action = _spoken_step_action(next_step.name or "") if next_step else ""
        next_action_type = (next_step.action_type or "").strip().lower() if next_step else ""
    # The next project-worker step immediately announces its actual model and
    # purpose. Queueing a separate success voice note here delays that useful
    # announcement and was producing four-deep TTS bursts between steps. The
    # completion remains visible in the durable activity feed.
    if passed and next_action_type == "send_to_project_cli":
        return
    body = build_step_done_message(
        ticket_title=ticket_title,
        step_name=step_name,
        passed=passed,
        result_text=result_text,
        action_type=action_type,
        step_index=step_index,
    )
    if passed and next_action:
        body = f"{body} Next, I'll be {next_action}."
    notify_ticket_workflow_progress(
        run_id=run_id,
        step_id=step_id,
        body=body,
        state_fingerprint=(
            f"step_done:{step_id}:pass:next:{int(next_step.id)}"
            if passed and next_step
            else f"step_done:{step_id}:{'pass' if passed else 'fail'}"
        ),
        priority="normal" if passed else "high",
        audible=bool(requires_attention),
    )
