"""StepDispatcher execution engine class."""
import json
import threading
from contextlib import nullcontext
from typing import Any, Dict, List, Optional

from distr.core.db.workflow import (
    AutoWorkflow, AutoWorkflowStep, AutoWorkflowRun,
    AutoWorkflowStepResult,
)
from distr.core.workflow.step_executor import StepExecutorMixin
from distr.core.workflow.post_execution import PostExecutionMixin
from distr.core.workflow.dispatcher._runtime import disp_mod as _d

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
        with _d()._isolated_step_lock:
            if step_id in _d()._isolated_steps_in_progress:
                _d().logger.warning("run_isolated deduped: step_id=%s already in progress", step_id)
                return {"error": "Step execution already in progress"}
            _d()._isolated_steps_in_progress.add(step_id)

        step_data = self._load_step(step_id)
        try:
            if "error" in step_data:
                return step_data
            _d().logger.info("run_isolated: starting step_id=%s action_type=%s", step_id, step_data.get("action_type"))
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
            _d().logger.info(
                "run_isolated: finished step_id=%s status=%s",
                step_id,
                "passed" if result.get("passed") else "failed",
            )
            return {"success": True, "status": "passed" if result.get("passed") else "failed"}
        finally:
            with _d()._isolated_step_lock:
                _d()._isolated_steps_in_progress.discard(step_id)

    def run_in_workflow(self, step_id: int, run_id: int) -> Dict[str, Any]:
        """Execute step within a workflow run, then hand off to StepRouter."""
        from distr.core.workflow.run_control import hold_before_step

        paused = hold_before_step(run_id, step_id)
        if paused is not None:
            return paused
        from distr.core.planning.prerequisites import PlanPrerequisiteError, require_plan_prerequisites
        from distr.core.kanban.project_watchdog import WATCHDOG_SOURCE, watchdog_scope_error
        approved_step = None
        definition_changed = False
        queued_run = False
        watchdog_run = False
        run_scope = {}
        with _d().get_session() as db:
            current_run = db.get(AutoWorkflowRun, int(run_id))
            if current_run is not None and current_run.status in {'running', 'waiting'}:
                try:
                    run_scope = json.loads(current_run.run_data or '{}')
                    if not isinstance(run_scope, dict):
                        raise ValueError('Invalid run context')
                    queued_run = run_scope.get("source_type") == "workflow_queue"
                    watchdog_run = run_scope.get("source_type") == WATCHDOG_SOURCE
                    revision = run_scope.get("approved_workflow_revision")
                    approved = revision or run_scope.get("source_type") == "proactive_workflow_draft"
                    if approved:
                        connection = db.connection()
                        if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
                            connection.exec_driver_sql("BEGIN")
                        failure = _d()._stop_approved_workflow_if_scope_changed(db, current_run, run_scope)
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
                    if _d()._approved_workflow_matches(db, current_run.workflow_id, revision):
                        approved_step = self._load_step(step_id, db=db)
                        definition_changed = approved_step.get("workflow_id") != current_run.workflow_id
                    else:
                        definition_changed = True
        if definition_changed:
            return _d()._stop_changed_approved_workflow(run_id)
        if queued_run:
            failure = _d()._recheck_queued_run_scope(run_id)
            if failure:
                return failure
        # Idempotency guard: if this exact run/step is already actively executing,
        # treat duplicate dispatches as no-ops (UI double-click, duplicate callback,
        # or concurrent orchestration paths).
        try:
            with _d().get_session() as db:
                step = db.query(AutoWorkflowStep).filter(AutoWorkflowStep.id == step_id).first()
                run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
                if not run or run.status not in ("running", "waiting"):
                    _d().logger.info(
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
                # Step definitions are shared by all runs of a workflow.
                # Always deduplicate against this run's own execution state,
                # never the shared AutoWorkflowStep.status column.
                if True:
                    from distr.core.db.kanban import KanbanTicketAuditEntry, ProjectExecutionSession

                    duplicate = False
                    if run.ticket_id is not None:
                        latest = (
                            db.query(KanbanTicketAuditEntry)
                            .filter(
                                KanbanTicketAuditEntry.run_id == int(run.id),
                                KanbanTicketAuditEntry.step_id == int(step_id),
                                KanbanTicketAuditEntry.execution_lane == "workflow",
                            )
                            .order_by(KanbanTicketAuditEntry.id.desc())
                            .all()
                        )
                        _NON_RUNNING_AUDIT_STATUSES = {
                            "passed",
                            "failed",
                            "waiting",
                            "blocked",
                            "needs_input",
                            "needs-input",
                            "paused",
                            "cancelled",
                            "skipped",
                            "completed",
                            "stopped",
                            "error",
                            "timed_out",
                        }
                        if latest:
                            newest = latest[0]
                            newest_status = str(newest.status or "").strip().lower()
                            if newest_status in _NON_RUNNING_AUDIT_STATUSES:
                                duplicate = False
                            elif newest.details == f"Step {step_id} entered running state.":
                                latest_sess = (
                                    db.query(ProjectExecutionSession)
                                    .filter(
                                        ProjectExecutionSession.run_id == int(run.id),
                                        ProjectExecutionSession.step_id == int(step_id),
                                    )
                                    .order_by(ProjectExecutionSession.id.desc())
                                    .first()
                                )
                                if latest_sess is not None and latest_sess.completed_at is not None:
                                    duplicate = False
                                else:
                                    duplicate = run.status == "running"
                            elif newest_status == "running":
                                # Run-start / worktree-created lifecycle audits are logged
                                # against the first step before it ever ran (e.g. while the
                                # run waits at run_briefing). They are not evidence that the
                                # step is executing; only an active session for this
                                # run+step (checked below) means it is already running.
                                duplicate = False
                    if not duplicate:
                        duplicate = db.query(ProjectExecutionSession.id).filter(
                            ProjectExecutionSession.run_id == int(run.id),
                            ProjectExecutionSession.step_id == int(step_id),
                            ProjectExecutionSession.status.in_(("initializing", "starting", "running")),
                            ProjectExecutionSession.completed_at.is_(None),
                        ).first() is not None
                if duplicate:
                    _d().logger.warning(
                        "run_in_workflow deduped: run_id=%s step_id=%s already running",
                        run_id,
                        step_id,
                    )
                    return {"success": True, "message": "Step already in progress.", "deduped": True}
        except Exception:
            _d().logger.debug("run_in_workflow dedupe check failed", exc_info=True)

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
        _d().emit_step_activity(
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
            _d().emit_step_activity(
                run_id=run_id,
                step_id=step_id,
                event_type="workflow_step_preflight_failed",
                status="failed",
                summary=f"Validation failed: {errors}",
                payload={"phase": "validation", "error": errors},
            )
            _d().record_workflow_chat_event(
                run_id,
                "step_failed",
                status="failed",
                step_id=step_id,
                step_name=step_data.get("name"),
                summary=f"Validation failed: {errors}",
            )
            return {"error": errors}
        preflight = _d().build_step_preflight(step_data, run_id)
        if queued_run:
            failure = _d()._recheck_queued_run_scope(run_id)
            if failure:
                return failure
        if approved_step is not None:
            # Preflight can outlive the ownership and definition checks that
            # loaded this step. Recheck before applying the result or starting work.
            failure = _d()._recheck_approved_step_dispatch(run_id, step_id, revision)
            if failure:
                return failure
        _d().emit_step_activity(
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
            _d().record_workflow_chat_event(
                run_id,
                "step_failed",
                status="failed",
                step_id=step_id,
                step_name=step_data.get("name"),
                summary=error_text,
            )
            return {"error": error_text, "preflight": preflight}
        self._set_status(step_id, "running")
        _d().record_workflow_chat_event(
            run_id,
            "step_started",
            status="running",
            step_id=step_id,
            step_name=step_data.get("name"),
            summary=f"Started {step_data.get('name') or f'step {step_id}'}.",
            phase=step_data.get("phase"),
        )
        try:
            with _d().get_session() as db:
                run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
                if run and run.ticket_id:
                    _d().append_ticket_audit_entry(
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
            _d().logger.debug("Could not write step-start audit entry", exc_info=True)
        try:
            from distr.core.kanban.ticket_workflow_engagement import notify_ticket_workflow_step_started

            notify_ticket_workflow_step_started(run_id, step_id)
        except Exception:
            _d().logger.debug("Could not send ticket workflow step-start engagement", exc_info=True)
        if approved_step is not None:
            # Step-start activity and engagement can outlive the prior check.
            failure = _d()._recheck_approved_step_dispatch(run_id, step_id, revision)
            if failure:
                return failure
        if _d()._enter_controlled_restart_recovery(run_id, step_id):
            return {
                "success": True,
                "action": "waiting",
                "waiting_kind": "restart_recovery",
                "step_id": int(step_id),
            }
        try:
            if approved_step is not None:
                step_data = {**step_data, "_approved_workflow_revision": revision}
            launch_lane_id = run_scope.get("ticket_launch_lane_id")
            if watchdog_run or launch_lane_id is not None:
                from distr.core.kanban.canonical_launch import has_canonical_contract
                from distr.core.kanban.lifecycle import move_ticket_to_delivery_lane
                from distr.core.db.kanban import KanbanTicket

                with _d().get_session() as db:
                    connection = db.connection()
                    if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
                        connection.exec_driver_sql("BEGIN IMMEDIATE")
                    run = db.get(AutoWorkflowRun, run_id)
                    if not run or run.status not in {"running", "waiting"}:
                        return {"success": False, "status": "cancelled"}
                    if run.current_step_id != step_id:
                        return {"success": False, "status": run.status, "ignored": True}
                    ticket = db.get(KanbanTicket, run.ticket_id) if run.ticket_id else None
                    error = watchdog_scope_error(
                        ticket, board_id=run.board_id, workflow_id=run.workflow_id, project_id=run_scope.get("project_id"),
                        scope=run_scope.get("watchdog_scope") or {}, started=True,
                    ) if watchdog_run else None
                    if error:
                        self._stop_reassigned_watchdog_run(db, run, step_id, error)
                        db.commit()
                    elif (
                        ticket and ticket.workflow_status == "queued" and not has_canonical_contract(ticket)
                        and (watchdog_run or ticket.lane_id == launch_lane_id)
                    ):
                        reason = "watchdog_worker_started" if watchdog_run else "workflow_worker_started"
                        move_ticket_to_delivery_lane(db, ticket.id, "In Progress", reason=reason)
                        ticket.workflow_status = "running"
                        db.commit()
                if error:
                    _d()._cleanup_run(run_id)
                    _d().increment_workflow_updated()
                    _d().record_workflow_chat_event(run_id, "step_failed", status="failed", step_id=step_id, summary=error)
                    return {"success": False, "status": "failed", "error": error}
            result = self._execute(step_data, run_id=run_id)
        except Exception as exc:
            # A backend adapter bug must become a terminal step result. Letting it
            # escape leaves the run and ticket marked "running" until restart,
            # which presents as a forever spinner in mission control.
            error_text = f"Step execution failed unexpectedly: {exc}"
            with _d().get_session() as db:
                if not _d().workflow_accepts_worker_result(db, db.get(AutoWorkflowRun, run_id), step_id):
                    return {"success": False, "ignored": True}
            _d().logger.exception("Workflow step crashed run_id=%s step_id=%s", run_id, step_id)
            _d().record_workflow_chat_event(
                run_id,
                "step_failed",
                status="failed",
                step_id=step_id,
                step_name=step_data.get("name"),
                summary=error_text,
            )
            _d().emit_step_activity(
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
        with _d().get_session() as db:
            if not _d().workflow_accepts_worker_result(db, db.get(AutoWorkflowRun, run_id), step_id):
                return {"success": False, "ignored": True}
        if not queued_run:
            _d().record_workflow_chat_event(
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
        with _d().get_session() as db:
            if queued_run:
                run = db.get(AutoWorkflowRun, run_id)
                try:
                    run_data = json.loads(run.run_data or "{}") if run else {}
                except (TypeError, ValueError):
                    run_data = None
                if isinstance(run_data, dict) and run_data.get("queue_scope_changed") is True:
                    return {"success": False, "status": "failed", "error": run_data.get("terminal_warning")}
            step = db.query(AutoWorkflowStep).filter(AutoWorkflowStep.id == step_id).first()
            if step and _d().should_pause_after_step(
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

    def _stop_reassigned_watchdog_run(self, db, run, step_id, reason):
        metadata = json.loads(run.run_data or "{}")
        metadata.pop("waiting_kind", None)
        metadata.pop("waiting_prompt", None)
        metadata["terminal_warning"] = reason
        run.run_data = json.dumps(metadata)
        run.status = "failed"
        run.completed_at = _d().utc_now_naive()
        _d()._cancel_linked_execution_sessions(
            db, [run.id], reason=reason, event_type="session_cancelled",
        )
        # A workflow can reuse one step definition for several simultaneous runs.
        step = db.get(AutoWorkflowStep, step_id, with_for_update=True)
        other_run = db.query(AutoWorkflowRun.id).filter(
            AutoWorkflowRun.id != run.id,
            AutoWorkflowRun.current_step_id == step_id,
            AutoWorkflowRun.status.in_(("running", "waiting")),
        ).first()
        if step is not None and step.status == "running" and other_run is None:
            step.status = "pending"
        if run.ticket_id is not None:
            _d().append_ticket_audit_entry(
                db, ticket_id=run.ticket_id, run_id=run.id, step_id=step_id,
                step_result_id=None, execution_lane="workflow", status="failed",
                final_verdict="needs_changes", summary="Watchdog stopped before dispatch", details=reason,
            )

    def _set_run_phase(self, run_id: int, step_data: Dict[str, Any]) -> None:
        """Update run_data with current phase for progress reporting."""
        try:
            workflow_id = step_data.get("workflow_id")
            position = int(step_data.get("position", 0))
            name = (step_data.get("name") or "").strip().lower()
            total_steps = 0
            with _d().get_session() as db:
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
                    _d().increment_kanban_updated(board_id=board_id, event_type="run_phase", payload={
                        "run_id": run_id,
                        "ticket_id": ticket_id,
                        "phase": phase,
                        "step_id": step_data.get("id"),
                        "step_name": step_data.get("name"),
                    })
            except Exception:
                _d().logger.debug("Could not emit run_phase kanban event", exc_info=True)
        except Exception:
            _d().logger.debug("Could not update run phase for run %s", run_id, exc_info=True)

    # ── Step loading ────────────────────────────────────────────────

    def _load_step(self, step_id: int, *, db=None) -> Dict[str, Any]:
        """Load step data from the database."""
        with (_d().get_session() if db is None else nullcontext(db)) as session:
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
        with _d().get_session() as db:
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

        _d().record_workflow_chat_event(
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
            _d().logger.warning("Could not notify pre-execution approval run=%s", run_id, exc_info=True)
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
            _d().logger.debug("Could not emit pre-execution approval event", exc_info=True)
        return True

    def _consume_pending_coordination_replan(self, *, run_id: int, step_id: int) -> None:
        """Apply deferred plan/route reallocation before the worker starts."""
        try:
            from distr.core.settings import load_settings_from_db
            from distr.core.workflow.coordination_plan import (
                consume_step_replan,
                coordination_plan_routes,
            )

            with _d().get_session() as db:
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
                _d().logger.debug("Could not emit dispatch replan event", exc_info=True)
        except Exception:
            _d().logger.debug("consume pending coordination replan failed", exc_info=True)

    # ── Validation ──────────────────────────────────────────────────

    def _validate_before_dispatch(self, step_data: Dict[str, Any]) -> Optional[str]:
        """Validate step config before execution. Returns error string or None."""
        return _d()._validate_step(step_data)

    def _build_config(self, step_data: Dict[str, Any]) -> dict:
        """Build a config dict suitable for StepValidator from step data."""
        return _d().build_step_config(step_data)

    # ── Execution, step-type handlers, agent ── see step_executor.py
    # ── Post-execution: routing, recording, notifications ── see post_execution.py

    def _set_status(
        self, step_id: int, status: str, result: Optional[str] = None, *, run_id: int | None = None,
    ) -> None:
        """Update step status in DB and push websocket notification."""
        with _d().get_session() as db:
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
        _d().increment_workflow_updated()

    def _fail_step(self, step_id: int, error_msg: str, *, run_id: int | None = None) -> None:
        """Mark step as failed with error message."""
        from distr.core.secret_redaction import redact_stop_report

        result = _d().truncate_step_summary(redact_stop_report(error_msg), "failed")
        self._set_status(step_id, "failed", result=result, run_id=run_id)
