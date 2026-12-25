"""Terminal run finalization, reply delivery, receipts, and operator closeout."""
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
        _d().logger.exception("Could not finalize Development chat %s", chat_id)
        return False


def _deliver_run_reply(ticket_id: int, result_text: str | list[str], *, previous_packets: list[str] | None = None,
                       run_id: int | None = None,
                       workflow_id: int | None = None, chat_id: int | None = None,
                       turn_id: int | None = None, recovering: bool = False,
                       completion_proof: dict | None = None) -> dict:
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
            with _d().get_session() as db:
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
        outcome = deliver_ticket_reply(
            int(ticket_id),
            reply_text,
            approval_context=context,
            completion_proof=completion_proof,
        )
        if outcome.get('duplicate') and outcome.get('receipt_matches') and outcome.get('delivery_status') == 'sent':
            # The provider already acknowledged this exact reply. Rebuild the
            # receipt even if the previous finalization stopped before saving it.
            return {'delivered': True, 'unconfirmed': False, 'channel': outcome['channel'],
                    'target': outcome['target'], 'body': outcome['body'], 'result': outcome['result']}
        request_id = (outcome.get('detail') or {}).get('request_id')
        if request_id:
            outcome['approval_request_id'] = request_id
        if outcome.get("delivered"):
            _d().logger.info(
                "Delivered closing reply for ticket %s via %s",
                ticket_id,
                outcome.get("channel"),
            )
        elif outcome.get("pending_approval"):
            _d().logger.info("Closing reply for ticket %s is waiting on approval", ticket_id)
        else:
            _d().logger.debug(
                "Closing reply for ticket %s not delivered: %s",
                ticket_id,
                outcome.get("reason") or outcome,
            )
        return outcome
    except Exception:
        _d().logger.debug("Closing reply delivery failed for ticket %s", ticket_id, exc_info=True)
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
    project_folder = None
    step_records_for_proof: List[dict] = []
    completion_proof_dict: Optional[dict] = None
    try:
        with _d().get_session() as db:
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
                project_folder = run_data.get("project_folder") if isinstance(run_data, dict) else None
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
                    "result": _d().truncate_step_summary(sr.agent_response or "", sr.status or ""),
                })
                step_records_for_proof.append({
                    "title": step_obj.name if step_obj else f"Step {sr.step_id}",
                    "status": sr.status,
                    "agent_response": output,
                })
    except Exception:
        _d().logger.debug("Could not load step results for run %d", run_id)
        if recovering:
            return None

    try:
        from distr.core.orchestrator import list_validation_records

        validation_records = list_validation_records(run_id=run_id, limit=10)
    except Exception:
        _d().logger.debug("Could not load validation records for run %d", run_id)

    try:
        from distr.core.workflow.completion_proof import collect_run_completion_proof

        with _d().get_session() as proof_db:
            completion_proof_dict = collect_run_completion_proof(
                proof_db,
                run_id=run_id,
                ticket_id=ticket_id,
                chat_id=chat_id,
                turn_id=turn_id,
                run_status=status,
                step_results=step_records_for_proof,
                validation_records=validation_records,
                terminal_warning=terminal_warning,
                project_folder=project_folder,
            ).to_dict()
    except Exception:
        _d().logger.debug("Could not build completion proof for run %d", run_id, exc_info=True)

    # Close the loop with the person who raised the ticket, exactly once.
    reply_outcome = None
    if str(status or "").lower() == "completed" and ticket_id:
        deliver_kwargs = dict(
            previous_packets=previous_packets,
            run_id=run_id,
            workflow_id=workflow_id,
            chat_id=chat_id,
            turn_id=turn_id,
            recovering=recovering,
        )
        if completion_proof_dict is not None:
            deliver_kwargs["completion_proof"] = completion_proof_dict
        try:
            reply_outcome = _d()._deliver_run_reply(int(ticket_id), worker_output, **deliver_kwargs)
        except TypeError:
            deliver_kwargs.pop("completion_proof", None)
            reply_outcome = _d()._deliver_run_reply(int(ticket_id), worker_output, **deliver_kwargs)

    run_result = _d().build_workflow_run_receipt(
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
    if completion_proof_dict is not None:
        run_result['completion_proof'] = completion_proof_dict
    try:
        with _d().get_session() as db:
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
                if completion_proof_dict is not None:
                    run_data['completion_proof'] = completion_proof_dict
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
                        and not _d()._terminal_reply_review_unavailable(run_result)):
                    run_data.pop("terminal_receipt_pending")
                run_rec.run_data = json.dumps(run_data, default=str)
                db.commit()
    except Exception:
        _d().logger.debug("Could not persist terminal receipt for run %d", run_id, exc_info=True)
        if recovering:
            return None

    return run_result, chat_id, turn_id, approval_definition_changed, ticket_lifecycle_committed


def _publish_saved_workflow_turn(run_id: int, resume_queue: bool = False) -> None:
    """Publish the receipt to its launch turn, then acknowledge the saved work."""
    with _d().get_session() as db:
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
    if valid and _d()._finalize_development_chat_turn(
        scope["chat_id"], status, receipt, turn_id=scope["turn_id"],
        expected_root_scope=(scope["chat_id"], scope["project_id"]),
    ):
        try:
            with _d().get_session() as db:
                run = _d().lock_step_result_run(db, run_id)
                if run is not None and run.workflow_id == workflow_id and run.status == status:
                    data = json.loads(run.run_data or "{}")
                    if isinstance(data, dict) and data.get("terminal_turn_pending") == scope:
                        data.pop("terminal_turn_pending")
                        run.run_data = json.dumps(data)
                        db.commit()
        except Exception:
            _d().logger.warning("Could not acknowledge the published turn for workflow run %s", run_id, exc_info=True)
    if resume_queue:
        _d()._complete_ticket_queue_handoff(run_id, workflow_id)


def _recover_terminal_receipt(run_id: int, workflow_id: int, status: str, resume_queue: bool) -> None:
    _d()._finalize_operator_control(run_id, status)
    # The local approval endpoint may still be starting. Retry only a review
    # without a durable request, never a claimed or unconfirmed delivery.
    for delay in (0, 0.25, 1):
        if delay:
            time.sleep(delay)
        result = _d()._record_terminal_receipt(run_id, workflow_id, status, recovering=True)
        if result is None or not _d()._terminal_reply_review_unavailable(result[0]):
            break
    if result is not None:
        _, _, turn_id, _, _ = result
        if turn_id is not None:
            _d()._publish_saved_workflow_turn(run_id)
    if resume_queue:
        _d()._complete_ticket_queue_handoff(run_id, workflow_id)


def _finalize_operator_control(run_id: int, status: str) -> None:
    try:
        from distr.core.workflow.run_control import finalize_run_control

        finalize_run_control(run_id, status)
    except Exception:
        _d().logger.exception("Could not save workflow stop report for run %s", run_id)


def _finalize_terminal_run(run_id: int, workflow_id: int, status: str) -> None:
    """Clean up resources and notify the bridge when a run reaches terminal status."""
    _d()._finalize_operator_control(run_id, status)
    _d()._cleanup_run(run_id)
    run_result, chat_id, turn_id, approval_definition_changed, ticket_lifecycle_committed = (
        _d()._record_terminal_receipt(run_id, workflow_id, status)
    )

    try:
        from distr.core.automation.store import sync_finished_workflow_automation_run

        with _d().get_session() as db:
            linked_run = db.get(AutoWorkflowRun, run_id)
            if linked_run is not None:
                sync_finished_workflow_automation_run(db, linked_run)
    except Exception:
        _d().logger.exception("Could not sync automation history for workflow run %s", run_id)

    if turn_id is not None:
        _d()._publish_saved_workflow_turn(run_id)

    # Sync terminal status back to the linked ticket so the board always
    # reflects the actual workflow outcome without waiting for a lane move.
    # Keep this authoritative lifecycle write independent from audit/time
    # telemetry: a locked or malformed telemetry row must never strand a
    # completed ticket in In Progress.
    try:
        with _d().get_session() as db:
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
        _d().logger.error("Could not sync workflow_status to ticket for run %d", run_id, exc_info=True)

    # Terminal audit and elapsed-time records are useful evidence, but they are
    # deliberately best-effort and run only after the lifecycle commit above.
    try:
        with _d().get_session() as db:
            run_rec = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
            if run_rec and run_rec.ticket_id:
                terminal_status = (status or "completed").strip().lower()
                _d().append_ticket_audit_entry(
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
                    _d().logger.debug("Could not record ticket workflow elapsed time", exc_info=True)
                db.commit()
    except Exception:
        _d().logger.debug("Could not persist terminal ticket telemetry for run %d", run_id, exc_info=True)

    # A ticket created from WhatsApp keeps its source relationship through the
    # run. Successful work opens verification → deploy assist → (only then) an
    # unsent client draft Telegram review; failed work records the failure
    # without pretending a reply is ready.
    try:
        with _d().get_session() as db:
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
        _d().logger.exception("Could not prepare WhatsApp completion draft for run %d", run_id)

    # Jira-sourced tickets get a Telegram approval gate before any Jira writeback.
    try:
        with _d().get_session() as db:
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
                _d().logger.debug("Jira auto-transition skipped", exc_info=True)
    except Exception:
        _d().logger.exception("Could not prepare Jira completion review for run %d", run_id)

    try:
        from distr.core.workflow_engine.agent_bridge import WorkflowAgentBridge
        WorkflowAgentBridge().on_workflow_completed(workflow_id, run_result)
    except Exception:
        _d().logger.error("WorkflowAgentBridge notification failed for run %d", run_id, exc_info=True)

    if chat_id:
        try:
            from distr.core.workflow.chunk_scheduler import advance_work_item_after_workflow

            advance_work_item_after_workflow(
                run_id,
                status=status,
                summary=str((run_result or {}).get("summary") or "")[:2000] if isinstance(run_result, dict) else "",
                error=str((run_result or {}).get("error") or "")[:2000] if isinstance(run_result, dict) else "",
                chat_id=int(chat_id),
            )
        except Exception:
            _d().logger.debug("WorkItem workflow advance failed for run %d", run_id, exc_info=True)
    if status == "completed":
        _d()._complete_ticket_queue_handoff(run_id, workflow_id)
    if chat_id and not approval_definition_changed:
        try:
            from distr.core.workflow.development_harness import _start_next_queued_instruction

            _start_next_queued_instruction(int(chat_id))
        except Exception:
            _d().logger.exception("Could not start queued Development instruction after workflow run %d", run_id)
