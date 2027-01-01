"""Registry and adapters for project coding CLI backends (package facade)."""
from __future__ import annotations

import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor, wait
import io
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import uuid

from distr.core.project_cli_backends.base import (
    BackendStatus,
    BackendTaskResult,
    EventCallback,
    ProjectCliBackend,
    ProjectTask,
)
from distr.core.project_cli_backends.contracts import BackendCapabilities
from distr.core.project_cli_backends.timing import ollama_model_loaded, resolve_worker_timing

from ._runtime import reg as _reg

logger = logging.getLogger("distr.core.project_cli_backends.registry")

from .proposals import (
    PI_JSONL_STREAM_LIMIT,
    PI_WORKFLOW_REPORT_FINALIZATION_TIMEOUT_SECONDS,
    ProposalValidationError,
    _PROPOSAL_FLAGS,
    _PROPOSAL_MAX_IMAGE_BYTES,
    _PROPOSAL_MAX_IMAGE_PIXELS,
    _PROPOSAL_MAX_INPUT,
    _PROPOSAL_MAX_OUTPUT,
    _PROPOSAL_MAX_TOTAL_IMAGE_BYTES,
    _QUEUED_WORKER_SCOPE_INTERVAL,
    _WorkerScopeChanged,
    _proposal_command,
    _proposal_images,
    _proposal_preflight,
    _send_pi_proposal,
)
from .process_registry import (
    DEFAULT_BACKEND_ID,
    _BACKEND_STATUS_CACHE,
    _BACKEND_STATUS_CACHE_LOCK,
    _BACKEND_STATUS_CACHE_TTL_SECONDS,
    _BACKEND_STATUS_TOTAL_TIMEOUT_SECONDS,
    _ONE_SHOT_PROCESSES,
    _ONE_SHOT_PROCESS_LOCK,
    _abort_oneshot_process,
    _clear_oneshot_process,
    _confirm_spawned_execution,
    _confirm_ticket_execution_started,
    _find_oneshot_key,
    _kill_owned_worker_group,
    _normalize_board_id,
    _oneshot_key,
    _register_oneshot_process,
    _task_execution_id,
    _task_execution_kind,
    abort_backend_process,
    backend_process_registered,
    terminate_backend_process,
)
from .mcp_and_env import (
    DEV_MCP_SERVER_NAME,
    _BoundedCliOutput,
    _CURSOR_DEV_MCP_ENV,
    _claude_dev_mcp_args,
    _codex_dev_mcp_args,
    _compact_cli_output,
    _cursor_api_key,
    _cursor_auth_ready,
    _cursor_dev_mcp_install,
    _cursor_dev_mcp_remove,
    _cursor_mcp_keys,
    _cursor_mcp_recover,
    _cursor_mcp_state_dir,
    _decisions_api_base,
    _dev_mcp_server_spec,
    _dev_tool_env,
    _dev_tools_enabled,
    _emit,
    _enabled_dev_tool_names,
    _enriched_cli_env,
    apply_project_venv,
    project_venv_for_worker,
    worker_test_command,
    _first_executable,
    _internal_api_token,
    _missing_required_tools_error,
    _preferred_model_error,
    _toml_str,
    _version_for,
    _with_internal_token,
)
from .pi_helpers import (
    _CALLBACK_BLOCKER_RE,
    _READ_ONLY_SNAPSHOT_IGNORES,
    _SANDBOX_RESULT_INSTRUCTION,
    _STATUS_SYNONYMS,
    _StatusMatch,
    _WORKER_RESULT_CONTRACT,
    _check_cli_progress,
    _cli_progress_watch,
    _completion_contract_error,
    _describe_exit,
    _extract_report_status,
    _finalize_pi_workflow_session,
    _git_status_short,
    _pi_message_text,
    _pi_print_command,
    _pi_workflow_report_error,
    _pi_workflow_session_id,
    _strip_sandbox_callback_blockers,
    _workflow_report_error,
    _workspace_state_delta,
    _workspace_state_snapshot,
)
from .backends import (
    AntigravityBackend,
    ClaudeCodeBackend,
    ClineBackend,
    CodexBackend,
    CodexIdeBackend,
    CursorBackend,
    CursorIdeBackend,
    DeepSeekHarnessBackend,
    HermesAgentBackend,
    IdeHandoffBackend,
    OneShotCliBackend,
    OpenCodeBackend,
    PiBackend,
    WarpAgentBackend,
)
from .runner import (
    _compact_execution_event,
    _compact_execution_value,
    _execution_event_message,
    _handoff_callback_metadata,
    _is_duplicate_progress_event,
    _live_assistant_text_delta,
    _loop_handoff_extra,
    _update_run_handoff_state,
    run_project_task,
)

_BACKENDS: dict[str, ProjectCliBackend] = {
    "pi": PiBackend(),
    "cursor": CursorBackend(),
    "cursor_ide": CursorIdeBackend(),
    "claude_code": ClaudeCodeBackend(),
    "codex": CodexBackend(),
    "codex_ide": CodexIdeBackend(),
    "antigravity": AntigravityBackend(),
    "warp": WarpAgentBackend(),
    "hermes_agent": HermesAgentBackend(),
    "cline": ClineBackend(),
    "opencode": OpenCodeBackend(),
    "deepseek_harness": DeepSeekHarnessBackend(),
}


def normalize_backend_id(value: str | None) -> str:
    backend_id = (value or "").strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "": DEFAULT_BACKEND_ID,
        "default": DEFAULT_BACKEND_ID,
        "claude": "claude_code",
        "claude-code": "claude_code",
        "claudecode": "claude_code",
        "cursor_cli": "cursor",
        "cursor_editor": "cursor",
        "cursor_extension": "cursor",
        "vscode_ide": "cursor_ide",
        "vscode": "cursor_ide",
        "dsh": "deepseek_harness",
        "deepseek_cli": "deepseek_harness",
        "vs_code": "cursor_ide",
        "visual_studio_code": "cursor_ide",
        "vscode_extension": "cursor_ide",
        "codex_cli": "codex",
        "openai_codex": "codex",
        "hermes": "hermes_agent",
        "hermes-agent": "hermes_agent",
        "hermes_agent": "hermes_agent",
        "nous_hermes": "hermes_agent",
        "cline_cli": "cline",
        "open_code": "opencode",
        "agy": "antigravity",
        "antigravity_cli": "antigravity",
        "oz": "warp",
        "warp_cli": "warp",
        "warp_agent": "warp",
    }
    backend_id = aliases.get(backend_id, backend_id)
    return backend_id if backend_id in _BACKENDS else DEFAULT_BACKEND_ID


def normalize_route_backend_id(value: str | None) -> str:
    """Normalize a Development route, including provider-backed Kilo via Pi."""
    raw = (value or "").strip().lower().replace("-", "_").replace(" ", "_")
    legacy_removed_backend = "ki" + "ro"
    return "kilocode" if raw in {"kilo", "kilocode", legacy_removed_backend} else normalize_backend_id(raw)


def get_backend(backend_id: str | None) -> ProjectCliBackend:
    return _BACKENDS[normalize_backend_id(backend_id)]


def resolve_backend_for_capabilities(
    required: set[str] | list[str] | tuple[str, ...],
    *,
    preferred_backend_id: str | None = None,
    require_ready: bool = True,
) -> ProjectCliBackend | None:
    """Select the first capable adapter, preferring the requested backend."""
    preferred = _reg().get_backend(preferred_backend_id) if preferred_backend_id else None
    ordered = ([preferred] if preferred else []) + [
        backend for backend in list_backends() if backend is not preferred
    ]
    for backend in ordered:
        if not backend.supports(required):
            continue
        if require_ready and not backend.setup_status().ready:
            continue
        return backend
    return None


def list_backends() -> list[ProjectCliBackend]:
    return list(_BACKENDS.values())


def get_backend_statuses(
    active_backend_id: str | None = None,
    *,
    refresh: bool = False,
    timeout_seconds: float = _BACKEND_STATUS_TOTAL_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Return backend readiness without serially blocking the UI.

    Several CLIs perform authentication/version subprocess checks. Running all
    of them in sequence previously froze the models/workflows surfaces for the
    sum of every subprocess timeout. Status probes now run concurrently behind
    a short shared deadline and a small TTL cache. A slow adapter is reported
    as ``checking`` while its last known state remains available.
    """
    active = normalize_backend_id(active_backend_id)
    backends = list_backends()
    now = time.monotonic()
    statuses_by_id: dict[str, dict[str, Any]] = {}
    pending_backends: list[ProjectCliBackend] = []
    with _BACKEND_STATUS_CACHE_LOCK:
        for backend in backends:
            cached = _BACKEND_STATUS_CACHE.get(backend.id)
            if not refresh and cached and (now - cached[0]) < _BACKEND_STATUS_CACHE_TTL_SECONDS:
                statuses_by_id[backend.id] = dict(cached[1])
            else:
                pending_backends.append(backend)

    if pending_backends:
        executor = ThreadPoolExecutor(
            max_workers=min(8, len(pending_backends)),
            thread_name_prefix="backend-status",
        )
        futures = {executor.submit(backend.setup_status): backend for backend in pending_backends}
        done, unfinished = wait(
            futures,
            timeout=max(0.1, float(timeout_seconds or _BACKEND_STATUS_TOTAL_TIMEOUT_SECONDS)),
        )
        completed_at = time.monotonic()
        for future in done:
            backend = futures[future]
            try:
                item = future.result().to_dict()
            except Exception as exc:
                item = BackendStatus(
                    id=backend.id,
                    name=backend.name,
                    installed=False,
                    ready=False,
                    state="error",
                    message=f"Readiness check failed: {type(exc).__name__}.",
                ).to_dict()
            with _BACKEND_STATUS_CACHE_LOCK:
                _BACKEND_STATUS_CACHE[backend.id] = (completed_at, dict(item))
            statuses_by_id[backend.id] = item
        for future in unfinished:
            backend = futures[future]
            future.cancel()
            with _BACKEND_STATUS_CACHE_LOCK:
                cached = _BACKEND_STATUS_CACHE.get(backend.id)
            if cached:
                item = dict(cached[1])
                item["stale"] = True
                item["readiness_check"] = "timed_out"
            else:
                item = BackendStatus(
                    id=backend.id,
                    name=backend.name,
                    installed=False,
                    ready=False,
                    state="checking",
                    message="Readiness check is still running; refresh shortly.",
                ).to_dict()
                item["readiness_check"] = "timed_out"
            statuses_by_id[backend.id] = item
        executor.shutdown(wait=False, cancel_futures=True)

    statuses = []
    for backend in backends:
        item = dict(statuses_by_id.get(backend.id) or {})
        item["description"] = backend.description
        item["active"] = backend.id == active
        statuses.append(item)
    return {"active_backend": active, "backends": statuses}


def get_project_backend_id(project: Any) -> str:
    return normalize_backend_id(getattr(project, "coding_backend", None))


