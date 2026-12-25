"""Oracle chat -> Development thread hand-off (bug 2026-10-22 17:15 SAST).

The Oracle could only *create* an empty Development thread (development_control
create_thread stored a starting question but never dispatched a run) and had no
way to continue an existing thread, so a request like "put this in the Decisions
thread" fell through to new_chat. This module mirrors the composer endpoint
POST /workflows/studio/tasks/{id}/messages (gui/web/routes/development/threads.py:395)
so the run lands in the target thread with a user turn, a running execution and
a workflow_updated push (Development list/timer pick it up on the next refresh).
"""

from __future__ import annotations

import re
from typing import Any, Callable

_DEV_THREAD_RE = re.compile(
    r"\b(?:development|dev|decisions(?:\s*ai)?|project)\b[^.?!]{0,60}\bthread\b"
    r"|\bthread\b[^.?!]{0,60}\b(?:development|project|decisions(?:\s*ai)?)\b",
    re.IGNORECASE,
)


def mentions_development_thread(text: str) -> bool:
    """True when the user is talking about a Development thread, not a chat."""
    return bool(_DEV_THREAD_RE.search(str(text or "")))


def _notify() -> None:
    try:
        from distr.gui.web.workflow_events import increment_workflow_updated

        increment_workflow_updated()
    except Exception:
        pass


def _telegram_receipt(text: str) -> None:
    """Acknowledge a queued/started instruction when the request came from Telegram."""
    try:
        from distr.core.chat_approvals import current_approval_surface

        if current_approval_surface() != "telegram":
            return
        from distr.core.initiative.outcome_flow import send_telegram

        send_telegram(text, require_toggle=False)
    except Exception:
        pass


def _queue_position(thread_id: int, command_id: int) -> int:
    try:
        from distr.core.workflow.development_control import list_commands

        pending = [
            row for row in list_commands(int(thread_id), include_terminal=False, limit=200)
            if str(row.get("status") or "") in {"queued", "editing", "dispatching"}
        ]
        for index, row in enumerate(pending):
            if int(row.get("id") or 0) == int(command_id):
                return index + 1
        return len(pending) or 1
    except Exception:
        return 1


def _dispatch_after_queueing_direct(thread_id: int, message: str, *, project_id: int | None,
                                    source: str, source_ref: str) -> dict[str, Any]:
    """Queue an orchestrator/Telegram instruction, then start it only if the thread is free."""
    from distr.core.workflow.development_control import (
        enqueue_command,
        is_duplicate_instruction,
        list_commands_for_id,
    )
    from distr.core.workflow.queued_submissions import start_next_followup

    if is_duplicate_instruction(int(thread_id), message):
        return {
            "started": False,
            "duplicate": True,
            "thread_id": int(thread_id),
            "status": "duplicate",
            "message": f"Already queued in Development thread {thread_id}.",
        }
    from distr.core.workflow.actionability import classify_actionability
    from distr.core.workflow.queue_metrics import record_event
    from distr.core.workflow.readiness import (
        attach_readiness,
        evaluate_readiness,
        has_override_wording,
        pop_pending_clarification,
        save_pending_clarification,
    )
    from distr.core.workflow.recon_scout import (
        attach_recon_to_work_item,
        build_context_packet,
        project_root_for_id,
        recon_enabled,
    )
    from distr.core.workflow.work_item import compile_work_item

    try:
        from distr.core.chat_approvals import current_approval_surface

        surface = current_approval_surface()
    except Exception:
        surface = "orchestrator"

    pending = pop_pending_clarification(int(thread_id))
    if pending and pending.get("request"):
        message = f"{pending.get('request')}\nClarification: {message}"
        try:
            record_event(
                "clarification_answered",
                thread_id=int(thread_id),
                surface=surface,
                answer=message.split("Clarification:", 1)[-1].strip()[:300],
            )
        except Exception:
            pass

    gate = classify_actionability(message, surface=surface, project_id=project_id)
    if not gate.get("actionable"):
        if gate.get("needs_clarification"):
            reply = str(gate.get("reply") or "What specifically should I change, and what result should I verify?")
            save_pending_clarification(int(thread_id), request=message, question=reply, surface=surface)
            try:
                record_event("clarification_asked", thread_id=int(thread_id), surface=surface, reason="actionability")
            except Exception:
                pass
            _telegram_receipt(reply)
            return {
                "started": False,
                "queued": False,
                "status": "clarification_needed",
                "thread_id": int(thread_id),
                "project_id": project_id,
                "actionability": gate,
                "message": reply,
            }
        return {
            "started": False,
            "queued": False,
            "status": str(gate.get("kind") or "conversation"),
            "thread_id": int(thread_id),
            "project_id": project_id,
            "actionability": gate,
            "message": "No work item created: this reads as conversation, not a Development task.",
        }

    work_item = compile_work_item(
        goal=message,
        source=str(source or "orchestrator"),
        source_ref=str(source_ref or ""),
        thread_id=int(thread_id),
        project_id=project_id,
    )
    project_root = project_root_for_id(project_id)
    if recon_enabled() and project_root is not None and str(work_item.get("depth") or "") != "surface":
        try:
            packet = build_context_packet(
                project_root,
                message,
                acceptance=work_item.get("acceptance"),
                non_goals=work_item.get("non_goals"),
                affected_surfaces=work_item.get("affected_surfaces"),
                test_commands=work_item.get("test_commands"),
                invariants=work_item.get("invariants"),
                project_id=project_id,
                ticket_id=work_item.get("ticket_id"),
            )
            attach_recon_to_work_item(work_item, packet)
        except Exception:
            pass
    override = bool(has_override_wording(message))
    readiness = evaluate_readiness(
        work_item,
        override=override,
        recon_available=isinstance(work_item.get("recon"), dict),
    )
    attach_readiness(work_item, readiness)
    from distr.core.workflow.readiness import readiness_gate_enabled

    if readiness_gate_enabled() and readiness.get("action") != "dispatch":
        question = str(readiness.get("question") or "What specifically should I change, and what result should I verify?")
        save_pending_clarification(int(thread_id), request=message, question=question, surface=surface)
        try:
            record_event(
                "clarification_asked",
                thread_id=int(thread_id),
                surface=surface,
                reason="readiness",
                missing=list(readiness.get("missing") or []),
                work_item_id=work_item.get("id"),
            )
        except Exception:
            pass
        _telegram_receipt(question)
        return {
            "started": False,
            "queued": False,
            "status": "clarification_needed",
            "thread_id": int(thread_id),
            "project_id": project_id,
            "actionability": gate,
            "readiness": readiness,
            "work_item_id": work_item.get("id"),
            "work_item": work_item,
            "message": question,
        }
    chunks = [chunk for chunk in (work_item.get("chunks") or []) if isinstance(chunk, dict)]
    command_content = message
    metadata: dict[str, Any] = {"work_item": work_item}
    if chunks:
        metadata["work_item_chunk_id"] = chunks[0]["id"]
        if len(chunks) > 1:
            from distr.core.workflow.chunk_scheduler import chunk_prompt

            command_content = chunk_prompt(work_item, chunks[0])
    command = enqueue_command(
        int(thread_id),
        command_content,
        source=str(source or "orchestrator"),
        source_ref=str(source_ref or ""),
        command_type="followup",
        metadata=metadata,
    )
    command_id = int(command["id"])
    try:
        from distr.core.workflow.queue_metrics import record_event

        record_event(
            "work_item_queued",
            work_item_id=work_item.get("id"),
            command_id=command_id,
            thread_id=int(thread_id),
            source=str(source or "orchestrator"),
            surface=surface,
            chunks=len(chunks),
        )
    except Exception:
        pass
    outcome: dict[str, Any] = {}
    start_error = ""
    try:
        outcome = start_next_followup(int(thread_id), command_id, str(command.get("modified_at") or ""))
    except (ValueError, LookupError) as exc:
        outcome = {}
        start_error = str(exc)
    current = list_commands_for_id(command_id) or command
    if str(current.get("status") or "") == "failed":
        message = start_error or str(current.get("result_summary") or "The instruction could not be queued or started.")
        _telegram_receipt(f"Could not start that in Development thread {thread_id}: {message}")
        return {
            "started": False,
            "queued": False,
            "thread_id": int(thread_id),
            "project_id": project_id,
            "command_id": command_id,
            "queue_id": command_id,
            "work_item_id": work_item["id"],
            "status": "failed",
            "error": message,
            "message": message,
        }
    started = bool(
        current.get("status") == "delivered"
        or (isinstance(outcome, dict) and (outcome.get("started") or outcome.get("starting")))
    )
    _notify()
    if started:
        _telegram_receipt(f"On it — started in Development thread {thread_id}.")
        return {
            "started": True,
            "queued": False,
            "thread_id": int(thread_id),
            "project_id": project_id,
            "command_id": command_id,
            "queue_id": command_id,
            "work_item_id": work_item["id"],
            "status": "started",
            "turn_id": outcome.get("turn_id") if isinstance(outcome, dict) else None,
            **({"run_id": outcome.get("run_id")} if isinstance(outcome, dict) and outcome.get("run_id") is not None else {}),
            "message": f"Started in Development thread {thread_id}.",
        }
    position = _queue_position(int(thread_id), command_id)
    _telegram_receipt(
        f"Got it — queued in Development thread {thread_id} (position {position} behind current work). "
        "I'll let you know when it starts."
    )
    return {
        "started": False,
        "queued": True,
        "thread_id": int(thread_id),
        "project_id": project_id,
        "command_id": command_id,
        "queue_id": command_id,
        "work_item_id": work_item["id"],
        "status": "queued",
        "position": position,
        "message": (
            f"Queued in Development thread {thread_id} (position {position}). "
            "It will start automatically after the current work finishes."
        ),
    }


def send_instruction_to_thread(
    thread_id: int,
    instruction: str,
    *,
    _dispatch: Callable[..., Any] | None = None,
    _dispatch_work: Callable[..., Any] | None = None,
    source: str = "orchestrator",
    source_ref: str = "",
) -> dict[str, Any]:
    from distr.core.chat import ChatService, is_duplicate_pending_input
    from distr.core.chat_turns import latest_active_turn_id
    from distr.core.db import Chat, get_session
    from distr.core.workflow.development_threads import development_thread_metadata

    message = str(instruction or "").strip()
    if not message:
        return {"started": False, "error": "An instruction is required."}
    with get_session() as db:
        chat = db.get(Chat, int(thread_id))
        if chat is None or chat.parent_id is not None:
            return {"started": False, "error": f"Development thread {thread_id} not found."}
        metadata = development_thread_metadata(chat)
        if not metadata:
            return {"started": False, "error": f"Chat {thread_id} is not a Development thread."}
        if metadata.get("source_type") == "plan_workspace":
            return {"started": False, "error": "Plan threads cannot run development work."}
        autonomy = str(chat.autonomy_level or "full").strip().lower()
        project_id = int(chat.project_id) if chat.project_id is not None else None
    workflow_id = int(metadata.get("workflow_id") or 0) or None
    # Production direct-thread path is queue-first: a busy thread must never lose
    # the instruction or leave a transcript turn with no worker.
    if autonomy != "approval" and _dispatch is None and _dispatch_work is None:
        return _dispatch_after_queueing_direct(
            int(thread_id), message, project_id=project_id, source=source, source_ref=source_ref,
        )
    if is_duplicate_pending_input(int(thread_id), message):
        return {"started": False, "duplicate": True, "thread_id": int(thread_id)}
    ChatService.add_user_message(int(thread_id), message)
    turn_id = latest_active_turn_id(int(thread_id))
    if autonomy == "approval":
        _notify()
        return {"started": False, "thread_id": int(thread_id), "turn_id": turn_id,
                "message": "Instruction saved in the thread and waiting for approval."}
    if workflow_id is not None:
        if _dispatch_work is None:
            from distr.core.workflow.work_dispatch import dispatch_work_item as _dispatch_work
        execution = _dispatch_work(workflow_id=workflow_id, chat_id=int(thread_id), context=message,
                                   project_id=project_id, ticket_id=metadata.get("ticket_id"),
                                   source_type="orchestrator", run_metadata={}, dispatch_async=True)
    else:
        if _dispatch is None:
            from distr.core.workflow.development_harness import dispatch_development_prompt as _dispatch
        execution = _dispatch(int(thread_id), message, dispatch_async=True)
    _notify()
    if isinstance(execution, dict) and execution.get("error"):
        return {"started": False, "thread_id": int(thread_id), "error": str(execution["error"])}
    _telegram_receipt(f"On it — started in Development thread {thread_id}.")
    return {"started": True, "thread_id": int(thread_id), "turn_id": turn_id, "project_id": project_id,
            "job_id": (execution or {}).get("job_id") if isinstance(execution, dict) else None,
            "message": f"Running in Development thread {thread_id}."}
