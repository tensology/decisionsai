"""Operator checkpoints and durable reports for workflow runs."""

import hashlib
import json
import logging
import re
from pathlib import Path
from tempfile import NamedTemporaryFile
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
    round_limit = _run_round_limit(run.id, db=db)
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
    if not stop_details:
        stop_details = data.get("last_stop_report") or {}
    if stop_details:
        state = stop_details.get("run_status") or state
        evidence.update({key: stop_details.get(key) or value for key, value in evidence.items()})
    if previous.get("state") == state and previous.get("audit_count") == len(audit):
        return None
    stopped_at = run.completed_at or utc_now_naive()
    observed_rounds = evidence.pop("tool_rounds_observed", 0)
    report = redact_stop_report({
        **evidence, "outcome": "INCOMPLETE", "state": state, "run_status": state,
        "round_count": stop_details.get("round_count") or {
            "used": observed_rounds,
            "max": round_limit,
        },
        "pending_question": data.get("pending_question"),
        "reason": redact_text(reason, limit=500),
        "cancel_source": data.get("cancel_source", "unknown") if state == "cancelled" else None,
        "run_id": run.id, "workflow_id": run.workflow_id, "chat_id": run.chat_id,
        "ticket_id": run.ticket_id, "board_id": run.board_id, "checkpoint_step_id": run.current_step_id,
        "ticket_title": str(data.get("ticket_title") or "").strip(),
        "project_name": str(data.get("project_name") or "").strip(),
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


def _run_round_limit(run_id, *, db=None):
    from distr.core.workflow.run_limits import run_limits_for_scope

    return run_limits_for_scope(run_id=run_id, session=db).tool_rounds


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
            persist_stop_packet(current)
            setattr(row, attribute, json.dumps(packet))
            if delivery.get("state") == "failed":
                ticket = db.get(KanbanTicket, current.get("ticket_id")) if current.get("ticket_id") else None
                latest = ((db.query(model.id).filter_by(ticket_id=current["ticket_id"])
                           .order_by(model.id.desc()).first()) if ticket is not None else None)
                if ticket is not None and latest and latest.id == owner_id:
                    ticket.workflow_status = "INCOMPLETE"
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
        if report.get("evidence_write_error"):
            current["evidence_write_error"] = report["evidence_write_error"]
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


def _write_stop_notice(surface, message, report):
    """Keep the selected app's written notice on its own visible conversation row."""
    from distr.core.chat import ChatService
    from distr.core.orchestration_events import emit_user_notification

    chat_id = ChatService.get_current_chat_id()
    if not chat_id:
        return None
    row_id = ChatService.append_assistant_notice(chat_id, message)
    if type(row_id) is not int or row_id <= 0:
        return None
    emit_user_notification(
        channel=surface, text=message, ticket_id=(report or {}).get("ticket_id"),
        run_id=(report or {}).get("run_id"), execution_session_id=(report or {}).get("execution_session_id"),
        payload={"surface": surface, "thread_id": str(chat_id), "chat_row_id": row_id, "kind": "run_stop"},
    )
    # A saved row proves a written notice exists, not that the owner has read it.
    return {"channel": surface, "state": "recorded", "chat_id": chat_id, "chat_row_id": row_id, "failures": []}


def _route_stop_notice(message, *, report=None):
    from distr.core.kanban.ticket_workflow_engagement import _telegram_manager_from_app
    from distr.core.notification_routing import choose_notification_route

    message = redact_text(redact_stop_report(message), limit=12000)
    failures = []
    manager = None
    try:
        manager = _telegram_manager_from_app()
    except Exception:
        failures.append("Telegram manager unavailable")
    surface = None
    try:
        route = choose_notification_route(telegram_manager=manager, allow_telegram=True, strict_presence=True)
        surface = route.surface if route else None
        if surface in {"remote", "desktop"}:
            written = _write_stop_notice(surface, message, report)
            if written:
                return written
        if surface != "telegram":
            failures.append(f"{surface} unavailable" if surface else "no active presence route")
    except Exception:
        failures.append("presence routing failed")
    try:
        recipient = str(getattr(manager, "telegram_user_id", "") or "")
        if recipient.isascii() and recipient.isdecimal() and int(recipient) > 0:
            from distr.core.telegram_run_record import record_run_update
            scope = report or {}
            delivery = {"channel": "telegram", "state": "queued", "failures": failures.copy()}
            receipt_id = None
            if scope.get("stopped_at") and (scope.get("run_id") or scope.get("execution_session_id")):
                owner = "run" if scope.get("run_id") else "execution"
                owner_id = scope.get("run_id") or scope["execution_session_id"]
                receipt_id = f"{STOP_NOTICE_RECEIPT_PREFIX}{owner}:{owner_id}:{uuid4().hex}"
                delivery.update(receipt_id=receipt_id, recipient_digest=_recipient_digest(receipt_id, recipient))
                if _save_notice_routing(scope, delivery) is None:
                    return {"channel": None, "state": "unrouted", "failures": [*failures, "stop receipt could not be registered"]}
            if scope.get("run_id") or scope.get("execution_session_id"):
                accepted = record_run_update(
                    run_id=scope.get("run_id"), execution_session_id=scope.get("execution_session_id"),
                    event_type="failed", status=scope.get("state", "failed"),
                    summary=scope.get("reason") or message,
                    stop_receipt_id=receipt_id,
                )
            elif callable(getattr(manager, "send_to_telegram", None)):
                accepted = bool(manager.send_to_telegram(text=message))
            else:
                accepted = False
            if accepted:
                # Shared run transport owns the receipt/card, never claim delivery before its ACK.
                return delivery
        failures.append("Telegram did not accept the notice")
    except Exception:
        failures.append("Telegram send failed")
    return {"channel": None, "state": "unrouted", "failures": failures}


def persist_stop_packet(report):
    """Keep stop evidence independently of message transports and run rows."""
    if not report.get("ticket_id"):
        return None
    from distr.core.kanban.validation import ticket_evidence_dir

    directory = ticket_evidence_dir(report["ticket_id"])
    safe = redact_stop_report(report)
    identity = f"{safe.get('run_id')}:{safe.get('execution_session_id')}:{safe.get('stopped_at')}"
    path = directory / f"run-stop-{hashlib.sha256(identity.encode()).hexdigest()[:16]}.json"
    temporary = None
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(safe, handle, ensure_ascii=False)
        temporary.replace(path)
    except OSError:
        report["evidence_write_error"] = "Stop evidence could not be persisted."
        logger.warning("Stop evidence could not be persisted; retaining the incomplete report on its owner.")
        return None
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
    return path


def _mark_board_incomplete(report):
    if report.get("ticket_id"):
        with get_session() as db:
            if report.get("run_id"):
                latest = (db.query(AutoWorkflowRun.id).filter_by(ticket_id=report["ticket_id"])
                          .order_by(AutoWorkflowRun.id.desc()).first())
                if latest and latest.id != report["run_id"]:
                    return
            elif report.get("execution_session_id"):
                latest = (db.query(ProjectExecutionSession.id).filter_by(ticket_id=report["ticket_id"])
                          .order_by(ProjectExecutionSession.id.desc()).first())
                if latest and latest.id != report["execution_session_id"]:
                    return
            ticket = db.get(KanbanTicket, report["ticket_id"])
            if ticket is not None:
                ticket.workflow_status = "INCOMPLETE"


def _human_stop_notice(safe: dict, raw_message: str) -> str:
    """Turn a machine stop report into a plain, TTS-friendly user notice."""
    try:
        from distr.core.telegram_run_record import _run_context, _telegram_summary

        title = ""
        try:
            ctx = _run_context(
                run_id=safe.get("run_id"),
                execution_session_id=safe.get("execution_session_id"),
            )
            title = str(ctx.get("title") or "").strip() if isinstance(ctx, dict) else ""
        except Exception:
            title = ""
        reason_text = str(safe.get("reason") or "").strip() or raw_message
        summary = _telegram_summary(reason_text, "failure", title=title)
        if summary:
            return summary
    except Exception:
        logger.debug("Could not humanize stop notice; falling back", exc_info=True)
    state = str(safe.get("state") or "stopped").strip().lower()
    if state == "stale":
        return "A background task stalled and stopped before finishing."
    if state == "cancelled":
        return "The background task was cancelled before finishing."
    return "A background task stopped before finishing."


def publish_incomplete(report):
    if report is None:
        return None
    from distr.core.kanban.realtime import publish_kanban_changed
    from distr.core.orchestration_events import emit_orchestration_event
    safe = redact_stop_report(report)
    safe.setdefault("source", "background:run_control")
    persist_stop_packet(safe)
    ticket_title = str(safe.get("ticket_title") or "").strip()
    project_name = str(safe.get("project_name") or "").strip()
    run_label = (f"Run #{safe['run_id']}" if safe.get("run_id") else
                 f"Execution #{safe['execution_session_id']}" if safe.get("execution_session_id") else
                 f"Conversation #{safe.get('chat_id', 'unknown')}")
    if ticket_title:
        ticket_label = f" on {ticket_title}"
        if safe.get("ticket_id"):
            ticket_label += f" (ticket #{safe['ticket_id']})"
    elif safe.get("ticket_id"):
        ticket_label = f" on ticket #{safe['ticket_id']}"
    else:
        ticket_label = ""
    if project_name:
        run_label = f"{project_name} {run_label}"
    checkpoint = safe.get("checkpoint_step_id")
    reason = redact_text(safe["reason"], limit=500)
    last_file = safe["last_file"] or "unavailable"
    if isinstance(last_file, dict):
        last_file = {**last_file, "path": redact_text(last_file.get("path"), limit=240)}
    else:
        last_file = redact_text(last_file, limit=240)
    cancel_text = ""
    if safe["state"] == "cancelled":
        source = safe.get("cancel_source") or "unknown"
        cancel_text = f"cancelled ({'source unknown' if source == 'unknown' else source}). "
    message = (
        f"{run_label}{ticket_label} INCOMPLETE ({safe['state']}). {cancel_text}{reason}\n"
        f"Checkpoint step: {checkpoint or 'unavailable'}. Elapsed seconds: {safe['elapsed_seconds']}.\n"
        f"Last tool: {safe['last_tool'] or 'unavailable'}. "
        f"Last file: {last_file}. "
        f"Last test: {safe['last_test'] or 'unavailable'}."
    )
    durable_owner = safe.get("run_id") or safe.get("execution_session_id")
    user_notice = _human_stop_notice(safe, message)
    delivery = _route_stop_notice(user_notice, report=safe)
    safe["delivery"] = delivery
    persist_stop_packet(safe)
    if safe.get("evidence_write_error"):
        delivery.setdefault("failures", []).append(safe["evidence_write_error"])
    if delivery["state"] in {"unrouted", "failed"} or safe.get("evidence_write_error"):
        _mark_board_incomplete(safe)
    if safe.get("stopped_at") and durable_owner:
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


def finalize_run_control(run_id, state, *, cancel_source=None):
    if state in {"failed", "cancelled"}:
        with get_session() as db:
            lock_control(db)
            run = db.get(AutoWorkflowRun, run_id)
            if run is None or run.status != state:
                return
            data = run_data(run)
            if state == "cancelled":
                source = cancel_source or data.get("cancel_source") or "unknown"
                if source not in {"operator", "system_timeout", "no_progress", "superseded", "shutdown", "unknown"}:
                    source = "unknown"
                data["cancel_source"] = source
                run.run_data = json.dumps(data)
            last_action = (data.get("operator_audit") or [{}])[-1]
            reason = last_action.get("reason") if last_action.get("action") == "cancelled" else None
            reason = reason or data.get("terminal_warning") or (
                "The workflow stopped before completion." if state == "failed" else f"cancelled ({'source unknown' if source == 'unknown' else source})"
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
    if not cancel_run(run_id, workflow_id=workflow_id, control_audit=record, cancel_source="operator"):
        raise ValueError("The run is no longer available to cancel.")
    return status(workflow_id, run_id)
