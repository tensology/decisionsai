"""Human briefing and checkpoint gates before and between ticket workflow steps."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Literal

from distr.core.db import get_session
from distr.core.db.kanban import KanbanTicket
from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun, AutoWorkflowStep

logger = logging.getLogger(__name__)

HumanWorkflowAction = Literal["confirm", "continue", "steer", "stop", "unclear"]


def saved_review_prompt(run_data: dict[str, Any]) -> str:
    """Return the saved briefing or step review for the current checkpoint."""
    kind = run_data.get("waiting_kind")
    if kind not in ("run_briefing", "step_review"):
        return ""
    prompt = run_data.get(f"{kind}_text")
    if not isinstance(prompt, str):
        return ""
    from distr.core.chat_turns import redact_text

    return redact_text(prompt, limit=3000)


_STOP_RE = re.compile(
    r"\b("
    r"stop|cancel|abort|hold off|don't run|do not run|not now|pause the run|"
    r"leave it|forget it|never mind|nevermind"
    r")\b",
    re.IGNORECASE,
)
_CONTINUE_RE = re.compile(
    r"^(?:"
    r"yes(?:\s*,\s*go ahead)?|yep|yeah|ok(?:ay)?|sure|go(?: ahead)?|proceed|continue|start|"
    r"sounds good|looks good|that(?:'s| is) fine|good to go|do it|"
    r"let(?:'s| us) go|approved?|confirm(?:ed)?"
    r")(?:[.!?,;\s]|$)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class RunBriefingContext:
    run_id: int
    workflow_id: int
    workflow_name: str
    ticket_id: int | None
    ticket_title: str
    ticket_summary: str
    project_name: str
    loop_goal: str
    loop_exit: str
    first_step_name: str
    first_step_instruction: str
    step_count: int
    step_outline: str
    steering_notes: str = ""


def _strip_html(text: str) -> str:
    return re.sub(r"<[^>]+>", " ", text or "")


def _one_line(text: str, *, limit: int = 220) -> str:
    clean = re.sub(r"\s+", " ", _strip_html(text or "")).strip()
    if len(clean) > limit:
        return clean[: limit - 3].rstrip() + "..."
    return clean


def _ticket_summary(ticket: KanbanTicket | None) -> str:
    if not ticket:
        return ""
    desc = _one_line(ticket.description or "", limit=320)
    if desc:
        return desc
    return _one_line(ticket.title or "", limit=120)


def gather_run_briefing_context(run_id: int) -> RunBriefingContext | None:
    with get_session() as db:
        run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
        if not run:
            return None
        wf = db.query(AutoWorkflow).filter(AutoWorkflow.id == int(run.workflow_id)).first()
        if not wf:
            return None
        try:
            run_data = json.loads(run.run_data or "{}") or {}
        except Exception:
            run_data = {}
        loop_contract = run_data.get("loop_contract") or {}
        if not loop_contract and wf.workflow_input:
            try:
                loop_contract = json.loads(wf.workflow_input or "{}") or {}
            except Exception:
                loop_contract = {}

        ticket = None
        if run.ticket_id:
            ticket = db.query(KanbanTicket).filter(KanbanTicket.id == int(run.ticket_id)).first()
        ticket_title = (run_data.get("ticket_title") or (ticket.title if ticket else "") or "").strip()
        if not ticket_title and ticket:
            ticket_title = (ticket.title or "").strip()

        steps = sorted(wf.steps or [], key=lambda s: int(s.position or 0))
        first_step = steps[0] if steps else None
        outline_bits: list[str] = []
        for idx, step in enumerate(steps[:6], start=1):
            name = (step.name or f"Step {idx}").strip()
            outline_bits.append(f"{idx}. {name}")
        if len(steps) > 6:
            outline_bits.append(f"...and {len(steps) - 6} more checks")

        steering = (run_data.get("run_briefing_steering") or "").strip()
        return RunBriefingContext(
            run_id=int(run.id),
            workflow_id=int(run.workflow_id),
            workflow_name=(wf.name or "Workflow").strip(),
            ticket_id=int(run.ticket_id) if run.ticket_id else None,
            ticket_title=ticket_title or "Untitled ticket",
            ticket_summary=_ticket_summary(ticket),
            project_name=str(run_data.get("project_name") or "").strip(),
            loop_goal=str(loop_contract.get("goal") or wf.description or "").strip(),
            loop_exit=str(loop_contract.get("exit_when") or "").strip(),
            first_step_name=(first_step.name if first_step else "Step 1").strip(),
            first_step_instruction=_one_line(first_step.instruction if first_step else "", limit=180),
            step_count=len(steps),
            step_outline="; ".join(outline_bits),
            steering_notes=steering,
        )


def build_run_briefing_message(ctx: RunBriefingContext) -> str:
    """Plain-English pre-run briefing — one decision with context."""
    from distr.core.workflow.approval_decision import (
        approval_loop_diagnostics,
        build_run_briefing_decision,
        format_approval_decision_text,
    )

    try:
        with get_session() as db:
            run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(ctx.run_id)).first()
            if run:
                run_data = json.loads(run.run_data or "{}") or {}
                loop_msg = approval_loop_diagnostics(run_data, waiting_kind="run_briefing")
                if loop_msg:
                    return loop_msg
    except Exception:
        pass

    decision = build_run_briefing_decision(ctx)
    return format_approval_decision_text(decision)


def build_step_review_message(
    *,
    run_id: int | None = None,
    ticket_title: str,
    step_name: str,
    step_index: int | None,
    passed: bool,
    result_summary: str,
    next_step_name: str = "",
) -> str:
    from distr.core.workflow.approval_decision import (
        approval_loop_diagnostics,
        build_step_review_decision,
        format_approval_decision_text,
    )

    if run_id is not None:
        try:
            with get_session() as db:
                run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
                if run and run.run_data:
                    run_data = json.loads(run.run_data or "{}") or {}
                    loop_msg = approval_loop_diagnostics(run_data, waiting_kind="step_review")
                    if loop_msg:
                        return loop_msg
        except Exception:
            pass

    summary = _one_line(result_summary, limit=200)
    try:
        if run_id is not None:
            with get_session() as db:
                run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
                if run and run.run_data:
                    run_data = json.loads(run.run_data or "{}") or {}
                    latest = run_data.get("latest_step_report") or {}
                    fields = latest.get("fields") if isinstance(latest.get("fields"), dict) else {}
                    harness_summary = _one_line(str(fields.get("summary") or ""), limit=180)
                    if harness_summary and harness_summary not in (summary or ""):
                        summary = f"{summary} Harness reported: {harness_summary}".strip()
    except Exception:
        pass

    decision = build_step_review_decision(
        ticket_title=ticket_title,
        step_name=step_name,
        step_index=step_index,
        passed=passed,
        result_summary=summary,
        next_step_name=next_step_name,
    )
    return format_approval_decision_text(decision)


def classify_human_workflow_response(
    text: str,
    *,
    waiting_kind: str = "",
) -> HumanWorkflowAction:
    """Interpret natural language as confirm/continue, steer, or stop."""
    clean = re.sub(r"\s+", " ", (text or "").strip())
    if not clean:
        kind = (waiting_kind or "").strip().lower()
        return "confirm" if kind == "run_briefing" else "continue"
    if _STOP_RE.search(clean):
        return "stop"
    if re.search(r"\b(safe option|do the safe|recommended path)\b", clean, re.IGNORECASE):
        return "confirm" if (waiting_kind or "").strip().lower() == "run_briefing" else "continue"
    if re.search(r"\b(approve|sign off|sign-off)\b", clean, re.IGNORECASE) and len(clean) < 60:
        return "continue"
    if _CONTINUE_RE.match(clean) and len(clean) < 80:
        return "confirm" if (waiting_kind or "").strip().lower() == "run_briefing" else "continue"
    if len(clean) < 12 and _CONTINUE_RE.search(clean):
        return "confirm" if (waiting_kind or "").strip().lower() == "run_briefing" else "continue"
    return "steer"


def _setting_enabled(key: str, default: bool = True) -> bool:
    try:
        from distr.core.settings import load_settings_from_db

        value = (load_settings_from_db() or {}).get(key, default)
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return default if value is None else bool(value)
    except Exception:
        return default


def routine_checkpoint_skip_enabled() -> bool:
    """Owner setting: skip human checkpoints on routine low-risk workflows (default ON)."""
    return _setting_enabled("workflow_routine_skip_checkpoints", True)


_ASK_ME_RE = re.compile(
    r"(?i)\b(?:"
    r"ask\s+me|ask\s+before|check\s+with\s+me|"
    r"wait\s+for\s+(?:me|my|your|approval|confirmation|the\s+owner|sign[\s-]?off)|"
    r"confirm\s+(?:with|before)|get\s+approval|requires?\s+approval|"
    r"approval\s+required|approval\s+before|need\s+(?:my|your|owner)\s+approval|clarify|"
    r"do\s+not\s+start|don't\s+start|hold\s+off|let\s+me\s+review|manual\s+approval"
    r")\b"
)
_ROUTINE_CLASSES = {"light", "standard"}
_NON_ROUTINE_CLASSES = {"heavy", "critical"}


def _step_value(step: Any, key: str, default: Any = None) -> Any:
    if isinstance(step, dict):
        return step.get(key, default)
    return getattr(step, key, default)


def routine_low_risk_workflow(
    *,
    risk_text: str = "",
    workflow_text: str = "",
    steps: Any = (),
    requested_policy: dict[str, Any] | None = None,
    ticket_complexity: str = "",
    workflow_weight: str = "",
) -> bool:
    """True when a workflow run is routine low-risk and may skip checkpoints.

    Heavy/critical classes, explicit approval policy, any step that asks a human
    question (``wait_for_continue``) or explicit "ask me/confirm/clarify" wording
    stay non-routine so the checkpoint still fires.
    """
    if str(ticket_complexity or "").strip().lower() in _NON_ROUTINE_CLASSES:
        return False
    if str(workflow_weight or "").strip().lower() in _NON_ROUTINE_CLASSES:
        return False
    policy = requested_policy if isinstance(requested_policy, dict) else {}
    if policy.get("approval_before_roles"):
        return False
    pieces = [str(risk_text or ""), str(workflow_text or "")]
    for step in steps or ():
        if bool(_step_value(step, "wait_for_continue", False)):
            return False
        pieces.extend(
            str(_step_value(step, key, "") or "")
            for key in ("name", "description", "instruction")
        )
    if _ASK_ME_RE.search("\n".join(pieces)):
        return False
    try:
        from distr.core.workflow.phases import classify

        class_key = classify(str(risk_text or ""), has_repo_target=True)
    except Exception:
        class_key = "standard"
    return class_key in _ROUTINE_CLASSES


def human_checkpoint_enabled(run_data: dict[str, Any] | None) -> bool:
    data = run_data if isinstance(run_data, dict) else {}
    if data.get("skip_human_checkpoints"):
        return False
    settings = data.get("run_settings") if isinstance(data.get("run_settings"), dict) else {}
    if settings.get("human_checkpoints") is False:
        return False
    if data.get("routine_low_risk") is True:
        mode = str(data.get("thread_permission_mode") or "").strip().lower()
        if mode == "careful":
            skip_routine = False
        elif mode == "trusted":
            skip_routine = True
        else:
            skip_routine = routine_checkpoint_skip_enabled()
        if skip_routine:
            return False
    # Default ON for all work (Development + ad-hoc). Explicit False / skip still disables.
    if "human_checkpoints" not in settings:
        return True
    return bool(settings.get("human_checkpoints"))


def enter_run_briefing_wait(run_id: int, first_step_id: int, *, expected_checkpoint: dict | None = None) -> str:
    """Pause a new ticket run for human confirmation before step 1."""
    ctx = gather_run_briefing_context(run_id)
    if not ctx:
        return ""
    message = build_run_briefing_message(ctx)
    from distr.core.workflow.approval_decision import (
        build_run_briefing_decision,
        format_approval_decision_voice,
        increment_checkpoint_counter,
    )

    decision = build_run_briefing_decision(ctx)
    voice = format_approval_decision_voice(decision)
    with get_session() as db:
        from distr.core.workflow.interactions import guard_workflow_checkpoint
        guard_workflow_checkpoint(db,run_id,expected_checkpoint)
        run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
        if not run:
            return ""
        try:
            run_data = json.loads(run.run_data or "{}") or {}
        except Exception:
            run_data = {}
        run_data = increment_checkpoint_counter(run_data, gate="run_briefing")
        run_data["approval_decision"] = decision.to_dict()
        run.status = "waiting"
        run.current_step_id = int(first_step_id)
        run_data["waiting_kind"] = "run_briefing"
        run_data["run_briefing_text"] = message
        run_data["pending_first_step_id"] = int(first_step_id)
        run.run_data = json.dumps(run_data)
        if run.ticket_id:
            ticket = db.query(KanbanTicket).filter(KanbanTicket.id == int(run.ticket_id)).first()
            if ticket is not None:
                ticket.workflow_status = "waiting"
        db.commit()
    try:
        from distr.core.kanban.ticket_workflow_engagement import notify_ticket_workflow_progress

        notify_ticket_workflow_progress(
            run_id=run_id,
            body=message,
            voice_body=voice,
            state_fingerprint=f"run_briefing:{run_id}",
            step_id=first_step_id,
            priority="high",
            requires_response=True,
        )
    except Exception:
        logger.debug("run briefing notification failed", exc_info=True)
    return message


def enter_step_review_wait(
    *,
    run_id: int,
    step_id: int,
    passed: bool,
    result_text: str,
    next_step_id: int,
    next_step_name: str,
) -> str:
    """Pause after a step completes and before the next step dispatches."""
    ctx = gather_run_briefing_context(run_id)
    ticket_title = ctx.ticket_title if ctx else ""
    with get_session() as db:
        step = db.query(AutoWorkflowStep).filter(AutoWorkflowStep.id == int(step_id)).first()
        run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
        if not step or not run:
            return ""
        step_index = int(step.position or 0) + 1
        message = build_step_review_message(
            run_id=run_id,
            ticket_title=ticket_title,
            step_name=(step.name or "").strip(),
            step_index=step_index,
            passed=passed,
            result_summary=result_text,
            next_step_name=next_step_name,
        )
        from distr.core.workflow.approval_decision import (
            build_step_review_decision,
            format_approval_decision_voice,
            increment_checkpoint_counter,
        )

        summary = _one_line(result_text, limit=200)
        decision = build_step_review_decision(
            ticket_title=ticket_title,
            step_name=(step.name or "").strip(),
            step_index=step_index,
            passed=passed,
            result_summary=summary,
            next_step_name=next_step_name,
        )
        voice = format_approval_decision_voice(decision)
        try:
            run_data = json.loads(run.run_data or "{}") or {}
        except Exception:
            run_data = {}
        run_data = increment_checkpoint_counter(run_data, gate="step_review")
        run_data["approval_decision"] = decision.to_dict()
        run.status = "waiting"
        run.current_step_id = int(step_id)
        step.status = "waiting"
        if run.ticket_id:
            ticket = db.query(KanbanTicket).filter(KanbanTicket.id == int(run.ticket_id)).first()
            if ticket is not None and not passed:
                ticket.workflow_status = "waiting"
        run_data["waiting_kind"] = "step_review"
        run_data["step_review_text"] = message
        run_data["step_review_passed"] = bool(passed)
        run_data["step_review_result"] = (result_text or "")[:4000]
        run_data["pending_next_step_id"] = int(next_step_id)
        run_data.pop("pending_first_step_id", None)
        run.run_data = json.dumps(run_data)
        if passed and run.ticket_id:
            # Finished work waiting on the owner's review sits in QA, not In Progress.
            try:
                from distr.core.kanban.lifecycle import move_ticket_to_delivery_lane

                move_ticket_to_delivery_lane(db, int(run.ticket_id), "QA")
            except ValueError:
                pass
        db.commit()
    try:
        from distr.core.kanban.ticket_workflow_engagement import notify_ticket_workflow_progress

        notify_ticket_workflow_progress(
            run_id=run_id,
            body=message,
            voice_body=voice,
            state_fingerprint=f"step_review:{run_id}:{step_id}",
            step_id=step_id,
            priority="normal" if passed else "high",
            requires_response=True,
        )
    except Exception:
        logger.debug("step review notification failed", exc_info=True)
    return message


_NON_ROUTINE_STEP_REVIEW_RE = re.compile(
    r"(?i)\b(?:"
    r"deploy(?:ing|ment)?\s+to\s+prod(?:uction)?|"
    r"push(?:ing)?\s+to\s+prod(?:uction)?|"
    r"production\s+(?:deploy|release|migration|delete|drop|reset)|"
    r"force[\s-]push|drop\s+(?:table|database)|rm\s+-rf|"
    r"merge\s+conflict|worktree\s+conflict|3-way\s+apply\s+conflict|"
    r"destructive\s+action"
    r")\b"
)

_STOPPING_WAIT_KINDS = frozenset({
    "worker_needs_input",
    "control_interrupt",
    "pre_execution_approval",
    "provider_preflight",
    "conflict",
    "run_briefing",
})


def _is_internal_correction_step(next_step: Any) -> bool:
    """Return True when next_step is the workflow's built-in defect-correction step."""
    if next_step is None:
        return False
    cfg = getattr(next_step, "config", None)
    if isinstance(cfg, str):
        try:
            cfg = json.loads(cfg or "{}") or {}
        except Exception:
            cfg = {}
    if isinstance(cfg, dict):
        role = str(cfg.get("step_role") or "").strip().lower()
        if role in {"correct", "correction", "fix_defects"}:
            return True
    name = str(getattr(next_step, "name", "") or "").strip().lower()
    return name.startswith(("correct defect", "fix defect", "correct validation"))


def _is_routine_step_review(
    *,
    passed: bool,
    run_data: dict[str, Any],
    completed_step: Any,
    next_step: Any,
    result_text: str,
) -> bool:
    """Return True when a routine step transition can safely proceed without nagging the user.

    Auto-continues both:
    - routine passing steps, and
    - routine internal review -> defect-correction bounces (when consecutive
      failures are below the human-escalation threshold of 2).
    Never auto-continues destructive/production steps, conflicts, explicit
    approval/wait steps, or non-correction transitions after a failure.
    """
    if not passed:
        if not _is_internal_correction_step(next_step):
            return False
        if int(run_data.get("consecutive_step_failures") or 0) >= 2:
            return False
    waiting_kind = str(run_data.get("waiting_kind") or "").strip().lower()
    if waiting_kind in _STOPPING_WAIT_KINDS:
        return False
    if str(run_data.get("worktree_status") or "").strip().lower() == "conflict":
        return False
    if run_data.get("protected_scope_conflicts") or run_data.get("control_interrupt"):
        return False
    if bool(getattr(completed_step, "wait_for_continue", False)) or bool(getattr(completed_step, "require_approval", False)):
        return False
    if bool(getattr(next_step, "wait_for_continue", False)) or bool(getattr(next_step, "require_approval", False)):
        return False
    next_cfg = getattr(next_step, "config", None)
    if isinstance(next_cfg, str):
        try:
            next_cfg = json.loads(next_cfg or "{}") or {}
        except Exception:
            next_cfg = {}
    if isinstance(next_cfg, dict) and isinstance(next_cfg.get("live_action"), dict):
        live_kind = str(next_cfg["live_action"].get("kind") or next_cfg["live_action"].get("environment") or "").lower()
        if any(tok in live_kind for tok in ("prod", "delete", "destroy", "drop")):
            return False
    probe_text = "\n".join([
        str(getattr(next_step, "name", "") or ""),
        str(getattr(next_step, "description", "") or ""),
        str(getattr(next_step, "instruction", "") or ""),
        str(result_text or "")[:2000],
    ])
    if _NON_ROUTINE_STEP_REVIEW_RE.search(probe_text):
        return False
    return True


def maybe_pause_before_next_step(
    *,
    run_id: int,
    completed_step_id: int,
    passed: bool,
    result_text: str,
    next_step_id: int,
) -> bool:
    """Return True when execution should pause for human review before the next step."""
    with get_session() as db:
        run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
        if not run:
            return False
        try:
            run_data = json.loads(run.run_data or "{}") or {}
        except Exception:
            run_data = {}
        if not human_checkpoint_enabled(run_data):
            return False
        if str(run_data.get("waiting_kind") or "").strip().lower() == "step_review":
            return False
        completed_step = db.query(AutoWorkflowStep).filter(AutoWorkflowStep.id == int(completed_step_id)).first()
        next_step = db.query(AutoWorkflowStep).filter(AutoWorkflowStep.id == int(next_step_id)).first()
        completed_name = (completed_step.name if completed_step else "").strip()
        next_name = (next_step.name if next_step else "").strip()

        if _is_routine_step_review(
            passed=passed,
            run_data=run_data,
            completed_step=completed_step,
            next_step=next_step,
            result_text=result_text,
        ):
            if run.ticket_id is not None:
                from distr.core.db.kanban import KanbanTicketAuditEntry

                db.add(
                    KanbanTicketAuditEntry(
                        ticket_id=int(run.ticket_id),
                        run_id=int(run.id),
                        step_id=int(completed_step_id),
                        execution_lane="workflow",
                        status="passed",
                        final_verdict="auto_approved",
                        summary=(
                            f"Auto-approved routine step_review after "
                            f"{completed_name or f'step {completed_step_id}'} -> "
                            f"{next_name or f'step {next_step_id}'}."
                        ),
                        details=(
                            "Routine step_review checkpoint auto-approved after passing "
                            f"independent review (next step: {next_name or next_step_id})."
                        ),
                    )
                )
                db.commit()
            return False

    enter_step_review_wait(
        run_id=run_id,
        step_id=completed_step_id,
        passed=passed,
        result_text=result_text,
        next_step_id=next_step_id,
        next_step_name=next_name,
    )
    return True
