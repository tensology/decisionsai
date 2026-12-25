"""Persist harness / IDE / CLI feedback into workspace memory and learned rules."""

from __future__ import annotations

import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

_NO_VALUE = {"", "none", "n/a", "na", "nil", "null", "-"}

_STEER_EVENT_TYPES = frozenset({
    "user_steer",
    "codex_interrupted",
    "codex_waiting",
    "codex_needs_input",
    "cursor_interrupted",
    "cursor_waiting",
    "cursor_needs_input",
    "manual_fix",
    "changes_requested",
})

_TERMINAL_SUFFIXES = ("_completed", "_failed")


def _normalize_event_type(event_type: str) -> str:
    return (event_type or "").strip().lower().replace("-", "_").replace(" ", "_")


def _is_steer_event(event_type: str) -> bool:
    low = _normalize_event_type(event_type)
    if low in _STEER_EVENT_TYPES:
        return True
    return any(token in low for token in ("steer", "interrupt", "needs_input", "waiting"))


def _is_terminal_event(event_type: str) -> bool:
    low = _normalize_event_type(event_type)
    if low in {"completed", "failed", "worker_completed", "worker_failed"}:
        return True
    return any(low.endswith(suffix) for suffix in _TERMINAL_SUFFIXES)


def _structured_report(text: str) -> dict[str, str]:
    if not text or ":" not in text:
        return {}
    try:
        from distr.core.workflow.step_iteration import parse_harness_step_report

        return parse_harness_step_report(text)
    except Exception:
        return {}


def _evidence_result(event_type: str, tests_run: str) -> str:
    low = _normalize_event_type(event_type)
    value = (tests_run or "").lower()
    if low.endswith("_failed") or "fail" in value or "error" in value:
        return "failed"
    if re.search(r"\bpass(?:ed|ing)?\b|\bok\b|\bgreen\b", value):
        return "passed"
    return "reported"


def _state_targets(ticket_id: int | None, project_id: int | None) -> list[tuple[str, int]]:
    targets: list[tuple[str, int]] = []
    if project_id:
        targets.append(("projects", int(project_id)))
    if ticket_id:
        targets.append(("tickets", int(ticket_id)))
    return targets


def _persist_typed_feedback(
    *,
    text: str,
    event_type: str,
    source: str,
    ticket_id: int | None,
    project_id: int | None,
    steer: bool,
    terminal: bool,
    mistake_label: str = "",
    memory_delta: dict[str, Any] | None = None,
) -> bool:
    """Promote steering and structured step reports into typed workspace state."""
    from distr.core.workspace_memory.state import (
        add_decision,
        add_invariant,
        add_note,
        apply_memory_delta,
        record_evidence,
    )

    targets = _state_targets(ticket_id, project_id)
    if not targets:
        return False
    typed = False

    if steer and text.strip():
        for entity_type, entity_id in targets:
            add_decision(
                entity_type,
                entity_id,
                text=text[:2000],
                rationale=f"{source}: {event_type or 'steering'}",
            )
        typed = True
        if mistake_label or event_type in {"manual_fix", "changes_requested"}:
            for entity_type, entity_id in targets:
                add_invariant(
                    entity_type,
                    entity_id,
                    rule=text[:600],
                    source=f"{event_type or 'steer'} feedback ({mistake_label or source})",
                )

    if terminal and text.strip():
        parsed = _structured_report(text)
        tests_run = str(parsed.get("tests_run") or "").strip()
        if tests_run and tests_run.lower() not in _NO_VALUE:
            result = _evidence_result(event_type, tests_run)
            for entity_type, entity_id in targets:
                record_evidence(
                    entity_type,
                    entity_id,
                    claim=f"tests: {tests_run[:240]}",
                    command=tests_run[:500],
                    result=result,
                    commit="",
                )
            typed = True
        blockers = str(parsed.get("blockers") or "").strip()
        if blockers and blockers.lower() not in _NO_VALUE:
            for entity_type, entity_id in targets:
                add_note(entity_type, entity_id, "blockers", blockers[:500])
            typed = True

    if memory_delta:
        passed = terminal and not event_type.endswith("_failed")
        for entity_type, entity_id in targets:
            apply_memory_delta(
                entity_type,
                entity_id,
                memory_delta,
                passed=passed,
                source=f"{source}: {event_type or 'worker'}",
            )
        typed = True

    return typed


def _resolve_linked_workflow_id(ticket_id: int | None) -> int | None:
    if not ticket_id:
        return None
    try:
        from distr.core.db import get_session
        from distr.core.db.kanban import KanbanTicket

        with get_session() as session:
            row = session.query(KanbanTicket).filter(KanbanTicket.id == int(ticket_id)).first()
            linked = getattr(row, "linked_workflow_id", None) if row else None
            return int(linked) if linked else None
    except Exception:
        return None


def persist_worker_feedback(
    *,
    message: str = "",
    output: str = "",
    input_text: str = "",
    event_type: str = "",
    source: str = "harness",
    ticket_id: int | None = None,
    project_id: int | None = None,
    board_id: int | None = None,
    workflow_id: int | None = None,
    linked_workflow_id: int | None = None,
    run_id: int | None = None,
    step_id: int | None = None,
    execution_session_id: int | None = None,
    mistake_label: str = "",
    skip_steering_log: bool = False,
    skip_human_intervention: bool = False,
    memory_delta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Write human/IDE/CLI feedback to companion handoff, ledger, and learned rules."""
    text = (message or output or input_text or "").strip()
    if not text:
        return {"ok": False, "reason": "empty"}

    low = _normalize_event_type(event_type)
    steer = _is_steer_event(low)
    terminal = _is_terminal_event(low)
    linked_wf = linked_workflow_id or _resolve_linked_workflow_id(ticket_id)
    result: dict[str, Any] = {"ok": True, "text_len": len(text)}

    if terminal or steer:
        try:
            from distr.core.workspace_memory.lifecycle import handoff_cli_session

            result["handoff"] = handoff_cli_session(
                ticket_id=ticket_id,
                project_id=project_id,
                summary=text[:2000],
                source=low or source,
            )
        except Exception:
            logger.debug("persist_worker_feedback: handoff failed", exc_info=True)

    if ticket_id and (terminal or steer):
        try:
            from distr.core.workspace_memory.pickup_handoff import append_ledger

            append_ledger(
                "tickets",
                int(ticket_id),
                event_type=low or source,
                message=text[:500],
                extra={
                    "project_id": project_id,
                    "board_id": board_id,
                    "workflow_id": workflow_id,
                    "run_id": run_id,
                    "source": source,
                },
            )
            result["ticket_ledger"] = True
        except Exception:
            logger.debug("persist_worker_feedback: ticket ledger failed", exc_info=True)

    if project_id and terminal:
        try:
            from distr.core.workspace_memory.pickup_handoff import append_ledger

            append_ledger(
                "projects",
                int(project_id),
                event_type=low or source,
                message=text[:500],
                extra={"ticket_id": ticket_id, "source": source},
            )
            result["project_ledger"] = True
        except Exception:
            logger.debug("persist_worker_feedback: project ledger failed", exc_info=True)

    if run_id and not skip_steering_log and (steer or terminal):
        try:
            from distr.core.workflow.steering_memory import append_run_steering_entry

            append_run_steering_entry(
                int(run_id),
                source=source,
                event_type=low or "feedback",
                message=text,
                step_id=step_id,
            )
            result["steering_log"] = True
        except Exception:
            logger.debug("persist_worker_feedback: steering log failed", exc_info=True)

    if steer and (mistake_label or low in {"manual_fix", "changes_requested"}) and not skip_human_intervention:
        try:
            from distr.core.orchestrator import record_human_intervention_memory

            record_human_intervention_memory(
                label=mistake_label or ("manual_fix_applied" if low == "manual_fix" else "missed_requirement"),
                message=text,
                workflow_id=workflow_id,
                run_id=run_id,
                step_id=step_id,
                ticket_id=ticket_id,
                board_id=board_id,
                project_id=project_id,
                execution_session_id=execution_session_id,
            )
            result["human_intervention"] = True
        except Exception:
            logger.debug("persist_worker_feedback: human intervention failed", exc_info=True)

    if steer:
        try:
            from distr.core.workflow.control_policy import classify_learning_signal
            from distr.core.workflow.standards_memory import capture_feedback_as_memory

            learning = classify_learning_signal(text, event_type=low)
            captured = False
            if learning.enabled:
                captured = capture_feedback_as_memory(
                    text,
                    workflow_id=workflow_id,
                    linked_workflow_id=linked_wf,
                    board_id=board_id,
                    project_id=project_id,
                )
            result["captured_standard"] = bool(captured)
        except Exception:
            logger.debug("persist_worker_feedback: standards capture failed", exc_info=True)

    if project_id and (terminal or steer):
        try:
            from distr.core.workspace_memory.sync import sync_projection_for_project

            sync_projection_for_project(int(project_id))
            result["projection_sync"] = True
        except Exception:
            logger.debug("persist_worker_feedback: projection sync failed", exc_info=True)

    if terminal or steer:
        try:
            typed = _persist_typed_feedback(
                text=text,
                event_type=low,
                source=source,
                ticket_id=ticket_id,
                project_id=project_id,
                steer=steer,
                terminal=terminal,
                mistake_label=mistake_label,
                memory_delta=memory_delta,
            )
            if typed:
                result["typed_state"] = True
        except Exception:
            logger.debug("persist_worker_feedback: typed state failed", exc_info=True)

    return result
