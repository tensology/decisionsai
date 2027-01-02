"""Orphan run cleanup, execution session reconciliation, and restart recovery."""
import json
import os
import re
import threading
from typing import Any, Dict, List, Optional

from distr.core.db.workflow import (
    AutoWorkflow, AutoWorkflowStep, AutoWorkflowRun,
    AutoWorkflowStepResult,
)
from distr.core.workflow.dispatcher._runtime import disp_mod as _d

_INVALID_CONVERSATION_HISTORY_RE = re.compile(r"invalid\s+conversation\s+history", re.IGNORECASE)
_EMPTY_CONTENT_RE = re.compile(
    r"must\s+not\s+be\s+empty|must\s+be\s+non-?empty|must\s+have\s+non-?empty|"
    r"non-?empty\s+content|cannot\s+be\s+empty|should\s+not\s+be\s+empty",
    re.IGNORECASE,
)
_HISTORY_LOCATOR_RE = re.compile(
    r"role[^a-z0-9]{0,2}assistant|assistant\s+message|message\s+at\s+position|"
    r"messages\.\d+|messages\[\d+\]",
    re.IGNORECASE,
)
_AUTH_METHOD_UNRESOLVED_PHRASE = "could not resolve authentication method"
_SESSION_POINTER_KEYS = ("cli_session_id", "provider_session_id", "resume_session_id", "backend_session_id")
_STARTUP_CLEANUP_PID: int | None = None


def startup_cleanup_already_ran() -> bool:
    """True when this process already reconciled interrupted runs."""
    return _STARTUP_CLEANUP_PID == os.getpid()


def mark_startup_cleanup_ran() -> None:
    """Record that this process finished its one startup reconciliation."""
    global _STARTUP_CLEANUP_PID
    _STARTUP_CLEANUP_PID = os.getpid()


def live_workflow_workers_present() -> bool:
    """True when a running execution session still has a fresh heartbeat."""
    from datetime import timedelta

    from distr.core.db.kanban import ProjectExecutionEvent, ProjectExecutionSession
    from distr.core.workflow.run_health import HEARTBEAT_TIMEOUT_SECONDS

    now = _d().utc_now_naive()
    fresh_after = now - timedelta(seconds=max(5, int(HEARTBEAT_TIMEOUT_SECONDS)))
    with _d().get_session() as db:
        sessions = (
            db.query(ProjectExecutionSession)
            .filter(ProjectExecutionSession.status.in_(("queued", "running", "waiting")))
            .filter(ProjectExecutionSession.completed_at.is_(None))
            .all()
        )
        for session in sessions:
            latest = (
                db.query(ProjectExecutionEvent)
                .filter(ProjectExecutionEvent.session_id == int(session.id))
                .order_by(ProjectExecutionEvent.id.desc())
                .first()
            )
            stamp = getattr(latest, "created_at", None) or session.updated_at or session.started_at
            if stamp is not None and stamp >= fresh_after:
                return True
    return False


def is_unresumable_conversation_error(err_text: str | None) -> bool:
    """Narrow predicate: True only when replaying the saved conversation would deterministically fail.

    Requires specific transcript-corruption evidence (or stale resumed SDK auth resolution) so
    transient errors (503, timeouts, process kill on restart) never discard a healthy session.
    """
    raw = str(err_text or "").strip()
    if not raw:
        return False
    if _INVALID_CONVERSATION_HISTORY_RE.search(raw):
        return True
    if _AUTH_METHOD_UNRESOLVED_PHRASE in raw.lower():
        return True
    return bool(_EMPTY_CONTENT_RE.search(raw) and _HISTORY_LOCATOR_RE.search(raw))


def prepare_restart_session_strategy(
    db: Any,
    run: Any,
    run_data: dict[str, Any],
    *,
    last_error: str = "",
) -> bool:
    """Reset only a poisoned conversation session pointer while keeping worktree & checkpoint intact.

    Returns True when the saved conversation pointer was cleared for a fresh step attempt.
    """
    candidates: list[str] = []
    if last_error:
        candidates.append(str(last_error))
    for key in ("last_error", "terminal_warning", "error"):
        val = run_data.get(key)
        if isinstance(val, str) and val.strip():
            candidates.append(val)
    try:
        from distr.core.db.kanban import ProjectExecutionSession

        latest_sess = (
            db.query(ProjectExecutionSession)
            .filter(ProjectExecutionSession.run_id == int(run.id))
            .order_by(ProjectExecutionSession.id.desc())
            .first()
        )
        if latest_sess is not None:
            for attr in ("error", "error_message"):
                val = getattr(latest_sess, attr, None)
                if isinstance(val, str) and val.strip():
                    candidates.append(val)
    except Exception:
        pass

    poisoned = any(is_unresumable_conversation_error(msg) for msg in candidates)
    recovery = dict(run_data.get("restart_recovery") or {})
    if not poisoned:
        recovery["reset_conversation_session"] = False
        run_data["restart_recovery"] = recovery
        return False

    for key in _SESSION_POINTER_KEYS:
        if key in run_data:
            run_data[key] = None
    recovery["reset_conversation_session"] = True
    recovery["reset_reason"] = "unresumable_conversation_history"
    run_data["restart_recovery"] = recovery
    return True

def _cleanup_run(run_id: int) -> None:
    """Clean up a workflow run's WorkflowAgent and event loop."""
    with _d()._runs_lock:
        _d()._initializing_runs.discard(run_id)
        ctx = _d()._active_runs.pop(run_id, None)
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

    completed_at = _d().utc_now_naive()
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
    completed_at = _d().utc_now_naive()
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
    with _d().get_session() as db:
        orphans = (
            db.query(AutoWorkflowRun)
            .filter(AutoWorkflowRun.status == "running")
            .all()
        )
        recoverable = [run for run in orphans if getattr(run, "current_step_id", None)]
        terminal_orphans = [run for run in orphans if not getattr(run, "current_step_id", None)]
        recoverable_ids = [int(run.id) for run in recoverable]
        orphan_ids = [int(run.id) for run in terminal_orphans]
        replay_blockers: dict[int, str] = {}
        completed_at = _d().utc_now_naive()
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
            _d().logger.warning("Run %s cannot auto-resume: no saved current step", run.id)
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
                blocked_reason = (
                    _d().restart_owner_block_reason(db, run, run_data)
                    or _d().restart_resume_block_reason(db, run, run_data)
                )
                if blocked_reason:
                    replay_blockers[int(run.id)] = blocked_reason
                    run_data["restart_recovery"].update(available=False, blocked_reason=blocked_reason)
                    run_data["waiting_prompt"] = blocked_reason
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
                    if metadata.get('waiting_kind') == 'restart_recovery' and _d().restart_owner_block_reason(db, latest_run, metadata):
                        continue
                    if "queue_handoff_pending" in metadata or metadata.get("queue_handoff_finished") is True:
                        continue
                    if (metadata.get("source_type") == "workflow_queue"
                            and (metadata.get("queue_terminal_pending") or metadata.get("queue_scope_changed")
                                 or _d()._queued_run_scope_error(db, latest_run, metadata))):
                        continue
                ticket.workflow_status = str(latest_run.status)
        execution_ids = _d()._cancel_linked_execution_sessions(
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
                blocked_reason = replay_blockers.get(int(execution.run_id))
                execution.status = "waiting"
                execution.error = blocked_reason or "App restarted; the workflow can retry its saved current step."
                execution.updated_at = completed_at
                execution.completed_at = None
                db.add(ProjectExecutionEvent(
                    session_id=execution.id,
                    event_type="restart_recovery_blocked" if blocked_reason else "restart_recovery_available",
                    status="waiting",
                    message=execution.error,
                    payload=json.dumps({
                        "run_id": execution.run_id,
                        "previous_status": previous_status,
                        "recoverable": not blocked_reason,
                    }),
                ))
                recovered_execution_ids.append(int(execution.id))
        reconciled_ids = _d()._reconcile_terminal_execution_sessions(db, standalone_reports=standalone_reports)
        for run in orphans:
            reports.append(record_incomplete(db, run, "interrupted", "The app restarted before the run finished."))
        # Stall 9: mark any running/queued subagents in chat params as failed on startup
        from distr.core.db import Chat as _Chat
        from datetime import datetime as _dt, timezone as _tz
        _now_iso = _dt.now(_tz.utc).isoformat()
        for _chat in db.query(_Chat).filter(_Chat.params.isnot(None)).all():
            try:
                _params = json.loads(_chat.params or "{}")
            except Exception:
                continue
            if not isinstance(_params, dict):
                continue
            _dev = _params.get("development")
            if not isinstance(_dev, dict) or not isinstance(_dev.get("subagents"), list):
                continue
            _mutated = False
            for _sub in _dev["subagents"]:
                if isinstance(_sub, dict) and str(_sub.get("status") or "").lower() in ("running", "queued", "waiting"):
                    _sub["status"] = "failed"
                    _sub["error"] = "Interrupted by Decisions restart"
                    _sub["summary"] = "Interrupted by Decisions restart"
                    _sub["updated_at"] = _now_iso
                    _mutated = True
            if _mutated:
                _chat.params = json.dumps(_params)
        # Stall 12 (startup): cancel queued OrchestratorCorrectionAttempt rows for terminal runs
        try:
            from distr.core.db.orchestrator import OrchestratorCorrectionAttempt as _OCA
            _terminal_run_ids = [
                r_id for (r_id,) in db.query(AutoWorkflowRun.id).filter(
                    AutoWorkflowRun.status.in_(("completed", "failed", "cancelled"))
                ).all()
            ]
            if _terminal_run_ids:
                for _oca in db.query(_OCA).filter(
                    _OCA.run_id.in_(_terminal_run_ids),
                    _OCA.status == "queued",
                ).all():
                    _oca.status = "cancelled"
                    _oca.completed_at = completed_at
        except Exception:
            pass
        # H8: sweep any leftover running automation_runs (e.g., run 3010) after H2 reconciliation
        try:
            sweep_unrecoverable_automation_runs(db, limit=25, now_dt=completed_at)
        except Exception:
            pass
        db.commit()
        all_execution_ids = sorted(set(execution_ids + recovered_execution_ids + reconciled_ids))
        if orphan_ids or recoverable_ids or all_execution_ids:
            _d().logger.info(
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


def sweep_unrecoverable_automation_runs(
    db: Any,
    *,
    limit: int = 25,
    now_dt: Any = None,
) -> dict[str, Any]:
    """Bounded, idempotent sweep for orphaned `running` automation_runs after restart (VNX pattern)."""
    from distr.core.db.automation import AutomationRun

    completed_at = now_dt or _d().utc_now_naive()
    stuck_rows = (
        db.query(AutomationRun)
        .filter(AutomationRun.status == "running")
        .order_by(AutomationRun.id.asc())
        .limit(max(1, int(limit)))
        .all()
    )
    swept_ids: list[int] = []
    for row in stuck_rows:
        try:
            payload = json.loads(row.run_data or "{}")
            if not isinstance(payload, dict):
                payload = {}
        except (TypeError, ValueError):
            payload = {}
        payload["interrupted_by_restart"] = True
        payload["sweep_reason"] = "Orphaned automation run swept after app restart."
        row.status = "failed"
        row.completed_at = completed_at
        row.run_data = json.dumps(payload)
        swept_ids.append(int(row.id))
    return {"swept_ids": swept_ids, "count": len(swept_ids)}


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
    with _d().get_session() as db:
        run = _d().lock_step_result_run(db, run_id)
        if run is None or run.status != "waiting" or run.current_step_id != step_id:
            return
        try:
            data = json.loads(run.run_data or "{}")
        except (TypeError, ValueError):
            return
        if not isinstance(data, dict) or data.get("source_type") != "workflow_queue":
            return
        report = _d()._saved_queued_ide_report(db, run, data)
        if report is None:
            return
        if not _d().workflow_accepts_worker_result(db, run, step_id, locked=True):
            return
        data["ide_handoff_pending"] = True
        run.run_data = json.dumps(data)
        db.commit()
    _d().StepDispatcher()._record_result_and_route(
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
    with _d().get_session() as db:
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
                    queued_outcomes.append((_d()._recover_terminal_receipt, (
                        int(run.id), int(run.workflow_id), run.status, "queue_handoff_pending" in data,
                    )))
                continue
            if (isinstance(data.get("terminal_turn_pending"), dict)
                    and data["terminal_turn_pending"].get("status") == run.status):
                if not data.get("queue_terminal_pending") and (run.id, run.current_step_id) not in unconfirmed:
                    queued_outcomes.append((_d()._publish_saved_workflow_turn, (
                        int(run.id), "queue_handoff_pending" in data,
                    )))
                continue
            if run.status == "completed" and "queue_handoff_pending" in data:
                if not data.get("queue_terminal_pending") and (run.id, run.current_step_id) not in unconfirmed:
                    queued_outcomes.append((_d()._complete_ticket_queue_handoff, (int(run.id), int(run.workflow_id))))
                continue
            if data.get("source_type") == "workflow_queue":
                if run.status in {"completed", "failed"} and data.get("queue_terminal_pending") == run.status:
                    if (run.id, run.current_step_id) not in unconfirmed:
                        queued_outcomes.append((_d().complete_run, (int(run.id), run.status)))
                    continue
                if "early_ide_completion" in data:
                    if (run.status == "waiting" and run.current_step_id and (run.id, run.current_step_id) not in unconfirmed
                            and _d()._saved_queued_ide_report(db, run, data)):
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
            owner_reason = _d().restart_owner_block_reason(db, run, data)
            reason = owner_reason or _d().restart_resume_block_reason(db, run, data)
            if not reason:
                from distr.core.resume_recovery import resume_eligibility

                allowed, attempts = auto_resume_decision(
                    data, run.current_step_id or 0, max_resumes=__import__(
                        "distr.core.resume_recovery", fromlist=["max_auto_resumes"]
                    ).max_auto_resumes(),
                )
                if not allowed:
                    reason = "Automatic recovery retry limit reached"
                else:
                    decision = resume_eligibility({
                        "status": "resume_pending",
                        "attempts": attempts,
                        "interrupted_at": data.get("interrupted_at") or (
                            run.started_at.isoformat() if run.started_at else None
                        ),
                        "waiting_on_gate": bool(data.get("pending_route_approval")),
                    })
                    if not decision["eligible"]:
                        reason = decision["reason"]
            if reason:
                if isinstance(recovery, dict):
                    recovery["blocked_reason"] = reason
                if not owner_reason:
                    data["waiting_prompt"] = restart_prompt(run_label(data, ticket_id=run.ticket_id)) + " Recovery blocked: " + reason + "."
                _d().logger.warning("Run %s cannot auto-resume: %s", run.id, reason)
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
            result = _d().continue_waiting_step(run_id)
            if result.get("status_code") == 409:
                _d().logger.info("Run %s recovery checkpoint was already handled; leaving its current state intact", run_id)
                return
            if result.get("error") or (result.get("dispatch") or {}).get("error"):
                raise RuntimeError(result.get("error") or result["dispatch"]["error"])
            _d().logger.info("Run %s automatically resumed its saved step after restart", run_id)
        except Exception as exc:
            _d().logger.exception("Run %s automatic restart recovery failed", run_id)
            with _d().get_session() as db:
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
                _d().logger.exception("Could not launch startup recovery worker for run %s", args[0])
                if target is resume:
                    claimed_data, retry_data = eligible[args[0]]
                    with _d().get_session() as db:
                        db.query(AutoWorkflowRun).filter_by(id=args[0], status="waiting", run_data=claimed_data).update(
                            {AutoWorkflowRun.run_data: retry_data}, synchronize_session=False,
                        )
                        db.commit()
        else:
            target(*args)
    _d().increment_workflow_updated()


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
    with _d().get_session() as db:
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
        now = _d().utc_now_naive()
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
    _d().record_workflow_chat_event(
        run_id,
        "restart_recovery_available",
        status="waiting",
        step_id=int(step_id),
        summary="The active step was interrupted and can resume from its durable checkpoint.",
    )
    return True
