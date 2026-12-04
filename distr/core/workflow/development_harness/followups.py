"""Development harness module: followups."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
import hashlib
import json
import logging
import mimetypes
import os
from pathlib import Path
import re
import subprocess
import threading
import time
from types import SimpleNamespace
from typing import Any
import uuid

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
from .git_changes import (
    _DIFF_HUNK_RE,
    _RUN_CONTINUITY_PARAGRAPH,
    _audit_only_request,
    _file_fingerprint,
    _git_dirty_fingerprints,
    _git_head,
    _git_project_root,
    _git_status_snapshot,
    _git_untracked_fingerprints,
    _output_justifies_noop,
    _prompt_expects_project_change,
    _structured_diff_files,
    _turn_change_manifest,
    _turn_outcome,
    development_change_review,
    undo_development_changes,
)
from .state import (
    DevelopmentExecutionBusy,
    DevelopmentScopeChanged,
    TURN_ROUTE_LIMIT,
    _client_reply_approval,
    _client_reply_status,
    _development_execution_scope,
    _execution_record_id,
    _interrupted_turn_message,
    _json,
    _notify,
    _organized_work_folder,
    _remember_turn_route,
    _scoped_development_runs,
    _session_matches_development,
    _turn_route_entry,
    _unreported_cli_session,
    _unresolved_queue_handoff,
    _update_execution,
    development_client_reply_review,
    development_execution_active,
    development_execution_state,
    record_turn_route,
    require_direct_execution_available,
)
from .routing_and_context import (
    _DIRECT_RESULT_HELD,
    _DIRECT_SCOPE_CHANGED,
    _agent_instruction,
    _direct_job_can_start,
    _direct_record_owns_scope,
    _direct_scope_board,
    _linked_ticket_attachments,
    _metadata_with_runtime_identity,
    _project_and_scope,
    _require_direct_dispatch_scope,
    _route,
    _route_receipt,
    _runtime_identity_text,
    _safe_turn_attachments,
    _ticket_file_extracted_text,
    _ticket_lane_scope_line,
    _write_response,
)

def _queue_head(db, root: Chat):
    from distr.core.workflow.development_control import _ordered_pending_commands

    return _ordered_pending_commands(db, root).first()


def _accept_proactive_followup(db, root, development, followup) -> int:
    from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
    from distr.core.workflow.development_threads import _scope_execution_active

    ticket = db.get(KanbanTicket, followup["ticket_id"])
    lane = db.get(KanbanLane, ticket.lane_id) if ticket else None
    board = db.get(KanbanBoard, lane.board_id) if lane else None
    if ticket is None or board is None:
        raise DevelopmentExecutionBusy("The approved ticket is no longer available. Its follow-up remains queued.")
    project = ticket.linked_project_id if ticket.linked_project_id is not None else board.default_project_id
    linked_project = db.get(Project, project) if project is not None else None
    if (root.is_archived or root.project_id != followup["project_id"] or project != root.project_id
            or linked_project is None or linked_project.deleted_at is not None
            or board.archived or board.id != followup["board_id"]
            or ticket.source_chat_id != root.id or ticket.linked_workflow_id is not None
            or development.get("ticket_id") != ticket.id):
        raise DevelopmentExecutionBusy("The approved ticket changed scope. Its follow-up remains queued.")
    if _scope_execution_active(db, root, development):
        raise DevelopmentExecutionBusy("The thread already has active work. Its follow-up remains queued.")
    previous = db.query(Chat).filter(
        Chat.parent_id == root.id, Chat.input.isnot(None), Chat.input != "",
    ).order_by(Chat.id.desc()).first()
    command = _queue_head(db, root)
    if (previous is None or previous.id != followup["turn_id"] or not previous.response
            or command is None or command.id != followup["command_id"] or command.status != "queued"
            or command.command_type != "followup" or command.workflow_id is not None or command.run_id is not None
            or command.modified_at != followup["modified_at"] or command.created_at > previous.modified_date
            or command.modified_at > previous.modified_date):
        raise DevelopmentExecutionBusy("The follow-up or its preceding turn changed. The follow-up remains queued.")
    _require_saved_followup_scope(command, root)
    command.status = "dispatching"
    command.result_summary = "Starting after the approved work completed."
    return command.id


def _require_saved_followup_scope(command, root) -> None:
    from distr.core.workflow.development_control import command_scope_status

    status = command_scope_status(command, root)
    if status == "earlier":
        raise DevelopmentExecutionBusy("The queued item belongs to an earlier project or board. It remains queued.")
    if status == "unknown":
        raise DevelopmentExecutionBusy("The queued item's original project could not be verified. Queue it again from the intended thread.")


def _accept_next_followup(db, root, development, followup) -> int:
    from distr.core.workflow.development_threads import _scope_execution_active

    command = _queue_head(db, root)
    if (command is None or command.id != followup["command_id"] or command.status != "queued"
            or command.command_type != "followup" or command.workflow_id is not None or command.run_id is not None
            or command.modified_at.isoformat() != followup["modified_at"]):
        raise DevelopmentExecutionBusy("The next queued item changed. Refresh the queue.")
    project = db.get(Project, root.project_id) if root.project_id is not None else None
    if root.is_archived or (root.project_id is not None and (project is None or project.deleted_at is not None)):
        raise DevelopmentExecutionBusy("This thread is unavailable for execution. The item remains queued.")
    _require_saved_followup_scope(command, root)
    execution = development.get("execution") or {}
    completion = followup.get("after_completion")
    if completion is not None:
        if (execution.get("followup_completion_pending") != completion
                or not _completed_followup_matches(db, root, execution, completion)
                or not _direct_record_owns_scope(db, root, development, execution)
                or _json(command.metadata_json).get("review_after_startup_failure")):
            raise DevelopmentExecutionBusy("The completed turn or follow-up changed. The item remains queued.")
    scope_metadata = development
    if execution.get("status") == "waiting" and execution.get("completed_at"):
        scope_metadata = {**development, "execution": {**execution, "status": "completed"}}
    if _scope_execution_active(db, root, scope_metadata):
        raise DevelopmentExecutionBusy("The thread already has active work. The item remains queued.")
    command.status = "dispatching"
    command.result_summary = "Starting in this Development thread."
    return command.id


def _completed_followup_matches(db, root, execution, completion) -> bool:
    """A saved handoff belongs to the last user turn and its exact execution."""
    if (execution.get("status") not in {"completed", "completed_noop"}
            or not completion.get("job_id") or completion["job_id"] != execution.get("job_id")
            or type(completion.get("turn_id")) is not int or completion["turn_id"] != execution.get("turn_id")
            or completion.get("scope") != list(development_scope_identity(
                root.project_id, development_thread_metadata(root), chat_id=root.id))):
        return False
    later = db.query(Chat.id, Chat.params, Chat.response).filter(
        Chat.parent_id == root.id, Chat.input.isnot(None), Chat.input != "", Chat.id >= completion["turn_id"],
    ).order_by(Chat.id).all()
    if not later or later[0].id != completion["turn_id"]:
        return False
    # The queued follow-up's own prompt may already be in the transcript (an Incoming
    # follow-up recorded it while this turn ran). It is the queue head, not newer work.
    placeholders = {row.id for row in later[1:] if not row.response and (
        _chat_params(row.params).get("development_turn") or {}).get("queued_command_id") == completion.get("command_id")}
    active = _chat_params(root.params).get("active_turn_chat_row_id")
    return len(placeholders) == len(later) - 1 and active in (None, completion["turn_id"], *placeholders)


def _settle_followup_start(db, root, execution, *, started):
    from distr.core.db.workflow import DevelopmentCommand

    claim = execution.get("followup_start")
    if not isinstance(claim, dict):
        return
    command = db.get(DevelopmentCommand, claim.get("command_id")) if claim.get("command_id") else None
    manual_token = claim.get("manual_token")
    if manual_token:
        from distr.core.workflow.queued_submissions import _manual_start_matches, _release_manual_start, _require_manual_source

        matches = _manual_start_matches(command, root, manual_token)
    else:
        matches = bool(command and command.chat_id == root.id and command.command_type == "followup"
                       and command.status == "dispatching")
    if not matches:
        if started:
            raise DevelopmentExecutionBusy("The follow-up changed before it reached the worker.")
        execution.pop("followup_start", None)
        return
    if started:
        if manual_token:
            metadata = _json(command.metadata_json)
            _require_manual_source(db, command, metadata.pop("manual_start"))
            command.metadata_json = json.dumps(metadata, ensure_ascii=False)
        command.status = "delivered"
        command.delivered_at = utc_now_naive()
        command.result_summary = "Handed to the Development runtime."
    else:
        if manual_token:
            _release_manual_start(command)
        else:
            command.status = "queued"
            command.delivered_at = None
            command.result_summary = "Startup stopped. The follow-up remains queued for review."
            command.metadata_json = json.dumps({**_json(command.metadata_json), "review_after_startup_failure": True})
        turn = db.get(Chat, execution.get("turn_id")) if execution.get("turn_id") else None
        if turn is not None and turn.parent_id == root.id and not turn.response:
            turn.response = execution.get("error") or execution.get("summary") or command.result_summary
            turn.modified_date = utc_now_naive()
    execution.pop("followup_start", None)


def _start_next_queued_instruction(chat_id: int, *, after_proactive: dict | None = None, _session_provider=None) -> None:
    from distr.core.db.workflow import DevelopmentCommand

    with (_session_provider or get_session)() as db:
        if db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        root = db.get(Chat, int(chat_id))
        if root is None:
            return
        command = _queue_head(db, root)
        if command is None or command.status != 'queued':
            return
        if after_proactive is not None and (
            command.command_type != "followup" or command.workflow_id is not None or command.run_id is not None
        ):
            return
        command_id = command.id
        content = str(command.content or "").strip()
        if not content:
            return
        command_metadata = _json(command.metadata_json)
        if command_metadata.get("review_after_startup_failure") is True:
            return
        direct_followup = (
            after_proactive is None and command.command_type == "followup"
            and command.workflow_id is None and command.run_id is None
        )
        source = command.source
        revision = command.modified_at.isoformat()
        if after_proactive is not None:
            after_proactive = {**after_proactive, "command_id": command_id, "modified_at": command.modified_at}
        elif not direct_followup:
            if not db.query(DevelopmentCommand).filter_by(id=command.id, status='queued').update(
                {'status': 'dispatching'}, synchronize_session=False,
            ):
                return
            db.commit()
    if direct_followup:
        from distr.core.workflow.queued_submissions import start_next_followup

        try:
            start_next_followup(chat_id, command_id, revision)
        except (ValueError, LookupError):
            logger.info("Follow-up %s remains queued for thread %s", command_id, chat_id)
        return
    skill_ids = command_metadata.get("skill_ids")
    composer = command_metadata.get("composer")
    options = {
        "attachments": command_metadata.get("attachments") or [],
        "skill_ids": skill_ids if isinstance(skill_ids, list) else [],
        "use_playwright": isinstance(composer, dict) and bool(composer.get("use_playwright")),
        "dispatch_async": True,
    }
    if after_proactive is not None:
        from distr.core.workflow.queued_submissions import submission_metadata

        options["attachments"] = submission_metadata(chat_id, command_metadata)["attachments"]
        _dh().dispatch_development_prompt(int(chat_id), content, save_prompt=True, queued_followup=after_proactive, **options)
        return
    try:
        from distr.core.workflow.queued_submissions import record_submission_message
        record_submission_message(int(chat_id), command_id, content)
        _dh().dispatch_development_prompt(int(chat_id), content, **options)
    except Exception:
        with _dh().get_session() as db:
            row = db.get(DevelopmentCommand, command_id)
            row.status = 'queued'
            db.commit()
        raise
    with _dh().get_session() as db:
        row = db.get(DevelopmentCommand, command_id)
        row.status = 'delivered'
        row.delivered_at = utc_now_naive()
        row.result_summary = 'Started after the previous agent turn completed.'
        db.commit()


