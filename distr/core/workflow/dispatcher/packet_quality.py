"""Run settings, developer context scoping, receipts, UI quality validation, and thread env."""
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

from distr.core.workflow_engine.context_assembly import WorkflowRunContext
from distr.core.db.workflow import (
    AutoWorkflow, AutoWorkflowStep, AutoWorkflowRun,
    AutoWorkflowStepResult,
)
from distr.core.kanban.lifecycle import DELIVERY_DONE_LANE
from distr.core.workflow.risk_and_audit import (
    infer_risk_profile,
    build_audit_gates,
    validation_rules_for_risk,
    enforce_validation_requirements,
)
from distr.core.workflow.dispatcher._runtime import disp_mod as _d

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
    settings = dict(_d().DEFAULT_RUN_SETTINGS)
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
        with _d().get_session() as db:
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
        _d().logger.debug("Could not record packet UI quality validation for run %s", run_id, exc_info=True)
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
