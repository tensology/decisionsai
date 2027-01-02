"""Development harness module: state."""
from __future__ import annotations

from datetime import datetime, timedelta
import json
import logging
from pathlib import Path
import re
import time
from typing import Any

from distr.core.chat import ChatService, _append_user_turn, _chat_params, record_chat_audit_event
from distr.core.db import Chat, get_session
from distr.core.db.projects import Project
from distr.core.db.time import utc_now_naive
from distr.core.workflow.development_threads import (
    development_board,
    development_scope_identity,
    development_thread_metadata,
)

from ._runtime import dh as _dh

logger = logging.getLogger("distr.core.workflow.development_harness")

from .local_workers import (
    ACTIVE_EXECUTION_STATUSES,
    CLI_BACKENDS,
    LEGACY_LOCAL_WORKER_ALIASES,
    LOCAL_HARNESS_PRESETS,
    LOCAL_OLLAMA_LABEL_HINTS,
    LOCAL_OLLAMA_WORKER_PREFIX,
    _FOLLOWUP_STARTUP_PROCESS,
    _LOCAL_MODEL_PROVIDERS,
    _NATIVE_STALE_GRACE_SECONDS,
    _NATIVE_STALE_SEEN,
    _PROCESS_STARTED_AT,
    _is_excluded_local_worker_model,
    _ollama_reachable_installed_ids,
    _unload_ollama_model,
    available_local_harness_presets,
    available_local_harness_workers,
    hosted_cli_model_or_auto,
    local_harness_model_is_available,
    local_harness_preset_is_available,
    local_ollama_worker_id,
    local_ollama_worker_label,
    parse_local_ollama_worker,
    resolve_local_harness_selection,
)

def _json(value: str | None) -> dict[str, Any]:
    try:
        parsed = json.loads(value or "{}")
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, json.JSONDecodeError):
        return {}


def _notify() -> None:
    try:
        from distr.gui.web.workflow_events import increment_workflow_updated

        increment_workflow_updated()
    except Exception:
        pass


TURN_ROUTE_LIMIT = 200


def _turn_route_entry(receipt: dict[str, Any]) -> dict[str, Any]:
    """Compact, display-only record of the route a single user turn ran on."""
    selected = receipt.get("selected") if isinstance(receipt.get("selected"), dict) else {}
    configured = receipt.get("configured") if isinstance(receipt.get("configured"), dict) else {}
    return {
        "route_mode": str(configured.get("route_mode") or "auto").strip().lower(),
        "complexity": str(receipt.get("complexity") or "").strip().lower(),
        "backend": str(selected.get("backend") or "").strip().lower(),
        "provider": str(selected.get("provider") or "").strip().lower(),
        "model": str(selected.get("model") or "").strip(),
        "skill_ids": [str(item) for item in (receipt.get("turn_skill_ids") or []) if str(item).strip()][:12],
        "skills_auto": bool(receipt.get("turn_skills_auto")),
        "recorded_at": utc_now_naive().isoformat(),
    }


def _remember_turn_route(db, chat_id: int, development: dict[str, Any], receipt: Any, *, turn_id: int | None = None) -> None:
    """Store the route on development.turn_routes keyed by its user row.

    Display-only: routing never reads this. Called inside an open session before commit.
    """
    if not isinstance(receipt, dict) or not isinstance(receipt.get("selected"), dict):
        return
    query = db.query(Chat).filter(Chat.parent_id == int(chat_id), Chat.input.isnot(None))
    user_row = query.filter(Chat.id == turn_id).first() if turn_id is not None else query.order_by(Chat.id.desc()).first()
    if user_row is None:
        return
    routes = dict(development.get("turn_routes") or {})
    key = str(int(user_row.id))
    if key in routes:
        return  # first decision for a turn wins; later execution updates must not rewrite history
    routes[key] = _turn_route_entry(receipt)
    if len(routes) > TURN_ROUTE_LIMIT:
        for old in sorted(routes, key=lambda value: int(value) if str(value).isdigit() else 0)[: len(routes) - TURN_ROUTE_LIMIT]:
            routes.pop(old, None)
    development["turn_routes"] = routes


def record_turn_route(chat_id: int, receipt: dict[str, Any]) -> None:
    """Persist the per-turn route for paths that do not go through _update_execution (workflow dispatch)."""
    try:
        with _dh().get_session() as db:
            root = db.get(Chat, int(chat_id))
            if root is None or root.parent_id is not None:
                return
            params = _chat_params(root.params)
            development = dict(params.get("development") or {})
            before = dict(development.get("turn_routes") or {})
            _remember_turn_route(db, int(chat_id), development, receipt)
            if development.get("turn_routes", {}) == before:
                return
            params["development"] = development
            root.params = json.dumps(params, ensure_ascii=False, default=str)
            db.commit()
    except Exception:
        logger.debug("Could not record the per-turn route for chat %s", chat_id, exc_info=True)


class DevelopmentExecutionBusy(ValueError):
    """The current thread state prevents the direct run from starting."""


class DevelopmentScopeChanged(DevelopmentExecutionBusy):
    """The work no longer belongs to the scope captured by this thread."""


def require_direct_execution_available(execution: dict[str, Any]) -> None:
    status = str(execution.get("status") or "").lower()
    # A finished turn may be waiting for a human reply.
    completed_wait = status == "waiting" and execution.get("completed_at")
    if status in ACTIVE_EXECUTION_STATUSES and not completed_wait:
        raise DevelopmentExecutionBusy("Work is already running in this Development thread.")


def _update_execution(chat_id: int, *, job_id: str | None = None, expected_scope: tuple | None = None,
                      reconcile_from: tuple | None = None,
                      resume_job_id: str | None = None,
                      new_prompt: str | None = None, new_prompt_metadata: dict | None = None,
                      expected_autonomy: str | None = None,
                      queued_followup: dict | None = None,
                      telegram_proposal_approval: tuple[str, int] | None = None,
                      scope_lost: bool = False, startup_scope: tuple | None = None,
                      runtime_scope: tuple | None = None, output_delta: str = "",
                      turn_response: str | None = None,
                      start_followup: bool = False, queue_after_completion: bool = False, **changes: Any) -> dict[str, Any]:
    with _dh().get_session() as db:
        # Execution updates replace the root parameters, which also hold delivery receipts.
        if db.get_bind().dialect.name == 'sqlite':
            db.connection().exec_driver_sql('BEGIN IMMEDIATE')
        root = db.get(Chat, int(chat_id))
        if root is None or root.parent_id is not None:
            raise LookupError("Development thread not found.")
        if expected_scope is not None:
            _dh()._require_direct_dispatch_scope(db, root, expected_scope, changes.get('board_id'))
        params = _chat_params(root.params)
        development = dict(params.get("development") or {})
        execution = dict(development.get("execution") or {})
        if start_followup and not execution.get("followup_start"):
            return {}
        if scope_lost or startup_scope is not None or runtime_scope is not None:
            if execution.get("job_id") != job_id or execution.get("status") not in ACTIVE_EXECUTION_STATUSES:
                return execution
            if startup_scope is not None:
                _dh()._require_direct_dispatch_scope(db, root, startup_scope, execution.get("board_id"))
            if runtime_scope is not None:
                try:
                    _dh()._require_direct_dispatch_scope(db, root, runtime_scope, execution.get("board_id"))
                except DevelopmentScopeChanged as exc:
                    raise DevelopmentScopeChanged(_dh()._DIRECT_RESULT_HELD) from exc
        if expected_scope is not None:
            from distr.core.incoming.proposals import require_ready_merge_handoff

            require_ready_merge_handoff(params, root.project_id, db=db, verify_attachments=True)
            if development.get("proactive_dispatch"):
                raise DevelopmentExecutionBusy("Approved proactive work is already running in this Development thread.")
            _dh().require_direct_execution_available(execution)
            if resume_job_id and (execution.get("job_id") != resume_job_id or not execution.get("interrupted")):
                raise DevelopmentExecutionBusy("The interrupted turn changed before it could be resumed.")
            if new_prompt is not None:
                autonomy = str(root.autonomy_level or "full").strip().lower()
                manual_token = (queued_followup or {}).get("manual_token")
                if (autonomy != expected_autonomy or autonomy == "approval"
                        or (development.get("workflow_id") and not manual_token)
                        or str(development.get("source_type") or "").lower() == "automation"):
                    raise DevelopmentExecutionBusy(
                        "The Development thread settings changed. Review the thread before sending again."
                    )
                if queued_followup is not None:
                    if manual_token:
                        from distr.core.workflow.queued_submissions import _manual_start_matches, _require_manual_source
                        from distr.core.db.workflow import AutoWorkflowRun, DevelopmentCommand

                        command_id = queued_followup["command_id"]
                        command = db.get(DevelopmentCommand, command_id)
                        if not _manual_start_matches(command, root, manual_token):
                            raise DevelopmentExecutionBusy("The queued item changed before startup.")
                        _require_manual_source(db, command, _json(command.metadata_json)["manual_start"])
                        if db.query(AutoWorkflowRun.id).filter_by(chat_id=root.id).filter(
                            AutoWorkflowRun.status.in_(["initializing", "queued", "running", "waiting", "paused"]),
                        ).first():
                            raise DevelopmentExecutionBusy("A workflow is still running. The item remains queued.")
                    else:
                        accept = _dh()._accept_next_followup if queued_followup.get("next_followup") else _dh()._accept_proactive_followup
                        command_id = accept(db, root, development, queued_followup)
                    new_prompt_metadata = {**(new_prompt_metadata or {}), "queued_command_id": command_id}
                    changes["followup_start"] = {"command_id": command_id, "process": _FOLLOWUP_STARTUP_PROCESS}
                    if manual_token:
                        changes["followup_start"]["manual_token"] = manual_token
                changes["turn_id"] = _append_user_turn(db, root, params, new_prompt, new_prompt_metadata)
        if reconcile_from is not None:
            scope, saved_execution = reconcile_from
            if execution != saved_execution or _development_execution_scope(db, root, development) != scope:
                return execution
            if not scope_lost and not _dh()._direct_record_owns_scope(db, root, development, execution):
                return execution
        existing_job_id = execution.get("job_id")
        starts_new_turn = bool(
            job_id
            and existing_job_id not in {None, job_id}
            and str(changes.get("status") or "").lower() in {"initializing", "queued"}
            and changes.get("started_at")
        )
        if job_id and existing_job_id not in {None, job_id} and not starts_new_turn:
            return execution
        if starts_new_turn or expected_scope is not None:
            # 2026-11-12 fluid1: keep the previous turn's edited-files list (display only) so the
            # thread can keep showing it while the next prompt runs, like Codex. Undo still only
            # targets the current turn's own "changes".
            prior_changes = execution.get("changes") if isinstance(execution.get("changes"), dict) else {}
            if not (prior_changes.get("files") and not prior_changes.get("undone")):
                prior_changes = execution.get("last_changes") if isinstance(execution.get("last_changes"), dict) else {}
            carried = (
                {key: prior_changes.get(key) for key in ("files", "additions", "deletions", "undone")}
                if starts_new_turn and prior_changes.get("files") and not prior_changes.get("undone") else None
            )
            execution = {"last_changes": carried} if carried else {}
        execution.update({key: value for key, value in changes.items() if value is not None})
        if output_delta:
            execution["streamed_output"] = (str(execution.get("streamed_output") or "") + output_delta)[-24_000:]
        if job_id:
            execution["job_id"] = job_id
        if turn_response is not None and execution.get("turn_id") is not None:
            turn = db.get(Chat, execution["turn_id"])
            if turn is not None and turn.parent_id == root.id:
                turn.response = turn_response
                turn.modified_date = utc_now_naive()
                if queue_after_completion and job_id and execution.get("status") in {"completed", "completed_noop"}:
                    command = _dh()._queue_head(db, root)
                    if (command is not None and command.status == "queued" and command.command_type == "followup"
                            and command.workflow_id is None and command.run_id is None
                            and not _json(command.metadata_json).get("review_after_startup_failure")):
                        execution["followup_completion_pending"] = {
                            "job_id": job_id, "turn_id": turn.id, "command_id": command.id,
                            "modified_at": command.modified_at.isoformat(),
                            "scope": list(development_scope_identity(root.project_id, development, chat_id=root.id)),
                        }
        if start_followup or changes.get("status") in {"failed", "cancelled", "blocked"}:
            _dh()._settle_followup_start(db, root, execution, started=start_followup)
        if changes.get("route_receipt") is not None:
            try:
                _remember_turn_route(db, int(chat_id), development, changes.get("route_receipt"), turn_id=execution.get("turn_id"))
            except Exception:
                logger.debug("Could not record the per-turn route for chat %s", chat_id, exc_info=True)
        development["execution"] = execution
        params["development"] = development
        if telegram_proposal_approval is not None:
            from distr.core.incoming.telegram_updates import _recipient_id, retain_previous_proposal_approval

            proposal_key, recipient = telegram_proposal_approval
            recipient = _recipient_id(recipient)
            handoff = params.get("incoming_proposal_handoff")
            if (not isinstance(handoff, dict) or handoff.get("key") != proposal_key
                    or not handoff.get("start_pending") or not job_id or recipient is None):
                raise ValueError("The Telegram approval no longer matches this proposal. Review it again.")
            prior = handoff.get("telegram_approval")
            if prior is not None and (not isinstance(prior, dict) or prior.get("chat_id") != recipient):
                raise ValueError("This proposal is bound to a different Telegram approval chat.")
            retain_previous_proposal_approval(handoff, prior, job_id)
            handoff["telegram_approval"] = {"chat_id": recipient, "job_id": job_id, "project_id": root.project_id}
        publish_status = bool(changes.get("status") and not scope_lost)
        if publish_status and not any(scope is not None for scope in (expected_scope, startup_scope, runtime_scope)):
            publish_status = _dh()._direct_record_owns_scope(db, root, development, execution)
        publish_proposal_outcome = publish_status and "incoming_proposal_handoff" in params
        if publish_proposal_outcome:
            from distr.core.incoming.telegram_updates import retain_local_proposal_outcome

            retain_local_proposal_outcome(params, execution)
        root.params = json.dumps(params, ensure_ascii=False, default=str)
        root.modified_date = utc_now_naive()
        from distr.core.db.kanban import KanbanTicket
        from distr.core.db.workflow import DevelopmentWorkItem

        work_item = db.query(DevelopmentWorkItem).filter(DevelopmentWorkItem.chat_id == int(chat_id)).first()
        ticket = db.get(KanbanTicket, int(work_item.local_ticket_id)) if work_item and work_item.local_ticket_id else None
        next_status = str(execution.get("status") or "").strip().lower()
        if publish_status and ticket is not None and next_status in {
            "initializing", "queued", "running", "waiting", "paused",
            "completed", "completed_noop", "unverified", "failed", "blocked", "cancelled",
        }:
            ticket.workflow_status = next_status
        db.commit()
    if next_status in {"completed", "completed_noop", "failed", "cancelled", "stopped"}:
        try:
            from distr.core.automation.store import sync_finished_development_automation_run

            sync_finished_development_automation_run(int(chat_id))
        except Exception:
            logger.debug("Could not sync development automation run for chat %s", chat_id, exc_info=True)
    if publish_status or turn_response:
        from distr.core.telegram_run_record import record_run_update
        record_run_update(execution_session_id=execution.get("execution_session_id"),
            run_id=execution.get("workflow_run_id"), event_type="thread_response" if turn_response else "thread_status",
            status=execution.get("status"), summary=turn_response or changes.get("summary", ""))
    if publish_proposal_outcome:
        try:
            from distr.core.incoming.telegram_updates import queue_local_proposal_outcome

            queue_local_proposal_outcome(chat_id, params)
        except Exception:
            logger.warning("Could not queue the Telegram proposal outcome for thread %s. It will retry.", chat_id,
                           exc_info=True)
    _dh()._notify()
    try:
        from distr.gui.web.routes.chat import publish_chat_event_threadsafe

        if output_delta:
            publish_chat_event_threadsafe({
                "event": "stream_token",
                "chat_id": int(chat_id),
                "token": output_delta,
            })
        delta_keys = ("status", "current_step", "activity", "summary", "changes", "last_changes", "model", "backend_id", "turn_id")
        if any(key in changes for key in delta_keys):
            delta_payload = {
                "status": execution.get("status"),
                "current_step": execution.get("current_step"),
                "activity": execution.get("activity"),
                "summary": execution.get("summary"),
                "model": execution.get("model"),
                "backend_id": execution.get("backend_id"),
                "turn_id": execution.get("turn_id"),
                "job_id": execution.get("job_id"),
            }
            if isinstance(execution.get("changes"), dict):
                ch = execution["changes"]
                delta_payload["changes"] = {
                    "files": ch.get("files") or [],
                    "additions": int(ch.get("additions") or 0),
                    "deletions": int(ch.get("deletions") or 0),
                    "reversible": bool(ch.get("reversible")),
                    "undone": bool(ch.get("undone")),
                }
            publish_chat_event_threadsafe({
                "event": "execution_delta",
                "chat_id": int(chat_id),
                "execution": delta_payload,
            })
            if "changes" in changes and isinstance(execution.get("changes"), dict):
                publish_chat_event_threadsafe({
                    "event": "changes_updated",
                    "chat_id": int(chat_id),
                    "changes": delta_payload["changes"],
                })
    except Exception:
        logger.debug("Could not publish development delta event for chat %s", chat_id, exc_info=True)
    return execution


def _execution_record_id(value: Any) -> int | None:
    if type(value) is int:
        return value if 0 < value < 2**63 else None
    if isinstance(value, str) and 0 < len(value) <= 19 and value.isascii() and value.isdecimal():
        number = int(value)
        if 0 < number < 2**63 and str(number) == value:
            return number
    return None


def _development_execution_scope(db, root, metadata):
    from distr.core.db.workflow import DevelopmentWorkItem

    item = db.query(DevelopmentWorkItem).filter_by(chat_id=root.id).first()
    if (item is not None and item.project_id != root.project_id) or (item is None and not metadata):
        return None
    ticket = item.local_ticket_id if item is not None else metadata.get("ticket_id")
    ticket_id = _execution_record_id(ticket)
    if ticket is not None and ticket_id is None:
        return None
    return root.project_id if root.project_id is not None else -root.id, ticket_id


def _session_matches_development(row, scope, *, chat_id, turn_id):
    if row is None or scope is None or (row.project_id, row.ticket_id) != scope:
        return False
    try:
        packet = json.loads(row.input_packet or "{}")
    except (TypeError, ValueError):
        return False
    if not isinstance(packet, dict):
        return False
    if packet.get("chat_id") is not None and _execution_record_id(packet["chat_id"]) != chat_id:
        return False
    if packet.get("turn_id") is not None and turn_id is not None:
        expected = _execution_record_id(turn_id)
        return expected is not None and _execution_record_id(packet["turn_id"]) == expected
    return True


def _unreported_cli_session(db, scope, chat_id, execution):
    if (scope is None or execution.get("runtime_id") != "cli_harness" or execution.get("completed_at")
            or str(execution.get("status") or "").lower() not in ACTIVE_EXECUTION_STATUSES):
        return None
    turn_id = _execution_record_id(execution.get("turn_id"))
    board_id = _execution_record_id(execution.get("board_id"))
    if turn_id is None or (execution.get("board_id") is not None and board_id is None):
        return None

    from sqlalchemy import case, func
    from distr.core.db.kanban import ProjectExecutionSession
    from distr.core.project_cli_backends.registry import backend_process_registered

    project_id, ticket_id = scope
    packet = case(
        (func.json_valid(ProjectExecutionSession.input_packet) == 1, ProjectExecutionSession.input_packet),
        else_="{}",
    )
    candidates = db.query(ProjectExecutionSession).filter(
        ProjectExecutionSession.project_id == project_id,
        ProjectExecutionSession.ticket_id.is_not_distinct_from(ticket_id),
        ProjectExecutionSession.origin == "development",
        ProjectExecutionSession.route_type == "project_cli",
        ProjectExecutionSession.workflow_id.is_(None),
        ProjectExecutionSession.run_id.is_(None),
        ProjectExecutionSession.step_id.is_(None),
        ProjectExecutionSession.status.in_(ACTIVE_EXECUTION_STATUSES),
        ProjectExecutionSession.completed_at.is_(None),
        func.json_type(packet, "$.chat_id") == "integer",
        func.json_extract(packet, "$.chat_id") == chat_id,
        func.json_type(packet, "$.turn_id") == "integer",
        func.json_extract(packet, "$.turn_id") == turn_id,
        func.json_type(packet, "$.board_id") == ("null" if board_id is None else "integer"),
        func.json_extract(packet, "$.board_id").is_not_distinct_from(board_id),
    )
    # The session row precedes the best-effort startup event. A quiet CLI can
    # still be stopped when exactly one scoped session owns a live process.
    active = [
        row for row in candidates
        if backend_process_registered(
            project_id, row.route_backend, board_id=board_id,
            execution_id=row.id, execution_kind="development_session",
        )
    ]
    return active[0] if len(active) == 1 else None


def _scoped_development_runs(db, chat_id, scope):
    from sqlalchemy import and_, case, cast, func, or_, String
    from distr.core.db.workflow import AutoWorkflowRun

    query = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.chat_id == chat_id)
    if scope is None:
        return query.filter(False)
    project_id, ticket_id = scope
    data = case((func.json_valid(AutoWorkflowRun.run_data) == 1, AutoWorkflowRun.run_data), else_="{}")
    run_project = func.json_extract(data, "$.project_id")
    return query.filter(
        AutoWorkflowRun.ticket_id.is_not_distinct_from(ticket_id),
        or_(run_project.is_(None), and_(
            func.json_type(data, "$.project_id").in_(["integer", "text"]),
            cast(run_project, String) == str(project_id),
        )),
    )


def _client_reply_approval(db, run, request_id):
    from distr.core.db import DevApprovalRequest
    from distr.core.workflow.dev_approvals import args_hash

    if not isinstance(request_id, str) or not request_id:
        return None, {}
    approval = db.query(DevApprovalRequest).filter_by(
        request_id=request_id, tool="reply_delivery", chat_id=run.chat_id,
    ).one_or_none()
    if approval is None:
        return None, {}
    details = _json(approval.details_json)
    details.pop("delivery_outcome", None)
    context = details.get("workflow")
    if (isinstance(context, dict) and context.get("run_id") == run.id
            and context.get("workflow_id") == run.workflow_id and context.get("chat_id") == run.chat_id
            and context.get("turn_id") == approval.turn_id and details.get("ticket_id") == run.ticket_id
            and details.get("channel") == approval.action and args_hash(details) == approval.args_hash):
        return approval, details
    return None, {}


def development_client_reply_review(chat_id, run_id):
    """Read the currently selected run's exact pending approval."""
    from distr.core.db.kanban import KanbanTicket
    from distr.core.db.workflow import AutoWorkflowRun
    from distr.core.workflow.reply_channel import resolve_reply_target
    from distr.core.workflow.reply_delivery import _delivery_envelope, _validate_workflow_context

    unavailable = "The client reply review is no longer available. Check the current run."
    with _dh().get_session() as db:
        root = db.get(Chat, chat_id)
        if root is None or root.parent_id is not None:
            raise LookupError(unavailable)
        metadata = development_thread_metadata(root)
        if metadata.get("execution") or metadata.get("proactive_dispatch"):
            raise LookupError(unavailable)
        scope = _development_execution_scope(db, root, metadata)
        run = _scoped_development_runs(db, chat_id, scope).order_by(AutoWorkflowRun.id.desc()).first()
        if run is None or run.id != run_id or run.status != "completed":
            raise LookupError(unavailable)
        outcome = _json(run.run_data).get("reply_delivery")
        if not isinstance(outcome, dict) or outcome.get("pending_approval") is not True or outcome.get("telegram_flow_key"):
            raise LookupError(unavailable)
        approval, details = _client_reply_approval(db, run, outcome.get("approval_request_id"))
        if approval is None or approval.status != "pending" or approval.expires_at < utc_now_naive():
            raise LookupError(unavailable)
        try:
            envelope, body = details["delivery"], details["body"]
            if not isinstance(body, str) or not body.strip():
                raise ValueError(unavailable)
            _validate_workflow_context(db, details["workflow"], envelope, run.ticket_id)
            ticket = db.get(KanbanTicket, run.ticket_id)
            target = resolve_reply_target(ticket) if ticket is not None else None
            if (target is None or not target.can_send
                    or _delivery_envelope(db, ticket, target, envelope["subject"], envelope.get("resolved_target")) != envelope):
                raise ValueError(unavailable)
            prepared = envelope.get("resolved_target") or {}
            return {
                "run_id": run.id, "channel": details["channel"], "body": body,
                "from": prepared.get("from"), "to": prepared.get("to") or [envelope["recipient"]],
                "cc": prepared.get("cc") or [], "subject": envelope["subject"],
            }
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise LookupError(unavailable) from exc


def _client_reply_status(db, run, outcome):
    """Project the closing reply state without returning its body or destination."""
    if run.status != "completed" or not isinstance(outcome, dict):
        return None
    if outcome.get("delivery_key"):
        from distr.core.workflow.telegram_reply_receipts import run_status

        status = run_status(db, run, outcome["delivery_key"])
        if status:
            return status
    if outcome.get("delivered") is True:
        return "sent"
    if outcome.get("unconfirmed") is True:
        return "unconfirmed"
    if outcome.get("pending_approval") is True:
        flow_key = outcome.get("telegram_flow_key")
        if flow_key:
            from distr.core.initiative.outcome_flow import get_flow

            flow = get_flow(flow_key) if isinstance(flow_key, str) else None
            if not isinstance(flow, dict) or not isinstance(flow.get("status"), str):
                return "review_unavailable"
            context = flow.get("approval_context")
            if (flow.get("kind") != "reply" or flow.get("ticket_id") != run.ticket_id
                    or not isinstance(context, dict) or context.get("run_id") != run.id
                    or context.get("workflow_id") != run.workflow_id or context.get("chat_id") != run.chat_id):
                return "review_unavailable"
            if flow.get("delivery_key"):
                from distr.core.workflow.telegram_reply_receipts import run_status

                status = run_status(db, run, flow["delivery_key"])
                if status:
                    return status
            return {
                "awaiting_decision": "telegram_review", "confirming": "telegram_review",
                "checking": "telegram_review", "continuing": "telegram_review",
                "sending": "sending", "unconfirmed": "unconfirmed", "sent": "sent",
                "send_failed": "not_sent",
            }.get(flow.get("status"), "review_unavailable")
        approval, _ = _client_reply_approval(db, run, outcome.get("approval_request_id"))
        if approval is not None:
            from distr.core.workflow.dev_approvals import request_view

            status = request_view(approval, receipt_session=db)["status"]
            if status == "pending" and approval.expires_at < utc_now_naive():
                return "not_sent"
            return {
                "pending": "desktop_review", "sending": "sending", "sent": "sent",
                "unconfirmed": "unconfirmed", "rejected": "not_sent", "denied": "not_sent",
                "expired": "not_sent",
            }.get(status, "review_unavailable")
        return "review_unavailable"
    if outcome.get("approval_status") in {"denied", "expired"} or any(
        outcome.get(field) is True for field in ("preflight_failed", "scope_changed", "duplicate", "unsupported", "blocked")
    ):
        return "not_sent"
    return None


def _unresolved_queue_handoff(db, run, project_id):
    if run.status != "completed" or run.board_id is None or run.ticket_id is None:
        return None
    from distr.core.chat_turns import redact_text
    from distr.core.db.kanban import KanbanTicket
    from distr.core.db.orchestrator import OrchestratorEvent
    from distr.core.workflow.dispatcher import _queue_already_advanced

    event = db.query(OrchestratorEvent).filter_by(
        event_type="outcome_workflow_queue_held", status="held", workflow_id=run.workflow_id,
        run_id=run.id, board_id=run.board_id, project_id=project_id,
    ).order_by(OrchestratorEvent.id.desc()).first()
    if event is None or event.ticket_id is None:
        return None
    predecessor = db.get(KanbanTicket, run.ticket_id)
    if predecessor is None or predecessor.lane is None or predecessor.lane.board_id != run.board_id:
        return None
    if _queue_already_advanced(db, run.workflow_id, run.id):
        return None
    reason = redact_text(event.summary, limit=300).strip()
    return {"ticket_id": event.ticket_id, "reason": reason} if reason else None


def _workflow_step_receipts(db, run_id: int) -> list[dict[str, Any]]:
    """Run-scoped attempt history; definition-level step status is shared across runs."""
    from distr.core.db.workflow import AutoWorkflowStepResult
    from distr.core.chat_turns import redact_text

    rows = db.query(AutoWorkflowStepResult).filter(
        AutoWorkflowStepResult.run_id == int(run_id),
    ).order_by(AutoWorkflowStepResult.id.asc()).all()
    return [{
        "id": int(row.id), "step_id": int(row.step_id),
        "status": str(row.status or "pending"),
        "output": redact_text(row.agent_response or "", limit=1600),
        "created_at": row.created_at.isoformat() if row.created_at else None,
    } for row in rows]


def development_execution_state(chat_id: int) -> dict[str, Any]:
    terminal_reconciliation: dict[str, Any] | None = None
    workflow_execution: dict[str, Any] | None = None
    session_rejected = False
    with _dh().get_session() as db:
        root = db.get(Chat, int(chat_id))
        if root is None or root.parent_id is not None:
            raise LookupError("Development thread not found.")
        metadata = development_thread_metadata(root)
        execution = dict(metadata.get("execution") or {})
        saved_execution = dict(execution)
        turn_routes = dict(metadata.get("turn_routes") or {})
        result_turn_id = _execution_record_id(metadata.get("last_proactive_result_turn_id"))
        result_marker = {"last_proactive_result_turn_id": result_turn_id} if result_turn_id else {}
        scope = _development_execution_scope(db, root, metadata)
        if metadata.get("proactive_dispatch"):
            from distr.core.orchestrator_proactive import proactive_development_execution

            proactive = proactive_development_execution(db, root, scope, metadata["proactive_dispatch"])
            if proactive is None:
                proactive = {
                    "origin": "proactive_orchestrator", "direct": True, "status": "blocked", "can_stop": False,
                    "summary": "The previous approval no longer matches this thread. Review its outcome before continuing.",
                }
            return {**proactive, **result_marker, "turn_routes": turn_routes}
        if not execution:
            from distr.core.db.workflow import AutoWorkflowRun, AutoWorkflowStep, AutoWorkflowStepResult
            from distr.core.workflow.draft_launch import approved_workflow_stop_reason

            run = (
                _scoped_development_runs(db, int(chat_id), scope)
                .order_by(AutoWorkflowRun.id.desc())
                .first()
            )
            if run is not None:
                run_data = _json(run.run_data)
                from distr.core.workflow.checkpoint_gate import (
                    presented_checkpoint_status,
                    repair_run_checkpoint_waiting,
                )

                run_data = repair_run_checkpoint_waiting(run, run_data)
                presented_status = presented_checkpoint_status(run.status, run_data)
                step = db.get(AutoWorkflowStep, int(run.current_step_id)) if run.current_step_id else None
                result_packet = run_data.get("result_packet") if isinstance(run_data.get("result_packet"), dict) else {}
                audit = result_packet.get("audit") if isinstance(result_packet.get("audit"), dict) else {}
                route = run_data.get("execution_route") if isinstance(run_data.get("execution_route"), dict) else {}
                route_receipt = run_data.get("route_receipt") if isinstance(run_data.get("route_receipt"), dict) else {}
                if not route_receipt and route:
                    selected = {
                        "backend": route.get("backend"),
                        "provider": route.get("model_provider") or route.get("provider"),
                        "model": route.get("model"),
                        "reasoning_effort": route.get("codex_reasoning_effort") or route.get("reasoning_effort"),
                        "service_tier": route.get("codex_service_tier") or route.get("service_tier") or route.get("tier"),
                    }
                    route_receipt = {"selected": {key: value for key, value in selected.items() if value not in (None, "")}}
                workflow_execution = {
                    "id": int(run.id),
                    "chat_id": int(chat_id),
                    "step_results": _workflow_step_receipts(db, run.id),
                    "direct": False,
                    "workflow_id": int(run.workflow_id),
                    "status": presented_status or str(run.status or "queued"),
                    "current_step_id": int(run.current_step_id) if run.current_step_id else None,
                    "current_step_name": str(step.name or "") if step is not None else "",
                    "started_at": run.started_at.isoformat() if run.started_at else None,
                    "completed_at": run.completed_at.isoformat() if run.completed_at else None,
                    "waiting_kind": str(run_data.get("waiting_kind") or ""),
                    "last_checkpoint_gate": str(run_data.get("last_checkpoint_gate") or ""),
                    "pending_first_step_id": run_data.get("pending_first_step_id"),
                    "pending_next_step_id": run_data.get("pending_next_step_id"),
                    "approval_decision": run_data.get("approval_decision") or None,
                    "summary": approved_workflow_stop_reason(run.status, run_data) or str(result_packet.get("summary") or ""),
                    "verification": audit,
                    "output_packet": result_packet,
                    "execution_mode_decision": run_data.get("execution_mode_decision") or {},
                    "route_receipt": route_receipt,
                    "receipt_verification": run_data.get("receipt_verification") or {},
                    "action_receipts": (
                        __import__("distr.core.receipts", fromlist=["get_run_receipts"]).get_run_receipts(
                            run_id=run.id, db=db
                        )
                        if run.id
                        else []
                    ),
                    "receipt_footer": (
                        __import__("distr.core.receipts", fromlist=["get_run_receipt_footer"]).get_run_receipt_footer(
                            run_id=run.id, db=db
                        )
                        if run.id
                        else ""
                    ),
                }
                if run.completed_at is not None:
                    from distr.core.chat_turns import redact_text

                    latest = db.query(AutoWorkflowStepResult).filter(
                        AutoWorkflowStepResult.run_id == run.id,
                        AutoWorkflowStepResult.agent_response.isnot(None),
                        AutoWorkflowStepResult.agent_response != "",
                    ).order_by(AutoWorkflowStepResult.id.desc()).first()
                    if latest:
                        workflow_execution["latest_step_output"] = {
                            "step_id": int(latest.step_id),
                            "text": redact_text(latest.agent_response, limit=1600),
                        }
                if presented_status == "waiting" and run.completed_at is None:
                    from distr.core.chat_turns import redact_text
                    from distr.core.workflow.run_briefing import saved_review_prompt

                    approval = run_data.get("pending_route_approval")
                    approval = approval if isinstance(approval, dict) else {}
                    model = approval.get("name") or approval.get("model")
                    question = run_data.get("waiting_prompt") or saved_review_prompt(run_data)
                    if run_data.get('waiting_kind') == 'restart_recovery':
                        from distr.core.workflow.dispatcher import restart_owner_block_reason

                        if scope_reason := restart_owner_block_reason(db, run, run_data):
                            question = scope_reason
                            workflow_execution['can_stop'] = False
                    if run_data.get("waiting_kind") == "provider_preflight" and model:
                        question = f"Use {model} for this step and continue the workflow."
                    workflow_execution["waiting_prompt"] = redact_text(question or "", limit=12000)
                client_reply_status = _client_reply_status(db, run, run_data.get("reply_delivery"))
                if client_reply_status:
                    workflow_execution["client_reply_status"] = client_reply_status
                queue_hold = _unresolved_queue_handoff(db, run, root.project_id)
                if queue_hold:
                    workflow_execution["queue_handoff_hold"] = queue_hold
                if (run.status == "failed" and run_data.get("source_type") == "workflow_queue"
                        and run_data.get("queue_scope_changed") is True):
                    from distr.core.chat_turns import redact_text

                    warning = redact_text(run_data.get("terminal_warning"), limit=300).strip()
                    if warning:
                        workflow_execution["queue_scope_stop"] = warning
                elif run.status == "failed" and run_data.get("source_type") == "workflow_queue":
                    from distr.core.chat_turns import redact_text

                    failure = run_data.get("ide_reported_failure")
                    if isinstance(failure, dict) and failure.get("step_id") == run.current_step_id:
                        report = redact_text(failure.get("output"), limit=300).strip()
                        workflow_execution["queue_ide_failure"] = report or "The IDE reported a failure."
        if result_turn_id and workflow_execution is None:
            from distr.core.orchestrator_proactive import proactive_waiting_review_state

            review = proactive_waiting_review_state(db, root, scope, result_turn_id)
            if review is not None:
                return {**review, **result_marker, "turn_routes": turn_routes}
        persisted_status = str(execution.get("status") or "").lower()
        if execution.get("execution_session_id") is None:
            row = _unreported_cli_session(db, scope, root.id, execution)
            if row is not None:
                execution["execution_session_id"] = row.id
        else:
            from distr.core.db.kanban import ProjectExecutionSession

            session_id = _execution_record_id(execution["execution_session_id"])
            row = db.get(ProjectExecutionSession, session_id) if session_id is not None else None
        if execution.get("execution_session_id") is not None:
            if not _session_matches_development(row, scope, chat_id=root.id, turn_id=execution.get("turn_id")):
                session_rejected = True
            elif (execution.get("status") != "cancelled" and not execution.get("interrupted")
                  and not execution.get("result_held")
                  and _dh()._direct_record_owns_scope(db, root, metadata, execution)):
                row_status = str(row.status or "").lower()
                interrupted = row_status == "interrupted"
                if interrupted:
                    row_status = "failed"
                # Provider completion precedes saving the reply and completing
                # the chat turn. Only the owning finalizer can publish success.
                finalizing = row_status == "completed" and persisted_status in ACTIVE_EXECUTION_STATUSES
                if row.route_type == "native_turn" and row_status == "queued" and persisted_status == "running":
                    row_status = "running"
                execution.update(
                    {
                        "status": persisted_status if row_status == "completed" and persisted_status else row_status or execution.get("status") or "queued",
                        "backend_id": row.route_backend or execution.get("backend_id") or "",
                        "model": row.selected_model or execution.get("model") or "auto",
                        "started_at": row.started_at.isoformat() if row.started_at else execution.get("started_at"),
                        "completed_at": None if finalizing else row.completed_at.isoformat() if row.completed_at else execution.get("completed_at"),
                        "error": row.error or execution.get("error") or "",
                    }
                )
                output = _json(row.output_packet)
                if output:
                    execution["output_packet"] = output
                if interrupted or (row_status in {"failed", "cancelled"} and row_status != persisted_status):
                    if interrupted:
                        execution["interrupted"] = True
                    terminal_reconciliation = {
                        "status": row_status,
                        "interrupted": interrupted,
                        "backend_id": row.route_backend or execution.get("backend_id") or "",
                        "model": row.selected_model or execution.get("model") or "auto",
                        "completed_at": row.completed_at.isoformat() if row.completed_at else None,
                        "error": row.error or execution.get("error") or "",
                        "activity_status": row_status,
                    }
            if (not session_rejected and execution.get("runtime_id") == "cli_harness"
                    and row.origin == "development" and row.route_type == "project_cli"):
                packet = _json(row.input_packet)
                turn_id = _execution_record_id(execution.get("turn_id"))
                if (turn_id is not None and _execution_record_id(packet.get("turn_id")) == turn_id
                        and _execution_record_id(packet.get("chat_id")) == root.id):
                    from distr.core.project_cli_backends.registry import backend_process_registered

                    board_id = _execution_record_id(packet.get("board_id"))
                    execution["cli_stop_available"] = backend_process_registered(
                        row.project_id, row.route_backend, board_id=board_id,
                        execution_id=row.id, execution_kind="development_session",
                    )
                    execution["project_id"] = row.project_id
                    execution["board_id"] = board_id
    if workflow_execution is not None:
        workflow_execution["turn_routes"] = turn_routes
        return {**workflow_execution, **result_marker}
    if terminal_reconciliation is not None:
        _dh()._update_execution(
            int(chat_id),
            job_id=str(execution.get("job_id") or "") or None,
            reconcile_from=(scope, saved_execution),
            **terminal_reconciliation,
        )
    followup_start = execution.get("followup_start")
    if isinstance(followup_start, dict) and followup_start.get("process") != _FOLLOWUP_STARTUP_PROCESS:
        message = "Decisions restarted before the follow-up reached the worker."
        execution = _dh()._update_execution(
            int(chat_id), job_id=execution.get("job_id"), reconcile_from=(scope, saved_execution),
            scope_lost=True, status="failed", completed_at=utc_now_naive().isoformat(),
            activity_status="failed", summary=message, error=message,
        )
    if (
        execution.get("runtime_id") == "native"
        and str(execution.get("status") or "").lower() in ACTIVE_EXECUTION_STATUSES
    ):
        from distr.core.turn_runtime import active_turn_registered

        started_at = str(execution.get("started_at") or "")
        try:
            stale_for = (utc_now_naive() - datetime.fromisoformat(started_at)).total_seconds()
        except (TypeError, ValueError):
            stale_for = 0
        job_key = f"{chat_id}:{execution.get('job_id') or started_at}"
        unregistered = stale_for >= 30 and not active_turn_registered(int(chat_id))
        if not unregistered:
            _NATIVE_STALE_SEEN.pop(job_key, None)
        else:
            first_seen = _NATIVE_STALE_SEEN.setdefault(job_key, time.monotonic())
            try:
                started_here = datetime.fromisoformat(started_at) >= _PROCESS_STARTED_AT
            except (TypeError, ValueError):
                started_here = False
            if started_here and time.monotonic() - first_seen < _NATIVE_STALE_GRACE_SECONDS:
                # Same process: give the finished turn time to save its result.
                unregistered = False
        if unregistered:
            _NATIVE_STALE_SEEN.pop(job_key, None)
            interrupted_message = _interrupted_turn_message(execution.get("activity"), restarted=not started_here)
            execution = _dh()._update_execution(
                int(chat_id),
                job_id=str(execution.get("job_id") or "") or None,
                reconcile_from=(scope, saved_execution),
                status="failed",
                interrupted=True,
                completed_at=utc_now_naive().isoformat(),
                activity_status="failed",
                summary=interrupted_message,
                error=interrupted_message,
            )
    if session_rejected:
        execution.pop("execution_session_id", None)
    execution["direct"] = True
    execution["id"] = execution.get("execution_session_id") or execution.get("job_id")
    execution["turn_routes"] = turn_routes
    execution.pop("followup_start", None)
    return {**execution, **result_marker}


def _interrupted_turn_message(activity: Any, *, restarted: bool = True) -> str:
    """Say why a native turn stopped, using its last recorded activity, plus the next step.

    The generic "interrupted when DecisionsAI stopped" hid the real cause (for
    example the step limit) that was already sitting in ``activity``.
    """
    last = re.sub(r"\s+", " ", str(activity or "")).strip()
    limit = re.search(r"(\d+)-(?:iteration|step) (?:safety )?limit", last)
    if limit:
        return (
            f"Stopped at the {limit.group(1)}-step limit before finishing. "
            "Say continue and it will pick up from what it has already done."
        )
    if not restarted:
        tail = f" Last thing it reported: {last[:219]}" if last else ""
        return f"This turn stopped without saving its result.{tail} Say continue to pick it up again."
    if not last:
        return "DecisionsAI restarted while this turn was running. Say continue to pick it up again."
    if len(last) > 220:
        last = last[:219].rsplit(" ", 1)[0] + "…"
    return (
        "DecisionsAI restarted before this turn saved its result. "
        f"Last thing it reported: {last} Say continue to pick it up again."
    )


def development_execution_active(chat_id: int) -> bool:
    try:
        return str(_dh().development_execution_state(chat_id).get("status") or "").lower() in ACTIVE_EXECUTION_STATUSES
    except LookupError:
        return False


def _organized_work_folder(name: str) -> Path:
    # Unlinked automation/development work must not create folders in the
    # user's development tree. Keep Decisions-owned scratch work isolated in
    # its own storage area instead.
    root = Path.home() / ".decisions" / "work"
    slug = re.sub(r"[^a-z0-9]+", "-", str(name or "development").strip().lower()).strip("-")
    folder = root / (slug[:80] or "development")
    folder.mkdir(parents=True, exist_ok=True)
    return folder.resolve()


