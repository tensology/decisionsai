"""Development harness module: execution."""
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


def _schedule_direct_proposal_reply_draft(chat_id: int, response_id: int) -> None:
    """When a direct proposal thread completes, auto-draft its client reply asynchronously (draft-only)."""
    try:
        from distr.core.incoming.source_reply import has_reply_source, maybe_auto_draft_direct_reply

        with _dh().get_session() as db:
            root = db.get(Chat, int(chat_id))
            if root is None or root.parent_id is not None or not has_reply_source(root):
                return
    except Exception:
        return

    def _worker() -> None:
        try:
            maybe_auto_draft_direct_reply(int(chat_id), int(response_id))
        except Exception:
            logger.debug("Background direct proposal reply auto-draft failed for chat %s", chat_id, exc_info=True)

    threading.Thread(
        target=_worker,
        name=f"proposal-reply-draft-{chat_id}-{response_id}",
        daemon=True,
    ).start()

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
from .followups import (
    _accept_next_followup,
    _accept_proactive_followup,
    _completed_followup_matches,
    _queue_head,
    _require_saved_followup_scope,
    _settle_followup_start,
    _start_next_queued_instruction,
)

async def _run_execution(
    *,
    chat_id: int,
    turn_id: int | None,
    job_id: str,
    project: Any,
    metadata: dict[str, Any],
    ticket_id: int | None,
    board_id: int | None,
    prompt: str,
    assessment: dict[str, Any],
    selected_route: tuple[str, str, dict[str, Any], str],
    attachments: list[dict[str, Any]],
    skill_ids: list[str],
    skill_recommendation: str,
    use_playwright: bool,
    autonomy_level: str,
    tool_event_id: str | None,
    recovery: dict[str, Any] | None = None,
) -> None:
    from distr.core.chat_turns import complete_turn, create_event, finish_tool, start_tool, terminal_turn, update_event
    from distr.core.turn_runtime import (
        ModelRoute,
        TurnCancelled,
        TurnEvent,
        TurnRequest,
        TurnScope,
        build_development_context,
        execute_turn,
        select_turn_runtime_id,
    )

    backend, model, adapter_options, complexity = selected_route
    if assessment.get("bounded_automation") == "email_action_items":
        from distr.core.automation.execution_policy import email_triage_options

        adapter_options.update(email_triage_options())
    runtime_metadata = _metadata_with_runtime_identity(
        metadata,
        backend=backend,
        model=model,
        adapter_options=adapter_options,
    )
    runtime_metadata["turn_attachments"] = list(attachments)
    runtime_metadata["turn_skill_ids"] = list(skill_ids)
    runtime_metadata["skill_recommendation"] = skill_recommendation
    if autonomy_level == "plan":
        adapter_options["read_only_expected"] = True
    native_tool_events: dict[str, str] = {}
    worker_identity: dict[str, str] = {}
    from distr.core.turn_runtime.verification import VerificationReceipts
    from distr.core.turn_runtime.environment_note import EnvironmentReceipts, build_environment_note
    verification_receipts = VerificationReceipts(prompt)
    environment_receipts = EnvironmentReceipts()
    try:
        from distr.core.receipts import capture_git_snapshot

        receipt_git_before = capture_git_snapshot(str(project.folder_location or ""))
    except Exception:
        receipt_git_before = {}
    # 2026-11-12 agent-conversational: mid-task updates lead with a monotonic percent.
    mid_task_progress: dict[str, int] = {}
    bounded = str(
        assessment.get("bounded_automation")
        or adapter_options.get("bounded_automation")
        or ""
    ).strip()
    if bounded:
        metadata = {**metadata, "bounded_automation": bounded}
        runtime_metadata["bounded_automation"] = bounded
        adapter_options["bounded_automation"] = bounded
    audit_only = _audit_only_request(prompt, bounded_automation=bounded) or (
        not bounded
        and _dh().development_execution_state(chat_id).get('work_mode') == 'audit'
        and str(prompt or "").strip().lower().rstrip('.!') in {'continue', 'carry on', 'go on', 'yes', 'ok'}
    )
    metadata = {**metadata, 'work_mode': 'audit' if audit_only else 'implementation'}
    runtime_metadata['work_mode'] = 'audit' if audit_only else 'implementation'
    adapter_options['work_mode'] = runtime_metadata['work_mode']
    expected_scope = development_scope_identity(project.id, metadata, chat_id=chat_id)
    runtime_started = False
    scope_changed = False
    worker_started = ticket_id is None

    def on_event(event: TurnEvent) -> None:
        nonlocal scope_changed, worker_started
        if (event.details.get("type") == "execution_started" and event.execution_session_id
                and (event.details.get("pid") or event.details.get("native_session"))
                and event.details.get("timer_running")):
            worker_started = True
        if scope_changed:
            return
        summary = str(event.summary or "Working")[:1000]
        try:
            state = _dh()._update_execution(
                chat_id, job_id=job_id, runtime_scope=expected_scope, status="running" if worker_started else "initializing",
                runtime_id=event.runtime_id, execution_session_id=event.execution_session_id,
                output_delta=str(event.output_delta or ""), activity=summary, activity_status=event.status.value,
            )
        except DevelopmentScopeChanged:
            scope_changed = True
            return
        if not worker_started or state.get("job_id") != job_id or state.get("status") != "running":
            return
        verification_receipts.observe(event)
        try:
            environment_receipts.observe(event)
        except Exception:
            logger.debug("Environment receipt failed", exc_info=True)
        call_id = str(event.details.get("call_id") or "")
        merged_worker = (
            bool(tool_event_id)
            and bool(event.details.get("worker_lifecycle"))
            and event.tool_name in {"development_agent", "cursor_agent"}
        )
        if merged_worker:
            # The harness worker start/end duplicates the outer development-agent
            # row; fold its identity into that row instead of a second line.
            worker_identity.update(
                {
                    "worker_name": str(event.details.get("agent_name") or ""),
                    "harness": str(event.details.get("harness") or backend),
                    "model": str(event.details.get("model") or model or ""),
                }
            )
        if merged_worker:
            pass
        elif event.kind.value == "tool_started" and event.tool_name:
            native_event_id, _, _ = start_tool(
                int(chat_id),
                event.tool_name,
                turn_id=turn_id,
                title=str(event.details.get("title") or event.tool_name.replace("_", " ").title()),
                summary=summary,
                metadata={"source": "native_development", **event.details},
            )
            if native_event_id and call_id:
                native_tool_events[call_id] = native_event_id
        elif event.kind.value == "tool_completed" and call_id in native_tool_events:
            native_status = str(event.details.get("status") or "success")
            finish_tool(
                native_tool_events.pop(call_id),
                success=native_status != "error",
                summary=summary,
                detail=str(event.details.get("output") or ""),
                metadata=event.details,
            )
        elif event.kind.value == "tool_completed" and event.tool_name:
            native_status = str(event.details.get("status") or "success")
            native_event_id, _, _ = start_tool(
                int(chat_id),
                event.tool_name,
                turn_id=turn_id,
                title=str(event.details.get("title") or event.tool_name.replace("_", " ").title()),
                summary=summary,
                metadata={"source": "native_development", **event.details},
            )
            if native_event_id:
                finish_tool(
                    native_event_id,
                    success=native_status != "error",
                    summary=summary,
                    detail=str(event.details.get("output") or ""),
                    metadata=event.details,
                )
        elif event.kind.value == "progress":
            from distr.core.conversational_progress import conversational_mid_task

            # Stage 1 of 4 (dispatched) is done while the agent works: floor 25%.
            progress_text, progress_pct = conversational_mid_task(
                summary, floor_percent=25, previous_percent=mid_task_progress.get("pct"),
            )
            mid_task_progress["pct"] = progress_pct
            create_event(
                int(chat_id), "tool_completed", turn_id=turn_id, status="completed",
                title="Progress update", summary=progress_text,
                metadata={"source": "native_development", "tool_name": "model_progress",
                          **event.details, "progress_percent": progress_pct},
            )
        elif event.kind.value == "context_compacted":
            native_event_id, _, _ = start_tool(
                int(chat_id),
                "context_compaction",
                turn_id=turn_id,
                title="Context compacted",
                summary=summary,
                metadata={"source": "native_development", **event.details},
            )
            if native_event_id:
                finish_tool(native_event_id, success=True, summary=summary, metadata=event.details)
        if tool_event_id:
            update_event(tool_event_id, status="running", summary=summary)

    def hold_result(message: str) -> None:
        state = _dh()._update_execution(
            chat_id, job_id=job_id, scope_lost=True, status="failed",
            result_held=runtime_started, streamed_output="", turn_response=message,
            completed_at=utc_now_naive().isoformat(), error=message,
            summary="Result held for scope review." if runtime_started else message,
            activity_status="failed",
        )
        if state.get("job_id") != job_id or state.get("status") != "failed" or state.get("error") != message:
            return
        if state.get("turn_id") is None:
            _dh()._write_response(chat_id, None, message)
        if tool_event_id:
            finish_tool(tool_event_id, success=False, summary=message, detail=message)
        terminal_turn(chat_id, "turn_failed", turn_id=turn_id, summary=message)

    try:
        if not _dh()._direct_job_can_start(chat_id, job_id, expected_scope, board_id):
            return
        if autonomy_level != 'plan':
            from distr.core.planning.prerequisites import require_plan_prerequisites
            require_plan_prerequisites(ticket_id, chat_id=chat_id, project_id=project.id, board_id=board_id)
        request = TurnRequest(
            instruction=_dh()._agent_instruction(chat_id, prompt, runtime_metadata, autonomy_level=autonomy_level, project=project),
            project=project,
            route=ModelRoute(
                provider=str(adapter_options.get("model_provider") or ""),
                model=model,
                backend_id=backend,
                adapter_options=adapter_options,
            ),
            scope=TurnScope(
                chat_id=int(chat_id),
                project_id=int(project.id),
                board_id=board_id,
                ticket_id=ticket_id,
                turn_id=turn_id,
                project_folder=str(project.folder_location or ""),
            ),
            autonomy_level=autonomy_level,
            complexity=complexity,
            required_capabilities=("tools", "files", *(("images",) if any(str(item.get("mime_type") or "").startswith("image/") for item in attachments) else ())),
            context_messages=build_development_context(
                int(chat_id),
                prompt,
                runtime_metadata,
                project_folder=str(project.folder_location or ""),
                autonomy_level=autonomy_level,
                attachments=attachments,
            ),
            metadata={
                "source": "development",
                "job_id": job_id,
                "attachments": attachments,
                "skill_ids": skill_ids,
                "automation_id": (
                    str(runtime_metadata.get("source_ref") or "")
                    if str(runtime_metadata.get("source_type") or "").lower() == "automation"
                    else ""
                ),
                "untrusted_external_input": assessment.get("operational_state") == "external_untrusted",
                "use_playwright": bool(use_playwright),
                "change_expected": (
                    False
                    if assessment.get("bounded_automation")
                    else _prompt_expects_project_change(prompt, autonomy_level=autonomy_level)
                ),
                **(recovery or {}),
            },
        )
        from distr.core.turn_runtime.anthropic_adapter import is_fable_52

        fable_messages_route = (
            backend == "pi" and is_fable_52(model) and request.route.provider in {"anthropic", "openrouter"}
        )
        runtime_id = select_turn_runtime_id(
            request,
            runtime_id="cli_harness" if backend in {"pi", "cursor", "codex", "claude_code"} and not fable_messages_route else "",
        )
        runtime_metadata = _metadata_with_runtime_identity(
            metadata,
            backend=backend,
            model=model,
            adapter_options=adapter_options,
            runtime_id=runtime_id,
        )
        runtime_metadata["turn_attachments"] = list(attachments)
        runtime_metadata["turn_skill_ids"] = list(skill_ids)
        runtime_metadata["skill_recommendation"] = skill_recommendation
        request = replace(
            request,
            instruction=_dh()._agent_instruction(chat_id, prompt, runtime_metadata, autonomy_level=autonomy_level, project=project),
            context_messages=build_development_context(
                int(chat_id),
                prompt,
                runtime_metadata,
                project_folder=str(project.folder_location or ""),
                autonomy_level=autonomy_level,
                attachments=attachments,
            ),
            metadata={**request.metadata, "active_runtime_identity": runtime_metadata["active_runtime_identity"]},
        )
        startup = _dh()._update_execution(
            chat_id,
            job_id=job_id,
            startup_scope=expected_scope,
            status="initializing",
            backend_id=backend,
            model=model,
            project_id=int(project.id),
            board_id=board_id,
            turn_id=turn_id,
            runtime_id=runtime_id,
            route_receipt=_dh()._route_receipt(
                metadata,
                assessment,
                backend=backend,
                model=model,
                adapter_options=adapter_options,
                complexity=complexity,
                actual={"runtime": runtime_id},
            ),
        )
        if startup.get("job_id") != job_id or startup.get("status") != "initializing":
            return
        local_preset = str((adapter_options or {}).get("local_harness_preset") or "").strip()
        local_tag = parse_local_ollama_worker(local_preset) or (
            str(model or "").strip() if local_preset else ""
        )
        if local_preset and local_tag:
            # Fail closed when a local Ollama worker was pinned but is missing/unreachable.
            # UI builds the picker from live ollama list; this is the run-time backstop (no pull).
            available = (adapter_options or {}).get("local_harness_available")
            if available is None:
                available = _dh().local_harness_model_is_available(local_tag)
            if not available:
                tag = local_tag
                message = (
                    f"Local Ollama worker `{local_ollama_worker_label(tag)}` is not installed or Ollama is unreachable "
                    f"(expected tag `{tag}`). Install the model locally or pick another worker. "
                    "Decisions will not pull models automatically."
                )
                state = _dh()._update_execution(
                    chat_id,
                    job_id=job_id,
                    startup_scope=expected_scope,
                    status="failed",
                    backend_id=backend,
                    model=model,
                    runtime_id=runtime_id,
                    completed_at=utc_now_naive().isoformat(),
                    error=message,
                    summary=message[:2000],
                    activity_status="failed",
                    outcome={
                        "backend_id": backend,
                        "runtime_id": runtime_id,
                        "success": False,
                        "tool_counts": {},
                        "git_change_count": 0,
                        "summary": message[:2000],
                    },
                )
                if state.get("job_id") != job_id or state.get("status") != "failed" or state.get("error") != message:
                    return
                _dh()._write_response(chat_id, turn_id, message)
                if tool_event_id:
                    finish_tool(tool_event_id, success=False, summary=message[:1000], detail=message)
                terminal_turn(chat_id, "turn_failed", turn_id=turn_id, summary=message)
                return
        if runtime_id == "cli_harness" and backend in CLI_BACKENDS:
            from distr.core.project_cli_backends.catalog_probe import probe_cli_backend

            probe = probe_cli_backend(backend)
            ready = bool((probe.get("status") or {}).get("ready"))
            if not ready:
                reason = str(
                    probe.get("next_step")
                    or (probe.get("status") or {}).get("message")
                    or f"{backend} is not ready."
                ).strip()
                message = f"Pinned harness `{backend}` is not ready: {reason}"
                state = _dh()._update_execution(
                    chat_id,
                    job_id=job_id,
                    startup_scope=expected_scope,
                    status="failed",
                    backend_id=backend,
                    runtime_id=runtime_id,
                    completed_at=utc_now_naive().isoformat(),
                    error=message,
                    summary=message[:2000],
                    activity_status="failed",
                    outcome={
                        "backend_id": backend,
                        "runtime_id": runtime_id,
                        "success": False,
                        "tool_counts": {},
                        "git_change_count": 0,
                        "summary": message[:2000],
                    },
                )
                if state.get("job_id") != job_id or state.get("status") != "failed" or state.get("error") != message:
                    return
                _dh()._write_response(chat_id, turn_id, message)
                if tool_event_id:
                    finish_tool(tool_event_id, success=False, summary=message[:1000], detail=message)
                terminal_turn(chat_id, "turn_failed", turn_id=turn_id, summary=message)
                return
        if startup.get("followup_start"):
            handed_off = _dh()._update_execution(chat_id, job_id=job_id, startup_scope=expected_scope, start_followup=True)
            if handed_off.get("job_id") != job_id or handed_off.get("status") != "initializing":
                return
        elif not _dh()._direct_job_can_start(chat_id, job_id, expected_scope, board_id):
            return
        from distr.core.repo_lock import track_repo_writer

        runtime_started = True
        lane_tracking_started_at = utc_now_naive()
        turn_writer_state: dict[str, Any] = {"shared_tree": False, "external_writers": []}
        turn_repo_dir = str(project.folder_location or "")
        turn_writer_id = f"dev_turn:{chat_id}:{job_id}"
        if turn_repo_dir and receipt_git_before.get("is_git_repo"):
            with track_repo_writer(turn_repo_dir, turn_writer_id) as tracked:
                result = await execute_turn(
                    request,
                    on_event=on_event,
                    runtime_id=runtime_id,
                )
                turn_writer_state = tracked
        else:
            result = await execute_turn(
                request,
                on_event=on_event,
                runtime_id=runtime_id,
            )
        if scope_changed:
            raise DevelopmentScopeChanged(_DIRECT_RESULT_HELD)
        current = _dh().development_execution_state(chat_id)
        if current.get("job_id") != job_id or current.get("status") == "cancelled":
            return
        success = bool(result.success)
        blocked = str(getattr(result, "status", "")) == "blocked"
        queued = str(getattr(result, "status", "")) == "queued"
        waiting = bool(result.waits_for_human and (success or blocked or queued))
        output = str(result.output or "").strip()
        error = str(result.error or "").strip()
        response = output or error or ("Work completed." if success else "The development agent did not return a result.")
        status = "blocked" if blocked else "waiting" if waiting else "completed" if success else "failed"
        changes = _dh()._turn_change_manifest(
            str(project.folder_location or ""),
            dict(current.get("git_status_before") or {}),
            before_untracked={
                str(path): str(digest)
                for path, digest in dict(current.get("git_untracked_before") or {}).items()
                if path and digest
            },
            before_fingerprints=dict(current.get("git_fingerprints_before") or {}),
            before_head=str(current.get('git_head_before') or ''),
        )
        git_change_count = len(changes.get("files") or [])
        change_expected = bool(request.metadata.get("change_expected"))
        from distr.core.receipts import (
            build_receipt_retry_prompt,
            build_step_contract,
            capture_git_snapshot,
            collect_git_receipts,
            finalize_run_status,
            output_claims_push,
            record_receipts,
            should_retry_receipt_failure,
        )

        step_contract = build_step_contract(
            explicit=request.metadata.get("step_contract") if isinstance(request.metadata.get("step_contract"), dict) else None,
            requires_file_change=bool(change_expected and not audit_only),
            requires_commit=bool(request.metadata.get("requires_commit")),
            requires_push=bool(request.metadata.get("requires_push")),
            required_checks=request.metadata.get("required_checks"),
            allowed_paths=request.metadata.get("allowed_paths"),
            max_retries=int(request.metadata.get("max_retries", 1) or 1),
            allow_noop=bool(audit_only or not change_expected),
        )
        # Only flag no-ops when we could observe a real git baseline in the project folder.
        git_baseline = _git_project_root(str(project.folder_location or "")) is not None
        noop = bool(
            change_expected
            and success
            and not waiting
            and git_baseline
            and git_change_count == 0
            and not _output_justifies_noop(output, step_contract=step_contract)
        )
        if noop:
            status = "completed_noop"
        verification = verification_receipts.report()
        from distr.core.conversational_progress import verification_can_be_skipped

        if verification_can_be_skipped(verification) and not change_expected:
            verification = {
                **verification,
                "status": "skipped",
                **(
                    {"skipped_reason": "No checks were required for this request, and no checks ran."}
                    if audit_only
                    else {}
                ),
            }
        if (success and not waiting
                and (change_expected or audit_only or verification['required'] or (verification['checks'] and git_change_count > 0))
                and verification['status'] not in {'passed', 'skipped'}):
            status = 'blocked'
            success = False
            error = 'Required verification has not passed. Inspect the recorded checks and rerun them.'
            response = 'Verification incomplete: ' + error + '\n\nAgent report (not independently verified):\n' + response
        if audit_only and git_change_count:
            status = 'failed'
            success = False
            error = 'Audit-only scope was violated: project files changed. Review the changes before proceeding.'
            response = error + '\n\nAgent report:\n' + response
        if status == "completed" and not audit_only and (change_expected or git_change_count):
            from distr.core.kanban.thread_lane_tracking import completion_gate_blocker

            gate_blocker = completion_gate_blocker(chat_id)
            if gate_blocker:
                status = "blocked"
                success = False
                error = f"Independent verification blocked completion. {gate_blocker}"
                response = error
        action_receipts: list[dict[str, Any]] = []
        receipt_collection_error: str | None = None
        repo_dir = str(project.folder_location or "")

        def _collect_and_record_turn_receipts(turn_output: str) -> list[dict[str, Any]]:
            receipt_git_after = capture_git_snapshot(repo_dir) if receipt_git_before.get("is_git_repo") else {}
            check_remote = bool(step_contract.get("requires_push") or output_claims_push(turn_output))
            collected = collect_git_receipts(
                receipt_git_before,
                receipt_git_after,
                repo_dir,
                check_remote=check_remote,
                shared_tree=bool(turn_writer_state.get("shared_tree")),
                external_writers=list(turn_writer_state.get("external_writers") or []),
            )
            if collected:
                record_receipts(
                    collected,
                    execution_session_id=result.execution_session_id,
                    project_id=getattr(project, "id", None),
                    ticket_id=ticket_id,
                )
                try:
                    from distr.core.receipts import format_receipt_footer
                    from distr.core.workflow.chat_trace import record_chat_workflow_event

                    footer = format_receipt_footer(collected)
                    details = "; ".join(r["summary"] for r in collected if r.get("summary"))
                    card_status = "failed" if any(r.get("status") == "failed" for r in collected) else "completed"
                    record_chat_workflow_event(
                        int(chat_id),
                        "receipt",
                        status=card_status,
                        summary=f"{footer} | {details}" if details else footer,
                        turn_id=turn_id,
                    )
                except Exception:
                    logger.debug("Could not record receipt chat_trace card", exc_info=True)
            return collected

        try:
            action_receipts = _collect_and_record_turn_receipts(output)
        except Exception as exc:
            receipt_collection_error = str(exc)
            logger.warning("Failed collecting action receipts for development turn: %s", exc, exc_info=True)

        if status == "completed":
            if receipt_collection_error:
                status = "unverified"
                success = False
                error = f"Receipt collection failed closed: {receipt_collection_error}"
                response = error
            else:
                gate = finalize_run_status(
                    status,
                    receipts=action_receipts,
                    execution_session_id=result.execution_session_id,
                    step_contract=step_contract,
                    worker_output=output,
                    downgrade_status="unverified",
                )
                retry_attempt = 0
                while (
                    gate["status"] != "completed"
                    and should_retry_receipt_failure(gate.get("check"), attempt=retry_attempt, step_contract=step_contract)
                    and not scope_changed
                ):
                    retry_attempt += 1
                    correction_prompt = build_receipt_retry_prompt(
                        list((gate.get("check") or {}).get("reasons") or []),
                        attempt=retry_attempt,
                        max_retries=int(step_contract.get("max_retries", 1)),
                    )
                    retry_request = replace(request, prompt=f"{request.prompt}\n\n{correction_prompt}")
                    retry_result = await execute_turn(
                        retry_request,
                        on_event=on_event,
                        runtime_id=runtime_id,
                    )
                    output = str(retry_result.output or output).strip()
                    response = output or response
                    try:
                        action_receipts = _collect_and_record_turn_receipts(output)
                    except Exception as exc:
                        gate = {"status": "unverified", "warning": f"Receipt collection failed closed on retry: {exc}", "check": None}
                        break
                    gate = finalize_run_status(
                        "completed" if retry_result.success else "failed",
                        receipts=action_receipts,
                        execution_session_id=retry_result.execution_session_id or result.execution_session_id,
                        step_contract=step_contract,
                        worker_output=output,
                        downgrade_status="unverified",
                    )
                if gate["status"] != "completed":
                    status = gate["status"]
                    success = False
                    error = f"Receipt verification blocked completion: {gate['warning']}"
                    response = error
        # 2026-11-12 agent-conversational: the owner sees "<pct>% done." then conversational
        # prose, never the raw harness banner. The technical error stays in `error`.
        from distr.core.conversational_progress import conversational_development_reply

        response = conversational_development_reply(
            response,
            status=status,
            success=success,
            change_expected=change_expected,
            changed_files=git_change_count,
            verification=verification,
            audit_violation=bool(audit_only and git_change_count),
        )
        try:
            from distr.core.turn_runtime.thread_steps import finalize_thread_steps

            finalize_thread_steps(int(chat_id), status=status)
        except Exception:
            logger.debug("Could not finalize thread steps for chat %s", chat_id, exc_info=True)
        outcome = _turn_outcome(
            backend_id=str(result.backend_id or backend),
            runtime_id=str(result.runtime_id or runtime_id),
            success=success,
            result=result,
            changes=changes,
            summary=response,
            noop=noop,
        )
        outcome.update(verification=verification, work_mode='audit' if audit_only else 'implementation',
                       implementation_status='changed' if git_change_count else 'unchanged',
                       deployment_status='not_verified')
        if isinstance(getattr(result, "evidence", None), dict) and result.evidence.get("waiting_for"):
            outcome["waiting_for"] = str(result.evidence.get("waiting_for"))
            if result.evidence.get("ticket_id") is not None:
                outcome["waiting_ticket_id"] = int(result.evidence["ticket_id"])
        # Environment note: which DB the run used, whether the refresh command ran, prod check.
        try:
            outcome['environment'] = build_environment_note(
                str(project.folder_location or ""), str(getattr(project, "notes", "") or ""), environment_receipts)
        except Exception:
            logger.debug("Environment note failed", exc_info=True)
        actual_provider = str(adapter_options.get("model_provider") or "").strip().lower()
        if (
            str(result.backend_id or "").strip().lower() == str(adapter_options.get("fallback_backend") or "").strip().lower()
            and str(result.model or "").strip() == str(adapter_options.get("fallback_model") or "").strip()
        ):
            actual_provider = str(adapter_options.get("fallback_model_provider") or actual_provider).strip().lower()
        actual_backend = str(result.backend_id or backend).strip().lower()
        state = _dh()._update_execution(
            chat_id,
            job_id=job_id,
            runtime_scope=expected_scope,
            turn_response=response,
            queue_after_completion=success and not waiting and not audit_only,
            status=status,
            runtime_id=result.runtime_id,
            backend_id=result.backend_id,
            model=result.model,
            execution_session_id=result.execution_session_id,
            completed_at=utc_now_naive().isoformat(),
            summary=response[:2000],
            error=error,
            streamed_output="",
            activity_status=status,
            git_status_after=_dh()._git_status_snapshot(str(project.folder_location or "")),
            changes=changes,
            outcome=outcome,
            route_receipt=_dh()._route_receipt(
                metadata,
                assessment,
                backend=backend,
                model=model,
                adapter_options=adapter_options,
                complexity=complexity,
                actual={
                    "backend": actual_backend,
                    "provider": actual_provider,
                    "model": str(result.model or model),
                    "runtime": str(result.runtime_id or runtime_id),
                    **(
                        {
                            "reasoning_effort": str(adapter_options.get("reasoning_effort") or "medium"),
                            "service_tier": str(adapter_options.get("service_tier") or "standard"),
                        }
                        if actual_backend == "codex"
                        else {}
                    ),
                },
            ),
        )
        if state.get("job_id") != job_id or state.get("status") != status:
            return
        if state.get("turn_id") is None:
            _dh()._write_response(chat_id, None, response)
        if result.execution_session_id:
            from distr.core.kanban.project_execution import complete_execution_session

            if not waiting:
                complete_execution_session(result.execution_session_id, success=success, status=status,
                    error=error, output_packet={
                        'completion_review': outcome,
                        'status': status,
                        'success': success,
                        'summary': response,
                        'error': error,
                    }, merge_output_packet=True)
            else:
                complete_execution_session(result.execution_session_id, success=True, status="waiting",
                    error="", output_packet={
                        'status': 'waiting',
                        'summary': response,
                    }, merge_output_packet=True)
                try:
                    from distr.core.workflow.development_control import settle_finished_thread_time

                    settle_finished_thread_time(int(chat_id))
                except Exception:
                    pass
        if tool_event_id:
            finish_tool(
                tool_event_id,
                success=success,
                summary=response[:1000],
                detail=error,
                metadata={
                    "agent_name": "Development agent",
                    "worker_name": worker_identity.get("worker_name", ""),
                    "harness": actual_backend or worker_identity.get("harness", ""),
                    "model": str(result.model or worker_identity.get("model") or model or ""),
                },
            )
        if success:
            complete_turn(chat_id, turn_id=turn_id, display_text=response)
        else:
            terminal_turn(chat_id, "turn_failed", turn_id=turn_id, summary=response.split("\n\n", 1)[0] or error)
        if status in {"waiting", "blocked", "failed"}:
            try:
                from distr.core.tensology_notify import notify_thread_needs_attention

                notify_thread_needs_attention(
                    project_name=str(getattr(project, "name", "") or ""),
                    thread_title=str(metadata.get("board_ticket_title") or ""),
                    status=status,
                    summary=response,
                    chat_id=int(chat_id),
                )
            except Exception:
                logger.debug("Could not show desktop notification for thread %s", chat_id, exc_info=True)
        if status == "completed" and success and not waiting and not audit_only and git_change_count:
            from distr.core.kanban.thread_lane_tracking import track_work_finished

            track_work_finished(chat_id, started_at=lane_tracking_started_at)
        if (
            status == "completed"
            and success
            and not waiting
            and not audit_only
            and not state.get("followup_completion_pending")
        ):
            _schedule_direct_proposal_reply_draft(int(chat_id), int(state.get("turn_id") or chat_id))
        if (
            bool((adapter_options or {}).get("unload_when_done"))
            and str((adapter_options or {}).get("model_provider") or "").lower() == "ollama"
        ):
            _dh()._unload_ollama_model(model)
        if not waiting and success and not audit_only:
            if state.get("followup_completion_pending"):
                from distr.core.workflow.queued_submissions import recover_completed_followup

                recover_completed_followup(chat_id)
            else:
                _dh()._start_next_queued_instruction(chat_id)
    except DevelopmentScopeChanged as exc:
        hold_result(str(exc))
    except Exception as exc:
        if scope_changed:
            hold_result(_DIRECT_RESULT_HELD)
            return
        cancelled = isinstance(exc, TurnCancelled)
        status = "cancelled" if cancelled else "failed"
        message = "Stopped by the user." if cancelled else str(exc) or "The development agent failed to start."
        details = {} if cancelled else {
            "error": message,
            "turn_response": message,
            "outcome": {
                "backend_id": backend,
                "runtime_id": "",
                "success": False,
                "tool_counts": {},
                "git_change_count": 0,
                "summary": message[:2000],
            },
        }
        try:
            state = _dh()._update_execution(
                chat_id, job_id=job_id, startup_scope=expected_scope if not runtime_started else None,
                runtime_scope=expected_scope if runtime_started else None,
                status=status, completed_at=utc_now_naive().isoformat(), summary=message,
                activity_status=status, **details,
            )
        except DevelopmentScopeChanged as scope_error:
            hold_result(str(scope_error))
            return
        if state.get("job_id") != job_id or state.get("status") != status:
            return
        if cancelled:
            if tool_event_id:
                update_event(tool_event_id, status="cancelled", summary=message)
            if turn_id is not None:
                terminal_turn(chat_id, "turn_cancelled", turn_id=turn_id, summary=message)
            return
        if state.get("turn_id") is None:
            _dh()._write_response(chat_id, None, message)
        if tool_event_id:
            finish_tool(tool_event_id, success=False, summary=message, detail=message)
        terminal_turn(chat_id, "turn_failed", turn_id=turn_id, summary=message)


def _owned_automation_schedule_from_prompt(prompt: str, current: dict[str, Any]) -> dict[str, Any] | None:
    text = str(prompt or "").strip().lower()
    prefix = re.match(
        r"^(?:please\s+)?(?:(?:change|set|make)\s+"
        r"(?:(?:the|this|its)\s+)?(?:schedule|run time|it)\s+(?:to|for)\s+"
        r"|(?:run|schedule)\s+(?:it\s+)?(?=(?:every|once|hourly|daily|weekly|monthly|weekday|weekdays|at|on)\b))",
        text,
    )
    if not prefix:
        return None
    lowered = text[prefix.end():].rstrip(".!")
    if re.search(r"[\n.!?;]", lowered):
        return None
    time_value = str(current.get("time") or "09:00")
    match = re.search(r"(?:\bat\s+|^)(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b", lowered)
    if match:
        hour = int(match.group(1))
        minute = int(match.group(2) or 0)
        suffix = str(match.group(3) or "")
        if suffix == "pm" and hour < 12:
            hour += 12
        elif suffix == "am" and hour == 12:
            hour = 0
        if hour > 23 or minute > 59:
            raise ValueError("Invalid schedule time.")
        time_value = f"{hour:02d}:{minute:02d}"
    timezone_name = str(current.get("timezone") or "")
    interval = re.search(r"\bevery\s+(\d+)\s*(seconds?|secs?|minutes?|mins?|hours?|hrs?)\b", lowered)
    if interval:
        value = int(interval.group(1))
        unit = interval.group(2)
        if unit.startswith(("hour", "hr")):
            value *= 60
            unit = "minutes"
        else:
            unit = "seconds" if unit.startswith("sec") else "minutes"
        return {"kind": "interval", "interval": value, "interval_unit": unit, "timezone": timezone_name}
    one_time_day = re.search(r"\b(today|tomorrow)\b", lowered)
    explicit_date = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b", lowered)
    if "once" in lowered or one_time_day or explicit_date:
        if explicit_date:
            run_date = datetime.strptime(explicit_date.group(1), "%Y-%m-%d").date()
        elif one_time_day:
            run_date = (datetime.now() + timedelta(days=1 if one_time_day.group(1) == "tomorrow" else 0)).date()
        else:
            current_run_at = str(current.get("run_at") or "")
            run_date = datetime.fromisoformat(current_run_at.replace("Z", "+00:00")).date() if current_run_at else datetime.now().date()
        return {"kind": "once", "run_at": f"{run_date.isoformat()}T{time_value}", "timezone": timezone_name}
    if "weekday" in lowered or "monday to friday" in lowered:
        return {"kind": "weekly", "time": time_value, "days": "1,2,3,4,5", "timezone": timezone_name}
    day_map = {
        "monday": "1",
        "tuesday": "2",
        "wednesday": "3",
        "thursday": "4",
        "friday": "5",
        "saturday": "6",
        "sunday": "0",
    }
    named_day = next((number for name, number in day_map.items() if name in lowered), None)
    if named_day:
        return {"kind": "weekly", "time": time_value, "days": named_day, "timezone": timezone_name}
    if "hourly" in lowered or "every hour" in lowered:
        return {"kind": "hourly", "timezone": timezone_name}
    if "monthly" in lowered or "every month" in lowered:
        month_day = re.search(r"\b(?:day|on the)\s+(\d{1,2})(?:st|nd|rd|th)?\b", lowered)
        days = month_day.group(1) if month_day else str(current.get("days") or "1")
        return {"kind": "monthly", "time": time_value, "days": days, "timezone": timezone_name}
    if "daily" in lowered or "every day" in lowered:
        return {"kind": "daily", "time": time_value, "timezone": timezone_name}
    if match:
        kind = str(current.get("kind") or "daily")
        if kind == "once":
            current_run_at = str(current.get("run_at") or "")
            run_date = current_run_at.split("T", 1)[0] if "T" in current_run_at else datetime.now().date().isoformat()
            return {**current, "kind": "once", "run_at": f"{run_date}T{time_value}", "timezone": timezone_name}
        return {**current, "kind": kind, "time": time_value, "timezone": timezone_name}
    return None


def _handle_owned_automation_control(
    chat_id: int,
    prompt: str,
    metadata: dict[str, Any],
    *,
    assessment: dict[str, Any],
) -> dict[str, Any] | None:
    if assessment.get("source") == "automation_import_configuration":
        return None
    if str(metadata.get("source_type") or "").lower() != "automation":
        return None
    automation_id = str(metadata.get("source_ref") or "").strip()
    if not automation_id:
        return None
    from distr.core.automation.store import delete_automation, get_automation, update_automation
    from distr.core.chat_turns import complete_turn, latest_active_turn_id

    automation = get_automation(automation_id)
    if not automation:
        return None
    lowered = str(prompt or "").strip().lower()
    current_turn_id = int(latest_active_turn_id(chat_id) or 0)

    def reply(message: str) -> dict[str, str]:
        _dh()._write_response(chat_id, current_turn_id or None, message)
        if current_turn_id:
            complete_turn(chat_id, turn_id=current_turn_id, display_text=message)
        return {"message": message}

    with _dh().get_session() as db:
        root = db.get(Chat, int(chat_id))
        params = _chat_params(root.params) if root is not None else {}
        pending = params.get("automation_delete_confirmation")
    pending = pending if isinstance(pending, dict) else {}
    try:
        pending_expires_at = datetime.fromisoformat(str(pending.get("expires_at") or ""))
    except ValueError:
        pending_expires_at = None
    pending_valid = bool(
        pending.get("automation_id") == automation_id
        and pending_expires_at is not None
        and pending_expires_at > utc_now_naive()
    )

    def clear_pending_confirmation() -> None:
        with _dh().get_session() as db:
            selected = db.get(Chat, int(chat_id))
            if selected is None:
                return
            selected_params = _chat_params(selected.params)
            selected_params.pop("automation_delete_confirmation", None)
            selected.params = json.dumps(selected_params, ensure_ascii=False, default=str)
            db.commit()

    if pending and not pending_valid:
        clear_pending_confirmation()
        pending = {}
    confirms_pending = bool(
        pending_valid
        and current_turn_id > int(pending.get("requested_turn_id") or 0)
        and (
            re.fullmatch(r"(?:yes|confirm(?:ed)?)(?:[, ]+(?:delete|remove)(?:\s+(?:it|(?:this|the) (?:automation|schedule|scheduled task)))?)?[.!]?", lowered)
        )
    )
    if confirms_pending:
        deleted = delete_automation(automation_id)
        return {
            "status": "completed" if deleted else "failed",
            "direct": True,
            "execution_mode": "automation_control",
            "automation_control": "delete",
            "automation_id": automation_id,
            "deleted": deleted,
        }
    if pending_valid and current_turn_id > int(pending.get("requested_turn_id") or 0):
        rejected = bool(
            lowered in {"no", "cancel", "do not delete", "don't delete", "keep it"}
            or re.search(r"\b(no|cancel|keep)\b.*\b(delete|remove|schedule|automation|it)\b", lowered)
        )
        clear_pending_confirmation()
        if rejected:
            return {
                "status": "completed",
                "direct": True,
                "execution_mode": "automation_control",
                "automation_control": "delete_cancelled",
                "automation_id": automation_id,
                **reply("Deletion cancelled. The scheduled task is still available."),
            }
    control = re.fullmatch(
        r"(?:please\s+)?(delete|remove|pause|resume|unpause)\s+"
        r"(?:(?:this|the|my)\s+)?(?:schedule|automation|scheduled task)[.!]?",
        lowered,
    )
    action = control.group(1) if control else ""
    if action in {"delete", "remove"}:
        with _dh().get_session() as db:
            root = db.get(Chat, int(chat_id))
            if root is None:
                raise LookupError("Automation thread not found.")
            params = _chat_params(root.params)
            params["automation_delete_confirmation"] = {
                "automation_id": automation_id,
                "requested_turn_id": current_turn_id,
                "expires_at": (utc_now_naive() + timedelta(minutes=5)).isoformat(),
            }
            root.params = json.dumps(params, ensure_ascii=False, default=str)
            db.commit()
        message = "Please confirm in a new message that you want to delete this scheduled task and its thread."
        return {
            "status": "waiting",
            "direct": True,
            "execution_mode": "automation_control",
            "automation_control": "delete_confirmation",
            "automation_id": automation_id,
            **reply(message),
        }
    if action == "pause":
        updated = update_automation(automation_id, status="paused")
        return {"status": "completed", "direct": True, "execution_mode": "automation_control",
                "automation": updated, **reply("This scheduled task is paused.")}
    if action in {"resume", "unpause"}:
        updated = update_automation(automation_id, status="active")
        return {"status": "completed", "direct": True, "execution_mode": "automation_control",
                "automation": updated, **reply("This scheduled task is active again.")}
    if re.fullmatch(r"(?:please\s+)?run\s+(?:(?:it|this\s+(?:schedule|automation|task))\s+)?now[.!]?", lowered):
        from distr.core.automation_orchestrator import dispatch_automation_to_current_chat

        return dispatch_automation_to_current_chat(automation, manual=True)
    schedule = _owned_automation_schedule_from_prompt(prompt, automation.get("schedule") or {})
    if schedule is not None:
        updated = update_automation(automation_id, schedule=schedule)
        return {"status": "completed", "direct": True, "execution_mode": "automation_control",
                "automation": updated, **reply("The schedule has been updated.")}
    return None


def dispatch_development_prompt(
    chat_id: int,
    prompt: str,
    *,
    routing_assessment: dict[str, Any] | None = None,
    attachments: list[dict[str, Any]] | None = None,
    skill_ids: list[str] | None = None,
    use_playwright: bool = False,
    autonomy_override: str | None = None,
    dispatch_async: bool = True,
    save_prompt: bool = False,
    queued_followup: dict | None = None,
    telegram_proposal_approval: tuple[str, int] | None = None,
    retry_dispatch_owner: str | None = None,
) -> dict[str, Any]:
    clean = str(prompt or "").strip()
    if not clean:
        raise ValueError("A development instruction is required.")
    project, metadata, ticket_id, board_id = _dh()._project_and_scope(int(chat_id))
    from distr.core.incoming.media import required_thread_attachments
    from distr.core.incoming.proposals import restore_reviewed_thread_merge_attachments

    restore_reviewed_thread_merge_attachments(int(chat_id), int(project.id))
    source_attachments = required_thread_attachments(int(chat_id))
    if metadata.get("source_type") == "plan_workspace":
        raise ValueError("Use the Plan conversation for planning edits. Plan threads cannot dispatch application code changes.")
    with _dh().get_session() as db:
        root = db.get(Chat, int(chat_id))
        raw_autonomy = autonomy_override or root.autonomy_level or "full"
    from distr.core.workflow.development_threads import normalize_autonomy_level

    autonomy_level = normalize_autonomy_level(raw_autonomy)
    if autonomy_level is None:
        raise ValueError(
            f"Unsupported Development autonomy level {str(raw_autonomy)!r}; "
            "expected full, goal, orchestrate, plan or approval."
        )
    if autonomy_level == "goal":
        # Goal threads (Tensology approvals, composer "Goal") dispatch exactly
        # like full autonomy; goal tracking lives in development_control.
        autonomy_level = "full"
    previous = _dh().development_execution_state(chat_id)
    previous_mode = previous.get('work_mode')
    recovery = None
    original_request = clean
    if previous.get("interrupted") and clean.lower().rstrip(".!") in {"resume", "continue", "resume interrupted work"}:
        from distr.core.turn_runtime.contracts import TurnScope
        from distr.core.turn_runtime.recovery import RecoveryJournal

        previous_turn_id = _execution_record_id(previous.get("turn_id"))
        previous_session_id = _execution_record_id(previous.get("execution_session_id"))
        if not previous_turn_id or not previous_session_id or not previous.get("job_id"):
            raise ValueError("The interrupted turn has no durable recovery checkpoint.")
        with _dh().get_session() as db:
            original_turn_id = _execution_record_id(previous.get("recovery_original_turn_id")) or previous_turn_id
            previous_turn = db.get(Chat, original_turn_id)
            if previous_turn is None or previous_turn.parent_id != chat_id or not previous_turn.input:
                raise ValueError("The original request is unavailable in this Development thread.")
            clean = previous_turn.input
        RecoveryJournal.load(
            previous_session_id,
            scope=TurnScope(
                chat_id=int(chat_id), project_id=int(project.id), board_id=board_id,
                ticket_id=ticket_id, project_folder=str(project.folder_location or ""),
            ),
            turn_id=previous_turn_id,
        )
        recovery = {
            "resume_session_id": previous_session_id,
            "resume_turn_id": previous_turn_id,
            "untrusted_external_input": bool(previous.get("recovery_untrusted_input")),
        }
        if previous.get("autonomy_level") == "plan":
            autonomy_level = "plan"
        attachments = [*(attachments or []), *(previous.get("recovery_attachments") or [])]
        use_playwright = use_playwright or bool(previous.get("recovery_use_playwright"))
    bounded = str((routing_assessment or {}).get("bounded_automation") or "").strip()
    audit_only = _audit_only_request(clean, bounded_automation=bounded) or (
        previous_mode == 'audit'
        and not bounded
        and clean.strip().lower().rstrip('.!') in {'continue', 'carry on', 'go on', 'yes', 'ok'}
    )
    if audit_only:
        autonomy_level = 'plan'
    if autonomy_level != 'plan':
        from distr.core.planning.prerequisites import require_plan_prerequisites
        require_plan_prerequisites(ticket_id, chat_id=chat_id, project_id=project.id, board_id=board_id)
    from distr.core.chat_turns import latest_active_turn_id, start_tool

    turn_id = None if save_prompt else latest_active_turn_id(int(chat_id))
    job_id = uuid.uuid4().hex
    assessment = dict(routing_assessment or {})
    if recovery:
        recovery["untrusted_external_input"] |= assessment.get("operational_state") == "external_untrusted"
    if not save_prompt:
        control_result = _dh()._handle_owned_automation_control(int(chat_id), clean, metadata, assessment=assessment)
        if control_result is not None:
            return control_result
    from distr.core.workflow.execution_mode import assess_development_request, choose_development_execution_mode

    persistent_attachments = _dh()._linked_ticket_attachments(ticket_id)
    persistent_attachments.extend(source_attachments)
    turn_attachments = _dh()._safe_turn_attachments(
        [*(attachments or []), *persistent_attachments],
        project_folder=str(project.folder_location or ""),
    )
    if not assessment and not recovery:
        assessment = assess_development_request(
            clean, has_images=any(str(item.get("mime_type") or "").startswith("image/") for item in turn_attachments),
        )

    # Workflows only run when the caller already chose a named workflow_id
    # (threads/studio → dispatch_work_item). Auto-wrap into managed class
    # workflows is retired: every prompt/ticket continues as a direct turn.
    execution_mode = choose_development_execution_mode(clean, assessment=assessment)
    if execution_mode.get("policy") == "proposal-scope-v1":
        assessment.pop("proposal_scope", None)
        assessment["complexity"] = execution_mode["complexity"]
    assessment["execution_mode_decision"] = execution_mode

    # Skills are auto-matched from the original prompt at submit; any failure means "no skill", never a blocked turn.
    explicit_skill_ids: list[str] = []
    turn_skill_ids: list[str] = []
    skill_recommendation = ""
    try:
        from distr.core.skills.catalog import filter_known_skill_ids, infer_skills_for_ticket

        explicit_skill_ids = filter_known_skill_ids(list(skill_ids or []))[:12]
        turn_skill_ids = list(explicit_skill_ids)
        if not turn_skill_ids:
            # Fill gaps: route skills inferred from the ticket/prompt into CLI harness context.
            inferred = infer_skills_for_ticket(
                "\n".join(part for part in (clean, str((metadata or {}).get("ticket_title") or "")) if part),
                limit=5,
            )
            turn_skill_ids = filter_known_skill_ids(list(inferred or []))[:12]
        from distr.core.capabilities_pack import recommend_design_skills

        recommended, skill_recommendation = recommend_design_skills(
            "\n".join(part for part in (clean, str((metadata or {}).get("ticket_title") or "")) if part)
        )
        for skill_id in filter_known_skill_ids(recommended):
            if skill_id not in turn_skill_ids and len(turn_skill_ids) < 12:
                turn_skill_ids.append(skill_id)
    except Exception:
        logger.debug("Skill auto-match failed for chat %s; continuing without skills", chat_id, exc_info=True)
        turn_skill_ids = list(explicit_skill_ids)
        skill_recommendation = ""
    selected_route = _dh()._route(project, metadata, assessment, board_id=board_id, autonomy_level=autonomy_level)
    backend, model, adapter_options, complexity = selected_route
    if metadata.get("worktree") is not None:
        from distr.core.project_cli_backends.ide_handoff import is_ide_backend

        if is_ide_backend(backend):
            raise DevelopmentExecutionBusy("A separate Git worktree requires a direct CLI backend.")
    folder = str(project.folder_location or "")
    git_status_before = previous.get("git_status_before") if recovery else _dh()._git_status_snapshot(folder)
    git_untracked_before = previous.get("git_untracked_before") if recovery else _git_untracked_fingerprints(folder, git_status_before)
    prompt_metadata = {"skill_ids": explicit_skill_ids} if save_prompt and explicit_skill_ids else {}
    if save_prompt and retry_dispatch_owner:
        prompt_metadata["retry_dispatch_owner"] = retry_dispatch_owner
    execution = _dh()._update_execution(
        int(chat_id),
        job_id=job_id,
        expected_scope=development_scope_identity(project.id,metadata,chat_id=int(chat_id)),
        resume_job_id=str(previous["job_id"]) if recovery else None,
        new_prompt=original_request if save_prompt else None,
        new_prompt_metadata=prompt_metadata or None,
        expected_autonomy=str(raw_autonomy).strip().lower() if save_prompt else None,
        queued_followup=queued_followup,
        telegram_proposal_approval=telegram_proposal_approval,
        status="initializing",
        backend_id=backend,
        model=model,
        project_id=int(project.id),
        board_id=board_id,
        turn_id=turn_id,
        started_at=utc_now_naive().isoformat(),
        error="",
        summary="",
        streamed_output="",
        activity_status="thinking",
        execution_mode_decision=execution_mode,
        runtime_id="cli_harness",
        git_status_before=git_status_before,
        git_untracked_before=git_untracked_before,
        git_fingerprints_before=previous.get("git_fingerprints_before") if recovery else _git_dirty_fingerprints(folder, git_status_before),
        git_head_before=previous.get("git_head_before") if recovery else _dh()._git_head(folder),
        autonomy_level=autonomy_level,
        recovery_attachments=turn_attachments,
        recovery_use_playwright=bool(use_playwright),
        recovery_untrusted_input=(
            recovery["untrusted_external_input"] if recovery else assessment.get("operational_state") == "external_untrusted"
        ),
        recovery_original_turn_id=original_turn_id if recovery else None,
        work_mode='audit' if audit_only else 'implementation',
        route_receipt={
            **_dh()._route_receipt(
                metadata,
                assessment,
                backend=backend,
                model=model,
                adapter_options=adapter_options,
                complexity=complexity,
            ),
            "turn_skill_ids": list(turn_skill_ids),
            "turn_skills_auto": not explicit_skill_ids,
        },
    )
    try:
        if save_prompt:
            turn_id = execution["turn_id"]
            record_chat_audit_event(chat_id=int(chat_id), chat_row_id=turn_id, role="user", content=original_request)
        tool_event_id, _, _ = start_tool(
            int(chat_id),
            "development_agent",
            turn_id=turn_id,
            title="Queued",
            summary="Queued, waiting on the execution session and timer.",
            metadata={"source": "development", "job_id": job_id},
        )
        kwargs = {
            "chat_id": int(chat_id),
            "turn_id": turn_id,
            "job_id": job_id,
            "project": project,
            "metadata": metadata,
            "ticket_id": ticket_id,
            "board_id": board_id,
            "prompt": clean,
            "assessment": assessment,
            "selected_route": selected_route,
            "attachments": turn_attachments,
            "skill_ids": turn_skill_ids,
            "skill_recommendation": skill_recommendation,
            "use_playwright": bool(use_playwright),
            "autonomy_level": autonomy_level,
            "tool_event_id": tool_event_id,
        }
        if recovery:
            kwargs["recovery"] = recovery
        if dispatch_async:
            threading.Thread(
                target=lambda: asyncio.run(_dh()._run_execution(**kwargs)),
                name=f"development-agent-{chat_id}",
                daemon=True,
            ).start()
    except Exception as exc:
        if not execution.get("followup_start"):
            raise
        message = "Could not start the Development worker."
        _dh()._update_execution(chat_id, job_id=job_id, scope_lost=True, status="failed",
                          completed_at=utc_now_naive().isoformat(), summary=message,
                          error=message, activity_status="failed")
        raise DevelopmentExecutionBusy(message) from exc
    if not dispatch_async:
        asyncio.run(_dh()._run_execution(**kwargs))
        execution = _dh().development_execution_state(int(chat_id))
    return {**execution, "direct": True, "id": execution.get("execution_session_id") or job_id}


def _record_proactive_stop(chat_id: int, expected_session_id: int, turn_id: int) -> bool:
    from distr.core.orchestrator_proactive import proactive_development_execution

    with _dh().get_session() as db:
        if db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        root = db.get(Chat, chat_id)
        if root is None or root.parent_id is not None:
            return False
        metadata = development_thread_metadata(root)
        scope = _development_execution_scope(db, root, metadata)
        state = proactive_development_execution(db, root, scope, metadata.get("proactive_dispatch"))
        if (not state or not state.get("can_stop") or state.get("turn_id") != turn_id
                or state.get("execution_session_id") != expected_session_id):
            return False
        params = _chat_params(root.params)
        params["development"]["proactive_stop_turn_id"] = turn_id
        root.params = json.dumps(params, ensure_ascii=False, default=str)
        db.commit()
        return True


def exact_development_stop_target(state: dict[str, Any]) -> dict[str, int] | None:
    active = ACTIVE_EXECUTION_STATUSES | {"paused"} if state.get("direct") is False else ACTIVE_EXECUTION_STATUSES
    if (str(state.get("status") or "").lower() not in active or state.get("completed_at")
            or state.get("stop_pending") is True or state.get("can_stop") is False):
        return None
    if state.get("direct") is False:
        field, value = "workflow_run_id", state.get("id")
    elif state.get("origin") == "proactive_orchestrator" and state.get("can_stop"):
        field, value = "execution_session_id", state.get("execution_session_id")
    elif state.get("runtime_id") == "cli_harness" and state.get("cli_stop_available") is True:
        field, value = "execution_session_id", state.get("execution_session_id")
    elif state.get("runtime_id") == "native":
        field, value = "turn_id", state.get("turn_id")
    else:
        return None
    return {field: value} if type(value) is int and value > 0 else None


def stop_development_execution(chat_id: int, *, expected_session_id: int | None = None,
                               expected_workflow_run_id: int | None = None,
                               expected_turn_id: int | None = None) -> dict[str, Any]:
    state = _dh().development_execution_state(int(chat_id))
    if expected_workflow_run_id is not None:
        from distr.core.workflow.dispatcher import cancel_run

        stopped = bool(
            _dh().exact_development_stop_target(state) == {"workflow_run_id": expected_workflow_run_id}
            and cancel_run(expected_workflow_run_id, workflow_id=state["workflow_id"], expected_chat_id=chat_id, cancel_source="operator")
        )
        return {"stopped": stopped, "stop_requested": stopped}
    if expected_turn_id is not None:
        from distr.core.turn_runtime import cancel_active_turn

        requested = bool(
            _dh().exact_development_stop_target(state) == {"turn_id": expected_turn_id}
            and cancel_active_turn(chat_id, expected_turn_id=expected_turn_id)
        )
        return {"stopped": False, "stop_requested": requested}
    if state.get("origin") == "proactive_orchestrator" or expected_session_id is not None:
        from distr.core.project_cli_backends.registry import terminate_backend_process
        from distr.core.turn_runtime import cancel_active_turn

        requested = False
        if (state.get("runtime_id") == "cli_harness" and state.get("cli_stop_available") is True
                and _dh().exact_development_stop_target(state) == {"execution_session_id": expected_session_id}):
            requested = cancel_active_turn(chat_id, expected_turn_id=state["turn_id"])
            if requested:
                terminate_backend_process(
                    state["project_id"], state["backend_id"], board_id=state["board_id"],
                    execution_id=expected_session_id, execution_kind="development_session",
                )
            return {"stop_requested": requested, "stopped": False}
        if (state.get("origin") == "proactive_orchestrator" and state.get("can_stop")
                and expected_session_id == state.get("execution_session_id")
                and _record_proactive_stop(int(chat_id), expected_session_id, state["turn_id"])):
            requested = terminate_backend_process(
                state["project_id"], state["backend_id"], board_id=state["board_id"],
                execution_id=expected_session_id, execution_kind="proactive",
            )
        return {**state, "stop_requested": requested, "stopped": False}
    cancelled_workflow = False
    try:
        from distr.core.db.workflow import AutoWorkflowRun
        from distr.core.workflow.dispatcher import cancel_run

        with _dh().get_session() as db:
            root = db.get(Chat, int(chat_id))
            scope = _development_execution_scope(db, root, development_thread_metadata(root)) if root else None
            active_runs = (
                _scoped_development_runs(db, int(chat_id), scope)
                .filter(AutoWorkflowRun.status.in_(["running", "waiting"]))
                .order_by(AutoWorkflowRun.id.desc())
                .all()
            )
            run_ids = [int(row.id) for row in active_runs]
        for run_id in run_ids:
            cancelled_workflow = cancel_run(run_id, cancel_source="operator") or cancelled_workflow
    except Exception:
        pass

    if str(state.get("status") or "").lower() not in ACTIVE_EXECUTION_STATUSES:
        if cancelled_workflow:
            try:
                from distr.core.workflow.development_control import pause_thread_time

                pause_thread_time(int(chat_id))
            except Exception:
                pass
            return {**state, "stopped": True, "workflow_cancelled": True}
        return {**state, "stopped": False}
    from distr.core.chat_turns import terminal_turn
    from distr.core.project_cli_backends.registry import terminate_backend_process
    from distr.core.turn_runtime import cancel_active_turn

    cooperative_stop = cancel_active_turn(int(chat_id))
    scoped_cli = state.get("cli_stop_available") is True
    process_stop = terminate_backend_process(
        int(state.get("project_id") or -int(chat_id)),
        str(state.get("backend_id") or "pi"),
        board_id=int(state["board_id"]) if state.get("board_id") is not None else None,
        execution_id=state["execution_session_id"] if scoped_cli else int(chat_id),
        execution_kind="development_session" if scoped_cli else "development",
    )
    session_id = state.get("execution_session_id")
    if session_id:
        try:
            from distr.core.kanban.project_execution import complete_execution_session

            complete_execution_session(
                int(session_id),
                success=False,
                error="Stopped by the user.",
                status="cancelled",
            )
        except Exception:
            pass
    updated = _dh()._update_execution(
        int(chat_id),
        job_id=str(state.get("job_id") or "") or None,
        status="cancelled",
        completed_at=utc_now_naive().isoformat(),
        summary="Stopped by the user.",
    )
    if not session_id:
        updated.pop("execution_session_id", None)
    terminal_turn(
        int(chat_id),
        "turn_cancelled",
        turn_id=int(state["turn_id"]) if state.get("turn_id") else None,
        summary="Stopped by the user.",
    )
    try:
        from distr.core.workflow.development_control import pause_thread_time

        pause_thread_time(int(chat_id))
    except Exception:
        pass
    return {
        **updated,
        "direct": True,
        "stopped": cooperative_stop or process_stop or cancelled_workflow,
        "workflow_cancelled": cancelled_workflow,
    }
