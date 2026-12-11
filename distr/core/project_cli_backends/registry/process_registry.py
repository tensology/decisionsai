"""Project CLI backend registry module: process_registry."""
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

DEFAULT_BACKEND_ID = "pi"

_ONE_SHOT_PROCESS_LOCK = threading.RLock()
_ONE_SHOT_PROCESSES: dict[tuple[int, str, int | None, str | None, int | None], asyncio.subprocess.Process] = {}
_ONE_SHOT_STOPPING = False
_BACKEND_STATUS_CACHE_LOCK = threading.RLock()
_BACKEND_STATUS_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_BACKEND_STATUS_CACHE_TTL_SECONDS = 30.0
_BACKEND_STATUS_TOTAL_TIMEOUT_SECONDS = 2.0


def _normalize_board_id(board_id: int | None) -> int | None:
    try:
        if board_id in (None, "", False):
            return None
        return int(board_id)
    except Exception:
        return None


def _oneshot_key(
    project_id: int,
    backend_id: str,
    board_id: int | None = None,
    execution_id: int | None = None,
    execution_kind: str | None = None,
) -> tuple[int, str, int | None, str | None, int | None]:
    return (
        int(project_id),
        str(backend_id or "").strip(),
        _normalize_board_id(board_id),
        str(execution_kind or "").strip().lower() or None,
        int(execution_id) if execution_id is not None else None,
    )


def _task_execution_id(task: ProjectTask) -> int | None:
    value = task.execution_session_id if _task_execution_kind(task) in {"proactive", "development_session"} else (
        task.run_id or task.chat_id or task.execution_session_id
    )
    return int(value) if value is not None else None


def _task_execution_kind(task: ProjectTask) -> str | None:
    if task.origin == "proactive_orchestrator":
        return "proactive"
    if task.run_id is not None:
        return "workflow"
    if task.origin == "development" and task.chat_id is not None and task.turn_id is not None and task.execution_session_id:
        return "development_session"
    if task.chat_id is not None:
        return "development"
    if task.execution_session_id is not None:
        return "session"
    return None


def _confirm_ticket_execution_started(task: ProjectTask, process) -> bool:
    """A spawned, live worker and a running timer are the evidence for In Progress."""
    if process.returncode is not None or not task.execution_session_id:
        return False
    if getattr(task, "canonical_launch", False):
        from distr.core.kanban.project_execution import confirm_canonical_cli_start

        if not confirm_canonical_cli_start(
            task.execution_session_id, project_id=task.project_id,
            ticket_id=task.ticket_id, chat_id=task.chat_id,
        ):
            return False
    else:
        from distr.core.kanban.ticket_work_thread import start_ticket_run_time

        if not task.chat_id or not start_ticket_run_time(task.chat_id):
            return False
        if not task.ticket_id:
            return True
        from distr.core.db import get_session
        from distr.core.kanban.lifecycle import move_ticket_to_delivery_lane

        with get_session() as db:
            move_ticket_to_delivery_lane(db, task.ticket_id, "In Progress")
            db.commit()
    from distr.core.initiative.job_progress import report
    report(f"ticket:{task.ticket_id}", "picked_up",
           f"Ticket #{task.ticket_id} is working on its execution session; its timer is running.")
    return True


async def _confirm_spawned_execution(task: ProjectTask, process, on_event) -> None:
    timer_running = _reg()._confirm_ticket_execution_started(task, process)
    if task.ticket_id and not timer_running:
        await _reg()._abort_oneshot_process(process)
        raise ValueError("Execution stopped: its Development timer could not start.")
    _reg()._emit(on_event, {"type": "execution_started", "execution_session_id": task.execution_session_id,
                     "pid": process.pid, "timer_running": timer_running})


def _find_oneshot_key(
    project_id: int,
    backend_id: str,
    board_id: int | None,
    execution_id: int | None,
    execution_kind: str | None,
) -> tuple[int, str, int | None, str | None, int | None] | None:
    exact = _oneshot_key(project_id, backend_id, board_id, execution_id, execution_kind)
    if execution_id is not None:
        return exact if exact in _reg()._ONE_SHOT_PROCESSES else None
    prefix = exact[:3]
    matches = [key for key in _reg()._ONE_SHOT_PROCESSES if key[:3] == prefix]
    return matches[0] if len(matches) == 1 else None


def _register_oneshot_process(
    project_id: int,
    backend_id: str,
    process: asyncio.subprocess.Process,
    *,
    board_id: int | None = None,
    execution_id: int | None = None,
    execution_kind: str | None = None,
) -> None:
    with _ONE_SHOT_PROCESS_LOCK:
        if not _ONE_SHOT_STOPPING:
            _reg()._ONE_SHOT_PROCESSES[
                _oneshot_key(project_id, backend_id, board_id, execution_id, execution_kind)
            ] = process
            return
    _stop_owned_worker_tree(process)
    raise RuntimeError("Decisions is shutting down.")


def _stop_owned_worker_tree(process: asyncio.subprocess.Process) -> None:
    import psutil

    if process.returncode is not None:
        return
    try:
        root = psutil.Process(process.pid)
        if root.ppid() != os.getpid():
            return
        workers = (root, *root.children(recursive=True))
    except psutil.NoSuchProcess:
        return
    for worker in workers:
        try:
            worker.kill()
        except psutil.NoSuchProcess:
            pass
        except psutil.Error:
            logger.warning("Could not stop Decisions worker PID %s", worker.pid, exc_info=True)


def stop_oneshot_workers_on_shutdown() -> None:
    """Stop registered one-shot workers before the desktop exit loses their ownership."""
    global _ONE_SHOT_STOPPING
    with _ONE_SHOT_PROCESS_LOCK:
        _ONE_SHOT_STOPPING = True
        workers = tuple(_reg()._ONE_SHOT_PROCESSES.values())
        _reg()._ONE_SHOT_PROCESSES.clear()
    for process in workers:
        try:
            _stop_owned_worker_tree(process)
        except Exception:
            logger.warning("Could not clean up a registered Decisions worker", exc_info=True)


def _clear_oneshot_process(
    project_id: int,
    backend_id: str,
    process: asyncio.subprocess.Process | None = None,
    *,
    board_id: int | None = None,
    execution_id: int | None = None,
    execution_kind: str | None = None,
) -> None:
    with _ONE_SHOT_PROCESS_LOCK:
        key = _reg()._find_oneshot_key(project_id, backend_id, board_id, execution_id, execution_kind)
        if key is None:
            return
        current = _reg()._ONE_SHOT_PROCESSES.get(key)
        if process is not None and current is not process:
            return
        _reg()._ONE_SHOT_PROCESSES.pop(key, None)


async def abort_backend_process(
    project_id: int,
    backend_id: str,
    *,
    board_id: int | None = None,
    execution_id: int | None = None,
    execution_kind: str | None = None,
) -> bool:
    with _ONE_SHOT_PROCESS_LOCK:
        key = _reg()._find_oneshot_key(project_id, backend_id, board_id, execution_id, execution_kind)
        if key is None:
            return False
        process = _reg()._ONE_SHOT_PROCESSES.get(key)
    if not process:
        return False
    stopped = await _reg()._abort_oneshot_process(process)
    _reg()._clear_oneshot_process(
        project_id, backend_id, process, board_id=board_id,
        execution_id=execution_id, execution_kind=execution_kind,
    )
    return stopped


def _kill_owned_worker_group(process) -> bool:
    import signal

    pid = getattr(process, "pid", None)
    if os.name != "posix" or not isinstance(pid, int) or pid <= 1 or process.returncode is not None:
        return False
    try:
        if os.getpgid(pid) != pid:
            return False
        os.killpg(pid, signal.SIGKILL)
        return True
    except ProcessLookupError:
        return False


async def _abort_oneshot_process(process: asyncio.subprocess.Process) -> bool:
    if _reg()._kill_owned_worker_group(process):
        await asyncio.wait_for(process.wait(), timeout=5)
        return True
    try:
        process.terminate()
    except ProcessLookupError:
        return False
    except Exception:
        try:
            process.kill()
        except Exception:
            pass
    try:
        await asyncio.wait_for(process.wait(), timeout=3)
    except Exception:
        try:
            process.kill()
        except Exception:
            pass
    return True


def terminate_backend_process(
    project_id: int,
    backend_id: str,
    *,
    board_id: int | None = None,
    execution_id: int | None = None,
    execution_kind: str | None = None,
) -> bool:
    """Thread-safe best-effort termination used by synchronous run cancellation."""
    with _ONE_SHOT_PROCESS_LOCK:
        key = _reg()._find_oneshot_key(project_id, backend_id, board_id, execution_id, execution_kind)
        if key is None:
            return False
        process = _reg()._ONE_SHOT_PROCESSES.pop(key, None)
    if not process:
        return False
    if _reg()._kill_owned_worker_group(process):
        return True
    try:
        process.terminate()
    except ProcessLookupError:
        return False
    except Exception:
        try:
            process.kill()
        except Exception:
            return False
    return True


def backend_process_registered(project_id: int, backend_id: str, *, board_id: int | None,
                               execution_id: int, execution_kind: str) -> bool:
    key = _oneshot_key(project_id, backend_id, board_id, execution_id, execution_kind)
    with _ONE_SHOT_PROCESS_LOCK:
        process = _reg()._ONE_SHOT_PROCESSES.get(key)
        return process is not None and process.returncode is None




def __getattr__(name: str):
    return getattr(_reg(), name)
