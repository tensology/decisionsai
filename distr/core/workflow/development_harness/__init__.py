"""Direct, conversation-first execution for Development threads (package facade)."""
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
    revert_development_hunk,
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
from .turn_receipts import (
    _schedule_direct_proposal_reply_draft,
    collect_turn_action_receipts,
    record_turn_trust_receipt,
)
from .execution import (
    _handle_owned_automation_control,
    _owned_automation_schedule_from_prompt,
    _record_proactive_stop,
    _run_execution,
    dispatch_development_prompt,
    exact_development_stop_target,
    stop_development_execution,
)
