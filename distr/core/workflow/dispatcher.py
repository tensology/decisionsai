"""
StepDispatcher — step execution engine.

Validates config → assembles context → executes action → records result → pushes websocket.
Extracted from _dispatch_step() in service.py and _execute_step_directly() in workflow.py.

**Validates: Requirements 1, 2, 5, 8, 9**
"""
import asyncio
import json
import logging
import os
import threading
import time
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any, Dict, List, Optional
from uuid import uuid4

from distr.core.db import get_session
from distr.core.db.time import utc_now_naive
from distr.core.workflow_engine.context_assembly import WorkflowRunContext
from distr.core.db.workflow import (
    AutoWorkflow, AutoWorkflowStep, AutoWorkflowRun,
    AutoWorkflowStepResult,
)
from distr.core.workflow.context_limits import truncate_step_summary
from distr.core.kanban.result_packet import (
    create_initial_result_packet_for_run,
)
from distr.core.kanban.ticket_audit import append_ticket_audit_entry
from distr.core.kanban.lifecycle import DELIVERY_DONE_LANE
from distr.core.workflow.risk_and_audit import (
    infer_risk_profile,
    build_audit_gates,
    validation_rules_for_risk,
    enforce_validation_requirements,
)
from distr.core.workflow.chat_trace import record_workflow_chat_event
try:
    from distr.gui.web.workflow_events import increment_workflow_updated
except Exception:  # pragma: no cover - tests may stub distr.gui.web
    def increment_workflow_updated(*args, **kwargs):
        return None

try:
    from distr.gui.web.kanban_events import increment_kanban_updated
except Exception:  # pragma: no cover - tests may stub distr.gui.web
    def increment_kanban_updated(*args, **kwargs):
        return None

logger = logging.getLogger(__name__)

DEFAULT_RUN_SETTINGS = {
    "execution_mode": "sequential",
    "concurrency_scope": "project",
    "max_parallel_tickets": 3,
    "branch_per_ticket": True,
    # ON by default so Telegram pre-work approve fires for Development + WorkIntake.
    "human_checkpoints": True,
}


def should_refresh_auto_model_policy(run_metadata: dict[str, Any] | None) -> bool:
    """Manual thread routes are resolved already and must not wait on Auto discovery."""
    metadata = run_metadata if isinstance(run_metadata, dict) else {}
    route = metadata.get("execution_route") if isinstance(metadata.get("execution_route"), dict) else {}
    return not (
        str(route.get("route_mode") or "").strip().lower() == "manual"
        and str(route.get("source") or "").strip().lower() == "thread_model_route"
        and bool(str(route.get("backend") or "").strip())
    )


def _workflow_run_settings(wf: AutoWorkflow) -> Dict[str, Any]:
    try:
        raw = json.loads(getattr(wf, "run_settings", None) or "{}")
    except Exception:
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    settings = dict(DEFAULT_RUN_SETTINGS)
    settings.update({k: v for k, v in raw.items() if k in settings})
    settings["execution_mode"] = "parallel" if settings.get("execution_mode") == "parallel" else "sequential"
    settings["concurrency_scope"] = "workflow" if settings.get("concurrency_scope") == "workflow" else "project"
    try:
        settings["max_parallel_tickets"] = max(1, min(12, int(settings.get("max_parallel_tickets") or 3)))
    except Exception:
        settings["max_parallel_tickets"] = 3
    settings["branch_per_ticket"] = bool(settings.get("branch_per_ticket"))
    settings["human_checkpoints"] = bool(settings.get("human_checkpoints"))
    return settings


def _scope_developer_context_to_run(
    context: Dict[str, Any],
    run_metadata: Dict[str, Any],
    *,
    board_id: Optional[int],
    ticket_id: Optional[int],
) -> Dict[str, Any]:
    """Remove ambient project state that can misroute a ticket-scoped worker."""
    scoped = dict(context or {})
    metadata = dict(run_metadata or {})
    project_id = metadata.get("project_id")
    project_name = str(metadata.get("project_name") or "").strip()
    project_folder = str(metadata.get("project_folder") or "").strip()

    runtime = dict(scoped.get("runtime") or {})
    if project_folder:
        runtime["cwd"] = project_folder
    scoped["runtime"] = runtime
    if project_id not in (None, "") or project_name or project_folder:
        scoped["active_project"] = {
            "id": int(project_id) if str(project_id or "").isdigit() else project_id,
            "name": project_name,
            "folder_location": project_folder,
            "description": str(metadata.get("project_description") or ""),
        }
    if board_id is not None or metadata.get("board_name"):
        scoped["active_board"] = {
            "id": int(board_id) if board_id is not None else metadata.get("board_id"),
            "name": str(metadata.get("board_name") or ""),
            "source": str(metadata.get("board_source") or "database"),
            "lanes": [],
            "default_project_id": project_id,
            "default_workflow_id": metadata.get("workflow_id"),
            "send_to_cli": False,
        }
    if ticket_id is not None:
        scoped["active_tickets"] = [{
            "id": int(ticket_id),
            "title": str(metadata.get("ticket_title") or ""),
            "lane": str(metadata.get("lane_name") or ""),
            "priority": str(metadata.get("priority") or ""),
            "workflow_status": "running",
            "linked_project_id": (
                int(project_id) if str(project_id or "").isdigit() else project_id
            ),
            "linked_workflow_id": metadata.get("workflow_id"),
            "send_to_cli": False,
        }]

    # Ambient runs and editor threads belong to whatever the desktop currently
    # has selected. They are useful in chat, but unsafe in an explicitly scoped
    # project worker packet.
    scoped["active_workflows"] = []
    scoped["active_executions"] = []
    if not metadata.get("include_external_agent_context"):
        scoped["external_agent_context"] = {}
    if not metadata.get("include_ambient_memory_context"):
        # These values are assembled from whichever project/board the desktop
        # currently has selected.  A ticket run already carries its explicit
        # project, board and ticket; leaking an ambient workspace handoff or
        # global board notes into it can send the worker toward another repo.
        # Project-neutral memory remains available to chat, while workflow
        # workers receive durable facts through their ticket/run contract.
        scoped["user_memory_context"] = ""
        scoped["workspace"] = {}
        scoped["board_notes"] = []
        scoped["ecosystem"] = {}
    return scoped


def _run_project_id(run: AutoWorkflowRun) -> Optional[str]:
    try:
        data = json.loads(run.run_data or "{}")
    except Exception:
        data = {}
    value = data.get("project_id") if isinstance(data, dict) else None
    return str(value) if value not in (None, "") else None


def workflow_run_occupies_execution_slot(run: AutoWorkflowRun) -> bool:
    """Human review of verified finished work must not hold the execution slot."""
    if str(run.status or "") not in {"running", "waiting"}:
        return False
    if run.status != "waiting" or not run.completed_at:
        return True
    try:
        data = json.loads(run.run_data or "{}")
        receipt = data.get("terminal_receipt") or {}
        audit = (receipt.get("result_packet") or {}).get("audit") or {}
        finished = (
            data.get("waiting_kind") == "verification_review"
            and receipt.get("status") == "completed"
            and receipt.get("success") is True
            and receipt.get("has_completion_evidence") is True
            and audit.get("final_verdict") == "pass"
        )
        return not finished
    except (TypeError, ValueError, AttributeError):
        return True

from distr.core.workflow.step_validator import build_step_config, validate_before_dispatch as _validate_step  # noqa: E402
from distr.core.workflow.step_executor import StepExecutorMixin
from distr.core.workflow.post_execution import PostExecutionMixin
from distr.core.workflow.runtime_contract import (
    accepts_step_result,
    build_step_preflight,
    emit_step_activity,
    lock_step_result_run,
    should_pause_after_step,
)


# ── Run-context infrastructure ──────────────────────────────────────
# Moved from service.py — tracks per-run WorkflowAgent lifecycle.


@dataclass
class _RunContext:
    """Per-run state for the WorkflowAgent lifecycle."""
    run_id: int
    workflow_agent: Optional["WorkflowAgent"]  # noqa: F821
    event_loop: Optional[asyncio.AbstractEventLoop]
    thread: Optional[threading.Thread]
    context_prefix: str = ""
    run_ctx: Optional["WorkflowRunContext"] = None


_active_runs: Dict[int, _RunContext] = {}
_initializing_runs: set[int] = set()
_runs_lock = threading.Lock()


def workflow_run_context_is_current(run_id: int, expected_ctx: _RunContext) -> bool:
    """Return whether *expected_ctx* is still the live context for *run_id*."""
    with _runs_lock:
        return _active_runs.get(run_id) is expected_ctx


def build_workflow_run_receipt(
    *,
    run_id: int,
    workflow_id: int,
    status: str,
    steps_summary: List[dict],
    board_id: Optional[int] = None,
    ticket_id: Optional[int] = None,
    project_id: Optional[int] = None,
    validation_records: Optional[List[dict]] = None,
    result_packet: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build a compact, stable terminal summary for a workflow run."""
    normalized_status = (status or "completed").strip().lower()
    normalized_steps = [dict(item or {}) for item in (steps_summary or [])]
    completed_count = sum(
        1
        for item in normalized_steps
        if str(item.get("status") or "").strip().lower() in ("completed", "passed")
    )
    has_completion_evidence = (
        completed_count > 0
        or bool(validation_records)
        or any((item.get("result") or item.get("status")) for item in normalized_steps)
    )
    return {
        "run_id": run_id,
        "workflow_id": workflow_id,
        "status": normalized_status,
        "success": normalized_status == "completed",
        "cancelled": normalized_status == "cancelled",
        "board_id": board_id,
        "ticket_id": ticket_id,
        "project_id": project_id,
        "steps_summary": normalized_steps,
        "step_count": len(normalized_steps),
        "completed_step_count": completed_count,
        "has_completion_evidence": has_completion_evidence,
        "validation_records": list(validation_records or []),
        "result_packet": dict(result_packet or {}),
    }


_E2E_SMOKE_SLUGS = frozenset({
    "dogfood-e2e-smoke",
    "dogfood-spawn-e2e",
    "e2e-until-green",
    "spotify-e2e-ideation",
    "spotify-e2e-dev",
    "spotify-e2e-polish",
})


def _is_e2e_smoke_workflow(workflow_id: int | None) -> bool:
    """Harness/dogfood smoke workflows skip production validation gates."""
    if not workflow_id:
        return False
    try:
        with get_session() as db:
            wf = db.query(AutoWorkflow).filter(AutoWorkflow.id == int(workflow_id)).first()
            if not wf:
                return False
            try:
                wf_input = json.loads(wf.workflow_input or "{}") or {}
            except Exception:
                wf_input = {}
            slug = str(wf_input.get("slug") or "").strip().lower()
            if slug in _E2E_SMOKE_SLUGS:
                return True
            return bool(wf_input.get("e2e_smoke"))
    except Exception:
        return False


def _finalize_result_packet_for_terminal_run(
    packet: Dict[str, Any],
    *,
    run_id: int,
    status: str,
    risk_profile: Dict[str, Any],
) -> Dict[str, Any]:
    """Ensure the stored run packet reflects the terminal workflow state."""
    updated = dict(packet or {})
    status_label = (status or "completed").strip().lower()
    risk = dict(risk_profile or {})
    risk_level = risk.get("level", "low")

    artifacts = dict(updated.get("artifacts") or {})
    logs = list(artifacts.get("logs") or [])
    run_log = f"workflow_run:{run_id}"
    if run_log not in logs:
        logs.append(run_log)
    artifacts["logs"] = logs
    updated["artifacts"] = artifacts

    audit = dict(updated.get("audit") or {})
    verdict = str(audit.get("final_verdict") or "").strip().lower()
    awaiting_steps = audit.get("rationale") == "Run started; awaiting step outcomes."
    if status_label == "completed":
        if not verdict or (verdict == "cannot_determine" and awaiting_steps):
            verdict = "pass"
        elif verdict != "pass":
            status_label = "failed"
    if status_label in {"failed", "cancelled"} and (
        verdict in {"", "pass"} or (verdict == "cannot_determine" and awaiting_steps)
    ):
        verdict = "needs_changes"
        audit["rationale"] = "The workflow stopped before successful verification."
    if status_label != "completed":
        updated.pop("human_summary", None)
    updated["status"] = status_label
    updated["summary"] = (
        str(updated.get("human_summary") or "").strip()
        or f"Workflow run {run_id} finished with status: {status_label}."
    )

    audits_run = list(audit.get("audits_run") or [])
    if not audits_run:
        audits_run = build_audit_gates(
            status=status_label,
            risk_level=risk_level,
            tests_passed=(status_label == "completed"),
        )
    audit["audits_run"] = audits_run
    if verdict:
        audit["final_verdict"] = verdict
    audit.setdefault("rationale", "Workflow terminal status mapped to canonical result packet.")
    updated["audit"] = audit
    return updated


def _record_packet_ui_quality_validation(
    packet: Dict[str, Any],
    *,
    workflow_id: Optional[int],
    run_id: int,
    step_id: Optional[int],
    ticket_id: Optional[int],
    board_id: Optional[int],
    project_id: Optional[int],
    execution_session_id: Optional[int],
) -> Dict[str, Any]:
    """Record packet UI artifacts as orchestrator validation and merge the snapshot."""
    updated = dict(packet or {})
    artifacts = dict(updated.get("artifacts") or {})
    ui_quality = dict(artifacts.get("ui_quality") or {})
    if not ui_quality:
        return updated
    execution = dict(updated.get("execution") or {})
    snapshots = list(execution.get("validation_snapshots") or [])
    if any(str(item.get("validation_type") or "").strip().lower() == "ui_quality" for item in snapshots if isinstance(item, dict)):
        return updated
    try:
        from distr.core.orchestrator import (
            build_correction_packet,
            create_correction_attempt,
            list_validation_records,
            record_ui_quality_validation,
        )

        record_id = record_ui_quality_validation(
            artifacts=ui_quality,
            workflow_id=workflow_id,
            run_id=run_id,
            step_id=step_id,
            ticket_id=ticket_id,
            board_id=board_id,
            project_id=project_id,
            execution_session_id=execution_session_id,
        )
        if not record_id:
            return updated
        records = list_validation_records(run_id=run_id, limit=10)
        record = next((item for item in records if item.get("id") == record_id), None)
        payload = dict((record or {}).get("payload") or {})
        snapshot = dict(payload.get("snapshot") or {})
        if snapshot:
            snapshot["record_id"] = record_id
            if str(snapshot.get("verdict") or "").strip().lower() == "fail":
                correction_packet = build_correction_packet(
                    validation_record=record or {
                        "id": record_id,
                        "workflow_id": workflow_id,
                        "run_id": run_id,
                        "step_id": step_id,
                        "ticket_id": ticket_id,
                        "validation_type": snapshot.get("validation_type"),
                        "expected": snapshot.get("expected"),
                        "observed": snapshot.get("observed"),
                        "verdict": snapshot.get("verdict"),
                        "correction_hint": snapshot.get("correction_hint"),
                        "payload": {"snapshot": snapshot},
                    },
                    step_name="Terminal UI quality gate",
                )
                attempt_id = create_correction_attempt(
                    validation_record_id=record_id,
                    correction_packet=correction_packet,
                    status="queued",
                )
                if attempt_id:
                    snapshot["correction_attempt_id"] = attempt_id
                audit = dict(updated.get("audit") or {})
                audit["final_verdict"] = "needs_changes"
                audit["rationale"] = snapshot.get("observed") or "UI quality validation failed."
                updated["audit"] = audit
                updated["status"] = "partial_success"
                next_actions = dict(updated.get("next_actions") or {})
                recommended = list(next_actions.get("recommended") or [])
                recommended.append("Correct the failed UI quality validation and rerun the visual baseline check.")
                next_actions["recommended"] = recommended
                updated["next_actions"] = next_actions
            snapshots.append(snapshot)
            execution["validation_snapshots"] = snapshots
            updated["execution"] = execution
    except Exception:
        logger.debug("Could not record packet UI quality validation for run %s", run_id, exc_info=True)
    return updated


def _run_requires_terminal_ui_quality(
    run_data: Dict[str, Any],
    packet: Dict[str, Any],
) -> bool:
    """Return whether screenshot artifacts represent implemented product UI.

    Research and documentation tickets may require browser screenshots as
    source evidence.  Treating those captures as a rendered UI implementation
    invents click-flow/before-state requirements and can turn an accepted
    research result into a false terminal failure.
    """
    profile = dict((run_data or {}).get("ticket_execution_profile") or {})
    if profile:
        if bool(profile.get("research_only")) or bool(profile.get("explicit_no_code")):
            return False
        if profile.get("implementation_required") is False:
            return False
        if profile.get("ui_evidence_required") is not None:
            return bool(profile.get("ui_evidence_required"))
    artifacts = dict((packet or {}).get("artifacts") or {})
    return bool(artifacts.get("ui_quality"))


def _packet_has_failed_ui_quality_validation(packet: Dict[str, Any]) -> bool:
    execution = dict((packet or {}).get("execution") or {})
    for snapshot in execution.get("validation_snapshots") or []:
        if not isinstance(snapshot, dict):
            continue
        if str(snapshot.get("validation_type") or "").strip().lower() != "ui_quality":
            continue
        if str(snapshot.get("verdict") or "").strip().lower() == "fail":
            return True
    return False


def _terminal_ui_correction_snapshot(packet: Dict[str, Any]) -> Dict[str, Any]:
    execution = dict((packet or {}).get("execution") or {})
    snapshots = [
        item for item in (execution.get("validation_snapshots") or [])
        if isinstance(item, dict)
        and str(item.get("validation_type") or "").strip().lower() == "ui_quality"
        and str(item.get("verdict") or "").strip().lower() == "fail"
        and item.get("correction_attempt_id")
    ]
    return dict(snapshots[-1]) if snapshots else {}


def _maybe_auto_dispatch_terminal_ui_correction(
    db,
    *,
    run: AutoWorkflowRun,
    packet: Dict[str, Any],
    run_data: Dict[str, Any],
) -> Dict[str, Any] | None:
    """Auto-dispatch corrections were removed; terminal UI failures stay on the run record."""
    return None
_isolated_step_lock = threading.Lock()
_isolated_steps_in_progress: set[int] = set()

# Thread-safe per-run context — keyed by OS thread ID.
# Supplements os.environ so concurrent workflow runs don't overwrite each other.
# os.environ is still set for backward compat with tools that haven't migrated.
_workflow_thread_env: Dict[int, Dict[str, str]] = {}
_wte_lock = threading.Lock()


def _set_workflow_thread_env(tid: int, run_id: int, step_id: int, workflow_id: int) -> None:
    with _wte_lock:
        _workflow_thread_env[tid] = {
            "run_id": str(run_id),
            "step_id": str(step_id),
            "workflow_id": str(workflow_id),
        }


def _update_workflow_thread_step(step_id: int) -> None:
    tid = threading.get_ident()
    with _wte_lock:
        if tid in _workflow_thread_env:
            _workflow_thread_env[tid]["step_id"] = str(step_id)


def _clear_workflow_thread_env(tid: int) -> None:
    with _wte_lock:
        _workflow_thread_env.pop(tid, None)


def get_current_workflow_env() -> Dict[str, Optional[str]]:
    """Return workflow context vars for the current thread.

    Checks the per-thread dict first (concurrent-safe); falls back to
    os.environ for tools that have not yet migrated.
    """
    tid = threading.get_ident()
    with _wte_lock:
        ctx = _workflow_thread_env.get(tid)
    if ctx:
        return dict(ctx)
    return {
        "run_id": os.environ.get("DECISIONS_WORKFLOW_RUN_ID"),
        "step_id": os.environ.get("DECISIONS_WORKFLOW_STEP_ID"),
        "workflow_id": os.environ.get("DECISIONS_WORKFLOW_ID"),
    }


def _cleanup_run(run_id: int) -> None:
    """Clean up a workflow run's WorkflowAgent and event loop."""
    with _runs_lock:
        _initializing_runs.discard(run_id)
        ctx = _active_runs.pop(run_id, None)
    if ctx is None:
        return
    if ctx.workflow_agent is not None:
        try:
            ctx.workflow_agent.shutdown()
        except Exception:
            pass
    if ctx.event_loop is not None:
        try:
            ctx.event_loop.call_soon_threadsafe(ctx.event_loop.stop)
        except Exception:
            pass


def _cancel_linked_execution_sessions(
    db: Any,
    run_ids: List[int],
    *,
    reason: str,
    event_type: str,
) -> List[int]:
    """Terminalize every queued/running project execution linked to workflow runs.

    This deliberately shares the caller's transaction.  A workflow run must never
    become terminal while its provider session remains visible as active.
    """
    if not run_ids:
        return []

    from distr.core.db.kanban import ProjectExecutionEvent, ProjectExecutionSession

    completed_at = utc_now_naive()
    sessions = (
        db.query(ProjectExecutionSession)
        .filter(ProjectExecutionSession.run_id.in_(run_ids))
        .filter(ProjectExecutionSession.status.in_(["queued", "running", "waiting"]))
        .all()
    )
    for execution in sessions:
        execution.status = "cancelled"
        execution.error = reason
        execution.updated_at = completed_at
        execution.completed_at = completed_at
        from distr.core.kanban.canonical_packet import refresh_packet

        refresh_packet(db, execution, finished=True)
        db.add(
            ProjectExecutionEvent(
                session_id=execution.id,
                event_type=event_type,
                status="cancelled",
                message=reason,
                payload=json.dumps(
                    {
                        "run_id": execution.run_id,
                        "recovered": event_type == "recovered_after_restart",
                    }
                ),
            )
        )
    return [int(execution.id) for execution in sessions]


def _reconcile_terminal_execution_sessions(db: Any, *, standalone_reports: list | None = None) -> List[int]:
    """Cancel active provider rows whose owning workflow is terminal or missing."""
    from distr.core.db.kanban import ProjectExecutionEvent, ProjectExecutionSession
    from distr.core.kanban.project_execution import record_standalone_interruption

    terminal_run_statuses = {"completed", "failed", "cancelled"}
    completed_at = utc_now_naive()
    reconciled: List[int] = []
    active = (
        db.query(ProjectExecutionSession)
        .filter(ProjectExecutionSession.status.in_(["queued", "running", "waiting"]))
        .all()
    )
    for execution in active:
        if execution.route_type == "local_browser_verification":
            from distr.core.kanban.local_verification import owned_worker_active

            if owned_worker_active(execution):
                continue
        run = db.get(AutoWorkflowRun, int(execution.run_id)) if execution.run_id else None
        missing_owner = execution.run_id is not None and run is None
        terminal_owner = run is not None and run.status in terminal_run_statuses
        standalone_worker = execution.run_id is None and execution.status in {"queued", "running"}
        if not (missing_owner or terminal_owner or standalone_worker):
            continue
        native_interruption = standalone_worker and execution.route_type == "native_turn" and execution.origin == "development"
        previous_status = execution.status
        reason = (
            "Provider session had no workflow run after restart."
            if missing_owner
            else "Provider session outlived its terminal workflow run."
            if terminal_owner
            else "Standalone provider session was interrupted by app restart."
        )
        if standalone_worker:
            report = record_standalone_interruption(db, execution, reason, completed_at)
            if report and standalone_reports is not None:
                standalone_reports.append(report)
        execution.status = "interrupted" if native_interruption else "cancelled"
        execution.error = reason
        execution.updated_at = completed_at
        execution.completed_at = completed_at
        db.add(
            ProjectExecutionEvent(
                session_id=execution.id,
                event_type="recovered_after_restart",
                status=execution.status,
                message=reason,
                payload=json.dumps(
                    {
                        "run_id": execution.run_id,
                        "previous_status": previous_status,
                        "recovered": True,
                    }
                ),
            )
        )
        reconciled.append(int(execution.id))
    return reconciled


def _cleanup_orphaned_runs_on_startup() -> None:
    """Reconcile interrupted runs and provider sessions on app startup.

    Running work has lost its in-memory worker. A run with a durable current
    step becomes an explicit restart-recovery checkpoint so Telegram or the web
    can resume that same step with its stored context. Malformed runs without a
    current step stay listed with a recovery reason. Existing waiting checkpoints remain durable.
    Provider rows whose owner is terminal or missing must never remain visible
    as queued/running/waiting forever.
    """
    from distr.core.workflow.run_control import publish_incomplete, record_incomplete
    from distr.core.kanban.project_execution import publish_direct_stop

    reports = []
    standalone_reports = []
    with get_session() as db:
        orphans = (
            db.query(AutoWorkflowRun)
            .filter(AutoWorkflowRun.status == "running")
            .all()
        )
        recoverable = [run for run in orphans if getattr(run, "current_step_id", None)]
        terminal_orphans = [run for run in orphans if not getattr(run, "current_step_id", None)]
        recoverable_ids = [int(run.id) for run in recoverable]
        orphan_ids = [int(run.id) for run in terminal_orphans]
        completed_at = utc_now_naive()
        def hydrate_identity(run, data):
            from distr.core.workflow.service import _enrich_run_record
            data = data if isinstance(data, dict) else {}
            enriched = _enrich_run_record(db, run, data)
            return {**data, **{key: enriched[key] for key in ("project_name", "ticket_title", "ticket_id") if enriched.get(key)}}

        for run in terminal_orphans:
            # Keep malformed interruptions in the same Active Runs list as
            # recoverable ones, with an explicit reason instead of hiding them.
            run.status = "waiting"
            run.completed_at = None
            try:
                data = json.loads(run.run_data or "{}")
            except (ValueError, TypeError):
                data = {}
            data = hydrate_identity(run, data)
            from distr.core.workflow.run_prompts import restart_prompt, run_label
            data.update({"waiting_kind": "restart_recovery",
                         "restart_recovery": {"available": False, "blocked_reason": "No saved current step"},
                         "waiting_prompt": restart_prompt(run_label(data, ticket_id=run.ticket_id)) + " No current step was saved. Stop this run and review its workflow before starting again."})
            run.run_data = json.dumps(data)
            logger.warning("Run %s cannot auto-resume: no saved current step", run.id)
        for run in recoverable:
            try:
                run_data = json.loads(run.run_data or "{}")
            except (ValueError, TypeError):
                run_data = None
            if not isinstance(run_data, dict):
                run_data = {"restart_recovery": {"unreadable_run_data": run.run_data}}
            run_data = hydrate_identity(run, run_data)
            run.status = "waiting"
            run.completed_at = None
            from distr.core.workflow.run_prompts import restart_prompt, run_label
            previous_recovery = run_data.get("restart_recovery")
            interrupted_kind = run_data.get("waiting_kind") or ""
            run_data.update({
                "waiting_kind": "restart_recovery",
                "waiting_prompt": restart_prompt(run_label(run_data, ticket_id=run.ticket_id)),
            })
            if previous_recovery is None or isinstance(previous_recovery, dict):
                run_data["restart_recovery"] = {
                    **(previous_recovery or {}),
                    "interrupted_waiting_kind": interrupted_kind,
                    "available": True,
                    "step_id": int(run.current_step_id),
                    "recovered_at": completed_at.isoformat(),
                }
            run.run_data = json.dumps(run_data)
        from distr.core.db.kanban import KanbanTicket

        stale_tickets = (
            db.query(KanbanTicket)
            .filter(KanbanTicket.workflow_status.in_(["running", "waiting"]))
            .all()
        )
        for ticket in stale_tickets:
            latest_run = (
                db.query(AutoWorkflowRun)
                .filter(AutoWorkflowRun.ticket_id == int(ticket.id))
                .order_by(AutoWorkflowRun.id.desc())
                .first()
            )
            if latest_run and latest_run.status in {
                "running",
                "waiting",
                "completed",
                "failed",
                "cancelled",
            }:
                try:
                    metadata = json.loads(latest_run.run_data or "{}")
                except (TypeError, ValueError):
                    metadata = None
                if isinstance(metadata, dict):
                    if metadata.get('waiting_kind') == 'restart_recovery' and restart_owner_block_reason(db, latest_run, metadata):
                        continue
                    if "queue_handoff_pending" in metadata or metadata.get("queue_handoff_finished") is True:
                        continue
                    if (metadata.get("source_type") == "workflow_queue"
                            and (metadata.get("queue_terminal_pending") or metadata.get("queue_scope_changed")
                                 or _queued_run_scope_error(db, latest_run, metadata))):
                        continue
                ticket.workflow_status = str(latest_run.status)
        execution_ids = _cancel_linked_execution_sessions(
            db,
            orphan_ids,
            reason="App restarted before provider completion.",
            event_type="recovered_after_restart",
        )
        from distr.core.db.kanban import ProjectExecutionEvent, ProjectExecutionSession

        recovered_execution_ids: list[int] = []
        if recoverable_ids:
            executions = (
                db.query(ProjectExecutionSession)
                .filter(ProjectExecutionSession.run_id.in_(recoverable_ids))
                .filter(ProjectExecutionSession.status.in_(["queued", "running", "waiting"]))
                .all()
            )
            for execution in executions:
                previous_status = str(execution.status or "")
                execution.status = "waiting"
                execution.error = "App restarted; the workflow can retry its saved current step."
                execution.updated_at = completed_at
                execution.completed_at = None
                db.add(ProjectExecutionEvent(
                    session_id=execution.id,
                    event_type="restart_recovery_available",
                    status="waiting",
                    message=execution.error,
                    payload=json.dumps({
                        "run_id": execution.run_id,
                        "previous_status": previous_status,
                        "recoverable": True,
                    }),
                ))
                recovered_execution_ids.append(int(execution.id))
        reconciled_ids = _reconcile_terminal_execution_sessions(db, standalone_reports=standalone_reports)
        for run in orphans:
            reports.append(record_incomplete(db, run, "interrupted", "The app restarted before the run finished."))
        db.commit()
        all_execution_ids = sorted(set(execution_ids + recovered_execution_ids + reconciled_ids))
        if orphan_ids or recoverable_ids or all_execution_ids:
            logger.info(
                "Reconciled %d interrupted workflow run(s) (%d recoverable) and %d execution "
                "session(s) from previous session: terminal_runs=%s recoverable_runs=%s sessions=%s",
                len(orphans), len(recoverable_ids),
                len(all_execution_ids),
                orphan_ids,
                recoverable_ids,
                all_execution_ids,
            )

    for report in reports:
        publish_incomplete(report)
    for report in standalone_reports:
        publish_direct_stop(report)


def _saved_queued_ide_report(db, run, data):
    from distr.core.db.kanban import ProjectExecutionSession

    recovery = data.get("restart_recovery")
    interrupted_kind = recovery.get("interrupted_waiting_kind") if isinstance(recovery, dict) else None
    if (data.get("waiting_kind") not in ("restart_recovery", "ide_handoff", "needs_human_input")
            or interrupted_kind not in (None, "", "ide_handoff", "needs_human_input", "restart_recovery")
            or data.get("pending_route_approval")):
        return None
    report = data.get("early_ide_completion")
    if (not isinstance(report, dict) or not isinstance(report.get("output"), str)
            or type(report.get("passed")) is not bool):
        return None
    attempt_id = report.get("execution_session_id")
    if type(attempt_id) is not int or attempt_id != data.get("execution_session_id"):
        return None
    attempt = db.get(ProjectExecutionSession, attempt_id)
    if (attempt is None or attempt.route_type != "ide_bridge"
            or (attempt.run_id, attempt.workflow_id, attempt.step_id, attempt.ticket_id)
                != (run.id, run.workflow_id, run.current_step_id, run.ticket_id)
            or report.get("step_id") != run.current_step_id
            or str(attempt.project_id) != str(data.get("project_id"))
            or attempt.status not in {"queued", "running", "waiting", "completed", "failed"}
            or (attempt.status == "failed" and report.get("passed") is not False)):
        return None
    return report


def _recover_queued_ide_report(run_id: int, step_id: int) -> None:
    with get_session() as db:
        run = lock_step_result_run(db, run_id)
        if run is None or run.status != "waiting" or run.current_step_id != step_id:
            return
        try:
            data = json.loads(run.run_data or "{}")
        except (TypeError, ValueError):
            return
        if not isinstance(data, dict) or data.get("source_type") != "workflow_queue":
            return
        report = _saved_queued_ide_report(db, run, data)
        if report is None:
            return
        if not workflow_accepts_worker_result(db, run, step_id, locked=True):
            return
        data["ide_handoff_pending"] = True
        run.run_data = json.dumps(data)
        db.commit()
    StepDispatcher()._record_result_and_route(
        step_id, run_id, "IDE report recovered after restart.", report["passed"], skip_wait=True,
    )


def _auto_resume_interrupted_runs(
    *, background: bool = True, unconfirmed_checkpoint_steps: set[tuple[int, int | None]] | None = None,
    checkpoint_steps: set[tuple[int, int | None]] | None = None,
) -> None:
    """Run only after startup reconciliation, never across an approval gate."""
    from sqlalchemy import and_, case, func, or_

    from distr.core.workflow.run_prompts import auto_resume_decision, restart_prompt, run_label

    eligible = {}
    queued_outcomes = []
    unconfirmed = unconfirmed_checkpoint_steps or set()
    with get_session() as db:
        valid_data = case((func.json_valid(AutoWorkflowRun.run_data) == 1, AutoWorkflowRun.run_data), else_="{}")
        runs = db.query(AutoWorkflowRun).filter(or_(
            AutoWorkflowRun.status == "waiting",
            and_(
                AutoWorkflowRun.status.in_(("completed", "failed")),
                func.json_extract(valid_data, "$.source_type") == "workflow_queue",
                func.json_extract(valid_data, "$.queue_terminal_pending") == AutoWorkflowRun.status,
            ),
            and_(
                AutoWorkflowRun.status == "completed",
                func.json_type(valid_data, "$.queue_handoff_pending").is_not(None),
            ),
            and_(
                AutoWorkflowRun.status.in_(("completed", "failed", "cancelled")),
                or_(
                    func.json_extract(valid_data, "$.terminal_receipt_pending") == AutoWorkflowRun.status,
                    func.json_extract(valid_data, "$.terminal_turn_pending.status") == AutoWorkflowRun.status,
                ),
            ),
        )).all()
        for run in runs:
            try:
                data = json.loads(run.run_data or "{}")
            except (ValueError, TypeError):
                continue
            if not isinstance(data, dict):
                continue
            if data.get("terminal_receipt_pending") == run.status and run.status in {"completed", "failed", "cancelled"}:
                if not data.get("queue_terminal_pending") and (run.id, run.current_step_id) not in unconfirmed:
                    queued_outcomes.append((_recover_terminal_receipt, (
                        int(run.id), int(run.workflow_id), run.status, "queue_handoff_pending" in data,
                    )))
                continue
            if (isinstance(data.get("terminal_turn_pending"), dict)
                    and data["terminal_turn_pending"].get("status") == run.status):
                if not data.get("queue_terminal_pending") and (run.id, run.current_step_id) not in unconfirmed:
                    queued_outcomes.append((_publish_saved_workflow_turn, (
                        int(run.id), "queue_handoff_pending" in data,
                    )))
                continue
            if run.status == "completed" and "queue_handoff_pending" in data:
                if not data.get("queue_terminal_pending") and (run.id, run.current_step_id) not in unconfirmed:
                    queued_outcomes.append((_complete_ticket_queue_handoff, (int(run.id), int(run.workflow_id))))
                continue
            if data.get("source_type") == "workflow_queue":
                if run.status in {"completed", "failed"} and data.get("queue_terminal_pending") == run.status:
                    if (run.id, run.current_step_id) not in unconfirmed:
                        queued_outcomes.append((complete_run, (int(run.id), run.status)))
                    continue
                if "early_ide_completion" in data:
                    if (run.status == "waiting" and run.current_step_id and (run.id, run.current_step_id) not in unconfirmed
                            and _saved_queued_ide_report(db, run, data)):
                        queued_outcomes.append((_recover_queued_ide_report, (int(run.id), int(run.current_step_id))))
                    continue
            if run.status != "waiting":
                continue
            if data.get("waiting_kind") != "restart_recovery":
                continue
            if checkpoint_steps and (run.id, run.current_step_id) in checkpoint_steps:
                recovery = data.get("restart_recovery")
                if isinstance(recovery, dict) and "auto_resume_pending" in recovery:
                    recovery.pop("auto_resume_pending")
                    run.run_data = json.dumps(data)
                continue
            recovery = data.get("restart_recovery")
            if recovery is None:
                recovery = data["restart_recovery"] = {}
            if isinstance(recovery, dict):
                recovery.pop("auto_resume_pending", None)
                if (run.id, run.current_step_id) in unconfirmed:
                    recovery["decision_unconfirmed"] = True
            owner_reason = restart_owner_block_reason(db, run, data)
            reason = owner_reason or restart_resume_block_reason(db, run, data)
            if not reason:
                allowed, attempts = auto_resume_decision(data, run.current_step_id or 0)
                if not allowed:
                    reason = "Automatic recovery retry limit reached"
            if reason:
                if isinstance(recovery, dict):
                    recovery["blocked_reason"] = reason
                if not owner_reason:
                    data["waiting_prompt"] = restart_prompt(run_label(data, ticket_id=run.ticket_id)) + " Recovery blocked: " + reason + "."
                logger.warning("Run %s cannot auto-resume: %s", run.id, reason)
            else:
                retry_data = json.dumps(data)
                counts = dict(recovery.get("auto_resume_counts") or {})
                counts[str(run.current_step_id)] = attempts + 1
                recovery.update({"auto_resume_counts": counts, "auto_resume_pending": True})
                recovery.pop("blocked_reason", None)
                eligible[int(run.id)] = (json.dumps(data), retry_data)
            run.run_data = json.dumps(data)
        db.commit()
    def resume(run_id):
        try:
            result = continue_waiting_step(run_id)
            if result.get("status_code") == 409:
                logger.info("Run %s recovery checkpoint was already handled; leaving its current state intact", run_id)
                return
            if result.get("error") or (result.get("dispatch") or {}).get("error"):
                raise RuntimeError(result.get("error") or result["dispatch"]["error"])
            logger.info("Run %s automatically resumed its saved step after restart", run_id)
        except Exception as exc:
            logger.exception("Run %s automatic restart recovery failed", run_id)
            with get_session() as db:
                run = db.get(AutoWorkflowRun, run_id)
                if run is None or run.status not in {"running", "waiting"}:
                    return
                data = json.loads(run.run_data or "{}")
                run.status = "waiting"
                step = db.get(AutoWorkflowStep, run.current_step_id) if run.current_step_id else None
                if step:
                    step.status = "waiting"
                if run.ticket_id:
                    from distr.core.db.kanban import KanbanTicket
                    ticket = db.get(KanbanTicket, run.ticket_id)
                    if ticket:
                        ticket.workflow_status = "waiting"
                data["waiting_kind"] = "restart_recovery"
                data["waiting_prompt"] = restart_prompt(run_label(data, ticket_id=run.ticket_id)) + f" Recovery failed: {exc}."
                recovery = dict(data.get("restart_recovery") or {})
                recovery.pop("auto_resume_pending", None)
                recovery["blocked_reason"] = str(exc)[:300]
                data["restart_recovery"] = recovery
                run.run_data = json.dumps(data)
                db.commit()
    for target, args in queued_outcomes + [(resume, (run_id,)) for run_id in eligible]:
        if background:
            try:
                threading.Thread(target=target, args=args, name=f"restart-recovery-{args[0]}", daemon=True).start()
            except RuntimeError:
                logger.exception("Could not launch startup recovery worker for run %s", args[0])
                if target is resume:
                    claimed_data, retry_data = eligible[args[0]]
                    with get_session() as db:
                        db.query(AutoWorkflowRun).filter_by(id=args[0], status="waiting", run_data=claimed_data).update(
                            {AutoWorkflowRun.run_data: retry_data}, synchronize_session=False,
                        )
                        db.commit()
        else:
            target(*args)
    increment_workflow_updated()


def _enter_controlled_restart_recovery(run_id: int, step_id: int) -> bool:
    """Pause one qualification run at the durable restart boundary.

    This uses the same persisted checkpoint consumed by real startup recovery,
    but targets only the explicitly tagged qualification run.  It must never
    reconcile unrelated live work and is disabled unless the process-level
    qualification switch is enabled.
    """
    from distr.core.workflow.run_prompts import restart_prompt, run_label
    if os.environ.get("DECISIONS_ENABLE_QUALIFICATION_FAULTS", "").strip().lower() not in {
        "1",
        "true",
        "yes",
    }:
        return False
    with get_session() as db:
        get_row = getattr(db, "get", None)
        run = (
            get_row(AutoWorkflowRun, int(run_id))
            if callable(get_row)
            else db.query(AutoWorkflowRun).filter(
                AutoWorkflowRun.id == int(run_id)
            ).first()
        )
        if not run or str(run.status or "").lower() != "running":
            return False
        try:
            run_data = json.loads(getattr(run, "run_data", None) or "{}") or {}
        except Exception:
            run_data = {}
        if not str(run_data.get("qualification_scenario_id") or "").strip():
            return False
        if str(run_data.get("qualification_injected_failure") or "").strip().lower() != "process_restart":
            return False
        consumed = [str(item) for item in (run_data.get("qualification_faults_consumed") or [])]
        if any(item == "process_restart" or item.startswith("process_restart:") for item in consumed):
            return False
        marker = f"process_restart:active_step:{int(step_id)}"
        consumed.append(marker)
        now = utc_now_naive()
        run.status = "waiting"
        run.current_step_id = int(step_id)
        run.completed_at = None
        run_data.update({
            "qualification_faults_consumed": consumed[-20:],
            "qualification_failure_observed": True,
            "qualification_failure_stage": f"active_step:{int(step_id)}",
            "waiting_kind": "restart_recovery",
            "waiting_prompt": restart_prompt(run_label(run_data, ticket_id=run.ticket_id)),
            "restart_recovery": {
                "available": True,
                "step_id": int(step_id),
                "recovered_at": now.isoformat(),
                "qualification_fault": True,
            },
        })
        run.run_data = json.dumps(run_data)
        if run.ticket_id:
            from distr.core.db.kanban import KanbanLane, KanbanTicket

            ticket = db.get(KanbanTicket, int(run.ticket_id))
            if ticket:
                ticket.workflow_status = "waiting"
        db.commit()
    record_workflow_chat_event(
        run_id,
        "restart_recovery_available",
        status="waiting",
        step_id=int(step_id),
        summary="The active step was interrupted and can resume from its durable checkpoint.",
    )
    return True


def _finalize_development_chat_turn(
    chat_id: Optional[int], status: str, run_result: Dict[str, Any], *, turn_id: Optional[int],
    expected_root_scope: tuple[int, int | None] | None = None,
) -> bool:
    """Close a linked Development turn and put its result in the transcript."""
    if not chat_id or turn_id is None:
        return False
    try:
        from distr.core.chat_turns import complete_turn, terminal_turn
        from distr.core.workflow_engine.agent_bridge import WorkflowAgentBridge

        report = WorkflowAgentBridge._generate_report(run_result)
        terminal_status = (status or "failed").strip().lower()
        scope = {} if expected_root_scope is None else {"expected_root_scope": expected_root_scope}
        if terminal_status == "completed":
            run_id = run_result.get("run_id")
            provenance = {"transcript_workflow_run_id": run_id} if type(run_id) is int and run_id > 0 else {}
            return complete_turn(chat_id, turn_id=turn_id, display_text=report,
                                 transcript_notice=report, **provenance, **scope) is not None
        else:
            return terminal_turn(
                chat_id,
                "turn_cancelled" if terminal_status == "cancelled" else "turn_failed",
                turn_id=turn_id,
                summary=report,
                transcript_notice=report,
                **scope,
            ) is not None
    except Exception:
        logger.exception("Could not finalize Development chat %s", chat_id)
        return False


def _deliver_run_reply(ticket_id: int, result_text: str | list[str], *, previous_packets: list[str] | None = None,
                       run_id: int | None = None,
                       workflow_id: int | None = None, chat_id: int | None = None,
                       turn_id: int | None = None, recovering: bool = False) -> dict:
    """Send the ticket's closing reply when the worker returned one.

    Deterministic and idempotent: the reply phase is contracted to return a
    ``reply_text:`` field, and delivery refuses to send the same reply twice.
    """
    try:
        from distr.core.workflow.reply_delivery import (
            deliver_ticket_reply,
            extract_reply_text,
            recover_prior_reply,
            recover_reply_review,
            terminal_reply_scope,
        )

        reply_text = extract_reply_text(result_text)
        context = {'run_id': run_id, 'workflow_id': workflow_id,
                   'chat_id': chat_id, 'turn_id': turn_id}
        if run_id is not None:
            with get_session() as db:
                db.connection().exec_driver_sql('BEGIN IMMEDIATE')
                run = db.get(AutoWorkflowRun, int(run_id))
                if run is None or run.workflow_id != workflow_id or run.ticket_id != int(ticket_id) or run.chat_id != chat_id:
                    return {'delivered': False, 'reason': 'Closing reply workflow scope changed.'}
                data = json.loads(run.run_data or '{}')
                prior_reply = data.get('reply_delivery')
                if isinstance(prior_reply, dict) and (
                    prior_reply.get('delivered') is True or prior_reply.get('unconfirmed') is True
                    or (prior_reply.get('pending_approval') is True
                        and (prior_reply.get('approval_request_id') or prior_reply.get('telegram_flow_key')))
                ):
                    # A parser change can produce a new body and therefore a
                    # different delivery key. Keep the run's prior send outcome.
                    return prior_reply
                if reply_text and 'terminal_reply_scope' in data:
                    from distr.core.db.kanban import KanbanTicket

                    expected = data['terminal_reply_scope']
                    if not expected or expected != terminal_reply_scope(db, db.get(KanbanTicket, ticket_id)):
                        return {'delivered': False, 'scope_changed': True,
                                'reason': 'The ticket or reply source changed after workflow completion.'}
                if 'development_turn_id' in data:
                    # Use the launch turn even if the user has already moved
                    # on to another instruction in this Development thread.
                    context['turn_id'] = data['development_turn_id']
                retained_context = data.get('closing_reply_context')
                if isinstance(retained_context, dict):
                    if any(retained_context.get(key) != context[key] for key in ('run_id', 'workflow_id', 'chat_id')):
                        return {'delivered': False, 'reason': 'Closing reply review scope changed.'}
                    context = retained_context
                    packets = previous_packets or (result_text if isinstance(result_text, list) else [])
                    recovered = recover_prior_reply(db, run, packets, reply_text, workflow=context)
                    if recovered is not None:
                        return recovered
                    if recovering:
                        review = recover_reply_review(db, run, context)
                        if review is not None:
                            return review
                elif reply_text:
                    data['closing_reply_context'] = context
                    run.run_data = json.dumps(data, default=str)
                    db.commit()
        if not reply_text:
            return {'delivered': False, 'reason': 'No closing reply was returned.'}
        outcome = deliver_ticket_reply(int(ticket_id), reply_text, approval_context=context)
        if outcome.get('duplicate') and outcome.get('receipt_matches') and outcome.get('delivery_status') == 'sent':
            # The provider already acknowledged this exact reply. Rebuild the
            # receipt even if the previous finalization stopped before saving it.
            return {'delivered': True, 'unconfirmed': False, 'channel': outcome['channel'],
                    'target': outcome['target'], 'body': outcome['body'], 'result': outcome['result']}
        request_id = (outcome.get('detail') or {}).get('request_id')
        if request_id:
            outcome['approval_request_id'] = request_id
        if outcome.get("delivered"):
            logger.info(
                "Delivered closing reply for ticket %s via %s",
                ticket_id,
                outcome.get("channel"),
            )
        elif outcome.get("pending_approval"):
            logger.info("Closing reply for ticket %s is waiting on approval", ticket_id)
        else:
            logger.debug(
                "Closing reply for ticket %s not delivered: %s",
                ticket_id,
                outcome.get("reason") or outcome,
            )
        return outcome
    except Exception:
        logger.debug("Closing reply delivery failed for ticket %s", ticket_id, exc_info=True)
        return {'delivered': False, 'reason': 'Closing reply delivery could not be prepared.'}


def _terminal_reply_review_unavailable(receipt: dict) -> bool:
    reply = receipt.get("reply_delivery")
    return bool(isinstance(reply, dict) and reply.get("pending_approval") is True
                and not (reply.get("approval_request_id") or reply.get("telegram_flow_key")))


def _record_terminal_receipt(run_id: int, workflow_id: int, status: str, *, recovering=False):
    steps_summary: List[dict] = []
    board_id: Optional[int] = None
    ticket_id: Optional[int] = None
    project_id: Optional[int] = None
    chat_id: Optional[int] = None
    turn_id: Optional[int] = None
    result_packet: Dict[str, Any] = {}
    validation_records: List[dict] = []
    worker_output: List[str] = []
    previous_packets: List[str] = []
    approval_definition_changed = False
    ticket_lifecycle_committed = False
    terminal_warning = ""
    cancel_source = "unknown"
    try:
        with get_session() as db:
            run_rec = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
            if recovering and (run_rec is None or run_rec.workflow_id != workflow_id or run_rec.status != status):
                return None
            if run_rec:
                board_id = run_rec.board_id
                ticket_id = run_rec.ticket_id
                chat_id = int(run_rec.chat_id) if run_rec.chat_id else None
                try:
                    run_data = json.loads(run_rec.run_data or "{}") or {}
                except Exception:
                    run_data = {}
                if isinstance(run_data, dict):
                    cancel_source = run_data.get("cancel_source", "unknown")
                    approval_definition_changed = run_data.get("approval_definition_changed") is True
                    terminal_warning = str(run_data.get("terminal_warning") or "").strip()
                    ticket_lifecycle_committed = (
                        "queue_handoff_pending" in run_data or run_data.get("queue_handoff_finished") is True
                    )
                    launch_turn = run_data.get("development_turn_id")
                    if type(launch_turn) is int and launch_turn > 0:
                        turn_id = launch_turn
                if recovering and (not isinstance(run_data, dict) or run_data.get("terminal_receipt_pending") != status):
                    return None
                project_id_raw = run_data.get("project_id") if isinstance(run_data, dict) else None
                project_id = int(project_id_raw) if str(project_id_raw or "").isdigit() else None
                result_packet = dict(run_data.get("result_packet") or {}) if isinstance(run_data, dict) else {}
            step_results = (
                db.query(AutoWorkflowStepResult)
                .filter(AutoWorkflowStepResult.run_id == run_id)
                .order_by(AutoWorkflowStepResult.created_at, AutoWorkflowStepResult.id)
                .all()
            )
            for sr in step_results:
                step_obj = sr.step
                output = str(sr.agent_response or "")
                previous_packets.append(output)
                if str(sr.status or "").lower() in {"passed", "completed"}:
                    worker_output.append(output)
                steps_summary.append({
                    "title": step_obj.name if step_obj else f"Step {sr.step_id}",
                    "status": sr.status,
                    "result": truncate_step_summary(sr.agent_response or "", sr.status or ""),
                })
    except Exception:
        logger.debug("Could not load step results for run %d", run_id)
        if recovering:
            return None

    # Close the loop with the person who raised the ticket, exactly once.
    reply_outcome = None
    if str(status or "").lower() == "completed" and ticket_id:
        reply_outcome = _deliver_run_reply(int(ticket_id), worker_output,
            previous_packets=previous_packets,
            run_id=run_id, workflow_id=workflow_id, chat_id=chat_id, turn_id=turn_id, recovering=recovering)

    try:
        from distr.core.orchestrator import list_validation_records

        validation_records = list_validation_records(run_id=run_id, limit=10)
    except Exception:
        logger.debug("Could not load validation records for run %d", run_id)

    run_result = build_workflow_run_receipt(
        run_id=run_id,
        workflow_id=workflow_id,
        status=status,
        steps_summary=steps_summary,
        board_id=board_id,
        ticket_id=ticket_id,
        project_id=project_id,
        validation_records=validation_records,
        result_packet=result_packet,
    )
    if status == "cancelled":
        run_result["cancel_source"] = cancel_source

    run_result["session_id"] = workflow_id
    if terminal_warning:
        run_result["terminal_warning"] = terminal_warning
    if reply_outcome is not None:
        run_result['reply_delivery'] = reply_outcome
    try:
        with get_session() as db:
            if db.get_bind().dialect.name == "sqlite":
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            run_rec = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
            if run_rec:
                try:
                    run_data = json.loads(run_rec.run_data or "{}") or {}
                except Exception:
                    run_data = {}
                if not isinstance(run_data, dict):
                    run_data = {}
                if recovering and (run_rec.workflow_id != workflow_id or run_rec.status != status
                                   or run_data.get("terminal_receipt_pending") != status):
                    return None
                # A user can approve immediately while finalization is still
                # building the receipt. Keep that newer, matching decision.
                latest_reply = run_data.get('reply_delivery')
                if (reply_outcome and isinstance(latest_reply, dict)
                        and reply_outcome.get('approval_request_id')
                        and latest_reply.get('approval_request_id') == reply_outcome['approval_request_id']):
                    run_result['reply_delivery'] = latest_reply
                if (reply_outcome and reply_outcome.get('duplicate') and 'body' in reply_outcome
                        and isinstance(latest_reply, dict) and latest_reply.get('delivered')
                        and all(latest_reply.get(field) == reply_outcome.get(field)
                                for field in ('channel', 'target', 'body'))):
                    run_result['reply_delivery'] = latest_reply
                if 'reply_delivery' in run_result:
                    run_data['reply_delivery'] = run_result['reply_delivery']
                if (type(chat_id) is int and type(turn_id) is int and not run_data.get("terminal_receipt")
                        and run_rec.chat_id == chat_id and run_data.get("development_turn_id") == turn_id):
                    from distr.core.db import Chat

                    root = db.get(Chat, chat_id)
                    if root is not None and root.parent_id is None:
                        run_data["terminal_turn_pending"] = {
                            "status": status, "chat_id": chat_id, "turn_id": turn_id,
                            "project_id": project_id if project_id is not None else root.project_id,
                        }
                run_data["terminal_receipt"] = run_result
                if (run_data.get("terminal_receipt_pending") == status
                        and not _terminal_reply_review_unavailable(run_result)):
                    run_data.pop("terminal_receipt_pending")
                run_rec.run_data = json.dumps(run_data, default=str)
                db.commit()
    except Exception:
        logger.debug("Could not persist terminal receipt for run %d", run_id, exc_info=True)
        if recovering:
            return None

    return run_result, chat_id, turn_id, approval_definition_changed, ticket_lifecycle_committed


def _publish_saved_workflow_turn(run_id: int, resume_queue: bool = False) -> None:
    """Publish the receipt to its launch turn, then acknowledge the saved work."""
    with get_session() as db:
        run = db.get(AutoWorkflowRun, run_id)
        if run is None or run.status not in {"completed", "failed", "cancelled"}:
            return
        status, workflow_id = run.status, run.workflow_id
        try:
            data = json.loads(run.run_data or "{}")
        except (TypeError, ValueError):
            return
        if not isinstance(data, dict):
            return
        scope, receipt = data.get("terminal_turn_pending"), data.get("terminal_receipt")
        valid = (
            isinstance(scope, dict) and isinstance(receipt, dict) and scope.get("status") == status
            and type(scope.get("chat_id")) is int and scope["chat_id"] == run.chat_id
            and type(scope.get("turn_id")) is int and scope["turn_id"] == data.get("development_turn_id")
            and "project_id" in scope
            and (scope["project_id"] is None or type(scope["project_id"]) is int)
            and receipt.get("project_id") in (None, scope["project_id"])
            and (receipt.get("run_id"), receipt.get("workflow_id"), receipt.get("status"))
                == (run_id, workflow_id, status)
        )
    if valid and _finalize_development_chat_turn(
        scope["chat_id"], status, receipt, turn_id=scope["turn_id"],
        expected_root_scope=(scope["chat_id"], scope["project_id"]),
    ):
        try:
            with get_session() as db:
                run = lock_step_result_run(db, run_id)
                if run is not None and run.workflow_id == workflow_id and run.status == status:
                    data = json.loads(run.run_data or "{}")
                    if isinstance(data, dict) and data.get("terminal_turn_pending") == scope:
                        data.pop("terminal_turn_pending")
                        run.run_data = json.dumps(data)
                        db.commit()
        except Exception:
            logger.warning("Could not acknowledge the published turn for workflow run %s", run_id, exc_info=True)
    if resume_queue:
        _complete_ticket_queue_handoff(run_id, workflow_id)


def _recover_terminal_receipt(run_id: int, workflow_id: int, status: str, resume_queue: bool) -> None:
    _finalize_operator_control(run_id, status)
    # The local approval endpoint may still be starting. Retry only a review
    # without a durable request, never a claimed or unconfirmed delivery.
    for delay in (0, 0.25, 1):
        if delay:
            time.sleep(delay)
        result = _record_terminal_receipt(run_id, workflow_id, status, recovering=True)
        if result is None or not _terminal_reply_review_unavailable(result[0]):
            break
    if result is not None:
        _, _, turn_id, _, _ = result
        if turn_id is not None:
            _publish_saved_workflow_turn(run_id)
    if resume_queue:
        _complete_ticket_queue_handoff(run_id, workflow_id)


def _finalize_operator_control(run_id: int, status: str) -> None:
    try:
        from distr.core.workflow.run_control import finalize_run_control

        finalize_run_control(run_id, status)
    except Exception:
        logger.exception("Could not save workflow stop report for run %s", run_id)


def _finalize_terminal_run(run_id: int, workflow_id: int, status: str) -> None:
    """Clean up resources and notify the bridge when a run reaches terminal status."""
    _finalize_operator_control(run_id, status)
    _cleanup_run(run_id)
    run_result, chat_id, turn_id, approval_definition_changed, ticket_lifecycle_committed = (
        _record_terminal_receipt(run_id, workflow_id, status)
    )

    try:
        from distr.core.automation.store import sync_finished_workflow_automation_run

        with get_session() as db:
            linked_run = db.get(AutoWorkflowRun, run_id)
            if linked_run is not None:
                sync_finished_workflow_automation_run(db, linked_run)
    except Exception:
        logger.exception("Could not sync automation history for workflow run %s", run_id)

    if turn_id is not None:
        _publish_saved_workflow_turn(run_id)

    # Sync terminal status back to the linked ticket so the board always
    # reflects the actual workflow outcome without waiting for a lane move.
    # Keep this authoritative lifecycle write independent from audit/time
    # telemetry: a locked or malformed telemetry row must never strand a
    # completed ticket in In Progress.
    try:
        with get_session() as db:
            run_rec = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
            if run_rec and run_rec.ticket_id and not ticket_lifecycle_committed:
                from distr.core.db.kanban import KanbanTicket
                ticket = db.query(KanbanTicket).filter(
                    KanbanTicket.id == run_rec.ticket_id
                ).first()
                if ticket:
                    terminal_status = (status or "completed").strip().lower()
                    ticket.workflow_status = status
                    if terminal_status == "completed":
                        # Automated work stops at QA. Only a human may accept
                        # the ticket and move it from QA to Complete.
                        from distr.core.kanban.lifecycle import move_ticket_to_delivery_lane

                        move_ticket_to_delivery_lane(
                            db,
                            int(run_rec.ticket_id),
                            "QA",
                        )
                    db.commit()
    except Exception:
        logger.error("Could not sync workflow_status to ticket for run %d", run_id, exc_info=True)

    # Terminal audit and elapsed-time records are useful evidence, but they are
    # deliberately best-effort and run only after the lifecycle commit above.
    try:
        with get_session() as db:
            run_rec = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
            if run_rec and run_rec.ticket_id:
                terminal_status = (status or "completed").strip().lower()
                append_ticket_audit_entry(
                    db,
                    ticket_id=int(run_rec.ticket_id),
                    run_id=run_id,
                    step_id=run_rec.current_step_id,
                    step_result_id=None,
                    execution_lane="workflow",
                    status=terminal_status,
                    final_verdict="pass" if terminal_status == "completed" else "needs_changes",
                    summary=f"Run finished: {terminal_status}",
                    details=f"Workflow run {run_id} finished with status {terminal_status}.",
                )
                try:
                    from distr.core.kanban.ticket_workflow_engagement import (
                        record_ticket_workflow_elapsed,
                    )

                    warning = ""
                    try:
                        run_data = json.loads(run_rec.run_data or "{}") or {}
                        warning = str(run_data.get("terminal_warning") or "")
                    except Exception:
                        run_data = {}
                    record_ticket_workflow_elapsed(
                        ticket_id=int(run_rec.ticket_id),
                        run_id=run_id,
                        status=status,
                        warning=warning,
                    )
                except Exception:
                    logger.debug("Could not record ticket workflow elapsed time", exc_info=True)
                db.commit()
    except Exception:
        logger.debug("Could not persist terminal ticket telemetry for run %d", run_id, exc_info=True)

    # A ticket created from WhatsApp keeps its source relationship through the
    # run. Successful work opens verification → deploy assist → (only then) an
    # unsent client draft Telegram review; failed work records the failure
    # without pretending a reply is ready.
    try:
        with get_session() as db:
            lifecycle_run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
            lifecycle_ticket_id = int(lifecycle_run.ticket_id) if lifecycle_run and lifecycle_run.ticket_id else None
        if lifecycle_ticket_id:
            from distr.core.kanban.whatsapp_work_lifecycle import notify_post_completion

            result_summary = ""
            if isinstance(run_result, dict):
                packet = run_result.get("result_packet") or {}
                if isinstance(packet, dict):
                    result_summary = str(packet.get("human_summary") or packet.get("summary") or "")
                if not result_summary:
                    completed_steps = run_result.get("steps_summary") or []
                    if completed_steps:
                        result_summary = str((completed_steps[-1] or {}).get("result") or "")
            elif run_result:
                result_summary = str(run_result)
            # verify → learn (if rejected) → deploy assist → client draft
            notify_post_completion(
                ticket_id=lifecycle_ticket_id,
                run_id=run_id,
                status=status,
                result_summary=result_summary[:1200],
            )
    except Exception:
        logger.exception("Could not prepare WhatsApp completion draft for run %d", run_id)

    # Jira-sourced tickets get a Telegram approval gate before any Jira writeback.
    try:
        with get_session() as db:
            jira_run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
            jira_ticket_id = int(jira_run.ticket_id) if jira_run and jira_run.ticket_id else None
        if jira_ticket_id:
            from distr.core.kanban.jira_work_lifecycle import (
                notify_telegram_jira_review,
                prepare_completed_jira_review,
            )

            result_summary = ""
            if isinstance(run_result, dict):
                packet = run_result.get("result_packet") or {}
                if isinstance(packet, dict):
                    result_summary = str(packet.get("human_summary") or packet.get("summary") or "")
                if not result_summary:
                    completed_steps = run_result.get("steps_summary") or []
                    if completed_steps:
                        result_summary = str((completed_steps[-1] or {}).get("result") or "")
            elif run_result:
                result_summary = str(run_result)
            jira_review = prepare_completed_jira_review(
                ticket_id=jira_ticket_id,
                run_id=run_id,
                status=status,
                result_summary=result_summary[:1200],
            )
            if jira_review:
                notify_telegram_jira_review(jira_review)
            # Optional auto status transition (default cautious/off).
            try:
                from distr.core.settings import load_settings_from_db

                settings = load_settings_from_db() or {}
                auto_key = str(settings.get("jira_auto_transition_on_cli_complete") or "").strip().lower()
                if auto_key in {"1", "true", "yes", "on"} and str(status or "").lower() == "completed":
                    from distr.core.kanban.jira_work_lifecycle import maybe_auto_transition_jira_on_complete

                    maybe_auto_transition_jira_on_complete(
                        ticket_id=int(jira_ticket_id),
                        run_id=int(run_id),
                        target_status=str(settings.get("jira_auto_transition_target_status") or "Done"),
                    )
            except Exception:
                logger.debug("Jira auto-transition skipped", exc_info=True)
    except Exception:
        logger.exception("Could not prepare Jira completion review for run %d", run_id)

    try:
        from distr.core.workflow_engine.agent_bridge import WorkflowAgentBridge
        WorkflowAgentBridge().on_workflow_completed(workflow_id, run_result)
    except Exception:
        logger.error("WorkflowAgentBridge notification failed for run %d", run_id, exc_info=True)

    if status == "completed":
        _complete_ticket_queue_handoff(run_id, workflow_id)
    if chat_id and not approval_definition_changed:
        try:
            from distr.core.workflow.development_harness import _start_next_queued_instruction

            _start_next_queued_instruction(int(chat_id))
        except Exception:
            logger.exception("Could not start queued Development instruction after workflow run %d", run_id)


def _ticket_group_common_metadata(metadata) -> dict:
    """Keep ticket identity and routing out of metadata shared by the group."""
    if not isinstance(metadata, dict):
        return {}
    ticket_fields = {
        "chat_id", "development_turn_id", "workflow_id",
        "project_id", "project_name", "project_folder", "project_description",
        "board_id", "board_name", "board_source", "board_key", "board_provider",
        "board_ticket_key", "ticket_id", "ticket_title", "lane_name", "priority",
        "ticket_workflow_brief", "execution_route", "thread_route", "step_routes",
    }
    return {key: value for key, value in metadata.items() if key not in ticket_fields}


def _queue_already_advanced(db, workflow_id: int, predecessor_id: int) -> bool:
    from sqlalchemy import case, func

    data = case((func.json_valid(AutoWorkflowRun.run_data) == 1, AutoWorkflowRun.run_data), else_="{}")
    return any(db.query(AutoWorkflowRun).with_entities(AutoWorkflowRun.id).filter(
        AutoWorkflowRun.workflow_id == workflow_id,
        AutoWorkflowRun.id > predecessor_id,
        func.json_extract(data, "$.auto_queued_from_run_id") == predecessor_id,
    ).limit(1))


def _ticket_queue_handoff_scope(ticket):
    lane = ticket.lane if ticket is not None else None
    if lane is None or lane.board is None:
        return None
    return {
        "ticket_id": ticket.id,
        "board_id": lane.board_id,
        "project_id": ticket.linked_project_id or lane.board.default_project_id,
        "linked_workflow_id": ticket.linked_workflow_id,
        "queue_position": int(ticket.workflow_queue_position or 0),
    }


def _queue_handoff_matches(ticket, data):
    scope = data.get("queue_handoff_pending")
    return (isinstance(scope, dict) and scope == _ticket_queue_handoff_scope(ticket)
            and ticket.workflow_status == "completed")


def _complete_ticket_queue_handoff(run_id: int, workflow_id: int) -> None:
    # The successor is deduplicated under the admission writer transaction.
    # Keep the marker until the handoff returns so a crash can retry it.
    if _maybe_auto_start_next_queued_ticket(run_id, workflow_id) is False:
        return
    with get_session() as db:
        run = lock_step_result_run(db, run_id)
        if run is None or run.workflow_id != workflow_id or run.status != "completed":
            return
        try:
            data = json.loads(run.run_data or "{}")
        except (TypeError, ValueError):
            return
        if isinstance(data, dict) and "queue_handoff_pending" in data:
            data.pop("queue_handoff_pending")
            data["queue_handoff_finished"] = True
            run.run_data = json.dumps(data)
            db.commit()


def _queued_run_scope_error(db, run, metadata, *, lock_ticket=False):
    from distr.core.db.kanban import KanbanTicket
    from distr.core.workflow.ticket_dispatch import implicit_queue_ticket_error, ticket_group_scope_error

    if not isinstance(metadata, dict) or metadata.get("source_type") != "workflow_queue":
        return "The saved queue scope is unavailable."
    ticket = db.get(KanbanTicket, run.ticket_id, with_for_update=lock_ticket,
                    populate_existing=lock_ticket) if run.ticket_id is not None else None
    scope = metadata.get("ticket_group_scope")
    if isinstance(scope, dict):
        return ticket_group_scope_error(ticket, run.workflow_id, scope, automatic=True)
    return implicit_queue_ticket_error(ticket, run.workflow_id, run.board_id, metadata.get("project_id"))


def _stop_queued_run_if_scope_changed(
    db, run, metadata, *, claimed_step_id=None, accepting_result=False, running_worker=False,
):
    reason = _queued_run_scope_error(db, run, metadata, lock_ticket=True)
    if not reason:
        return None
    if not isinstance(metadata, dict) or metadata.get("source_type") != "workflow_queue":
        metadata = {"source_type": "workflow_queue"}
    if running_worker:
        warning = f"The queued run stopped while its worker was active. {reason}"
    elif accepting_result:
        warning = f"The queued worker result was withheld. {reason}"
    else:
        warning = f"The queued run stopped before dispatching its next step. {reason}"
    metadata.update(queue_scope_changed=True, terminal_warning=warning)
    metadata.pop("early_ide_completion", None)
    metadata.pop("queue_terminal_pending", None)
    run.run_data = json.dumps(metadata)
    run.status = "failed"
    run.completed_at = utc_now_naive()
    run_id = run.id
    if claimed_step_id is not None:
        # The same step definition can be active in another run.
        step = db.get(AutoWorkflowStep, claimed_step_id, with_for_update=True)
        other_run = db.query(AutoWorkflowRun.id).filter(
            AutoWorkflowRun.id != run_id,
            AutoWorkflowRun.current_step_id == claimed_step_id,
            AutoWorkflowRun.status.in_(("running", "waiting")),
        ).first()
        if step and step.status == "running" and other_run is None:
            step.status = "failed" if accepting_result or running_worker else "pending"
    db.commit()
    _cleanup_run(run_id)
    increment_workflow_updated()
    return {"status": "failed", "error": warning}


def _recheck_queued_run_scope(
    run_id: int, *, claimed_step_id: int | None = None, accepting_result: bool = False,
    running_worker: bool = False,
) -> dict | None:
    with get_session() as db:
        if running_worker:
            current = db.get(AutoWorkflowRun, run_id)
            if (current is not None and current.current_step_id == claimed_step_id
                    and accepts_step_result(current, claimed_step_id)):
                try:
                    metadata = json.loads(current.run_data or "{}")
                except (TypeError, ValueError):
                    metadata = None
                if not _queued_run_scope_error(db, current, metadata):
                    return None
        run = lock_step_result_run(db, run_id)
        if run is None or run.status not in {"running", "waiting"}:
            return {"success": False, "status": run.status if run else "missing", "ignored": True}
        if claimed_step_id is not None and run.current_step_id != claimed_step_id:
            return {"success": False, "status": run.status, "ignored": True}
        try:
            metadata = json.loads(run.run_data or "{}")
        except (TypeError, ValueError):
            metadata = None
        return _stop_queued_run_if_scope_changed(
            db, run, metadata, claimed_step_id=claimed_step_id, accepting_result=accepting_result,
            running_worker=running_worker,
        )


def _record_ticket_queue_hold(
    workflow_id: int, run_id: int, ticket_id: int, reason: str, *, board_id=None, project_id=None,
) -> None:
    logger.info("Queue auto-advance held for workflow %s after run %s: ticket %s (%s)",
                workflow_id, run_id, ticket_id, reason)
    try:
        from distr.core.initiative.outcome_flow import audit

        scope = {"workflow_id": workflow_id, "run_id": run_id, "ticket_id": ticket_id}
        if board_id is not None:
            scope["board_id"] = int(board_id)
        if project_id is not None:
            scope["project_id"] = int(project_id)
        audit("workflow_queue_held", orchestrator_scope=scope, previous_run_id=run_id,
              reason=reason, summary=reason, status="held")
    except Exception:
        logger.debug("Could not record queue hold for run %s", run_id, exc_info=True)


def _maybe_auto_start_next_queued_ticket(run_id: int, workflow_id: int) -> bool | None:
    """In sequential mode, start the next queued ticket after a successful run."""
    from sqlalchemy import and_, func, or_
    from distr.core.workflow.ticket_dispatch import IMPLICIT_QUEUE_TERMINAL, compact_ticket_run_ref, hydrate_ticket_run_ref

    try:
        with get_session() as db:
            run_rec = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
            wf = db.query(AutoWorkflow).filter(AutoWorkflow.id == workflow_id).first()
            if not run_rec or run_rec.status != "completed" or not wf or not run_rec.ticket_id:
                return
            run_settings = _workflow_run_settings(wf)
            if run_settings.get("execution_mode") != "sequential":
                return
            if _queue_already_advanced(db, workflow_id, run_id):
                return
            from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket

            current_ticket = db.query(KanbanTicket).filter(
                KanbanTicket.id == int(run_rec.ticket_id)
            ).first()
            if not current_ticket:
                return
            try:
                run_data = json.loads(run_rec.run_data or "{}")
            except Exception:
                run_data = {}
            if (not isinstance(run_data, dict) or run_data.get("skip_ticket_queue_advance") is True
                    or run_data.get("queue_handoff_finished") is True):
                return
            if "queue_handoff_pending" in run_data and not _queue_handoff_matches(current_ticket, run_data):
                logger.info("Queue handoff from run %s stopped because its completed ticket changed", run_id)
                return
            group_items = (
                run_data.get("ticket_group_items")
                if isinstance(run_data.get("ticket_group_items"), list)
                else []
            )
            group_index = int(run_data.get("ticket_group_index") or 0)
            if group_items and group_index + 1 >= len(group_items):
                return
            if group_items and group_index + 1 < len(group_items):
                next_item = group_items[group_index + 1]
                if not isinstance(next_item, dict) or next_item.get("ticket_id") is None:
                    return
                try:
                    hydrated = hydrate_ticket_run_ref(next_item, workflow_id, automatic=True)
                except ValueError as exc:
                    _record_ticket_queue_hold(workflow_id, run_id, int(next_item["ticket_id"]), str(exc),
                                              board_id=next_item.get("board_id"), project_id=next_item.get("project_id"))
                    return
                next_ticket_id = int(hydrated["ticket_id"])
                board_id = hydrated.get("board_id")
                run_metadata = dict(hydrated.get("run_metadata") or {})
                common_metadata = _ticket_group_common_metadata(run_data.get("ticket_group_common_metadata"))
                run_metadata.update(common_metadata)
                run_metadata.update({
                    "ticket_group_id": run_data.get("ticket_group_id"),
                    "ticket_group_scope": compact_ticket_run_ref(next_item),
                    "ticket_group_index": group_index + 1,
                    "ticket_group_size": len(group_items),
                    "ticket_group_items": group_items,
                    "ticket_group_common_metadata": common_metadata,
                    "auto_queued_from_run_id": run_id,
                })
                group_context = str(hydrated.get("context") or "").strip() or None
                next_group_item = {
                    "ticket_id": next_ticket_id,
                    "board_id": int(board_id) if board_id is not None else None,
                    "context": group_context,
                    "run_metadata": run_metadata,
                }
            else:
                next_group_item = None
            current_pos = int(current_ticket.workflow_queue_position or 0)
            queue_board_id = run_rec.board_id or getattr(getattr(current_ticket, "lane", None), "board_id", None)
            next_ticket = None
            if next_group_item is None:
                if queue_board_id is None:
                    return
                position = func.coalesce(KanbanTicket.workflow_queue_position, 0)
                next_ticket = (
                    db.query(KanbanTicket)
                    .join(KanbanLane, KanbanTicket.lane_id == KanbanLane.id)
                    .join(KanbanBoard, KanbanLane.board_id == KanbanBoard.id)
                    .filter(
                        KanbanTicket.linked_workflow_id == workflow_id,
                        KanbanTicket.merged_into_ticket_id.is_(None),
                        or_(position > current_pos,
                            and_(position == current_pos, KanbanTicket.id > run_rec.ticket_id)),
                        KanbanLane.board_id == int(queue_board_id),
                        func.lower(func.trim(KanbanLane.name)) != DELIVERY_DONE_LANE.lower(),
                        func.lower(func.trim(func.coalesce(KanbanTicket.workflow_status, ""))).notin_(
                            IMPLICIT_QUEUE_TERMINAL
                        ),
                    )
                    .order_by(position.asc(), KanbanTicket.id.asc())
                    .with_entities(
                        KanbanTicket.id,
                        func.coalesce(KanbanTicket.linked_project_id, KanbanBoard.default_project_id).label("project_id"),
                    )
                    .first()
                )
            if next_group_item is None and not next_ticket:
                return
            if next_group_item is not None:
                next_ticket_id = next_group_item["ticket_id"]
                board_id = next_group_item["board_id"]
                group_context = next_group_item["context"]
                run_metadata = next_group_item["run_metadata"]
            else:
                next_ticket_id = int(next_ticket.id)
                board_id = int(queue_board_id)
                selected_project_id = next_ticket.project_id

        if next_group_item is None:
            audit_scope = {"board_id": board_id, "project_id": selected_project_id}
            try:
                hydrated = hydrate_ticket_run_ref({
                    "ticket_id": next_ticket_id, "board_id": board_id, "project_id": selected_project_id,
                }, workflow_id)
            except ValueError as exc:
                _record_ticket_queue_hold(workflow_id, run_id, next_ticket_id, str(exc), **audit_scope)
                return
            if hydrated.get("board_id") != board_id:
                _record_ticket_queue_hold(workflow_id, run_id, next_ticket_id,
                                          "The queued ticket is no longer on its selected board.", **audit_scope)
                return
            group_context = hydrated.get("context") or None
            run_metadata = {**(hydrated.get("run_metadata") or {}), "auto_queued_from_run_id": run_id}
            if str(run_metadata.get("project_id") or "") != str(selected_project_id or ""):
                _record_ticket_queue_hold(workflow_id, run_id, next_ticket_id,
                                          "The queued ticket is no longer assigned to its selected project.", **audit_scope)
                return
        else:
            group_scope = run_metadata["ticket_group_scope"]
            audit_scope = {"board_id": group_scope.get("board_id", board_id),
                           "project_id": group_scope.get("project_id", run_metadata.get("project_id"))}

        try:
            # Initiative: the queue doesn't start set-aside work on its own (ignored project or client).
            from distr.core.initiative.attention import ticket_hold_reason

            held = ticket_hold_reason(int(next_ticket_id))
        except Exception:
            held = ""
        if held:
            _record_ticket_queue_hold(workflow_id, run_id, next_ticket_id, held, **audit_scope)
            return

        from distr.core.workflow.work_dispatch import dispatch_work_item

        result = dispatch_work_item(
            workflow_id=int(workflow_id),
            context=group_context,
            board_id=board_id,
            ticket_id=int(next_ticket_id),
            source_type="workflow_queue",
            source_ref=f"run:{int(run_id)}:next:{int(next_ticket_id)}",
            run_metadata=run_metadata or None,
            dispatch_async=True,
            _session_provider=get_session,
        )
        if result.get("error"):
            if result.get("status") == "blocked":
                _record_ticket_queue_hold(workflow_id, run_id, next_ticket_id, str(result["error"]), **audit_scope)
                return
            logger.info(
                "Queue auto-advance skipped for workflow %s after run %s: %s",
                workflow_id,
                run_id,
                result.get("error"),
            )
            return None if result.get("status") == "already_dispatched" else False
        try:
            from distr.gui.web.kanban_events import increment_kanban_updated

            increment_kanban_updated(
                board_id=board_id,
                event_type="queue_auto_advance",
                payload={
                    "workflow_id": workflow_id,
                    "previous_run_id": run_id,
                    "next_run_id": result.get("run_id"),
                    "next_ticket_id": next_ticket_id,
                },
            )
        except Exception:
            logger.debug("Could not emit queue_auto_advance kanban event", exc_info=True)
    except Exception:
        logger.debug("Queue auto-advance failed for run %s", run_id, exc_info=True)
        return False


def start_workflow_ticket_group(
    workflow_id: int,
    ticket_items: List[Dict[str, Any]],
    *,
    run_metadata: Optional[Dict[str, Any]] = None,
    dispatch_async: bool = True,
) -> Dict[str, Any]:
    """Start an explicit group of ticket runs using the workflow queue policy."""
    normalized: List[Dict[str, Any]] = []
    seen: set[int] = set()
    for raw in ticket_items or []:
        if not isinstance(raw, dict) or raw.get("ticket_id") is None:
            continue
        ticket_id = int(raw["ticket_id"])
        if ticket_id in seen:
            continue
        seen.add(ticket_id)
        normalized.append({
            "ticket_id": ticket_id,
            "board_id": int(raw["board_id"]) if raw.get("board_id") is not None else None,
        })
    if not normalized:
        return {"error": "No valid tickets were supplied"}

    from distr.core.workflow.ticket_dispatch import hydrate_ticket_run_ref, snapshot_ticket_group_ref

    group_refs: List[tuple[int, Dict[str, Any]]] = []
    errors: List[Dict[str, Any]] = []
    with get_session() as db:
        workflow = db.query(AutoWorkflow).filter(AutoWorkflow.id == int(workflow_id)).first()
        if not workflow:
            return {"error": "Workflow not found"}
        from distr.core.workflow.step_validator import workflow_start_error
        error = workflow_start_error(workflow)
        if error:
            return {"error": error}
        mode = _workflow_run_settings(workflow)["execution_mode"]
        for index, item in enumerate(normalized):
            try:
                group_refs.append((index, snapshot_ticket_group_ref(db, item, int(workflow_id))))
            except ValueError as exc:
                if mode == "sequential":
                    return {"error": str(exc)}
                errors.append({"ticket_id": item["ticket_id"], "error": str(exc)})

    group_id = uuid4().hex
    to_start = group_refs if mode == "parallel" else group_refs[:1]
    started: List[Dict[str, Any]] = []
    common_metadata = _ticket_group_common_metadata(run_metadata)
    for index, ref in to_start:
        try:
            item = hydrate_ticket_run_ref(ref, int(workflow_id))
        except ValueError as exc:
            errors.append({"ticket_id": ref["ticket_id"], "error": str(exc)})
            continue
        metadata = dict(item["run_metadata"])
        metadata.update(common_metadata)
        metadata.update({
            "ticket_group_id": group_id,
            "ticket_group_scope": ref,
            "ticket_group_index": index,
            "ticket_group_size": len(normalized),
            "ticket_group_items": [item for _, item in group_refs] if mode == "sequential" else [],
            "ticket_group_common_metadata": common_metadata,
        })
        from distr.core.workflow.work_dispatch import dispatch_work_item

        result = dispatch_work_item(
            workflow_id=int(workflow_id),
            context=item["context"] or None,
            board_id=item["board_id"],
            ticket_id=item["ticket_id"],
            source_type="ticket_group",
            source_ref=f"group:{group_id}:ticket:{int(item['ticket_id'])}",
            run_metadata=metadata,
            dispatch_async=dispatch_async,
            _session_provider=get_session,
        )
        if result.get("error"):
            errors.append({"ticket_id": item["ticket_id"], "error": str(result["error"])})
        else:
            started.append({"ticket_id": item["ticket_id"], "run_id": result.get("run_id")})

    return {
        "success": bool(started),
        "group_id": group_id,
        "mode": mode,
        "ticket_count": len(normalized),
        "started": started,
        "errors": errors,
        "queued_count": (len(normalized) - len(started)) if mode == "sequential" and started else 0,
    }


def append_workflow_ticket_group(
    run_id: int,
    ticket_items: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Append explicitly selected tickets to a live sequential group.

    This is intentionally explicit: a second Run All request never silently joins
    unrelated work, while an orchestrator can repair an undersized handoff without
    cancelling the active ticket or losing its progress.
    """
    normalized: List[Dict[str, Any]] = []
    seen: set[int] = set()
    for raw in ticket_items or []:
        if not isinstance(raw, dict) or raw.get("ticket_id") is None:
            continue
        ticket_id = int(raw["ticket_id"])
        if ticket_id in seen:
            continue
        seen.add(ticket_id)
        normalized.append({
            "ticket_id": ticket_id,
            "board_id": int(raw["board_id"]) if raw.get("board_id") is not None else None,
            "context": str(raw.get("context") or ""),
            "run_metadata": dict(raw.get("run_metadata") or {}),
        })
    if not normalized:
        return {"error": "No valid tickets were supplied"}

    with get_session() as db:
        run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
        if not run:
            return {"error": "Workflow run not found"}
        if run.status not in {"running", "waiting"}:
            return {"error": f"Workflow run is not active (status: {run.status})"}
        workflow = db.query(AutoWorkflow).filter(AutoWorkflow.id == int(run.workflow_id)).first()
        if not workflow or _workflow_run_settings(workflow).get("execution_mode") != "sequential":
            return {"error": "Tickets can only be appended to an active sequential workflow group"}
        try:
            run_data = json.loads(run.run_data or "{}") or {}
        except Exception:
            run_data = {}
        group_items = run_data.get("ticket_group_items")
        group_items = list(group_items) if isinstance(group_items, list) else []
        existing_ids = {
            int(item["ticket_id"])
            for item in group_items
            if isinstance(item, dict) and item.get("ticket_id") is not None
        }
        if run.ticket_id and int(run.ticket_id) not in existing_ids:
            group_items.insert(0, {
                "ticket_id": int(run.ticket_id),
                "board_id": int(run.board_id) if run.board_id is not None else None,
            })
            existing_ids.add(int(run.ticket_id))
        from distr.core.workflow.ticket_dispatch import compact_ticket_run_ref, snapshot_ticket_group_ref

        group_items = [compact_ticket_run_ref(item) for item in group_items if isinstance(item, dict) and item.get("ticket_id") is not None]
        try:
            appended = [snapshot_ticket_group_ref(db, item, int(run.workflow_id))
                        for item in normalized if item["ticket_id"] not in existing_ids]
        except ValueError as exc:
            return {"error": str(exc)}
        group_items.extend(appended)
        run_data["ticket_group_id"] = run_data.get("ticket_group_id") or uuid4().hex
        run_data["ticket_group_items"] = group_items
        run_data["ticket_group_size"] = len(group_items)
        run.run_data = json.dumps(run_data, default=str)
        group_index = int(run_data.get("ticket_group_index") or 0)
        result = {
            "success": True,
            "run_id": int(run.id),
            "group_id": run_data["ticket_group_id"],
            "ticket_count": len(group_items),
            "appended_ticket_ids": [item["ticket_id"] for item in appended],
            "queued_count": max(0, len(group_items) - group_index - 1),
        }
    return result


def _clear_workflow_env() -> None:
    """Clear workflow run context environment variables and thread-local entry."""
    os.environ.pop("DECISIONS_WORKFLOW_RUN_ID", None)
    os.environ.pop("DECISIONS_WORKFLOW_STEP_ID", None)
    os.environ.pop("DECISIONS_WORKFLOW_ID", None)
    _clear_workflow_thread_env(threading.get_ident())


# ── Execution-level functions ───────────────────────────────────────
# Thin wrappers that callers (routes, scheduler, ticket board agent) import.


def start_workflow_run(
    workflow_id: int,
    context: Optional[str] = None,
    run_ctx: Optional["WorkflowRunContext"] = None,
    start_step_id: Optional[int] = None,
    board_id: Optional[int] = None,
    ticket_id: Optional[int] = None,
    run_metadata: Optional[Dict[str, Any]] = None,
    event_queue: Optional[Any] = None,
    dispatch_async: bool = False,
    *,
    save_prompt: bool = False,
    _approval_session=None,
    _approval_event=None,
) -> Dict[str, Any]:
    """Start a full workflow run.

    Creates a run record, spins up a WorkflowAgent, and dispatches the first step.

    Args:
        context: Free-form context string (legacy — prefer ``run_ctx``).
        run_ctx: Structured context from the parent session, including
                 recent conversation, user intent, and project linkage.
    """
    with (get_session() if _approval_session is None else nullcontext(_approval_session)) as db:
        from distr.core.planning.prerequisites import PlanPrerequisiteError, execution_ticket_id, require_plan_prerequisites
        from distr.core.planning.ownership import current_owner, owner_is_gone
        # Eligibility checks and insertion must share a writer transaction for
        # every entry point, including manual launches from another process.
        if _approval_session is None and db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        metadata_scope = run_metadata if isinstance(run_metadata, dict) else {}
        group_scope = metadata_scope.get("ticket_group_scope")
        if metadata_scope.get("source_type") in {"ticket_group", "workflow_queue"} and isinstance(group_scope, dict):
            from distr.core.db.kanban import KanbanTicket
            from distr.core.workflow.ticket_dispatch import ticket_group_scope_error

            if group_scope.get("ticket_id") != ticket_id:
                return {"status": "blocked", "error": "The queued ticket identity changed."}
            if group_scope.get("board_id", board_id) != board_id or (
                "project_id" in group_scope
                and str(group_scope["project_id"] or "") != str(metadata_scope.get("project_id") or "")
            ):
                return {"status": "blocked", "error": "The queued launch does not match its selected board or project."}
            queued_ticket = db.get(KanbanTicket, ticket_id, with_for_update=True) if ticket_id is not None else None
            error = ticket_group_scope_error(
                queued_ticket, workflow_id, group_scope, automatic=metadata_scope["source_type"] == "workflow_queue",
            )
            if error:
                return {"status": "blocked", "error": error}
        merged_project_id = None
        thread = None
        if metadata_scope.get('chat_id') is not None:
            from distr.core.chat import _chat_params
            from distr.core.db import Chat
            from distr.core.incoming.proposals import (
                MergeHandoffPending, ReviewedMergeAttachmentUnavailable, require_ready_merge_handoff,
            )

            thread = (db.get(Chat, int(metadata_scope['chat_id']), with_for_update=True)
                      if save_prompt else db.get(Chat, int(metadata_scope['chat_id'])))
            if thread is not None:
                try:
                    merge = require_ready_merge_handoff(
                        _chat_params(thread.params), thread.project_id, db=db, verify_attachments=True,
                    )
                except MergeHandoffPending as exc:
                    return {'success': False, 'status': 'blocked', 'error': str(exc)}
                except ReviewedMergeAttachmentUnavailable as exc:
                    return {'success': False, 'status': 'blocked', 'code': 'proposal_attachment_unavailable', 'error': str(exc)}
                if merge is not None:
                    merged_project_id = thread.project_id
                    for project_id in (metadata_scope.get("project_id"), getattr(run_ctx, "active_project_id", None)):
                        if project_id is not None and str(project_id) != str(merged_project_id):
                            return {
                                "success": False, "status": "blocked",
                                "code": "proposal_project_scope_changed",
                                "error": "This workflow must run in the merged proposal's reviewed project.",
                            }
        if save_prompt:
            from distr.core.workflow.development_threads import development_thread_metadata

            if (thread is None or thread.parent_id is not None
                    or thread.project_id != metadata_scope.get("expected_thread_project_id")
                    or str(development_thread_metadata(thread).get("workflow_id")) != str(workflow_id)):
                return {"status": "blocked", "error": "The Development thread's project or workflow changed. Refresh and retry."}
            if not (context or "").strip():
                return {"status": "blocked", "error": "A development instruction is required."}
        if metadata_scope.get("source_type") == "workflow_queue":
            predecessor_id = metadata_scope.get("auto_queued_from_run_id")
            if type(predecessor_id) is not int or predecessor_id <= 0:
                return {"error": "The queue advance has no valid predecessor."}
            predecessor = db.get(AutoWorkflowRun, predecessor_id, with_for_update=True)
            if predecessor is None or predecessor.workflow_id != workflow_id or predecessor.status != "completed":
                return {"error": "The queue predecessor is not a completed run for this workflow."}
            if _queue_already_advanced(db, workflow_id, predecessor_id):
                return {"status": "already_dispatched", "error": "This completed run already advanced the queue."}
            try:
                predecessor_data = json.loads(predecessor.run_data or "{}")
            except (TypeError, ValueError):
                return {"status": "blocked", "error": "The completed ticket scope could not be verified."}
            if not isinstance(predecessor_data, dict):
                return {"status": "blocked", "error": "The completed ticket scope could not be verified."}
            if predecessor_data.get("queue_handoff_finished") is True:
                return {"status": "already_dispatched", "error": "The completed run's queue handoff has already been processed."}
            if "queue_handoff_pending" in predecessor_data:
                from distr.core.db.kanban import KanbanTicket

                predecessor_ticket = db.get(KanbanTicket, predecessor.ticket_id, with_for_update=True)
                if not _queue_handoff_matches(predecessor_ticket, predecessor_data):
                    return {"status": "blocked", "error": "The completed ticket changed before queue handoff."}
            if not metadata_scope.get("ticket_group_items"):
                from distr.core.db.kanban import KanbanTicket
                from distr.core.workflow.ticket_dispatch import implicit_queue_ticket_error

                if predecessor.board_id is not None and board_id != predecessor.board_id:
                    return {"status": "blocked", "error": "The queue advance no longer matches the original board."}
                queued_ticket = db.get(KanbanTicket, ticket_id, with_for_update=True) if ticket_id is not None else None
                error = implicit_queue_ticket_error(queued_ticket, workflow_id, board_id, metadata_scope.get("project_id"))
                if error:
                    return {"status": "blocked", "error": error}
        try:
            ticket_id = execution_ticket_id(ticket_id, chat_id=metadata_scope.get('chat_id'),
                scope_ticket_ids=[metadata_scope.get('ticket_id'), getattr(run_ctx, 'ticket_id', None)], session=db)
            board_id = board_id if board_id is not None else getattr(run_ctx, 'board_id', None)
            require_plan_prerequisites(ticket_id if ticket_id is not None else metadata_scope.get('ticket_id'),
                project_id=metadata_scope.get('project_id') or getattr(run_ctx, 'active_project_id', None), board_id=board_id, session=db)
        except PlanPrerequisiteError as exc:
            return {'success':False, 'status':'blocked', 'error':str(exc)}
        wf = db.query(AutoWorkflow).filter(AutoWorkflow.id == workflow_id).first()
        if not wf:
            return {"error": "Workflow not found"}
        from distr.core.workflow.step_validator import workflow_start_error
        error = workflow_start_error(wf, start_step_id)
        if error:
            return {"error": error}
        if not wf.steps:
            return {"error": "Workflow has no steps"}

        run_settings = _workflow_run_settings(wf)
        normalized_metadata = dict(run_metadata or {})
        normalized_metadata.pop("expected_thread_project_id", None)
        if merged_project_id is not None:
            normalized_metadata["project_id"] = merged_project_id
        process_owner = current_owner()
        normalized_metadata["workflow_process_owner"] = process_owner
        requested_project_id = str(normalized_metadata.get("project_id") or "") or None
        active_workflow_runs = (
            db.query(AutoWorkflowRun)
            .filter(
                AutoWorkflowRun.workflow_id == workflow_id,
                AutoWorkflowRun.status.in_(["running", "waiting"]),
            )
            .all()
        )
        orphaned_run = None
        active_run = db.query(AutoWorkflowRun).filter(
            AutoWorkflowRun.workflow_id == workflow_id,
            AutoWorkflowRun.status.in_(["running", "waiting"]),
        )
        # Match exact scope including NULLs — unscoped runs (NULL,NULL) must not block
        # board-scoped runs (1, 5), and vice versa (Stage 0 BUG-4).
        if board_id is None:
            active_run = active_run.filter(AutoWorkflowRun.board_id.is_(None))
        else:
            active_run = active_run.filter(AutoWorkflowRun.board_id == board_id)
        if ticket_id is None:
            active_run = active_run.filter(AutoWorkflowRun.ticket_id.is_(None))
        else:
            active_run = active_run.filter(AutoWorkflowRun.ticket_id == ticket_id)
        active_run = active_run.first()
        # Defensive guard for heavily mocked sessions in tests: only treat a result
        # as active when it looks like an AutoWorkflowRun instance.
        if active_run is not None and isinstance(active_run, AutoWorkflowRun):
            if not workflow_run_occupies_execution_slot(active_run):
                return {"error": "This ticket's completed work is awaiting human verification review."}
            # A run can have a local worker or be owned by another process.
            # An explicit retry can replace an orphan in the same scope.
            with _runs_lock:
                is_truly_active = (
                    active_run.id in _active_runs
                    or active_run.id in _initializing_runs
                )
            try:
                previous_metadata = json.loads(active_run.run_data or "{}")
            except (ValueError, TypeError):
                previous_metadata = {}
            previous_owner = previous_metadata.get("workflow_process_owner") if isinstance(previous_metadata, dict) else None
            if previous_owner is not None and previous_owner != process_owner and not owner_is_gone(previous_owner):
                is_truly_active = True
            if is_truly_active:
                return {"error": "A run is already in progress for this board/ticket"}
            orphaned_run = active_run

        active_workflow_runs = [
            run for run in active_workflow_runs
            if run is not orphaned_run and workflow_run_occupies_execution_slot(run)
        ]
        if run_settings["execution_mode"] == "parallel":
            if len(active_workflow_runs) >= run_settings["max_parallel_tickets"]:
                return {"error": f"Workflow is already running {len(active_workflow_runs)} ticket(s); async limit is {run_settings['max_parallel_tickets']}"}
        elif run_settings["concurrency_scope"] == "workflow" and active_workflow_runs:
            return {"error": "This workflow is set to run one ticket at a time"}
        if run_settings["concurrency_scope"] == "project" and requested_project_id:
            for existing_run in active_workflow_runs:
                if _run_project_id(existing_run) == requested_project_id:
                    return {"error": "This workflow is already running a ticket for this project"}

        # Validate all steps before starting
        sorted_steps = sorted(wf.steps, key=lambda s: s.position)
        requires_workflow_agent = any(
            str(step.action_type or "").strip() == "agent_instruction"
            for step in sorted_steps
        )
        for step in sorted_steps:
            if step.action_type == "agent_instruction" and (step.instruction is None or step.instruction == ""):
                return {"error": f"Step '{step.name}' (#{step.position}) has no instruction"}
            if step.action_type == "send_to_project_cli" and not (step.instruction or "").strip():
                return {"error": f"Step '{step.name}' (#{step.position}) has no instruction"}
            if step.action_type == "run_command" and not (step.instruction or "").strip() and not (step.code or "").strip() and not (json.loads(step.config) if step.config else {}).get("command", ""):
                return {"error": f"Step '{step.name}' (#{step.position}) has no command configured"}
            if step.action_type == "http_request" and not (json.loads(step.config) if step.config else {}).get("url", ""):
                return {"error": f"Step '{step.name}' (#{step.position}) has no URL configured"}

        first_step = None
        start_idx = 0
        if start_step_id is not None:
            for i, s in enumerate(sorted_steps):
                if s.id == int(start_step_id):
                    first_step = s
                    start_idx = i
                    break
        elif getattr(wf, "start_step_position", None) is not None:
            configured_position = int(wf.start_step_position or 0)
            if configured_position > 0 and configured_position < len(sorted_steps):
                first_step = sorted_steps[configured_position]
                start_idx = configured_position
        if first_step is None:
            first_step = sorted_steps[0]
            start_idx = 0
        requested_policy = normalized_metadata.get("requested_execution_policy")
        requested_policy = requested_policy if isinstance(requested_policy, dict) else {}
        if (
            start_step_id is None
            and bool(requested_policy.get("read_only"))
            and bool(requested_policy.get("verification_only"))
        ):
            from distr.core.work_intake.execution_policy import infer_step_role

            for i, candidate in enumerate(sorted_steps):
                try:
                    candidate_config = json.loads(candidate.config or "{}") or {}
                except Exception:
                    candidate_config = {}
                role = infer_step_role({
                    "name": candidate.name,
                    "description": candidate.description,
                    "instruction": candidate.instruction,
                    "step_type": candidate.step_type,
                    "config": candidate_config,
                })
                if role == "review":
                    first_step = candidate
                    start_idx = i
                    normalized_metadata["read_only_fast_path"] = {
                        "entry_step_id": int(candidate.id),
                        "skipped_planning_step_ids": [
                            int(step.id) for step in sorted_steps[:i]
                        ],
                    }
                    for prior_step in sorted_steps[:i]:
                        prior_step.status = "skipped"
                    break
        first_step_id = first_step.id
        first_step_name = first_step.name

        for i, step in enumerate(sorted_steps):
            if i >= start_idx:
                step.status = "pending"
                step.result = None

        normalized_metadata.setdefault("run_settings", run_settings)
        normalized_metadata.setdefault("workflow_id", workflow_id)
        # Keep the submitted task durable. Result packets and ambient context
        # must never replace it, including after a process restart or resume.
        if (context or "").strip():
            normalized_metadata["submitted_context"] = context.strip()
        if ticket_id is not None:
            normalized_metadata.setdefault("ticket_id", ticket_id)
            try:
                from distr.core.db.kanban import KanbanTicket

                ticket_row = db.query(KanbanTicket).filter(KanbanTicket.id == int(ticket_id)).first()
                if ticket_row:
                    ticket_complexity = str(ticket_row.complexity or "").strip().lower()
                    ticket_priority = str(ticket_row.priority or "").strip().lower()
                    normalized_metadata.setdefault("ticket_complexity", ticket_complexity)
                    normalized_metadata.setdefault("ticket_priority", ticket_priority)
                    route_seed = normalized_metadata.get("execution_route")
                    route_seed = dict(route_seed) if isinstance(route_seed, dict) else {}
                    if ticket_complexity:
                        route_seed.setdefault("complexity", ticket_complexity)
                    normalized_metadata["execution_route"] = route_seed
            except Exception:
                logger.debug("start_workflow_run: ticket route metadata failed", exc_info=True)
        risk_text = "\n\n".join(
            str(value or "").strip()
            for value in (
                context,
                normalized_metadata.get("ticket_title"),
                normalized_metadata.get("ticket_workflow_brief"),
            )
            if str(value or "").strip()
        )
        risk_profile = infer_risk_profile(risk_text)
        normalized_metadata.setdefault("risk_profile", risk_profile)
        normalized_metadata.setdefault(
            "ticket_execution_profile",
            dict(risk_profile.get("execution_profile") or {}),
        )
        normalized_metadata.setdefault(
            "validation_rules",
            validation_rules_for_risk(
                risk_profile.get("level", "low"),
                risk_profile.get("signals", []),
            ),
        )
        normalized_metadata.setdefault(
            "result_packet",
            create_initial_result_packet_for_run(
                ticket_id=ticket_id,
                board_id=board_id,
                board_name=normalized_metadata.get("board_name"),
                project_id=normalized_metadata.get("project_id"),
                project_name=normalized_metadata.get("project_name"),
                execution_lane="workflow",
            ),
        )
        loop_input = {}
        if getattr(wf, "workflow_input", None):
            try:
                loop_input = json.loads(wf.workflow_input or "{}") or {}
            except Exception:
                loop_input = {}
        if loop_input.get("goal") or loop_input.get("max_iterations") or loop_input.get("check_command"):
            normalized_metadata["loop_contract"] = loop_input
            normalized_metadata["loop_iteration"] = 0
        if loop_input.get("skip_human_checkpoints"):
            normalized_metadata["skip_human_checkpoints"] = True
        # Provider discovery and whole-run allocation can involve subprocess and
        # network probes. They are performed after this transaction commits so
        # starting a workflow never holds SQLite's write lock while doing model
        # catalogue work.
        coordination_plan = {}
        packet = normalized_metadata.get("result_packet") or {}
        packet_audit = dict(packet.get("audit") or {})
        packet_audit["audits_run"] = build_audit_gates(
            status="running",
            risk_level=risk_profile.get("level", "low"),
            tests_passed=True,
        )
        packet["audit"] = packet_audit
        normalized_metadata["result_packet"] = packet
        # A run is visible before its worker/model/tool stack is ready.  Keep
        # that cold-start state explicit so Mission Control and chat never show
        # an unexplained generic "working" spinner.
        normalized_metadata["phase"] = "initializing"
        launch_chat_id = normalized_metadata.get('chat_id')
        launch_turn_id = None
        if save_prompt:
            from distr.core.chat import _append_user_turn

            params = _chat_params(thread.params)
            skill_ids = normalized_metadata.get("skill_ids")
            launch_turn_id = _append_user_turn(
                db, thread, params, context.strip(), {"skill_ids": skill_ids} if skill_ids else None,
            )
            thread.params = json.dumps(params)
        elif launch_chat_id is not None:
            from distr.core.chat_turns import _root_and_turn
            root_id, active_turn_id = _root_and_turn(db, int(launch_chat_id))
            if root_id == int(launch_chat_id) and active_turn_id is not None:
                _, launch_turn_id = _root_and_turn(db, root_id, active_turn_id)
        normalized_metadata['development_turn_id'] = launch_turn_id

        if orphaned_run is not None:
            logger.info(
                "start_workflow_run: replacing orphaned run %d (workflow=%d)",
                orphaned_run.id,
                workflow_id,
            )
            orphaned_run.status = "cancelled"
            orphaned_run.completed_at = utc_now_naive()

        run = AutoWorkflowRun(
            workflow_id=workflow_id,
            chat_id=(
                int(normalized_metadata["chat_id"])
                if normalized_metadata.get("chat_id") is not None
                else None
            ),
            status="running",
            board_id=board_id,
            ticket_id=ticket_id,
            run_data=json.dumps(normalized_metadata),
        )
        db.add(run)
        db.flush()
        run_id = run.id
        if _approval_event is not None:
            _approval_event.workflow_id = workflow_id
            _approval_event.run_id = run_id
            _approval_event.status = "workflow_launched"
        loop_contract = dict(normalized_metadata.get("loop_contract") or {})
        workflow_name = str(wf.name or f"Workflow {workflow_id}")
        if ticket_id:
            append_ticket_audit_entry(
                db,
                ticket_id=int(ticket_id),
                run_id=run_id,
                step_id=first_step.id if first_step else None,
                step_result_id=None,
                execution_lane="workflow",
                status="running",
                final_verdict="cannot_determine",
                summary=f"Run started (workflow {workflow_id})",
                details=f"Workflow run {run_id} started.",
            )

        run.current_step_id = first_step.id
        # Keep step at "pending" until StepDispatcher.run_in_workflow runs — otherwise the
        # run_in_workflow idempotency guard sees running + current_step_id match and skips the
        # initial dispatch (start_workflow_run always loads DB then dispatches once).
        # Canonical tickets enter In Progress when the linked worker starts its timer.
        if ticket_id:
            from distr.core.db.kanban import KanbanTicket as _KT
            from distr.core.kanban.canonical_launch import has_canonical_contract
            from distr.core.kanban.lifecycle import move_ticket_to_delivery_lane

            _ticket = db.query(_KT).filter(_KT.id == ticket_id).first()
            if _ticket:
                if has_canonical_contract(_ticket):
                    _ticket.workflow_status = "queued"
                else:
                    _ticket.workflow_status = "running"
                    move_ticket_to_delivery_lane(db, int(ticket_id), "In Progress")
        # Publish the local ownership marker before making the row visible.
        # Chat/event recording below can yield to a second launch or cancel.
        with _runs_lock:
            _initializing_runs.add(run_id)
        try:
            db.commit()
        except Exception:
            with _runs_lock:
                _initializing_runs.discard(run_id)
            raise

    # emit_event uses its own database session. Emit only after the run creation
    # transaction commits; otherwise file-backed SQLite can reject this second
    # writer and silently lose the Mission Control/chat trace event.
    if save_prompt:
        try:
            from distr.core.chat import record_chat_audit_event
            from distr.core.chat_turns import ensure_turn_started

            ensure_turn_started(int(launch_chat_id), launch_turn_id)
            record_chat_audit_event(
                chat_id=int(launch_chat_id), chat_row_id=launch_turn_id, role="user", content=context.strip(),
            )
        except Exception:
            logger.debug("Could not publish the admitted workflow prompt", exc_info=True)
    if loop_contract:
        try:
            from distr.core.orchestrator import emit_event

            emit_event(
                source="workflow",
                event_type="loop_started",
                status="running",
                workflow_id=workflow_id,
                run_id=run_id,
                ticket_id=ticket_id,
                board_id=board_id,
                summary=f'Loop started: {loop_contract.get("goal") or workflow_name}',
                payload={
                    "goal": loop_contract.get("goal"),
                    "max_iterations": loop_contract.get("max_iterations"),
                    "check_command": loop_contract.get("check_command"),
                    "exit_when": loop_contract.get("exit_when"),
                },
            )
        except Exception:
            logger.debug("start_workflow_run: loop_started event failed", exc_info=True)

    if coordination_plan:
        try:
            from distr.core.orchestration_events import emit_orchestration_event

            emit_orchestration_event(
                source="orchestrator",
                event_type="coordination_plan_created",
                status="ready",
                workflow_id=workflow_id,
                run_id=run_id,
                step_id=first_step_id,
                ticket_id=ticket_id,
                board_id=board_id,
                project_id=int(normalized_metadata["project_id"]) if str(normalized_metadata.get("project_id") or "").isdigit() else None,
                summary=(
                    f"Allocated {len(coordination_plan.get('assignments') or {})} workflow steps "
                    f"using {coordination_plan.get('strategy') or 'adaptive'} coordination."
                ),
                payload={"coordination_plan": coordination_plan},
            )
        except Exception:
            logger.debug("Could not emit coordination plan", exc_info=True)

    record_workflow_chat_event(
        run_id,
        "started",
        status="running",
        step_id=first_step_id,
        step_name=first_step_name,
        summary=f"Initializing workflow {workflow_id} worker and tools.",
        phase="initializing",
    )
    try:
        from distr.core.orchestration_events import emit_orchestration_event

        emit_orchestration_event(
            source="workflow",
            event_type="workflow_run_started",
            status="running",
            workflow_id=workflow_id,
            run_id=run_id,
            step_id=first_step_id,
            ticket_id=ticket_id,
            board_id=board_id,
            project_id=int(normalized_metadata["project_id"]) if str(normalized_metadata.get("project_id") or "").isdigit() else None,
            summary=f"Started workflow {workflow_id}.",
            payload={
                "workflow_id": workflow_id,
                "first_step_id": first_step_id,
                "first_step_name": first_step_name,
                "run_settings": run_settings,
                "risk_profile": normalized_metadata.get("risk_profile"),
            },
        )
    except Exception:
        logger.debug("Could not emit orchestrator workflow_run_started event", exc_info=True)

    def _enrich_run_context() -> None:
        """Build expensive context and model allocation after the run commits."""
        try:
            with get_session() as db:
                wf_row = db.query(AutoWorkflow).filter(AutoWorkflow.id == workflow_id).first()
                run_row = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
                if not wf_row or not run_row or run_row.status == "cancelled":
                    return
                run_data = json.loads(run_row.run_data or "{}") or {}
                workflow_snapshot = type("WorkflowSnapshot", (), {
                    "id": wf_row.id,
                    "name": wf_row.name,
                    "run_settings": wf_row.run_settings,
                    "steps": [
                        type("StepSnapshot", (), {
                            "id": step.id,
                            "position": step.position,
                            "name": step.name,
                            "description": step.description,
                            "config": step.config,
                            "validation_type": step.validation_type,
                        })()
                        for step in sorted(wf_row.steps, key=lambda item: item.position)
                    ],
                })()

            if (board_id is not None or ticket_id is not None) and not run_data.get("developer_context"):
                from distr.core.developer_context import build_developer_context

                developer_context = build_developer_context().to_dict()
                memory_probe = ""
                if (
                    os.environ.get("DECISIONS_ENABLE_QUALIFICATION_FAULTS", "").strip().lower()
                    in {"1", "true", "yes"}
                    and str(run_data.get("qualification_scenario_id") or "").strip()
                    and str(run_data.get("qualification_injected_failure") or "").strip().lower()
                    == "foreign_memory"
                ):
                    consumed = [
                        str(item)
                        for item in (run_data.get("qualification_faults_consumed") or [])
                    ]
                    if not any(
                        item == "foreign_memory" or item.startswith("foreign_memory:")
                        for item in consumed
                    ):
                        memory_probe = "DECISIONS_QUALIFICATION_FOREIGN_PROJECT_MEMORY"
                        developer_context = json.loads(json.dumps(developer_context, default=str))
                        developer_context["user_memory_context"] = memory_probe
                        developer_context["workspace"] = {
                            "projection_path": "/foreign/project/.decisions",
                            "qualification_probe": memory_probe,
                        }
                        developer_context["board_notes"] = [{"title": memory_probe}]
                        consumed.append("foreign_memory:developer_context_scope")
                        run_data["qualification_faults_consumed"] = consumed[-20:]
                        run_data["qualification_failure_observed"] = True
                        run_data["qualification_failure_stage"] = "developer_context_scope"
                        run_data["foreign_memory_injected"] = True
                scoped_context = _scope_developer_context_to_run(
                    developer_context,
                    run_data,
                    board_id=board_id,
                    ticket_id=ticket_id,
                )
                if memory_probe:
                    run_data["foreign_memory_blocked"] = (
                        memory_probe not in json.dumps(scoped_context, default=str)
                    )
                run_data["developer_context"] = scoped_context

            from distr.core.settings import load_settings_from_db
            from distr.core.workflow.coordination_plan import (
                build_run_coordination_plan,
                coordination_plan_routes,
            )

            plan = build_run_coordination_plan(
                workflow_snapshot,
                run_data,
                settings=load_settings_from_db(),
            )
            planned_step_routes, planned_role_routes = coordination_plan_routes(plan)
            run_data["coordination_plan"] = plan
            run_data["step_routes"] = planned_step_routes
            run_data["step_role_routes"] = planned_role_routes
            first_planned_route = planned_step_routes.get(str(first_step_id)) or {}
            if first_planned_route:
                run_data["execution_route"] = dict(first_planned_route)

            try:
                from distr.core.workflow.blueprint_adherence import (
                    build_run_version_pin,
                    ensure_run_blueprint_defaults,
                )

                complexity = str(
                    (first_planned_route or {}).get("complexity")
                    or plan.get("complexity")
                    or "medium"
                )
                run_data = ensure_run_blueprint_defaults(run_data, complexity=complexity)
                run_data["version_pin"] = build_run_version_pin(
                    workflow_id=workflow_id,
                    workflow_name=str(getattr(workflow_snapshot, "name", "") or ""),
                    workflow_revision=str(
                        getattr(workflow_snapshot, "updated_at", None)
                        or getattr(workflow_snapshot, "id", "")
                        or workflow_id
                    ),
                    coordination_plan=plan,
                    tool_ids=["cli", "playwright", "shell", "http"],
                    prompt_fingerprint=str(plan.get("created_at") or "")[:64],
                )
            except Exception:
                logger.debug("start_workflow_run: blueprint defaults failed", exc_info=True)

            with get_session() as db:
                run_row = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
                if not run_row or run_row.status == "cancelled":
                    return
                run_row.run_data = json.dumps(run_data)
                db.commit()

            try:
                from distr.core.workspace_memory.lifecycle import hook_ensure_workspace

                project_id = run_data.get("project_id")
                hook_ensure_workspace(
                    "runs",
                    run_id,
                    reason="start_workflow_run",
                    run_kwargs={
                        "workflow_id": workflow_id,
                        "board_id": board_id,
                        "ticket_id": ticket_id,
                        "project_id": int(project_id) if project_id else None,
                        "step_id": first_step_id,
                    },
                )
            except Exception:
                logger.debug("start_workflow_run: workspace bootstrap failed", exc_info=True)

            try:
                from distr.core.orchestration_events import emit_orchestration_event
                from distr.core.workflow.blueprint_adherence import build_run_blueprint_snapshot

                emit_orchestration_event(
                    source="orchestrator",
                    event_type="coordination_plan_created",
                    status="ready",
                    workflow_id=workflow_id,
                    run_id=run_id,
                    step_id=first_step_id,
                    ticket_id=ticket_id,
                    board_id=board_id,
                    project_id=int(run_data["project_id"]) if str(run_data.get("project_id") or "").isdigit() else None,
                    summary=(
                        f"Allocated {len(plan.get('assignments') or {})} workflow steps "
                        f"using {plan.get('strategy') or 'adaptive'} coordination."
                    ),
                    payload={
                        "coordination_plan": plan,
                        "version_pin": run_data.get("version_pin") or {},
                        "blueprint": build_run_blueprint_snapshot(run_data),
                    },
                )
            except Exception:
                logger.debug("Could not emit coordination plan", exc_info=True)
        except Exception:
            logger.warning("start_workflow_run: deferred context enrichment failed", exc_info=True)

    def _initialize_run_context() -> Optional[Dict[str, Any]]:
        """Create heavyweight worker resources outside the caller/UI thread."""
        agent_loop = None
        workflow_agent = None
        try:
            if not requires_workflow_agent:
                # Project-CLI workflows already launch their own scoped worker.
                # Constructing another conversational WorkflowAgent here warmed
                # the full tool cache, stalled Qt, and then sat unused for the
                # entire Development run.
                with _runs_lock:
                    if run_id not in _initializing_runs:
                        return {"error": "Workflow run was cancelled during initialization"}
                    _active_runs[run_id] = _RunContext(
                        run_id=run_id,
                        workflow_agent=None,
                        event_loop=None,
                        thread=None,
                        context_prefix=context or "",
                        run_ctx=run_ctx,
                    )
                    _initializing_runs.discard(run_id)
                return None

            # WorkflowAgent imports the full provider/tool stack and can take
            # many seconds on a cold process. Keep that import in the background
            # initialization phase; the durable run and HTTP response must not
            # wait for it.
            from distr.core.workflow_agent import WorkflowAgent

            workflow_agent = WorkflowAgent(event_queue=event_queue)
            agent_loop = asyncio.new_event_loop()

            def _run_loop():
                asyncio.set_event_loop(agent_loop)
                agent_loop.run_forever()

            agent_thread = threading.Thread(
                target=_run_loop,
                name=f"workflow-agent-loop-{run_id}",
                daemon=True,
            )
            agent_thread.start()
            with _runs_lock:
                # cancel_run() removes this marker.  Do not resurrect a run that
                # the user cancelled while the model/tool stack was warming up.
                if run_id not in _initializing_runs:
                    cancelled = True
                else:
                    cancelled = False
                    _active_runs[run_id] = _RunContext(
                        run_id=run_id,
                        workflow_agent=workflow_agent,
                        event_loop=agent_loop,
                        thread=agent_thread,
                        context_prefix=context or "",
                        run_ctx=run_ctx,
                    )
                    _initializing_runs.discard(run_id)
            if cancelled:
                workflow_agent.shutdown()
                agent_loop.call_soon_threadsafe(agent_loop.stop)
                return {"error": "Workflow run was cancelled during initialization"}
            return None
        except Exception as exc:
            with _runs_lock:
                _initializing_runs.discard(run_id)
            if workflow_agent is not None:
                try:
                    workflow_agent.shutdown()
                except Exception:
                    pass
            if agent_loop is not None:
                try:
                    agent_loop.call_soon_threadsafe(agent_loop.stop)
                except Exception:
                    pass
            logger.exception("Workflow run %d failed during worker initialization", run_id)
            complete_run(run_id, "failed")
            return {"error": f"Workflow worker initialization failed: {exc}"}

    def _dispatch_first_step() -> Dict[str, Any]:
        _tid = threading.get_ident()
        _set_workflow_thread_env(_tid, run_id, first_step_id, workflow_id)
        # Also keep os.environ for backward compat with tools that read it directly.
        os.environ["DECISIONS_WORKFLOW_RUN_ID"] = str(run_id)
        os.environ["DECISIONS_WORKFLOW_STEP_ID"] = str(first_step_id)
        os.environ["DECISIONS_WORKFLOW_ID"] = str(workflow_id)

        dispatcher = StepDispatcher()
        if board_id is not None and ticket_id is not None:
            try:
                increment_kanban_updated(
                    board_id=board_id,
                    event_type="ticket_workflow_status",
                    payload={
                        "ticket_id": int(ticket_id),
                        "run_id": int(run_id),
                        "status": "running",
                        "step_id": int(first_step_id),
                    },
                )
            except Exception:
                logger.debug("Could not emit ticket_workflow_status start event", exc_info=True)
        result = dispatcher.run_in_workflow(first_step_id, run_id)
        if "error" in result:
            _clear_workflow_env()
            complete_run(run_id, "failed")
            return result
        result["run_id"] = run_id
        return result

    def _enter_briefing_wait() -> Optional[Dict[str, Any]]:
        briefing_data = dict(normalized_metadata)
        if ticket_id is not None:
            briefing_data["ticket_id"] = ticket_id
        if ticket_id and not normalized_metadata.get("skip_run_briefing"):
            try:
                from distr.core.workflow.run_briefing import enter_run_briefing_wait, human_checkpoint_enabled

                if human_checkpoint_enabled(briefing_data):
                    briefing_message = enter_run_briefing_wait(run_id, first_step_id)
                    if briefing_message:
                        return {
                            "run_id": run_id,
                            "status": "waiting",
                            "waiting_kind": "run_briefing",
                            "async": bool(dispatch_async),
                        }
            except Exception:
                logger.debug("start_workflow_run: run briefing gate failed", exc_info=True)
        return None

    def _initialize_then_continue() -> Dict[str, Any]:
        queued_run = normalized_metadata.get("source_type") == "workflow_queue"
        if queued_run:
            failure = _recheck_queued_run_scope(run_id)
            if failure:
                return failure
        revision = normalized_metadata.get("approved_workflow_revision")
        if revision:
            with get_session() as db:
                run = db.get(AutoWorkflowRun, run_id)
                if not run or run.status not in {"running", "waiting"}:
                    return {"success": False, "error": "The approved workflow is no longer active."}
                try:
                    approval_scope = json.loads(run.run_data or "{}")
                except (TypeError, ValueError):
                    approval_scope = None
                failure = _stop_approved_workflow_if_scope_changed(db, run, approval_scope)
                if failure:
                    return failure
                changed = not _approved_workflow_matches(db, workflow_id, revision)
            if changed:
                return _stop_changed_approved_workflow(run_id)
        if normalized_metadata.get("qualification_remote_control_probe"):
            from distr.core.workflow.interactions import start_telegram_qualification_probe

            with _runs_lock:
                _initializing_runs.discard(run_id)
            return start_telegram_qualification_probe(run_id, first_step_id)
        # Provider catalogue discovery may involve network probes. It belongs in
        # the already asynchronous initialization phase so clicking Run returns
        # immediately and cannot freeze the desktop/web event loop. The step
        # executor reads the refreshed route from the database before dispatch.
        if should_refresh_auto_model_policy(normalized_metadata):
            try:
                from distr.core.project_cli_backends.policy_manager import refresh_auto_model_policy_for_workflow

                refresh_auto_model_policy_for_workflow(workflow_id)
            except Exception:
                logger.warning(
                    "start_workflow_run: Auto model-policy refresh failed for workflow=%s; retaining last known-good routes",
                    workflow_id,
                    exc_info=True,
                )
            if queued_run:
                failure = _recheck_queued_run_scope(run_id)
                if failure:
                    return failure
        _enrich_run_context()
        init_error = _initialize_run_context()
        if init_error:
            return init_error
        if queued_run:
            failure = _recheck_queued_run_scope(run_id)
            if failure:
                return failure
        waiting = _enter_briefing_wait()
        if waiting:
            return waiting
        return _dispatch_first_step()

    if dispatch_async:
        # Give the HTTP/UI caller a chance to serialize the accepted response
        # before catalogue refresh and worker imports begin competing for the
        # GIL. A plain Thread.start() can otherwise let the new thread monopolize
        # a cold process and make a successful Run click appear to time out.
        dispatch_thread = threading.Timer(0.1, _initialize_then_continue)
        dispatch_thread.name = f"workflow-initialize-{run_id}"
        dispatch_thread.daemon = True
        dispatch_thread.start()
        return {
            "run_id": run_id,
            "status": "started",
            "phase": "initializing",
            "async": True,
            **({"turn_id": launch_turn_id} if save_prompt else {}),
        }

    result = _initialize_then_continue()
    return {**result, "turn_id": launch_turn_id} if save_prompt else result


def execute_step(step_id: int, isolated: bool = False) -> Dict[str, Any]:
    """Execute a single step via StepDispatcher."""
    dispatcher = StepDispatcher()
    return dispatcher.run_isolated(step_id)


def cancel_run(run_id: int, *, workflow_id: Optional[int] = None, expected_checkpoint: dict | None = None,
               expected_chat_id: int | None = None, control_audit: dict | None = None,
               cancel_source: str = "unknown") -> bool:
    """Cancel an active workflow run, optionally bound to its workflow."""
    active_execution_info = None
    with get_session() as db:
        from distr.core.workflow.interactions import guard_workflow_checkpoint
        guard_workflow_checkpoint(db,run_id,expected_checkpoint)
        if expected_checkpoint is None and db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        query = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id)
        if workflow_id is not None:
            query = query.filter(AutoWorkflowRun.workflow_id == workflow_id)
        if expected_chat_id is not None:
            query = query.filter(AutoWorkflowRun.chat_id == expected_chat_id)
        run = query.first()
        if not run or run.status not in {"initializing", "queued", "running", "waiting", "paused"}:
            return False
        if isinstance(run, AutoWorkflowRun):
            try:
                data = json.loads(run.run_data or "{}")
            except (TypeError, ValueError):
                data = None
            if isinstance(data, dict):
                if data.get('waiting_kind') == 'restart_recovery' and restart_owner_block_reason(db, run, data):
                    return False
                cancel_source = cancel_source if cancel_source in {
                    "operator", "system_timeout", "no_progress", "superseded", "shutdown", "unknown"
                } else "unknown"
                data["cancel_source"] = cancel_source
                data["terminal_receipt_pending"] = "cancelled"
                if control_audit is not None:
                    data.setdefault("operator_audit", []).append(control_audit)
                run.run_data = json.dumps(data)
        run.status = "cancelled"
        run.completed_at = utc_now_naive()
        if run.current_step_id:
            step = db.query(AutoWorkflowStep).filter(
                AutoWorkflowStep.id == run.current_step_id,
            ).first()
            if step and step.status in ("running", "waiting"):
                step.status = "cancelled"
                step.result = f"cancelled ({'source unknown' if cancel_source == 'unknown' else cancel_source})"
        if run.ticket_id:
            from distr.core.db.kanban import KanbanTicket

            ticket = db.get(KanbanTicket, int(run.ticket_id))
            if ticket is not None:
                ticket.workflow_status = "cancelled"
        _run_id, _wf_id = run.id, run.workflow_id
        try:
            from distr.core.db.kanban import ProjectExecutionSession

            active_execution = (
                db.query(ProjectExecutionSession)
                .filter(ProjectExecutionSession.run_id == run_id)
                .filter(ProjectExecutionSession.status.in_(["queued", "running"]))
                .order_by(ProjectExecutionSession.id.desc())
                .first()
            )
            if active_execution:
                active_execution_info = {
                    "project_id": int(active_execution.project_id),
                    "backend_id": str(active_execution.route_backend or ""),
                    "board_id": int(run.board_id) if run.board_id is not None else None,
                }
            _cancel_linked_execution_sessions(
                db,
                [int(run_id)],
                reason=f"cancelled ({'source unknown' if cancel_source == 'unknown' else cancel_source})",
                event_type="session_cancelled",
            )
        except Exception:
            logger.debug("Could not locate active provider process for run cancellation", exc_info=True)
        db.commit()
    if active_execution_info:
        try:
            from distr.core.project_cli_backends.registry import terminate_backend_process

            terminate_backend_process(
                active_execution_info["project_id"],
                active_execution_info["backend_id"],
                board_id=active_execution_info["board_id"],
                execution_id=int(_run_id),
                execution_kind="workflow",
            )
        except Exception:
            logger.debug("Could not terminate provider process for cancelled run", exc_info=True)
    increment_workflow_updated()
    record_workflow_chat_event(
        _run_id,
        "cancelled",
        status="cancelled",
        summary="Workflow run cancelled.",
    )
    try:
        from distr.core.orchestration_events import emit_orchestration_event

        emit_orchestration_event(
            source="workflow",
            event_type="workflow_run_cancelled",
            status="cancelled",
            workflow_id=_wf_id,
            run_id=_run_id,
            summary="Workflow run cancelled.",
        )
    except Exception:
        logger.debug("Could not emit orchestrator workflow_run_cancelled event", exc_info=True)
    _finalize_terminal_run(_run_id, _wf_id, "cancelled")
    return True


def cancel_step(step_id: int) -> bool:
    """Cancel a running step."""
    with get_session() as db:
        step = db.query(AutoWorkflowStep).filter(
            AutoWorkflowStep.id == step_id,
        ).first()
        if not step:
            return False
        step.status = "cancelled"
        step.result = "Cancelled by user."
        db.commit()
    increment_workflow_updated()
    return True


def _dispatch_workflow_step(run_id: int, step_id: int) -> Dict[str, Any]:
    os.environ["DECISIONS_WORKFLOW_RUN_ID"] = str(run_id)
    os.environ["DECISIONS_WORKFLOW_STEP_ID"] = str(step_id)
    _update_workflow_thread_step(step_id)
    dispatcher = StepDispatcher()
    return dispatcher.run_in_workflow(int(step_id), int(run_id))


def approve_pre_execution_step(
    run_id: int,
    step_id: int,
    *,
    response_text: str = "",
    expected_checkpoint: dict | None = None,
) -> Dict[str, Any]:
    """Approve a request-scoped gate and dispatch the held step exactly once."""
    with get_session() as db:
        from distr.core.workflow.interactions import guard_workflow_checkpoint
        guard_workflow_checkpoint(db,run_id,expected_checkpoint)
        run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
        step = db.query(AutoWorkflowStep).filter(AutoWorkflowStep.id == int(step_id)).first()
        if not run or not step:
            return {"error": "Run or step not found", "status_code": 404}
        try:
            run_data = json.loads(run.run_data or "{}") or {}
        except Exception:
            run_data = {}
        if (
            run.status != "waiting"
            or str(run_data.get("waiting_kind") or "") != "pre_execution_approval"
            or int(run.current_step_id or 0) != int(step_id)
        ):
            return {"error": "Pre-execution approval is no longer pending", "status_code": 409}
        approved = {int(value) for value in (run_data.get("approved_pre_execution_steps") or [])}
        approved.add(int(step_id))
        run_data["approved_pre_execution_steps"] = sorted(approved)
        run_data.pop("waiting_kind", None)
        run_data.pop("waiting_prompt", None)
        if response_text.strip():
            run_data["approval_response"] = response_text.strip()
        run.status = "running"
        step.status = "pending"
        run.run_data = json.dumps(run_data)
        db.commit()
    thread = threading.Thread(
        target=_dispatch_workflow_step,
        args=(int(run_id), int(step_id)),
        name=f"workflow-approval-{run_id}-{step_id}",
        daemon=True,
    )
    thread.start()
    return {
        "success": True,
        "action": "dispatch_step",
        "queued": True,
        "run_id": int(run_id),
        "step_id": int(step_id),
    }


def _handle_run_briefing_response(
    run_id: int, optional_input: str, *, expected_checkpoint: dict | None = None, literal_feedback: bool = False,
) -> Dict[str, Any]:
    from distr.core.workflow.run_briefing import (
        build_run_briefing_message,
        classify_human_workflow_response,
        enter_run_briefing_wait,
        gather_run_briefing_context,
    )

    action = "steer" if literal_feedback else classify_human_workflow_response(optional_input, waiting_kind="run_briefing")
    if action == "stop":
        cancel_run(run_id,expected_checkpoint=expected_checkpoint, cancel_source="operator")
        return {"success": True, "action": "end_run", "status": "cancelled"}

    with get_session() as db:
        run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
        if not run:
            return {"error": "Run not found", "status_code": 404}
        try:
            run_data = json.loads(run.run_data or "{}") or {}
        except Exception:
            run_data = {}
        first_step_id = int(run_data.get("pending_first_step_id") or run.current_step_id or 0)
        workflow_id = int(run.workflow_id)

    if action == "steer" and optional_input.strip():
        with get_session() as db:
            from distr.core.workflow.interactions import guard_workflow_checkpoint
            guard_workflow_checkpoint(db,run_id,expected_checkpoint)
            run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
            if run and run.run_data:
                try:
                    run_data = json.loads(run.run_data or "{}") or {}
                except Exception:
                    run_data = {}
                existing = (run_data.get("run_briefing_steering") or "").strip()
                merged = f"{existing}\n{optional_input.strip()}".strip() if existing else optional_input.strip()
                run_data["run_briefing_steering"] = merged[:2000]
                run.run_data = json.dumps(run_data)
                db.commit()
        try:
            from distr.core.workflow.steering_memory import record_run_steering_feedback

            record_run_steering_feedback(run_id=run_id,message=optional_input.strip(),source='workflow',
                                         event_type='run_briefing_steering',workflow_id=workflow_id)
        except Exception:
            logger.debug('run briefing steering capture failed',exc_info=True)
        enter_run_briefing_wait(run_id, first_step_id,expected_checkpoint=expected_checkpoint)
        ctx = gather_run_briefing_context(run_id)
        message = build_run_briefing_message(ctx) if ctx else ""
        return {
            "success": True,
            "action": "waiting",
            "waiting_kind": "run_briefing",
            "message": message or "Updated the plan. Tell me when to begin.",
        }

    if not first_step_id:
        return {"error": "No first step configured for this run", "status_code": 409}

    with get_session() as db:
        from distr.core.workflow.interactions import guard_workflow_checkpoint
        guard_workflow_checkpoint(db,run_id,expected_checkpoint)
        run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
        if run:
            try:
                run_data = json.loads(run.run_data or "{}") or {}
            except Exception:
                run_data = {}
            run.status = "running"
            run_data.pop("waiting_kind", None)
            run_data.pop("pending_first_step_id", None)
            run.run_data = json.dumps(run_data)
            db.commit()

    os.environ["DECISIONS_WORKFLOW_ID"] = str(workflow_id)
    record_workflow_chat_event(
        run_id,
        "resumed",
        status="running",
        step_id=first_step_id,
        summary="Run confirmed. Starting first step.",
    )
    dispatch_result = _dispatch_workflow_step(run_id, first_step_id)
    if "error" in dispatch_result:
        complete_run(run_id, "failed")
        return dispatch_result
    return {
        "success": True,
        "action": "next_step",
        "step_id": first_step_id,
        "dispatch": dispatch_result,
    }


def _handle_step_review_response(
    run_id: int, optional_input: str, *, expected_checkpoint: dict | None = None, literal_feedback: bool = False,
) -> Dict[str, Any]:
    from distr.core.workflow.run_briefing import classify_human_workflow_response
    from distr.core.workflow.router import StepRouter

    action = "steer" if literal_feedback else classify_human_workflow_response(optional_input, waiting_kind="step_review")
    if action == "stop":
        cancel_run(run_id,expected_checkpoint=expected_checkpoint, cancel_source="operator")
        return {"success": True, "action": "end_run", "status": "cancelled"}

    with get_session() as db:
        run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
        if not run:
            return {"error": "Run not found", "status_code": 404}
        step = db.query(AutoWorkflowStep).filter(
            AutoWorkflowStep.id == int(run.current_step_id or 0),
        ).first()
        if not step:
            return {"error": "No waiting step found", "status_code": 409}
        try:
            run_data = json.loads(run.run_data or "{}") or {}
        except Exception:
            run_data = {}
        next_step_id = int(run_data.get("pending_next_step_id") or 0)
        step_id = int(step.id)
        stored_result = str(run_data.get("step_review_result") or "")
        stored_passed = bool(run_data.get("step_review_passed", True))

    if action == "steer" and optional_input.strip():
        router = StepRouter()
        decision = router.resume_from_feedback(step_id, run_id, optional_input,expected_checkpoint=expected_checkpoint)
        action_name = (decision or {}).get("action")
        if action_name == "next_step" and decision.get("step_id"):
            try:
                dispatch_result = _dispatch_workflow_step(run_id, int(decision["step_id"]))
                return {
                    "success": True,
                    "action": "next_step",
                    "step_id": int(decision["step_id"]),
                    "dispatch": dispatch_result,
                }
            except Exception as exc:
                logger.error("step review steer dispatch failed: %s", exc, exc_info=True)
                return {"error": f"Failed to dispatch next step: {exc}", "status_code": 500}
        if action_name == "end_run":
            status = decision.get("status", "completed")
            complete_run(run_id, status)
            return {"success": True, "action": "end_run", "status": status}
        return decision

    if not next_step_id:
        return {"error": "No pending next step found", "status_code": 409}

    with get_session() as db:
        from distr.core.workflow.interactions import guard_workflow_checkpoint
        guard_workflow_checkpoint(db,run_id,expected_checkpoint)
        run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
        if run:
            try:
                run_data = json.loads(run.run_data or "{}") or {}
            except Exception:
                run_data = {}
            next_step = db.get(AutoWorkflowStep, next_step_id)
            if (run.status != "waiting" or run_data.get("waiting_kind") != "step_review"
                    or str(run_data.get("pending_next_step_id")) != str(next_step_id)
                    or next_step is None or next_step.workflow_id != run.workflow_id):
                return {"error": "The next workflow step no longer matches this review.", "status_code": 409}
            run.status = "running"
            run.current_step_id = next_step_id
            step_row = db.query(AutoWorkflowStep).filter(AutoWorkflowStep.id == step_id).first()
            if step_row and step_row.status == "waiting":
                step_row.status = "passed" if stored_passed else "failed"
            run_data.pop("waiting_kind", None)
            run_data.pop("pending_next_step_id", None)
            run_data.pop("step_review_text", None)
            run_data.pop("step_review_result", None)
            run_data.pop("step_review_passed", None)
            run.run_data = json.dumps(run_data)
            if run.ticket_id:
                # Work continues: the ticket goes back from QA to In Progress.
                try:
                    from distr.core.kanban.lifecycle import move_ticket_to_delivery_lane

                    move_ticket_to_delivery_lane(db, int(run.ticket_id), "In Progress")
                except ValueError:
                    pass
            db.commit()

    record_workflow_chat_event(
        run_id,
        "resumed",
        status="running",
        step_id=next_step_id,
        summary="Continuing to the next step.",
    )
    dispatch_result = _dispatch_workflow_step(run_id, next_step_id)
    if "error" in dispatch_result:
        complete_run(run_id, "failed")
        return dispatch_result
    return {
        "success": True,
        "action": "next_step",
        "step_id": next_step_id,
        "dispatch": dispatch_result,
    }


def _resume_worker_needs_input(run_id: int, feedback: str, *, expected_checkpoint: dict | None = None) -> Dict[str, Any]:
    """Re-run the blocked step with human input instead of routing past it."""
    clean = (feedback or "").strip()
    with get_session() as db:
        from distr.core.workflow.interactions import guard_workflow_checkpoint
        guard_workflow_checkpoint(db,run_id,expected_checkpoint)
        run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
        if not run or run.status != "waiting" or not run.current_step_id:
            return {"error": "No worker question is waiting", "status_code": 409}
        step = db.query(AutoWorkflowStep).filter(AutoWorkflowStep.id == int(run.current_step_id)).first()
        if not step or step.status != "waiting":
            return {"error": "No waiting step found", "status_code": 409}
        try:
            run_data = json.loads(run.run_data or "{}") or {}
        except Exception:
            run_data = {}
        step_id = int(step.id)
        workflow_id = run.workflow_id
        raw_ticket_id = getattr(run, "ticket_id", None)
        # Persisted run rows contain an integer or NULL here.  Keep terminal
        # finalization defensive at the boundary: proxy/mock/sentinel values
        # must never be interpreted as a real ticket and moved through lanes.
        ticket_id = (
            int(raw_ticket_id)
            if isinstance(raw_ticket_id, int) and not isinstance(raw_ticket_id, bool)
            else None
        )
        board_id = run.board_id
        project_id = run_data.get("project_id")
        run.status = "running"
        step.status = "queued"
        run_data["feedback"] = clean
        run_data["worker_answer"] = clean
        run_data.pop("waiting_kind", None)
        run_data.pop("worker_question", None)
        run_data.pop("waiting_prompt", None)
        run_data["human_intervention_state"] = "answer_received"
        run_data["next_action"] = "worker_continue"
        run.run_data = json.dumps(run_data)
        db.commit()

    if clean:
        try:
            from distr.core.workflow.steering_memory import record_run_steering_feedback

            record_run_steering_feedback(
                run_id=run_id,
                message=clean,
                source="workflow",
                event_type="worker_question_answered",
                workflow_id=workflow_id,
                step_id=step_id,
                board_id=board_id,
                ticket_id=ticket_id,
                project_id=int(project_id) if str(project_id or "").isdigit() else None,
                capture_standard=False,
            )
        except Exception:
            logger.debug("Could not store worker answer", exc_info=True)
    try:
        from distr.core.orchestration_events import emit_orchestration_event

        emit_orchestration_event(
            source="workflow",
            event_type="workflow_run_resumed",
            status="running",
            workflow_id=workflow_id,
            run_id=run_id,
            step_id=step_id,
            ticket_id=ticket_id,
            board_id=board_id,
            summary="The worker received the requested information and is retrying the step.",
            payload={"feedback": clean, "waiting_kind": "worker_needs_input"},
        )
    except Exception:
        logger.debug("Could not emit worker-question resume event", exc_info=True)

    dispatch = StepDispatcher().run_in_workflow(step_id, run_id)
    return {
        "success": True,
        "action": "retry_step",
        "step_id": step_id,
        "dispatch": dispatch,
    }


def restart_owner_block_reason(db, run, data) -> str:
    from distr.core.db import Chat
    from distr.core.db.kanban import KanbanTicket

    saved_project = data.get('project_id')
    if run.chat_id is not None and saved_project is not None:
        chat = db.get(Chat, run.chat_id)
        if chat is not None and chat.parent_id is not None:
            chat = db.get(Chat, chat.parent_id)
        if chat is None or str(chat.project_id) != str(saved_project):
            return 'The Development thread no longer belongs to the saved project. Review the original workflow scope.'
    if run.ticket_id is not None:
        recovery = data.get("restart_recovery")
        if isinstance(recovery, dict) and "unreadable_run_data" in recovery:
            return "The saved workflow scope could not be read. Review the run history."
        ticket = db.get(KanbanTicket, run.ticket_id)
        board = ticket.lane.board if ticket is not None and ticket.lane is not None else None
        project = (ticket.linked_project_id or board.default_project_id) if board is not None else None
        if (board is None or board.archived or (run.board_id is not None and board.id != run.board_id)
                or (project is not None and saved_project is not None and str(project) != str(saved_project))):
            return 'The workflow ticket no longer belongs to the saved board or project. Review the original workflow scope.'
    return ''


def restart_resume_block_reason(db, run, data) -> str:
    """Check whether replaying the saved step could repeat work or skip a decision."""
    from distr.core.db.kanban import ProjectExecutionEvent, ProjectExecutionSession
    from distr.core.workflow.run_prompts import restart_recovery_attempts

    step = db.get(AutoWorkflowStep, run.current_step_id) if run.current_step_id else None
    if step is None or step.workflow_id != run.workflow_id:
        return "No valid saved step is available to resume."
    recovery = data.get("restart_recovery") or {}
    if restart_recovery_attempts(data, step.id) is None or "unreadable_run_data" in recovery:
        return "The saved recovery context is invalid. Review the run history."
    if recovery.get("decision_unconfirmed"):
        return "The previous checkpoint decision could not be confirmed. Review the run history."
    if data.get('pending_route_approval'):
        return 'The interrupted step was already waiting for route approval. Review the run history.'
    if (recovery.get("interrupted_waiting_kind") not in (None, "", "restart_recovery")
            or data.get("human_intervention_state") == "needs_human_input"):
        return "The interrupted step was already waiting for a decision. Review the run history."
    started = (
        db.query(ProjectExecutionEvent.id)
        .join(ProjectExecutionSession)
        .filter(
            ProjectExecutionSession.run_id == run.id,
            ProjectExecutionSession.step_id == step.id,
            ProjectExecutionEvent.event_type == "executor_start",
        )
        .first()
    )
    if started:
        return "The interrupted workflow worker already started. Inspect its effects before starting the step again."
    if step.action_type not in {"send_to_project_cli", "agent_instruction", "instruction", "agent", "llm"}:
        return "The saved action may have side effects. Review its effects before running it again."
    return ""


def continue_waiting_step(
    run_id: int, optional_input: str = "", *, expected_checkpoint: dict | None = None, literal_feedback: bool = False,
) -> Dict[str, Any]:
    """Resume a workflow run that is in 'waiting' status."""
    waiting_kind = ""
    queued = False
    with get_session() as db:
        run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
        if not run:
            return {"error": "Run not found", "status_code": 404}
        if run.status != "waiting":
            return {"error": f"Run is not waiting (status: {run.status})", "status_code": 409}
        if run.run_data:
            try:
                resume_scope = json.loads(run.run_data or '{}')
                if not isinstance(resume_scope, dict):
                    raise ValueError('Invalid run context')
                waiting_kind = resume_scope.get('waiting_kind') or ''
                queued = resume_scope.get("source_type") == "workflow_queue"
            except Exception:
                return {'success':False, 'status':'waiting', 'status_code':409,
                        'error':'The paused workflow context is invalid. Review its ticket assignment before continuing.'}
            if resume_scope.get("approved_workflow_revision") or resume_scope.get("source_type") == "proactive_workflow_draft":
                failure = _stop_approved_workflow_if_scope_changed(db, run, resume_scope)
                if failure:
                    return failure

    if queued:
        failure = _recheck_queued_run_scope(run_id, accepting_result=True)
        if failure:
            return failure

    if waiting_kind == "run_briefing":
        return _handle_run_briefing_response(
            run_id, optional_input, expected_checkpoint=expected_checkpoint, literal_feedback=literal_feedback,
        )
    if waiting_kind == 'plan_prerequisites':
        from distr.core.planning.prerequisites import PlanPrerequisiteError, require_plan_prerequisites
        with get_session() as db:
            from distr.core.workflow.interactions import guard_workflow_checkpoint
            guard_workflow_checkpoint(db,run_id,expected_checkpoint)
            run = db.get(AutoWorkflowRun, int(run_id))
            if run is None:
                return {'success':False, 'status':'waiting', 'error':'The paused workflow run no longer exists.'}
            try:
                scope = json.loads(run.run_data or '{}')
                if not isinstance(scope, dict):
                    raise ValueError('Invalid run context')
            except (ValueError, TypeError):
                return {'success':False, 'status':'waiting', 'waiting_kind':'plan_prerequisites',
                        'error':'The paused workflow context is invalid. Review its ticket assignment before continuing.'}
            try:
                require_plan_prerequisites(run.ticket_id, run_id=run.id, project_id=scope.get('project_id'),
                                           board_id=run.board_id, session=db)
            except PlanPrerequisiteError as exc:
                return {'success':False, 'status':'waiting', 'waiting_kind':'plan_prerequisites', 'error':str(exc)}
            step_id = run.current_step_id
            step = db.get(AutoWorkflowStep, step_id) if step_id else None
            if step is None:
                return {'success':False, 'status':'waiting', 'error':'The paused step no longer exists.'}
            run.status, step.status = 'running', 'queued'
            scope.pop('waiting_kind', None)
            scope.pop('waiting_prompt', None)
            run.run_data = json.dumps(scope)
            db.commit()
        return StepDispatcher().run_in_workflow(int(step_id), int(run_id))
    if waiting_kind == "step_review":
        return _handle_step_review_response(
            run_id, optional_input, expected_checkpoint=expected_checkpoint, literal_feedback=literal_feedback,
        )
    if waiting_kind == "worker_needs_input":
        return _resume_worker_needs_input(run_id, optional_input,expected_checkpoint=expected_checkpoint)
    if waiting_kind == "approval" and literal_feedback:
        clean = (optional_input or "").strip()
        if not clean:
            return {"success": False, "status": "waiting", "status_code": 422, "error": "Feedback text is required."}

        with get_session() as db:
            from distr.core.workflow.interactions import guard_workflow_checkpoint

            guard_workflow_checkpoint(db, run_id, expected_checkpoint)
            run = lock_step_result_run(db, run_id)
            if not run or run.status != "waiting" or not run.current_step_id:
                return {"error": "No approval is waiting", "status_code": 409}
            step = db.get(AutoWorkflowStep, run.current_step_id)
            if not step or step.status != "waiting":
                return {"error": "No waiting step found", "status_code": 409}
            try:
                run_data = json.loads(run.run_data or "{}")
            except (TypeError, ValueError):
                run_data = {}
            if not isinstance(run_data, dict) or run_data.get("waiting_kind") != "approval":
                return {"error": "The workflow checkpoint changed before it could resume", "status_code": 409}

            step_id = step.id
            run.status = "running"
            step.status = "queued"
            run_data["feedback"] = clean
            for key in ("waiting_kind", "waiting_prompt", "waiting_result", "waiting_passed"):
                run_data.pop(key, None)
            run.run_data = json.dumps(run_data)
            db.commit()

        summary = "Re-running the step with your feedback."
        record_workflow_chat_event(run_id, "resumed", status="running", step_id=step_id, summary=summary)
        try:
            from distr.core.orchestration_events import emit_orchestration_event

            emit_orchestration_event(
                source="workflow", event_type="workflow_step_feedback_received", status="running",
                run_id=run_id, step_id=step_id, summary=summary,
                payload={"feedback": clean, "waiting_kind": "approval"},
            )
        except Exception:
            logger.debug("Could not emit approval feedback event", exc_info=True)

        dispatch = StepDispatcher().run_in_workflow(step_id, run_id)
        return {"success": True, "action": "retry_step", "step_id": step_id, "dispatch": dispatch}
    if waiting_kind == "restart_recovery":
        clean = (optional_input or "").strip()
        if not literal_feedback and clean.lower() in {"stop", "cancel", "abort"}:
            if not cancel_run(run_id, expected_checkpoint=expected_checkpoint, cancel_source="operator"):
                return {'error': 'The saved workflow scope changed. Review the run before stopping it.', 'status_code': 409}
            return {"success": True, "action": "end_run", "status": "cancelled"}
        with get_session() as db:
            from distr.core.workflow.interactions import guard_workflow_checkpoint
            if expected_checkpoint is None and db.get_bind().dialect.name == "sqlite":
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            guard_workflow_checkpoint(db,run_id,expected_checkpoint)
            run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
            if not run or run.status != "waiting" or run.completed_at is not None:
                return {"error": "The saved step is no longer waiting to resume", "status_code": 409}
            try:
                run_data = json.loads(run.run_data or "{}") or {}
            except Exception:
                run_data = {}
            if run_data.get("waiting_kind") != "restart_recovery":
                return {"error": "The workflow checkpoint changed before it could resume", "status_code": 409}
            from distr.core.db.kanban import ProjectExecutionEvent, ProjectExecutionSession

            if owner_reason := restart_owner_block_reason(db, run, run_data):
                recovery = run_data.get('restart_recovery')
                if isinstance(recovery, dict) and recovery.pop('auto_resume_pending', None):
                    run.run_data = json.dumps(run_data)
                    db.commit()
                return {'error': owner_reason, 'status_code': 409}
            reason = restart_resume_block_reason(db, run, run_data)
            if reason:
                recovery = run_data.get("restart_recovery")
                if not isinstance(recovery, dict):
                    return {"error": reason, "status_code": 409}
                recovery["blocked_reason"] = reason
                recovery.pop("auto_resume_pending", None)
                run_data["restart_recovery"] = recovery
                run_data["waiting_prompt"] = reason
                run.run_data = json.dumps(run_data)
                db.commit()
                return {"error": reason, "status_code": 409}
            step_id = int(run.current_step_id)
            step = db.get(AutoWorkflowStep, step_id)
            run.status = "running"
            step.status = "queued"
            if run.ticket_id:
                from distr.core.db.kanban import KanbanTicket
                ticket = db.get(KanbanTicket, run.ticket_id)
                if ticket:
                    ticket.workflow_status = "running"
            run_data.pop("waiting_kind", None)
            run_data.pop("waiting_prompt", None)
            recovery = dict(run_data.get("restart_recovery") or {})
            recovery.update({"available": False, "resumed": True})
            recovery.pop("auto_resume_pending", None)
            run_data["restart_recovery"] = recovery
            if clean:
                run_data["feedback"] = clean[:2000]
            run.run_data = json.dumps(run_data)
            # The provider process represented by a pre-restart session no
            # longer exists.  Close that durable row before the retry creates
            # a fresh session, otherwise Mission Control shows a ghost worker
            # waiting forever alongside the recovered work.
            interrupted = (
                db.query(ProjectExecutionSession)
                .filter(ProjectExecutionSession.run_id == int(run_id))
                .filter(ProjectExecutionSession.status.in_(["queued", "running", "waiting"]))
                .all()
            )
            completed_at = utc_now_naive()
            for execution in interrupted:
                execution.status = "cancelled"
                execution.error = "Superseded by the resumed restart-recovery attempt."
                execution.updated_at = completed_at
                execution.completed_at = completed_at
                db.add(ProjectExecutionEvent(
                    session_id=int(execution.id),
                    event_type="restart_recovery_resumed",
                    status="cancelled",
                    message=execution.error,
                    payload=json.dumps({"run_id": int(run_id), "step_id": int(step_id)}),
                ))
            db.commit()
        record_workflow_chat_event(
            run_id,
            "resumed",
            status="running",
            step_id=step_id,
            summary="Recovered the saved step after restart.",
        )
        return {
            "success": True,
            "action": "retry_step",
            "step_id": step_id,
            "dispatch": _dispatch_workflow_step(int(run_id), step_id),
        }
    if waiting_kind == "control_interrupt":
        clean = (optional_input or "").strip()
        lowered = clean.lower()
        resume_completed_step = False
        if not literal_feedback and (lowered in {"stop", "cancel", "abort"} or lowered.startswith("stop ")):
            cancel_run(run_id,expected_checkpoint=expected_checkpoint, cancel_source="operator")
            return {"success": True, "action": "end_run", "status": "cancelled"}
        if not literal_feedback and any(
            token in lowered for token in ("change worker", "swap model", "use cursor", "use codex", "use claude")
        ):
            try:
                from distr.core.workflow.service import apply_run_harness_steer

                steer=apply_run_harness_steer(run_id,clean or 'Change worker for the remaining steps',
                    source='control_interrupt',expected_checkpoint=expected_checkpoint)
                if steer.get('error') or steer.get('success') is False:return steer
                if expected_checkpoint is not None:
                    expected_checkpoint=steer.get('_checkpoint_scope',expected_checkpoint)
            except Exception as exc:
                logger.debug("control interrupt steer failed", exc_info=True)
                return {'success':False,'error':str(exc) or 'The worker change could not be applied.','status_code':409}
        with get_session() as db:
            from distr.core.workflow.interactions import guard_workflow_checkpoint
            guard_workflow_checkpoint(db,run_id,expected_checkpoint)
            run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
            if run and run.run_data:
                try:
                    run_data = json.loads(run.run_data or "{}") or {}
                except Exception:
                    run_data = {}
                if run.status != "waiting" or run_data.get("waiting_kind") != "control_interrupt":
                    return {"error": "This checkpoint is no longer waiting", "status_code": 409}
                budget = dict(run_data.get("power_budget") or {})
                if budget:
                    # Legacy waiting runs may still carry exhausted flags; clear
                    # them and proceed. Budget no longer gates continuation.
                    budget["exhausted"] = False
                    run_data["power_budget"] = budget
                    run_data.pop("power_budget_pending", None)
                    completed = run_data.pop("power_budget_step_result", {})
                    if completed.get("step_id") == run.current_step_id:
                        run_data["waiting_result"] = completed.get("result") or ""
                        run_data["waiting_passed"] = bool(completed.get("passed"))
                        resume_completed_step = True
                run_data.pop("waiting_kind", None)
                run_data.pop("waiting_prompt", None)
                run_data.pop("interrupt_context", None)
                run_data["human_intervention_state"] = "answer_received"
                run_data["next_action"] = "worker_continue"
                run_data["consecutive_step_failures"] = 0
                run_data.pop("validation_stalled_step_id", None)
                run_data.pop("validation_stall_count", None)
                if clean:
                    run_data["feedback"] = clean[:2000]
                run.status = "waiting" if resume_completed_step else "running"
                run.run_data = json.dumps(run_data)
                db.flush()
                if expected_checkpoint is not None:
                    from distr.core.workflow.interactions import _checkpoint_scope
                    expected_checkpoint=_checkpoint_scope(db.connection(),int(run_id),require_waiting=False)
                step = db.query(AutoWorkflowStep).filter(AutoWorkflowStep.id == run.current_step_id).first()
                if step:
                    step.status = "waiting" if resume_completed_step else "pending"
                db.commit()
                step_id = int(run.current_step_id or 0)
            else:
                return {"error": "Run not found", "status_code": 404}
        if step_id and not resume_completed_step:
            return {
                "success": True,
                "action": "dispatch_step",
                **_dispatch_workflow_step(int(run_id), int(step_id)),
            }
        if not step_id:
            return {"error": "No step to resume", "status_code": 409}

    from distr.core.workflow.router import StepRouter

    with get_session() as db:
        run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
        if not run:
            return {"error": "Run not found", "status_code": 404}
        step = db.query(AutoWorkflowStep).filter(
            AutoWorkflowStep.id == run.current_step_id,
        ).first()
        if not step or step.status != "waiting":
            return {"error": "No waiting step found", "status_code": 409}
        step_id = step.id

    router = StepRouter()
    decision = router.resume_from_feedback(step_id, run_id, optional_input,expected_checkpoint=expected_checkpoint)
    if decision.get("action") == "ignore":
        return {"success": False, "ignored": True, "status": decision.get("status")}
    record_workflow_chat_event(
        run_id,
        "resumed",
        status="running",
        step_id=step_id,
        summary="Workflow resumed with user input." if optional_input else "Workflow resumed.",
    )
    try:
        from distr.core.orchestration_events import emit_orchestration_event

        emit_orchestration_event(
            source="workflow",
            event_type="workflow_run_resumed",
            status="running",
            run_id=run_id,
            step_id=step_id,
            summary="Workflow resumed with user input." if optional_input else "Workflow resumed.",
            payload={"feedback": optional_input or ""},
        )
    except Exception:
        logger.debug("Could not emit orchestrator workflow_run_resumed event", exc_info=True)

    if waiting_kind == "approval" and not literal_feedback:
        try:
            from distr.core.orchestration_events import emit_orchestration_event

            with get_session() as db:
                run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
            emit_orchestration_event(
                source="approval",
                event_type="route_approval_granted",
                status="granted",
                run_id=run_id,
                step_id=step_id,
                workflow_id=getattr(run, "workflow_id", None) if run else None,
                ticket_id=getattr(run, "ticket_id", None) if run else None,
                board_id=getattr(run, "board_id", None) if run else None,
                summary=f"Step #{step_id} approved; workflow resumed.",
                payload={"feedback": optional_input or ""},
            )
        except Exception:
            logger.debug("Could not emit approval_granted event", exc_info=True)
    if optional_input and optional_input.strip():
        try:
            from distr.core.orchestration_events import emit_orchestration_event
            from distr.core.workflow.steering_memory import record_run_steering_feedback

            with get_session() as db:
                run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
            board_id = getattr(run, "board_id", None) if run else None
            workflow_id = getattr(run, "workflow_id", None) if run else None
            ticket_id = getattr(run, "ticket_id", None) if run else None
            project_id = None
            if run and run.run_data:
                try:
                    project_id = (json.loads(run.run_data or "{}") or {}).get("project_id")
                except Exception:
                    project_id = None
            event_type = "ide_iteration_completed" if waiting_kind == "ide_handoff" else "user_continuation"
            emit_orchestration_event(
                source="ide" if waiting_kind == "ide_handoff" else "workflow",
                event_type=event_type,
                status="completed",
                run_id=run_id,
                step_id=step_id,
                workflow_id=workflow_id,
                ticket_id=ticket_id,
                board_id=board_id,
                summary=(optional_input or "")[:500],
                payload={"feedback": optional_input or "", "waiting_kind": waiting_kind},
            )
            record_run_steering_feedback(
                run_id=run_id,
                message=optional_input.strip(),
                source="ide" if waiting_kind == "ide_handoff" else "workflow",
                event_type=event_type,
                workflow_id=workflow_id,
                step_id=step_id,
                board_id=board_id,
                ticket_id=ticket_id,
                project_id=int(project_id) if str(project_id or "").isdigit() else None,
                rule_type="ide_iteration" if waiting_kind == "ide_handoff" else "workflow_steering",
            )
        except Exception:
            logger.debug("Could not record workflow steering feedback", exc_info=True)

    # Resume must continue execution, not only update run state.
    action = (decision or {}).get("action")
    if action == "next_step":
        next_step_id = decision.get("step_id")
        wait_before = int(decision.get("wait_before_next") or 0)
        if next_step_id:
            try:
                from distr.core.workflow.run_briefing import maybe_pause_before_next_step

                with get_session() as db:
                    run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
                    run_data = json.loads(run.run_data or "{}") if run and run.run_data else {}
                stored_result = str(run_data.get("waiting_result") or "")
                stored_passed = bool(run_data.get("waiting_passed", True))
                if maybe_pause_before_next_step(
                    run_id=run_id,
                    completed_step_id=step_id,
                    passed=stored_passed,
                    result_text=stored_result or optional_input,
                    next_step_id=int(next_step_id),
                ):
                    return {
                        "success": True,
                        "action": "waiting",
                        "waiting_kind": "step_review",
                    }
            except Exception:
                logger.debug("step review checkpoint on resume failed", exc_info=True)
            try:
                if wait_before > 0:
                    import time
                    time.sleep(wait_before)
                os.environ["DECISIONS_WORKFLOW_STEP_ID"] = str(next_step_id)
                _update_workflow_thread_step(next_step_id)
                dispatcher = StepDispatcher()
                dispatch_result = dispatcher.run_in_workflow(int(next_step_id), int(run_id))
                return {
                    "success": True,
                    "action": "next_step",
                    "step_id": int(next_step_id),
                    "dispatch": dispatch_result,
                }
            except Exception as e:
                logger.error("continue_waiting_step dispatch failed: %s", e, exc_info=True)
                try:
                    complete_run(run_id, "failed")
                except Exception:
                    pass
                return {"error": f"Failed to dispatch next step: {e}", "status_code": 500}
    elif action == "end_run":
        status = decision.get("status", "completed")
        complete_run(run_id, status)
        return {"success": True, "action": "end_run", "status": status}

    return decision


def _approved_workflow_matches(db, workflow_id, revision):
    from distr.core.workflow.draft_launch import workflow_definition_revision

    workflow = db.get(AutoWorkflow, workflow_id)
    return workflow is not None and workflow_definition_revision(db, workflow) == revision


def _stop_changed_approved_workflow(run_id):
    from distr.core.workflow.draft_launch import WORKFLOW_DEFINITION_CHANGED

    complete_run(run_id, "failed", approval_definition_changed=True)
    return {"success": False, "status": "failed", "error": WORKFLOW_DEFINITION_CHANGED}


def _stop_approved_workflow_if_scope_changed(db, run, metadata):
    from distr.core.db.kanban import KanbanTicket, ProjectExecutionSession
    from distr.core.db.orchestrator import OrchestratorEvent
    from distr.core.workflow.draft_launch import (
        WORKFLOW_APPROVAL_FOLDER_CHANGED, WORKFLOW_APPROVAL_SCOPE_CHANGED,
        approved_draft_folder_matches, approved_draft_owns_scope,
    )

    event = db.query(OrchestratorEvent).filter_by(
        run_id=run.id, workflow_id=run.workflow_id, source="proactive_orchestrator",
        event_type="proactive_work_candidate", status="workflow_launched",
    ).first()
    owns_scope = approved_draft_owns_scope(db, run, event, metadata)
    if owns_scope and approved_draft_folder_matches(db, event, metadata):
        return None
    run_id = run.id
    reason = WORKFLOW_APPROVAL_FOLDER_CHANGED if owns_scope else WORKFLOW_APPROVAL_SCOPE_CHANGED
    warning = {"success": False, "status": "failed", "error": reason}
    metadata = dict(metadata) if isinstance(metadata, dict) else {}
    metadata.pop("waiting_kind", None)
    metadata.pop("waiting_prompt", None)
    metadata.pop("phase", None)
    metadata.update(approval_scope_changed=True, terminal_warning=reason)
    if owns_scope:
        metadata["approval_project_folder_changed"] = True
    if isinstance(metadata.get("result_packet"), dict):
        risk = metadata.get("risk_profile")
        packet = _finalize_result_packet_for_terminal_run(
            metadata["result_packet"], run_id=run_id, status="failed", risk_profile=risk if isinstance(risk, dict) else {},
        )
        metadata["result_packet"] = {**packet, "summary": reason}
    stopped = db.query(AutoWorkflowRun).filter(
        AutoWorkflowRun.id == run_id, AutoWorkflowRun.status == run.status,
        AutoWorkflowRun.run_data == run.run_data, AutoWorkflowRun.current_step_id == run.current_step_id,
    ).update({
        AutoWorkflowRun.run_data: json.dumps(metadata),
        AutoWorkflowRun.status: "failed",
        AutoWorkflowRun.completed_at: utc_now_naive(),
    }, synchronize_session=False)
    if not stopped:
        return {**warning, "status": "unconfirmed"}
    if owns_scope:
        # Re-read ticket ownership under the terminal write transaction.
        db.expire_all()
        if approved_draft_owns_scope(db, run, event, metadata):
            latest_run = db.query(AutoWorkflowRun.id).filter_by(ticket_id=run.ticket_id).order_by(AutoWorkflowRun.id.desc()).first()
            ticket = db.get(KanbanTicket, run.ticket_id)
            if latest_run and latest_run.id == run_id and ticket.workflow_status in {"running", "waiting"}:
                ticket.workflow_status = "failed"
    if event:
        event.status = "workflow_review_invalidated"
    active_routes = db.query(ProjectExecutionSession.project_id, ProjectExecutionSession.route_backend).filter(
        ProjectExecutionSession.run_id == run_id,
        ProjectExecutionSession.status.in_(("queued", "running", "waiting")),
    ).distinct().all()
    _cancel_linked_execution_sessions(db, [run_id], reason=reason,
                                      event_type="approval_scope_changed")
    # A reassigned ticket belongs to its new scope. Keep its status and chat intact.
    board_id = run.board_id
    db.commit()
    if active_routes:
        from distr.core.project_cli_backends.registry import terminate_backend_process

        for project_id, backend in active_routes:
            try:
                terminate_backend_process(project_id, backend, board_id=board_id, execution_id=run_id,
                                          execution_kind="workflow")
            except Exception:
                logger.debug("Could not stop the provider process for workflow run %d", run_id, exc_info=True)
    _cleanup_run(run_id)
    increment_workflow_updated()
    return warning


def workflow_accepts_worker_result(db, run, step_id: int, *, locked: bool = False) -> bool:
    if not accepts_step_result(run, step_id):
        return False
    try:
        metadata = json.loads(run.run_data or "{}")
    except (TypeError, ValueError):
        return False
    if not isinstance(metadata, dict):
        return False
    if metadata.get("approved_workflow_revision") or metadata.get("source_type") == "proactive_workflow_draft":
        return _stop_approved_workflow_if_scope_changed(db, run, metadata) is None
    if metadata.get("source_type") == "workflow_queue":
        if not locked and not _queued_run_scope_error(db, run, metadata):
            return True
        if not locked:
            run = lock_step_result_run(db, run.id)
            if not accepts_step_result(run, step_id):
                return False
            try:
                metadata = json.loads(run.run_data or "{}")
            except (TypeError, ValueError):
                metadata = None
        return _stop_queued_run_if_scope_changed(
            db, run, metadata, claimed_step_id=step_id, accepting_result=True,
        ) is None
    return True


def _recheck_approved_step_dispatch(run_id: int, step_id: int, revision: str | None) -> dict | None:
    with get_session() as db:
        run = db.get(AutoWorkflowRun, run_id)
        if not run or run.status not in {"running", "waiting"}:
            return {"success": False, "status": run.status if run else "missing"}
        try:
            scope = json.loads(run.run_data or "{}")
        except (TypeError, ValueError):
            scope = None
        failure = _stop_approved_workflow_if_scope_changed(db, run, scope)
        if failure:
            return failure
        if not accepts_step_result(run, step_id):
            return {"success": False, "status": run.status, "ignored": True}
        if scope.get("approved_workflow_revision") == revision and _approved_workflow_matches(db, run.workflow_id, revision):
            return None
    return _stop_changed_approved_workflow(run_id)


def complete_run(run_id: int, status: str = "completed", *, approval_definition_changed: bool = False) -> bool:
    """Mark a run as terminal and clean up resources."""
    with get_session() as db:
        run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
        if not run:
            return False
        try:
            run_data = json.loads(run.run_data or "{}")
        except Exception:
            run_data = {}
        if any(run_data.get(flag) for flag in (
            "approval_definition_changed", "approval_scope_changed", "queue_scope_changed",
        )):
            return False
        if run_data.get("source_type") == "workflow_queue":
            run = lock_step_result_run(db, run_id)
            if run is None:
                return False
            try:
                run_data = json.loads(run.run_data or "{}")
            except (TypeError, ValueError):
                run_data = None
            if (run.status not in ("running", "waiting")
                    and (not isinstance(run_data, dict) or run_data.get("queue_terminal_pending") != status
                         or run.status != status)):
                return False
            if _stop_queued_run_if_scope_changed(db, run, run_data, accepting_result=True):
                return False
            run_data.pop("queue_terminal_pending", None)
        revision = run_data.get("approved_workflow_revision")
        if ((revision or run_data.get("source_type") == "proactive_workflow_draft")
                and run.status in {"running", "waiting"}):
            failure = _stop_approved_workflow_if_scope_changed(db, run, run_data)
            if failure:
                return failure["status"] == "failed"
        if status == "completed" and revision and not _approved_workflow_matches(db, run.workflow_id, revision):
            status = "failed"
            approval_definition_changed = True
        if approval_definition_changed:
            if run.status not in {"running", "waiting"}:
                return False
            from distr.core.db.orchestrator import OrchestratorEvent
            from distr.core.workflow.draft_launch import WORKFLOW_DEFINITION_CHANGED

            run_data["approval_definition_changed"] = True
            run_data["terminal_warning"] = WORKFLOW_DEFINITION_CHANGED
            run.run_data = json.dumps(run_data)
            event = db.query(OrchestratorEvent).filter_by(
                run_id=run.id, workflow_id=run.workflow_id, source="proactive_orchestrator",
                event_type="proactive_work_candidate", status="workflow_launched",
            ).first()
            if event:
                event.status = "workflow_review_invalidated"
        # A terminal run cannot still be waiting for a provider or approval.
        # Keep that history in events, but clear the actionable current-state
        # fields so Mission Control and Telegram do not show a stale question.
        for waiting_key in (
            "waiting_kind",
            "waiting_prompt",
            "waiting_result",
            "waiting_passed",
            "provider_preflight_pending",
            "provider_preflight_prompt",
            "pending_provider_selection",
            "pending_route_approval",
            "route_approval_pending",
            "route_approval_prompt",
        ):
            run_data.pop(waiting_key, None)
        packet = dict(run_data.get("result_packet") or {})
        risk_profile = dict(run_data.get("risk_profile") or {})
        workflow_id = run.workflow_id
        board_id = run.board_id
        raw_ticket_id = getattr(run, "ticket_id", None)
        # Persisted run rows contain an integer or NULL here. Keep terminal
        # finalization defensive at the boundary: proxy/mock/sentinel values
        # must never be interpreted as a real ticket and moved through lanes.
        ticket_id = (
            int(raw_ticket_id)
            if isinstance(raw_ticket_id, int) and not isinstance(raw_ticket_id, bool)
            else None
        )
        project_id = run_data.get("project_id")
        execution_session_id = run_data.get("execution_session_id")
        auto_retry: Dict[str, Any] | None = None
        forced_terminal_status = str(run_data.get("forced_terminal_status") or "").strip().lower()
        if forced_terminal_status and status == "completed":
            status = forced_terminal_status
        if status == "completed" and workflow_id:
            # Completion must reflect the gates: a run whose latest
            # review/ship-audit result failed cannot be "completed" just
            # because a later (report) step passed.
            from distr.core.workflow.router import failing_gate_steps

            failing_gates = failing_gate_steps(db, run_id=run_id, workflow_id=workflow_id)
            if failing_gates:
                status = "failed"
                gate_names = [g.name or f"Step {g.id}" for g in failing_gates]
                run_data["completion_blocked_by_gates"] = [int(g.id) for g in failing_gates]
                if not run_data.get("terminal_warning"):
                    run_data["terminal_warning"] = (
                        "Completion blocked: latest result failed for "
                        + ", ".join(repr(n) for n in gate_names)
                        + "; the run stopped without sign-off."
                    )
                run.run_data = json.dumps(run_data)
        if packet:
            packet = _finalize_result_packet_for_terminal_run(
                packet,
                run_id=run_id,
                status=status,
                risk_profile=risk_profile,
            )
            requires_terminal_ui_quality = _run_requires_terminal_ui_quality(run_data, packet)
            if requires_terminal_ui_quality:
                packet = _record_packet_ui_quality_validation(
                    packet,
                    workflow_id=workflow_id,
                    run_id=run_id,
                    step_id=getattr(run, "current_step_id", None),
                    ticket_id=ticket_id,
                    board_id=board_id,
                    project_id=int(project_id) if str(project_id or "").isdigit() else None,
                    execution_session_id=int(execution_session_id) if str(execution_session_id or "").isdigit() else None,
                )
            e2e_smoke = _is_e2e_smoke_workflow(workflow_id)
            if (
                status == "completed"
                and requires_terminal_ui_quality
                and _packet_has_failed_ui_quality_validation(packet)
                and not e2e_smoke
            ):
                status = "failed"
                auto_retry = _maybe_auto_dispatch_terminal_ui_correction(
                    db,
                    run=run,
                    packet=packet,
                    run_data=run_data,
                )
                if auto_retry:
                    status = "running"
            if e2e_smoke:
                enforced_status, updated_packet, missing_checks = status, packet, []
            else:
                enforced_status, updated_packet, missing_checks = enforce_validation_requirements(
                    packet=packet,
                    run_status=status,
                    risk_profile=risk_profile,
                    requires_ui_quality=requires_terminal_ui_quality,
                )
            from distr.core.workflow.dogfood_gate import enforce_dogfood_exit_gate

            dogfood_status, updated_packet, dogfood_missing = enforce_dogfood_exit_gate(
                packet=updated_packet,
                run_status=enforced_status or status,
                workflow_id=workflow_id,
            )
            if dogfood_missing:
                missing_checks = list(missing_checks or []) + dogfood_missing
                logger.info(
                    "complete_run: dogfood gate for run %s, missing=%s",
                    run_id,
                    ",".join(dogfood_missing),
                )
            status = dogfood_status or enforced_status or status
            # Validation gates may adjust terminal status after the first packet
            # finalization. Reconcile once more so the run, packet, chat, and TTS
            # all report the same terminal truth.
            updated_packet = _finalize_result_packet_for_terminal_run(
                updated_packet,
                run_id=run_id,
                status=status,
                risk_profile=risk_profile,
            )
            status = updated_packet["status"]
            if run_data.get("terminal_warning"):
                updated_packet["summary"] = str(run_data["terminal_warning"])
            run_data["result_packet"] = updated_packet
            run.run_data = json.dumps(run_data)
        # Publish terminal run state and its human-visible ticket lifecycle in
        # one transaction.  Previously the run became ``completed`` first and
        # the ticket moved to QA later in ``_finalize_terminal_run``. Pollers
        # could therefore observe an impossible transient state (completed run
        # + In Progress ticket) and persist a false qualification failure.
        if ticket_id:
            from distr.core.db.kanban import KanbanLane, KanbanTicket

            ticket = db.query(KanbanTicket).filter(
                KanbanTicket.id == int(ticket_id)
            ).first()
            if ticket:
                if status == "completed":
                    from distr.core.kanban.canonical_launch import has_canonical_contract
                    from distr.core.kanban.lifecycle import move_ticket_to_delivery_lane
                    from distr.core.kanban.validation import ValidationBlocked

                    current_lane = db.query(KanbanLane).filter(
                        KanbanLane.id == int(ticket.lane_id)
                    ).first()
                    current_lane_name = str(
                        getattr(current_lane, "name", "") or ""
                    ).strip()
                    try:
                        if current_lane_name not in {"In Progress", "QA"}:
                            if has_canonical_contract(ticket):
                                raise ValidationBlocked("P0: The linked worker did not move the ticket to In Progress.")
                            move_ticket_to_delivery_lane(db, int(ticket_id), "In Progress")
                        move_ticket_to_delivery_lane(
                            db, int(ticket_id), "QA", raise_on_validation_failure=True,
                        )
                    except ValidationBlocked as exc:
                        status = "failed"
                        warning = f"Independent verification stopped this run at {exc}"
                        run_data["terminal_warning"] = warning
                        updated_packet = _finalize_result_packet_for_terminal_run(
                            run_data.get("result_packet") or {},
                            run_id=run_id,
                            status=status,
                            risk_profile=risk_profile,
                        )
                        updated_packet["summary"] = warning
                        run_data["result_packet"] = updated_packet
                ticket.workflow_status = status
                if status == "completed":
                    from distr.core.workflow.reply_delivery import terminal_reply_scope

                    if isinstance(ticket, KanbanTicket):
                        run_data["terminal_reply_scope"] = terminal_reply_scope(db, ticket)
                    if (isinstance(ticket, KanbanTicket) and run.workflow is not None
                            and _workflow_run_settings(run.workflow)["execution_mode"] == "sequential"
                            and run_data.get("skip_ticket_queue_advance") is not True):
                        scope = _ticket_queue_handoff_scope(ticket)
                        if scope is not None and (board_id is None or board_id == scope["board_id"]):
                            run_data["queue_handoff_pending"] = scope
                            run.run_data = json.dumps(run_data)
        if status == "completed":
            other_active_run = (
                db.query(AutoWorkflowRun.id)
                .filter(
                    AutoWorkflowRun.workflow_id == run.workflow_id,
                    AutoWorkflowRun.id != run.id,
                    AutoWorkflowRun.status.in_(["running", "waiting"]),
                )
                .first()
            )
            if other_active_run is None:
                # A successful run may leave its conditional branches unused.
                db.query(AutoWorkflowStep).filter(
                    AutoWorkflowStep.workflow_id == run.workflow_id,
                    AutoWorkflowStep.status.in_(["pending", "queued"]),
                ).update(
                    {AutoWorkflowStep.status: "skipped"},
                    synchronize_session=False,
                )
        run.status = status
        run.completed_at = None if auto_retry else utc_now_naive()
        if isinstance(run, AutoWorkflowRun) and status in {"completed", "failed", "cancelled"}:
            run_data["terminal_receipt_pending"] = status
            run.run_data = json.dumps(run_data)
        elif run_data.get("source_type") == "workflow_queue":
            run.run_data = json.dumps(run_data)
        db.commit()
    increment_workflow_updated()
    if auto_retry:
        try:
            os.environ["DECISIONS_WORKFLOW_STEP_ID"] = str(auto_retry["step_id"])
            _update_workflow_thread_step(int(auto_retry["step_id"]))
            dispatcher = StepDispatcher()
            dispatcher.run_in_workflow(int(auto_retry["step_id"]), int(run_id))
        except Exception:
            logger.error("Auto-dispatched terminal correction failed for run %s", run_id, exc_info=True)
            try:
                complete_run(run_id, "failed")
            except Exception:
                pass
        return True

    # Publish the committed outcome before optional artifact and audit work.
    summary = (run_data.get("result_packet") or {}).get("summary")
    summary = summary or (run_data.get("terminal_warning") if approval_definition_changed else None)
    summary = summary or f"Workflow run finished with status: {status}."
    record_workflow_chat_event(run_id, "completed", status=status, summary=summary)

    try:
        if status == "completed" and workflow_id and isinstance(run_data, dict):
            from distr.core.workspace_memory.demo_artifact import write_demo_artifact
            from distr.core.workspace_memory.pickup_handoff import read_handoff_preview

            packet = run_data.get("result_packet") or {}
            ticket_title = ""
            if ticket_id:
                try:
                    from distr.core.db.kanban import KanbanTicket

                    with get_session() as db:
                        t = db.query(KanbanTicket).filter(KanbanTicket.id == int(ticket_id)).first()
                        if t:
                            ticket_title = t.title or ""
                except Exception:
                    pass
            write_demo_artifact(
                workflow_id=int(workflow_id),
                run_id=run_id,
                ticket_title=ticket_title,
                handoff_summary=read_handoff_preview("runs", run_id),
                result_packet=packet if isinstance(packet, dict) else {},
            )
        if status == "failed" and workflow_id and isinstance(run_data, dict):
            packet = run_data.get("result_packet") or {}
            steps = packet.get("steps") or []
            last_fail = next(
                (s for s in reversed(steps) if str(s.get("status") or "").lower() == "failed"),
                None,
            )
            if last_fail and "playwright" in str(last_fail.get("step_name") or "").lower():
                from distr.core.workflow.dogfood_gate import create_playwright_failure_followup_ticket

                evidence = str(last_fail.get("result") or last_fail.get("step_result") or "")[:4000]
                create_playwright_failure_followup_ticket(
                    run_id=run_id,
                    workflow_id=workflow_id,
                    ticket_id=ticket_id,
                    board_id=board_id,
                    evidence=evidence,
                )
    except Exception:
        logger.debug("demo artifact / playwright follow-up failed for run %s", run_id, exc_info=True)
    try:
        if workflow_id and isinstance(run_data, dict) and not approval_definition_changed:
            from distr.core.db.projects import Project
            from distr.core.db.workflow import AutoWorkflow
            from distr.core.workflow.skill_provision import provision_workflow_skills

            project_id = run_data.get("project_id")
            route = run_data.get("execution_route") or {}
            backend_id = route.get("backend") or route.get("backend_id") or "pi"
            with get_session() as db:
                wf = db.query(AutoWorkflow).filter(AutoWorkflow.id == int(workflow_id)).first()
                project = None
                if project_id:
                    project = db.query(Project).filter(Project.id == int(project_id)).first()
                if wf and project and getattr(project, "folder_location", None):
                    provision_workflow_skills(
                        workflow=wf,
                        project_folder=project.folder_location,
                        backend_id=str(backend_id),
                        chain_type="post_chain",
                        run_id=run_id,
                        workflow_id=workflow_id,
                        ticket_id=ticket_id,
                        board_id=board_id,
                        project_id=getattr(project, "id", None),
                    )
    except Exception:
        logger.debug("Could not provision post_chain skills for run %s", run_id, exc_info=True)
    try:
        from distr.core.qualification import record_workflow_qualification

        record_workflow_qualification(
            run_data=run_data if isinstance(run_data, dict) else {},
            status=status,
            packet=(run_data.get("result_packet") or {}) if isinstance(run_data, dict) else {},
        )
    except Exception:
        # Qualification evidence must never interfere with customer workflow
        # finalization. The release report will show the missing run instead.
        logger.debug("Could not record qualification evidence for run %s", run_id, exc_info=True)
    try:
        from distr.core.orchestration_events import emit_orchestration_event

        emit_orchestration_event(
            source="workflow",
            event_type="workflow_run_completed",
            status=status,
            workflow_id=workflow_id,
            run_id=run_id,
            ticket_id=ticket_id,
            board_id=board_id,
            summary=summary,
        )
        increment_workflow_updated()
    except Exception:
        logger.debug("Could not emit orchestrator workflow_run_completed event", exc_info=True)
    try:
        if board_id is not None:
            from distr.gui.web.kanban_events import increment_kanban_updated
            increment_kanban_updated(board_id=board_id, event_type="run_completed", payload={
                "run_id": run_id,
                "ticket_id": ticket_id,
                "status": status,
            })
    except Exception:
        logger.debug("Could not emit run_completed kanban event", exc_info=True)
    _finalize_terminal_run(run_id, workflow_id, status)
    _clear_workflow_env()
    return True


class StepDispatcher(PostExecutionMixin, StepExecutorMixin):
    """Execute a single workflow step.

    Two public entry points:
    - ``run_isolated(step_id)`` — run one step, record result, done.
    - ``run_in_workflow(step_id, run_id)`` — run step, then hand off to StepRouter.

    Internal method groups (for future extraction):
    - Validation  : _validate_before_dispatch, _build_config
    - Execution   : _execute, _run_code/_run_playwright/_run_code_type,
                    _run_command, _run_http, _run_send_to_project_cli,
                    _run_recording, _run_agent
    - Post-exec   : _record_result_and_route, _record_result,
                    _notify_isolated_step_result, _enter_wait_state,
                    _append_workflow_step_audit
    - Helpers     : _load_step, _set_run_phase, _build_agent_prompt,
                    _resolve_recording_name, _get_run_context,
                    _generate_code, _set_status, _fail_step,
                    _augment_agent_result_with_tool_evidence
    """

    def __init__(self):
        # Guard against double-dispatch when a step completes via concurrent
        # callbacks (e.g. timeout watchdog fires at the same time as success).
        self._routed_steps: set = set()
        self._routed_lock = threading.Lock()

    # ── Public API ──────────────────────────────────────────────────

    def run_isolated(self, step_id: int) -> Dict[str, Any]:
        """Execute one step in isolation. No routing afterwards."""
        with _isolated_step_lock:
            if step_id in _isolated_steps_in_progress:
                logger.warning("run_isolated deduped: step_id=%s already in progress", step_id)
                return {"error": "Step execution already in progress"}
            _isolated_steps_in_progress.add(step_id)

        step_data = self._load_step(step_id)
        try:
            if "error" in step_data:
                return step_data
            logger.info("run_isolated: starting step_id=%s action_type=%s", step_id, step_data.get("action_type"))
            errors = self._validate_before_dispatch(step_data)
            if errors:
                error_text = f"Validation failed: {errors}"
                self._fail_step(step_id, error_text)
                self._notify_isolated_step_result(
                    step_data=step_data,
                    passed=False,
                    result_text=error_text,
                )
                return {"error": errors}
            self._set_status(step_id, "running")
            result = self._execute(step_data, run_id=None)
            if result.get("async"):
                return {"success": True, "message": result.get("message", "Step dispatched.")}
            self._record_result(
                step_id,
                run_id=None,
                result_text=result.get("output", ""),
                passed=result.get("passed", False),
                skip_wait=result.get("skip_wait", False),
            )
            self._notify_isolated_step_result(
                step_data=step_data,
                passed=bool(result.get("passed", False)),
                result_text=result.get("output", "") or ("Step completed." if result.get("passed", False) else "Step failed with no output."),
            )
            logger.info(
                "run_isolated: finished step_id=%s status=%s",
                step_id,
                "passed" if result.get("passed") else "failed",
            )
            return {"success": True, "status": "passed" if result.get("passed") else "failed"}
        finally:
            with _isolated_step_lock:
                _isolated_steps_in_progress.discard(step_id)

    def run_in_workflow(self, step_id: int, run_id: int) -> Dict[str, Any]:
        """Execute step within a workflow run, then hand off to StepRouter."""
        from distr.core.workflow.run_control import hold_before_step

        paused = hold_before_step(run_id, step_id)
        if paused is not None:
            return paused
        from distr.core.planning.prerequisites import PlanPrerequisiteError, require_plan_prerequisites
        approved_step = None
        definition_changed = False
        queued_run = False
        with get_session() as db:
            current_run = db.get(AutoWorkflowRun, int(run_id))
            if current_run is not None and current_run.status in {'running', 'waiting'}:
                run_scope = {}
                try:
                    run_scope = json.loads(current_run.run_data or '{}')
                    if not isinstance(run_scope, dict):
                        raise ValueError('Invalid run context')
                    queued_run = run_scope.get("source_type") == "workflow_queue"
                    revision = run_scope.get("approved_workflow_revision")
                    approved = revision or run_scope.get("source_type") == "proactive_workflow_draft"
                    if approved:
                        connection = db.connection()
                        if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
                            connection.exec_driver_sql("BEGIN")
                        failure = _stop_approved_workflow_if_scope_changed(db, current_run, run_scope)
                        if failure:
                            return failure
                    require_plan_prerequisites(current_run.ticket_id, run_id=current_run.id,
                        project_id=run_scope.get('project_id'), board_id=current_run.board_id, session=db)
                except (ValueError, TypeError, AttributeError) as exc:
                    message = str(exc) if isinstance(exc, PlanPrerequisiteError) else 'The workflow context is invalid. Review its ticket assignment before continuing.'
                    current_run.status = 'waiting'
                    if isinstance(exc, PlanPrerequisiteError) and isinstance(run_scope, dict):
                        run_scope.update(waiting_kind='plan_prerequisites', waiting_prompt=message)
                        current_run.run_data = json.dumps(run_scope)
                    # Malformed source metadata stays byte-for-byte available
                    # for diagnosis/repair; do not replace it with an empty map.
                    db.commit()
                    return {'success':False, 'status':'waiting', 'status_code':409, 'waiting_kind':'plan_prerequisites', 'error':message}
                if approved:
                    if _approved_workflow_matches(db, current_run.workflow_id, revision):
                        approved_step = self._load_step(step_id, db=db)
                        definition_changed = approved_step.get("workflow_id") != current_run.workflow_id
                    else:
                        definition_changed = True
        if definition_changed:
            return _stop_changed_approved_workflow(run_id)
        if queued_run:
            failure = _recheck_queued_run_scope(run_id)
            if failure:
                return failure
        # Idempotency guard: if this exact run/step is already actively executing,
        # treat duplicate dispatches as no-ops (UI double-click, duplicate callback,
        # or concurrent orchestration paths).
        try:
            with get_session() as db:
                step = db.query(AutoWorkflowStep).filter(AutoWorkflowStep.id == step_id).first()
                run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
                if not run or run.status not in ("running", "waiting"):
                    logger.info(
                        "run_in_workflow blocked terminal run dispatch: run_id=%s step_id=%s status=%s",
                        run_id,
                        step_id,
                        getattr(run, "status", "missing"),
                    )
                    return {
                        "success": False,
                        "status": getattr(run, "status", "missing"),
                        "cancelled": getattr(run, "status", "") == "cancelled",
                        "message": "Run is terminal; step dispatch was suppressed.",
                    }
                if step and run and run.current_step_id == step_id and step.status == "running":
                    logger.warning(
                        "run_in_workflow deduped: run_id=%s step_id=%s already running",
                        run_id,
                        step_id,
                    )
                    return {"success": True, "message": "Step already in progress.", "deduped": True}
        except Exception:
            logger.debug("run_in_workflow dedupe check failed", exc_info=True)

        self._consume_pending_coordination_replan(run_id=run_id, step_id=step_id)

        step_data = approved_step if approved_step is not None else self._load_step(step_id)
        if "error" in step_data:
            return step_data
        if self._enter_requested_pre_execution_gate(step_data, run_id):
            return {
                "success": True,
                "status": "waiting",
                "waiting_kind": "pre_execution_approval",
                "run_id": run_id,
                "step_id": step_id,
            }
        self._set_run_phase(run_id, step_data)
        emit_step_activity(
            run_id=run_id,
            step_id=step_id,
            event_type="workflow_step_started",
            status="running",
            summary=f"Started {step_data.get('name') or f'step {step_id}'}.",
            payload={
                "step_name": step_data.get("name"),
                "action_type": step_data.get("action_type"),
                "position": step_data.get("position"),
                **({"live_action": step_data["config"]["live_action"],
                    "step_input_sha256": step_data.get("step_input_sha256")}
                   if isinstance(step_data.get("config", {}).get("live_action"), dict) else {}),
            },
        )
        errors = self._validate_before_dispatch(step_data)
        if errors:
            self._fail_step(step_id, f"Validation failed: {errors}", run_id=run_id)
            emit_step_activity(
                run_id=run_id,
                step_id=step_id,
                event_type="workflow_step_preflight_failed",
                status="failed",
                summary=f"Validation failed: {errors}",
                payload={"phase": "validation", "error": errors},
            )
            record_workflow_chat_event(
                run_id,
                "step_failed",
                status="failed",
                step_id=step_id,
                step_name=step_data.get("name"),
                summary=f"Validation failed: {errors}",
            )
            return {"error": errors}
        preflight = build_step_preflight(step_data, run_id)
        if queued_run:
            failure = _recheck_queued_run_scope(run_id)
            if failure:
                return failure
        if approved_step is not None:
            # Preflight can outlive the ownership and definition checks that
            # loaded this step. Recheck before applying the result or starting work.
            failure = _recheck_approved_step_dispatch(run_id, step_id, revision)
            if failure:
                return failure
        emit_step_activity(
            run_id=run_id,
            step_id=step_id,
            event_type="workflow_step_preflight",
            status="passed" if preflight.get("ok") else "failed",
            summary=preflight.get("summary") or "Preflight checked.",
            payload=preflight,
        )
        if not preflight.get("ok"):
            error_text = preflight.get("summary") or "Preflight failed."
            failed_checks = [
                str(item.get("message") or item.get("name") or "")
                for item in preflight.get("checks", [])
                if not item.get("ok")
            ]
            if failed_checks:
                error_text = f"{error_text} {'; '.join(failed_checks)}"
            self._fail_step(step_id, error_text, run_id=run_id)
            record_workflow_chat_event(
                run_id,
                "step_failed",
                status="failed",
                step_id=step_id,
                step_name=step_data.get("name"),
                summary=error_text,
            )
            return {"error": error_text, "preflight": preflight}
        self._set_status(step_id, "running")
        record_workflow_chat_event(
            run_id,
            "step_started",
            status="running",
            step_id=step_id,
            step_name=step_data.get("name"),
            summary=f"Started {step_data.get('name') or f'step {step_id}'}.",
            phase=step_data.get("phase"),
        )
        try:
            with get_session() as db:
                run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
                if run and run.ticket_id:
                    append_ticket_audit_entry(
                        db,
                        ticket_id=int(run.ticket_id),
                        run_id=run_id,
                        step_id=step_id,
                        step_result_id=None,
                        execution_lane="workflow",
                        status="running",
                        final_verdict="cannot_determine",
                        summary=f"{step_data.get('name') or f'Step {step_id}'} started",
                        details=f"Step {step_id} entered running state.",
                    )
                    db.commit()
        except Exception:
            logger.debug("Could not write step-start audit entry", exc_info=True)
        try:
            from distr.core.kanban.ticket_workflow_engagement import notify_ticket_workflow_step_started

            notify_ticket_workflow_step_started(run_id, step_id)
        except Exception:
            logger.debug("Could not send ticket workflow step-start engagement", exc_info=True)
        if approved_step is not None:
            # Step-start activity and engagement can outlive the prior check.
            failure = _recheck_approved_step_dispatch(run_id, step_id, revision)
            if failure:
                return failure
        if _enter_controlled_restart_recovery(run_id, step_id):
            return {
                "success": True,
                "action": "waiting",
                "waiting_kind": "restart_recovery",
                "step_id": int(step_id),
            }
        try:
            if approved_step is not None:
                step_data = {**step_data, "_approved_workflow_revision": revision}
            result = self._execute(step_data, run_id=run_id)
        except Exception as exc:
            # A backend adapter bug must become a terminal step result. Letting it
            # escape leaves the run and ticket marked "running" until restart,
            # which presents as a forever spinner in mission control.
            error_text = f"Step execution failed unexpectedly: {exc}"
            with get_session() as db:
                if not workflow_accepts_worker_result(db, db.get(AutoWorkflowRun, run_id), step_id):
                    return {"success": False, "ignored": True}
            logger.exception("Workflow step crashed run_id=%s step_id=%s", run_id, step_id)
            record_workflow_chat_event(
                run_id,
                "step_failed",
                status="failed",
                step_id=step_id,
                step_name=step_data.get("name"),
                summary=error_text,
            )
            emit_step_activity(
                run_id=run_id,
                step_id=step_id,
                event_type="workflow_step_crashed",
                status="failed",
                summary=error_text,
                payload={"error": str(exc), "phase": "execution"},
            )
            self._record_result_and_route(
                step_id,
                run_id=run_id,
                result_text=error_text,
                passed=False,
                skip_wait=True,
            )
            return {"error": error_text, "status": "failed", "passed": False}
        if "dispatch_stopped" in result:
            return result["dispatch_stopped"]
        if result.get("async"):
            return {"success": True, "message": result.get("message", "Step dispatched.")}
        with get_session() as db:
            if not workflow_accepts_worker_result(db, db.get(AutoWorkflowRun, run_id), step_id):
                return {"success": False, "ignored": True}
        if not queued_run:
            record_workflow_chat_event(
                run_id,
                "step_completed" if result.get("passed") else "step_failed",
                status="passed" if result.get("passed") else "failed",
                step_id=step_id,
                step_name=step_data.get("name"),
                summary=result.get("output", "") or ("Step completed." if result.get("passed") else "Step failed."),
            )
        self._record_result_and_route(
            step_id,
            run_id=run_id,
            result_text=result.get("output", ""),
            passed=result.get("passed", False),
            skip_wait=result.get("skip_wait", False),
        )
        # If step entered waiting state, return early — routing handled by wait state
        with get_session() as db:
            if queued_run:
                run = db.get(AutoWorkflowRun, run_id)
                try:
                    run_data = json.loads(run.run_data or "{}") if run else {}
                except (TypeError, ValueError):
                    run_data = None
                if isinstance(run_data, dict) and run_data.get("queue_scope_changed") is True:
                    return {"success": False, "status": "failed", "error": run_data.get("terminal_warning")}
            step = db.query(AutoWorkflowStep).filter(AutoWorkflowStep.id == step_id).first()
            if step and should_pause_after_step(
                run_id=run_id,
                step_wait_for_continue=bool(step.wait_for_continue),
                skip_wait=bool(result.get("skip_wait", False)),
            ) and step.status == "waiting":
                return {"success": True, "status": "waiting",
                        "output": result.get("output", ""), "passed": result.get("passed", False)}
        return {
            "success": True, "status": "passed" if result.get("passed") else "failed",
            "output": result.get("output", ""), "passed": result.get("passed", False),
        }

    def _set_run_phase(self, run_id: int, step_data: Dict[str, Any]) -> None:
        """Update run_data with current phase for progress reporting."""
        try:
            workflow_id = step_data.get("workflow_id")
            position = int(step_data.get("position", 0))
            name = (step_data.get("name") or "").strip().lower()
            total_steps = 0
            with get_session() as db:
                if workflow_id is not None:
                    total_steps = db.query(AutoWorkflowStep).filter(
                        AutoWorkflowStep.workflow_id == workflow_id).count()
                phase = "execution"
                if "plan" in name:
                    phase = "planning"
                elif "valid" in name or "verify" in name or "test" in name:
                    phase = "validation"
                elif total_steps > 0:
                    if position <= 0:
                        phase = "planning"
                    elif position >= total_steps - 1:
                        phase = "validation"

                run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
                if not run:
                    return
                run_data = json.loads(run.run_data or "{}")
                run_data["phase"] = phase
                run_data["current_step_id"] = step_data.get("id")
                run_data["current_step_name"] = step_data.get("name")
                run.run_data = json.dumps(run_data)
                board_id = run.board_id
                ticket_id = run.ticket_id
                db.commit()
            try:
                if board_id is not None:
                    from distr.gui.web.kanban_events import increment_kanban_updated
                    increment_kanban_updated(board_id=board_id, event_type="run_phase", payload={
                        "run_id": run_id,
                        "ticket_id": ticket_id,
                        "phase": phase,
                        "step_id": step_data.get("id"),
                        "step_name": step_data.get("name"),
                    })
            except Exception:
                logger.debug("Could not emit run_phase kanban event", exc_info=True)
        except Exception:
            logger.debug("Could not update run phase for run %s", run_id, exc_info=True)

    # ── Step loading ────────────────────────────────────────────────

    def _load_step(self, step_id: int, *, db=None) -> Dict[str, Any]:
        """Load step data from the database."""
        with (get_session() if db is None else nullcontext(db)) as session:
            step = session.query(AutoWorkflowStep).filter(AutoWorkflowStep.id == step_id).first()
            if not step:
                return {"error": "Step not found"}
            data = {
                "id": step.id, "name": step.name,
                "description": step.description or "",
                "position": step.position,
                "action_type": step.action_type or "agent_instruction",
                "step_type": step.step_type or step.action_type or "agent_instruction",
                "instruction": step.instruction or "",
                "code": step.code or "",
                "recording_filename": step.recording_filename or "",
                "action_id": step.action_id,
                "workflow_id": step.workflow_id,
                "config": json.loads(step.config) if step.config else {},
                "wait_for_continue": step.wait_for_continue or False,
                "timeout_seconds": step.timeout_seconds or 300,
                "max_retries": step.max_retries or 0,
                "require_approval": step.require_approval or False,
                "validation_type": step.validation_type or "none",
                "validation_prompt": step.validation_prompt or "",
                "verification": step.verification or "",
                "routing_mode": step.routing_mode or "static",
                "routing_prompt": step.routing_prompt or "",
                "on_pass_goto": step.on_pass_goto,
                "on_fail_goto": step.on_fail_goto,
                "wait_before_next": step.wait_before_next or 0,
            }
            if isinstance(data["config"].get("live_action"), dict):
                from distr.core.kanban.landing_actions import step_input_digest
                data["step_input_sha256"] = step_input_digest(step)
            if db is not None and step.action_type in {"decision_action", "play_recording"}:
                from distr.core.workflow.draft_launch import workflow_step_action

                data["approved_action"] = workflow_step_action(session, step)
            return data

    def _enter_requested_pre_execution_gate(
        self,
        step_data: Dict[str, Any],
        run_id: int,
    ) -> bool:
        """Hold an explicitly protected role before any side effect executes."""
        from distr.core.work_intake.execution_policy import infer_step_role

        role = infer_step_role(step_data)
        with get_session() as db:
            run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
            if not run:
                return False
            try:
                run_data = json.loads(getattr(run, "run_data", None) or "{}") or {}
            except Exception:
                run_data = {}
            policy = run_data.get("requested_execution_policy")
            policy = policy if isinstance(policy, dict) else {}
            protected = {
                str(value).strip().lower()
                for value in (policy.get("approval_before_roles") or [])
            }
            approved = {int(value) for value in (run_data.get("approved_pre_execution_steps") or [])}
            live_action = step_data.get("config", {}).get("live_action")
            if isinstance(live_action, dict):
                from distr.core.kanban.landing_actions import has_approved_live_step
                if has_approved_live_step(db, run, step_data):
                    return False
            elif role not in protected or int(step_data["id"]) in approved:
                return False
            if (
                run.status == "waiting"
                and str(run_data.get("waiting_kind") or "") == "pre_execution_approval"
                and int(getattr(run, "current_step_id", None) or 0) == int(step_data["id"])
            ):
                return True
            step = db.query(AutoWorkflowStep).filter(
                AutoWorkflowStep.id == int(step_data["id"])
            ).first()
            if not step:
                return False
            run.status = "waiting"
            run.current_step_id = int(step.id)
            step.status = "waiting"
            run_data["waiting_kind"] = "pre_execution_approval"
            run_data["waiting_prompt"] = (
                (f"Approve {live_action.get('action')} to {live_action.get('environment')} at "
                 f"{live_action.get('head_commit')} before this step runs.") if isinstance(live_action, dict) else
                f"Approve before {step.name or role}. No {role} action has run yet."
            )
            run.run_data = json.dumps(run_data)
            db.commit()
            workflow_id = int(run.workflow_id)
            ticket_id = run.ticket_id

        record_workflow_chat_event(
            run_id,
            "waiting",
            status="waiting",
            step_id=int(step_data["id"]),
            step_name=step_data.get("name"),
            summary=f"Waiting for approval before {step_data.get('name') or role}.",
        )
        try:
            from distr.core.kanban.ticket_workflow_engagement import notify_ticket_workflow_progress

            notify_ticket_workflow_progress(
                run_id=run_id,
                step_id=int(step_data["id"]),
                body=(
                    f"Run #{run_id} is ready for {step_data.get('name') or role}. "
                    f"Approve to proceed or Stop to cancel. No {role} action has run yet."
                ),
                state_fingerprint=f"pre-execution-approval:{run_id}:{step_data['id']}",
                priority="high",
                requires_response=True,
            )
        except Exception:
            logger.warning("Could not notify pre-execution approval run=%s", run_id, exc_info=True)
        try:
            from distr.core.orchestrator import emit_approval_event

            emit_approval_event(
                event_type="approval_requested",
                workflow_id=workflow_id,
                run_id=run_id,
                step_id=int(step_data["id"]),
                ticket_id=ticket_id,
                summary=f"Approval required before {step_data.get('name') or role}.",
                payload={"step_role": role, "pre_execution": True},
            )
        except Exception:
            logger.debug("Could not emit pre-execution approval event", exc_info=True)
        return True

    def _consume_pending_coordination_replan(self, *, run_id: int, step_id: int) -> None:
        """Apply deferred plan/route reallocation before the worker starts."""
        try:
            from distr.core.settings import load_settings_from_db
            from distr.core.workflow.coordination_plan import (
                consume_step_replan,
                coordination_plan_routes,
            )

            with get_session() as db:
                run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
                if not run:
                    return
                try:
                    run_data = json.loads(run.run_data or "{}") or {}
                except Exception:
                    run_data = {}
                plan = run_data.get("coordination_plan")
                if not isinstance(plan, dict) or not plan.get("assignments"):
                    return
                assignment = (plan.get("assignments") or {}).get(str(int(step_id)))
                if not isinstance(assignment, dict):
                    return
                if bool(plan.get("manual_route_locked")):
                    locked_route = dict(assignment.get("primary_route") or {})
                    if locked_route:
                        current = (
                            dict(run_data.get("execution_route") or {})
                            if isinstance(run_data.get("execution_route"), dict)
                            else {}
                        )
                        run_data["execution_route"] = {**current, **locked_route}
                        step_routes, role_routes = coordination_plan_routes(plan)
                        run_data["step_routes"] = step_routes
                        run_data["step_role_routes"] = role_routes
                        run.run_data = json.dumps(run_data)
                        db.commit()
                    return
                if not assignment.get("needs_replan"):
                    return
                workflow = (
                    db.query(AutoWorkflow)
                    .filter(AutoWorkflow.id == int(run.workflow_id))
                    .first()
                )
                if workflow is not None:
                    # Ensure steps are available for role-policy refresh.
                    _ = list(getattr(workflow, "steps", None) or [])
                revised, revision = consume_step_replan(
                    plan,
                    step_id=int(step_id),
                    run_data=run_data,
                    settings=load_settings_from_db(),
                    workflow=workflow,
                )
                if not revision:
                    return
                run_data["coordination_plan"] = revised
                step_routes, role_routes = coordination_plan_routes(revised)
                run_data["step_routes"] = step_routes
                run_data["step_role_routes"] = role_routes
                new_route = dict(revision.get("new_route") or {})
                if new_route:
                    current = (
                        dict(run_data.get("execution_route") or {})
                        if isinstance(run_data.get("execution_route"), dict)
                        else {}
                    )
                    run_data["execution_route"] = {**current, **new_route}
                run.run_data = json.dumps(run_data)
                workflow_id = run.workflow_id
                ticket_id = getattr(run, "ticket_id", None)
                board_id = getattr(run, "board_id", None)
                project_id = run_data.get("project_id")
                db.commit()
            try:
                from distr.core.orchestration_events import emit_orchestration_event

                emit_orchestration_event(
                    source="orchestrator",
                    event_type="coordination_plan_revised",
                    status="ready",
                    workflow_id=workflow_id,
                    run_id=int(run_id),
                    step_id=int(step_id),
                    ticket_id=ticket_id,
                    board_id=board_id,
                    project_id=project_id,
                    summary=(
                        f"Dispatch reallocated step #{step_id}: "
                        f"{revision.get('reason') or 'needs_replan consumed'}."
                    ),
                    payload={"revision": revision, "coordination_plan": revised},
                )
            except Exception:
                logger.debug("Could not emit dispatch replan event", exc_info=True)
        except Exception:
            logger.debug("consume pending coordination replan failed", exc_info=True)

    # ── Validation ──────────────────────────────────────────────────

    def _validate_before_dispatch(self, step_data: Dict[str, Any]) -> Optional[str]:
        """Validate step config before execution. Returns error string or None."""
        return _validate_step(step_data)

    def _build_config(self, step_data: Dict[str, Any]) -> dict:
        """Build a config dict suitable for StepValidator from step data."""
        return build_step_config(step_data)

    # ── Execution, step-type handlers, agent ── see step_executor.py
    # ── Post-execution: routing, recording, notifications ── see post_execution.py

    def _set_status(
        self, step_id: int, status: str, result: Optional[str] = None, *, run_id: int | None = None,
    ) -> None:
        """Update step status in DB and push websocket notification."""
        with get_session() as db:
            step = db.query(AutoWorkflowStep).filter(AutoWorkflowStep.id == step_id).first()
            if step:
                step.status = status
                if result is not None:
                    step.result = result
                    if run_id is not None:
                        run = db.get(AutoWorkflowRun, run_id)
                        if run is not None and run.workflow_id == step.workflow_id:
                            db.add(AutoWorkflowStepResult(
                                step_id=step_id, run_id=run_id, agent_response=result, status=status,
                            ))
                db.commit()
        increment_workflow_updated()

    def _fail_step(self, step_id: int, error_msg: str, *, run_id: int | None = None) -> None:
        """Mark step as failed with error message."""
        from distr.core.secret_redaction import redact_stop_report

        result = truncate_step_summary(redact_stop_report(error_msg), "failed")
        self._set_status(step_id, "failed", result=result, run_id=run_id)
