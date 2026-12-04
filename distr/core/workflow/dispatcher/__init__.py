"""
StepDispatcher — step execution engine.

Validates config → assembles context → executes action → records result → pushes websocket.
Extracted from _dispatch_step() in service.py and _execute_step_directly() in workflow.py.

**Validates: Requirements 1, 2, 5, 8, 9**
"""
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

from distr.core.db import get_session
from distr.core.db.time import utc_now_naive
from distr.core.workflow_engine.context_assembly import WorkflowRunContext
from distr.core.db.workflow import (
    AutoWorkflow, AutoWorkflowStep, AutoWorkflowRun,
    AutoWorkflowStepResult,
)
from distr.core.workflow.context_limits import truncate_step_summary
from distr.core.kanban.result_packet import (
    create_initial_result_packet_for_run,
)
from distr.core.kanban.ticket_audit import append_ticket_audit_entry
from distr.core.kanban.lifecycle import DELIVERY_DONE_LANE
from distr.core.workflow.risk_and_audit import (
    infer_risk_profile,
    build_audit_gates,
    validation_rules_for_risk,
    enforce_validation_requirements,
)
from distr.core.workflow.chat_trace import record_workflow_chat_event
from distr.core.workflow.step_validator import (
    build_step_config,
    validate_before_dispatch as _validate_step,
)
from distr.core.workflow.runtime_contract import (
    accepts_step_result,
    build_step_preflight,
    emit_step_activity,
    lock_step_result_run,
    should_pause_after_step,
)
try:
    from distr.gui.web.workflow_events import increment_workflow_updated
except Exception:  # pragma: no cover - tests may stub distr.gui.web
    def increment_workflow_updated(*args, **kwargs):
        return None

try:
    from distr.gui.web.kanban_events import increment_kanban_updated
except Exception:  # pragma: no cover - tests may stub distr.gui.web
    def increment_kanban_updated(*args, **kwargs):
        return None

logger = logging.getLogger(__name__)

DEFAULT_RUN_SETTINGS = {
    "execution_mode": "sequential",
    "concurrency_scope": "project",
    "max_parallel_tickets": 3,
    "branch_per_ticket": True,
    # ON by default so Telegram pre-work approve fires for Development + WorkIntake.
    "human_checkpoints": True,
}



# ── Re-exports from modularized dispatcher package ──
from distr.core.workflow.dispatcher.packet_quality import (
    _E2E_SMOKE_SLUGS,
    _RunContext,
    _active_runs,
    _clear_workflow_thread_env,
    _finalize_result_packet_for_terminal_run,
    _initializing_runs,
    _is_e2e_smoke_workflow,
    _isolated_step_lock,
    _isolated_steps_in_progress,
    _maybe_auto_dispatch_terminal_ui_correction,
    _packet_has_failed_ui_quality_validation,
    _record_packet_ui_quality_validation,
    _run_project_id,
    _run_requires_terminal_ui_quality,
    _runs_lock,
    _scope_developer_context_to_run,
    _set_workflow_thread_env,
    _terminal_ui_correction_snapshot,
    _update_workflow_thread_step,
    _workflow_run_settings,
    _workflow_thread_env,
    _wte_lock,
    build_workflow_run_receipt,
    get_current_workflow_env,
    should_refresh_auto_model_policy,
    workflow_run_context_is_current,
    workflow_run_occupies_execution_slot,
)
from distr.core.workflow.dispatcher.recovery import (
    _auto_resume_interrupted_runs,
    _cancel_linked_execution_sessions,
    _cleanup_orphaned_runs_on_startup,
    _cleanup_run,
    _enter_controlled_restart_recovery,
    _reconcile_terminal_execution_sessions,
    _recover_queued_ide_report,
    _saved_queued_ide_report,
)
from distr.core.workflow.dispatcher.finalization import (
    _deliver_run_reply,
    _finalize_development_chat_turn,
    _finalize_operator_control,
    _finalize_terminal_run,
    _publish_saved_workflow_turn,
    _record_terminal_receipt,
    _recover_terminal_receipt,
    _terminal_reply_review_unavailable,
)
from distr.core.workflow.dispatcher.ticket_queue import (
    _clear_workflow_env,
    _complete_ticket_queue_handoff,
    _maybe_auto_start_next_queued_ticket,
    _queue_already_advanced,
    _queue_handoff_matches,
    _queued_run_scope_error,
    _recheck_queued_run_scope,
    _record_ticket_queue_hold,
    _stop_queued_run_if_scope_changed,
    _ticket_group_common_metadata,
    _ticket_queue_handoff_scope,
    append_workflow_ticket_group,
    start_workflow_ticket_group,
)
from distr.core.workflow.dispatcher.run_start import (
    _dispatch_workflow_step,
    cancel_run,
    cancel_step,
    execute_step,
    start_workflow_run,
)
from distr.core.workflow.dispatcher.continuations import (
    _approved_workflow_matches,
    _handle_run_briefing_response,
    _handle_step_review_response,
    _recheck_approved_step_dispatch,
    _resume_worker_needs_input,
    _stop_approved_workflow_if_scope_changed,
    _stop_changed_approved_workflow,
    approve_pre_execution_step,
    complete_run,
    continue_waiting_step,
    restart_owner_block_reason,
    restart_resume_block_reason,
    workflow_accepts_worker_result,
)
from distr.core.workflow.dispatcher.step_dispatcher import (
    StepDispatcher,
)
