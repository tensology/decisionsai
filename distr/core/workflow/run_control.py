"""Operator checkpoints and durable reports for workflow runs."""

import hashlib
import json
import logging
import re
from uuid import uuid4

from distr.core.chat_turns import redact_text
from distr.core.db import get_session
from distr.core.db.kanban import KanbanTicket, ProjectExecutionEvent, ProjectExecutionSession
from distr.core.db.workflow import AutoWorkflowRun, AutoWorkflowStep, AutoWorkflowStepResult
from distr.core.db.time import utc_now_naive
from distr.core.secret_redaction import redact_stop_report

logger = logging.getLogger(__name__)
STOP_NOTICE_RECEIPT_PREFIX = "run-stop:"


def control_record(action, actor, reason):
    reason = redact_text(redact_stop_report(reason), limit=500).strip()
    if not reason:
        raise ValueError("A reason is required.")
    return {"action": action, "actor": actor, "reason": reason, "at": utc_now_naive().isoformat()}


def lock_control(db):
    if db.get_bind().dialect.name == "sqlite":
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")


def run_data(run):
    data = json.loads(run.run_data or "{}")
    if not isinstance(data, dict):
        raise ValueError("The persisted run context is invalid.")
    return data


def _get_run(db, workflow_id, run_id):
    run = db.get(AutoWorkflowRun, run_id)
    if run is None or run.workflow_id != workflow_id:
        raise LookupError("Workflow run not found.")
    return run


def request_pause(workflow_id, run_id, *, actor, reason):
    record = control_record("pause_requested", actor, reason)
    with get_session() as db:
        lock_control(db)
        run = _get_run(db, workflow_id, run_id)
        data = run_data(run)
        if run.status != "running" or run.completed_at:
            raise ValueError("Only a running workflow can be paused at its next step boundary.")
        if not data.get("operator_pause_request"):
            data["operator_pause_request"] = record
            data.setdefault("operator_audit", []).append(record)
            run.run_data = json.dumps(data)
    return {"run_id": run_id, "status": "pause_requested", "message": "The current step can finish before the checkpoint."}


def hold_before_step(run_id, step_id):
    """Trip the pause at the last durable boundary before dispatching a step."""
    with get_session() as db:
        lock_control(db)
        run = db.get(AutoWorkflowRun, run_id)
        if run is None or run.status != "running" or run.completed_at or run.current_step_id != step_id:
            return None
        data = run_data(run)
        request = data.pop("operator_pause_request", None)
        if not request:
            return None
        step = db.get(AutoWorkflowStep, step_id)
        if step is None or step.status == "running":
            return None
        data.setdefault("operator_audit", []).append(control_record("paused", request["actor"], request["reason"]))
        run.status = "paused"
        run.run_data = json.dumps(data)
        report = record_incomplete(db, run, "paused", request["reason"])
    publish_incomplete(report)
    return {"success": False, "action": "waiting", "status": "paused", "report": report}


def resume_paused(workflow_id, run_id, *, actor, reason):
    from distr.core.workflow.dispatcher import _dispatch_workflow_step

    record = control_record("resumed", actor, reason)
    with get_session() as db:
        lock_control(db)
        run = _get_run(db, workflow_id, run_id)
        data = run_data(run)
        report = data.get("incomplete_report") or {}
        if run.status != "paused" or report.get("state") != "paused" or not run.current_step_id:
            raise ValueError("The run has no operator pause checkpoint to resume.")
        step = db.get(AutoWorkflowStep, run.current_step_id)
        if step is None or step.workflow_id != workflow_id:
            raise ValueError("The saved checkpoint no longer points to a step in this workflow.")
        step_id = step.id
        run.status = "running"
        data.setdefault("operator_audit", []).append(record)
        run.run_data = json.dumps(data)
        if run.ticket_id:
            ticket = db.get(KanbanTicket, run.ticket_id)
            if ticket is not None and ticket.workflow_status == "paused":
                ticket.workflow_status = "running"
    _dispatch_workflow_step(run_id, step_id)
    return status(workflow_id, run_id)


def status(workflow_id, run_id):
    with get_session() as db:
        run = _get_run(db, workflow_id, run_id)
        data = run_data(run)
        return {
            "run_id": run_id, "workflow_id": workflow_id, "status": run.status,
            "step_id": run.current_step_id, "report": data.get("incomplete_report"),
            "audit": data.get("operator_audit", []),
            "pause_requested": bool(data.get("operator_pause_request")) and not run.completed_at,
        }


def record_incomplete(db, run, state, reason):
    """Save evidence and the board fallback in the same transaction as the stop."""
    data = run_data(run)
    previous = data.get("incomplete_report") or {}
    audit = data.get("operator_audit") or []
    latest = (
        db.query(AutoWorkflowStepResult).filter_by(run_id=run.id)
        .order_by(AutoWorkflowStepResult.id.desc()).first()
    )
    from distr.core.workflow.thread_lifecycle import turn_evidence

    evidence = turn_evidence(db, run.chat_id, data.get("development_turn_id"))
    latest_session = None
    if state == "failed":
        sessions = db.query(ProjectExecutionSession.id).filter_by(run_id=run.id)
        if run.current_step_id:
            sessions = sessions.filter_by(step_id=run.current_step_id)
        latest_session = sessions.order_by(ProjectExecutionSession.id.desc()).limit(1).scalar()
    worker_stop = (
        db.query(ProjectExecutionEvent).filter_by(session_id=latest_session, event_type="backend_run_incomplete")
        .order_by(ProjectExecutionEvent.id.desc()).first()
    ) if latest_session else None
    try:
        stop_details = json.loads(worker_stop.payload or "{}") if worker_stop else {}
    except ValueError:
        stop_details = {}
    if not isinstance(stop_details, dict):
        stop_details = {}
    if stop_details:
        state = stop_details.get("run_status") or state
        evidence.update({key: stop_details.get(key) or value for key, value in evidence.items()})
    if state != "interrupted" and previous.get("state") == state and previous.get("audit_count") == len(audit):
        return None
    stopped_at = run.completed_at or utc_now_naive()
    report = redact_stop_report({
        **evidence, "outcome": "INCOMPLETE", "state": state, "reason": redact_text(reason, limit=500),
        "run_id": run.id, "workflow_id": run.workflow_id, "chat_id": run.chat_id,
        "ticket_id": run.ticket_id, "board_id": run.board_id, "checkpoint_step_id": run.current_step_id,
        "last_step_result": {"step_id": latest.step_id, "status": latest.status} if latest else None,
        "stopped_at": stopped_at.isoformat(), "audit_count": len(audit),
        "elapsed_seconds": max(0, round((stopped_at - run.started_at).total_seconds())) if run.started_at else None,
    })
    if stop_details:
        report.update(execution_session_id=latest_session, round_count=stop_details.get("round_count"))
    data["incomplete_report"] = report
    if state != "paused":
        data.pop("operator_pause_request", None)
    run.run_data = json.dumps(data)
    if run.ticket_id and state != "interrupted":
        ticket = db.get(KanbanTicket, run.ticket_id)
        latest_run = db.query(AutoWorkflowRun.id).filter_by(ticket_id=run.ticket_id).order_by(AutoWorkflowRun.id.desc()).first()
        if ticket is not None and latest_run and latest_run.id == run.id:
            ticket.workflow_status = "failed" if stop_details else state
    return report


def _update_notice_delivery(scope, owner_id, update):
    model, attribute = (
        (AutoWorkflowRun, "run_data") if scope == "run" else (ProjectExecutionSession, "output_packet")
    )
    with get_session() as db:
        lock_control(db)
        row = db.get(model, owner_id, with_for_update=True)
        if row is None:
            return None
        packet = json.loads(getattr(row, attribute) or "{}")
        current = packet.get("incomplete_report") if isinstance(packet, dict) else None
        if not isinstance(current, dict):
            return None
        delivery = update(current)
        if delivery is not None:
            current["delivery"] = delivery
            setattr(row, attribute, json.dumps(packet))
        return delivery


def _save_notice_routing(report, delivery):
    scope, owner_id = (
        ("run", report["run_id"]) if report.get("run_id") else ("execution", report["execution_session_id"])
    )

    def update(current):
        if (current.get("stopped_at"), current.get("state")) != (report["stopped_at"], report["state"]):
            return None
        saved = current.get("delivery") or {}
        if saved.get("state") in {"delivered", "failed"} or (
            saved.get("receipt_id") and delivery.get("state") == "queued"
        ):
            return None
        return delivery

    return _update_notice_delivery(scope, owner_id, update)


def _recipient_digest(receipt_id, chat_id):
    destination = str(chat_id or "")
    if not destination.isascii() or not destination.isdecimal() or int(destination) <= 0:
        return None
    return hashlib.sha256(f"{receipt_id}:{int(destination)}".encode()).hexdigest()


def record_stop_notice_receipt(receipt_id, *, chat_id=None, message_id=None, failure=None):
    """Record verified Telegram delivery or a transport failure on the saved stop report."""
    match = re.fullmatch(r"run-stop:(run|execution):([1-9]\d{0,17}):([0-9a-f]{32})", receipt_id or "")
    if not match:
        return False
    scope, owner_id, _ = match.groups()

    def update(current):
        delivery = current.get("delivery") or {}
        if delivery.get("receipt_id") != receipt_id or delivery.get("state") != "queued":
            return None
        if failure:
            return {**delivery, "state": "failed", "failures": [*delivery.get("failures", []), failure]}
        digest = _recipient_digest(receipt_id, chat_id)
        message_number = str(message_id or "")
        if (not digest or digest != delivery.get("recipient_digest") or not message_number.isascii()
                or not message_number.isdecimal() or int(message_number) <= 0):
            return None
        return {**delivery, "state": "delivered", "telegram_message_id": int(message_number)}

    return _update_notice_delivery(scope, int(owner_id), update) is not None


def _route_stop_notice(message, *, report=None):
    from distr.core.integrations.telegram.remote_tts_delivery import enqueue_remote_tts_delivery
    from distr.core.kanban.ticket_workflow_engagement import _telegram_manager_from_app
    from distr.core.notification_routing import choose_notification_route
    from distr.core.signals import speak_text_directly_event_queue

    failures = []
    manager = None
    try:
        manager = _telegram_manager_from_app()
    except Exception:
        failures.append("Telegram manager unavailable")
    surface = None
    try:
        route = choose_notification_route(telegram_manager=manager, allow_telegram=True)
        surface = route.surface if route else None
        if surface == "remote" and enqueue_remote_tts_delivery(message, data={
            "mode": "proactive", "source_command": "run_incomplete", "explicit_notification_intent": True,
        }):
            return {"channel": surface, "state": "queued", "failures": failures}
        if surface == "desktop" and speak_text_directly_event_queue(message):
            return {"channel": surface, "state": "queued", "failures": failures}
        if surface != "telegram":
            failures.append(f"{surface} unavailable" if surface else "no active presence route")
    except Exception:
        failures.append("presence routing failed")
    try:
        recipient = str(getattr(manager, "telegram_user_id", "") or "")
        if recipient.isascii() and recipient.isdecimal() and int(recipient) > 0:
            delivery = {"channel": "telegram", "state": "queued", "failures": failures.copy()}
            kwargs = {"text": message, "expected_chat_id": recipient}
            if report is not None:
                scope = "run" if report.get("run_id") else "execution"
                owner_id = report.get("run_id") or report["execution_session_id"]
                receipt_id = f"{STOP_NOTICE_RECEIPT_PREFIX}{scope}:{owner_id}:{uuid4().hex}"
                delivery.update(receipt_id=receipt_id, recipient_digest=_recipient_digest(receipt_id, recipient))
                if _save_notice_routing(report, delivery) is None:
                    return {"channel": None, "state": "unrouted", "failures": [*failures, "stop receipt could not be registered"]}
                kwargs["interaction_token"] = receipt_id
            if manager.send_to_telegram(**kwargs):
                return delivery
        failures.append("Telegram did not accept the notice")
    except Exception:
        failures.append("Telegram send failed")
    return {"channel": None, "state": "unrouted", "failures": failures}


def publish_incomplete(report):
    if report is None:
        return None
    from distr.core.kanban.realtime import publish_kanban_changed
    from distr.core.orchestration_events import emit_orchestration_event
    safe = redact_stop_report(report)
    run_label = f"Run #{safe['run_id']}" if safe.get("run_id") else f"Execution #{safe['execution_session_id']}"
    ticket_label = f" on ticket #{safe['ticket_id']}" if safe.get("ticket_id") else ""
    checkpoint = safe.get("checkpoint_step_id")
    reason = redact_text(safe["reason"], limit=500)
    last_file = safe["last_file"] or "unavailable"
    if isinstance(last_file, dict):
        last_file = {**last_file, "path": redact_text(last_file.get("path"), limit=240)}
    else:
        last_file = redact_text(last_file, limit=240)
    message = (
        f"{run_label}{ticket_label} INCOMPLETE ({safe['state']}). {reason}\n"
        f"Checkpoint step: {checkpoint or 'unavailable'}. Elapsed seconds: {safe['elapsed_seconds']}.\n"
        f"Last tool: {safe['last_tool'] or 'unavailable'}. "
        f"Last file: {last_file}. "
        f"Last test: {safe['last_test'] or 'unavailable'}."
    )
    delivery = _route_stop_notice(message, report=safe if safe.get("stopped_at") else None)
    if safe.get("stopped_at"):
        try:
            _save_notice_routing(safe, delivery)
        except Exception:
            logger.exception("Could not save notice routing on %s", run_label)
    try:
        emit_orchestration_event(
            source="workflow" if safe.get("run_id") else "executor",
            event_type="workflow_run_incomplete" if safe.get("run_id") else "project_run_incomplete",
            status="incomplete", workflow_id=safe.get("workflow_id"), run_id=safe.get("run_id"),
            ticket_id=safe.get("ticket_id"), board_id=safe.get("board_id"),
            execution_session_id=safe.get("execution_session_id"), summary=message,
            payload={**safe, "delivery": {
                key: delivery[key] for key in ("state", "channel", "failures")
            }}, notify_channels=["activity_feed"],
        )
    except Exception:
        logger.exception("Could not publish incomplete report for %s", run_label)
    if safe.get("ticket_id"):
        try:
            publish_kanban_changed(ticket_id=safe["ticket_id"], event="workflow_run_incomplete")
        except Exception:
            logger.exception("Could not refresh the board for %s", run_label)
    return delivery


def finalize_run_control(run_id, state):
    if state in {"failed", "cancelled"}:
        with get_session() as db:
            lock_control(db)
            run = db.get(AutoWorkflowRun, run_id)
            if run is None or run.status != state:
                return
            data = run_data(run)
            last_action = (data.get("operator_audit") or [{}])[-1]
            reason = last_action.get("reason") if last_action.get("action") == "cancelled" else None
            reason = reason or data.get("terminal_warning") or (
                "The workflow stopped before completion." if state == "failed" else "Cancelled by the operator."
            )
            report = record_incomplete(db, run, state, reason)
        publish_incomplete(report)


def apply_run_action(workflow_id, run_id, action, *, actor, reason):
    if action == "pause":
        return request_pause(workflow_id, run_id, actor=actor, reason=reason)
    if action == "resume":
        return resume_paused(workflow_id, run_id, actor=actor, reason=reason)
    if action != "cancel":
        raise ValueError("Use pause, resume, or cancel.")
    from distr.core.workflow.dispatcher import cancel_run

    record = control_record("cancelled", actor, reason)
    if not cancel_run(run_id, workflow_id=workflow_id, control_audit=record):
        raise ValueError("The run is no longer available to cancel.")
    return status(workflow_id, run_id)
