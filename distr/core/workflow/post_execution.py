"""PostExecutionMixin — post-execution: result recording, routing, notifications.

Extracted from StepDispatcher for clarity. All methods remain accessible
via self because StepDispatcher inherits from this mixin.
"""
from __future__ import annotations
import json
import logging
import os
from typing import Any, Dict, Optional
from distr.core.db import get_session
from distr.core.db.workflow import AutoWorkflow, AutoWorkflowStep, AutoWorkflowRun, AutoWorkflowStepResult
from distr.core.workflow.verification import _run_verification
from distr.core.workflow.runtime_contract import lock_step_result_run, should_pause_after_step
from distr.core.workflow.chat_trace import record_workflow_chat_event
from distr.gui.web.workflow_events import increment_workflow_updated
logger = logging.getLogger(__name__)


def run_steps_all_passed(run_id: int) -> bool:
    """True when every workflow step on this run has a latest passed result."""
    with get_session() as db:
        run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
        if run is None or not run.workflow_id:
            return False
        steps = (
            db.query(AutoWorkflowStep)
            .filter(AutoWorkflowStep.workflow_id == int(run.workflow_id))
            .all()
        )
        if not steps:
            return False
        for step in steps:
            latest = (
                db.query(AutoWorkflowStepResult)
                .filter(AutoWorkflowStepResult.run_id == int(run_id))
                .filter(AutoWorkflowStepResult.step_id == int(step.id))
                .order_by(AutoWorkflowStepResult.id.desc())
                .first()
            )
            if latest is None or str(latest.status or "").strip().lower() != "passed":
                return False
        return True


def finalize_routing_bookkeeping_error(run_id: int, step_id: int, error: Exception) -> None:
    """Keep verified work out of a false failed state when close-out bookkeeping crashes."""
    from distr.core.workflow.dispatcher import complete_run

    reason = f"bookkeeping_error: routing failed after step {step_id}: {error}"
    if run_steps_all_passed(int(run_id)):
        with get_session() as db:
            run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
            if run is not None:
                try:
                    data = json.loads(run.run_data or "{}")
                except (TypeError, ValueError):
                    data = {}
                if not isinstance(data, dict):
                    data = {}
                data["bookkeeping_error"] = reason
                data["terminal_warning"] = reason
                run.run_data = json.dumps(data)
                db.commit()
        complete_run(int(run_id), "blocked")
        return
    complete_run(int(run_id), "failed")
def _read_only_step_action(
    *,
    read_only: bool,
    step_role: str,
    step_name: str,
    prior_step_passed: bool,
    verification_only: bool = False,
) -> str:
    """Choose whether a shared Development step is valid for read-only work."""
    if not read_only:
        return "execute"
    role = str(step_role or "").strip().lower()
    name = str(step_name or "").strip().lower()
    if verification_only and role in {"planning", "reporting"}:
        return "skip"
    if role == "implementation":
        return "skip" if prior_step_passed else "fail"
    if role == "final_polish":
        return "skip"
    return "execute"
class PostExecutionMixin:
    """Provides post-execution logic: recording results, routing, waiting, audit."""
    def _compact_step_memory_delta(
        self,
        *,
        step_id: int,
        run_id: int,
        result_text: str,
        passed: bool,
    ) -> dict[str, Any]:
        """Create a bounded memory delta from a step result.

        This deliberately avoids carrying full transcripts forward. Durable
        memory compounds through compact handoff/active/ledger updates; the next
        prompt only reads previews and current active notes.
        """
        try:
            from distr.core.workflow.step_iteration import parse_harness_step_report
        except Exception:
            parse_harness_step_report = None  # type: ignore[assignment]

        raw = (result_text or "").strip()
        parsed = parse_harness_step_report(raw) if parse_harness_step_report else {}

        def _clip(value: Any, limit: int = 600) -> str:
            text = str(value or "").strip()
            if len(text) <= limit:
                return text
            return text[: limit - 3].rstrip() + "..."

        status = _clip(parsed.get("status") or ("completed" if passed else "failed"), 120)
        summary = _clip(parsed.get("summary") or raw.replace("\n", " "), 900)
        if not summary:
            summary = "Step completed." if passed else "Step failed."

        with get_session() as db:
            step = db.query(AutoWorkflowStep).filter(AutoWorkflowStep.id == int(step_id)).first()
            run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
            wf = db.query(AutoWorkflow).filter(AutoWorkflow.id == int(step.workflow_id)).first() if step else None
            run_data: dict[str, Any] = {}
            if run and run.run_data:
                try:
                    run_data = json.loads(run.run_data or "{}") or {}
                except Exception:
                    run_data = {}
            ticket_id = int(run.ticket_id) if run and run.ticket_id else run_data.get("ticket_id")
            project_id = run_data.get("project_id")
            board_id = int(run.board_id) if run and getattr(run, "board_id", None) else run_data.get("board_id")
            if ticket_id and not project_id:
                try:
                    from distr.core.db.kanban import KanbanLane, KanbanTicket

                    ticket = db.query(KanbanTicket).filter(KanbanTicket.id == int(ticket_id)).first()
                    if ticket:
                        if ticket.linked_project_id:
                            project_id = int(ticket.linked_project_id)
                        if ticket.lane_id and not board_id:
                            lane = db.query(KanbanLane).filter(KanbanLane.id == int(ticket.lane_id)).first()
                            if lane:
                                board_id = int(lane.board_id)
                                if lane.board and lane.board.default_project_id and not project_id:
                                    project_id = int(lane.board.default_project_id)
                except Exception:
                    logger.debug("_compact_step_memory_delta: project resolution failed", exc_info=True)
            return {
                "status": status,
                "summary": summary,
                "tests_run": _clip(parsed.get("tests_run"), 700),
                "drift_check": _clip(parsed.get("drift_check"), 500),
                "security": _clip(parsed.get("security"), 500),
                "ui_assessment": _clip(parsed.get("ui_assessment"), 500),
                "self_corrections": _clip(parsed.get("self_corrections"), 500),
                "files_changed": _clip(parsed.get("files_changed"), 700),
                "blockers": _clip(parsed.get("blockers") or ("none" if passed else ""), 500),
                "step_id": int(step_id),
                "step_name": (step.name or f"Step {step_id}") if step else f"Step {step_id}",
                "workflow_id": int(step.workflow_id) if step and step.workflow_id else None,
                "workflow_name": (wf.name or "") if wf else "",
                "run_id": int(run_id),
                "ticket_id": ticket_id,
                "board_id": board_id,
                "project_id": project_id,
                "passed": bool(passed),
            }

    def _persist_compact_step_memory(
        self,
        *,
        step_id: int,
        run_id: Optional[int],
        result_text: str,
        passed: bool,
    ) -> None:
        """Compound workflow memory with a compact step delta."""
        if run_id is None:
            return
        try:
            from distr.core.workspace_memory.pickup_handoff import append_ledger, perform_handoff, write_active

            delta = self._compact_step_memory_delta(
                step_id=step_id,
                run_id=int(run_id),
                result_text=result_text,
                passed=passed,
            )
            from distr.core.workspace_memory.delta import normalize_memory_delta

            semantic_delta = normalize_memory_delta(
                delta,
                summary=str(delta.get("summary") or ""),
                provenance={
                    "run_id": delta.get("run_id"),
                    "step_id": delta.get("step_id"),
                    "workflow_id": delta.get("workflow_id"),
                    "ticket_id": delta.get("ticket_id"),
                    "project_id": delta.get("project_id"),
                },
            )
            lines = [
                f"Step: {delta.get('step_name')} (id={delta.get('step_id')})",
                f"Status: {delta.get('status')}",
                f"Summary: {delta.get('summary')}",
            ]
            for label, key in (
                ("Tests", "tests_run"),
                ("Drift", "drift_check"),
                ("Security", "security"),
                ("UI", "ui_assessment"),
                ("Self-corrections", "self_corrections"),
                ("Files", "files_changed"),
                ("Blockers", "blockers"),
            ):
                value = (delta.get(key) or "").strip()
                if value:
                    lines.append(f"{label}: {value}")
            body = semantic_delta.to_markdown() or "\n".join(lines).strip()
            ledger_extra = {
                "run_id": delta.get("run_id"),
                "step_id": delta.get("step_id"),
                "workflow_id": delta.get("workflow_id"),
                "ticket_id": delta.get("ticket_id"),
                "project_id": delta.get("project_id"),
                "board_id": delta.get("board_id"),
                "passed": delta.get("passed"),
                "memory_delta": semantic_delta.to_dict(),
            }

            perform_handoff(
                "runs",
                int(run_id),
                summary=body,
                source="workflow_step_delta",
                extra=ledger_extra,
            )
            write_active(
                "runs",
                int(run_id),
                "Current workflow run state:\n" + body,
            )
            ticket_id = delta.get("ticket_id")
            if ticket_id:
                perform_handoff(
                    "tickets",
                    int(ticket_id),
                    summary=body,
                    source="workflow_step_delta",
                    extra=ledger_extra,
                )
                write_active(
                    "tickets",
                    int(ticket_id),
                    "Current ticket execution state:\n" + body,
                )
            workflow_id = delta.get("workflow_id")
            if workflow_id:
                append_ledger(
                    "workflows",
                    int(workflow_id),
                    event_type="workflow_step_delta",
                    message=body[:1000],
                    extra=ledger_extra,
                )
            project_id = delta.get("project_id")
            if project_id:
                append_ledger(
                    "projects",
                    int(project_id),
                    event_type="workflow_step_delta",
                    message=body[:1000],
                    extra=ledger_extra,
                )
            # Typed state: promote structured delta fields into state.json so the
            # next thread gets invariants/evidence without re-reading prose.
            try:
                from distr.core.workspace_memory.state import apply_memory_delta

                typed_passed = bool(delta.get("passed", passed))
                typed_source = f"workflow step {delta.get('step_id')} ({delta.get('step_name') or 'step'})"
                for entity_type, entity_id in (
                    ("runs", run_id),
                    ("tickets", ticket_id),
                    ("projects", project_id),
                ):
                    if entity_id:
                        apply_memory_delta(
                            entity_type,
                            int(entity_id),
                            semantic_delta,
                            passed=typed_passed,
                            source=typed_source,
                        )
            except Exception:
                logger.debug("compact workflow memory delta: typed state failed", exc_info=True)
        except Exception:
            logger.debug("compact workflow memory delta failed", exc_info=True)

    def _record_result(
        self,
        step_id: int,
        run_id: Optional[int],
        result_text: str,
        passed: bool,
        skip_wait: bool = False,
    ) -> None:
        """Run verification, store result, update step status, push websocket."""
        with get_session() as db:
            step = db.query(AutoWorkflowStep).filter(AutoWorkflowStep.id == step_id).first()
            if not step:
                return
            # Check wait_for_continue before finalizing
            if should_pause_after_step(
                run_id=run_id,
                step_wait_for_continue=bool(step.wait_for_continue),
                skip_wait=skip_wait,
            ):
                if self._enter_wait_state(step_id, result_text, passed, run_id=run_id):
                    return
            verified_passed = _run_verification(step, result_text, passed)
            status = "passed" if verified_passed else "failed"
            step.status = status
            step.result = result_text
            db.add(AutoWorkflowStepResult(
                step_id=step_id, run_id=run_id,
                agent_response=result_text, status=status,
            ))
            db.commit()
        self._persist_compact_step_memory(
            step_id=step_id,
            run_id=run_id,
            result_text=result_text,
            passed=passed,
        )
        increment_workflow_updated()

    # ── Post-execution: routing, recording, notifications ────────────

    def _record_result_and_route(
        self,
        step_id: int,
        run_id: Optional[int],
        result_text: str,
        passed: bool,
        skip_wait: bool = False,
    ) -> None:
        """Record result AND route to the next step (for async step completion).

        This is the critical fix: when an async step (agent_instruction, recording)
        completes via callback, we need to not only store the result but also
        advance the workflow to the next step. Without this, the workflow stalls
        after every async step.
        """
        if run_id is not None:
            from distr.core.workflow.dispatcher import workflow_accepts_worker_result

            with get_session() as db:
                if not workflow_accepts_worker_result(db, db.get(AutoWorkflowRun, run_id), step_id):
                    return
        # Guard against double-routing the same step
        with self._routed_lock:
            if step_id in self._routed_steps:
                logger.warning("_record_result_and_route: step %s already routed, skipping", step_id)
                return
            self._routed_steps.add(step_id)

        # A worker's structured ``needs_input`` report is an enforced control
        # state, not a failed result. Pause the current step and let the same
        # step resume with the user's answer instead of routing onward.
        if run_id is not None and self._enter_worker_needs_input_state(
            step_id=step_id,
            run_id=int(run_id),
            result_text=result_text,
        ):
            self._persist_compact_step_memory(
                step_id=step_id,
                run_id=run_id,
                result_text=result_text,
                passed=False,
            )
            self._append_workflow_step_audit(step_id, int(run_id), result_text, False)
            return

        # Route to the next step if we're in a workflow run.
        # NOTE: StepRouter.route() is the single writer for step results/status
        # in workflow mode to avoid duplicate result rows and duplicated context.
        if run_id is not None:
            try:
                from distr.core.workflow.router import StepRouter
                from distr.core.workflow.dispatcher import StepDispatcher, complete_run, _update_workflow_thread_step
                router = StepRouter()
                decision = router.route(step_id, result_text, passed, run_id, skip_wait=skip_wait)
                if decision.get("action") == "ignore":
                    return
                self._persist_compact_step_memory(
                    step_id=step_id,
                    run_id=run_id,
                    result_text=result_text,
                    passed=passed,
                )
                self._append_workflow_step_audit(step_id, run_id, result_text, passed)
                # The worker's raw success flag is not authoritative after
                # deterministic/LLM verification. Read-only routing must use
                # the persisted verified result or it can skip a prohibited
                # correction step and falsely complete a failed test run.
                with get_session() as db:
                    verified_row = (
                        db.query(AutoWorkflowStepResult)
                        .filter(AutoWorkflowStepResult.run_id == int(run_id))
                        .filter(AutoWorkflowStepResult.step_id == int(step_id))
                        .order_by(AutoWorkflowStepResult.id.desc())
                        .first()
                    )
                    prior_verified_passed = bool(
                        verified_row and str(verified_row.status or "").lower() == "passed"
                    )
                    verified_result_text = verified_row.agent_response if verified_row is not None else result_text

                if decision.get("action") == "next_step":
                    next_step_id = decision["step_id"]
                    while True:
                        with get_session() as db:
                            run = db.query(AutoWorkflowRun).filter(
                                AutoWorkflowRun.id == int(run_id)
                            ).first()
                            candidate = db.query(AutoWorkflowStep).filter(
                                AutoWorkflowStep.id == int(next_step_id)
                            ).first()
                            try:
                                run_data = json.loads(run.run_data or "{}") or {} if run else {}
                            except Exception:
                                run_data = {}
                            policy = run_data.get("requested_execution_policy")
                            policy = policy if isinstance(policy, dict) else {}
                            config = {}
                            if candidate and candidate.config:
                                try:
                                    config = json.loads(candidate.config or "{}") or {}
                                except Exception:
                                    config = {}
                            from distr.core.work_intake.execution_policy import infer_step_role

                            action = _read_only_step_action(
                                read_only=bool(policy.get("read_only")),
                                step_role=infer_step_role({
                                    "name": getattr(candidate, "name", ""),
                                    "description": getattr(candidate, "description", ""),
                                    "instruction": getattr(candidate, "instruction", ""),
                                    "step_type": getattr(candidate, "step_type", ""),
                                    "config": config,
                                }) if candidate else "",
                                step_name=getattr(candidate, "name", ""),
                                prior_step_passed=prior_verified_passed,
                                verification_only=bool(policy.get("verification_only")),
                            )
                            if action == "execute" or not run or not candidate:
                                break
                            if action == "fail":
                                run_data["read_only_blocked_step_id"] = int(candidate.id)
                                run_data["read_only_blocker"] = (
                                    "Read-only validation found work that would require a project mutation."
                                )
                                run.run_data = json.dumps(run_data)
                                db.commit()
                                complete_run(run_id, "failed")
                                return
                            skipped_step_id = int(candidate.id)
                            skipped_step_name = str(candidate.name or f"Step {candidate.id}")
                            skipped = list(run_data.get("conditionally_skipped_step_ids") or [])
                            if skipped_step_id not in skipped:
                                skipped.append(skipped_step_id)
                            run_data["conditionally_skipped_step_ids"] = skipped
                            if not prior_verified_passed:
                                run_data["read_only_findings_require_action"] = True
                            following = (
                                db.query(AutoWorkflowStep)
                                .filter(AutoWorkflowStep.workflow_id == candidate.workflow_id)
                                .filter(AutoWorkflowStep.position > candidate.position)
                                .order_by(AutoWorkflowStep.position.asc())
                                .first()
                            )
                            if not following:
                                run.run_data = json.dumps(run_data)
                                db.commit()
                                complete_run(run_id, "completed")
                                return
                            next_step_id = int(following.id)
                            run.current_step_id = next_step_id
                            run.run_data = json.dumps(run_data)
                            db.commit()
                        record_workflow_chat_event(
                            run_id,
                            "step_skipped",
                            status="skipped",
                            step_id=skipped_step_id,
                            step_name=skipped_step_name,
                            summary=f"Skipped {skipped_step_name}; this run is read-only.",
                        )
                    try:
                        from distr.core.workflow.run_briefing import maybe_pause_before_next_step

                        if maybe_pause_before_next_step(
                            run_id=run_id,
                            completed_step_id=step_id,
                            passed=prior_verified_passed,
                            result_text=verified_result_text,
                            next_step_id=int(next_step_id),
                        ):
                            return
                    except Exception:
                        logger.debug("step review checkpoint failed", exc_info=True)
                    wait_before = decision.get("wait_before_next", 0)
                    if wait_before > 0:
                        import time
                        time.sleep(wait_before)

                    # Update env vars for the next step
                    os.environ["DECISIONS_WORKFLOW_STEP_ID"] = str(next_step_id)
                    _update_workflow_thread_step(next_step_id)

                    # Dispatch the next step — StepDispatcher.run_in_workflow sets status to
                    # "running". Pre-marking "running" here tripped the run_in_workflow
                    # idempotency guard (same pattern as start_workflow_run's first step).
                    increment_workflow_updated()

                    dispatcher = StepDispatcher()
                    dispatcher.run_in_workflow(next_step_id, run_id)

                elif decision.get("action") == "correction_retry":
                    retry_step_id = decision["step_id"]
                    with self._routed_lock:
                        self._routed_steps.discard(retry_step_id)
                    os.environ["DECISIONS_WORKFLOW_STEP_ID"] = str(retry_step_id)
                    _update_workflow_thread_step(retry_step_id)
                    increment_workflow_updated()
                    dispatcher = StepDispatcher()
                    dispatcher.run_in_workflow(retry_step_id, run_id)

                elif decision.get("action") == "end_run":
                    status = decision.get("status", "completed")
                    if status == "failed":
                        from distr.core.workflow.stall_recovery import maybe_recover_failed_step_on_end_run
                        if maybe_recover_failed_step_on_end_run(
                            run_id=int(run_id), step_id=int(step_id),
                            error_text=verified_result_text or result_text or "",
                            decision_warning=str(decision.get("warning") or ""),
                            clear_routed_step=lambda sid: self._routed_steps.discard(sid),
                        ):
                            return
                    complete_run(run_id, status)

                elif decision.get("action") == "waiting":
                    pass  # Step entered wait state — nothing more to do

            except Exception as e:
                logger.error("Routing failed after step %s: %s", step_id, e, exc_info=True)
                try:
                    finalize_routing_bookkeeping_error(run_id, step_id, e)
                except Exception:
                    logger.debug("Could not record routing bookkeeping error for run %s", run_id, exc_info=True)

    def _append_workflow_step_audit(
        self,
        step_id: int,
        run_id: int,
        result_text: str,
        passed: bool,
    ) -> None:
        """Mirror workflow step outputs to the workflow audit trail for the UI."""
        try:
            from distr.core.workflow.audit import append_audit_step

            with get_session() as db:
                step = db.query(AutoWorkflowStep).filter(AutoWorkflowStep.id == step_id).first()
                run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
                if not step or not run:
                    return
                wf = db.query(AutoWorkflow).filter(AutoWorkflow.id == step.workflow_id).first()
                chat_id = wf.chat_id if wf else None
                if not chat_id:
                    return

                status = "passed" if passed else "failed"
                instruction = (step.instruction or "").strip() or step.name or f"Step {step_id}"
                label = f"{step.name or 'Step'} (workflow step)"
                append_audit_step(
                    chat_id=chat_id,
                    tool_name=label,
                    instruction=instruction,
                    result=(result_text or "")[:4000],
                    status=status,
                )
        except Exception:
            logger.debug("Failed to append workflow step audit", exc_info=True)

    def _notify_isolated_step_result(self, step_data: Dict[str, Any], passed: bool, result_text: str) -> None:
        """Notify bridge/voice agent when an isolated step finishes.

        Isolated runs (triggered from the Workflows UI "Run step") do not create
        workflow run records, so they never hit the normal completion bridge path.
        This keeps isolated-step outcomes visible to the orchestrator and spoken
        feedback loop, including success cases.
        """
        try:
            from distr.core.workflow_engine.agent_bridge import WorkflowAgentBridge

            workflow_id = step_data.get("workflow_id")
            if workflow_id is None:
                return
            from distr.core.workflow.context_limits import truncate_step_result

            step_title = (step_data.get("name") or "").strip() or f"Step {step_data.get('id')}"
            safe_result = truncate_step_result(
                result_text or ("Step completed." if passed else "Step failed with no details.")
            )

            run_result = {
                "session_id": workflow_id,
                "run_id": None,
                "success": passed,
                "cancelled": False,
                "steps_summary": [{
                    "title": step_title,
                    "status": "passed" if passed else "failed",
                    "result": safe_result,
                }],
            }
            WorkflowAgentBridge().on_workflow_completed(workflow_id, run_result)
        except Exception:
            logger.debug("Could not notify isolated step result", exc_info=True)

    def _enter_wait_state(
        self,
        step_id: int,
        result_text: str,
        passed: bool,
        run_id: Optional[int] = None,
    ) -> bool:
        """Put step into waiting state if wait_for_continue is set. Returns True if entered."""
        with get_session() as db:
            step = db.query(AutoWorkflowStep).filter(AutoWorkflowStep.id == step_id).first()
            if not step or not step.wait_for_continue:
                return False
            step.status = "waiting"
            step_name, workflow_id = step.name, step.workflow_id
            handoff = self._build_wait_handoff_text(step_name=step_name, result_text=result_text, run_id=run_id)
            if run_id is not None:
                run = db.query(AutoWorkflowRun).filter(
                    AutoWorkflowRun.id == run_id,
                ).first()
            else:
                # Legacy fallback path for isolated callers that do not pass run_id.
                run = db.query(AutoWorkflowRun).filter(
                    AutoWorkflowRun.workflow_id == workflow_id,
                    AutoWorkflowRun.current_step_id == step_id,
                    AutoWorkflowRun.status == "running",
                ).first()
            resolved_run_id = None
            if run:
                run.status = "waiting"
                resolved_run_id = run.id
                run_data = json.loads(run.run_data or "{}")
                run_data["waiting_result"] = result_text
                run_data["waiting_passed"] = passed
                from distr.core.workflow.router import _effective_wait_prompt
                from distr.core.workflow.service import _enrich_run_record
                identity = _enrich_run_record(db, run, run_data)
                for key in ("project_name", "ticket_title", "ticket_id"):
                    if identity.get(key):
                        run_data[key] = identity[key]
                run_data["waiting_prompt"] = _effective_wait_prompt(run_data, default_prompt=handoff["prompt"], result=result_text)
                handoff["history_entry"] = handoff["history_entry"].replace(handoff["prompt"], run_data["waiting_prompt"])
                handoff["prompt"] = run_data["waiting_prompt"]
                run.run_data = json.dumps(run_data)
            # Persist a readable wait-state handoff in step history so users can
            # see exactly what the step asked for (not just raw output).
            db.add(AutoWorkflowStepResult(
                step_id=step_id,
                run_id=resolved_run_id,
                agent_response=handoff["history_entry"],
                status="waiting",
            ))
            db.commit()
        increment_workflow_updated()
        # Wait-state notifications are delivered through notify_ticket_workflow_progress
        # (single interrupt gate) rather than speaking directly here, preventing
        # duplicate spoken chatter on waiting transitions.
        # Queue report for the main agent
        try:
            from distr.core.workflow_engine.agent_bridge import WorkflowAgentBridge
            WorkflowAgentBridge().queue_report_to_agent(
                workflow_id,
                handoff["report"].replace("__RUN_ID__", str(resolved_run_id)),
            )
        except Exception as e:
            logger.debug("Could not queue wait report: %s", e)
        return True

    def _enter_worker_needs_input_state(
        self,
        *,
        step_id: int,
        run_id: int,
        result_text: str,
    ) -> bool:
        """Pause any direct worker that returns the structured needs-input status."""
        from distr.core.workflow.control_policy import decide_interruption
        from distr.core.workflow.dispatcher import workflow_accepts_worker_result
        from distr.core.workflow.step_iteration import parse_harness_step_report

        report = parse_harness_step_report(result_text or "")
        status = str(report.get("status") or "").strip().lower().replace("-", "_")
        decision = decide_interruption(
            worker_status=status,
            blockers=report.get("blockers", ""),
        )
        if not decision.should_interrupt or status != "needs_input":
            return False

        with get_session() as db:
            step = db.query(AutoWorkflowStep).filter(AutoWorkflowStep.id == int(step_id)).first()
            run = lock_step_result_run(db, run_id)
            if not step or not run or step.workflow_id != run.workflow_id or not workflow_accepts_worker_result(db, run, step_id, locked=True):
                return False
            try:
                run_data = json.loads(run.run_data or "{}") or {}
            except Exception:
                run_data = {}
            step.status = "waiting"
            run.status = "waiting"
            run.current_step_id = int(step_id)
            run_data["waiting_kind"] = "worker_needs_input"
            run_data["waiting_result"] = result_text or ""
            run_data["waiting_passed"] = False
            run_data["waiting_prompt"] = decision.question
            run_data["worker_question"] = decision.question
            run_data["needs_input_context"] = {
                "reason": decision.reason,
                "recommendation": decision.recommendation,
                "options": list(decision.options),
                "blockers": report.get("blockers", ""),
                "step_id": int(step_id),
                "step_name": step.name or f"Step {step_id}",
            }
            run_data["human_intervention_state"] = "needs_human_input"
            run_data["next_action"] = "needs_human_input"
            self_serve = self._self_serve_for_worker_question(
                db, run_data, question=decision.question, blockers=str(report.get("blockers", "") or ""),
            )
            if self_serve is not None:
                run_data["self_serve_attempts"] = int(run_data.get("self_serve_attempts") or 0) + 1
                run_data["self_serve_tried"] = self_serve.tried
            run.run_data = json.dumps(run_data)
            db.add(AutoWorkflowStepResult(
                step_id=int(step_id),
                run_id=int(run_id),
                agent_response=result_text or decision.question,
                status="waiting",
            ))
            workflow_id = run.workflow_id
            ticket_id = run.ticket_id
            board_id = run.board_id
            db.commit()

        increment_workflow_updated()
        if self_serve is not None:
            # Answer from what Decisions already has, once, before asking the owner.
            try:
                from distr.core.workflow.dispatcher import _resume_worker_needs_input

                routed = getattr(self, "_routed_steps", None)
                if routed is not None:
                    with self._routed_lock:
                        routed.discard(step_id)
                resumed = _resume_worker_needs_input(int(run_id), self_serve.feedback)
                if resumed.get("success"):
                    return True
            except Exception:
                logger.warning("Self-serve resume failed for run %s; asking the user instead", run_id, exc_info=True)
        try:
            from distr.core.orchestration_events import emit_orchestration_event

            emit_orchestration_event(
                source="workflow",
                event_type="needs_input",
                status="waiting",
                workflow_id=workflow_id,
                run_id=run_id,
                step_id=step_id,
                ticket_id=ticket_id,
                board_id=board_id,
                summary=decision.question,
                payload={"interruption": decision.to_dict(), "fields": report},
            )
        except Exception:
            logger.debug("Could not emit direct worker needs-input event", exc_info=True)
        try:
            from distr.core.kanban.ticket_workflow_engagement import notify_ticket_workflow_progress

            notify_ticket_workflow_progress(
                run_id=run_id,
                step_id=step_id,
                body=(
                    f"{decision.question} {decision.recommendation} "
                    "Reply with the missing detail, steer the run, or stop it."
                ).strip(),
                voice_body=decision.question,
                state_fingerprint=f"worker-needs-input:{run_id}:{step_id}",
                priority="high",
                requires_response=True,
            )
        except Exception:
            logger.debug("Could not notify direct worker needs-input", exc_info=True)
        return True

    @staticmethod
    def _self_serve_for_worker_question(db, run_data: dict, *, question: str, blockers: str):
        """Pointers Decisions can find itself (repo paths, SSH aliases), or None."""
        try:
            from distr.core.workflow.unstick import self_serve_answer

            folder = str(run_data.get("project_folder") or "")
            name = str(run_data.get("project_name") or "")
            project_id = run_data.get("project_id")
            if str(project_id or "").isdigit() and (not folder or not name):
                from distr.core.db.projects import Project

                project = db.get(Project, int(project_id))
                if project is not None:
                    folder = folder or str(getattr(project, "folder_location", "") or "")
                    name = name or str(getattr(project, "name", "") or "")
            return self_serve_answer(
                run_data, question=question, blockers=blockers, project_folder=folder, project_name=name,
            )
        except Exception:
            logger.debug("Self-serve lookup failed", exc_info=True)
            return None

    @staticmethod
    def _build_wait_handoff_text(step_name: str, result_text: str, run_id: Optional[int]) -> Dict[str, str]:
        from distr.core.workflow.wait_handoff import build_wait_handoff_text

        return build_wait_handoff_text(step_name, result_text, run_id)
