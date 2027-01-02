"""Audited lifecycle actions for Development threads."""

import json
import logging
import re

from sqlalchemy import func

from distr.core.chat_turns import redact_text
from distr.core.db import Chat, ChatTurnEvent, get_session
from distr.core.db.kanban import ProjectExecutionSession
from distr.core.db.workflow import AutoWorkflowRun, DevelopmentWorkItem
from distr.core.workflow.run_control import control_record, lock_control
from distr.core.secret_redaction import redact_stop_report

logger = logging.getLogger(__name__)
RUNNING = {"initializing", "queued", "running"}
OPEN = RUNNING | {"waiting", "paused"}
TERMINAL_TURN = {"turn_completed", "turn_failed", "turn_cancelled"}


def _params(value):
    value = json.loads(value or "{}")
    if not isinstance(value, dict):
        raise ValueError("Invalid thread metadata.")
    return value


def turn_evidence(db, chat_id, turn_id):
    evidence = {"last_tool": None, "last_file": None, "last_test": None, "tool_rounds_observed": 0}
    if chat_id is None or not turn_id:
        return evidence
    events = (
        db.query(ChatTurnEvent).filter_by(chat_id=chat_id, turn_id=turn_id)
        .filter(ChatTurnEvent.event_type.in_(("tool_started", "tool_completed", "tool_failed")))
        .order_by(ChatTurnEvent.sequence.desc()).yield_per(50)
    )
    for event in events:
        try:
            data = _params(event.metadata_json)
        except ValueError:
            data = {}
        if event.event_type in {"tool_completed", "tool_failed"}:
            evidence["tool_rounds_observed"] += 1
        if evidence["last_tool"] is None:
            evidence["last_tool"] = {
                "name": redact_text(data.get("tool_name") or event.title, limit=120), "status": event.status,
                "arguments": redact_stop_report(data.get("arguments") or {}),
                "started_at": data.get("started_at"),
                "ended_at": event.created_date.isoformat() if event.event_type != "tool_started" and event.created_date else None,
                "in_flight": event.event_type == "tool_started",
            }
        elif event.event_type == "tool_started" and (data.get("tool_name") or event.title) == evidence["last_tool"]["name"]:
            if evidence["last_tool"]["started_at"] is None:
                evidence["last_tool"]["started_at"] = event.created_date.isoformat() if event.created_date else None
        if evidence["last_file"] is None and event.event_type == "tool_completed":
            files = data.get("files")
            if isinstance(files, list) and files:
                last_file = files[-1]
                if isinstance(last_file, str):
                    last_file = {"path": last_file, "mtime_ns": None}
                if isinstance(last_file, dict):
                    evidence["last_file"] = {"path": redact_text(last_file.get("path"), limit=240, preserve_paths=True),
                                             "mtime_ns": last_file.get("mtime_ns")}
        if evidence["last_test"] is None and event.event_type in {"tool_completed", "tool_failed"}:
            command = data.get("command")
            if isinstance(command, str) and re.search(r"(?:\bpytest\b|\bunittest\b|\b(?:npm|pnpm|go|cargo) test\b|\bvitest\b)", command):
                evidence["last_test"] = {"name": re.search(r"pytest|unittest|vitest|(?:npm|pnpm|go|cargo) test", command)[0],
                                         "status": event.status, "exit_code": data.get("exit_code"),
                                         "timestamp": event.created_date.isoformat() if event.created_date else None}
    return evidence


def _observed(db, root, params):
    development = params.get("development") or {}
    execution = development.get("execution") or {}
    pointer = params.get("active_turn_chat_row_id")
    turn_id = pointer or execution.get("turn_id")
    status = str(execution.get("status") or "")
    if execution.get("completed_at") and status == "waiting":
        status = "idle"
    terminal = None
    if type(turn_id) is int:
        terminal = (
            db.query(ChatTurnEvent).filter_by(chat_id=root.id, turn_id=turn_id)
            .filter(ChatTurnEvent.event_type.in_(TERMINAL_TURN))
            .order_by(ChatTurnEvent.sequence.desc()).first()
        )
    live_run = (
        db.query(AutoWorkflowRun.status).filter_by(chat_id=root.id)
        .filter(AutoWorkflowRun.status.in_(OPEN), AutoWorkflowRun.completed_at.is_(None)).first()
    )
    if live_run:
        return live_run.status, None, terminal
    packet = ProjectExecutionSession.input_packet
    valid_packet = func.iif(func.json_valid(packet), packet, "{}")
    live_session = (
        db.query(ProjectExecutionSession.id)
        .filter(
            ProjectExecutionSession.status.in_(RUNNING), ProjectExecutionSession.completed_at.is_(None),
            func.json_extract(valid_packet, "$.chat_id") == root.id,
        ).first()
    )
    if live_session:
        return "running", None, terminal
    if terminal is not None:
        return None, turn_id, terminal
    # A disappeared worker must first be reconciled by the runtime. A second
    # process cannot prove that a worker from another process has stopped.
    if pointer or status in OPEN or development.get("proactive_dispatch"):
        from distr.core.stale_owner_reconcile import thread_owner_proof
        from distr.core.work_status_reconcile import owner_is_live

        if owner_is_live(thread_owner_proof(root.id, execution)):
            return status if status in OPEN else "running", None, terminal
        return None, None, terminal
    return None, None, terminal


def _apply_clear(root, params, terminal_turn_id, terminal):
    if terminal_turn_id and params.get("active_turn_chat_row_id") == terminal_turn_id:
        params.pop("active_turn_chat_row_id")
    development = params.get("development") or {}
    execution = development.get("execution") or {}
    if (terminal is not None and execution.get("turn_id") == terminal_turn_id
            and execution.get("status") in RUNNING):
        execution.update(
            status=terminal.status, activity_status=terminal.status,
            completed_at=(terminal.completed_date or terminal.created_date).isoformat(),
        )
        development["execution"] = execution
    params["development"] = development
    root.params = json.dumps(params, ensure_ascii=False)


def _record(root, params, record, state):
    development = params.setdefault("development", {})
    lifecycle = development.setdefault("operator_lifecycle", {})
    lifecycle.setdefault("audit", []).append(record)
    lifecycle.update(state=state, updated_at=record["at"])
    root.params = json.dumps(params, ensure_ascii=False)


def thread_status(chat_id):
    with get_session() as db:
        root = _thread(db, chat_id)
        params = _params(root.params)
        live, _, _ = _observed(db, root, params)
        lifecycle = (params.get("development") or {}).get("operator_lifecycle") or {}
        state = "active" if live in RUNNING else "idle"
        if not live and lifecycle.get("state") == "cancelled":
            state = "cancelled"
        return {"thread_id": chat_id, "state": state, "execution_status": live, "audit": lifecycle.get("audit", [])}


def _thread(db, chat_id):
    root = db.get(Chat, chat_id)
    if root is None or root.parent_id is not None or db.query(DevelopmentWorkItem.id).filter_by(chat_id=chat_id).first() is None:
        raise LookupError("Development thread not found.")
    return root


def set_thread_state(chat_id, state, *, actor, reason):
    if state not in {"active", "idle", "cancelled"}:
        raise ValueError("Use active, idle, or cancelled.")
    record = control_record(f"set_{state}", actor, reason)
    stop = None
    if state == "cancelled":
        stop = _stop_if_running(chat_id, record)
    with get_session() as db:
        lock_control(db)
        root = _thread(db, chat_id)
        params = _params(root.params)
        live, terminal_turn_id, terminal = _observed(db, root, params)
        if state == "active" and live not in RUNNING:
            raise ValueError("There is no attached active execution. Start work to make the thread active.")
        if live and state == "idle":
            raise ValueError("A run or unresolved turn still holds this thread. Pause or cancel the identified run first.")
        actual_state = "active" if live in RUNNING else "idle" if live else state
        _apply_clear(root, params, terminal_turn_id, terminal)
        _record(root, params, record, actual_state)
        evidence = turn_evidence(db, chat_id, terminal_turn_id or (stop or {}).get("turn_id"))
    result = {"thread_id": chat_id, "state": actual_state, "audit_entry": record, "evidence": evidence}
    if state == "cancelled":
        result.update(stop_requested=stop is not None, stop_pending=bool(live), stop=stop)
    return result


def _stop_if_running(chat_id, record):
    with get_session() as db:
        root = _thread(db, chat_id)
        if not _observed(db, root, _params(root.params))[0]:
            return None
    from distr.core.workflow.development_harness import development_execution_state, exact_development_stop_target, stop_development_execution
    from distr.core.workflow.dispatcher import cancel_run
    from distr.core.workflow.run_control import status as workflow_status

    execution = development_execution_state(chat_id)
    target = exact_development_stop_target(execution)
    if not target:
        raise ValueError("The live worker could not be identified safely. No stop was requested.")
    if "workflow_run_id" in target:
        requested = cancel_run(target["workflow_run_id"], workflow_id=execution["workflow_id"],
                               expected_chat_id=chat_id, control_audit=record, cancel_source="operator")
    else:
        result = stop_development_execution(chat_id, **{f"expected_{key}": value for key, value in target.items()})
        requested = result.get("stop_requested")
    if not requested:
        raise ValueError("The worker changed before the cancellation could be applied.")
    if "workflow_run_id" in target:
        return workflow_status(execution["workflow_id"], target["workflow_run_id"])["report"]
    return {"turn_id": execution.get("turn_id"), "outcome": "INCOMPLETE", "state": "stop_requested"}


def reconcile_thread(chat_id, *, _session_provider=None):
    with (_session_provider or get_session)() as db:
        lock_control(db)
        root = db.get(Chat, chat_id)
        if root is None or root.parent_id is not None:
            return False
        params = _params(root.params)
        development = params.get("development") or {}
        execution = development.get("execution") or {}
        lifecycle = development.get("operator_lifecycle") or {}
        live, terminal_turn_id, terminal = _observed(db, root, params)
        stale = terminal is not None and (
            params.get("active_turn_chat_row_id") == terminal_turn_id
            or (execution.get("turn_id") == terminal_turn_id and execution.get("status") in RUNNING)
        )
        if live or not (stale or lifecycle.get("state") == "active"):
            return False
        _apply_clear(root, params, terminal_turn_id, terminal)
        last = (lifecycle.get("audit") or [{}])[-1]
        state = "cancelled" if last.get("action") == "set_cancelled" else "idle"
        reason = "The backing execution ended." if not stale else "A terminal turn left a stale active flag."
        terminal_status = terminal.status if stale else None
        record = control_record("reconcile", "system", reason)
        _record(root, params, record, state)
    if terminal_status in {"failed", "cancelled"}:
        from distr.core.orchestration_events import emit_orchestration_event

        emit_orchestration_event(
            source="workflow", event_type="development_thread_reconciled", status="incomplete",
            summary=f"Thread #{chat_id} INCOMPLETE. Its {terminal_status} turn left an active flag that was cleared.",
            payload={"chat_id": chat_id, "turn_id": terminal_turn_id, "audit_entry": record},
            notify_channels=["activity_feed"],
        )
    return True


def sweep_thread_states():
    with get_session() as db:
        params = Chat.params
        valid = func.iif(func.json_valid(params), params, "{}")
        candidates = db.query(Chat.id).join(DevelopmentWorkItem, DevelopmentWorkItem.chat_id == Chat.id).filter(
            Chat.parent_id.is_(None),
            (func.json_extract(valid, "$.active_turn_chat_row_id").is_not(None))
            | (func.json_extract(valid, "$.development.execution.status").in_(RUNNING))
            | (func.json_extract(valid, "$.development.operator_lifecycle.state") == "active"),
        ).all()
    for (chat_id,) in candidates:
        try:
            reconcile_thread(chat_id)
        except (ValueError, LookupError):
            logger.warning("Could not reconcile Development thread %s", chat_id, exc_info=True)
