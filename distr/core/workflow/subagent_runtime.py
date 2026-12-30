"""Real execution runtime for Development thread subagents."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from distr.core.turn_runtime.contracts import (
    CancellationToken,
    ModelRoute,
    SteeringChannel,
    TurnCancelled,
    TurnRequest,
    TurnScope,
)
from distr.core.workflow.dev_delegate_tools import _DISALLOWED_DELEGATION_TARGETS

logger = logging.getLogger(__name__)

MAX_SUBAGENT_DEPTH = 2
MAX_CONCURRENT_SUBAGENTS = max(1, int(os.environ.get("DECISIONS_MAX_CONCURRENT_SUBAGENTS", "8") or 8))
MAX_SWARM_SUBAGENTS = max(6, int(os.environ.get("DECISIONS_MAX_SWARM_SUBAGENTS", "8") or 8))
DEFAULT_SUBAGENT_MAX_ITERATIONS = 15
ACTIVE_SUBAGENT_STATUSES = frozenset({"queued", "running", "waiting"})
ALLOWED_SUBAGENT_STATUSES = frozenset({"queued", "running", "waiting", "completed", "stopped", "failed"})


class SubagentCapacityError(ValueError):
    """Raised when a Development thread already has the maximum concurrent subagents."""


@dataclass
class _ActiveSubagent:
    chat_id: int
    subagent_id: str
    token: CancellationToken
    steering: SteeringChannel
    done_event: threading.Event = field(default_factory=threading.Event)
    read_only: bool = False
    worktree_path: str | None = None
    base_sha: str | None = None
    project_folder: str = ""
    runtime: Any = None


_active_lock = threading.Lock()
_active_runs: dict[str, _ActiveSubagent] = {}
_thread_spawn_locks_guard = threading.Lock()
_thread_spawn_locks: dict[int, threading.Lock] = {}


def _thread_spawn_lock(chat_id: int) -> threading.Lock:
    key = int(chat_id)
    with _thread_spawn_locks_guard:
        lock = _thread_spawn_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _thread_spawn_locks[key] = lock
        return lock


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _worktrees_root() -> Path:
    explicit = os.environ.get("DECISIONS_WORKTREES_DIR", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    return Path.home() / ".decisions" / "worktrees"


def _subagent_key(chat_id: int, subagent_id: str) -> str:
    return f"{int(chat_id)}:{str(subagent_id).strip()}"


def _parse_params(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    try:
        parsed = json.loads(raw or "{}")
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def list_subagents(chat_id: int) -> list[dict[str, Any]]:
    from distr.core.db import Chat, get_session

    with get_session() as db:
        chat = db.get(Chat, int(chat_id))
        if not chat:
            raise LookupError("Thread not found.")
        dev = _parse_params(chat.params).get("development")
        subs = dev.get("subagents") if isinstance(dev, dict) else None
        return [dict(item) for item in subs] if isinstance(subs, list) else []


def get_subagent(chat_id: int, subagent_id: str) -> dict[str, Any]:
    target_id = str(subagent_id or "").strip()
    for item in list_subagents(chat_id):
        if str(item.get("id") or "") == target_id:
            return item
    raise LookupError("Subagent not found.")


def _mutate_subagents(chat_id: int, mutator: Callable[[list[dict[str, Any]]], Any]) -> tuple[Any, list[dict[str, Any]]]:
    from distr.core.db import Chat, get_session

    with get_session() as db:
        if db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        chat = db.get(Chat, int(chat_id))
        if not chat:
            raise LookupError("Thread not found.")
        params = _parse_params(chat.params)
        dev = params.get("development")
        if not isinstance(dev, dict):
            dev = {}
        subs = dev.get("subagents")
        subs = [dict(item) for item in subs] if isinstance(subs, list) else []
        result = mutator(subs)
        dev["subagents"] = subs
        params["development"] = dev
        chat.params = json.dumps(params, ensure_ascii=False, default=str)
        db.commit()
        return result, [dict(item) for item in subs]


def _save_subagent(chat_id: int, record: dict[str, Any]) -> list[dict[str, Any]]:
    def _insert(subs: list[dict[str, Any]]) -> dict[str, Any]:
        subs.insert(0, dict(record))
        return record

    _, subs = _mutate_subagents(chat_id, _insert)
    return subs


def _update_subagent_record(chat_id: int, subagent_id: str, **fields: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    target_id = str(subagent_id or "").strip()

    def _apply(subs: list[dict[str, Any]]) -> dict[str, Any]:
        for item in subs:
            if str(item.get("id") or "") == target_id:
                for key, value in fields.items():
                    if value is not None:
                        item[key] = value
                item["updated_at"] = _utc_iso()
                return dict(item)
        raise LookupError("Subagent not found.")

    return _mutate_subagents(chat_id, _apply)


def _publish_subagent_event(chat_id: int, event_kind: str, subagent: dict[str, Any]) -> None:
    payload = {
        "event": "development_subagent_updated",
        "chat_id": int(chat_id),
        "kind": str(event_kind or "updated"),
        "subagent": dict(subagent),
    }
    try:
        from distr.gui.web.routes.chat import publish_chat_event_threadsafe

        publish_chat_event_threadsafe(payload)
    except Exception:
        logger.debug("Subagent chat websocket publish skipped", exc_info=True)
    try:
        from distr.core.events import ORCHESTRATION_EVENT, get_event_bus

        get_event_bus().publish(ORCHESTRATION_EVENT, payload)
    except Exception:
        logger.debug("Subagent orchestration bus publish skipped", exc_info=True)


def _resolve_subagent_route(
    project: Any,
    board: Any,
    task: str,
    *,
    complexity: str = "auto",
    backend: str = "",
    model_name: str = "",
) -> dict[str, str]:
    from distr.core.kanban.ticket_policy import resolve_ticket_cli_route
    from distr.core.project_cli_backends import normalize_backend_id
    from distr.core.workflow.execution_mode import assess_development_request

    clean_complexity = str(complexity or "auto").strip().lower()
    if clean_complexity not in {"low", "medium", "high"}:
        try:
            assessed = assess_development_request(task or "")
            clean_complexity = str(assessed.get("complexity") or "medium").strip().lower()
        except Exception:
            clean_complexity = "medium"
        if clean_complexity not in {"low", "medium", "high"}:
            clean_complexity = "medium"

    resolved = resolve_ticket_cli_route(project, clean_complexity, board=board)
    resolved_backend = normalize_backend_id(str(backend or resolved.get("backend") or "pi"))
    resolved_provider = str(resolved.get("model_provider") or "").strip().lower()
    resolved_model = str(model_name or resolved.get("model") or "auto").strip() or "auto"
    if backend:
        if resolved_backend == "codex":
            resolved_provider = "openai"
        elif resolved_backend == "claude_code":
            resolved_provider = "anthropic"
        elif resolved_backend == "cursor":
            resolved_provider = "cursor"
    if not resolved_provider:
        if resolved_backend == "codex":
            resolved_provider = "openai"
        elif resolved_backend == "claude_code":
            resolved_provider = "anthropic"
        elif resolved_backend == "pi" and "/" in resolved_model:
            resolved_provider = "openrouter"
    # Fix 5: When complexity routing (not an explicit antigravity request) resolves to
    # Antigravity for Gemini Neon, reroute via API-key Pi (OpenRouter or Google) so
    # Antigravity cross-harness ToS guard stays intact while high-tier subagents still run.
    if not backend and resolved_backend in _DISALLOWED_DELEGATION_TARGETS:
        model_low = resolved_model.lower()
        if "gemini-4-neon" in model_low or "gemini-neon" in model_low or clean_complexity == "high":
            api_provider, api_model = _resolve_gemini_neon_api_route()
            resolved_backend = "pi"
            resolved_provider = api_provider
            resolved_model = api_model

    return {
        "complexity": clean_complexity,
        "backend": resolved_backend,
        "provider": resolved_provider,
        "model_name": resolved_model,
    }


def _resolve_gemini_neon_api_route() -> tuple[str, str]:
    """Return (provider, model_name) for API-key Gemini Neon via Pi.

    Verified against live OpenRouter /api/v1/models and `pi --list-models`:
    - openrouter: google/gemini-4-neon
    - google: gemini-4-neon
    Prefers OpenRouter when an OpenRouter key is configured; falls back to
    Google when only a Google/Gemini API key is configured.
    """
    has_openrouter = bool(os.environ.get("OPENROUTER_API_KEY"))
    has_google = bool(os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"))
    if not has_openrouter:
        try:
            from distr.core.settings import get_settings

            settings = get_settings() or {}
            has_openrouter = bool(str(settings.get("openrouter_key") or "").strip())
            if not has_google:
                has_google = bool(str(settings.get("gemini_api_key") or settings.get("google_api_key") or "").strip())
        except Exception:
            pass
    if has_google and not has_openrouter:
        return "google", "gemini-4-neon"
    return "openrouter", "google/gemini-4-neon"


def _git_clean_env() -> dict[str, str]:
    env = os.environ.copy()
    for name in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    ):
        env.pop(name, None)
    return env


def _is_git_repo(folder: str) -> bool:
    if not folder or not Path(folder).is_dir():
        return False
    try:
        res = subprocess.run(
            ["git", "-C", str(folder), "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            timeout=5,
            env=_git_clean_env(),
            check=False,
        )
        return res.returncode == 0 and res.stdout.strip().lower() == "true"
    except Exception:
        return False


_worktree_pools: dict[str, Any] = {}
_worktree_pools_lock = threading.Lock()
_pooled_worktree_owners: dict[str, str] = {}
_worktree_base_shas: dict[str, str] = {}


def _get_worktree_pool(project_folder: str):
    """Return a per-repository WarmWorktreePool instance (lazy, thread-safe)."""
    from distr.core.trust.worktree_pool import WarmWorktreePool

    key = str(Path(project_folder).expanduser().resolve())
    with _worktree_pools_lock:
        pool = _worktree_pools.get(key)
        if pool is None:
            pool_size = max(1, int(os.environ.get("DECISIONS_WORKTREE_POOL_SIZE", "2") or 2))
            pool = WarmWorktreePool(
                key,
                pool_size=pool_size,
                base_dir=_worktrees_root() / "pool" / uuid.uuid4().hex[:8],
            )
            _worktree_pools[key] = pool
        return pool


def warm_project_worktree_pool(project_folder: str) -> int:
    """Pre-warm detached git worktrees for *project_folder* so subagents acquire in ms."""
    if not _is_git_repo(project_folder):
        return 0
    try:
        return int(_get_worktree_pool(project_folder).warm())
    except Exception:
        logger.debug("WarmWorktreePool warmup skipped for %s", project_folder, exc_info=True)
        return 0


def shutdown_worktree_pools() -> None:
    """Cleanly remove all pooled worktrees on shutdown."""
    with _worktree_pools_lock:
        pools = list(_worktree_pools.values())
        _worktree_pools.clear()
        _pooled_worktree_owners.clear()
    for pool in pools:
        try:
            pool.shutdown()
        except Exception:
            pass


def _seed_subagent_worktree(project_folder: str, wt_path: Path, subagent_id: str) -> str:
    """Seed parent working-tree changes into wt_path and return base_sha."""
    from distr.core.workflow.run_worktree import _git, _seed_uncommitted_changes, repo_toplevel

    source_root = repo_toplevel(project_folder)
    seeded = _seed_uncommitted_changes(source_root, wt_path)
    if seeded:
        _git(wt_path, "add", "-A", check=True, timeout=30)
        _git(
            wt_path,
            "-c",
            "user.name=DecisionsAI",
            "-c",
            "user.email=decisions@local",
            "commit",
            "-q",
            "--no-verify",
            "-m",
            f"decisions: seed uncommitted working tree for subagent {subagent_id}",
            check=True,
            timeout=30,
        )
    return _git(wt_path, "rev-parse", "HEAD", check=True, timeout=10).stdout.strip()


def _maybe_create_worktree(
    project_folder: str,
    chat_id: int,
    subagent_id: str,
    *,
    requested_mode: str,
    read_only: bool,
) -> tuple[str, str | None]:
    mode = str(requested_mode or "auto").strip().lower()
    if read_only or mode == "inherit":
        return "inherit", None
    if not _is_git_repo(project_folder):
        if mode == "worktree":
            raise RuntimeError(
                f"Cannot create isolated worktree for subagent {subagent_id}: "
                f"{project_folder!r} is not a Git repository."
            )
        return "inherit", None

    if mode == "auto":
        with _active_lock:
            concurrent_writers = sum(
                1
                for entry in _active_runs.values()
                if entry.chat_id == int(chat_id) and not entry.done_event.is_set() and not entry.read_only
            )
        if concurrent_writers == 0:
            return "inherit", None
    elif mode != "worktree":
        return "inherit", None

    # Fast path: acquire from per-repo WarmWorktreePool when pre-warmed (ms checkout).
    repo_key = str(Path(project_folder).expanduser().resolve())
    with _worktree_pools_lock:
        existing_pool = _worktree_pools.get(repo_key)
    if existing_pool is not None:
        try:
            lease = existing_pool.acquire()
            wt_str = str(lease["path"])
            base_sha = _seed_subagent_worktree(project_folder, Path(wt_str), subagent_id)
            with _worktree_pools_lock:
                _pooled_worktree_owners[wt_str] = repo_key
                _worktree_base_shas[wt_str] = base_sha
            logger.debug(
                "Subagent %s acquired pooled worktree (pool_hit=%s, acquire_ms=%s)",
                subagent_id,
                lease.get("pool_hit"),
                lease.get("acquire_ms"),
            )
            return "worktree", wt_str
        except Exception:
            logger.debug("WarmWorktreePool acquire failed for %s; falling back to direct worktree add", subagent_id, exc_info=True)

    wt_path = _worktrees_root() / str(int(chat_id)) / str(subagent_id)
    try:
        wt_path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "-C", str(project_folder), "worktree", "add", "--detach", str(wt_path), "HEAD"],
            capture_output=True,
            text=True,
            timeout=15,
            env=_git_clean_env(),
            check=True,
        )
        base_sha = _seed_subagent_worktree(project_folder, wt_path, subagent_id)
        with _worktree_pools_lock:
            _worktree_base_shas[str(wt_path)] = base_sha
        return "worktree", str(wt_path)
    except Exception as exc:
        if wt_path.exists():
            try:
                subprocess.run(
                    ["git", "-C", str(project_folder), "worktree", "remove", "--force", str(wt_path)],
                    capture_output=True,
                    text=True,
                    timeout=15,
                    env=_git_clean_env(),
                    check=False,
                )
            except Exception:
                pass
            shutil.rmtree(wt_path, ignore_errors=True)
        raise RuntimeError(
            f"Could not create isolated worktree for subagent {subagent_id} from {project_folder}: {exc}"
        ) from exc


def _collect_worktree_diff_summary(worktree_path: str | None, *, base_sha: str | None = None) -> str:
    if not worktree_path:
        return ""
    wt = Path(worktree_path)
    if not wt.is_dir():
        return ""
    diff_parts: list[str] = []
    try:
        env = _git_clean_env()
        st = subprocess.run(
            ["git", "-C", str(wt), "status", "--short"],
            capture_output=True,
            text=True,
            timeout=10,
            env=env,
            check=False,
        )
        if st.returncode == 0 and st.stdout.strip():
            diff_parts.append(st.stdout.strip())
        df_cmd = ["git", "-C", str(wt), "diff", "--stat"]
        if base_sha:
            df_cmd.append(base_sha)
        df = subprocess.run(
            df_cmd,
            capture_output=True,
            text=True,
            timeout=10,
            env=env,
            check=False,
        )
        if df.returncode == 0 and df.stdout.strip():
            diff_parts.append(df.stdout.strip())
    except Exception:
        logger.debug("Failed to collect worktree diff summary for %s", worktree_path, exc_info=True)
    return "\n".join(diff_parts)[:2000]


def _cleanup_worktree(project_folder: str, worktree_path: str | None) -> str:
    """Backward-compatible cleanup returning the diff summary string."""
    res = _finalize_worktree(project_folder, worktree_path, merge_back=False)
    return str(res.get("diff_summary") or "")


def _finalize_worktree(
    project_folder: str,
    worktree_path: str | None,
    *,
    merge_back: bool = False,
    base_sha: str | None = None,
    keep_on_failure: bool = False,
) -> dict[str, Any]:
    if not worktree_path:
        return {"diff_summary": "", "ok": True, "merged": False, "conflict": False, "kept": False, "error": ""}
    wt = Path(worktree_path)
    diff_summary = _collect_worktree_diff_summary(worktree_path, base_sha=base_sha)

    if merge_back and project_folder and wt.is_dir():
        from distr.core.workflow.run_worktree import apply_run_worktree_to_main

        try:
            apply_res = apply_run_worktree_to_main(project_folder, str(wt), base_sha=base_sha)
        except Exception as exc:
            return {
                "diff_summary": diff_summary,
                "ok": False,
                "merged": False,
                "conflict": False,
                "kept": wt.exists(),
                "error": f"Failed to merge subagent worktree back into parent: {exc}",
            }
        summary_out = diff_summary or str(apply_res.get("summary") or "")
        if not apply_res.get("ok"):
            return {
                "diff_summary": summary_out[:2000],
                "ok": False,
                "merged": False,
                "conflict": bool(apply_res.get("conflict")),
                "kept": wt.exists(),
                "error": str(apply_res.get("error") or "Worktree merge failed; worktree preserved."),
            }
        # Merged cleanly and apply_run_worktree_to_main already removed wt.
        wt_str = str(wt.expanduser().resolve()) if wt.exists() else str(worktree_path)
        with _worktree_pools_lock:
            _pooled_worktree_owners.pop(str(worktree_path), None)
            _pooled_worktree_owners.pop(wt_str, None)
        return {
            "diff_summary": summary_out[:2000],
            "ok": True,
            "merged": bool(apply_res.get("applied")),
            "conflict": False,
            "kept": False,
            "error": "",
        }

    if keep_on_failure and wt.is_dir():
        return {
            "diff_summary": diff_summary,
            "ok": False,
            "merged": False,
            "conflict": False,
            "kept": True,
            "error": "Subagent failed; worktree preserved without modifying parent.",
        }

    wt_str = str(wt.expanduser().resolve()) if wt.exists() else str(worktree_path)
    with _worktree_pools_lock:
        pool_owner = _pooled_worktree_owners.pop(str(worktree_path), None) or _pooled_worktree_owners.pop(wt_str, None)
        pool = _worktree_pools.get(pool_owner) if pool_owner else None

    if pool is not None:
        try:
            pool.release(wt, reuse=not bool(diff_summary))
            return {"diff_summary": diff_summary, "ok": True, "merged": False, "conflict": False, "kept": False, "error": ""}
        except Exception:
            logger.debug("WarmWorktreePool release failed for %s; falling back to git remove", worktree_path, exc_info=True)

    if project_folder and Path(project_folder).is_dir():
        try:
            subprocess.run(
                ["git", "-C", str(project_folder), "worktree", "remove", "--force", str(wt)],
                capture_output=True,
                text=True,
                timeout=15,
                env=_git_clean_env(),
                check=False,
            )
        except Exception:
            logger.debug("git worktree remove failed for %s", worktree_path, exc_info=True)
    if wt.exists():
        shutil.rmtree(wt, ignore_errors=True)
    return {"diff_summary": diff_summary, "ok": True, "merged": False, "conflict": False, "kept": False, "error": ""}

def _build_subagent_system_prompt(role: str, read_only: bool, working_dir: str) -> str:
    access = "read-only" if read_only else "read-write"
    return (
        f"You are a scoped Development subagent assigned the role: {role}.\n"
        f"Working directory: {working_dir or 'project workspace'} ({access}).\n"
        "Complete only the assigned subtask. Verify relevant files or checks before reporting, "
        "and return a concise, factual summary of findings or changes."
    )


def _execute_real_subagent(
    *,
    chat_id: int,
    project: Any,
    board_id: int | None,
    subagent_id: str,
    role: str,
    task: str,
    route: dict[str, str],
    read_only: bool,
    working_dir: str,
    depth: int,
    active: _ActiveSubagent,
) -> dict[str, Any]:
    from distr.core.settings import load_settings_from_db
    from distr.core.turn_runtime.model_registry import create_native_model_adapter, supports_native_provider
    from distr.core.turn_runtime.native import NativeTurnRuntime
    from distr.core.turn_runtime.project_tools import ProjectToolExecutor

    provider = str(route.get("provider") or "").strip().lower()
    model_name = str(route.get("model_name") or "").strip()
    backend = str(route.get("backend") or "pi").strip().lower()

    if supports_native_provider(provider) and model_name and model_name != "auto" and working_dir and Path(working_dir).is_dir():
        tools = ProjectToolExecutor(
            working_dir,
            read_only=read_only,
            chat_id=chat_id,
            subagent_depth=depth + 1,
        )
        runtime = NativeTurnRuntime(
            max_iterations=DEFAULT_SUBAGENT_MAX_ITERATIONS,
            model=create_native_model_adapter(
                provider=provider,
                model=model_name,
                settings=load_settings_from_db(),
            ),
            tools=tools,
        )
        active.runtime = runtime
        sys_prompt = _build_subagent_system_prompt(role, read_only, working_dir)
        request = TurnRequest(
            instruction=task,
            project=project,
            route=ModelRoute(
                provider=provider,
                model=model_name,
                backend_id=backend,
                adapter_options={"model_provider": provider},
            ),
            scope=TurnScope(
                chat_id=int(chat_id),
                project_id=int(getattr(project, "id", 0) or 0),
                board_id=board_id,
                project_folder=working_dir,
            ),
            autonomy_level="plan" if read_only else "full",
            complexity=route.get("complexity") or "medium",
            context_messages=(
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": task},
            ),
            metadata={"source": "subagent", "subagent_id": subagent_id, "subagent_depth": depth + 1},
        )
        result = asyncio.run(
            runtime.execute(request, cancellation=active.token, steering=active.steering)
        )
        output = str(result.output or result.summary or "")
        return {
            "ok": bool(result.success),
            "summary": str(result.summary or output[:1500]),
            "output": output[:8000],
            "error": str(result.error or ""),
        }

    project_id = int(getattr(project, "id", 0) or 0)
    if not project_id:
        raise ValueError("A linked project with a valid folder is required to execute this subagent.")

    from distr.core.project_cli_backends.registry.runner import run_project_task

    prev_depth = os.environ.get("DECISIONS_DELEGATION_DEPTH")
    os.environ["DECISIONS_DELEGATION_DEPTH"] = str(depth + 1)
    try:
        res = asyncio.run(
            run_project_task(
                project_id=project_id,
                instruction=f"[Subagent Role: {role}]\n\n{task}",
                origin="delegated_subtask",
                backend_id_override=backend,
                model_override=None if model_name == "auto" else model_name,
                adapter_options={
                    "read_only_expected": bool(read_only),
                    "delegation_depth": depth + 1,
                    "worktree_path": working_dir or None,
                    "working_dir_override": working_dir or None,
                },
            )
        )
    finally:
        if prev_depth is None:
            os.environ.pop("DECISIONS_DELEGATION_DEPTH", None)
        else:
            os.environ["DECISIONS_DELEGATION_DEPTH"] = prev_depth

    ok = bool(getattr(res, "success", False))
    output = str(getattr(res, "output", "") or getattr(res, "error", "") or "")
    return {
        "ok": ok,
        "summary": output[:1500] or ("done" if ok else "failed"),
        "output": output[:8000],
        "error": "" if ok else (str(getattr(res, "error", "") or output)[:1000]),
    }


def _run_subagent_worker(
    *,
    chat_id: int,
    subagent_id: str,
    project: Any,
    board_id: int | None,
    role: str,
    task: str,
    route: dict[str, str],
    read_only: bool,
    working_dir: str,
    project_folder: str,
    worktree_path: str | None,
    depth: int,
    active: _ActiveSubagent,
    executor: Callable[..., dict[str, Any]] | None,
) -> None:
    key = _subagent_key(chat_id, subagent_id)
    diff_summary = ""
    try:
        if active.token.cancelled:
            raise TurnCancelled("Subagent stopped before starting.")
        running_item, _ = _update_subagent_record(chat_id, subagent_id, status="running")
        _publish_subagent_event(chat_id, "running", running_item)

        if executor is not None:
            result = executor(
                chat_id=chat_id,
                subagent_id=subagent_id,
                role=role,
                task=task,
                route=route,
                read_only=read_only,
                working_dir=working_dir,
                depth=depth,
                cancellation=active.token,
                steering=active.steering,
            )
        else:
            result = _execute_real_subagent(
                chat_id=chat_id,
                project=project,
                board_id=board_id,
                subagent_id=subagent_id,
                role=role,
                task=task,
                route=route,
                read_only=read_only,
                working_dir=working_dir,
                depth=depth,
                active=active,
            )

        sub_ok = bool((result or {}).get("ok", True)) and not active.token.cancelled
        cleanup = _finalize_worktree(
            project_folder,
            worktree_path,
            merge_back=bool(sub_ok and not read_only),
            base_sha=active.base_sha,
            keep_on_failure=bool(not sub_ok and not active.token.cancelled),
        )
        diff_summary = str(cleanup.get("diff_summary") or "")
        merge_error = str(cleanup.get("error") or "")
        if active.token.cancelled:
            status = "stopped"
        elif sub_ok and cleanup.get("ok", True):
            status = "completed"
        else:
            status = "failed"
        summary = str((result or {}).get("summary") or (result or {}).get("output") or status)[:1500]
        output = str((result or {}).get("output") or summary)[:8000]
        error = str((result or {}).get("error") or "")
        if merge_error and not active.token.cancelled:
            error = f"{error}; {merge_error}" if error else merge_error
        error = error[:1500]
        final_item, _ = _update_subagent_record(
            chat_id,
            subagent_id,
            status=status,
            summary=summary,
            output=output,
            diff_summary=diff_summary,
            error=error,
            merge_status=("conflict" if cleanup.get("conflict") else ("applied" if cleanup.get("merged") else ("kept_on_failure" if cleanup.get("kept") else "none"))),
        )
        _publish_subagent_event(chat_id, status, final_item)
    except TurnCancelled:
        cleanup = _finalize_worktree(project_folder, worktree_path, merge_back=False, base_sha=active.base_sha)
        diff_summary = str(cleanup.get("diff_summary") or "")
        try:
            stopped_item, _ = _update_subagent_record(
                chat_id,
                subagent_id,
                status="stopped",
                diff_summary=diff_summary,
                summary="Stopped by operator.",
            )
            _publish_subagent_event(chat_id, "stopped", stopped_item)
        except Exception:
            logger.debug("Could not persist stopped subagent %s", subagent_id, exc_info=True)
    except Exception as exc:
        cleanup = _finalize_worktree(
            project_folder,
            worktree_path,
            merge_back=False,
            base_sha=active.base_sha,
            keep_on_failure=True,
        )
        diff_summary = str(cleanup.get("diff_summary") or "")
        logger.warning("Subagent %s failed: %s", subagent_id, exc, exc_info=True)
        try:
            failed_item, _ = _update_subagent_record(
                chat_id,
                subagent_id,
                status="failed",
                diff_summary=diff_summary,
                error=str(exc)[:1500],
                summary=f"Failed: {str(exc)[:300]}",
                merge_status="kept_on_failure" if cleanup.get("kept") else "none",
            )
            _publish_subagent_event(chat_id, "failed", failed_item)
        except Exception:
            logger.debug("Could not persist failed subagent %s", subagent_id, exc_info=True)
    finally:
        active.done_event.set()
        with _active_lock:
            _active_runs.pop(key, None)


def _resolve_parent_worktree(
    db: Any,
    *,
    chat_id: int,
    meta: dict[str, Any],
    fallback_folder: str,
) -> str:
    """Resolve the ticket/run isolated worktree path when one exists, else fallback_folder."""
    meta_wt = str((meta or {}).get("worktree_path") or "").strip()
    if meta_wt and Path(meta_wt).expanduser().is_dir():
        return str(Path(meta_wt).expanduser().resolve())
    try:
        from distr.core.db.workflow import AutoWorkflowRun

        candidates = []
        raw_run_id = (meta or {}).get("run_id")
        if raw_run_id is not None and str(raw_run_id).isdigit():
            run_row = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(raw_run_id)).first()
            if run_row is not None:
                candidates.append(run_row)
        candidates.extend(
            db.query(AutoWorkflowRun)
            .filter(AutoWorkflowRun.chat_id == int(chat_id))
            .order_by(AutoWorkflowRun.id.desc())
            .limit(3)
            .all()
        )
        raw_ticket_id = (meta or {}).get("ticket_id")
        if raw_ticket_id is not None and str(raw_ticket_id).isdigit():
            candidates.extend(
                db.query(AutoWorkflowRun)
                .filter(
                    AutoWorkflowRun.ticket_id == int(raw_ticket_id),
                    AutoWorkflowRun.status.in_(("running", "waiting")),
                )
                .order_by(AutoWorkflowRun.id.desc())
                .limit(3)
                .all()
            )
        for run_row in candidates:
            try:
                data = json.loads(run_row.run_data or "{}") or {}
            except Exception:
                data = {}
            if not isinstance(data, dict):
                continue
            wt = str(data.get("worktree_path") or "").strip()
            if wt and Path(wt).expanduser().is_dir():
                return str(Path(wt).expanduser().resolve())
    except Exception:
        logger.debug("Could not resolve run worktree_path for chat %s", chat_id, exc_info=True)
    return fallback_folder


def spawn_subagent(
    chat_id: int,
    *,
    role: str,
    task: str = "",
    complexity: str = "auto",
    read_only: bool = False,
    workspace_mode: str = "auto",
    backend: str = "",
    model_name: str = "",
    depth: int = 0,
    _executor: Callable[..., dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    clean_role = str(role or "").strip()[:120]
    if not clean_role:
        raise ValueError("role is required")
    clean_task = str(task or "").strip()[:4000] or clean_role
    if int(depth) >= MAX_SUBAGENT_DEPTH:
        raise ValueError(f"Subagent depth limit ({MAX_SUBAGENT_DEPTH}) reached; refusing nested delegation.")
    requested_backend = str(backend or "").strip().lower().replace("-", "_")
    if requested_backend in _DISALLOWED_DELEGATION_TARGETS:
        raise ValueError(
            "Cross-harness delegation into Antigravity is disabled to comply with Google Antigravity ToS."
        )

    from distr.core.db import Chat, get_session
    from distr.core.db.projects import Project
    from distr.core.workflow.development_threads import development_board, development_thread_metadata

    with _thread_spawn_lock(int(chat_id)):
        with get_session() as db:
            chat = db.get(Chat, int(chat_id))
            if not chat:
                raise LookupError("Thread not found.")
            meta = development_thread_metadata(chat)
            dev_raw = _parse_params(chat.params).get("development")
            existing_subs = dev_raw.get("subagents") if isinstance(dev_raw, dict) else []
            existing_subs = list(existing_subs) if isinstance(existing_subs, list) else []
            with _active_lock:
                active_mem = sum(
                    1 for entry in _active_runs.values() if entry.chat_id == int(chat_id) and not entry.done_event.is_set()
                )
            if active_mem >= MAX_CONCURRENT_SUBAGENTS:
                raise SubagentCapacityError(
                    f"Maximum concurrent subagents ({MAX_CONCURRENT_SUBAGENTS}) reached for this thread."
                )
            project = db.get(Project, int(chat.project_id)) if chat.project_id is not None else None
            board = development_board(db, ticket_id=meta.get("ticket_id"), board_key=meta.get("board_key"))
            board_id = int(board.id) if board is not None else None
            project_folder = _resolve_parent_worktree(
                db,
                chat_id=int(chat_id),
                meta=meta,
                fallback_folder=str(getattr(project, "folder_location", "") or "").strip(),
            )
            if project is not None:
                db.expunge(project)

        route = _resolve_subagent_route(
            project,
            board,
            clean_task,
            complexity=complexity,
            backend=requested_backend,
            model_name=str(model_name or "").strip()[:120],
        )
        if route["backend"] in _DISALLOWED_DELEGATION_TARGETS:
            raise ValueError(
                f"Cross-harness delegation into {route['backend']} is disabled; "
                "configure an API-key route (such as Pi + OpenRouter) for this tier."
            )

        sub_id = uuid.uuid4().hex[:10]
        effective_mode, worktree_path = _maybe_create_worktree(
            project_folder,
            int(chat_id),
            sub_id,
            requested_mode=workspace_mode,
            read_only=bool(read_only),
        )
        with _worktree_pools_lock:
            base_sha = _worktree_base_shas.pop(str(worktree_path), None) if worktree_path else None
        working_dir = worktree_path or project_folder
        now = _utc_iso()
        record = {
            "id": sub_id,
            "role": clean_role,
            "task": clean_task,
            "read_only": bool(read_only),
            "complexity": route["complexity"],
            "backend": route["backend"],
            "provider": route["provider"],
            "model_name": route["model_name"],
            "workspace_mode": effective_mode,
            "worktree_path": worktree_path or "",
            "parent_folder": project_folder,
            "depth": int(depth),
            "status": "queued",
            "summary": "",
            "output": "",
            "diff_summary": "",
            "error": "",
            "created_at": now,
            "updated_at": now,
        }
        subs = _save_subagent(int(chat_id), record)
        _publish_subagent_event(int(chat_id), "queued", record)

        active = _ActiveSubagent(
            chat_id=int(chat_id),
            subagent_id=sub_id,
            token=CancellationToken(),
            steering=SteeringChannel(),
            read_only=bool(read_only),
            worktree_path=worktree_path,
            base_sha=base_sha,
            project_folder=project_folder,
        )
        with _active_lock:
            _active_runs[_subagent_key(int(chat_id), sub_id)] = active

    worker = threading.Thread(
        target=_run_subagent_worker,
        kwargs={
            "chat_id": int(chat_id),
            "subagent_id": sub_id,
            "project": project,
            "board_id": board_id,
            "role": clean_role,
            "task": clean_task,
            "route": route,
            "read_only": bool(read_only),
            "working_dir": working_dir,
            "project_folder": project_folder,
            "worktree_path": worktree_path,
            "depth": int(depth),
            "active": active,
            "executor": _executor,
        },
        name=f"dev-subagent-{chat_id}-{sub_id}",
        daemon=True,
    )
    worker.start()
    return record, subs


def wait_subagents(
    chat_id: int,
    subagent_ids: list[str] | None = None,
    *,
    timeout_seconds: float = 180.0,
) -> list[dict[str, Any]]:
    wanted = [str(item).strip() for item in (subagent_ids or []) if str(item).strip()]
    with _active_lock:
        if wanted:
            entries = [
                _active_runs.get(_subagent_key(int(chat_id), sid))
                for sid in wanted
            ]
            active_entries = [entry for entry in entries if entry is not None]
        else:
            active_entries = [
                entry for entry in _active_runs.values() if entry.chat_id == int(chat_id)
            ]

    deadline = time.monotonic() + max(0.01, float(timeout_seconds))
    timed_out_ids: set[str] = set()
    for entry in active_entries:
        remaining = max(0.0, deadline - time.monotonic())
        if not entry.done_event.wait(timeout=remaining):
            timed_out_ids.add(entry.subagent_id)

    items = list_subagents(int(chat_id))
    if timed_out_ids:
        for item in items:
            sid = str(item.get("id") or "")
            if sid in timed_out_ids and str(item.get("status") or "") in ACTIVE_SUBAGENT_STATUSES:
                item["timed_out"] = True
                try:
                    _update_subagent_record(int(chat_id), sid, timed_out=True)
                except Exception:
                    pass
    if not wanted:
        return items
    wanted_set = set(wanted)
    return [item for item in items if str(item.get("id") or "") in wanted_set]


def spawn_subagents_parallel(
    chat_id: int,
    tasks: list[dict[str, Any]],
    *,
    depth: int = 0,
    wait: bool = False,
    timeout_seconds: float = 180.0,
    _executor: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    clean_tasks = [item for item in (tasks or []) if isinstance(item, dict)]
    if not clean_tasks:
        raise ValueError("At least one task is required.")
    if len(clean_tasks) > MAX_CONCURRENT_SUBAGENTS:
        raise SubagentCapacityError(
            f"Cannot spawn {len(clean_tasks)} subagents at once; maximum is {MAX_CONCURRENT_SUBAGENTS}."
        )
    created: list[dict[str, Any]] = []
    for item in clean_tasks:
        sub, _ = spawn_subagent(
            chat_id,
            role=str(item.get("role") or ""),
            task=str(item.get("task") or ""),
            complexity=str(item.get("complexity") or "auto"),
            read_only=bool(item.get("read_only", False)),
            workspace_mode=str(item.get("workspace_mode") or "auto"),
            backend=str(item.get("backend") or ""),
            model_name=str(item.get("model") or item.get("model_name") or ""),
            depth=depth,
            _executor=_executor,
        )
        created.append(sub)
    spawned_ids = [item["id"] for item in created]
    results = wait_subagents(chat_id, spawned_ids, timeout_seconds=timeout_seconds) if wait else created
    return {"subagents": results, "spawned_ids": spawned_ids, "waited": bool(wait)}


def message_subagent(chat_id: int, subagent_id: str, guidance: str) -> dict[str, Any]:
    clean_guidance = str(guidance or "").strip()
    if not clean_guidance:
        raise ValueError("guidance is required")
    record = get_subagent(int(chat_id), subagent_id)
    with _active_lock:
        active = _active_runs.get(_subagent_key(int(chat_id), subagent_id))
    if active is None or active.done_event.is_set():
        return {"accepted": False, "reason": "subagent_not_running", "subagent": record}
    active.steering.put(clean_guidance)
    return {"accepted": True, "subagent": record}


def stop_subagent(chat_id: int, subagent_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    with _active_lock:
        active = _active_runs.get(_subagent_key(int(chat_id), subagent_id))
    if active is not None:
        active.token.cancel()
        if active.runtime is not None and callable(getattr(active.runtime, "cancel_active", None)):
            try:
                active.runtime.cancel_active()
            except Exception:
                pass
    updated, subs = _update_subagent_record(
        int(chat_id),
        subagent_id,
        status="stopped",
        summary="Stopped by operator.",
    )
    _publish_subagent_event(int(chat_id), "stopped", updated)
    return updated, subs


def update_subagent_metadata(
    chat_id: int,
    subagent_id: str,
    *,
    status: str | None = None,
    summary: str | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    fields: dict[str, Any] = {}
    if status is not None:
        clean_status = str(status).strip().lower()
        if clean_status == "stopped":
            return stop_subagent(chat_id, subagent_id)
        if clean_status in ALLOWED_SUBAGENT_STATUSES:
            fields["status"] = clean_status
    if summary is not None:
        fields["summary"] = str(summary).strip()[:2000]
    updated, subs = _update_subagent_record(int(chat_id), subagent_id, **fields)
    _publish_subagent_event(int(chat_id), updated.get("status") or "updated", updated)
    return updated, subs


def delete_subagent(chat_id: int, subagent_id: str) -> list[dict[str, Any]]:
    target_id = str(subagent_id or "").strip()
    with _active_lock:
        active = _active_runs.get(_subagent_key(int(chat_id), target_id))
    if active is not None:
        active.token.cancel()
        if active.runtime is not None and callable(getattr(active.runtime, "cancel_active", None)):
            try:
                active.runtime.cancel_active()
            except Exception:
                pass
        _cleanup_worktree(active.project_folder, active.worktree_path)

    def _remove(subs: list[dict[str, Any]]) -> str:
        before = len(subs)
        subs[:] = [item for item in subs if str(item.get("id") or "") != target_id]
        if len(subs) == before:
            raise LookupError("Subagent not found.")
        return target_id

    _, subs = _mutate_subagents(int(chat_id), _remove)
    _publish_subagent_event(int(chat_id), "deleted", {"id": target_id})
    return subs


def execute_chunk_worker(
    chat_id: int,
    *,
    project_id: int | None = None,
    instruction: str,
    route: dict[str, Any],
    working_dir: str,
    read_only: bool = False,
) -> dict[str, Any]:
    """Run one WorkItem chunk in an isolated working directory using the real worker runtime."""
    from distr.core.db import Chat, get_session
    from distr.core.db.projects import Project
    from distr.core.workflow.development_threads import development_board, development_thread_metadata

    with get_session() as db:
        chat = db.get(Chat, int(chat_id)) if chat_id else None
        pid = project_id if project_id is not None else (chat.project_id if chat is not None else None)
        project = db.get(Project, int(pid)) if pid else None
        meta = development_thread_metadata(chat) if chat is not None else {}
        board = (
            development_board(db, ticket_id=meta.get("ticket_id"), board_key=meta.get("board_key"))
            if chat is not None else None
        )
        board_id = int(board.id) if board is not None else None
        project_folder = str(getattr(project, "folder_location", "") or "")
        if project is not None:
            db.expunge(project)
    if project is None:
        return {
            "ok": False,
            "summary": "Chunk execution requires a linked project.",
            "output": "",
            "error": "Chunk execution requires a linked project.",
        }
    active = _ActiveSubagent(
        chat_id=int(chat_id),
        subagent_id=f"chunk-{uuid.uuid4().hex[:8]}",
        token=CancellationToken(),
        steering=SteeringChannel(),
        read_only=bool(read_only),
        worktree_path=working_dir,
        project_folder=project_folder,
    )
    try:
        return _execute_real_subagent(
            chat_id=int(chat_id),
            project=project,
            board_id=board_id,
            subagent_id=active.subagent_id,
            role="Chunk worker",
            task=str(instruction or ""),
            route=dict(route or {}),
            read_only=bool(read_only),
            working_dir=str(working_dir or project_folder),
            depth=0,
            active=active,
        )
    except Exception as exc:
        return {"ok": False, "summary": str(exc)[:500], "output": "", "error": str(exc)[:1000]}
