"""Development harness module: routing_and_context."""
from __future__ import annotations
from dataclasses import replace
import json
import logging
import mimetypes
from pathlib import Path
from types import SimpleNamespace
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
_DIRECT_SCOPE_CHANGED = "The Development project, board or ticket changed before work started. Review its scope and retry."
_DIRECT_RESULT_HELD = ("The Development project, board or ticket changed while the worker was running. "
                       "Review the original project for any changes before retrying.")
def _direct_scope_board(db, root, metadata):
    from distr.core.db.kanban import KanbanTicket
    from distr.core.db.workflow import DevelopmentWorkItem
    from distr.core.workflow.development_sidebar import board_key_for
    ticket_id = metadata.get("ticket_id")
    board = development_board(db, ticket_id=ticket_id, board_key=metadata.get("board_key"))
    if root.is_archived or (board and board.archived):
        raise DevelopmentScopeChanged(_DIRECT_SCOPE_CHANGED)
    item = db.query(DevelopmentWorkItem).filter_by(chat_id=root.id).first()
    ticket = db.get(KanbanTicket, ticket_id) if ticket_id is not None else None
    keys = (metadata.get("board_key"), item.board_key if item else None)
    board_key = board_key_for(board)
    if ticket_id is not None and (
        metadata.get("board_provider") == "tensology"
        or any(str(key or "").startswith("tensology:") for key in keys)
    ):
        external_key = str(keys[0] or "")
        reference = metadata.get("board_ticket_key")
        project_key = external_key.removeprefix("tensology:")
        if (not external_key.startswith("tensology:") or not project_key.isdecimal()
                or not board or not ticket or not item
                or metadata.get("board_provider") != "tensology" or item.board_provider != "tensology"
                or keys[1] != external_key or not reference or item.ticket_key != reference
                or ticket.external_source != "tensology" or ticket.external_id != reference
                or ticket.source_chat_id != root.id or item.local_ticket_id != ticket.id
                or item.project_id != root.project_id):
            raise DevelopmentScopeChanged(_DIRECT_SCOPE_CHANGED)
        effective_project = ticket.linked_project_id if ticket.linked_project_id is not None else board.default_project_id
        if effective_project != root.project_id:
            raise DevelopmentScopeChanged(_DIRECT_SCOPE_CHANGED)
        return board
    local_scope = any(str(key or "").startswith("decisions:") for key in keys)
    if not local_scope:
        local_scope = bool(str(board_key or "").startswith("decisions:") and (
            (item and item.local_ticket_id is not None) or (ticket and ticket.source_chat_id == root.id)
        ))
    if not local_scope or (ticket_id is None and (item is None or item.local_ticket_id is None)):
        return board
    if (not ticket or not board_key or not board_key.startswith("decisions:")
            or any(key and key != board_key for key in keys)
            or ticket.source_chat_id != root.id
            or (item is not None and (item.local_ticket_id != ticket.id or item.project_id != root.project_id))):
        raise DevelopmentScopeChanged(_DIRECT_SCOPE_CHANGED)
    effective_project = ticket.linked_project_id if ticket.linked_project_id is not None else board.default_project_id
    if effective_project != root.project_id:
        raise DevelopmentScopeChanged(_DIRECT_SCOPE_CHANGED)
    return board
def _direct_record_owns_scope(db, root, metadata, execution):
    try:
        board = _direct_scope_board(db, root, metadata)
    except (TypeError, ValueError):
        return False
    return "board_id" not in execution or execution["board_id"] == (board.id if board else None)
def _require_direct_dispatch_scope(db, root, expected_scope, board_id):
    metadata = development_thread_metadata(root)
    if development_scope_identity(root.project_id, metadata, chat_id=root.id) != expected_scope:
        raise DevelopmentScopeChanged(_DIRECT_SCOPE_CHANGED)
    board = _direct_scope_board(db, root, metadata)
    project = db.get(Project, root.project_id) if root.project_id is not None else None
    if (board.id if board else None) != board_id or (
        root.project_id is not None and (project is None or project.deleted_at is not None)
    ):
        raise DevelopmentScopeChanged(_DIRECT_SCOPE_CHANGED)
def _direct_job_can_start(chat_id, job_id, expected_scope, board_id):
    with _dh().get_session() as db:
        root = db.get(Chat, chat_id)
        if root is None or root.parent_id is not None:
            return False
        metadata = development_thread_metadata(root)
        execution = metadata.get("execution") or {}
        if execution.get("job_id") != job_id or execution.get("status") not in ACTIVE_EXECUTION_STATUSES:
            return False
        _dh()._require_direct_dispatch_scope(db, root, expected_scope, board_id)
        if metadata.get("worktree") is not None:
            from distr.core.workflow.development_worktree import resolve_development_worktree
            project = db.get(Project, root.project_id)
            try:
                resolve_development_worktree(project.folder_location if project else None, metadata["worktree"])
            except ValueError as exc:
                raise DevelopmentScopeChanged(str(exc)) from exc
        return True
def _project_and_scope(chat_id: int) -> tuple[Any, dict[str, Any], int | None, int | None]:
    project_snapshot = None
    with _dh().get_session() as db:
        root = db.get(Chat, int(chat_id))
        if root is None or root.parent_id is not None or not development_thread_metadata(root):
            raise LookupError("Development thread not found.")
        metadata = dict(development_thread_metadata(root))
        ticket_id = int(metadata["ticket_id"]) if metadata.get("ticket_id") is not None else None
        board = _direct_scope_board(db, root, metadata)
        board_id = int(board.id) if board else None
        project = db.get(Project, int(root.project_id)) if root.project_id is not None else None
        if root.project_id is not None and (project is None or project.deleted_at is not None):
            raise DevelopmentScopeChanged(_DIRECT_SCOPE_CHANGED)
        title = root.title or "Development"
        if project is not None:
            configured_folder = str(project.folder_location or "").strip()
            if metadata.get("worktree") is not None:
                from distr.core.workflow.development_worktree import resolve_development_worktree
                try:
                    configured_folder = resolve_development_worktree(configured_folder, metadata["worktree"])
                except ValueError as exc:
                    raise DevelopmentScopeChanged("The thread's Git worktree is unavailable or changed.") from exc
            folder = Path(configured_folder).expanduser() if configured_folder else _organized_work_folder(project.name or title)
            if configured_folder and not folder.is_dir():
                raise ValueError("The linked project folder is unavailable.")
            project_snapshot = SimpleNamespace(
                id=int(project.id),
                name=project.name or title,
                folder_location=str(folder.resolve()),
                coding_backend=project.coding_backend or "pi",
                coding_backend_model=project.coding_backend_model or "",
                notes=project.notes or "",
            )
    if project_snapshot is not None:
        return project_snapshot, metadata, ticket_id, board_id
    folder = _organized_work_folder(title)
    return (
        SimpleNamespace(
            id=-int(chat_id),
            name=title,
            folder_location=str(folder.resolve()),
            coding_backend="pi",
            coding_backend_model="",
        ),
        metadata,
        ticket_id,
        board_id,
    )
def resolve_orchestrator_model_route() -> tuple[str, str, dict[str, Any]] | None:
    """Resolve the active conversational chat agent's model for Thread Orchestrator Mode.

    The conversational chat agent IS the orchestrator, separate from Low/Medium/High
    coding models in Auto settings.
    """
    from distr.core.db import ChatAgent, Settings
    from distr.core.agent_groups import orchestrator_id
    from distr.core.settings import load_settings_from_db
    from distr.core.turn_runtime.model_registry import normalize_native_provider, supports_native_provider
    provider = ""
    model = ""
    agent_name = ""
    agent_role = ""
    try:
        with _dh().get_session() as db:
            oid = orchestrator_id(db)
            agent = db.get(ChatAgent, int(oid)) if oid else None
            if agent is not None:
                provider = str(agent.provider or "").strip()
                model = str(agent.model_name or "").strip()
                agent_name = str(agent.name or "").strip()
                agent_role = str(agent.role or "").strip()
            if not provider or not model:
                settings_row = db.query(Settings).first()
                if settings_row is not None:
                    provider = provider or str(
                        getattr(settings_row, "conversational_llm_provider", None)
                        or getattr(settings_row, "agent_provider", None)
                        or ""
                    ).strip()
                    model = model or str(
                        getattr(settings_row, "conversational_llm_model", None)
                        or getattr(settings_row, "agent_model", None)
                        or ""
                    ).strip()
    except Exception:
        logger.debug("Could not load orchestrator ChatAgent", exc_info=True)
    if not provider or not model:
        try:
            settings = load_settings_from_db()
            provider = provider or str(
                settings.get("conversational_llm_provider")
                or settings.get("agent_provider")
                or ""
            ).strip()
            model = model or str(
                settings.get("conversational_llm_model")
                or settings.get("agent_model")
                or ""
            ).strip()
        except Exception:
            logger.debug("Could not load fallback conversational settings", exc_info=True)
    norm_provider = normalize_native_provider(provider) if provider else ""
    if not norm_provider or not model or model.lower() == "auto" or not supports_native_provider(norm_provider):
        return None
    opts: dict[str, Any] = {
        "model_provider": norm_provider,
        "required_capabilities": ["tools", "files"],
    }
    if agent_name:
        opts["orchestrator_agent_name"] = agent_name
    if agent_role:
        opts["orchestrator_agent_role"] = agent_role
    return "native", model, opts


def _route(
    project: Any,
    metadata: dict[str, Any],
    assessment: dict[str, Any],
    *,
    board_id: int | None = None,
    autonomy_level: str = "full",
) -> tuple[str, str, dict[str, Any], str]:
    from distr.core.kanban.ticket_policy import resolve_ticket_cli_route
    from distr.core.project_cli_backends import normalize_backend_id

    model_route = metadata.get("model_route") if isinstance(metadata.get("model_route"), dict) else {}
    mode = str(model_route.get("route_mode") or "auto").strip().lower()
    complexity = str(assessment.get("complexity") or "medium").strip().lower()
    if complexity not in {"low", "medium", "high"}:
        complexity = "medium"
    adapter_options = {
        "reasoning_effort": str(model_route.get("reasoning_effort") or "medium"),
        "service_tier": str(model_route.get("service_tier") or "standard"),
        "required_capabilities": ["tools", "files"],
    }
    if str(autonomy_level or "").strip().lower() == "orchestrate" and mode != "manual":
        orch_route = resolve_orchestrator_model_route()
        if orch_route is not None:
            orch_backend, orch_model, orch_opts = orch_route
            return orch_backend, orch_model, {**adapter_options, **orch_opts}, complexity
    pinned_backend = normalize_backend_id(model_route.get("backend") or "") if mode == "manual" else ""
    local_sel = _dh().resolve_local_harness_selection(model_route.get("backend")) if mode == "manual" else None
    if mode == "manual" and local_sel:
        pinned_backend = normalize_backend_id(local_sel["backend"])
        model = str(local_sel["model"])
        available = _dh().local_harness_model_is_available(model)
        adapter_options = {
            **adapter_options,
            "model_provider": local_sel["provider"],
            "local_harness_preset": local_sel["local_harness_preset"],
            "keep_alive": "5m",
            "unload_when_done": True,
            "local_harness_available": available,
        }
        return pinned_backend, model, adapter_options, complexity
    if mode == "manual":
        if pinned_backend not in {"pi", "cursor", "codex", "claude_code"}:
            pinned_backend = "pi"
        provider = str(model_route.get("provider") or "").strip().lower()
        model = str(model_route.get("model_name") or "auto").strip() or "auto"
        if not provider:
            if pinned_backend == "codex":
                provider = "openai"
            elif pinned_backend == "claude_code":
                provider = "anthropic"
            elif pinned_backend == "pi":
                try:
                    from distr.core.pi_preflight import resolve_coding_cli_config

                    provider, _, _ = resolve_coding_cli_config(int(project.id) if int(project.id) > 0 else None)
                    provider = str(provider or "ollama").strip().lower()
                except Exception:
                    provider = "ollama"
        if provider:
            adapter_options["model_provider"] = provider
        model = hosted_cli_model_or_auto(pinned_backend, provider, model) or "auto"
        return pinned_backend, model, adapter_options, complexity

    studio_preview = assessment.get("route_source") == "studio_preview"
    assessed = assessment.get("route") if not studio_preview and isinstance(assessment.get("route"), dict) else {}
    if board_id is None:
        resolved = resolve_ticket_cli_route(project, complexity)
    else:
        from distr.core.db.kanban import KanbanBoard

        with _dh().get_session() as db:
            resolved = resolve_ticket_cli_route(project, complexity, board=db.get(KanbanBoard, board_id))
    backend = str(
        assessed.get("backend") or resolved.get("backend") or project.coding_backend or "pi"
    ).strip().lower()
    backend = normalize_backend_id(backend)
    model = str(
        assessed.get("model") or resolved.get("model") or project.coding_backend_model or "auto"
    ).strip() or "auto"
    signals = assessment.get("signals")
    if not assessed and isinstance(signals, list) and "vision" in signals:
        model = "auto"
    if assessed.get("model_provider"):
        adapter_options["model_provider"] = str(assessed["model_provider"]).strip().lower()
    elif resolved.get("model_provider"):
        adapter_options["model_provider"] = str(resolved["model_provider"]).strip().lower()
    elif backend in {"codex", "openai"}:
        adapter_options["model_provider"] = "openai"
    elif backend in {"claude", "claude_code", "anthropic"}:
        adapter_options["model_provider"] = "anthropic"
    elif backend == "pi":
        try:
            from distr.core.pi_preflight import resolve_coding_cli_config

            provider, _, _ = resolve_coding_cli_config(int(project.id) if int(project.id) > 0 else None)
            adapter_options["model_provider"] = str(provider or "ollama").strip().lower()
        except Exception:
            adapter_options["model_provider"] = "openrouter" if model.lower().endswith(":free") else "ollama"
    fallback_backend = str(
        assessed.get("fallback_backend") or resolved.get("fallback_backend") or ""
    ).strip().lower()
    fallback_model = str(assessed.get("fallback_model") or resolved.get("fallback_model") or "").strip()
    if not fallback_backend or not fallback_model:
        try:
            from distr.core.kanban.tier_fallback import default_fallback_for_tier
            from distr.core.settings import load_settings_from_db

            filled = default_fallback_for_tier(complexity, load_settings_from_db())
            if filled:
                fallback_backend = str(filled.get("backend") or "").strip().lower()
                fallback_model = str(filled.get("model") or "").strip()
                if filled.get("model_provider") and not assessed.get("fallback_model_provider"):
                    assessed = dict(assessed)
                    assessed["fallback_model_provider"] = filled["model_provider"]
        except Exception:
            logger.debug("Could not default a blank tier fallback", exc_info=True)
    if fallback_backend and fallback_model:
        adapter_options["fallback_backend"] = fallback_backend
        adapter_options["fallback_model"] = fallback_model
        fallback_provider = str(
            assessed.get("fallback_model_provider") or resolved.get("fallback_model_provider") or ""
        ).strip().lower()
        if not fallback_provider:
            if fallback_backend in {"codex", "openai"}:
                fallback_provider = "openai"
            elif fallback_backend in {"claude", "claude_code", "anthropic"}:
                fallback_provider = "anthropic"
            elif fallback_backend == "pi":
                try:
                    from distr.core.pi_preflight import infer_project_model_provider, resolve_coding_cli_config

                    configured_provider, _, _ = resolve_coding_cli_config(
                        int(project.id) if int(project.id) > 0 else None
                    )
                    fallback_provider = infer_project_model_provider(configured_provider, fallback_model)
                except Exception:
                    fallback_provider = "openrouter" if fallback_model.lower().endswith(":free") else "ollama"
        if fallback_provider:
            adapter_options["fallback_model_provider"] = fallback_provider
    if backend == "codex":
        reasoning = assessed.get("codex_reasoning_effort") or resolved.get("codex_reasoning_effort")
        service_tier = assessed.get("codex_service_tier") or resolved.get("codex_service_tier")
        if reasoning:
            adapter_options["reasoning_effort"] = reasoning
        if service_tier:
            adapter_options["service_tier"] = service_tier
    return backend, model, adapter_options, complexity


def _route_receipt(
    metadata: dict[str, Any],
    assessment: dict[str, Any],
    *,
    backend: str,
    model: str,
    adapter_options: dict[str, Any],
    complexity: str,
    actual: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Capture requested, selected, and actual routing without changing routing policy."""
    model_route = metadata.get("model_route") if isinstance(metadata.get("model_route"), dict) else {}
    laya = assessment.get("laya") if isinstance(assessment.get("laya"), dict) else {}
    route_mode = str(model_route.get("route_mode") or "auto").strip().lower()
    provider = str(adapter_options.get("model_provider") or "").strip().lower()
    selected = {
        "backend": str(backend or "").strip().lower(),
        "provider": provider,
        "model": str(model or "auto").strip() or "auto",
        "reasoning_effort": str(adapter_options.get("reasoning_effort") or "medium"),
        "service_tier": str(adapter_options.get("service_tier") or "standard"),
        "source": "manual_pin" if route_mode == "manual" else str(assessment.get("decision_engine") or "policy"),
    }
    fallback = {
        "backend": str(adapter_options.get("fallback_backend") or "").strip().lower(),
        "provider": str(adapter_options.get("fallback_model_provider") or "").strip().lower(),
        "model": str(adapter_options.get("fallback_model") or "").strip(),
    }
    reason = str(assessment.get("reason") or "")
    studio_preview = assessment.get("route_source") == "studio_preview"
    preview_route = assessment.get("route")
    preview_backend = preview_route.get("backend") if isinstance(preview_route, dict) else None
    if route_mode == "manual" and (studio_preview or not reason):
        reason = f"This thread is pinned to {selected['backend']}."
    elif (studio_preview and preview_backend != backend) or (not reason and assessment.get("decision_engine")):
        reason = f"The current routing policy selected {selected['backend']} for {complexity} complexity."
    execution_tier: dict[str, Any] = {}
    try:
        from distr.core.laya_runtime import classify_execution_tier

        trust_profile: dict[str, Any] | None = None
        project_key = str(metadata.get("project_name") or metadata.get("project_id") or "").strip()
        if project_key:
            try:
                from distr.core.trust.earned_autonomy import EarnedAutonomyStore

                with EarnedAutonomyStore() as store:
                    trust_profile = store.trust_profile(project_key, str(laya.get("domain") or "general"))
            except Exception:
                trust_profile = None

        execution_tier = classify_execution_tier(
            laya if laya.get("used") else assessment,
            complexity=complexity,
            file_count_hint=int(assessment.get("file_count_hint") or 0),
            trust_profile=trust_profile,
        )
    except Exception:
        execution_tier = {}

    return {
        "complexity": complexity,
        "execution_tier": execution_tier,
        "decision_engine": str(assessment.get("decision_engine") or "heuristic"),
        "decision_reason": reason,
        "laya": {
            "mode": str(laya.get("mode") or "off"),
            "used": bool(laya.get("used")),
            "confidence": laya.get("confidence"),
            "fallback_reason": str(laya.get("fallback_reason") or ""),
        },
        "configured": {
            "route_mode": route_mode,
            "backend": str(model_route.get("backend") or "").strip().lower(),
            "provider": str(model_route.get("provider") or "").strip().lower(),
            "model": str(model_route.get("model_name") or "").strip(),
            "reasoning_effort": str(model_route.get("reasoning_effort") or "medium"),
            "service_tier": str(model_route.get("service_tier") or "standard"),
        },
        "selected": selected,
        "actual": dict(actual or {}),
        "fallback": fallback if fallback["backend"] or fallback["model"] else {},
    }


def _metadata_with_runtime_identity(
    metadata: dict[str, Any],
    *,
    backend: str,
    model: str,
    adapter_options: dict[str, Any],
    runtime_id: str = "",
) -> dict[str, Any]:
    """Project the resolved route into the context visible to the agent."""
    model_route = metadata.get("model_route") if isinstance(metadata.get("model_route"), dict) else {}
    return {
        **metadata,
        "active_runtime_identity": {
            "agent": str(adapter_options.get("orchestrator_agent_name") or "Decisions Development agent"),
            "orchestrator_role": str(adapter_options.get("orchestrator_agent_role") or ""),
            "provider": str(adapter_options.get("model_provider") or "").strip().lower(),
            "model": str(model or "auto").strip() or "auto",
            "turn_runtime": str(runtime_id or "runtime-selected").strip().lower(),
            "routing_backend": str(backend or "").strip().lower(),
            "route_mode": str(model_route.get("route_mode") or "auto").strip().lower(),
        },
    }


def _runtime_identity_text(metadata: dict[str, Any]) -> str:
    identity = metadata.get("active_runtime_identity")
    if not isinstance(identity, dict):
        return ""
    rows = [
        f"Agent: {identity.get('agent') or 'Decisions Development agent'}",
        f"Provider: {identity.get('provider') or 'runtime-selected'}",
        f"Model: {identity.get('model') or 'runtime-selected'}",
        f"Turn runtime: {identity.get('turn_runtime') or 'runtime-selected'}",
        f"Configured routing backend: {identity.get('routing_backend') or 'runtime-selected'}",
        f"Route mode: {identity.get('route_mode') or 'auto'}",
    ]
    return (
        "Active runtime identity for this turn:\n"
        + "\n".join(rows)
        + "\nWhen asked about your provider, model, or execution identity, answer from this block. "
        "Do not infer it from project notes or earlier messages. The turn runtime and configured routing backend are not the model provider. "
        "Do not expand, reinterpret, or invent descriptions for these identifiers."
    )



def _ticket_lane_scope_line(metadata: dict[str, Any]) -> str:
    ticket_id = metadata.get("ticket_id")
    try:
        ticket_id = int(ticket_id) if ticket_id is not None else None
    except (TypeError, ValueError):
        ticket_id = None
    if ticket_id is None:
        return ""
    from distr.core.kanban.lane_history import current_ticket_lane, recent_lane_history_for_ticket

    lane = current_ticket_lane(ticket_id) or metadata.get("board_ticket_lane") or ""
    if not lane:
        return ""
    history = recent_lane_history_for_ticket(ticket_id, limit=5)
    recent = "; ".join(
        f"{(row.get('from_lane') or 'created')}→{row.get('to_lane')}"
        for row in history
        if isinstance(row, dict)
    )
    suffix = f" Recent lane history: {recent}." if recent else ""
    return f"Ticket lane: {lane}.{suffix}"


def _agent_instruction(chat_id: int, prompt: str, metadata: dict[str, Any], *, autonomy_level: str, project: Any = None) -> str:
    from distr.core.chat_agents import agent_instructions
    from distr.core.incoming.source_context import thread_source_instructions
    from distr.core.turn_runtime.context import DEVELOPMENT_RESPONSE_GUIDANCE
    from distr.core.turn_runtime.environment_note import project_notes_block

    try:
        notes_block = project_notes_block(project) if project is not None else ""
    except Exception:
        logger.debug("Project notes block failed", exc_info=True)
        notes_block = ""

    history = ChatService.get_chat_history(int(chat_id))
    if history and history[-1].get("role") == "user" and str(history[-1].get("content") or "").strip() == prompt.strip():
        history = history[:-1]
    transcript = []
    remaining = 24000
    for item in reversed(history[-24:]):
        text = str(item.get("content") or "").strip()
        if not text or remaining <= 0:
            continue
        text = text[-min(len(text), remaining, 4000):]
        remaining -= len(text)
        transcript.append(f"{str(item.get('role') or 'context').title()}: {text}")
    transcript.reverse()
    scope = [
        f"Board: {metadata.get('board_key')}" if metadata.get("board_key") else "",
        f"Thread ticket: {metadata.get('board_ticket_key') or metadata.get('ticket_id')}" if metadata.get("board_ticket_key") or metadata.get("ticket_id") else "",
        _ticket_lane_scope_line(metadata),
        (
            f"Automation control: {metadata.get('source_ref')}. This thread owns that scheduled task. "
            "Treat requests referring to this schedule or this automation as targeting that exact automation, "
            "using the server-bound automation control when available to inspect, edit, pause, resume, run, or delete it."
            if str(metadata.get("source_type") or "").lower() == "automation" and metadata.get("source_ref")
            else ""
        ),
    ]
    mode_instruction = (
        "Work in plan-only mode. Inspect and reason with tools, but do not modify project files."
        if autonomy_level == "plan"
        else "Work as the active IDE coding agent. Inspect, edit, run checks, and continue until this request is genuinely handled or a user decision is required."
    )
    bounded = str(metadata.get("bounded_automation") or "").strip()
    if _audit_only_request(prompt, bounded_automation=bounded) or (
        metadata.get('work_mode') == 'audit' and not bounded
    ):
        mode_instruction = (
            "Audit-only mode. Inspect the existing work and return evidence and gaps. "
            "Do not edit files, repair defects, commit, push, deploy, send messages or start another engine. "
            "Older implementation or deployment requests in the history are background, not current authorization. "
            "Stop after the audit report and wait for explicit repair authorization."
        )
    selected_skills = [str(skill_id).strip() for skill_id in (metadata.get("turn_skill_ids") or []) if str(skill_id).strip()]
    recommendation = str(metadata.get("skill_recommendation") or "").strip()
    if selected_skills and recommendation:
        skill_instruction = (
            recommendation
            + " Skills for this turn: "
            + ", ".join(selected_skills)
            + ". Read each exact skill with read_harness_skill before acting, then apply its instructions. Do not search or list the skill catalog first."
        )
    elif selected_skills:
        skill_instruction = (
            ("Skills auto-matched for this turn (skip any that clearly do not fit the request): "
             if metadata.get("turn_skills_auto") else "Skills selected by the user for this turn: ")
            + ", ".join(selected_skills)
            + ". Read each exact skill with read_harness_skill before acting, then apply its instructions. Do not search or list the skill catalog first."
        )
    else:
        skill_instruction = ""
    attachments = []
    for item in metadata.get("turn_attachments") or []:
        attachment = (
            f"- {item.get('name') or Path(str(item.get('path') or '')).name} "
            f"({item.get('mime_type') or 'application/octet-stream'}): {item.get('path')}"
        )
        excerpt = str(item.get("extracted_text") or item.get("transcript") or "").strip()[:1500]
        if excerpt:
            attachment += f"\n  extracted_text: {excerpt}"
        attachments.append(attachment)
    return "\n\n".join(
        part
        for part in (
            "[DECISIONS DEVELOPMENT THREAD]\n"
            f"{mode_instruction}\n"
            "Use the project tools directly, as in a normal coding IDE. "
            "This Development thread is the ticket and the current work item. Work on it directly. "
            "Do not create another ticket, issue, or ticket file unless the user explicitly asks for a separate work item. "
            "Use direct execution for compact work. When deterministic instruction analysis selects a workflow, keep this thread as the owner and run the workflow orchestrator as its sub-agent. "
            "A direct modification request is authorization to implement it. Do not finish by offering to make the requested change or asking which obvious project target to use when repository and runtime evidence identify it. When cosmetic details are omitted, make the smallest conventional implementation and report what you chose.",
            "Completion evidence: run each required test, build, lint or browser check as a separate command. "
            "Preserve failures (including pipelines); do not turn a failing check into success with tail or true. "
            "A tool finishing is not verification. Report failed, missing and skipped checks explicitly. "
            "Only claim deployed when this turn has authoritative deployment evidence. "
            "Stay within this project's scope; another site's code or shared data requires explicit authorization.",
            DEVELOPMENT_RESPONSE_GUIDANCE,
            _runtime_identity_text(metadata),
            agent_instructions(chat_id),
            thread_source_instructions(chat_id),
            notes_block,
            skill_instruction,
            "\n".join(item for item in scope if item),
            "Conversation context since the latest context checkpoint:\n" + "\n\n".join(transcript) if transcript else "",
            "Current user instruction:\n" + prompt,
            "Attached files for this turn:\n" + "\n".join(attachments) if attachments else "",
        )
        if part
    )


def _ticket_file_extracted_text(record) -> str:
    """Return stored extracted text for a ticket file from record.json or a sibling transcript."""
    path = Path(str(getattr(record, "file_path", "") or "")).expanduser()
    if not path.is_file():
        return ""
    sidecar = path.with_name(path.name + ".record.json")
    try:
        if sidecar.is_file():
            import json
            payload = json.loads(sidecar.read_text())
            text = str(payload.get("extracted_text") or payload.get("transcript") or "").strip()
            if text:
                return text[:1500]
    except (OSError, ValueError, TypeError):
        pass
    transcript = path.with_name(path.name + ".transcript.txt")
    try:
        if transcript.is_file():
            return transcript.read_text(encoding="utf-8", errors="replace").strip()[:1500]
    except OSError:
        return ""
    return ""


def _linked_ticket_attachments(ticket_id: int | None) -> list[dict[str, Any]]:
    if ticket_id is None:
        return []
    from distr.core.db.kanban import KanbanTicket

    with _dh().get_session() as db:
        ticket = db.get(KanbanTicket, int(ticket_id))
        if ticket is None:
            return []
        return [
            {
                "name": str(record.filename or Path(str(record.file_path or "attachment")).name),
                "path": str(record.file_path or ""),
                "mime_type": mimetypes.guess_type(str(record.filename or record.file_path or ""))[0]
                or "application/octet-stream",
                "size": Path(str(record.file_path or "")).expanduser().stat().st_size
                if Path(str(record.file_path or "")).expanduser().is_file()
                else 0,
                **(
                    {"extracted_text": extracted}
                    if (extracted := _ticket_file_extracted_text(record))
                    else {}
                ),
            }
            for record in ticket.files
            if str(record.file_path or "").strip()
        ]


def _safe_turn_attachments(
    raw_items: list[dict[str, Any]] | None,
    *,
    project_folder: str = "",
) -> list[dict[str, Any]]:
    roots = [(Path.home() / ".decisions" / "workspaces" / "projects").resolve(strict=False)]
    if str(project_folder or "").strip():
        roots.append(Path(project_folder).expanduser().resolve(strict=False))
    attachments: list[dict[str, Any]] = []
    seen: set[Path] = set()
    # A message snapshot can legitimately contain a large collection of media.
    # Keep one bounded payload, but do not silently truncate normal ticket sets.
    for raw in (raw_items or [])[:250]:
        if not isinstance(raw, dict) or not raw.get("path"):
            continue
        path = Path(str(raw["path"])).expanduser().resolve(strict=False)
        snapshots = (Path.home() / '.decisions/workspaces/boards').resolve(strict=False)
        is_snapshot = path.is_relative_to(snapshots) and len(path.relative_to(snapshots).parts) > 2 and path.relative_to(snapshots).parts[1] == 'intake'
        if path in seen or not path.is_file() or not (is_snapshot or any(root == path or root in path.parents for root in roots)):
            continue
        seen.add(path)
        attachments.append(
            {
                "name": str(raw.get("name") or path.name)[:255],
                "path": str(path),
                "mime_type": str(raw.get("mime_type") or "application/octet-stream")[:120],
                "size": int(raw.get("size") or path.stat().st_size),
                "trust": str(raw.get("trust") or "")[:80],
                **({"transcript": str(raw["transcript"])} if raw.get("transcript") else {}),
                **({"extracted_text": str(raw["extracted_text"])} if raw.get("extracted_text") else {}),
            }
        )
    return attachments


def _write_response(chat_id: int, turn_id: int | None, response: str) -> None:
    if turn_id is None:
        ChatService.append_assistant_notice(int(chat_id), response)
        return
    with _dh().get_session() as db:
        turn = db.get(Chat, int(turn_id))
        root = db.get(Chat, int(chat_id))
        if turn is None or root is None or int(turn.parent_id or 0) != int(chat_id):
            return
        turn.response = response
        turn.modified_date = utc_now_naive()
        root.modified_date = utc_now_naive()
        db.commit()


