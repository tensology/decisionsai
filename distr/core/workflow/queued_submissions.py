"""Editable queued submissions and their explicitly attached files."""
import json
import logging
import time
from uuid import uuid4
from pathlib import Path
from typing import Any

from distr.core.chat_turns import redact_text
from distr.core.db import Chat
from distr.core.db.projects import Project
from distr.core.db.workflow import AutoWorkflowRun, DevelopmentCommand
from distr.core.db.time import utc_now_naive

logger = logging.getLogger(__name__)


def submission_metadata(chat_id, metadata):
    from . import development_control as control
    from .development_harness import _safe_turn_attachments
    raw_metadata = dict(metadata or {})
    result = control.redact_metadata({key: value for key, value in raw_metadata.items() if key not in {'composer', 'attachments'}})
    with control.get_session() as db:
        chat = control._require_development_root(db, chat_id)
        project = db.get(Project, chat.project_id) if chat.project_id else None
        folder = project.folder_location if project else ''
    raw_files = raw_metadata.get('attachments') or []
    files = _safe_turn_attachments(raw_files, project_folder=folder or '')
    if len(files) != len(raw_files):
        raise ValueError('An attached file is missing or outside this project. Reattach it before submitting.')
    result['attachments'] = files
    draft = raw_metadata.get('composer')
    if isinstance(draft, dict):
        items = []
        for raw in (draft.get('attachments') or [])[:80]:
            if not isinstance(raw, dict):
                continue
            item = {key: raw[key] for key in ('kind', 'key', 'label', 'reference', 'mime_type', 'size', 'source', 'sourceLabel', 'skill_id', 'suppress_prompt_context', 'hidden_chip') if key in raw}
            item['text'] = redact_text(raw.get('text') or '', limit=48000, preserve_paths=True)
            if raw.get('transcript'):
                item['transcript'] = redact_text(raw['transcript'], limit=48000, preserve_paths=True)
            if item.get('kind') == 'file' and not any(row['path'] == str(Path(str(item.get('reference') or '')).expanduser().resolve()) for row in files):
                raise ValueError('The composer file does not match an attached file.')
            items.append(item)
        result['composer'] = {'text': redact_text(draft.get('text') or '', limit=48000, preserve_paths=True),
                              'attachments': items, 'use_playwright': bool(draft.get('use_playwright'))}
    return result


def command_file(command_id, index):
    from . import development_control as control
    command = control.list_commands_for_id(command_id)
    if not command:
        raise FileNotFoundError('Queued item not found.')
    metadata = submission_metadata(command['chat_id'], command['metadata'])
    files = metadata['attachments']
    if index < 0 or index >= len(files):
        raise FileNotFoundError('Attachment not found.')
    return files[index]


def record_submission_message(chat_id, command_id, content):
    """A retry starts the same queued turn without duplicating its user message."""
    from . import development_control as control
    from distr.core.chat import ChatService
    with control.get_session() as db:
        messages = db.query(Chat).filter(Chat.parent_id == chat_id).all()
        if any(control._json(row.params, {}).get('development_turn', {}).get('queued_command_id') == command_id for row in messages):
            return
    ChatService.add_user_message(chat_id, content, metadata={'queued_command_id': command_id})


def _start_workflow_followup(chat_id: int, command_id: int, revision: str, *, workflow_id: int,
                             content: str, metadata: dict, project_id: int | None,
                             ticket_id: Any, route_assessment: dict | None = None) -> dict:
    """Start one queued instruction as the thread's next workflow run."""
    from . import development_control as control

    from distr.core.workflow.relaunch_guard import relaunch_decision

    relaunch = relaunch_decision(int(chat_id), int(workflow_id), content)
    if not relaunch.get("allow", True):
        notice = str(relaunch.get("notice") or "This workflow needs review before it can run again.")
        with control.get_session() as db:
            row = db.get(DevelopmentCommand, command_id)
            if row is not None and row.status == "queued":
                row.status = "failed"
                row.result_summary = notice[:500]
                db.commit()
        raise ValueError(notice)
    run_metadata = dict(relaunch.get("inherit") or {})
    if metadata.get("skill_ids"):
        run_metadata["skill_ids"] = metadata["skill_ids"]
    if isinstance(metadata.get("work_item"), dict):
        run_metadata["work_item_command_id"] = int(command_id)
        if metadata.get("work_item_chunk_id"):
            run_metadata["work_item_chunk_id"] = metadata["work_item_chunk_id"]
        if isinstance(metadata["work_item"].get("trust_contract"), dict):
            run_metadata["trust_contract"] = metadata["work_item"]["trust_contract"]
    if isinstance(route_assessment, dict) and route_assessment:
        run_metadata["routing_assessment"] = route_assessment
    if relaunch.get("previous_run_id"):
        run_metadata["resumed_from_run_id"] = relaunch["previous_run_id"]
    with control.get_session() as db:
        row = db.get(DevelopmentCommand, command_id)
        if row is None or row.status != "queued" or row.modified_at.isoformat() != revision:
            raise ValueError("The queued item changed. Refresh the queue.")
        row.status = "dispatching"
        db.commit()
    try:
        from distr.core.workflow.work_dispatch import dispatch_work_item

        execution = dispatch_work_item(
            workflow_id=int(workflow_id),
            chat_id=int(chat_id),
            context=content,
            project_id=project_id,
            ticket_id=int(ticket_id) if ticket_id is not None else None,
            source_type="orchestrator",
            run_metadata=run_metadata,
            dispatch_async=True,
            save_prompt=True,
        )
        if not isinstance(execution, dict) or execution.get("error"):
            raise ValueError(str((execution or {}).get("error") or "The workflow could not be started."))
    except Exception:
        with control.get_session() as db:
            row = db.get(DevelopmentCommand, command_id)
            if row is not None and row.status == "dispatching":
                row.status = "queued"
                db.commit()
        raise
    turn_id = execution.get("turn_id")
    run_id = execution.get("run_id")
    wait_seconds = None
    command_source = ""
    with control.get_session() as db:
        row = db.get(DevelopmentCommand, command_id)
        if row is not None:
            row.status = "delivered"
            row.delivered_at = utc_now_naive()
            row.run_id = int(run_id) if str(run_id or "").isdigit() else None
            row.result_summary = "Handed to the workflow runner."
            try:
                from .queue_metrics import seconds_since

                wait_seconds = seconds_since(row.created_at.isoformat() if row.created_at else "")
            except Exception:
                wait_seconds = None
            command_source = str(row.source or "")
            db.commit()
    try:
        from .queue_metrics import record_event

        record_event(
            "queue_started",
            command_id=int(command_id),
            thread_id=int(chat_id),
            source=command_source,
            parallel=False,
            workflow=True,
            wait_seconds=wait_seconds,
        )
    except Exception:
        pass
    return {"chat_id": int(chat_id), "command_id": command_id, "turn_id": turn_id,
            "run_id": run_id, "started": True}


def start_next_followup(chat_id: int, command_id: int, revision: str, *, after_completion=None) -> dict:
    """Start the queue head only when the Development thread can accept a new turn."""
    from . import development_control as control
    from . import development_harness as harness

    with control.get_session() as db:
        root = control._require_development_root(db, chat_id)
        command = db.get(DevelopmentCommand, command_id)
        if command is None or command.chat_id != chat_id or command.command_type != "followup":
            raise LookupError("Queued follow-up not found.")
        if command.status == "delivered":
            target = control._json(command.metadata_json, {}).get("started_chat_id") or chat_id
            return {"chat_id": target, "command_id": command_id, "already_started": True}
        if command.status == "dispatching":
            execution = control._json(root.params, {}).get("development", {}).get("execution") or {}
            claim = execution.get("followup_start")
            if isinstance(claim, dict) and claim.get("command_id") == command_id:
                return {"chat_id": chat_id, "command_id": command_id, "turn_id": execution.get("turn_id"), "starting": True}
        if command.status != "queued" or command.modified_at.isoformat() != revision:
            raise ValueError("The queued item changed. Refresh the queue.")
        harness._require_saved_followup_scope(command, root)
        head = control._ordered_pending_commands(db, root).first()
        if head is None or head.id != command.id:
            raise ValueError("The next queued item changed. Refresh the queue.")
        development = control._json(root.params, {}).get("development") or {}
        if (development.get("proactive_dispatch")
                or str(root.autonomy_level or "").lower() == "approval"):
            raise ValueError("This thread needs the desktop workflow or approval controls. The item remains queued.")
        workflow_id = int(development.get("workflow_id") or 0) or None
        if workflow_id is not None:
            from sqlalchemy import func
            from distr.core.db.workflow import AutoWorkflowRun

            active_statuses = ("initializing", "queued", "running", "waiting", "paused")
            active = db.query(AutoWorkflowRun.id).filter(
                AutoWorkflowRun.chat_id == int(chat_id),
                func.lower(AutoWorkflowRun.status).in_(active_statuses),
            ).first()
            if active is not None:
                raise harness.DevelopmentExecutionBusy(
                    "A workflow run is already active in this Development thread. The item remains queued."
                )
        content, metadata = command.content, control._json(command.metadata_json, {})
        project_id = int(root.project_id) if root.project_id is not None else None
        ticket_id = development.get("ticket_id")
        command_created_at = command.created_at.isoformat() if command.created_at else ""
        command_source = str(command.source or "")
    if metadata.get("retry_new_thread") is True:
        if after_completion is not None:
            raise ValueError("This follow-up needs a new thread. It remains queued for review.")
        return {"command_id": command_id, **run_submission(command_id, new_thread=True, revision=revision)}
    metadata = submission_metadata(chat_id, metadata)
    work_item_meta = metadata.get("work_item") if isinstance(metadata.get("work_item"), dict) else None
    if work_item_meta is not None:
        try:
            from .queue_metrics import record_event
            from .readiness import (
                attach_readiness,
                evaluate_readiness,
                readiness_gate_enabled,
                save_pending_clarification,
            )

            existing_readiness = work_item_meta.get("readiness") if isinstance(work_item_meta.get("readiness"), dict) else {}
            if readiness_gate_enabled() and not existing_readiness.get("evaluated"):
                decision = evaluate_readiness(work_item_meta)
                attach_readiness(work_item_meta, decision)
                if decision.get("action") != "dispatch":
                    question = str(decision.get("question") or "What specifically should I change, and what result should I verify?")
                    save_pending_clarification(int(chat_id), request=str(work_item_meta.get("goal") or content), question=question)
                    try:
                        record_event(
                            "clarification_asked",
                            thread_id=int(chat_id),
                            reason="queued_readiness",
                            missing=list(decision.get("missing") or []),
                            work_item_id=work_item_meta.get("id"),
                        )
                    except Exception:
                        pass
                    with control.get_session() as db:
                        row = db.get(DevelopmentCommand, command_id)
                        if row is not None and row.status == "queued":
                            row.status = "failed"
                            row.result_summary = f"Clarification needed: {question}"
                            db.commit()
                    return {
                        "chat_id": chat_id,
                        "command_id": command_id,
                        "started": False,
                        "queued": False,
                        "status": "clarification_needed",
                        "readiness": decision,
                        "message": question,
                    }
            elif existing_readiness.get("evaluated"):
                work_item_meta["readiness"] = existing_readiness
        except Exception:
            pass
    if isinstance(work_item_meta, dict):
        try:
            from distr.core.trust.gate import PolicyDenied
            from distr.core.workflow.canonical_execution import authorize_work_item

            authorize_work_item(
                work_item_meta,
                action="start_work_item",
                entry_point="queued_submissions.start_next_followup",
            )
        except PolicyDenied as exc:
            with control.get_session() as db:
                row = db.get(DevelopmentCommand, command_id)
                if row is not None and row.status == "queued":
                    row.status = "failed"
                    row.result_summary = str(exc)[:500]
                    db.commit()
            return {
                "chat_id": chat_id,
                "command_id": command_id,
                "started": False,
                "queued": False,
                "status": "blocked",
                "error": str(exc),
                "policy": exc.decision,
            }
    route_assessment = None
    chunk_meta = None
    if isinstance(metadata.get("work_item"), dict) and metadata.get("work_item_chunk_id"):
        try:
            from .chunk_routing import chunk_route_assessment
            from .chunk_scheduler import find_chunk

            chunk_meta = find_chunk(metadata["work_item"], metadata["work_item_chunk_id"])
            if chunk_meta is not None:
                route_assessment = chunk_route_assessment(metadata["work_item"], chunk_meta)
        except Exception:
            route_assessment = None
    if workflow_id is not None:
        return _start_workflow_followup(
            chat_id, command_id, revision, workflow_id=workflow_id, content=content,
            metadata=metadata, project_id=project_id, ticket_id=ticket_id,
            route_assessment=route_assessment,
        )
    speculative_start = None
    parallel_start = None
    if isinstance(metadata.get("work_item"), dict):
        try:
            from .chunk_worker import start_speculative_work_item_if_ready

            speculative_start = start_speculative_work_item_if_ready(
                int(chat_id), int(command_id), metadata["work_item"],
            )
        except Exception:
            speculative_start = None
    if speculative_start:
        with control.get_session() as db:
            row = db.get(DevelopmentCommand, command_id)
            if row is not None:
                row.status = "delivered"
                row.delivered_at = utc_now_naive()
                row.result_summary = "Speculative candidate lanes running."
                db.commit()
        try:
            from .queue_metrics import record_event, seconds_since

            record_event(
                "queue_started",
                command_id=command_id,
                thread_id=int(chat_id),
                source=command_source,
                speculative=True,
                wait_seconds=seconds_since(command_created_at),
            )
        except Exception:
            pass
        return {
            "chat_id": chat_id,
            "command_id": command_id,
            "turn_id": speculative_start.get("turn_id"),
            "started": True,
            "speculative": True,
        }
    if isinstance(metadata.get("work_item"), dict):
        try:
            from .chunk_worker import start_parallel_work_item_if_ready

            parallel_start = start_parallel_work_item_if_ready(
                int(chat_id), int(command_id), metadata["work_item"],
            )
        except Exception:
            parallel_start = None
    if parallel_start:
        with control.get_session() as db:
            row = db.get(DevelopmentCommand, command_id)
            if row is not None:
                row.status = "delivered"
                row.delivered_at = utc_now_naive()
                row.result_summary = "Parallel chunk lanes running."
                db.commit()
        try:
            from .queue_metrics import record_event, seconds_since

            record_event(
                "queue_started",
                command_id=command_id,
                thread_id=int(chat_id),
                source=command_source,
                parallel=True,
                wait_seconds=seconds_since(command_created_at),
            )
        except Exception:
            pass
        return {
            "chat_id": chat_id,
            "command_id": command_id,
            "turn_id": parallel_start.get("turn_id"),
            "started": True,
            "parallel": True,
        }
    retry_dispatch_owner = None
    try:
        from distr.core.db.workflow import DevelopmentWorkItem
        from distr.core.work_intake.service import authorize_direct_ticket_retry

        with control.get_session() as db:
            root = db.get(Chat, int(chat_id))
            work_item = db.query(DevelopmentWorkItem).filter(DevelopmentWorkItem.chat_id == int(chat_id)).first()
            ticket_id = (
                int(work_item.local_ticket_id)
                if work_item and work_item.local_ticket_id
                else (int(development["ticket_id"]) if development.get("ticket_id") is not None else None)
            )
            project_id = int(root.project_id) if root and root.project_id is not None else None
            if ticket_id is not None and project_id is not None:
                retry_dispatch_owner = authorize_direct_ticket_retry(
                    db, ticket_id, int(chat_id), project_id, allow_completed_followup=True
                )
    except ValueError:
        retry_dispatch_owner = None
    dispatch_options = {
        "save_prompt": True,
        "attachments": metadata["attachments"],
        "skill_ids": metadata.get("skill_ids") or [],
        "use_playwright": bool(metadata.get("composer", {}).get("use_playwright")),
        "queued_followup": {
            "next_followup": True, "command_id": command_id, "modified_at": revision,
            **({"after_completion": after_completion} if after_completion is not None else {}),
        },
        "retry_dispatch_owner": retry_dispatch_owner,
    }
    if isinstance(route_assessment, dict):
        dispatch_options["routing_assessment"] = route_assessment
    execution = harness.dispatch_development_prompt(chat_id, content, **dispatch_options)
    try:
        from .queue_metrics import record_event, seconds_since

        record_event(
            "queue_started",
            command_id=command_id,
            thread_id=int(chat_id),
            source=command_source,
            parallel=False,
            wait_seconds=seconds_since(command_created_at),
        )
    except Exception:
        pass
    if chunk_meta is not None and route_assessment is not None:
        try:
            from .chunk_routing import record_chunk_route

            record_chunk_route(
                metadata["work_item"], str(chunk_meta.get("id") or ""),
                execution.get("route_receipt") if isinstance(execution, dict) else None,
                assessment=route_assessment,
            )
            from .chunk_scheduler import save_work_item

            save_work_item(int(command_id), metadata["work_item"])
        except Exception:
            pass
    receipt = {"chat_id": chat_id, "command_id": command_id, "turn_id": execution.get("turn_id")}
    with control.get_session() as db:
        command = db.get(DevelopmentCommand, command_id)
        if command and command.status == "delivered":
            return {**receipt, "started": True}
        if command and command.status == "queued" and control._json(command.metadata_json, {}).get("review_after_startup_failure"):
            raise ValueError(command.result_summary)
    return {**receipt, "starting": True}


def recover_completed_followup(chat_id: int) -> None:
    """Resume only the queue item saved by this direct turn's completion."""
    from . import development_control as control, development_harness as harness
    from distr.core.chat_turns import complete_turn

    with control.get_session() as db:
        root = db.get(Chat, chat_id)
        if root is None or root.parent_id is not None or root.is_archived:
            return
        development = control._json(root.params, {}).get("development") or {}
        execution = development.get("execution") or {}
        completion = execution.get("followup_completion_pending")
        if (not isinstance(completion, dict) or type(completion.get("command_id")) is not int
                or not isinstance(completion.get("modified_at"), str)
                or not harness._completed_followup_matches(db, root, execution, completion)
                or not harness._direct_record_owns_scope(db, root, development, execution)):
            return
        turn = db.get(Chat, completion["turn_id"])
        project_id, response = root.project_id, turn.response if turn is not None else None
    if not response:
        return
    event = complete_turn(chat_id, turn_id=completion["turn_id"], display_text=response,
                          expected_root_scope=(chat_id, project_id))
    if event is None or event["status"] != "completed":
        return
    try:
        start_next_followup(chat_id, completion["command_id"], completion["modified_at"], after_completion=completion)
    except (ValueError, LookupError):
        # Scope or queue changes require the existing explicit review controls.
        return


def recover_completed_followups() -> None:
    from sqlalchemy import case, func
    from . import development_control as control

    with control.get_session() as db:
        data = case((func.json_valid(Chat.params) == 1, Chat.params), else_="{}")
        chats = db.query(Chat.id).filter(
            Chat.parent_id.is_(None),
            func.json_type(data, "$.development.execution.followup_completion_pending") == "object",
        ).all()
    for (chat_id,) in chats:
        try:
            recover_completed_followup(chat_id)
        except Exception:
            logger.exception("Could not recover the queued follow-up for thread %s", chat_id)


def _manual_start_matches(command, target, token):
    if command is None or command.status != "dispatching":
        return False
    from . import development_control as control

    metadata = control._json(command.metadata_json, {})
    claim = metadata.get("manual_start")
    return isinstance(claim, dict) and claim.get("token") == token and (
        metadata.get("started_chat_id") if claim.get("new_thread") else command.chat_id
    ) == target.id


def _require_manual_source(db, command, claim):
    from . import development_control as control, development_harness as harness

    source = control._require_development_root(db, command.chat_id)
    harness._require_direct_dispatch_scope(db, source, tuple(claim["scope"]), claim["board_id"])
    harness._require_saved_followup_scope(command, source)
    return source


def _release_manual_start(command):
    from . import development_control as control

    metadata = control._json(command.metadata_json, {})
    claim = metadata.pop("manual_start")
    metadata.update(review_after_startup_failure=True, retry_new_thread=claim["new_thread"])
    command.metadata_json = json.dumps(metadata, ensure_ascii=False)
    command.status = "queued"
    command.delivered_at = None
    command.result_summary = "Startup stopped. The follow-up remains queued for review."


def recover_manual_starts(db, chat_id):
    from . import development_control as control, development_harness as harness

    pending = db.query(DevelopmentCommand).filter_by(chat_id=chat_id, status="dispatching")

    def interrupted(row):
        metadata = control._json(row.metadata_json, {})
        claim = metadata.get("manual_start") if isinstance(metadata, dict) else None
        return isinstance(claim, dict) and claim.get("process") != harness._FOLLOWUP_STARTUP_PROCESS

    if not any(interrupted(row) for row in pending):
        return
    if db.get_bind().dialect.name == "sqlite":
        db.rollback()
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
    for row in pending.populate_existing():
        if interrupted(row):
            _release_manual_start(row)
    db.commit()


_UNREVIEWED_STOP = object()
_STOP_FIELDS = {
    "execution_session_id": "expected_session_id",
    "workflow_run_id": "expected_workflow_run_id",
    "turn_id": "expected_turn_id",
}


def _steer_run_active(state, harness):
    return state.get("status") in harness.ACTIVE_EXECUTION_STATUSES | {"paused"} and not state.get("completed_at")


def _steer_stop_options(chat_id, expected_stop, active_workflows):
    from . import development_harness as harness
    from distr.core.turn_runtime import active_turn_registered

    state = harness.development_execution_state(chat_id)
    target = harness.exact_development_stop_target(state)
    if expected_stop is not _UNREVIEWED_STOP:
        if expected_stop is not None and (
            not isinstance(expected_stop, dict) or len(expected_stop) != 1
            or any(key not in _STOP_FIELDS or type(value) is not int or value <= 0
                   for key, value in expected_stop.items())
        ):
            raise ValueError("Choose a valid run before steering. The item remains queued.")
        if expected_stop != target:
            raise ValueError("The run changed. Review the current run before steering. The item remains queued.")
    if active_workflows and (target is None or active_workflows != [target.get("workflow_run_id")]):
        raise ValueError("The active workflow could not be identified for Stop. The item remains queued.")
    if target:
        return {_STOP_FIELDS[key]: value for key, value in target.items()}
    if _steer_run_active(state, harness) or active_turn_registered(chat_id):
        raise ValueError("The active worker could not be identified for Stop. The item remains queued.")
    return {}


def _wait_for_steer_stop(chat_id, options):
    from . import development_harness as harness
    from distr.core.turn_runtime import active_turn_registered

    field, expected = next(iter(options.items()))
    state_field = {
        "expected_session_id": "execution_session_id",
        "expected_workflow_run_id": "id",
        "expected_turn_id": "turn_id",
    }[field]
    deadline = time.monotonic() + 10
    while True:
        state = harness.development_execution_state(chat_id)
        active = _steer_run_active(state, harness)
        if active and (state.get(state_field) != expected or (state.get("direct") is False) != (field == "expected_workflow_run_id")):
            raise ValueError("A replacement run started. Review it before steering. The item remains queued.")
        if not active and not active_turn_registered(chat_id):
            return
        if time.monotonic() >= deadline:
            raise ValueError("The worker is still stopping. Your item remains queued; try Steer again shortly.")
        time.sleep(.05)


def run_submission(command_id, *, new_thread=False, revision=None, expected_stop=_UNREVIEWED_STOP):
    """Reserve the command while stopping or preparing a thread, then claim the exact startup."""
    from . import development_control as control, development_harness as harness
    from .development_threads import development_scope_identity, development_thread_metadata, ensure_development_thread
    from distr.core.turn_runtime import active_turn_registered

    with control.get_session() as db:
        if db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        row = db.get(DevelopmentCommand, command_id)
        if row is None:
            raise LookupError("Queued item not found.")
        metadata = control._json(row.metadata_json, {})
        if not isinstance(metadata, dict):
            metadata = {}
        if row.status == "delivered":
            return {"chat_id": metadata.get("started_chat_id") or row.chat_id, "already_started": True}
        if row.status == "dispatching":
            claim = metadata.get("manual_start")
            if isinstance(claim, dict) and claim.get("new_thread") == new_thread:
                if claim.get("process") != harness._FOLLOWUP_STARTUP_PROCESS:
                    _release_manual_start(row)
                    db.commit()
                    raise ValueError("Startup stopped. Review the queued item and retry.")
                target = metadata.get("started_chat_id") if new_thread else row.chat_id
                return {"chat_id": target, "starting": True}
        if row.status != "queued" or (revision is not None and row.modified_at.isoformat() != revision):
            raise ValueError("This item is being edited or has already changed. Refresh the queue.")
        chat_id, content = row.chat_id, row.content
        source = control._require_development_root(db, chat_id)
        source_settings = development_thread_metadata(source)
        if not new_thread and source_settings.get("proactive_dispatch"):
            raise ValueError("This item stays queued while the approved work is unresolved.")
        harness._require_saved_followup_scope(row, source)
        scope = development_scope_identity(source.project_id, source_settings, chat_id=chat_id)
        board = harness._direct_scope_board(db, source, source_settings)
        claim = {"token": uuid4().hex, "process": harness._FOLLOWUP_STARTUP_PROCESS,
                 "scope": list(scope), "board_id": board.id if board else None, "new_thread": new_thread}
        if metadata.get("started_chat_id") and (
            not new_thread or metadata.get("started_from_scope", list(scope)) != list(scope)
        ):
            raise ValueError("This item already has a reserved new thread. Review its project before retrying.")
        row.status = "dispatching"
        row.result_summary = "Preparing to start."
        row.metadata_json = json.dumps({**metadata, "manual_start": claim}, ensure_ascii=False)
        project_id = source.project_id
        preferences = {key: getattr(source, key) for key in ("route_mode", "execution_profile", "autonomy_level", "provider", "model_name")}
        inherited_settings = {key: source_settings[key] for key in ("model_route", "permission_profile") if key in source_settings}
        active_workflows = [run_id for (run_id,) in db.query(AutoWorkflowRun.id).filter_by(chat_id=chat_id).filter(
            AutoWorkflowRun.status.in_(["initializing", "queued", "running", "waiting", "paused"]),
        )] if not new_thread else []
        db.commit()
    try:
        stop_options = {} if new_thread else _steer_stop_options(chat_id, expected_stop, active_workflows)
        metadata = submission_metadata(chat_id, metadata)
        target = chat_id
        if new_thread:
            target = ensure_development_thread(
                title=content.split("\n")[0][:120], project_id=project_id,
                source_type="queued_instruction", source_ref=str(command_id), _session_provider=control.get_session,
            )
            with control.get_session() as db:
                if db.get_bind().dialect.name == "sqlite":
                    db.connection().exec_driver_sql("BEGIN IMMEDIATE")
                row = db.get(DevelopmentCommand, command_id)
                if row is None or row.status != "dispatching" or control._json(row.metadata_json, {}).get("manual_start") != claim:
                    raise ValueError("The queued item changed before startup.")
                _require_manual_source(db, row, claim)
                fork = db.get(Chat, target)
                fork_settings = development_thread_metadata(fork)
                if (metadata.get("started_chat_id") not in (None, target) or fork.project_id != project_id
                        or fork_settings.get("source_type") != "queued_instruction"
                        or fork_settings.get("source_ref") != str(command_id)):
                    raise ValueError("The reserved new thread changed. The item remains queued.")
                if not metadata.get("started_chat_id"):
                    for key, value in preferences.items():
                        setattr(fork, key, value)
                    params = control._json(fork.params, {})
                    params["development"] = {**fork_settings, **inherited_settings}
                    fork.params = json.dumps(params)
                row.metadata_json = json.dumps({**metadata, "manual_start": claim,
                    "started_chat_id": target, "started_from_scope": list(scope)}, ensure_ascii=False)
                db.commit()
        elif stop_options:
            with control.get_session() as db:
                _require_manual_source(db, db.get(DevelopmentCommand, command_id), claim)
            result = harness.stop_development_execution(chat_id, **stop_options)
            if not (result.get("stop_requested") or result.get("stopped")):
                raise ValueError("The run changed or could not be stopped. Review the current run. The item remains queued.")
            _wait_for_steer_stop(chat_id, stop_options)
        if _steer_run_active(harness.development_execution_state(target), harness) or active_turn_registered(target):
            raise ValueError("A worker is still active. Your item remains queued.")
        execution = harness.dispatch_development_prompt(
            target, content, save_prompt=True, attachments=metadata["attachments"],
            skill_ids=metadata.get("skill_ids") or [], use_playwright=bool(metadata.get("composer", {}).get("use_playwright")),
            queued_followup={"command_id": command_id, "manual_token": claim["token"]},
        )
        with control.get_session() as db:
            row = db.get(DevelopmentCommand, command_id)
            if row.status == "queued":
                raise ValueError(row.result_summary)
            return {"chat_id": target, "turn_id": execution.get("turn_id"),
                    "started" if row.status == "delivered" else "starting": True}
    except Exception:
        with control.get_session() as db:
            if db.get_bind().dialect.name == "sqlite":
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            row = db.get(DevelopmentCommand, command_id)
            if row is not None and row.status == "dispatching":
                current = control._json(row.metadata_json, {}).get("manual_start") or {}
                if current.get("token") == claim["token"]:
                    _release_manual_start(row)
                    db.commit()
        raise
