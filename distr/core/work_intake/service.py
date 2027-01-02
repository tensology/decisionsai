"""Classify channel requests into chat, tickets, or workflow actions."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import asdict, replace
from typing import Any

from distr.core.db import get_session
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
from distr.core.db.projects import Project
from distr.core.db.workflow import AutoWorkflow
from distr.core.kanban.ticket_policy import resolve_ticket_complexity

from .contracts import WorkIntake, WorkIntakeAction, WorkIntakeDecision

logger = logging.getLogger(__name__)


class ScopeNeedsInfo(Exception):
    """Work cannot be routed without the user naming a project or board.

    Raised instead of silently falling back to an unrelated board or failing
    with a technical error string. ``ingest`` converts it into ASK_MISSING_INFO.
    """

    def __init__(self, prompt: str):
        super().__init__(prompt)
        self.prompt = str(prompt or "")


_EXECUTE_RE = re.compile(
    r"\b(run|execute|start|push|send)\b.{0,120}\b(workflow|loop)\b"
    r"|\b(push|send)\s+(it|this|ticket)\s+(into|to|through)\s+"
    r"(?:the\s+|a\s+|configured\s+)?(workflow|loop)\b",
    re.I | re.S,
)
_TICKET_RE = re.compile(
    r"\b(?:create|make|add|open|log|raise)\s+"
    r"(?:an?\s+)?(?:new\s+)?(?:(?:urgent|high|medium|low|priority)\s+){0,2}"
    r"(?:(?:jira|trello|kanban)\s+)?(?:tickets?|tasks?|work items?)\b|\b(?:ticket|task)\s*:\s*",
    re.I,
)
_UPDATE_RE = re.compile(r"\b(update|edit|change|append|add to)\b.{0,20}\b(ticket|task)\s*#?(\d+)\b", re.I | re.S)
_STEER_RE = re.compile(r"\b(continue|resume|stop|cancel|steer|change)\b.{0,30}\b(run|workflow)\s*#?(\d+)\b", re.I | re.S)
_DEVELOPMENT_THREAD_RE = re.compile(
    r"^(?:development\s+)?thread\s*#?(\d+)\s*[:,-]\s*(.+)$",
    re.I | re.S,
)
_WORK_VERB = (
    r"(?:make|change|fix|repair|patch|update|add|remove|rename|replace|run|execute|"
    r"build|implement|create|write|swap|design|perform|assess|analyse|analyze|refactor|test|validate|verify|"
    r"audit|review|inspect|investigate|redesign|copy|migrate|integrate|deploy|"
    r"launch|ship|release|start|troubleshoot|debug)"
)
_PROJECT_WORK_RE = re.compile(
    r"^(?:please\s+|can\s+you\s+|could\s+you\s+|would\s+you\s+|just\s+|kindly\s+|"
    r"now\s+|also\s+|then\s+|quickly\s+)?(?:go\s+and\s+|go\s+)?"
    + _WORK_VERB + r"\b",
    re.I,
)
_START_TICKET_RE = re.compile(
    r"^(?:please\s+|now\s+|go[.!]\s+(?=(?:run|start|execute)\s+(?:ticket|task)\s*#?\d+\b))?"
    r"(?:run|start|execute|go\s+(?:on|ahead\s+on))\s+(.+)",
    re.I,
)
# Work phrased as an idiom, symptom, or "<Project>: <verb>" rather than a
# leading verb. These must route exactly like "Fix X".
_WORK_INTENT_ANY_RE = re.compile(
    r"\b(?:sort\s+out|look\s+into|deal\s+with|have\s+a\s+look\s+at|take\s+a\s+look\s+at|"
    r"dig\s+into|fix\s+up|troubleshoot|debug)\b"
    r"|\b(?:there'?s|there\s+is)\s+(?:a\s+|an\s+|some\s+)?"
    r"(?:bug|issue|problem|error|breakage|defect|regression)\b"
    r"|\b(?:is|are|was|were|seems?|looks?|keeps?|keeps\s+on)\s+"
    r"(?:broken|failing|failed|buggy|busted|fucked)\b",
    re.I,
)
_COLON_WORK_RE = re.compile(
    r"^[^\n:]{1,60}:\s*(?:please\s+|can\s+you\s+|could\s+you\s+|would\s+you\s+)?"
    r"(?:" + _WORK_VERB + r"|sort\s+out|look\s+into|deal\s+with)\b",
    re.I,
)
# A short "run/execute the <desktop action>" names a saved desktop action, not
# project work. Leave it to the desktop agent instead of starting a workflow.
_DESKTOP_RUN_RE = re.compile(
    r"^(?:please\s+|can\s+you\s+|could\s+you\s+)?(?:run|execute|start|trigger|play)[\s,]+"
    r"(?:the\s+|my\s+|a\s+|an\s+)?(?:action|shortcut|hotkey|macro|gesture|automation)\b",
    re.I,
)
# Casual chat / status questions must stay with the conversational agent even when
# a work-looking verb appears later in the sentence.
_CASUAL_CHAT_RE = re.compile(
    r"^(?:hi|hello|hey|thanks|thank\s+you|good\s+(?:morning|afternoon|evening)|"
    r"what(?:'s|\s+is|\s+are|\s+was|\s+were)?\b|why\b|how\s+(?:do|does|did|can|should|would|is|are)\b|"
    r"who\b|when\b|where\b|"
    r"is\b|are\b|was\b|were\b|does\b|do\b|did\b|"
    r"tell\s+me\b|explain\b|describe\b|"
    r"(?:can|could|would)\s+you\s+(?:tell|explain|describe|remind|summarize|help\s+me\s+understand)\b)",
    re.I,
)
# Explicit disclaimers: the user is commenting, not asking for work. A work
# idiom like "take a look at" inside commentary must not start a run.
_NOT_A_REQUEST_RE = re.compile(
    r"\b(?:i'?m\s+not\s+asking\s+you\s+to|not\s+asking\s+you\s+to|"
    r"i'?m\s+not\s+asking|you\s+don'?t\s+(?:need|have)\s+to|"
    r"don'?t\s+(?:do|bother|worry|start|run|create)|no\s+need\s+to|"
    r"just\s+(?:commenting|saying|thinking|chatting|curious|wondering|asking)|"
    r"i'?m\s+just\s+(?:saying|commenting|thinking|curious|wondering)|"
    r"for\s+your\s+information|fyi|never\s*mind|forget\s+it|ignore\s+that|"
    r"not\s+a\s+request|no\s+action\s+needed|don'?t\s+action\s+that)\b",
    re.I,
)
# A hypothetical or offer is not a request: "if you take a look at the
# changelog, you can check ..." is conversation, not a task.
_HYPOTHETICAL_RE = re.compile(
    r"\bif\s+you\s+(?:do\s+|were\s+to\s+)?(?:take|have)\s+a\s+look\b"
    r"|\bif\s+you\s+(?:do\s+)?(?:look|check|read|want)\b"
    r"|\byou\s+could\s+(?:take|have)\s+a\s+look\b",
    re.I,
)


# A work verb anywhere (not just leading): "Don't forget to fix the login bug"
# is a request even though it starts with a disclaimer.
_WORK_VERB_ANY_RE = re.compile(r"\b(?:" + _WORK_VERB + r")\b", re.I)


_REQUEST_WORK_RE = re.compile(
    r"\b(?:please|can\s+you|could\s+you|would\s+you|will\s+you|"
    r"i\s+want\s+you\s+to|i\s+need\s+you\s+to|i'?d\s+like\s+you\s+to|"
    r"go\s+ahead\s+and|don'?t\s+forget\s+to|remember\s+to|make\s+sure\s+to|"
    r"you\s+should|you\s+need\s+to|just)\b.{0,40}?\b(?:" + _WORK_VERB + r")\b",
    re.I,
)
_NON_PROJECT_RE = re.compile(
    r"\b(?:"
    r"not\s+for\s+(?:(?:a|any|the)\s+)?projects?"
    r"|not\s+(?:a|an)\s+project"
    r"|outside\s+(?:of\s+)?(?:(?:a|any|the)\s+)?projects?"
    r"|no\s+project(?:\s+(?:needed|required|involved))?"
    r"|open[\s-]+ended"
    r"|deactivate\s+(?:the\s+|this\s+|current\s+)?project"
    r"|turn\s+off\s+(?:the\s+|this\s+)?project"
    r"|stop\s+working\s+on\s+(?:the\s+|this\s+)?project"
    r")\b",
    re.I,
)
_PROSE_WRITE_RE = re.compile(
    r"\b(?:"
    r"do\s+a\s+write[\s-]?up"
    r"|write[\s-]?up"
    r"|write\s+(?:me\s+)?(?:a\s+|an\s+|the\s+|some\s+)?(?:paragraph|summary|breakdown|article|essay|post|email|letter|message|reply|note|notes|list|overview|explainer|explanation|story|draft|bio|caption|blurb|description|response|answer|text)"
    r"|just\s+write\s+(?:it|that|this|the|a|an|some)"
    r"|go\s+ahead\s+and\s+write"
    r"|respond\s+in\s+text"
    r"|give\s+me\s+(?:a\s+|the\s+)?(?:write[\s-]?up|paragraph|breakdown|summary)"
    r")\b",
    re.I,
)
_ENGINEERING_WORK_RE = re.compile(
    r"\b(?:fix|repair|patch|implement|refactor|debug|troubleshoot|deploy|migrate|redesign|ship)\b",
    re.I,
)
_PROJECT_WORK_OBJECT_RE = re.compile(
    r"\b(?:project|repo|repository|codebase|code|docs?|documentation|readme|page|pages|site|website|"
    r"app|application|button|heading|header|footer|menu|navbar|sidebar|modal|form|login|sign[\s-]?in|"
    r"checkout|captcha|profile|account\s+area|dark\s+mode|theme|css|html|ui|ux|layout|component|"
    r"endpoint|api|route|database|db|migration|schema|query|redis|server|worker|service|module|"
    r"script|function|class|test|tests|spec|build|branch|commit|pr|pull\s+request|production|"
    r"staging|deployment|pipeline|workflow|kanban|board|ticket|terminal|cli|plugin|skill|import|"
    r"validation|banner|registration|calendar|voucher)\b",
    re.I,
)
_GENERIC_PARTIAL_WORDS = frozenset({"decision", "decisions", "trading", "auction"})


def _has_high_confidence_project_name(text: str) -> bool:
    try:
        from distr.core.project_routing import detect_high_confidence_project_mention

        with get_session() as session:
            return detect_high_confidence_project_mention(session, text, min_confidence=0.90) is not None
    except Exception:
        return False


def _has_strong_work_signal(value: str) -> bool:
    """A request that must route even when wrapped in disclaimer/hypothetical words."""
    text = str(value or "")
    return bool(
        _EXECUTE_RE.search(text)
        or _TICKET_RE.search(text)
        or _WORK_VERB_ANY_RE.search(text)
    )


def _has_work_intent(value: str) -> bool:
    """True when the text asks for durable work, however it is phrased."""
    text = str(value or "")
    if not text:
        return False
    return bool(
        _PROJECT_WORK_RE.search(text)
        or _WORK_INTENT_ANY_RE.search(text)
        or _COLON_WORK_RE.search(text)
        or _REQUEST_WORK_RE.search(text)
    )


def request_precondition_error(quote, turn_id) -> str | None:
    """Creation and execution share the same original-request boundary."""
    text = str(quote or "")
    if not text.strip() or not str(turn_id or "").strip():
        return "The original request quote and its turn id are required."
    if (_NOT_A_REQUEST_RE.search(text) or _HYPOTHETICAL_RE.search(text)
            or (_CASUAL_CHAT_RE.search(text) and not _REQUEST_WORK_RE.search(text))
            or not (_has_work_intent(text) or _TICKET_RE.search(text) or _EXECUTE_RE.search(text)
                    or _START_TICKET_RE.search(text))):
        return "Is this a request to do the work? Commentary, questions and hypotheticals cannot create or start a ticket."
    return None


def current_request_source(chat_id=None, *, session=None) -> dict[str, Any]:
    from distr.core.chat_approvals import current_chat_id
    from distr.core.chat_turns import _root_and_turn
    from distr.core.db import Chat

    chat_id = chat_id or current_chat_id()
    if session is None:
        with get_session() as db:
            return current_request_source(chat_id, session=db)
    root_id, turn_id = _root_and_turn(session, int(chat_id)) if chat_id else (None, None)
    if not turn_id:
        return {}
    turn = session.get(Chat, int(turn_id))
    return ({"source_request_quote": turn.input, "source_turn_id": turn.id}
            if turn and turn.input and not turn.is_hidden
            and (turn.parent_id == root_id or turn.id == root_id) else {})


def _request_notes(ticket) -> dict[str, Any]:
    value = getattr(ticket, "context_notes", None) or ""
    try:
        notes = json.loads(value or "{}")
        if isinstance(notes, dict):
            return notes
    except (ValueError, TypeError):
        pass
    return {"notes": value}


def ticket_request_source(ticket) -> dict[str, Any]:
    source = _request_notes(ticket).get("source_request")
    return dict(source) if isinstance(source, dict) else {}


def record_ticket_request(ticket, quote, turn_id) -> None:
    error = request_precondition_error(quote, turn_id)
    if error:
        raise ValueError(error)
    notes = _request_notes(ticket)
    notes["source_request"] = {"source_request_quote": quote, "source_turn_id": turn_id}
    try:
        from distr.core.work_intake.engine_v2 import record_intake_and_lease, sync_ticket_workflow_status

        if getattr(ticket, "id", None) is not None:
            record_intake_and_lease(
                ticket_id=int(ticket.id),
                quote=str(quote or ""),
            )
            if not getattr(ticket, "workflow_status", None):
                sync_ticket_workflow_status(ticket, state="SCOPED")
    except Exception:
        pass
    ticket.context_notes = json.dumps(notes, ensure_ascii=False)


def record_ui_ticket_request(ticket, route: str) -> None:
    """Only human HTTP handlers call this, never the agent creation API."""
    from datetime import datetime, timezone
    notes = _request_notes(ticket)
    source = ticket_request_source(ticket)
    if source and ((source.get("origin") == "ui" and source.get("source_request_quote")
                    and str(source.get("source_turn_id", "")).startswith("ui:"))
                   or not request_precondition_error(source.get("source_request_quote"), source.get("source_turn_id"))):
        return
    notes["source_request"] = {
        "source_request_quote": f"{ticket.title}\n{ticket.description or ''}",
        "source_turn_id": f"ui:{route}:{datetime.now(timezone.utc).isoformat()}",
        "origin": "ui",
    }
    ticket.context_notes = json.dumps(notes, ensure_ascii=False)
    if ticket.id is not None:
        from sqlalchemy.orm.attributes import flag_modified
        flag_modified(ticket, "modified_date")


def _record_human_ticket_start(db, ticket, *, chat_id=None, turn_id=None) -> bool:
    from distr.core.db import Chat
    if turn_id is not None:
        turn = db.get(Chat, int(turn_id))
        source = ({"source_request_quote": turn.input, "source_turn_id": turn.id}
                  if turn and turn.input and not turn.is_hidden and chat_id
                  and (turn.parent_id == int(chat_id) or turn.id == int(chat_id)) else {})
    else:
        source = current_request_source(chat_id, session=db) if chat_id else {}
    from distr.core.human_engagement import remote_user_reply_text
    quote = str(source.get("source_request_quote") or "")
    if quote.startswith(("[Remote reply context]\n", "[Conversation reference]\n")):
        quote = remote_user_reply_text(quote)
    start = _START_TICKET_RE.search(quote.strip())
    if not start or request_precondition_error(quote, source.get("source_turn_id")):
        return False
    target = start.group(1)
    numbers = re.findall(r"\b\d+\b", target)
    title_words = set(re.findall(r"\w+", str(ticket.title).lower())) - {"the", "a", "ticket", "task"}
    if not ((numbers and str(ticket.id) in numbers)
            or (not numbers and len(title_words & set(re.findall(r"\w+", target.lower()))) >= min(2, len(title_words))
                and title_words)):
        return False
    record_ticket_request(ticket, quote, source["source_turn_id"])
    from sqlalchemy.orm.attributes import flag_modified
    flag_modified(ticket, "modified_date")
    # The caller may hold a writer lock to claim this dispatch. Keep approval
    # and its claim in that same transaction.
    db.flush()
    return True


def release_ticket_dispatch(db, ticket_id, dispatch_owner) -> None:
    """Only startup failure by the owner may release its unused dispatch claim."""
    ticket = db.get(KanbanTicket, int(ticket_id))
    if ticket is None:
        return
    notes = _request_notes(ticket)
    if (notes.get("dispatch") or {}).get("owner") == dispatch_owner:
        notes.pop("dispatch", None)
        ticket.context_notes = json.dumps(notes, ensure_ascii=False)
        try:
            from distr.core.work_intake.engine_v2 import record_needs_you, sync_ticket_workflow_status

            record_needs_you(ticket_id=int(ticket_id), reason="dispatch_released")
            sync_ticket_workflow_status(ticket, state="NEEDS_YOU")
        except Exception:
            pass
        from sqlalchemy.orm.attributes import flag_modified
        # Dispatch bookkeeping must not invalidate the approved ticket's freshness.
        flag_modified(ticket, "modified_date")
        db.commit()


def _retryable_direct_owner(db, ticket, chat_id, project_id=None, replacement_owner=None, *, allow_completed_followup=False):
    from distr.core.db.kanban import ProjectExecutionSession

    owner = (_request_notes(ticket).get("dispatch") or {}).get("owner")
    match = re.fullmatch(r"session:(\d+)", str(replacement_owner or ""))
    sessions = db.query(ProjectExecutionSession).filter_by(ticket_id=ticket.id)
    if match:
        sessions = sessions.filter(ProjectExecutionSession.id != int(match[1]))
    failed = sessions.order_by(ProjectExecutionSession.id.desc()).first()
    try:
        inputs = json.loads(failed.input_packet or "{}") if failed else {}
    except (TypeError, ValueError):
        inputs = {}
    retryable_status = bool(failed and failed.status == "failed")
    if failed and failed.status == "completed" and allow_completed_followup:
        retryable_status = True
    if failed and failed.status == "blocked" and failed.error == (
        "Required verification has not passed. Inspect the recorded checks and rerun them."
    ):
        retryable_status = True
    if failed and failed.status == "completed" and isinstance(inputs, dict) and not inputs.get("canonical_launch"):
        contract = _request_notes(ticket).get("contract")
        if (isinstance(contract, dict)
                and all(type(contract.get(flag)) is bool for flag in ("defect", "visual", "high_risk", "read_only"))
                and contract["read_only"] is False):
            try:
                output = json.loads(failed.output_packet or "{}")
                retryable_status = output["completion_review"]["verification"]["status"] == "passed"
            except (ValueError, TypeError, KeyError):
                pass
    if (
        failed is None or failed.origin != "development" or failed.run_id is not None
        or not retryable_status or failed.completed_at is None
        or (project_id is not None and failed.project_id != project_id)
        or not isinstance(inputs, dict) or inputs.get("chat_id") != chat_id
        or owner != f"session:{failed.id}"
    ):
        return None
    if sessions.filter(ProjectExecutionSession.completed_at.is_(None)).first():
        return None
    return owner


def _retryable_interrupted_workflow_owner(db, ticket, chat_id, project_id=None, replacement_owner=None):
    from distr.core.db import Chat
    from distr.core.db.kanban import ProjectExecutionSession
    from distr.core.db.workflow import AutoWorkflowRun

    owner = (_request_notes(ticket).get("dispatch") or {}).get("owner")
    original = re.fullmatch(r"workflow:(\d+)", str(owner or ""))
    if not original or ticket.workflow_status != "cancelled":
        return None
    run = db.get(AutoWorkflowRun, int(original[1]))
    if (not run or run.status != "cancelled" or not run.completed_at
            or run.ticket_id != ticket.id or not ticket.lane or run.board_id != ticket.lane.board_id):
        return None
    thread = db.get(Chat, chat_id)
    if not thread or thread.is_hidden or thread.parent_id is not None:
        return None
    sessions = db.query(ProjectExecutionSession).filter_by(ticket_id=ticket.id)
    replacement = re.fullmatch(r"session:(\d+)", str(replacement_owner or ""))
    if replacement_owner and not replacement:
        return None
    if replacement:
        sessions = sessions.filter(ProjectExecutionSession.id != int(replacement[1]))
    worker = sessions.order_by(ProjectExecutionSession.id.desc()).first()
    if (not worker or worker.status != "cancelled" or not worker.completed_at
            or worker.origin != "kanban_ticket"
            or (worker.run_id, worker.workflow_id, worker.step_id)
            != (run.id, run.workflow_id, run.current_step_id)
            or worker.project_id != thread.project_id
            or worker.project_id != (ticket.linked_project_id or ticket.lane.board.default_project_id)
            or (project_id is not None and worker.project_id != project_id)
            or sessions.filter(ProjectExecutionSession.completed_at.is_(None)).first()):
        return None
    try:
        saved = json.loads(run.run_data or "{}")
        inputs = json.loads(worker.input_packet or "{}")
        linked_ticket = json.loads(thread.params or "{}").get("development", {}).get("ticket_id")
        if (saved.get("waiting_kind") == "restart_recovery" and saved.get("cancel_source") == "operator"
                and isinstance(saved.get("restart_recovery"), dict)
                and saved.get("project_id") == worker.project_id
                and inputs.get("board_id") == run.board_id
                and inputs.get("chat_id") == chat_id and linked_ticket == ticket.id):
            return owner
    except (AttributeError, ValueError, TypeError):
        pass
    return None


def authorize_direct_ticket_retry(db, ticket_id: int, chat_id: int, project_id: int, *,
                                  allow_completed_followup: bool = False,
                                  allow_interrupted_workflow: bool = False) -> str:
    """Identify the failed or completed claim to replace when the authorized turn starts."""
    ticket = db.get(KanbanTicket, ticket_id)
    owner = _retryable_direct_owner(
        db, ticket, chat_id, project_id, allow_completed_followup=allow_completed_followup
    ) if ticket else None
    if ticket and not owner and allow_interrupted_workflow:
        owner = _retryable_interrupted_workflow_owner(db, ticket, chat_id, project_id)
    if not owner:
        raise ValueError("Retry requires the latest failed execution or a verified run missing the new QA contract from this ticket's Development thread.")
    error = ticket_execution_precondition_error(db, ticket_id, chat_id=chat_id, dispatch_owner=owner, failed_retry=True)
    if error:
        raise ValueError(error if isinstance(error, str) else error["message"])
    return owner


def _turn_authorizes_retry(db, ticket, chat_id, turn_id, replacement_owner):
    from distr.core.db import Chat

    turn = db.get(Chat, turn_id) if chat_id and turn_id else None
    if turn is None or turn.parent_id != chat_id or turn.is_hidden:
        return False
    try:
        expected = json.loads(turn.params or "{}").get("development_turn", {}).get("retry_dispatch_owner")
    except (ValueError, TypeError, AttributeError):
        return False
    if str(expected or "").startswith("workflow:"):
        explicit = re.match(r"^retry ticket\s*#?(\d+)\b", turn.input or "", re.IGNORECASE)
        return bool(explicit and int(explicit[1]) == ticket.id and expected == _retryable_interrupted_workflow_owner(
            db, ticket, chat_id, replacement_owner=replacement_owner,
        ))
    return bool(expected and expected == _retryable_direct_owner(
        db, ticket, chat_id, replacement_owner=replacement_owner, allow_completed_followup=True,
    ))


def latest_stopped_ticket_run_id(db, ticket_id: int) -> int | None:
    """Return the ticket's newest run id when that run ended failed or cancelled, else None."""
    from distr.core.db.workflow import AutoWorkflowRun

    latest = (
        db.query(AutoWorkflowRun.id, AutoWorkflowRun.status)
        .filter(AutoWorkflowRun.ticket_id == int(ticket_id))
        .order_by(AutoWorkflowRun.id.desc())
        .first()
    )
    if not latest:
        return None
    if str(latest[1] or "").strip().lower() in {"failed", "cancelled"}:
        return int(latest[0])
    return None


def prepare_cancelled_ticket_retry(db, ticket_id: int, previous_run_id: int) -> bool:
    """Let an explicit relaunch start a fresh run after the ticket's last run was cancelled or failed.

    Only the ticket's cancelled marker and its dispatch claim on that cancelled run
    are cleared. The cancelled run, its worker sessions and its history stay as they are.
    Returns True when the ticket was released for the fresh run.
    """
    from distr.core.db.kanban import ProjectExecutionSession
    from distr.core.db.workflow import AutoWorkflowRun

    ticket = db.get(KanbanTicket, int(ticket_id))
    if ticket is None or ticket.merged_into_ticket_id:
        return False
    # Explicit retries are allowed after the ticket's last run was cancelled OR failed.
    if str(ticket.workflow_status or "").lower() not in {"cancelled", "canceled", "failed"}:
        return False
    try:
        previous_run_id = int(previous_run_id)
    except (TypeError, ValueError):
        return False
    run = db.get(AutoWorkflowRun, previous_run_id)
    if not run or str(run.status or "").lower() not in {"cancelled", "failed"} or run.ticket_id != ticket.id:
        return False
    latest = (
        db.query(AutoWorkflowRun.id)
        .filter(AutoWorkflowRun.ticket_id == ticket.id)
        .order_by(AutoWorkflowRun.id.desc())
        .first()
    )
    if not latest or int(latest[0]) != previous_run_id:
        return False
    lane = db.get(KanbanLane, ticket.lane_id) if ticket.lane_id else None
    board = db.get(KanbanBoard, lane.board_id) if lane else None
    if closed_ticket_execution_error(ticket, lane, board, retrying_closed_run=True):
        return False
    if (
        db.query(AutoWorkflowRun.id)
        .filter(AutoWorkflowRun.ticket_id == ticket.id, AutoWorkflowRun.status.in_(["running", "waiting"]))
        .first()
    ):
        return False
    if (
        db.query(ProjectExecutionSession.id)
        .filter(ProjectExecutionSession.ticket_id == ticket.id, ProjectExecutionSession.completed_at.is_(None))
        .first()
    ):
        return False
    notes = _request_notes(ticket)
    identity = notes.get("dispatch") or {}
    owner = str(identity.get("owner") or "") if isinstance(identity, dict) else ""
    if owner:
        owns_cancelled_run = owner == f"workflow:{previous_run_id}"
        session_match = re.fullmatch(r"session:(\d+)", owner)
        if session_match:
            worker = db.get(ProjectExecutionSession, int(session_match[1]))
            owns_cancelled_run = bool(worker and worker.run_id == previous_run_id)
        if not owns_cancelled_run:
            return False
        notes.pop("dispatch", None)
        ticket.context_notes = json.dumps(notes, ensure_ascii=False)
    ticket.workflow_status = None
    from sqlalchemy.orm.attributes import flag_modified
    # Dispatch bookkeeping must not invalidate the approved ticket's freshness.
    flag_modified(ticket, "modified_date")
    db.flush()
    return True


_START_LANE_NAMES = {"backlog", "to do", "todo", "scoped work", "queue", "queued"}


def is_start_lane_name(name: str | None, board=None) -> bool:
    """True for the lane a reopened ticket returns to before it can be dispatched again."""
    lane_name = str(name or "").strip().lower()
    if lane_name in _START_LANE_NAMES:
        return True
    source = str(getattr(board, "agent_source_lane", "") or "").strip().lower()
    return bool(source and lane_name == source)


def reset_ticket_for_redispatch(ticket, lane, board=None) -> bool:
    """Clear a finished run's dispatch lock when the ticket is moved back to a start lane."""
    if ticket is None or not is_start_lane_name(getattr(lane, "name", None), board):
        return False
    status = str(getattr(ticket, "workflow_status", "") or "").strip().lower()
    notes = _request_notes(ticket)
    had_dispatch = isinstance(notes.get("dispatch"), dict) and bool(notes.get("dispatch"))
    if status not in {"completed", "failed", "cancelled", "canceled", "blocked"} and not had_dispatch:
        return False
    notes.pop("dispatch", None)
    ticket.context_notes = json.dumps(notes, ensure_ascii=False)
    ticket.workflow_status = None
    return True


def closed_ticket_execution_error(ticket, lane, board, *, retrying_closed_run=False) -> str | None:
    from distr.core.kanban.lane_history import is_complete_lane_name
    from distr.core.initiative.approval_notice import CLOSED_LANE_WORDS, CLOSED_WORKFLOW_STATES

    lane_name = str(lane.name or "").lower() if lane else ""
    workflow_status = str(ticket.workflow_status or "").lower()
    if (is_complete_lane_name(lane_name) or any(word in lane_name for word in CLOSED_LANE_WORDS)
            or (board and board.archived)):
        return "The ticket is closed, deprecated or archived."
    if workflow_status in CLOSED_WORKFLOW_STATES and not retrying_closed_run:
        if workflow_status == "archived":
            return "The ticket is closed, deprecated or archived."
        status = "cancelled" if workflow_status == "canceled" else workflow_status
        return f"The previous execution is marked {status}. Review its result before retrying."
    return None


def ticket_execution_precondition_error(db, ticket_id, *, claim=False, dispatch_owner=None,
                                        chat_id=None, turn_id=None, failed_retry=False) -> str | dict | None:
    """Check the request and claim one durable dispatch identity at the execution boundary."""
    if claim and db.get_bind().dialect.name == "sqlite":
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
    ticket = db.get(KanbanTicket, int(ticket_id), with_for_update=claim)
    if ticket is None:
        return "The requested ticket no longer exists."
    if ticket.merged_into_ticket_id:
        return f"Ticket #{ticket.id} was merged into #{ticket.merged_into_ticket_id}."
    lane = db.get(KanbanLane, ticket.lane_id) if ticket.lane_id else None
    board = db.get(KanbanBoard, lane.board_id) if lane else None
    notes = _request_notes(ticket)
    identity = notes.get("dispatch") or {}
    replacing = bool(identity and identity.get("owner") != str(dispatch_owner or ""))
    authorized_retry = replacing and _turn_authorizes_retry(db, ticket, chat_id, turn_id, dispatch_owner)
    workflow_status = str(ticket.workflow_status or "").lower()
    retrying_closed_run = (
        workflow_status in {"failed", "completed", "cancelled", "canceled"} and (authorized_retry or failed_retry)
    )
    closed_error = closed_ticket_execution_error(ticket, lane, board, retrying_closed_run=retrying_closed_run)
    if closed_error:
        return closed_error
    source = ticket_request_source(ticket)
    if not source:
        if not _record_human_ticket_start(db, ticket, chat_id=chat_id, turn_id=turn_id):
            return {"status": "queued", "waiting_for": "owner_go", "ticket_id": int(ticket.id),
                    "message": f"Queued, waiting on the owner's go for ticket #{ticket.id}."}
        source = ticket_request_source(ticket)
        notes = _request_notes(ticket)
    error = (None if source.get("origin") == "ui" and source.get("source_request_quote")
             and str(source.get("source_turn_id", "")).startswith("ui:")
             else request_precondition_error(source.get("source_request_quote"), source.get("source_turn_id")))
    if error:
        return error
    from distr.core.db.projects import Project
    from distr.core.workflow.pmc_contract import is_pmc_project, require_single_execution
    project_id = ticket.linked_project_id or (board.default_project_id if board else None)
    project = db.get(Project, project_id) if project_id else None
    if project and is_pmc_project(project.name, project.folder_location):
        error = require_single_execution(db, ticket, project_id)
        if error:
            return error
    if replacing and not authorized_retry:
        return f"Ticket #{ticket.id} has already been dispatched ({identity.get('key')})."
    if claim and (not identity or replacing):
        if not dispatch_owner:
            return "A dispatch owner is required before execution."
        notes["dispatch"] = {"key": f"pi-write-dispatch-{ticket.id}", "owner": str(dispatch_owner or "")}
        if authorized_retry and workflow_status in {"failed", "blocked", "completed", "cancelled"}:
            ticket.workflow_status = None
        try:
            from distr.core.work_intake.engine_v2 import record_execution_started, sync_ticket_workflow_status

            started = record_execution_started(
                ticket_id=int(ticket.id),
                chat_id=int(chat_id) if chat_id is not None else None,
                dispatch_owner=str(dispatch_owner or ""),
                retry=bool(authorized_retry or failed_retry),
            )
            if started.get("ok"):
                sync_ticket_workflow_status(ticket, state=started.get("state"))
        except Exception:
            pass
        ticket.context_notes = json.dumps(notes, ensure_ascii=False)
        from sqlalchemy.orm.attributes import flag_modified
        flag_modified(ticket, "modified_date")
        db.flush()
    return None
_BATCH_TICKETS_RE = re.compile(
    r"\b(?:create|make|open|add)?\s*(?:separate|individual|multiple)\s+"
    r"(?:tickets|tasks|work items)\s+(?:for|:)\s+(?P<items>.+?)"
    r"(?=(?:\.\s+|\n+)(?:run|execute|start|push|send|put|use|prefer|ask|report|update|then)\b|$)",
    re.I | re.S,
)
_LABELED_BATCH_INTENT_RE = re.compile(
    r"\b(?:create|make|open|add)\s+"
    r"(?:(?:two|three|four|five|six|seven|eight|nine|ten|\d+)\s+)?"
    r"(?:separate|individual|multiple)\s+(?:tickets|tasks|work items)\b",
    re.I,
)
_LABELED_BATCH_ITEM_RE = re.compile(
    r"\b(?:ticket|task|work item)\s+"
    r"(?:one|two|three|four|five|six|seven|eight|nine|ten|\d+)\s*:\s*",
    re.I,
)
_BATCH_CONTROL_SENTENCE_RE = re.compile(
    r"\.\s+(?=(?:"
    r"keep\s+(?:them|these|the\s+(?:tickets|tasks|work items))"
    r"|(?:run|execute|start|push|send|put|use|prefer|report|update)\s+"
    r"(?:them|these|the\s+(?:tickets|tasks|work items|group))"
    r"|do\s+not\s+start\s+(?:ticket|task|work item)"
    r"|return\s+(?:a\s+)?final\s+report\s+for\s+(?:both|all)"
    r")\b)",
    re.I,
)
_SCOPE_STOPWORDS = {"board", "delivery", "house", "project", "ticket", "workflow"}

_UNRESOLVED_REFERENCE_RE = re.compile(
    r"\b(?:"
    r"(?:the|that)\s+(?:thing|stuff|issue|change|work)"
    r"|(?:make|change|fix|repair|patch|update|add\s+to|remove|rename|replace|"
    r"inspect|review|test|validate)\s+(?:it|this|that)\b"
    r"|(?:look\s+at|sort\s+out|deal\s+with|have\s+a\s+look\s+at|take\s+a\s+look\s+at)\s+(?:it|this|that)\b"
    r"|(?:it|this|that)\s+(?:we\s+)?(?:discussed|mentioned|talked\s+about|spoke\s+about)"
    r"|what\s+we\s+(?:discussed|mentioned|talked\s+about|spoke\s+about)"
    r")\b",
    re.I,
)


def _has_unresolved_reference(intake: WorkIntake) -> bool:
    """Detect work commands whose omitted object depends on absent context."""
    if intake.attachments or str(intake.conversation_context or "").strip():
        return False
    return bool(_UNRESOLVED_REFERENCE_RE.search(intake.text))


def _work_clause(value: str) -> str:
    """Return the work-bearing clause, ignoring a short 'Label:' prefix.

    Incoming and thread titles often put a project or test label before the
    request. Routing must still see 'Please rename…' after that colon.
    """
    clean = re.sub(r"\s+", " ", str(value or "")).strip()
    match = re.match(r"^[^\n:]{1,60}:\s+(.+)$", clean)
    return match.group(1).strip() if match else clean


def _is_lightweight_project_change(value: str) -> bool:
    """Conservatively identify an atomic change that does not need a full loop."""
    clean = _work_clause(value)
    # Atomic requests often include the target, desired value, and acceptance
    # hint in one sentence. A 14-word ceiling routed ordinary one-line edits
    # into the full seven-step Development workflow. Multi-step/risky intent is
    # screened below, so keep a modest single-clause allowance instead.
    if not clean or len(clean.split()) > 24 or "\n" in str(value or ""):
        return False
    # A literal/named "test command" is documentation or configuration data,
    # not a request to design and execute a test campaign. Keep actual testing,
    # test coverage, and validation requests on the full development workflow.
    risk_text = re.sub(r"\btest\s+command\b", "command", clean, flags=re.I)
    risk_text = re.sub(r"`[^`]*`", "", risk_text)
    if re.search(
        r"\b(?:and then|after that|multiple|across|audit|investigate|test|validate|"
        r"refactor|redesign|build|implement|migrate|integrate|bug|error|failing)\b",
        risk_text,
        re.I,
    ):
        return False
    return bool(re.match(
        r"^(?:please\s+|can\s+you\s+|could\s+you\s+|would\s+you\s+)?"
        r"(?:make|change|update|add|remove|rename|replace)\b",
        clean,
        re.I,
    ))


def _ticket_about(description: str, *, limit: int = 220) -> str:
    """One plain sentence describing what the ticket is about.

    Extracted from the ticket description so the arrival message says what the
    work is, instead of just echoing the title.
    """
    text = re.sub(r"\s+", " ", str(description or "")).strip()
    if not text:
        return ""
    # Drop transport scaffolding and attachment lists that are not prose.
    text = re.split(r"\bAttachments:\b", text, maxsplit=1, flags=re.IGNORECASE)[0].strip()
    if not text:
        return ""
    sentence = re.split(r"(?<=[.!?])\s+", text, maxsplit=1)[0].strip()
    if len(sentence) > limit:
        sentence = sentence[:limit].rsplit(" ", 1)[0].rstrip() + "..."
    # Lowercase the first letter unless it opens with a proper noun/initialism.
    if sentence and sentence[0].isupper() and not sentence.split()[0].isupper():
        sentence = sentence[0].lower() + sentence[1:]
    return sentence.rstrip(".")


def _clean_title(value: str) -> str:
    value = re.sub(
        r"^\s*(?:please\s+)?(?:run|execute|start|push|send)\s+"
        r"(?:(?:this|it|the\s+request|the\s+ticket)\s+)"
        r"(?:through|into|to)\s+(?:the\s+)?(?:workflow|loop)\s*"
        r"(?:as\s+(?:a\s+)?)?[:\-]?\s*",
        "",
        str(value or ""),
        flags=re.I,
    )
    clean = re.sub(r"^\s*(please\s+)?(create|make|add|open|log|raise|run|execute|start|push|send)\s+(a\s+)?(new\s+)?(ticket|task|work item)?\s*[:\-]?\s*", "", value, flags=re.I)
    clean = re.sub(r"\s+", " ", clean).strip(" .:-")
    first = re.split(r"(?<=[.!?])\s+|\n", clean, maxsplit=1)[0].strip()
    return (first or "New work request")[:160]


def _scope_tokens(value: str) -> set[str]:
    return {
        token
        for token in re.findall(r"[a-z0-9]+", str(value or "").lower())
        if len(token) >= 4 and token not in _SCOPE_STOPWORDS
    }


_NUMBER_WORDS = {"one": "1", "two": "2", "three": "3", "four": "4", "five": "5",
                 "six": "6", "seven": "7", "eight": "8", "nine": "9", "ten": "10"}


def _name_words(value: str) -> list[str]:
    return [_NUMBER_WORDS.get(word, word) for word in re.findall(r"[a-z0-9]+", str(value or "").lower())]


def _named_projects(text: str, projects: list) -> list:
    """Projects the text names, best match only. More than one result means ambiguous.

    Spoken names are matched too: "Mobile App" names MobileApp, "mail shot" names
    MailShot, and "old fieldops" prefers "FieldOps (Old)" over "FieldOps".
    """
    words = _name_words(text)
    grams = {"".join(words[i:i + n]) for n in range(1, 5) for i in range(len(words) - n + 1)}
    full, partial = [], []
    for row in projects:
        name = _name_words(getattr(row, "name", ""))
        if not name:
            continue
        joined = "".join(name)
        if joined in grams or set(name) <= set(words):
            full.append((len(name), row))
        elif len(joined) > 6 and any(
            len(g) >= 6 and g not in _GENERIC_PARTIAL_WORDS and joined.startswith(g)
            for g in grams
        ):
            partial.append(row)
    if full:
        best = max(size for size, _row in full)
        return [row for size, row in full if size == best]
    return partial


def projects_named_in(text: str) -> list[tuple[int, str]]:
    """(id, name) of the project(s) a message names, for routing guards outside intake."""
    with get_session() as session:
        projects = session.query(Project).filter(Project.deleted_at.is_(None)).all()
        return [(int(row.id), str(row.name)) for row in _named_projects(text, projects)]


def _explicit_batch_ticket_items(value: str) -> list[str]:
    """Extract a short, explicitly requested ticket list without guessing."""
    text = str(value or "")
    # Natural channel requests often spell out substantial tickets as
    # ``Ticket one: ... Ticket two: ...``.  This is stronger evidence than a
    # comma-separated noun list and must not be collapsed into one umbrella
    # ticket merely because a count appears before "separate tickets".
    if _LABELED_BATCH_INTENT_RE.search(text):
        labels = list(_LABELED_BATCH_ITEM_RE.finditer(text))
        if 2 <= len(labels) <= 20:
            labeled_items: list[str] = []
            for index, label in enumerate(labels):
                end = labels[index + 1].start() if index + 1 < len(labels) else len(text)
                raw_item = text[label.end():end].strip()
                control = _BATCH_CONTROL_SENTENCE_RE.search(raw_item)
                if control:
                    raw_item = raw_item[:control.start() + 1]
                clean = raw_item.strip(" .:'\"“”")
                if not clean or len(clean.split()) > 80:
                    return []
                labeled_items.append(clean)
            return labeled_items

    match = _BATCH_TICKETS_RE.search(text)
    if not match:
        return []
    raw = match.group("items").strip().strip('"“”')
    # Prefer explicit punctuation as the list boundary. Splitting every
    # occurrence of "and" turns one compound task ("run tests and report")
    # into two bogus tickets. Bare "A and B" remains supported only when the
    # request did not provide commas or semicolons.
    if ";" in raw:
        parts = re.split(r"\s*;\s*", raw)
    elif "," in raw:
        parts = re.split(r"\s*,\s*", raw)
    else:
        parts = re.split(r"\s+\band\b\s+", raw, flags=re.I)
    items: list[str] = []
    for part in parts:
        clean = re.sub(r"^and\s+", "", part.strip(), flags=re.I)
        clean = re.sub(r"^(?:the|a|an)\s+", "", clean, flags=re.I)
        clean = clean.strip(" .:'\"“”")
        if not clean or len(clean.split()) > 18:
            return []
        items.append(clean)
    return items if 2 <= len(items) <= 20 else []


class OrchestratorIntakeService:
    def classify(self, intake: WorkIntake) -> WorkIntakeDecision:
        value = intake.text.strip()
        if not value and not intake.attachments:
            return WorkIntakeDecision(WorkIntakeAction.ASK_MISSING_INFO, "No request text or attachment was supplied", response_text="What would you like DecisionsAI to do?")
        if re.fullmatch(r"(?:yes|yeah|yep|sure|okay|ok|no|nope)[.!]?", value, re.IGNORECASE):
            return WorkIntakeDecision(
                WorkIntakeAction.ANSWER_DIRECTLY,
                "Short confirmation requires the active conversation context",
            )
        if _NOT_A_REQUEST_RE.search(value) and not _has_strong_work_signal(value):
            return WorkIntakeDecision(
                WorkIntakeAction.ANSWER_DIRECTLY,
                "Text explicitly disclaims a request; keep it conversational",
            )
        try:
            from distr.core.workflow.actionability import classify_actionability

            gate = classify_actionability(
                value,
                surface=str(getattr(intake.source, "value", intake.source) or "intake"),
                project_id=(intake.metadata or {}).get("project_id"),
            )
        except Exception:
            gate = {}
        if gate.get("kind") == "remark" and not _has_strong_work_signal(value):
            return WorkIntakeDecision(
                WorkIntakeAction.ANSWER_DIRECTLY,
                "Acknowledgement or thanks; keep it conversational",
            )
        if gate.get("kind") == "status" and not (
            _EXECUTE_RE.search(value) or _TICKET_RE.search(value)
            or _UPDATE_RE.search(value) or _STEER_RE.search(value)
        ):
            return WorkIntakeDecision(
                WorkIntakeAction.ANSWER_DIRECTLY,
                "Status or progress question; keep it conversational",
            )
        if (
            _NON_PROJECT_RE.search(value)
            and not _EXECUTE_RE.search(value)
            and not _TICKET_RE.search(value)
            and not _UPDATE_RE.search(value)
            and not _STEER_RE.search(value)
        ):
            return WorkIntakeDecision(
                WorkIntakeAction.ANSWER_DIRECTLY,
                "Explicit non-project or open-ended request; keep it conversational",
            )
        if (
            _HYPOTHETICAL_RE.search(value)
            and not _has_strong_work_signal(value)
            and not _EXECUTE_RE.search(value)
            and not _TICKET_RE.search(value)
        ):
            return WorkIntakeDecision(
                WorkIntakeAction.ANSWER_DIRECTLY,
                "Hypothetical/offer phrasing is conversation, not a task",
            )
        steer = _STEER_RE.search(value)
        if steer:
            return WorkIntakeDecision(WorkIntakeAction.STEER_RUN, "Explicit workflow-run control command", diagnostics={"run_id": int(steer.group(3)), "command": steer.group(1).lower()})
        development_chat_id = (intake.metadata or {}).get("development_chat_id")
        development_message = value
        remote_match = _DEVELOPMENT_THREAD_RE.match(value)
        if remote_match:
            development_chat_id = int(remote_match.group(1))
            development_message = remote_match.group(2).strip()
        if development_chat_id:
            return WorkIntakeDecision(
                WorkIntakeAction.WORKFLOW_INTERACTION,
                "Instruction targets a durable Development thread",
                diagnostics={"development_chat_id": int(development_chat_id), "message": development_message},
            )
        update = _UPDATE_RE.search(value)
        if update:
            return WorkIntakeDecision(WorkIntakeAction.UPDATE_TICKET, "Explicit ticket update command", diagnostics={"ticket_id": int(update.group(3))})
        existing_start = _START_TICKET_RE.fullmatch(value)
        if existing_start and re.fullmatch(r"(?:ticket|task)\s*#?\d+[.!]?", existing_start.group(1), re.I):
            return WorkIntakeDecision(
                WorkIntakeAction.ANSWER_DIRECTLY,
                "Existing ticket start belongs to the agent and its stored human-turn execution gate",
            )
        if _EXECUTE_RE.search(value):
            return WorkIntakeDecision(WorkIntakeAction.RUN_WORKFLOW, "Explicit request to execute work through a workflow")
        ticket_request = _TICKET_RE.search(value)
        if ticket_request and not _has_work_intent(value[:ticket_request.start()]):
            return WorkIntakeDecision(WorkIntakeAction.CREATE_TICKET, "Explicit request to create a durable work item")
        project_scope = bool(
            str(intake.project_hint or "").strip()
            or (intake.metadata or {}).get("project_id")
            or (intake.metadata or {}).get("active_project_id")
            or (intake.metadata or {}).get("project_name")
        )
        # Short conversational confirmations ("do it", "go ahead", "send it", "yes")
        # or image generation/editing requests ("Please fix my image", "re-render that")
        # with no project scope belong to the active conversational agent, never to
        # the software-project work-intake / ticket router.
        if not project_scope:
            if re.fullmatch(
                r"(?:do\s+it|go\s+ahead|go\s+for\s+it|send\s+it|render\s+it|make\s+it|proceed|yes(?:\s+please)?|yep|yeah|sure|ok(?:ay)?|sounds?\s+good|looks?\s+good)[.!?]*",
                value.strip(),
                re.I,
            ):
                return WorkIntakeDecision(
                    WorkIntakeAction.ANSWER_DIRECTLY,
                    "Short conversational confirmation with no project scope; leave to the conversational agent",
                )
            try:
                from distr.core.agent.tool_intents import forced_tool_names_for_text
                if "image_generator" in forced_tool_names_for_text(value):
                    return WorkIntakeDecision(
                        WorkIntakeAction.ANSWER_DIRECTLY,
                        "Image generation/editing request with no project scope; route to conversational agent",
                    )
            except Exception:
                pass
            if re.search(
                r"\b(?:image|photo|picture|render|re-render|rerender|illustration|artwork|poster)\b",
                value,
                re.I,
            ) and not _ENGINEERING_WORK_RE.search(value):
                return WorkIntakeDecision(
                    WorkIntakeAction.ANSWER_DIRECTLY,
                    "Visual/image request with no project scope; route to conversational agent",
                )
        casual = bool(_CASUAL_CHAT_RE.search(value))
        work_intent = _has_work_intent(value)
        # "Run the <desktop action>" is a saved desktop action, not project work.
        # "Run this through the workflow" is caught earlier by _EXECUTE_RE.
        if not project_scope and _DESKTOP_RUN_RE.search(value):
            return WorkIntakeDecision(
                WorkIntakeAction.ANSWER_DIRECTLY,
                "Named desktop action/automation run; leave to the desktop agent",
            )
        # A project association supplies scope, not intent. Never turn a lone
        # verb such as "fix" into permission to create a ticket and execute
        # against that project; ask for the missing object/outcome first.
        if len(value.split()) < 2 and work_intent and not intake.attachments:
            return WorkIntakeDecision(
                WorkIntakeAction.ASK_MISSING_INFO,
                "Request is too short to route safely",
                confidence=0.8,
                response_text="What specifically should I change, and what result should I verify?",
            )
        if project_scope and work_intent and not casual and _has_unresolved_reference(intake):
            return WorkIntakeDecision(
                WorkIntakeAction.ASK_MISSING_INFO,
                "The request refers to prior context that was not supplied",
                confidence=0.9,
                response_text=(
                    "What specifically should I change in this project, and what result should I verify?"
                ),
            )
        if (
            _PROSE_WRITE_RE.search(value)
            and not _ENGINEERING_WORK_RE.search(value)
            and not _WORK_INTENT_ANY_RE.search(value)
            and not _PROJECT_WORK_OBJECT_RE.search(value)
        ):
            return WorkIntakeDecision(
                WorkIntakeAction.ANSWER_DIRECTLY,
                "Open-ended prose write-up request; keep it conversational",
            )
        if gate.get("kind") == "work_candidate" and gate.get("needs_clarification") and not intake.attachments:
            return WorkIntakeDecision(
                WorkIntakeAction.ASK_MISSING_INFO,
                "Vague work request; ask for a concrete outcome before creating work",
                confidence=0.6,
                response_text=str(gate.get("reply") or "What specifically should I change, and what result should I verify?"),
            )
        structured_plan = (
            "\n" in value
            and ("- [ ]" in value or "acceptance" in value.lower() or value.count("\n") >= 2)
        )
        if gate.get("kind") == "work_execute" and work_intent and not casual and structured_plan:
            try:
                from distr.core.workflow.readiness import evaluate_readiness, readiness_gate_enabled
                from distr.core.workflow.work_item import compile_work_item

                if readiness_gate_enabled():
                    candidate_item = compile_work_item(
                        goal=value,
                        source=str(getattr(intake.source, "value", intake.source) or "intake"),
                        project_id=(intake.metadata or {}).get("project_id"),
                    )
                    readiness = evaluate_readiness(candidate_item)
                    if readiness.get("action") != "dispatch":
                        return WorkIntakeDecision(
                            WorkIntakeAction.ASK_MISSING_INFO,
                            f"Readiness gate: {', '.join(readiness.get('missing') or ['clarification'])}",
                            confidence=0.7,
                            response_text=str(readiness.get("question") or "What specifically should I change, and what result should I verify?"),
                            diagnostics={"readiness": readiness},
                        )
            except Exception:
                pass
        if project_scope and work_intent and not casual:
            if _is_lightweight_project_change(value):
                return WorkIntakeDecision(
                    WorkIntakeAction.CREATE_TICKET,
                    "Atomic project change; create a trackable ticket and execute it with the lightweight project worker",
                    diagnostics={
                        "routing_shape": "lightweight_project_work",
                        "project_scoped": True,
                        "execute_lightweight": True,
                    },
                )
            return WorkIntakeDecision(
                WorkIntakeAction.RUN_WORKFLOW,
                "Project-scoped work request; create a trackable ticket and execute it through the linked workflow",
                diagnostics={"routing_shape": "project_work", "project_scoped": True},
            )
        # Chat / oracle / voice front door: actionable work intent without an
        # explicit "create ticket" phrase still becomes durable work via intake.
        # Keep casual chat, general write-ups, and non-project questions with the conversational agent.
        has_work_anchor = bool(
            _ENGINEERING_WORK_RE.search(value)
            or _WORK_INTENT_ANY_RE.search(value)
            or _PROJECT_WORK_OBJECT_RE.search(value)
            or _has_high_confidence_project_name(value)
        )
        if not casual and work_intent and has_work_anchor and not _has_unresolved_reference(intake):
            if _is_lightweight_project_change(value):
                return WorkIntakeDecision(
                    WorkIntakeAction.CREATE_TICKET,
                    "Work-intent request; create a trackable ticket and execute it with the lightweight project worker",
                    diagnostics={
                        "routing_shape": "work_intent_lightweight",
                        "project_scoped": False,
                        "execute_lightweight": True,
                        "work_intent": True,
                    },
                )
            return WorkIntakeDecision(
                WorkIntakeAction.RUN_WORKFLOW,
                "Work-intent request; create a trackable ticket and execute it through the linked workflow",
                diagnostics={
                    "routing_shape": "work_intent",
                    "project_scoped": False,
                    "work_intent": True,
                },
            )
        return WorkIntakeDecision(WorkIntakeAction.ANSWER_DIRECTLY, "Conversational or non-explicit request; preserve normal agent behaviour")

    def ingest(self, intake: WorkIntake, *, execute: bool = True) -> WorkIntakeDecision:
        from distr.core.work_intake.conversation import (
            attach_conversation_context,
            clear_pending_request,
            remember_pending_request,
            resume_text_for_confirmation,
        )

        attach_conversation_context(intake)
        resumed = resume_text_for_confirmation(intake)
        classify_intake = intake
        if resumed:
            classify_intake = WorkIntake(
                source=intake.source,
                user_text=resumed,
                transcript="",
                attachments=list(intake.attachments),
                source_user_id=intake.source_user_id,
                source_thread_id=intake.source_thread_id,
                source_message_id=intake.source_message_id,
                project_hint=intake.project_hint,
                board_hint=intake.board_hint,
                workflow_hint=intake.workflow_hint,
                conversation_context=intake.conversation_context or resumed,
                metadata=dict(intake.metadata or {}),
            )
        decision = self.classify(classify_intake)
        if not execute or decision.action == WorkIntakeAction.ANSWER_DIRECTLY:
            self._log_decision(intake, decision)
            return decision
        started = time.monotonic()
        try:
            batch_items = (
                _explicit_batch_ticket_items(intake.text)
                if decision.action in {WorkIntakeAction.CREATE_TICKET, WorkIntakeAction.RUN_WORKFLOW}
                else []
            )
            if batch_items:
                self._ingest_ticket_batch(intake, decision, batch_items)
            elif decision.action in {
                WorkIntakeAction.CREATE_TICKET,
                WorkIntakeAction.RUN_WORKFLOW,
            } and self._should_stage_whatsapp_intake_approval(intake, decision):
                self._stage_whatsapp_intake_approval(intake, decision)
            elif decision.action == WorkIntakeAction.CREATE_TICKET:
                self._create_ticket(intake, decision)
                if (
                    decision.status != "duplicate"
                    and decision.diagnostics.get("execute_lightweight")
                ):
                    # Small ad-hoc still uses the board/Development workflow when
                    # one is linked so human_checkpoints (Telegram pre-work
                    # approve) fires. Fall back to direct CLI only when no
                    # workflow is available or checkpoints are explicitly skipped.
                    skip_checkpoints = bool(
                        (intake.metadata or {}).get("skip_human_checkpoints")
                    )
                    if decision.workflow_id and not skip_checkpoints:
                        decision.diagnostics["approval_via_workflow"] = True
                        self._start_workflow(intake, decision)
                    else:
                        self._start_lightweight_execution(intake, decision)
            elif decision.action == WorkIntakeAction.RUN_WORKFLOW:
                self._create_ticket(intake, decision)
                if decision.status != "duplicate":
                    if decision.workflow_id:
                        self._start_workflow(intake, decision)
                    else:
                        self._start_development_thread(intake, decision)
            elif decision.action == WorkIntakeAction.UPDATE_TICKET:
                self._update_ticket(intake, decision)
            elif decision.action == WorkIntakeAction.STEER_RUN:
                self._steer_run(intake, decision)
            elif decision.action == WorkIntakeAction.WORKFLOW_INTERACTION:
                self._development_command(intake, decision)
            else:
                decision.handled = True
                decision.status = "needs_info"
                if decision.action == WorkIntakeAction.ASK_MISSING_INFO:
                    remember_pending_request(intake, intake.text or intake.conversation_context)
            if decision.action != WorkIntakeAction.ASK_MISSING_INFO:
                clear_pending_request(intake)
            decision.diagnostics["triage_elapsed_ms"] = round((time.monotonic() - started) * 1000, 2)
            try:
                from distr.core.automation_orchestrator import dispatch_matching_channel_automations

                automation_runs = dispatch_matching_channel_automations(
                    source=intake.source.value,
                    message_text=intake.text,
                    source_thread_id=intake.source_thread_id,
                    source_message_id=intake.source_message_id,
                )
                if automation_runs:
                    decision.diagnostics["triggered_automation_count"] = len(automation_runs)
            except Exception:
                logger.debug("Channel automation dispatch failed", exc_info=True)
        except ScopeNeedsInfo as scope:
            logger.info(
                "Orchestrator scope needs info uid=%s action=%s: %s",
                intake.intake_uid,
                decision.action.value,
                scope.prompt,
            )
            decision.action = WorkIntakeAction.ASK_MISSING_INFO
            decision.status = "needs_info"
            decision.handled = True
            decision.response_text = scope.prompt
            decision.diagnostics["scope_needs_info"] = True
            remember_pending_request(intake, intake.text or intake.conversation_context)
        except Exception as exc:
            logger.exception("Orchestrator request failed uid=%s action=%s", intake.intake_uid, decision.action.value)
            decision.status = "failed"
            decision.handled = True
            decision.response_text = f"I could not route the request: {exc}"
            decision.diagnostics["error"] = str(exc)
        self._log_decision(intake, decision)
        return decision

    def _start_development_thread(self, intake: WorkIntake, decision: WorkIntakeDecision) -> None:
        """No workflow is linked: run the ticket in its own Development thread, as proposals do."""
        from distr.core.workflow.development_harness import dispatch_development_prompt
        from distr.core.workflow.development_threads import ensure_development_thread

        with get_session() as session:
            ticket = session.get(KanbanTicket, int(decision.ticket_id))
            lane = session.get(KanbanLane, int(ticket.lane_id))
            title, lane_name = str(ticket.title or ""), str(lane.name if lane else "")
        prompt = intake.text.strip()
        chat_id = ensure_development_thread(
            title=title[:120] or "Telegram request", starting_question=prompt,
            project_id=decision.project_id, ticket_id=int(decision.ticket_id),
            source_type=intake.source.value, source_ref=intake.intake_uid,
            board_key=f"decisions:{decision.board_id}", board_provider="local",
            board_ticket_key=str(decision.ticket_id), board_ticket_title=title, board_ticket_lane=lane_name,
        )
        execution = dispatch_development_prompt(
            int(chat_id), prompt, routing_assessment={"source": intake.source.value}, dispatch_async=True,
        )
        if execution.get("started") is False or execution.get("status") in {"failed", "cancelled", "blocked"}:
            raise ValueError(execution.get("error") or execution.get("message") or "The work could not be started.")
        decision.diagnostics["development_chat_id"] = int(chat_id)
        decision.response_text = decision.response_text.replace(
            "I'll get started on it and tell you how it goes.",
            f"Started in Development thread #{int(chat_id)}. I'll tell you how it goes.",
        )

    def _start_lightweight_execution(
        self,
        intake: WorkIntake,
        decision: WorkIntakeDecision,
    ) -> None:
        """Execute one atomic ticket through the normal tracked CLI lifecycle."""
        if not decision.ticket_id:
            raise ValueError("Lightweight execution requires a created ticket")

        def execute() -> dict[str, Any]:
            from distr.core.initiative.action_handlers import run_project_cli_tasks

            return run_project_cli_tasks({
                "ticket_ids": [int(decision.ticket_id)],
                "project_id": decision.project_id,
            })

        synchronous = bool(
            (intake.metadata or {}).get("qualification_sync_execution", False)
        )
        if synchronous:
            outcome = execute()
            rows = outcome.get("results") if isinstance(outcome.get("results"), list) else []
            first = rows[0] if rows and isinstance(rows[0], dict) else {}
            ticket_lane = ""
            try:
                with get_session() as session:
                    ticket = session.query(KanbanTicket).filter(
                        KanbanTicket.id == int(decision.ticket_id)
                    ).first()
                    ticket_lane = str(
                        getattr(getattr(ticket, "lane", None), "name", "") or ""
                    )
            except Exception:
                logger.debug("Could not inspect lightweight ticket lifecycle", exc_info=True)
            decision.diagnostics.update({
                "execution_completed": bool(outcome.get("success")),
                "execution_session_id": first.get("execution_session_id"),
                "execution_backend": first.get("backend_id") or first.get("engine"),
                "terminal_report_observed": bool(
                    str(first.get("output") or first.get("error") or "").strip()
                ),
                "ticket_lane": ticket_lane,
                "lifecycle_correct": bool(
                    outcome.get("success") and ticket_lane.strip().lower() in {"qa", "quality assurance"}
                ),
            })
            decision.status = "completed" if outcome.get("success") else "failed"
            decision.response_text = str(outcome.get("message") or "").strip()
            if not outcome.get("success"):
                raise RuntimeError(decision.response_text or "Lightweight project execution failed")
            return

        threading.Thread(
            target=self._run_lightweight_execution_background,
            args=(int(decision.ticket_id), decision.project_id),
            daemon=True,
            name=f"DecisionsLightweightTicket-{int(decision.ticket_id)}",
        ).start()
        decision.status = "execution_started"
        decision.response_text = (
            f"Created ticket #{decision.ticket_id} and started the project change directly, "
            "without a full workflow, because this looks like a small, single change. "
            "I’ll move it to QA when the checks pass."
        )

    @staticmethod
    def _run_lightweight_execution_background(
        ticket_id: int,
        project_id: int | None,
    ) -> None:
        try:
            from distr.core.initiative.action_handlers import run_project_cli_tasks

            run_project_cli_tasks({
                "ticket_ids": [int(ticket_id)],
                "project_id": project_id,
            })
        except Exception:
            logger.exception("Lightweight ticket execution failed ticket_id=%s", ticket_id)

    def _ingest_ticket_batch(
        self,
        intake: WorkIntake,
        decision: WorkIntakeDecision,
        items: list[str],
    ) -> None:
        """Create an explicit ticket plan and run it as one ordered group."""
        ticket_ids: list[int] = []
        workflow_run_ids: list[int] = []
        duplicate_ticket_ids: list[int] = []
        group_ticket_items: list[dict[str, int | None]] = []
        first: WorkIntakeDecision | None = None
        for index, item in enumerate(items, start=1):
            child_metadata = dict(intake.metadata or {})
            child_metadata.update({
                "batch_index": index,
                "batch_count": len(items),
                "ticket_title": item,
                # The inbound request and the executable ticket are separate
                # concepts.  The channel/message identifiers below preserve the
                # source trace; repeating the whole request in every ticket makes
                # each worker re-plan the batch and bloats every model handoff.
                "ticket_description": item,
            })
            child = replace(
                intake,
                source_message_id=(
                    f"{intake.source_message_id}::item:{index}"
                    if intake.source_message_id
                    else ""
                ),
                metadata=child_metadata,
                intake_uid=f"{intake.intake_uid}:{index}",
            )
            item_decision = WorkIntakeDecision(decision.action, decision.reason)
            self._create_ticket(child, item_decision)
            if first is None:
                first = item_decision
            if item_decision.ticket_id is not None:
                ticket_ids.append(int(item_decision.ticket_id))
            if item_decision.status == "duplicate":
                if item_decision.ticket_id is not None:
                    duplicate_ticket_ids.append(int(item_decision.ticket_id))
                continue
            if (
                decision.action == WorkIntakeAction.RUN_WORKFLOW
                and item_decision.ticket_id is not None
            ):
                group_ticket_items.append({
                    "ticket_id": int(item_decision.ticket_id),
                    "board_id": (
                        int(item_decision.board_id)
                        if item_decision.board_id is not None
                        else None
                    ),
                })

        if first is None:
            raise ValueError("No ticket items were supplied")
        decision.ticket_id = first.ticket_id
        decision.board_id = first.board_id
        decision.project_id = first.project_id
        decision.workflow_id = first.workflow_id
        group_result: dict[str, Any] = {}
        if decision.action == WorkIntakeAction.RUN_WORKFLOW and group_ticket_items:
            if not decision.workflow_id:
                raise ScopeNeedsInfo(
                    "The selected board has no workflow linked. "
                    "Which project or board should run these tickets?"
                )
            from distr.core.workflow.dispatcher import start_workflow_ticket_group

            group_result = start_workflow_ticket_group(
                int(decision.workflow_id),
                group_ticket_items,
                run_metadata=self._workflow_intake_metadata(intake, decision),
                dispatch_async=True,
            )
            if group_result.get("error") or not group_result.get("success"):
                raise RuntimeError(
                    str(
                        group_result.get("error")
                        or group_result.get("errors")
                        or "Ticket group did not start"
                    )
                )
            workflow_run_ids = [
                int(row["run_id"])
                for row in group_result.get("started") or []
                if isinstance(row, dict) and row.get("run_id") is not None
            ]
        decision.workflow_run_id = workflow_run_ids[0] if workflow_run_ids else None
        decision.handled = True
        decision.diagnostics.update({
            "batch_count": len(items),
            "ticket_ids": ticket_ids,
            "workflow_run_ids": workflow_run_ids,
            "duplicate_ticket_ids": duplicate_ticket_ids,
            "ticket_group_id": group_result.get("group_id"),
            "ticket_group_mode": group_result.get("mode"),
            "ticket_group_queued_count": int(group_result.get("queued_count") or 0),
        })
        ticket_refs = ", ".join(f"#{ticket_id}" for ticket_id in ticket_ids)
        if workflow_run_ids:
            decision.status = "workflow_started"
            decision.response_text = (
                f"Created an ordered group of {len(ticket_ids)} tickets and started the first workflow run. "
                f"The remaining {int(group_result.get('queued_count') or 0)} will follow in sequence."
            )
        elif len(duplicate_ticket_ids) == len(items):
            decision.status = "duplicate"
            decision.response_text = f"Tickets {ticket_refs} were already created from this message."
        else:
            decision.status = "ticket_created"
            decision.response_text = f"Created tickets {ticket_refs}."

    def _resolve_scope(
        self,
        intake: WorkIntake,
        *,
        require_workflow: bool = False,
    ) -> tuple[KanbanBoard, KanbanLane, Project | None, AutoWorkflow | None]:
        with get_session() as session:
            from distr.core.project_routing import infer_ticket_project
            metadata = intake.metadata or {}
            source_chat = metadata.get("chat_id") or metadata.get("source_chat_id")
            routing = infer_ticket_project(session, intake.text,
                explicit=intake.project_hint or metadata.get("linked_project_id") or metadata.get("project_name") or metadata.get("project_id"),
                repo_path=metadata.get("repo_path"), source_chat_id=source_chat,
                current_project_id=metadata.get("active_project_id"))
            metadata["project_routing"] = routing
            intake.metadata = metadata
            project = session.get(Project, routing["project_id"]) if routing["project_id"] else None
            channel = intake.source.value == "telegram"
            explicit_scope = (intake.board_hint or intake.project_hint or metadata.get("active_project_id")
                              or metadata.get("linked_project_id") or metadata.get("project_id") or metadata.get("project_name"))
            if channel and routing["project_id"] is not None and routing["low_confidence"] and not explicit_scope:
                named = _named_projects(intake.text, session.query(Project).filter(Project.deleted_at.is_(None)).all())
                options = ", ".join(project.name for project in named)
                raise ScopeNeedsInfo("Which project is this for? I didn't want to guess."
                                     + (f" Options: {options}." if options else " Please name the project."))

            board = None
            hint = str(intake.board_hint or metadata.get("linked_board_id") or "").strip()
            if hint.isdigit():
                board = session.query(KanbanBoard).filter(KanbanBoard.id == int(hint)).first()
            elif hint:
                board = session.query(KanbanBoard).filter(KanbanBoard.name.ilike(f"%{hint}%"), KanbanBoard.archived.is_(False)).first()
            if board is None and project is not None:
                if getattr(project, "kanban_board_id", None):
                    board = session.query(KanbanBoard).filter(
                        KanbanBoard.id == int(project.kanban_board_id),
                        KanbanBoard.archived.is_(False),
                    ).first()
                if board is None:
                    board = session.query(KanbanBoard).filter(
                        KanbanBoard.default_project_id == project.id,
                        KanbanBoard.archived.is_(False),
                    ).first()
            workflow_hint = str(intake.workflow_hint or "").strip()
            hinted_workflow = None
            if workflow_hint.isdigit():
                hinted_workflow = session.query(AutoWorkflow).filter(AutoWorkflow.id == int(workflow_hint)).first()
            elif workflow_hint:
                hinted_workflow = session.query(AutoWorkflow).filter(AutoWorkflow.name.ilike(f"%{workflow_hint}%")).first()
            if board is None and project is not None:
                # A project may outlive a deleted/recreated board. Never place
                # its work on whichever unrelated board happens to be active.
                # Repair the project control surface with the standard delivery
                # lanes and the canonical Development workflow when available.
                from sqlalchemy import func
                from distr.core.kanban.lifecycle import ensure_delivery_lanes

                # Never name a workflow here by looking it up by name: that would
                # attach the retired Development pipeline. Weight-class routing
                # supplies the workflow at ticket level, so leave the default
                # unset unless the caller explicitly hinted one.
                max_position = session.query(func.max(KanbanBoard.position)).scalar()
                board = KanbanBoard(
                    name=f"{project.name} Delivery",
                    default_project_id=int(project.id),
                    default_workflow_id=(
                        int(hinted_workflow.id) if hinted_workflow is not None else None
                    ),
                    position=int(max_position or 0) + 1,
                    in_use=False,
                    archived=False,
                )
                session.add(board)
                session.flush()
                ensure_delivery_lanes(session, int(board.id))
                project.kanban_board_id = int(board.id)
                session.flush()
            if board is None and hinted_workflow is not None:
                matching_boards = session.query(KanbanBoard).filter(
                    KanbanBoard.default_workflow_id == hinted_workflow.id,
                    KanbanBoard.archived.is_(False),
                ).all()
                if len(matching_boards) == 1:
                    board = matching_boards[0]
            if board is None:
                query = session.query(KanbanBoard).filter(KanbanBoard.archived.is_(False))
                candidates = query.order_by(KanbanBoard.position, KanbanBoard.id).all()
                if require_workflow:
                    # Prefer a board that already names a workflow, but no longer
                    # require it: a missing default is supplied by weight-class
                    # routing below instead of blocking the ticket.
                    candidates = [row for row in candidates if row.default_workflow_id] or candidates
                active = [row for row in candidates if row.default_project_id == routing["project_id"]] if not channel else []
                if len(active) == 1:
                    board = active[0]
                elif len(candidates) == 1:
                    board = candidates[0]
                elif candidates and channel:
                    raise ScopeNeedsInfo(
                        "Which project is this for? I didn't want to guess. "
                        "Say it again with the project name, for example Storefront or MobileApp."
                    )
                elif candidates:
                    # Never silently drop work on the first board by position.
                    # That is how work for one project landed on another.
                    names = ", ".join(row.name for row in candidates[:6])
                    raise ScopeNeedsInfo(
                        "I couldn't tell which project or board this belongs to, "
                        f"so I didn't guess. Which should I use? Options: {names}."
                    )
            if board is None:
                if project is not None:
                    raise ScopeNeedsInfo(
                        f"I couldn't find a usable ticket board for {project.name}. "
                        "Which board should this go to?"
                    )
                raise ScopeNeedsInfo(
                    "I couldn't tell which project or board this belongs to. "
                    "Which project should I use?"
                )
            lanes = session.query(KanbanLane).filter(KanbanLane.board_id == board.id).order_by(KanbanLane.position, KanbanLane.id).all()
            if not lanes:
                raise ValueError(f"Board '{board.name}' has no lanes")
            preferred = str(getattr(board, "agent_source_lane", "") or "").lower()
            lane = next((row for row in lanes if preferred and row.name.lower() == preferred), lanes[0])
            if project is None and board.default_project_id:
                project = session.query(Project).filter(Project.deleted_at.is_(None), Project.id == int(board.default_project_id)).first()
            workflow = hinted_workflow
            if workflow is None and board.default_workflow_id:
                candidate = (
                    session.query(AutoWorkflow)
                    .filter(AutoWorkflow.id == int(board.default_workflow_id))
                    .first()
                )
                # A retired workflow used as the board default must not capture
                # new work; fall through to weight-class routing instead.
                if candidate is not None and str(candidate.status or "").lower() != "archived":
                    workflow = candidate
            if workflow is None:
                # Route by weight class instead of demanding a board default that
                # may be missing or pointing at the retired Development pipeline.
                from distr.core.workflow.phases import (
                    classify,
                    find_class_workflow_id_in_session,
                )

                ticket_text = f"{intake.text or ''}\n\n{intake.requested_outcome or ''}".strip()
                class_key = classify(ticket_text, has_repo_target=project is not None)
                routed_id = find_class_workflow_id_in_session(
                    session, class_key
                ) or find_class_workflow_id_in_session(session, "standard")
                if routed_id:
                    workflow = (
                        session.query(AutoWorkflow)
                        .filter(AutoWorkflow.id == int(routed_id))
                        .first()
                    )
            if require_workflow and workflow is None and not channel and project is None:
                # Known projects use the existing Development-thread fallback;
                # a missing workflow does not make their board unknown.
                alternatives = (
                    session.query(KanbanBoard)
                    .filter(
                        KanbanBoard.archived.is_(False),
                        KanbanBoard.default_workflow_id.is_not(None),
                        KanbanBoard.id != board.id,
                    )
                    .order_by(KanbanBoard.position, KanbanBoard.id)
                    .all()
                )
                if len(alternatives) == 1:
                    prompt = (
                        f"{board.name} has no workflow linked, so I can't run this there. "
                        f"Should I run it on {alternatives[0].name} instead, or name the project to use?"
                    )
                else:
                    prompt = (
                        f"{board.name} has no workflow linked, so I can't run this there. "
                        "Which project or board should run it?"
                    )
                raise ScopeNeedsInfo(prompt)
            session.expunge(board)
            session.expunge(lane)
            if project:
                session.expunge(project)
            if workflow:
                session.expunge(workflow)
            return board, lane, project, workflow

    def _create_ticket(self, intake: WorkIntake, decision: WorkIntakeDecision) -> None:
        source_turn_id = intake.metadata.get("source_turn_id") or intake.source_message_id
        error = request_precondition_error(intake.text, source_turn_id)
        if error:
            raise ScopeNeedsInfo(error)
        board, lane, project, workflow = self._resolve_scope(
            intake,
            require_workflow=decision.action == WorkIntakeAction.RUN_WORKFLOW,
        )
        with get_session() as session:
            if intake.source_message_id:
                existing = session.query(KanbanTicket).filter(
                    KanbanTicket.source_provider == intake.source.value,
                    KanbanTicket.source_external_id == intake.source_message_id,
                ).first()
                if existing:
                    existing_lane = session.query(KanbanLane).filter(
                        KanbanLane.id == existing.lane_id,
                    ).first()
                    decision.ticket_id = existing.id
                    decision.board_id = existing_lane.board_id if existing_lane else board.id
                    decision.project_id = existing.linked_project_id
                    decision.workflow_id = existing.linked_workflow_id
                    decision.handled = True
                    decision.status = "duplicate"
                    decision.response_text = f"Ticket #{existing.id} was already created from this message."
                    return
            maximum = session.query(KanbanTicket).filter(KanbanTicket.lane_id == lane.id).order_by(KanbanTicket.position.desc()).first()
            value = str(
                intake.metadata.get("ticket_title")
                or intake.text
                or intake.requested_outcome
            )
            attachment_lines = []
            for attachment in intake.attachments:
                location = attachment.path or attachment.url or attachment.name
                if location:
                    label = attachment.kind or "file"
                    mime = f" ({attachment.mime_type})" if attachment.mime_type else ""
                    attachment_lines.append(f"- {label}: {location}{mime}")
            description = str(intake.metadata.get("ticket_description") or value)
            if attachment_lines:
                description = f"{description}\n\nAttachments:\n" + "\n".join(attachment_lines)
            ticket = KanbanTicket(
                lane_id=lane.id,
                title=_clean_title(value),
                description=description,
                priority="high" if intake.urgency in {"urgent", "high", "critical"} else "medium",
                complexity=resolve_ticket_complexity(_clean_title(value), value),
                position=(int(maximum.position) + 1) if maximum else 0,
                linked_workflow_id=workflow.id if workflow else board.default_workflow_id,
                linked_project_id=project.id if project else board.default_project_id,
                source_provider=intake.source.value,
                source_external_id=intake.source_message_id or None,
                source_thread_id=intake.source_thread_id or None,
                source_contact=intake.source_user_id or None,
                source_label=intake.source.value.replace("_", " ").title(),
            )
            session.add(ticket)
            record_ticket_request(ticket, intake.text, source_turn_id)
            session.flush()
            decision.ticket_id = ticket.id
            decision.board_id = board.id
            decision.project_id = ticket.linked_project_id
            decision.diagnostics["project_routing"] = (intake.metadata or {}).get("project_routing", {})
            decision.workflow_id = ticket.linked_workflow_id
        try:
            from distr.core.orchestrator import emit_channel_intake_event

            emit_channel_intake_event(
                channel=intake.source.value,
                ticket_id=int(decision.ticket_id),
                board_id=decision.board_id,
                workflow_id=decision.workflow_id,
                project_id=decision.project_id,
                summary=f"{intake.source.value.title()} created ticket #{decision.ticket_id}: {_clean_title(value)}",
                payload={"request_uid": intake.intake_uid, "attachment_count": len(intake.attachments)},
            )
        except Exception:
            logger.debug("Could not record channel intake event", exc_info=True)
        if str(getattr(intake.source, "value", intake.source) or "").lower() == "whatsapp":
            try:
                self._record_whatsapp_lifecycle(intake, decision)
            except Exception:
                logger.debug("Could not persist WhatsApp work lifecycle from intake", exc_info=True)
        elif intake.source.value in {"gmail", "mailshot"}:
            try:
                from distr.core.kanban.jira_work_lifecycle import record_ticket_created

                meta = dict(intake.metadata or {})
                email_provider = str(meta.get("email_provider") or intake.source.value).strip().lower()
                record_ticket_created(
                    ticket_id=int(decision.ticket_id),
                    board_id=int(decision.board_id) if decision.board_id is not None else None,
                    project_id=int(decision.project_id) if decision.project_id is not None else None,
                    issue_key="",
                    outbound_channel=("mailshot_email" if email_provider == "mailshot" else "email"),
                    outbound_target=str(intake.source_message_id or ""),
                    client_contact=str(meta.get("email_sender") or intake.source_user_id or ""),
                )
            except Exception:
                logger.debug("Could not persist email work lifecycle from intake", exc_info=True)
        decision.handled = True
        decision.status = "ticket_created"
        # Lead with the work, not the plumbing: what came in, what it is about,
        # and what happens next. No workflow or policy talk on arrival.
        ticket_title = _clean_title(value)
        decision.response_text = f"Ticket #{decision.ticket_id} has come in: {ticket_title}"
        about = _ticket_about(description)
        if about:
            decision.response_text += f"\n\n{about[0].upper()}{about[1:]}."
        decision.response_text += "\n\nI'll get started on it and tell you how it goes."
        routing = decision.diagnostics.get("project_routing") or {}
        if routing.get("flagged"):
            decision.response_text += "\n" + routing["warning"]

    @staticmethod
    def _should_stage_whatsapp_intake_approval(
        intake: WorkIntake,
        decision: WorkIntakeDecision,
    ) -> bool:
        """True when WA create/run must wait for Telegram yes/no/add → readiness."""
        if str(getattr(intake.source, "value", intake.source) or "").lower() != "whatsapp":
            return False
        meta = dict(intake.metadata or {})
        if meta.get("intake_approval_confirmed"):
            return False
        if decision.status == "duplicate":
            return False
        try:
            from distr.core.kanban.whatsapp_intake_approval import whatsapp_intake_approval_enabled

            return bool(whatsapp_intake_approval_enabled())
        except Exception:
            return False

    def _stage_whatsapp_intake_approval(
        self,
        intake: WorkIntake,
        decision: WorkIntakeDecision,
    ) -> None:
        """Stage classified WA work for Telegram Yes/No/Add before creating a ticket."""
        from distr.core.kanban.whatsapp_intake_approval import (
            notify_telegram_approval,
            stage_whatsapp_intake,
        )

        pending = stage_whatsapp_intake(
            intake_payload=intake.to_dict(),
            classified_action=decision.action.value,
            classified_reason=decision.reason,
            draft_text=intake.text,
        )
        notified = False
        try:
            notified = bool(notify_telegram_approval(pending))
        except Exception:
            logger.debug("WhatsApp intake Telegram notify failed", exc_info=True)
        prior_action = decision.action.value
        decision.action = WorkIntakeAction.REQUEST_APPROVAL
        decision.handled = True
        decision.status = "pending_approval"
        decision.response_text = (
            "WhatsApp work is waiting on Telegram: Yes / No / Add. "
            "Say ready, build it, or create ticket when the draft looks right."
        )
        decision.diagnostics.update({
            "whatsapp_intake_token": pending.get("token"),
            "telegram_notified": notified,
            "readiness_phrases": ["ready", "build it", "create ticket", "yes", "go ahead"],
            "prior_action": prior_action,
        })

    @staticmethod
    def _record_whatsapp_lifecycle(intake: WorkIntake, decision: WorkIntakeDecision) -> None:
        """Link WA-sourced WorkIntake tickets into the reply-review lifecycle."""
        if not decision.ticket_id:
            return
        from distr.core.kanban.whatsapp_work_lifecycle import record_ticket_created

        meta = dict(intake.metadata or {})
        source_jid = str(meta.get("jid") or intake.source_thread_id or "").strip()
        source_phone = str(
            meta.get("jid_phone")
            or meta.get("phone")
            or intake.source_user_id
            or ""
        ).strip()
        if not source_phone and source_jid:
            source_phone = source_jid.split("@", 1)[0]
        message_ids: list[int] = []
        for key in ("message_ids", "whatsapp_message_ids", "source_message_ids"):
            raw = meta.get(key)
            if isinstance(raw, (list, tuple)):
                message_ids.extend(int(v) for v in raw if str(v).isdigit())
        if not message_ids and str(intake.source_message_id or "").isdigit():
            message_ids.append(int(intake.source_message_id))
        record_ticket_created(
            ticket_id=int(decision.ticket_id),
            board_id=int(decision.board_id) if decision.board_id is not None else None,
            project_id=int(decision.project_id) if decision.project_id is not None else None,
            source_jid=source_jid,
            source_phone=source_phone,
            source_contact=str(intake.source_user_id or meta.get("contact_name") or "").strip(),
            message_ids=message_ids,
        )

    def _start_workflow(
        self, intake: WorkIntake, decision: WorkIntakeDecision, *, inbox_launch_ref: str = "",
    ) -> None:
        if not decision.ticket_id or not decision.workflow_id:
            raise ValueError("The selected board has no default workflow")
        # Board/project links can change after their companion workspace was
        # first created. Refresh the small router files at the intake boundary
        # so a worker never follows stale "no linked board/project" context.
        try:
            from distr.core.workspace_memory.lifecycle import hook_ensure_workspace

            if decision.board_id:
                hook_ensure_workspace("boards", int(decision.board_id), force=True, reason="work_intake")
            if decision.project_id:
                hook_ensure_workspace("projects", int(decision.project_id), force=True, reason="work_intake")
        except Exception:
            logger.debug("Could not refresh intake workspace routers", exc_info=True)
        from distr.core.workflow.ticket_dispatch import build_ticket_run_item
        from distr.core.workflow.work_dispatch import dispatch_work_item

        item = build_ticket_run_item(decision.ticket_id, decision.workflow_id)
        metadata = self._workflow_intake_metadata(
            intake,
            decision,
            base=dict(item.get("run_metadata") or {}),
        )
        result = dispatch_work_item(
            workflow_id=int(decision.workflow_id),
            context=str(item.get("context") or f"Ticket: {_clean_title(intake.text)}"),
            board_id=item.get("board_id") or decision.board_id,
            ticket_id=int(decision.ticket_id),
            title=_clean_title(intake.text) or f"Ticket #{decision.ticket_id}",
            project_id=int(decision.project_id) if decision.project_id else None,
            source_type=intake.source.value,
            source_ref=intake.intake_uid,
            run_metadata=metadata,
            dispatch_async=True,
            _session_provider=get_session,
            **({"_inbox_launch_ref": inbox_launch_ref} if inbox_launch_ref else {}),
        )
        if result.get("reason_code") == "ticket_capacity" and result.get("status") == "blocked":
            decision.status = "execution_blocked"
            decision.diagnostics["reason_code"] = "ticket_capacity"
            if result.get("chat_id"):
                decision.diagnostics["development_chat_id"] = int(result["chat_id"])
            decision.response_text = (
                f"Ticket #{decision.ticket_id} is saved. Three tickets are active on this board. "
                "Retry this ticket from the inbox when one finishes."
            )
            return
        if result.get("error"):
            raise RuntimeError(str(result["error"]))
        if not result.get("run_id"):
            raise RuntimeError("The workflow returned no confirmed run.")
        decision.workflow_run_id = int(result.get("run_id")) if result.get("run_id") else None
        decision.status = "workflow_started"
        if result.get("reused_inbox_launch"):
            decision.response_text = f"Workflow run #{decision.workflow_run_id} was already started for this inbox item."
            return
        reason = str(decision.reason or "").strip().rstrip(".")
        decision.response_text = (
            f"Created ticket #{decision.ticket_id} and started workflow run #{decision.workflow_run_id}."
        )
        if reason:
            decision.response_text += (
                f" I used a workflow because this is a larger piece of work: {reason[0].lower()}{reason[1:]}."
            )

    @staticmethod
    def _workflow_intake_metadata(
        intake: WorkIntake,
        decision: WorkIntakeDecision,
        *,
        base: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Return channel-neutral metadata shared by single and grouped work."""
        metadata = dict(base or {})
        from .execution_policy import compile_requested_execution_policy

        requested_execution_policy = compile_requested_execution_policy(intake.text)
        metadata.update({
            "source_type": intake.source.value,
            "request_uid": intake.intake_uid,
            "phase": "planning",
            "intake_action": decision.action.value,
            "intake_reason": decision.reason,
            "intake_confidence": decision.confidence,
            "source_thread_id": intake.source_thread_id or None,
            "source_user_id": intake.source_user_id or None,
            "attachments": [asdict(attachment) for attachment in intake.attachments],
        })
        # Preserve only the narrow qualification correlation fields. Copying
        # arbitrary channel metadata into the durable run would pollute worker
        # context and make benchmark evidence user-controlled.
        qualification_scenario_id = str(
            (intake.metadata or {}).get("qualification_scenario_id") or ""
        ).strip()
        if qualification_scenario_id:
            metadata["qualification_scenario_id"] = qualification_scenario_id
            metadata["qualification_auto_record"] = bool(
                (intake.metadata or {}).get("qualification_auto_record", False)
            )
            injected_failure = str(
                (intake.metadata or {}).get("qualification_injected_failure") or ""
            ).strip()
            if injected_failure:
                metadata["qualification_injected_failure"] = injected_failure
            if qualification_scenario_id == "telegram_control_round_trip":
                metadata["qualification_remote_control_probe"] = bool(
                    (intake.metadata or {}).get("qualification_remote_control_probe", False)
                )
        if requested_execution_policy:
            metadata["requested_execution_policy"] = requested_execution_policy
        if (intake.metadata or {}).get("skip_human_checkpoints"):
            metadata["skip_human_checkpoints"] = True
            metadata["intake_execution_approved"] = True
        return metadata

    def _update_ticket(self, intake: WorkIntake, decision: WorkIntakeDecision) -> None:
        ticket_id = int(decision.diagnostics["ticket_id"])
        with get_session() as session:
            ticket = session.query(KanbanTicket).filter(KanbanTicket.id == ticket_id).first()
            if not ticket:
                raise ValueError(f"Ticket #{ticket_id} was not found")
            note = intake.text.strip()
            ticket.context_notes = "\n\n".join(part for part in (ticket.context_notes or "", note) if part).strip()
            decision.ticket_id = ticket.id
        decision.handled = True
        decision.status = "ticket_updated"
        decision.response_text = f"Updated ticket #{ticket_id}."

    def _steer_run(self, intake: WorkIntake, decision: WorkIntakeDecision) -> None:
        run_id = int(decision.diagnostics["run_id"])
        command = str(decision.diagnostics["command"])
        if command in {"stop", "cancel"}:
            from distr.core.workflow.dispatcher import cancel_run
            ok = bool(cancel_run(run_id, cancel_source="operator"))
        else:
            from distr.core.workflow.service import apply_run_harness_steer
            result = apply_run_harness_steer(run_id, intake.text, source=intake.source.value)
            ok = bool(result.get("success")) if isinstance(result, dict) else bool(result)
        if not ok:
            raise RuntimeError(f"Workflow run #{run_id} did not accept {command}")
        decision.workflow_run_id = run_id
        decision.handled = True
        decision.status = "workflow_interaction"
        if command in {"stop", "cancel"}:
            decision.response_text = f"Understood — I've stopped run #{run_id}."
        else:
            decision.response_text = f"Got it — I've steered run #{run_id} with that."

    def _development_command(self, intake: WorkIntake, decision: WorkIntakeDecision) -> None:
        from distr.core.workflow.development_control import dispatch_command, enqueue_command

        chat_id = int(decision.diagnostics["development_chat_id"])
        message = str(decision.diagnostics.get("message") or intake.text).strip()
        command = enqueue_command(
            chat_id,
            message,
            source=intake.source.value,
            source_ref=intake.source_thread_id or intake.source_message_id,
            metadata={"intake_uid": intake.intake_uid, "source_message_id": intake.source_message_id},
        )
        delivery = dispatch_command(int(command["id"]))
        decision.workflow_id = command.get("workflow_id")
        decision.workflow_run_id = (delivery.get("command") or {}).get("run_id")
        decision.handled = True
        decision.status = "workflow_interaction"
        decision.response_text = (
            f"Development thread #{chat_id} accepted the instruction."
            if delivery.get("dispatched")
            else f"Development thread #{chat_id} queued the instruction and will apply it when the worker is ready."
        )

    @staticmethod
    def _log_decision(intake: WorkIntake, decision: WorkIntakeDecision) -> None:
        logger.info(
            "Orchestrator request uid=%s source=%s action=%s status=%s ticket=%s run=%s",
            intake.intake_uid,
            intake.source.value,
            decision.action.value,
            decision.status,
            decision.ticket_id,
            decision.workflow_run_id,
        )
        try:
            from distr.core.orchestrator import emit_event

            needs_attention = decision.action in {
                WorkIntakeAction.ASK_MISSING_INFO,
                WorkIntakeAction.REQUEST_APPROVAL,
            } or decision.status in {"needs_info", "failed", "execution_blocked"}
            emit_event(
                source=str(intake.source.value or "unknown"),
                event_type="work_intake_decision",
                status=("needs_attention" if needs_attention else decision.status or "triaged"),
                ticket_id=decision.ticket_id,
                board_id=decision.board_id,
                project_id=decision.project_id,
                workflow_id=decision.workflow_id,
                run_id=decision.workflow_run_id,
                summary=(
                    decision.response_text
                    or f"{decision.action.value}: {(intake.text or '')[:180]}"
                ),
                payload={
                    "intake": intake.to_dict(),
                    "decision": decision.to_dict(),
                    "needs_attention": needs_attention,
                },
            )
        except Exception:
            logger.debug("Could not persist work intake decision event", exc_info=True)

    def list_inbox(self, *, limit: int = 40) -> list[dict[str, Any]]:
        """Return recent intake items that still need Mission Control attention."""
        try:
            from distr.core.db import get_session
            from distr.core.db.orchestrator import OrchestratorEvent
            from distr.core.orchestrator import ensure_orchestrator_tables, serialize_event

            ensure_orchestrator_tables()
            with get_session() as session:
                rows = (
                    session.query(OrchestratorEvent)
                    .filter(OrchestratorEvent.event_type == "work_intake_decision")
                    .order_by(OrchestratorEvent.created_at.desc(), OrchestratorEvent.id.desc())
                    .limit(max(1, min(int(limit or 40), 100)))
                    .all()
                )
                events = [serialize_event(row) for row in rows]
        except Exception:
            logger.debug("list_inbox failed", exc_info=True)
            events = []
        inbox: list[dict[str, Any]] = []
        for event in events:
            payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload or "{}") or {}
                except Exception:
                    payload = {}
            decision = payload.get("decision") if isinstance(payload.get("decision"), dict) else {}
            intake = payload.get("intake") if isinstance(payload.get("intake"), dict) else {}
            metadata = intake.get("metadata") if isinstance(intake.get("metadata"), dict) else {}
            status = str(event.get("status") or decision.get("status") or "").strip().lower()
            action = str(decision.get("action") or "").strip().lower()
            needs = bool(payload.get("needs_attention")) or status in {
                "needs_attention",
                "needs_info",
                "failed",
            } or action in {"ask_missing_info", "request_approval"}
            if status in {"resolved", "dismissed", "handled"}:
                continue
            if not needs and action not in {
                "create_ticket",
                "run_workflow",
                "steer_run",
                "update_ticket",
            }:
                continue
            inbox.append({
                "event_id": event.get("id"),
                "created_at": event.get("created_at"),
                "source": intake.get("source") or event.get("source"),
                "source_message_id": intake.get("source_message_id"),
                "source_thread_id": intake.get("source_thread_id"),
                "source_user_id": intake.get("source_user_id"),
                "subject": metadata.get("subject"),
                "text": intake.get("user_text") or intake.get("transcript") or event.get("summary") or "",
                "action": action,
                "status": status or "triaged",
                "response_text": decision.get("response_text") or event.get("summary") or "",
                "ticket_id": decision.get("ticket_id") or event.get("ticket_id"),
                "workflow_run_id": decision.get("workflow_run_id") or event.get("run_id"),
                "workflow_id": decision.get("workflow_id") or event.get("workflow_id"),
                "board_id": decision.get("board_id") or event.get("board_id"),
                "project_id": decision.get("project_id") or event.get("project_id"),
                "intake_uid": intake.get("intake_uid") or "",
                "needs_attention": needs,
            })
        return inbox

    def record_direct_response(
        self,
        *,
        source: str,
        source_thread_id: str,
        response_text: str,
        intake_uid: str = "",
    ) -> bool:
        """Correlate a final conversational answer with its intake decision.

        ``answer_directly`` intentionally leaves execution to the normal chat
        agent.  Persisting this separate event closes that asynchronous loop
        without mutating the append-only decision event or coupling intake to a
        particular model/provider implementation.
        """
        response = str(response_text or "").strip()
        thread_id = str(source_thread_id or "").strip()
        if not response or not thread_id:
            return False
        try:
            from distr.core.db.orchestrator import OrchestratorEvent
            from distr.core.orchestrator import emit_event, ensure_orchestrator_tables

            ensure_orchestrator_tables()
            with get_session() as session:
                rows = (
                    session.query(OrchestratorEvent)
                    .filter(OrchestratorEvent.event_type == "work_intake_decision")
                    .order_by(OrchestratorEvent.id.desc())
                    .limit(100)
                    .all()
                )
                matched: tuple[OrchestratorEvent, dict[str, Any], dict[str, Any]] | None = None
                for row in rows:
                    try:
                        payload = json.loads(row.payload or "{}") or {}
                    except (TypeError, json.JSONDecodeError):
                        continue
                    intake = payload.get("intake") if isinstance(payload.get("intake"), dict) else {}
                    decision = payload.get("decision") if isinstance(payload.get("decision"), dict) else {}
                    if str(intake.get("source") or row.source or "").strip() != str(source or "").strip():
                        continue
                    if str(intake.get("source_thread_id") or "").strip() != thread_id:
                        continue
                    if intake_uid and str(intake.get("intake_uid") or "") != str(intake_uid):
                        continue
                    if str(decision.get("action") or "") != WorkIntakeAction.ANSWER_DIRECTLY.value:
                        continue
                    if str(decision.get("response_text") or "").strip():
                        continue
                    matched = (row, intake, decision)
                    break
                if matched is None:
                    return False
                row, intake, decision = matched
                uid = str(intake.get("intake_uid") or "")
                existing = (
                    session.query(OrchestratorEvent.id)
                    .filter(OrchestratorEvent.event_type == "work_intake_response")
                    .filter(OrchestratorEvent.parent_event_id == int(row.id))
                    .first()
                )
                if existing:
                    return False
                event_context = {
                    "ticket_id": row.ticket_id,
                    "board_id": row.board_id,
                    "project_id": row.project_id,
                    "workflow_id": row.workflow_id,
                    "run_id": row.run_id,
                }
                parent_event_id = int(row.id)
            emit_event(
                source=str(source or "chat"),
                event_type="work_intake_response",
                status="completed",
                parent_event_id=parent_event_id,
                summary=response,
                payload={
                    "intake_uid": uid,
                    "source_message_id": str(intake.get("source_message_id") or ""),
                    "source_thread_id": thread_id,
                    "response_text": response,
                    "decision_action": str(decision.get("action") or ""),
                    "phase": "final",
                },
                **event_context,
            )
            return True
        except Exception:
            logger.debug("Could not correlate direct intake response", exc_info=True)
            return False

    def resolve_inbox_item(
        self,
        event_id: int,
        *,
        action: str,
        message: str = "",
    ) -> dict[str, Any]:
        """Mirror Telegram continue/stop/steer/push actions from Mission Control."""
        from distr.core.db import get_session
        from distr.core.db.orchestrator import OrchestratorEvent
        from distr.core.orchestrator import ensure_orchestrator_tables

        ensure_orchestrator_tables()
        clean_action = str(action or "").strip().lower()
        clean_message = " ".join(str(message or "").split()).strip()
        with get_session() as session:
            row = session.query(OrchestratorEvent).filter(OrchestratorEvent.id == int(event_id)).first()
            if not row:
                return {"success": False, "error": "Inbox item not found"}
            try:
                payload = json.loads(row.payload or "{}") or {}
            except Exception:
                payload = {}
            decision = payload.get("decision") if isinstance(payload.get("decision"), dict) else {}
            intake = payload.get("intake") if isinstance(payload.get("intake"), dict) else {}
            ticket_id = decision.get("ticket_id") or row.ticket_id
            run_id = decision.get("workflow_run_id") or row.run_id
            result: dict[str, Any] = {"success": True, "action": clean_action}

            if clean_action in {"dismiss", "resolve"}:
                row.status = "resolved"
                payload["needs_attention"] = False
                payload["resolved_action"] = clean_action
                row.payload = json.dumps(payload)
                session.commit()
                return result

            if clean_action == "create_ticket":
                child = WorkIntake.from_payload({
                    **intake,
                    "user_text": clean_message or intake.get("user_text") or intake.get("transcript") or "",
                    "source": intake.get("source") or row.source or "web",
                })
                created = self.ingest(child)
                result["decision"] = created.to_dict()
                row.status = "resolved"
                payload["needs_attention"] = False
                payload["resolved_action"] = clean_action
                row.payload = json.dumps(payload)
                session.commit()
                return result

            push_actions = {"push", "run", "push_to_loop"}
            if clean_action in push_actions:
                if row.status == "resolved" and row.run_id and payload.get("resolved_action") in push_actions:
                    result["decision"] = payload.get("push_decision") or {
                        **decision,
                        "action": WorkIntakeAction.RUN_WORKFLOW.value,
                        "status": "workflow_started",
                        "ticket_id": ticket_id,
                        "workflow_run_id": row.run_id,
                        "response_text": f"Workflow run #{row.run_id} was already started for this inbox item.",
                    }
                    return result
                if not ticket_id:
                    return {"success": False, "error": "No ticket available to push into a loop"}
                workflow_id = None
                board_id = None
                project_id = None
                with get_session() as ticket_session:
                    ticket = ticket_session.query(KanbanTicket).filter(KanbanTicket.id == int(ticket_id)).first()
                    if not ticket:
                        return {"success": False, "error": f"Ticket #{ticket_id} was not found"}
                    workflow_id = ticket.linked_workflow_id
                    project_id = ticket.linked_project_id
                    if ticket.lane_id:
                        lane = ticket_session.query(KanbanLane).filter(KanbanLane.id == int(ticket.lane_id)).first()
                        board_id = getattr(lane, "board_id", None) if lane else None
                if not workflow_id:
                    return {"success": False, "error": "Ticket has no linked workflow"}
                push_decision = WorkIntakeDecision(
                    WorkIntakeAction.RUN_WORKFLOW,
                    "Mission Control push to Loop",
                    ticket_id=int(ticket_id),
                    board_id=int(board_id) if board_id else None,
                    workflow_id=int(workflow_id),
                    project_id=int(project_id) if project_id else None,
                )
                child = WorkIntake.from_payload({
                    **intake,
                    "user_text": clean_message or intake.get("user_text") or f"Push ticket #{ticket_id} into the workflow",
                    "source": intake.get("source") or row.source or "web",
                })
                self._start_workflow(child, push_decision, inbox_launch_ref=row.event_uid)
                result["decision"] = push_decision.to_dict()
                if not push_decision.workflow_run_id:
                    return {**result, "success": False, "error": push_decision.response_text}
                row.run_id = push_decision.workflow_run_id
                row.status = "resolved"
                payload["needs_attention"] = False
                payload["resolved_action"] = clean_action
                payload["push_decision"] = result["decision"]
                row.payload = json.dumps(payload)
                session.commit()
                return result

            if clean_action in {"stop", "cancel"} and run_id:
                from distr.core.workflow.dispatcher import cancel_run

                result["cancelled"] = bool(cancel_run(int(run_id), cancel_source="operator"))
                row.status = "resolved"
                payload["needs_attention"] = False
                payload["resolved_action"] = clean_action
                row.payload = json.dumps(payload)
                session.commit()
                return result

            if clean_action in {"continue", "resume"} and run_id:
                from distr.core.workflow.dispatcher import continue_waiting_step

                result["continue"] = continue_waiting_step(int(run_id), clean_message)
                row.status = "resolved"
                payload["needs_attention"] = False
                payload["resolved_action"] = clean_action
                row.payload = json.dumps(payload)
                session.commit()
                return result

            if clean_action == "steer" and run_id:
                from distr.core.workflow.service import apply_run_harness_steer

                if not clean_message:
                    return {"success": False, "error": "Steer requires a message"}
                result["steer"] = apply_run_harness_steer(int(run_id), clean_message, source="mission_control")
                row.status = "resolved"
                payload["needs_attention"] = False
                payload["resolved_action"] = clean_action
                row.payload = json.dumps(payload)
                session.commit()
                return result

            return {"success": False, "error": f"Unsupported inbox action: {clean_action}"}


_service: OrchestratorIntakeService | None = None


def get_work_intake_service() -> OrchestratorIntakeService:
    global _service
    if _service is None:
        _service = OrchestratorIntakeService()
    return _service
