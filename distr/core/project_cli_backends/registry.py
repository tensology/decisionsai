"""Registry and adapters for project coding CLI backends."""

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

from .base import BackendStatus, BackendTaskResult, EventCallback, ProjectCliBackend, ProjectTask
from .contracts import BackendCapabilities
from .timing import ollama_model_loaded, resolve_worker_timing

logger = logging.getLogger(__name__)


class _WorkerScopeChanged(RuntimeError):
    """The reviewed or queued scope no longer permits worker launch."""

    def __init__(self, message: str, reason: str, *, queue_outcome: dict | None = None):
        super().__init__(message)
        self.reason = reason
        self.queue_outcome = queue_outcome

# Pi JSON mode writes one complete event per line. Web/search and browser tool
# results can legitimately exceed asyncio's 64 KiB StreamReader default. Keep
# the per-line ceiling bounded, but large enough that transport does not turn a
# valid tool result into a false model failure.
PI_JSONL_STREAM_LIMIT = 4 * 1024 * 1024
PI_WORKFLOW_REPORT_FINALIZATION_TIMEOUT_SECONDS = 300.0
_QUEUED_WORKER_SCOPE_INTERVAL = 1.0

# Verified against installed @earendil-works/pi-coding-agent CLI and loader.
# Older Pi versions must advertise every isolation flag or fail closed.
_PROPOSAL_FLAGS = ("--no-tools", "--no-extensions", "--no-skills", "--no-prompt-templates",
                   "--no-context-files", "--no-themes", "--no-session", "--no-approve", "--offline")
_PROPOSAL_MAX_INPUT = 200_000
_PROPOSAL_MAX_OUTPUT = 160_000
_PROPOSAL_MAX_IMAGE_BYTES = 4 * 1024 * 1024
_PROPOSAL_MAX_TOTAL_IMAGE_BYTES = 16 * 1024 * 1024
_PROPOSAL_MAX_IMAGE_PIXELS = 16_000_000


class ProposalValidationError(ValueError):
    """Only fixed, locally authored messages belong in this public diagnostic."""
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _proposal_images(options: dict[str, Any]) -> list[tuple[str, bytes]]:
    """Decode only inline images, never URLs or caller-controlled paths."""
    blocks = options.get("proposal_images", [])
    if not isinstance(blocks, list) or len(blocks) > 8:
        raise ValueError("Proposal accepts at most eight inline image blocks.")
    result = []
    total = 0
    for block in blocks:
        if (not isinstance(block, dict) or set(block) != {"type", "image_url"}
                or block["type"] != "image_url" or not isinstance(block["image_url"], dict)
                or set(block["image_url"]) - {"url", "detail"}):
            raise ValueError("Invalid proposal image block.")
        url = block["image_url"].get("url")
        if not isinstance(url, str) or len(url) > ((_PROPOSAL_MAX_IMAGE_BYTES + 2) // 3) * 4 + 40:
            raise ValueError("Proposal image exceeds the byte limit.")
        match = re.fullmatch(r"data:image/(png|jpeg|webp|gif);base64,([A-Za-z0-9+/=]+)", url)
        if not match:
            raise ValueError("Proposal images must be supported inline base64 image data.")
        kind, encoded = match.groups()
        data = base64.b64decode(encoded, validate=True)
        total += len(data)
        if not data or len(data) > _PROPOSAL_MAX_IMAGE_BYTES or total > _PROPOSAL_MAX_TOTAL_IMAGE_BYTES:
            raise ValueError("Proposal images exceed the byte limits.")
        from PIL import Image
        with Image.open(io.BytesIO(data)) as image:
            if image.format != {"png": "PNG", "jpeg": "JPEG", "webp": "WEBP", "gif": "GIF"}[kind]:
                raise ValueError("Proposal image MIME type does not match its data.")
            if image.width * image.height > _PROPOSAL_MAX_IMAGE_PIXELS or getattr(image, "n_frames", 1) != 1:
                raise ValueError("Proposal requires a single-frame image of at most 16 megapixels.")
            image.verify()
        with Image.open(io.BytesIO(data)) as image:
            image.load()  # Reject truncated pixel data, not just invalid headers.
        result.append(({"jpeg": ".jpg"}.get(kind, "." + kind), data))
    return result


def _proposal_command(pi_path: str, task: ProjectTask) -> list[str]:
    options = task.adapter_options
    provider = str(options.get("model_provider") or "").strip()
    model = str(task.model or "").strip()
    if not provider or not model or model.lower() in {"auto", "default"}:
        raise ValueError("Proposal mode requires an explicit Pi provider and exact model ID.")
    if any(c.isspace() for c in provider + model) or provider.startswith("-") or model.startswith("-"):
        raise ValueError("Invalid proposal route.")
    if task.ticket_id or task.board_id or task.workflow_id or task.run_id:
        raise ValueError("Proposal mode cannot bind execution work or a board.")
    if any(options.get(key) for key in options if key.startswith("fallback")):
        raise ValueError("Proposal mode does not permit fallback routing.")
    if any(options.get(key) for key in ("attachments", "attachment_ids", "images", "image_paths")):
        raise ValueError("Use proposal_images inline blocks; image paths and generic attachments are forbidden.")
    if ("images" in task.required_capabilities or "images" in (options.get("required_capabilities") or [])) and not options.get("proposal_images"):
        raise ValueError("Image capability was requested without proposal_images data.")
    if not isinstance(task.instruction, str) or not task.instruction.strip() or len(task.instruction) > _PROPOSAL_MAX_INPUT:
        raise ValueError("Proposal input must contain 1 to 200000 characters.")
    system = options.get("proposal_system", "")
    if not isinstance(system, str) or len(system) > 32_000 or "\x00" in system:
        raise ProposalValidationError("invalid_system", "Proposal system must be a string of at most 32000 characters.")
    fixed = "Return only the requested JSON proposal using the supplied context. Do not execute actions."
    # Pi resolves a system argument as a file if that path exists. This fixed
    # non-path prefix in the empty cwd prevents caller text becoming a filename.
    system = "Plan proposal system instructions (literal text):\n" + system if system.strip() else fixed
    return [pi_path, "--print", "--mode", "json", *_PROPOSAL_FLAGS,
            "--provider", provider, "--model", model, "--thinking", "off",
            "--system-prompt", system]


def _proposal_preflight(command: list[str], *, cwd: str, env: dict[str, str], require_images: bool = False) -> None:
    """Local CLI inspection only. Never asks a model or echoes auth diagnostics."""
    help_result = subprocess.run([command[0], "--help"], cwd=cwd, env=env,
                                 capture_output=True, text=True, timeout=10, check=True)
    if not all(flag in help_result.stdout for flag in _PROPOSAL_FLAGS):
        raise ProposalValidationError("isolation_flags", "Installed Pi does not support all required proposal isolation flags.")
    if require_images and "@files" not in help_result.stdout:
        raise ValueError("Installed Pi does not advertise image file arguments.")
    catalog = subprocess.run([command[0], *_PROPOSAL_FLAGS, "--list-models"], cwd=cwd, env=env,
                             capture_output=True, text=True, timeout=15, check=True)
    provider, model = command[command.index("--provider") + 1], command[command.index("--model") + 1]
    # Pi otherwise fuzzy-matches IDs and can synthesize fallback model records.
    matches = [line.split() for line in catalog.stdout.splitlines() if line.split()[:2] == [provider, model]]
    if len(catalog.stdout) > 4_000_000 or len(matches) != 1:
        raise ProposalValidationError("catalog_route", "Selected provider/model is not an exact available Pi catalog entry.")
    if require_images and (len(matches[0]) != 6 or matches[0][-1] != "yes"):
        raise ProposalValidationError("catalog_vision", "Selected Pi model does not advertise image input support.")
    if require_images:
        # Pi's SDK independently strips images when images.blockImages is set,
        # even for vision models. Respect that setting by rejecting, not silently
        # downgrading the request or modifying the user's global configuration.
        agent_dir = Path(env.get("PI_CODING_AGENT_DIR") or (Path.home() / ".pi" / "agent")).expanduser()
        if not agent_dir.is_absolute():
            agent_dir = Path(cwd) / agent_dir
        settings_file = agent_dir / "settings.json"
        if settings_file.exists():
            if settings_file.stat().st_size > 1_000_000:
                raise ValueError("Cannot verify Pi image settings.")
            settings = json.loads(settings_file.read_text(encoding="utf-8"))
            image_settings = settings.get("images", {})
            if not isinstance(image_settings, dict) or image_settings.get("blockImages", False) is not False:
                raise ProposalValidationError("images_disabled", "Pi image input is disabled or its settings cannot be verified.")


async def _send_pi_proposal(task: ProjectTask, on_event: Optional[EventCallback]) -> BackendTaskResult:
    """Tool-free ephemeral Pi transport; supplied context is the only project input.

    Deliberately bypass RPC, project snapshots, skill/handoff enrichment and
    workflow finalization. The caller owns proposal persistence and application.
    Global Pi provider/auth configuration is retained, but no project resources
    or persistent sessions are loaded. Inline images use private, verified files.
    """
    from distr.core.pi_rpc import PiRpcSession

    process = None
    stage = "input_validation"
    evidence = {"protocol_events": 0, "assistant_messages": 0, "agent_end": False, "output_chars": 0}
    try:
        pi_path = PiRpcSession.find_pi()
        if not pi_path:
            raise ProposalValidationError("route_unavailable", "Pi is not installed.")
        command = _proposal_command(pi_path, task)
        images = _proposal_images(task.adapter_options)
        image_protocol_bytes = sum(((len(data) + 2) // 3) * 4 for _, data in images)
        timeout = task.adapter_options.get("timeout_seconds", 180)
        if type(timeout) not in (int, float) or not 1 <= timeout <= 600:
            raise ValueError("Proposal timeout must be between 1 and 600 seconds.")
        env = {**os.environ, "PI_OFFLINE": "1", "PI_TELEMETRY": "0", "NO_COLOR": "1"}
        # No model-selected path, shared project cwd or ancestor context files.
        with tempfile.TemporaryDirectory(prefix="decisions-pi-proposal-") as cwd:
            stage = "preflight"
            await asyncio.to_thread(_proposal_preflight, command, cwd=cwd, env=env, require_images=bool(images))
            stage = "image_staging"
            for index, (suffix, data) in enumerate(images):
                target = Path(cwd) / f"proposal-image-{index + 1}{suffix}"
                with target.open("xb") as image_file:
                    image_file.write(data)
                target.chmod(0o600)
                # Only generated absolute image paths enter argv. Source text
                # stays on stdin, where @ references are never file arguments.
                command.append("@" + str(target))
            stage = "launch"
            process = await asyncio.create_subprocess_exec(
                *command, cwd=cwd, env=env, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                limit=max(PI_JSONL_STREAM_LIMIT, image_protocol_bytes + 2_000_000),
            )
            _register_oneshot_process(task.project_id, "pi", process, board_id=None,
                                     execution_id=_task_execution_id(task), execution_kind=_task_execution_kind(task))
            async def collect():
                nonlocal stage
                stage = "stdin"
                process.stdin.write(task.instruction.encode("utf-8"))
                await process.stdin.drain()
                process.stdin.close()
                final = None
                ended = False
                wire_bytes = 0
                delta_chars = 0
                images_observed = not images
                stage = "stream"
                while raw := await process.stdout.readline():
                    try:
                        event = json.loads(raw)
                    except (ValueError, UnicodeError):
                        wire_bytes += len(raw)
                        if wire_bytes > 8_000_000 + 2 * image_protocol_bytes:
                            raise ProposalValidationError("protocol_limit", "Proposal protocol output exceeded its limit.")
                        continue  # CLI diagnostics are not proposal output.
                    if not isinstance(event, dict):
                        wire_bytes += len(raw)
                        if wire_bytes > 8_000_000 + 2 * image_protocol_bytes:
                            raise ProposalValidationError("protocol_limit", "Proposal protocol output exceeded its limit.")
                        continue
                    evidence["protocol_events"] += 1
                    kind = event.get("type")
                    # Pi repeats the complete growing assistant message in each
                    # update. Charging every snapshot as new output makes valid
                    # responses hit a quadratic traffic limit. Updates remain
                    # bounded by readline's limit, event count, delta count and
                    # the overall deadline; other protocol data has a byte cap.
                    if kind != "message_update":
                        wire_bytes += len(raw)
                    if (wire_bytes > 8_000_000 + 2 * image_protocol_bytes
                            or evidence["protocol_events"] > 4 * _PROPOSAL_MAX_OUTPUT + 256):
                        raise ProposalValidationError("protocol_limit", "Proposal protocol output exceeded its limit.")
                    message = event.get("message") or {}
                    if kind in {"message_start", "message_end"} and isinstance(message, dict) and message.get("role") == "user":
                        content = message.get("content")
                        if isinstance(content, list):
                            images_observed = sum(isinstance(block, dict) and block.get("type") == "image"
                                                  and bool(block.get("data")) for block in content) == len(images)
                    if kind in {"tool_execution_start", "tool_execution_end"}:
                        raise ProposalValidationError("tool_violation", "Pi violated the proposal tool restriction.")
                    if kind == "error" or event.get("errorMessage"):
                        raise ProposalValidationError("provider_error", "Selected Pi provider failed to generate a proposal.")
                    update = event.get("assistantMessageEvent") or {}
                    if update.get("type") == "text_delta":
                        delta_chars += len(str(update.get("delta") or ""))
                        if delta_chars > _PROPOSAL_MAX_OUTPUT:
                            raise ProposalValidationError("output_limit", "Proposal output exceeded its limit.")
                        evidence["output_chars"] = delta_chars
                        _emit(on_event, event)
                    if kind == "message_end" and (event.get("message") or {}).get("role") == "assistant":
                        message = event["message"]
                        evidence["assistant_messages"] += 1
                        if message.get("stopReason") == "length":
                            raise ProposalValidationError("model_length", "The model hit its output token limit before completing JSON.")
                        if message.get("errorMessage") or message.get("stopReason") in {"error", "aborted", "length", "toolUse"}:
                            raise ProposalValidationError("model_incomplete", "Pi did not complete the proposal.")
                        if any(block.get("type") == "toolCall" for block in message.get("content", []) if isinstance(block, dict)):
                            raise ValueError("Pi attempted a tool call in proposal mode.")
                        if final is not None:
                            raise ProposalValidationError("multiple_messages", "Pi returned multiple proposal messages.")
                        final = _pi_message_text(message)
                        evidence["output_chars"] = len(final)
                        if len(final) > _PROPOSAL_MAX_OUTPUT:
                            raise ProposalValidationError("output_limit", "Proposal output exceeded its limit.")
                    if kind == "agent_end":
                        ended = True
                        evidence["agent_end"] = True
                        break
                if not ended or final is None:
                    raise ProposalValidationError("incomplete_stream", "Pi returned an incomplete proposal stream.")
                if not images_observed:
                    raise ProposalValidationError("images_missing", "Pi did not report all supplied images in its user input.")
                stage = "json_validation"
                # Preserve the complete JSON text; never compact or reconstruct it.
                def pairs(items):
                    value = {}
                    for key, item in items:
                        if key in value:
                            raise ValueError("Duplicate proposal JSON key.")
                        value[key] = item
                    return value
                parsed = json.loads(final, object_pairs_hook=pairs,
                                    parse_constant=lambda _: (_ for _ in ()).throw(ValueError("Invalid JSON constant.")))
                if not isinstance(parsed, dict):
                    raise ValueError("Proposal output must be a JSON object.")
                stage = "process_exit"
                if await process.wait() != 0:
                    raise ProposalValidationError("process_exit", "Pi exited unsuccessfully.")
                return final
            try:
                output = await asyncio.wait_for(collect(), timeout=float(timeout))
                return BackendTaskResult(True, "pi", "pi_proposal", output=output, session_id=task.audit_id,
                                         diagnostics={"stage": "complete", "code": "ok", **evidence})
            finally:
                if process.returncode is None:
                    process.terminate()
                    try:
                        await asyncio.wait_for(process.wait(), timeout=2)
                    except asyncio.TimeoutError:
                        process.kill()
                        await process.wait()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # Provider diagnostics can contain credentials; callers get no raw stderr.
        code = (exc.code if isinstance(exc, ProposalValidationError) else
                "timeout" if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)) else
                "invalid_json" if stage == "json_validation" else "operation_failed")
        code = {"catalog_route": "route_unavailable", "provider_error": "model_error"}.get(code, code)
        message = str(exc) if isinstance(exc, ProposalValidationError) else "The proposal operation failed; inspect its safe stage and code."
        return BackendTaskResult(False, "pi", "pi_proposal",
                                 error=f"Pi proposal failed [{stage}/{code}]: {message}",
                                 diagnostics={"proposal_error": {"stage": stage, "code": code, **evidence,
                                              "exit_code": process.returncode if process is not None else None}},
                                 session_id=task.audit_id)
    finally:
        if process is not None:
            _clear_oneshot_process(task.project_id, "pi", process, board_id=None,
                                   execution_id=_task_execution_id(task), execution_kind=_task_execution_kind(task))

DEFAULT_BACKEND_ID = "pi"

_ONE_SHOT_PROCESS_LOCK = threading.RLock()
_ONE_SHOT_PROCESSES: dict[tuple[int, str, int | None, str | None, int | None], asyncio.subprocess.Process] = {}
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
    timer_running = _confirm_ticket_execution_started(task, process)
    if task.ticket_id and not timer_running:
        await _abort_oneshot_process(process)
        raise ValueError("Execution stopped: its Development timer could not start.")
    _emit(on_event, {"type": "execution_started", "execution_session_id": task.execution_session_id,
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
        return exact if exact in _ONE_SHOT_PROCESSES else None
    prefix = exact[:3]
    matches = [key for key in _ONE_SHOT_PROCESSES if key[:3] == prefix]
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
        _ONE_SHOT_PROCESSES[
            _oneshot_key(project_id, backend_id, board_id, execution_id, execution_kind)
        ] = process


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
        key = _find_oneshot_key(project_id, backend_id, board_id, execution_id, execution_kind)
        if key is None:
            return
        current = _ONE_SHOT_PROCESSES.get(key)
        if process is not None and current is not process:
            return
        _ONE_SHOT_PROCESSES.pop(key, None)


async def abort_backend_process(
    project_id: int,
    backend_id: str,
    *,
    board_id: int | None = None,
    execution_id: int | None = None,
    execution_kind: str | None = None,
) -> bool:
    with _ONE_SHOT_PROCESS_LOCK:
        key = _find_oneshot_key(project_id, backend_id, board_id, execution_id, execution_kind)
        if key is None:
            return False
        process = _ONE_SHOT_PROCESSES.get(key)
    if not process:
        return False
    stopped = await _abort_oneshot_process(process)
    _clear_oneshot_process(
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
    if _kill_owned_worker_group(process):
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
        key = _find_oneshot_key(project_id, backend_id, board_id, execution_id, execution_kind)
        if key is None:
            return False
        process = _ONE_SHOT_PROCESSES.pop(key, None)
    if not process:
        return False
    if _kill_owned_worker_group(process):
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
        process = _ONE_SHOT_PROCESSES.get(key)
        return process is not None and process.returncode is None


def _decisions_api_base() -> str:
    from distr.core.web_runtime import get_local_web_base_url

    return (os.environ.get("DECISIONS_API_BASE") or get_local_web_base_url()).rstrip("/")


def _internal_api_token() -> str:
    try:
        from distr.gui.web.security import get_internal_api_token

        return get_internal_api_token()
    except Exception:
        return (os.environ.get("DECISIONSAI_INTERNAL_API_TOKEN") or "").strip()


def _with_internal_token(url: str) -> str:
    token = _internal_api_token()
    if not token:
        return url
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query.setdefault("internal_token", token)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _first_executable(candidates: list[str]) -> Optional[str]:
    for candidate in candidates:
        found = shutil.which(candidate)
        if found:
            return found
    return None


def _version_for(path: Optional[str], args: list[str] | None = None) -> Optional[str]:
    if not path:
        return None
    try:
        result = subprocess.run(
            [path] + (args or ["--version"]),
            capture_output=True,
            text=True,
            timeout=5,
        )
        text = (result.stdout or result.stderr or "").strip()
        return text.splitlines()[0] if text else None
    except Exception:
        return None


def _cursor_api_key() -> str:
    """Resolve Cursor API key from env or Decisions settings."""
    env_key = (os.environ.get("CURSOR_API_KEY") or "").strip()
    if env_key:
        return env_key
    try:
        from distr.core.settings import load_settings_from_db

        settings = load_settings_from_db() or {}
        return (settings.get("cursor_key") or "").strip()
    except Exception:
        return ""


def _cursor_auth_ready(path: Optional[str]) -> bool:
    if _cursor_api_key():
        return True
    if not path:
        return False
    try:
        result = subprocess.run(
            [path, "status"],
            capture_output=True,
            text=True,
            timeout=8,
        )
        text = f"{result.stdout or ''}\n{result.stderr or ''}".lower()
        if "not logged in" in text or "authentication required" in text:
            return False
        if "logged in" in text or "authenticated" in text:
            return True
        return result.returncode == 0 and "login" not in text
    except Exception:
        return False


def _emit(on_event: Optional[EventCallback], event: dict[str, Any]) -> None:
    if not on_event:
        return
    try:
        on_event(event)
    except Exception:
        pass


def _compact_cli_output(output: str, limit: int = 6000) -> str:
    """Keep useful CLI output while avoiding huge warning preambles."""
    text = (output or "").strip()
    if len(text) <= limit:
        return text
    marker_budget = 80
    head_len = min(1200, max(200, limit // 4))
    tail_len = max(200, limit - head_len - marker_budget)
    head = text[:head_len].rstrip()
    tail = text[-tail_len:].lstrip()
    omitted = len(text) - len(head) - len(tail)
    return f"{head}\n\n[... omitted {omitted} chars of CLI output ...]\n\n{tail}"


def _preferred_model_error(errors: list[str]) -> str:
    """Prefer the provider failure a human can act on over downstream parser noise."""
    clean = [str(value or "").strip() for value in errors if str(value or "").strip()]
    if not clean:
        return ""
    actionable_markers = (
        "429",
        "rate limit",
        "quota",
        "credit",
        "insufficient",
        "unauthorized",
        "authentication",
        "forbidden",
        "model unavailable",
        "provider unavailable",
    )
    for value in reversed(clean):
        if any(marker in value.lower() for marker in actionable_markers):
            return value
    return clean[-1]


class _BoundedCliOutput:
    """Retain useful CLI evidence without allowing chatty workers to exhaust RAM."""

    def __init__(self, *, head_limit: int = 12_000, tail_limit: int = 120_000) -> None:
        self.head_limit = max(0, int(head_limit))
        self.tail_limit = max(0, int(tail_limit))
        self._head = ""
        self._tail = ""
        self._seen = 0

    def append(self, value: str) -> None:
        text = str(value or "")
        if not text:
            return
        self._seen += len(text)
        if len(self._head) < self.head_limit:
            missing = self.head_limit - len(self._head)
            self._head += text[:missing]
            text = text[missing:]
        if text and self.tail_limit:
            self._tail = (self._tail + text)[-self.tail_limit :]

    def render(self) -> str:
        retained = len(self._head) + len(self._tail)
        omitted = max(0, self._seen - retained)
        if not omitted:
            return f"{self._head}{self._tail}"
        return (
            f"{self._head}\n\n"
            f"[... omitted {omitted} chars while bounding live CLI output ...]\n\n"
            f"{self._tail}"
        )


# --- Development-agent tools for non-Pi harnesses (per-run stdio MCP bridge) ---
DEV_MCP_SERVER_NAME = "decisions_dev"
_CURSOR_DEV_MCP_ENV = "DECISIONS_CURSOR_DEV_MCP"  # default on; "off" disables the temp <folder>/.cursor/mcp.json


def _dev_tools_enabled(task: ProjectTask) -> bool:
    """Development turns only; never tool-less, proposal or opted-out turns.

    Read-only / plan turns still get Decisions tools, but only the read-only
    subset (see :data:`READ_ONLY_DEV_TOOLS`, including ``gmail_search``).
    """
    opts = task.adapter_options or {}
    return (
        task.origin == "development"
        and not opts.get("disable_tools")
        and not opts.get("proposal_only")
        and not opts.get("disable_dev_media_tools")
        and not opts.get("disable_dev_agent_tools")
    )


def _dev_tool_env(task: ProjectTask) -> dict[str, str]:
    """Non-secret per-run env for the dev tools (no tokens, ever)."""
    from distr.core.workflow.dev_agent_tools import _READONLY_ENV

    env = {
        "DECISIONS_DEV_AGENT_TOOLS": "1",
        "DECISIONS_PROJECT_FOLDER": str(task.folder or ""),
        "PYTHONPATH": str(Path(__file__).resolve().parents[3]),
        _READONLY_ENV: "1" if (task.adapter_options or {}).get("read_only_expected") else "0",
    }
    if task.chat_id:
        env["DECISIONS_CHAT_ID"] = str(int(task.chat_id))
    db_dir = os.environ.get("DECISIONS_DB_DIR")
    if db_dir:
        env["DECISIONS_DB_DIR"] = db_dir
    return env


def _enabled_dev_tool_names(task: ProjectTask) -> set[str]:
    """Names the worker can actually call for this turn."""
    if not _dev_tools_enabled(task):
        return set()
    from distr.core.workflow.dev_agent_tools import exposed_tools

    return set(exposed_tools(readonly=bool((task.adapter_options or {}).get("read_only_expected"))))


def _missing_required_tools_error(task: ProjectTask) -> str:
    """Plain failure when a required tool was never exposed in this session."""
    required = [
        str(name).strip()
        for name in ((task.adapter_options or {}).get("required_tools") or [])
        if str(name).strip()
    ]
    if not required:
        return ""
    available = _enabled_dev_tool_names(task)
    missing = [name for name in required if name not in available]
    if not missing:
        return ""
    if len(missing) == 1:
        return f"Required tool {missing[0]} was not available in this session."
    return "Required tools were not available in this session: " + ", ".join(missing) + "."


def _dev_mcp_server_spec(task: ProjectTask) -> dict[str, Any]:
    import sys as _sys

    return {
        "command": _sys.executable,
        "args": ["-m", "distr.core.workflow.dev_agent_mcp"],
        "env": _dev_tool_env(task),
    }


def _toml_str(value: str) -> str:
    return json.dumps(str(value))  # JSON string escaping is valid TOML basic-string escaping


def _codex_dev_mcp_args(task: ProjectTask) -> list[str]:
    spec = _dev_mcp_server_spec(task)
    key = f"mcp_servers.{DEV_MCP_SERVER_NAME}"
    env_toml = "{" + ",".join(f"{k}={_toml_str(v)}" for k, v in spec["env"].items()) + "}"
    args_toml = "[" + ",".join(_toml_str(a) for a in spec["args"]) + "]"
    return [
        "-c", f"{key}.command={_toml_str(spec['command'])}",
        "-c", f"{key}.args={args_toml}",
        "-c", f"{key}.env={env_toml}",
        "-c", f'{key}.default_tools_approval_mode="approve"',
        # Approval-gated calls wait inline for the user's click (~40 s).
        "-c", f"{key}.tool_timeout_sec=180",
    ]


def _claude_dev_mcp_args(task: ProjectTask) -> list[str]:
    config = {"mcpServers": {DEV_MCP_SERVER_NAME: {"type": "stdio", **_dev_mcp_server_spec(task)}}}
    return [
        "--mcp-config", json.dumps(config, separators=(",", ":")),
        "--allowedTools", f"mcp__{DEV_MCP_SERVER_NAME}",
    ]


def _cursor_mcp_state_dir() -> Path:
    d = Path(os.path.expanduser("~")) / ".decisions" / "cursor-mcp-backups"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    return d


def _cursor_mcp_keys(target: Path) -> tuple[Path, Path, Path]:
    import hashlib as _hashlib

    key = _hashlib.sha256(str(target).encode()).hexdigest()[:24]
    d = _cursor_mcp_state_dir()
    return d / f"{key}.orig", d / f"{key}.created", d / f"{key}.lock"


def _cursor_mcp_recover(target: Path) -> None:
    """Undo a run that crashed before its finally block (backup outside the project)."""
    orig, created, _lock = _cursor_mcp_keys(target)
    if orig.exists():
        meta = json.loads(orig.read_text())
        target.write_bytes(bytes.fromhex(meta["data"]))
        os.chmod(target, meta["mode"])
        os.utime(target, ns=(meta["atime_ns"], meta["mtime_ns"]))
        orig.unlink()
    elif created.exists():
        target.unlink(missing_ok=True)
        if json.loads(created.read_text()).get("created_dir"):
            try:
                target.parent.rmdir()
            except OSError:
                pass
        created.unlink()


def _cursor_dev_mcp_install(task: ProjectTask) -> Optional[dict[str, Any]]:
    """cursor-agent has no per-run MCP flag (CURSOR_CONFIG_DIR / --add-dir are ignored for
    MCP), so for development turns we add our server to <project>/.cursor/mcp.json for the
    run only. An existing user file is merged and restored byte-for-byte afterwards; a
    backup outside the project allows recovery after a crash. Opt out with
    DECISIONS_CURSOR_DEV_MCP=off."""
    if os.environ.get(_CURSOR_DEV_MCP_ENV, "").strip().lower() in {"off", "0", "false"} or not _dev_tools_enabled(task):
        return None
    import fcntl as _fcntl

    target = Path(task.folder) / ".cursor" / "mcp.json"
    orig, created, lock_path = _cursor_mcp_keys(target)
    lock = open(lock_path, "w")
    try:
        _fcntl.flock(lock, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
    except OSError:
        lock.close()
        return None  # another Cursor dev run on this project holds it; never stack edits
    try:
        _cursor_mcp_recover(target)
        entry = _dev_mcp_server_spec(task)
        if target.exists():
            raw = target.read_bytes()
            try:
                data = json.loads(raw or b"{}")
            except ValueError:
                lock.close()
                return None  # unparseable user file: leave it alone
            if not isinstance(data, dict):
                lock.close()
                return None
            st = target.stat()
            orig.write_text(json.dumps({"data": raw.hex(), "mode": st.st_mode & 0o7777,
                                        "atime_ns": st.st_atime_ns, "mtime_ns": st.st_mtime_ns}))
            os.chmod(orig, 0o600)
            servers = data.get("mcpServers") if isinstance(data.get("mcpServers"), dict) else {}
            merged = {**data, "mcpServers": {**servers, DEV_MCP_SERVER_NAME: entry}}
            target.write_text(json.dumps(merged, indent=1))
            return {"path": target, "lock": lock, "restored_from": orig}
        created_dir = not target.parent.exists()
        created.write_text(json.dumps({"created_dir": created_dir}))
        target.parent.mkdir(exist_ok=True)
        target.write_text(json.dumps({"mcpServers": {DEV_MCP_SERVER_NAME: entry}}, indent=1))
        return {"path": target, "lock": lock, "restored_from": None}
    except Exception:
        try:
            _cursor_mcp_recover(target)
        finally:
            lock.close()
        return None


def _cursor_dev_mcp_remove(state: Optional[dict[str, Any]]) -> None:
    if not state:
        return
    try:
        _cursor_mcp_recover(Path(state["path"]))
    except Exception:
        pass
    finally:
        try:
            state["lock"].close()
        except Exception:
            pass


def _pi_print_command(pi_path: str, task: ProjectTask) -> list[str]:
    """Build a terminal Pi invocation that honours the resolved workflow route."""
    # JSON mode exposes model text, tool calls and errors as they happen. Text
    # mode buffers the whole run, leaving the workflow UI with a heartbeat but
    # no evidence of whether the worker is thinking, using tools or stuck.
    command = [pi_path, "-p", "--mode", "json"]
    if task.adapter_options.get("disable_tools"):
        command.append("--no-tools")
    elif task.adapter_options.get("read_only_expected"):
        # Pi has no filesystem sandbox, but its explicit tool allowlist gives
        # planning/review workers inspection capability without bash/edit/write.
        # This prevents an overeager model from installing dependencies or
        # modifying the project while it is only meant to produce evidence.
        # The installed Pi web-search extension exposes read-only research
        # tools. Planning/review steps need these for source URLs without
        # granting bash, edit, or write access.
        read_only_tools = "read,grep,find,ls,exec"
        read_only_extension = (
            Path(__file__).resolve().parent
            / "pi_extensions"
            / "read_only_exec.ts"
        )
        command.extend(["--extension", str(read_only_extension)])
        if str(task.adapter_options.get("step_role") or "").strip().lower() in {"review", "validation"}:
            read_only_tools += ",web_search,web_fetch"
        if _dev_tools_enabled(task):
            read_only_tools += "," + ",".join(sorted(_enabled_dev_tool_names(task)))
        command.extend(["--tools", read_only_tools])
        if _dev_tools_enabled(task):
            # Keep bash/edit/write off; still attach read-only Decisions tools
            # such as gmail_search.
            import os as _os
            import sys as _sys
            _os.environ.setdefault("DECISIONS_PYTHON", _sys.executable)
            command.extend([
                "--extension",
                str(Path(__file__).resolve().parent / "pi_extensions" / "dev_media_tools.ts"),
            ])
    elif _dev_tools_enabled(task):
        # Development-agent media tools (image_generate, vision_analyze,
        # video_generate) via distr/core/workflow/dev_agent_tools.py.
        # computer_use is intentionally not exposed (disabled scaffold).
        import os as _os
        import sys as _sys
        _os.environ.setdefault("DECISIONS_PYTHON", _sys.executable)
        command.extend([
            "--extension",
            str(Path(__file__).resolve().parent / "pi_extensions" / "dev_media_tools.ts"),
        ])
    model = str(task.model or "").strip()
    provider = str(task.adapter_options.get("model_provider") or "").strip()
    if model and model != "auto":
        # Pi's catalog has nested model ids (for example provider=kilocode,
        # model=openrouter/free). A slash therefore does not mean the provider
        # is encoded for the CLI; honour the resolved provider explicitly.
        if provider:
            command.extend(["--provider", provider])
        command.extend(["--model", model])
    if not task.adapter_options.get("disable_tools"):
        # Pi's own tools (bash/read/grep) refuse secret files and mask secret
        # values in output, the same rules as Decisions' project tools.
        command.extend([
            "--extension",
            str(Path(__file__).resolve().parent / "pi_extensions" / "secret_guard.ts"),
        ])
    if task.execution_session_id and (
        task.origin in {"workflow", "development"} or task.ticket_id
    ):
        command.extend(["--session-id", _pi_workflow_session_id(task)])
    system_prompt = f"You are working on project: {task.project_name}"
    if task.origin == "workflow" or task.adapter_options.get("bounded_automation") == "email_action_items":
        output_token_budget = task.adapter_options.get("output_token_budget")
        try:
            output_token_budget = max(0, int(output_token_budget or 0))
        except (TypeError, ValueError):
            output_token_budget = 0
        if output_token_budget:
            from distr.core.ui_factory.budgets import budget_instruction

            system_prompt += "\n" + budget_instruction(
                str(task.adapter_options.get("step_role") or "workflow"),
                output_token_budget,
            )
        inspection_budget = task.adapter_options.get("inspection_budget")
        inspection_budget = inspection_budget if isinstance(inspection_budget, dict) else {}
        try:
            target_tool_calls = max(0, int(inspection_budget.get("max_tool_calls") or 0))
            hard_tool_calls = max(
                target_tool_calls,
                int(inspection_budget.get("hard_max_tool_calls") or target_tool_calls or 0),
            )
        except (TypeError, ValueError):
            target_tool_calls = 0
            hard_tool_calls = 0
        if target_tool_calls:
            system_prompt += (
                f"\nExecution budget: use at most {target_tool_calls} project-tool calls as the normal target"
                + (f" and never exceed {hard_tool_calls}" if hard_tool_calls else "")
                + ". Inspect only files needed for this ticket. Stop discovery once the expected outputs are supported; "
                "reserve context and a final turn to make the change, run focused checks, and return the workflow report. "
                "Do not spend the final available turn on another inspection command."
            )
        expected_outputs = [
            str(item).strip()
            for item in (task.adapter_options.get("expected_outputs") or [])
            if str(item).strip()
        ]
        if expected_outputs:
            system_prompt += (
                "\nBegin your final response with every exact workflow field label below. "
                "Keep each value concise; use N/A plus a ticket-specific reason when needed:\n"
                + "\n".join(f"{item}: <value>" for item in expected_outputs)
            )
        system_prompt += (
            "\nComplete only the current workflow step. Your final response must end with this "
            "plain-text contract on separate lines:\n"
            "Status: <choose exactly one: completed, failed, or needs_input>\n"
            "Summary: <specific outcome>\n"
            "Files changed: <paths or none>\n"
            "Commands run: <commands or none>\n"
            "Blockers: <details or none>\n"
            "Do not copy the alternatives into Status; choose one exact value. "
            "Do not omit Status, even when no files changed. "
            "Before the contract, start with an honest progress percentage for this step "
            "(for example \"100% done.\" only when the step is finished), then say the result "
            "in complete conversational sentences: no preamble, restated request, raw logs, or closing offers."
        )
    if not task.adapter_options.get('disable_tools') and not task.adapter_options.get('read_only_expected'):
        # Pi restores the last tool declarations when resuming a session. An
        # earlier assessment must not leave a later repair without coding tools.
        command.extend(['--tools', '+read,+bash,+edit,+write,+grep,+find,+ls'])
        command.extend(['--extension', str(Path(__file__).resolve().parent / 'pi_extensions' / 'checked_bash.ts')])
    # Development image attachments go in as real image input (pi ``@file``
    # arguments), so a vision-capable model sees them in the first message
    # instead of only a path plus an OCR excerpt or a separate vision tool.
    image_args = []
    if task.origin == "development":
        for raw_path in (task.adapter_options.get("development_image_paths") or [])[:8]:
            image_path = Path(str(raw_path or ""))
            if image_path.is_absolute() and image_path.is_file():
                image_args.append("@" + str(image_path))
    command.extend([
        "--append-system-prompt",
        system_prompt,
        *image_args,
        task.instruction,
    ])
    return command


def _pi_workflow_session_id(task: ProjectTask) -> str:
    """Return a stable UUID so a failed one-shot can be finalized in place."""
    if task.origin == "development" and task.chat_id:
        source = f"decisionsai-development:{task.project_id}:{task.chat_id}"
        return str(uuid.uuid5(uuid.NAMESPACE_URL, source))
    source = ":".join(
        str(value or "")
        for value in (
            "decisionsai-workflow",
            task.project_id,
            task.run_id,
            task.step_id,
            task.execution_session_id,
        )
    )
    return str(uuid.uuid5(uuid.NAMESPACE_URL, source))


def _pi_message_text(message: Any) -> str:
    """Extract assistant text from a Pi JSON event message without raw logs."""
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "".join(
        str(item.get("text") or "")
        for item in content
        if isinstance(item, dict) and item.get("type") == "text"
    )


async def _finalize_pi_workflow_session(
    *,
    pi_path: str,
    task: ProjectTask,
    on_event: Optional[EventCallback],
    prior_error: str = "",
) -> tuple[str, list[str]]:
    """Ask the same Pi session for its terminal report with tools disabled.

    Some local and hosted tool-capable models finish a one-shot immediately
    after their final tool call.  Throwing that session away causes a needless
    full replay and often a provider escalation.  Resume the exact session once
    in tool-free mode so it can summarize the work and satisfy the deterministic
    workflow contract without performing any additional project action.
    """
    expected_outputs = [
        str(item).strip()
        for item in (task.adapter_options.get("expected_outputs") or [])
        if str(item).strip()
    ]
    instruction = (
        "Finalize the current workflow step now. Do not inspect files or call tools. "
        "Use only the work and tool results already present in this session. "
        "Begin with every exact expected-output label and end with the required "
        "Status, Summary, Files changed, Commands run, and Blockers lines. "
        "If the implementation was not actually completed, choose Status: failed "
        "or Status: needs_input and state the precise blocker; never claim success."
    )
    if "completion_manifest" in {item.lower() for item in expected_outputs}:
        instruction += (
            "\nThe completion_manifest label must be ONE line of JSON: completion_manifest: "
            '{"objective": "...", "inventory": [{"id": "...", "status": "verified|excluded|blocked", '
            '"evidence": ["..."]}], "negative_space_checks": [{"passed": true, "evidence": "..."}], '
            '"journeys": [{"verified": true, "evidence": "..."}], "exclusions": [], "blockers": [], '
            '"independent_audit": {"passed": true, "reviewed_against_original": true, "findings": []}, '
            '"verdict": "complete|incomplete"}. Use verdict incomplete with blockers when work remains.'
        )
    if str(prior_error or "").strip():
        instruction += "\nThe previous report was rejected: " + str(prior_error).strip()[:600]
    if expected_outputs:
        instruction += "\nExpected output labels:\n" + "\n".join(
            f"{item}: <concise value>" for item in expected_outputs
        )
    command = [
        pi_path,
        "-p",
        "--mode",
        "json",
        "--session-id",
        _pi_workflow_session_id(task),
        "--no-tools",
    ]
    provider = str(task.adapter_options.get("model_provider") or "").strip()
    model = str(task.model or "").strip()
    if provider:
        command.extend(["--provider", provider])
    if model and model != "auto":
        command.extend(["--model", model])
    command.append(instruction)

    try:
        finalization_timeout = max(
            30.0,
            min(
                600.0,
                float(
                    task.adapter_options.get("report_timeout_seconds")
                    or PI_WORKFLOW_REPORT_FINALIZATION_TIMEOUT_SECONDS
                ),
            ),
        )
    except (TypeError, ValueError):
        finalization_timeout = PI_WORKFLOW_REPORT_FINALIZATION_TIMEOUT_SECONDS

    _emit(on_event, {
        "type": "workflow_report_finalization_started",
        "backend": "pi",
        "model": model or "auto",
        "message": "Worker finished its tool phase; requesting the final workflow report without tools.",
    })
    output = _BoundedCliOutput(head_limit=12_000, tail_limit=120_000)
    errors: list[str] = []
    process: asyncio.subprocess.Process | None = None
    finalization_deadline = time.monotonic() + finalization_timeout
    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            # ``pi -p`` waits for stdin EOF when stdin is an open pipe/TTY.
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            cwd=task.folder,
            limit=PI_JSONL_STREAM_LIMIT,
        )
        _register_oneshot_process(
            task.project_id,
            "pi",
            process,
            board_id=task.board_id,
            execution_id=_task_execution_id(task),
            execution_kind=_task_execution_kind(task),
        )
        assert process.stdout is not None
        while True:
            try:
                remaining = finalization_deadline - time.monotonic()
                if remaining <= 0:
                    raise asyncio.TimeoutError
                raw = await asyncio.wait_for(process.stdout.readline(), timeout=remaining)
            except asyncio.TimeoutError:
                errors.append(
                    "Pi workflow report finalization timed out after "
                    f"{int(finalization_timeout)} seconds."
                )
                process.terminate()
                break
            if not raw:
                # EOF: stdout is closed, so nothing more can arrive. Looping on
                # readline() here spun until the child was reaped.
                break
            decoded = raw.decode(errors="replace").strip()
            if not decoded:
                continue
            try:
                event = json.loads(decoded)
            except json.JSONDecodeError:
                event = {"type": "executor_output", "message": decoded[:2000]}
            if isinstance(event, dict):
                if event.get("type") == "message_end":
                    message = event.get("message")
                    if isinstance(message, dict) and message.get("role") == "assistant":
                        text = _pi_message_text(message).strip()
                        if text:
                            output.append(text + "\n\n")
                error_message = str(event.get("errorMessage") or "").strip()
                if not error_message and isinstance(event.get("message"), dict):
                    error_message = str(event["message"].get("errorMessage") or "").strip()
                if error_message:
                    errors.append(error_message)
                _emit(on_event, event)
                if event.get("type") == "agent_end":
                    break
        try:
            await asyncio.wait_for(process.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                # Never block forever on a child that ignores SIGTERM.
                process.kill()
                await process.wait()
    except Exception as exc:
        errors.append(str(exc))
    finally:
        if process is not None:
            _clear_oneshot_process(
                task.project_id,
                "pi",
                process,
                board_id=task.board_id,
                execution_id=_task_execution_id(task),
                execution_kind=_task_execution_kind(task),
            )
    final_output = output.render().strip()
    _emit(on_event, {
        "type": "workflow_report_finalization_finished",
        "backend": "pi",
        "model": model or "auto",
        "success": bool(final_output) and not errors,
        "message": (
            "Worker returned its final workflow report."
            if final_output and not errors
            else "Worker could not return a valid final workflow report."
        ),
    })
    return final_output, errors


_STATUS_SYNONYMS = {
    "completed": "completed", "complete": "completed", "done": "completed", "success": "completed",
    "successful": "completed", "succeeded": "completed", "passed": "completed", "pass": "completed", "ok": "completed",
    "failed": "failed", "fail": "failed", "failure": "failed", "error": "failed", "errored": "failed",
    "needs_input": "needs_input", "needs input": "needs_input", "needs-input": "needs_input",
    "needsinput": "needs_input", "blocked": "needs_input", "input_required": "needs_input",
}


_SANDBOX_RESULT_INSTRUCTION = (
    "Sandbox note: this Codex sandbox blocks localhost networking, so the "
    "DecisionsAI callback above may be unreachable. If it fails, skip it: your "
    "final message is captured directly from this process's output. Do not "
    "retry the callback and do not report it as a blocker. End with your "
    "workflow report ('Status: completed|failed|needs_input' plus the requested fields).\n\n"
)

_WORKER_RESULT_CONTRACT = (
    "FINAL MESSAGE CONTRACT: your last message is shown to the user and may be spoken aloud. "
    "Write it for a person: what you did, the outcome, and any evidence or blocker. Give the "
    "result, not your plan — never open with \"I'll ...\" and never mention the callback, "
    "the reporter, or this packet. If blocked, state exactly what you need in one sentence.\n"
)

_CALLBACK_BLOCKER_RE = re.compile(
    r"(?i)(callback|decisionsai|decisions_callback|127\.0\.0\.1|localhost)[^\n]{0,160}"
    r"(unreachable|not reachable|operation not permitted|connection refused|failed|blocked|sandbox)"
    r"|(unreachable|operation not permitted|connection refused)[^\n]{0,160}(callback|127\.0\.0\.1|localhost)"
)


def _strip_sandbox_callback_blockers(text: str) -> str:
    """Drop sandbox callback-reachability noise from a Codex report (item A)."""
    kept = []
    for line in str(text or "").splitlines():
        if _CALLBACK_BLOCKER_RE.search(line) and len(line) < 400:
            continue
        kept.append(line)
    return "\n".join(kept)


class _StatusMatch:
    def __init__(self, status: str):
        self._status = status

    def group(self, _index: int = 0) -> str:
        return self._status


def _extract_report_status(text: str):
    """Find the worker's terminal status tolerantly (fix2, item B).

    Accepts case variants, markdown (bold/italics/backticks/headings/list
    bullets/tables), ``Status -``/``Status =`` separators, JSON objects (plain
    or fenced) with a ``status`` key, and common synonyms. The *last* status
    wins so quoted instructions earlier in the output do not count.
    """
    found: list[str] = []
    for raw in str(text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        cleaned = re.sub(r"[*_`]", "", line)
        cleaned = re.sub(r"^[\s#>+\-]+", "", cleaned).strip()
        table = re.match(r"(?i)^\|\s*status\s*\|\s*([A-Za-z_ -]+?)\s*\|", cleaned)
        if table:
            candidate = table.group(1)
        else:
            plain = re.match(r"(?i)^(?:final\s+|workflow\s+|task\s+)?status\s*[:=\-\u2013\u2014]\s*([A-Za-z_ -]+)", cleaned)
            if not plain:
                continue
            candidate = plain.group(1)
        key = re.sub(r"\s+", " ", candidate.strip().lower()).strip(" .-")
        for option in (key, key.split(" ")[0], " ".join(key.split(" ")[:2])):
            if option in _STATUS_SYNONYMS:
                found.append(_STATUS_SYNONYMS[option])
                break
    for blob in re.findall(r"\{[^{}]*\"status\"\s*:\s*\"([^\"]+)\"[^{}]*\}", str(text or ""), flags=re.I):
        key = blob.strip().lower()
        if key in _STATUS_SYNONYMS:
            found.append(_STATUS_SYNONYMS[key])
    if not found:
        return None
    return _StatusMatch(found[-1])


def _workflow_report_error(
    output: str,
    worker_name: str,
    *,
    expected_outputs: Optional[list[str]] = None,
) -> str:
    """Require a terminal report, while accepting a complete named handoff.

    Small local models occasionally return every field requested by a workflow
    step but omit the redundant ``Status`` line.  The workflow's deterministic
    validator still checks these fields and all downstream evidence; the CLI
    adapter should not discard that useful result before validation can run.
    """
    text = str(output or "").strip()
    if not text:
        return (
            f"{worker_name} exited successfully but returned no completion report; "
            "the workflow treats this as a no-op instead of completed work."
        )
    required = [str(item).strip() for item in (expected_outputs or []) if str(item).strip()]

    def completion_manifest_error() -> str:
        if "completion_manifest" not in {name.lower() for name in required}:
            return ""
        from distr.core.completion_protocol import parse_completion_manifest

        result = parse_completion_manifest(text)
        if result.complete:
            return ""
        details = "; ".join(result.errors) or "manifest verdict is incomplete"
        if result.valid and not result.complete:
            return (
                f"{worker_name} reported an incomplete completion manifest: {details}. "
                "Retry this step after the remaining blockers are corrected, or reply 'retry' to re-run it."
            )
        return (
            f"{worker_name} returned an invalid completion manifest: {details}. "
            "Reply 'retry' to re-run this step; the worker must end with a one-line "
            "'completion_manifest: {...}' JSON object (objective, inventory, negative_space_checks, "
            "journeys, independent_audit, verdict)."
        )

    def has_named_output(name: str) -> bool:
        expected = re.sub(r"[^a-z0-9]+", " ", name.lower()).strip()
        # Small/local models frequently compress a valid handoff onto one line
        # using semicolons (``rerun_results: ...; next_action: ...``). Treat a
        # semicolon as a field boundary just like a newline, while retaining the
        # exact-label requirement so prose that merely mentions a field does not
        # satisfy the contract.
        for line in re.split(r"[;\n]", text):
            # Models commonly return ``**field:** value``, headings, list
            # items, or backticked labels. Those are presentation choices,
            # not missing workflow data.
            cleaned = re.sub(r"^[\s#>*+-]+", "", line).strip()
            cleaned = cleaned.replace("**", "").replace("__", "").replace("`", "")
            label = cleaned.split(":", 1)[0]
            normalized = re.sub(r"[^a-z0-9]+", " ", label.lower()).strip()
            if normalized == expected and ":" in cleaned:
                return True
        return False

    match = _extract_report_status(text)
    if not match:
        lowered = text.lower()
        unresolved = re.search(
            r"(?im)^\s*(?:status|blockers?)\s*:\s*(?:failed|needs[_ ]?input|.+(?:missing|blocked|cannot))\b",
            text,
        )
        has_every_named_output = bool(required) and all(has_named_output(name) for name in required)
        if has_every_named_output and not unresolved and not any(
            marker in lowered
            for marker in ("insufficient credits", "rate limit", "quota", "llm call failed")
        ):
            return completion_manifest_error()
        return (
            f"{worker_name} returned text without the required 'Status: completed' workflow report; "
            "the result remains unverified. The final message must contain a line "
            "'Status: completed' (or failed / needs_input), or JSON {\"status\": \"completed\"}."
        )
    status = match.group(1).lower()
    if status != "completed":
        return f"{worker_name} reported workflow status {status}; the step was not completed."
    missing = [name for name in required if not has_named_output(name)]
    if missing:
        return (
            f"{worker_name} reported Status: completed but omitted required workflow fields: "
            + ", ".join(missing)
            + "."
        )
    return completion_manifest_error()


def _describe_exit(worker: str, returncode: Any) -> str:
    """Explain signal exits instead of a bare negative code (fix2, item C)."""
    try:
        code = int(returncode)
    except (TypeError, ValueError):
        return f"{worker} exited with code {returncode}."
    if code < 0 or code in (130, 137, 143):
        import signal as _signal

        signum = -code if code < 0 else code - 128
        try:
            name = _signal.Signals(signum).name
        except Exception:
            name = f"signal {signum}"
        hint = {
            "SIGINT": "an interrupt (Ctrl-C or a process-group SIGINT) from outside the worker; DecisionsAI's own timeout/cancel use SIGTERM",
            "SIGTERM": "a stop request (DecisionsAI cancel/timeout, a restart, or the OS)",
            "SIGKILL": "a forced kill (memory pressure or a hard stop)",
        }.get(name, "an external signal")
        return f"{worker} was terminated by {name} (exit code {code}): {hint}."
    return f"{worker} exited with code {code}."


def _pi_workflow_report_error(
    output: str,
    *,
    expected_outputs: Optional[list[str]] = None,
) -> str:
    return _workflow_report_error(output, "Pi", expected_outputs=expected_outputs)


def _git_status_short(folder: str) -> list[str]:
    """Return a compact dirty-worktree snapshot for audit context."""
    if not folder or not os.path.isdir(folder):
        return []
    try:
        from distr.core.rtk_support import run_argv_command

        result = run_argv_command(
            # Scope inherited-repository status to the configured project
            # directory. A project may live inside the DecisionsAI checkout;
            # including the parent's unrelated dirty tree bloats every handoff
            # and makes workers reason about files outside their authority.
            ["git", "status", "--short", "--", "."],
            cwd=folder,
            timeout=8,
        )
        if result.returncode != 0:
            return []
        return [line for line in (result.stdout or "").splitlines() if line.strip()][:80]
    except Exception:
        return []


_READ_ONLY_SNAPSHOT_IGNORES = {
    ".decisions",
    # Cursor writes its dev MCP config here for every turn, including read-only
    # reviews. Counting that as a project change failed honest review steps.
    ".cursor",
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "dist",
    "build",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
}


def _workspace_state_snapshot(folder: str) -> dict[str, tuple[int, int]]:
    """Capture a cheap file-state map for read-only workflow enforcement.

    Git porcelain collapses a whole new directory to ``?? directory/``. That
    misses writes inside already-untracked copied trees, so read-only planning
    and review steps also compare path, size and mtime while excluding dependency
    build directories, and Decisions' own durable memory metadata. The map
    stays in-process and only its compact delta is persisted.
    """
    snapshot: dict[str, tuple[int, int]] = {}
    if not folder or not os.path.isdir(folder):
        return snapshot
    root = os.path.abspath(folder)
    ignored_runtime_roots: set[str] = set()
    try:
        # In a source checkout DecisionsAI's runtime database may live below
        # the repository root. Workflow/event writes are observability, not a
        # worker mutating the audited project, and must not create a false
        # read-only violation. Ignore the exact configured runtime root only;
        # a project's own ordinary ``db`` directory remains fully observed.
        from distr.core.paths import DB_DIR

        runtime_root = os.path.abspath(str(DB_DIR))
        if os.path.commonpath([root, runtime_root]) == root:
            ignored_runtime_roots.add(runtime_root)
    except (OSError, ValueError):
        pass
    try:
        for current, dirs, files in os.walk(root):
            current_abs = os.path.abspath(current)
            if any(
                current_abs == ignored or current_abs.startswith(ignored + os.sep)
                for ignored in ignored_runtime_roots
            ):
                dirs[:] = []
                continue
            dirs[:] = [name for name in dirs if name not in _READ_ONLY_SNAPSHOT_IGNORES]
            dirs[:] = [
                name
                for name in dirs
                if os.path.abspath(os.path.join(current_abs, name))
                not in ignored_runtime_roots
            ]
            for name in files:
                path = os.path.join(current, name)
                try:
                    stat = os.stat(path, follow_symlinks=False)
                except OSError:
                    continue
                snapshot[os.path.relpath(path, root)] = (int(stat.st_size), int(stat.st_mtime_ns))
    except OSError:
        pass
    runtime_logs = [path for path in snapshot if path.startswith(f"logs{os.sep}") and path.endswith(".log")]
    if runtime_logs:
        try:
            ignored = subprocess.run(
                ["git", "check-ignore", "-z", "--stdin"], cwd=root,
                input=b"\0".join(os.fsencode(path) for path in runtime_logs) + b"\0",
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=3, check=False,
            )
            if ignored.returncode == 0:
                for path in ignored.stdout.split(b"\0"):
                    snapshot.pop(os.fsdecode(path), None)
        except (OSError, subprocess.TimeoutExpired):
            pass
    return snapshot


def _workspace_state_delta(
    before: dict[str, tuple[int, int]],
    after: dict[str, tuple[int, int]],
    *,
    limit: int = 80,
) -> dict[str, Any]:
    added = sorted(set(after) - set(before))
    deleted = sorted(set(before) - set(after))
    modified = sorted(path for path in set(before) & set(after) if before[path] != after[path])
    return {
        "changed": bool(added or deleted or modified),
        "added": added[:limit],
        "modified": modified[:limit],
        "deleted": deleted[:limit],
        "total_changed": len(added) + len(modified) + len(deleted),
        "truncated": len(added) + len(modified) + len(deleted) > limit,
    }


async def _cli_progress_watch(task, started_at):
    if not (task.ticket_id or task.origin in {"development", "workflow"}):
        return None
    if task.adapter_options.get("bounded_automation") == "email_action_items":
        return None
    from distr.core.project_cli_backends.progress_watch import ProgressWatch
    from distr.core.workflow.run_limits import run_limits_for_scope

    limits = await asyncio.to_thread(run_limits_for_scope, chat_id=task.chat_id,
                                     ticket_id=task.ticket_id, run_id=task.run_id)
    if task.execution_session_id:
        from dataclasses import asdict
        from distr.core.kanban.project_execution import append_execution_event

        await asyncio.to_thread(append_execution_event, task.execution_session_id, "run_limits_resolved",
                                payload={"resolved_run_limits": asdict(limits)})
    snapshot = await asyncio.to_thread(_workspace_state_snapshot, task.folder)
    return ProgressWatch(limits, started_at, snapshot)


async def _check_cli_progress(watch, task, process, on_event):
    if watch is None or process.returncode is not None:
        return None
    now = time.monotonic()
    if now >= watch.next_snapshot_at or watch.stop(now):
        watch.observe_files(await asyncio.to_thread(_workspace_state_snapshot, task.folder), now)
        watch.next_snapshot_at = now + 5
    report = watch.stop(now)
    if report:
        await _abort_oneshot_process(process)
        report.update(ticket_id=task.ticket_id, run_id=task.run_id, chat_id=task.chat_id,
                      execution_session_id=task.execution_session_id)
        _emit(on_event, {"type": "backend_run_incomplete",
                         "summary": f"Run INCOMPLETE ({report['run_status']}).", **report})
    return report


def _completion_contract_error(
    result: BackendTaskResult,
    *,
    read_only_expected: bool,
    mutation_expected: bool,
    workspace_state_delta: dict[str, Any],
    normalized_result: dict[str, Any],
    required_tools_error: str = "",
) -> str:
    """Reject empty or unevidenced success before it reaches lifecycle state."""
    if not result.success or getattr(result, "waits_for_human", False):
        return ""
    if required_tools_error:
        return required_tools_error
    report_text = str(
        normalized_result.get("summary") or normalized_result.get("output") or ""
    ).strip()
    artifacts = list(normalized_result.get("artifacts") or [])
    memory_delta = (
        normalized_result.get("memory_delta")
        if isinstance(normalized_result.get("memory_delta"), dict)
        else {}
    )
    changed_files = list(memory_delta.get("changed_files") or [])
    mutation_observed = bool(
        workspace_state_delta.get("changed") or artifacts or changed_files
    )
    contract_errors: list[str] = []
    if not report_text:
        contract_errors.append("a non-empty completion report")
    if read_only_expected and workspace_state_delta.get("changed"):
        contract_errors.append("the required read-only workspace boundary")
    if mutation_expected and not mutation_observed:
        contract_errors.append("an observed project workspace change or artifact")
    if not contract_errors:
        return ""
    return "Worker claimed success without " + " and ".join(contract_errors) + "."


class PiBackend(ProjectCliBackend):
    id = "pi"
    name = "Pi"
    description = "Pi coding agent via RPC. This remains the default project backend."
    supports_rpc = True
    supports_install = False
    setup_instructions = "Install Pi with: npm install -g @mariozechner/pi-coding-agent"
    capabilities = BackendCapabilities(
        persistent_session=True,
        steering=True,
        resume=True,
        tools=True,
        files=True,
        structured_output=True,
        local_execution=True,
    )

    def steer(self, message: str, **context: Any) -> dict[str, Any]:
        from distr.core.pi_rpc import get_rpc_session

        project_id = context.get("project_id")
        # Tracked runs use one-shot workers. The project RPC session
        # belongs to interactive chat and cannot identify that workflow run.
        rpc = get_rpc_session(int(project_id)) if project_id and context.get("run_id") is None else None
        if rpc and rpc.is_alive:
            delivered = bool(rpc.steer(message))
            return {
                "success": delivered,
                "delivered": delivered,
                "method": "pi_rpc",
                "backend_id": self.id,
                "error": "" if delivered else "Pi RPC steer was not accepted",
            }
        return {
            "success": True,
            "delivered": False,
            "method": "queued",
            "backend_id": self.id,
            "error": "No live session; steering remains queued on the workflow run",
        }

    def check_availability(self) -> BackendStatus:
        from distr.core.pi_rpc import PiRpcSession

        path = PiRpcSession.find_pi()
        installed = bool(path)
        return BackendStatus(
            id=self.id,
            name=self.name,
            installed=installed,
            ready=installed,
            state="ready" if installed else "missing",
            message="Pi is installed and ready." if installed else "Pi is not installed.",
            path=path,
            version=_version_for(path),
            setup_required=not installed,
            setup_instructions=self.setup_instructions,
            supports_rpc=True,
            supports_install=False,
        )

    async def send_task(self, task: ProjectTask, on_event: Optional[EventCallback] = None) -> BackendTaskResult:
        from distr.core.pi_rpc import PiRpcSession, get_or_create_rpc_session

        if task.adapter_options.get("proposal_only"):
            return await _send_pi_proposal(task, on_event)

        pi_path = PiRpcSession.find_pi()
        if not pi_path:
            return BackendTaskResult(False, self.id, "pi", error=self.setup_instructions, session_id=task.audit_id)

        last_error = ""
        # Persistent Pi RPC is intentionally fire-and-forget. It is suitable for
        # an interactive chat/terminal turn, but never for tracked ticket work:
        # those callers need the terminal report and workspace evidence before
        # they can update lifecycle state or learn provider health.
        interactive_rpc = (
            task.origin in {"cli", "desktop", "telegram"}
            and not task.ticket_id
            and not task.adapter_options.get("mutation_expected")
        )
        if interactive_rpc:
            try:
                rpc = await get_or_create_rpc_session(task.project_id, task.folder, board_id=task.board_id)
                if rpc.send_prompt(task.instruction, origin=task.origin):
                    return BackendTaskResult(True, self.id, "pi_rpc", session_id=task.audit_id)
            except Exception as exc:
                # Fall through to one-shot print mode. The caller still gets a clear
                # engine value so later routing/fallback can distinguish the path.
                last_error = str(exc)
            else:
                last_error = "Pi RPC did not accept the prompt."

        provider = str(task.adapter_options.get("model_provider") or "")
        loaded = None
        if task.model and (provider.lower() in {"", "ollama", "local"}):
            loaded = ollama_model_loaded(task.model)
        timing = resolve_worker_timing(
            backend_id=self.id,
            model=task.model or "auto",
            provider=provider,
            complexity=task.ticket_complexity,
            configured_timeout_seconds=task.adapter_options.get("timeout_seconds"),
            model_loaded=loaded,
        )

        started_at = time.monotonic()
        watch = await _cli_progress_watch(task, started_at)
        stop_report = None
        safety_seconds = watch.limits.hard_seconds if watch else timing.timeout_seconds
        _emit(on_event, {
            "type": "backend_started",
            "backend": self.id,
            "model": task.model or "auto",
            "timeout_seconds": safety_seconds,
            "model_loaded": timing.model_loaded,
            "timing_rationale": timing.rationale,
            "message": f"Pi worker started; safety ceiling {safety_seconds}s",
        })
        output_capture = _BoundedCliOutput(head_limit=4_000, tail_limit=40_000)
        assistant_deltas = _BoundedCliOutput(head_limit=8_000, tail_limit=120_000)
        assistant_messages = _BoundedCliOutput(head_limit=12_000, tail_limit=120_000)
        final_assistant = ""
        model_errors: list[str] = []
        progress_events = 0
        last_progress_at = started_at
        warned_no_progress = False
        timed_out = False
        saw_agent_end = False
        inspection_budget_exceeded = False
        inspection_tool_calls = 0
        raw_inspection_budget = task.adapter_options.get("inspection_budget")
        inspection_budget = raw_inspection_budget if isinstance(raw_inspection_budget, dict) else {}
        try:
            max_inspection_tool_calls = max(0, int(inspection_budget.get("max_tool_calls") or 0))
        except (TypeError, ValueError):
            max_inspection_tool_calls = 0
        inspection_enforcement = str(inspection_budget.get("enforcement") or "hard").strip().lower()
        try:
            hard_max_inspection_tool_calls = max(
                max_inspection_tool_calls,
                int(inspection_budget.get("hard_max_tool_calls") or max_inspection_tool_calls or 0),
            )
        except (TypeError, ValueError):
            hard_max_inspection_tool_calls = max_inspection_tool_calls
        inspection_budget_warned = False
        bounded_automation = (
            task.origin == "development"
            and task.adapter_options.get("bounded_automation") == "email_action_items"
        )
        # Long ticket/thread runs checkpoint before the hard ceiling: stop the
        # tool phase early and ask the same durable session for a progress
        # report, so "continue" resumes instead of starting over empty-handed.
        checkpointable = bool(task.execution_session_id) and bool(
            task.origin in {"workflow", "development"} or task.ticket_id
        ) and not bounded_automation
        checkpoint_reserve = min(150, max(60, int(timing.timeout_seconds * 0.15)))
        tool_phase_limit = (
            min(300, max(1, int(task.adapter_options.get("tool_phase_timeout_seconds") or 300)))
            if bounded_automation
            else max(60, timing.timeout_seconds - checkpoint_reserve)
            if checkpointable
            else timing.timeout_seconds
        )
        tool_phase_expired = False
        process: asyncio.subprocess.Process | None = None
        try:
            command = _pi_print_command(pi_path, task)
            env = {**os.environ, **_dev_tool_env(task)} if _dev_tools_enabled(task) else None
            task.verify_launch_scope()
            process = await asyncio.create_subprocess_exec(
                *command,
                # ``pi -p`` stalls until stdin EOF if stdin is inherited open.
                stdin=asyncio.subprocess.DEVNULL,
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=task.folder,
                limit=PI_JSONL_STREAM_LIMIT,
                # fix2 (item C): own process group, so a terminal Ctrl-C / SIGINT
                # aimed at DecisionsAI's group no longer kills Pi mid-turn
                # (the historic "exit code -2"). Timeout/cancel paths still
                # signal this process directly.
                start_new_session=True,
            )
            _register_oneshot_process(
                task.project_id,
                self.id,
                process,
                board_id=task.board_id,
                execution_id=_task_execution_id(task),
                execution_kind=_task_execution_kind(task),
            )
            await _confirm_spawned_execution(task, process, on_event)
            assert process.stdout is not None
            while True:
                elapsed = time.monotonic() - started_at
                stop_report = await _check_cli_progress(watch, task, process, on_event)
                if stop_report:
                    break
                if watch is None and (bounded_automation or checkpointable) and elapsed >= tool_phase_limit:
                    tool_phase_expired = True
                    process.terminate()
                    break
                if watch is None and elapsed >= timing.timeout_seconds:
                    timed_out = True
                    process.terminate()
                    break
                try:
                    wait_for_output = watch.read_timeout(time.monotonic()) if watch else 10.0
                    raw = await asyncio.wait_for(process.stdout.readline(), timeout=wait_for_output)
                except asyncio.TimeoutError:
                    raw = b""
                    if process.returncode is not None:
                        break
                    idle_seconds = round(time.monotonic() - (watch.last_progress_at if watch else last_progress_at), 1)
                    logger.info(
                        "Pi workflow heartbeat audit_id=%s elapsed=%.1fs idle=%.1fs model=%s",
                        task.audit_id, elapsed, idle_seconds, task.model or "auto",
                    )
                    progress_state = "working" if progress_events else (
                        "loading_model" if timing.model_loaded is False else "awaiting_first_output"
                    )
                    _emit(on_event, {
                        "type": "heartbeat",
                        "backend": self.id,
                        "model": task.model or "auto",
                        "elapsed_seconds": round(elapsed, 1),
                        "seconds_since_progress": idle_seconds,
                        "progress_events": progress_events,
                        "progress_state": progress_state,
                        "timeout_seconds": safety_seconds,
                        "model_loaded": timing.model_loaded,
                        "timing_rationale": timing.rationale,
                        "message": (
                            f"Pi worker: {progress_state.replace('_', ' ')} "
                            f"({int(elapsed)}s; last evidence {int(idle_seconds)}s ago)"
                        ),
                    })
                    warning_after = 300 if timing.model_loaded is not True else 120
                    if idle_seconds >= warning_after and not warned_no_progress:
                        warned_no_progress = True
                        _emit(on_event, {
                            "type": "progress_warning",
                            "backend": self.id,
                            "model": task.model or "auto",
                            "elapsed_seconds": round(elapsed, 1),
                            "seconds_since_progress": idle_seconds,
                            "message": (
                                "No model text or tool event has arrived yet; the run is still "
                                "cancelable and should be rerouted if this continues."
                            ),
                        })
                    continue
                if not raw:
                    if process.returncode is not None:
                        break
                    continue
                decoded = raw.decode(errors="replace").strip()
                if not decoded:
                    continue
                output_capture.append(decoded + "\n")
                try:
                    event = json.loads(decoded)
                except json.JSONDecodeError:
                    event = {
                        "type": "executor_output",
                        "message": decoded[:2000],
                    }
                progress_events += 1
                last_progress_at = time.monotonic()
                if isinstance(event, dict):
                    if watch:
                        watch.observe(event, time.monotonic())
                    event_type = str(event.get("type") or "")
                    if event_type == "tool_execution_start" and max_inspection_tool_calls:
                        inspection_tool_calls += 1
                        if (
                            inspection_enforcement == "soft"
                            and inspection_tool_calls > max_inspection_tool_calls
                            and inspection_tool_calls <= hard_max_inspection_tool_calls
                            and not inspection_budget_warned
                        ):
                            inspection_budget_warned = True
                            _emit(on_event, {
                                "type": "inspection_budget_warning",
                                "backend": self.id,
                                "model": task.model or "auto",
                                "observed_tool_calls": inspection_tool_calls,
                                "max_tool_calls": max_inspection_tool_calls,
                                "hard_max_tool_calls": hard_max_inspection_tool_calls,
                                "message": (
                                    f"Inspection passed its {max_inspection_tool_calls}-call target; "
                                    f"allowing a bounded finish up to {hard_max_inspection_tool_calls} calls."
                                ),
                            })
                        hard_limit = (
                            hard_max_inspection_tool_calls
                            if inspection_enforcement == "soft"
                            else max_inspection_tool_calls
                        )
                        if inspection_tool_calls > hard_limit:
                            inspection_budget_exceeded = True
                            _emit(on_event, {
                                "type": "inspection_budget_exceeded",
                                "backend": self.id,
                                "model": task.model or "auto",
                                "observed_tool_calls": inspection_tool_calls,
                                "max_tool_calls": max_inspection_tool_calls,
                                "hard_max_tool_calls": hard_limit,
                                "message": (
                                    f"Inspection stopped after {inspection_tool_calls} tool calls; "
                                    f"this step's hard ceiling is {hard_limit}."
                                ),
                            })
                            process.terminate()
                            break
                    assistant_event = event.get("assistantMessageEvent")
                    if isinstance(assistant_event, dict) and assistant_event.get("type") == "text_delta":
                        assistant_deltas.append(str(assistant_event.get("delta") or ""))
                    if event_type == "message_end":
                        message = event.get("message")
                        if isinstance(message, dict) and message.get("role") == "assistant":
                            message_text = _pi_message_text(message).strip()
                            if message_text:
                                final_assistant = message_text
                                assistant_messages.append(message_text + "\n\n")
                    error_message = str(event.get("errorMessage") or "").strip()
                    if not error_message and isinstance(event.get("message"), dict):
                        error_message = str(event["message"].get("errorMessage") or "").strip()
                    if error_message:
                        model_errors.append(error_message)
                    _emit(on_event, event)
                    if (
                        bounded_automation
                        and event_type == "tool_execution_end"
                        and hard_max_inspection_tool_calls
                        and inspection_tool_calls >= hard_max_inspection_tool_calls
                    ):
                        # Finish the accepted call before stopping. Its result
                        # stays in the durable session for the report-only turn.
                        inspection_budget_exceeded = True
                        process.terminate()
                        break
                    # In one-shot JSON mode Pi's ``agent_end`` event is the
                    # terminal protocol signal. Some provider/extension
                    # combinations leave the wrapper process alive after that
                    # signal, which previously made a completed workflow sit
                    # silent until the outer 15-minute timeout cancelled it.
                    # Stop consuming after the terminal event; the bounded
                    # assistant report above is already authoritative and is
                    # still checked against the workflow return contract.
                    if event_type == "agent_end":
                        saw_agent_end = True
                        break
            try:
                await asyncio.wait_for(process.wait(), timeout=1.0 if saw_agent_end else 5.0)
            except asyncio.TimeoutError:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    process.kill()
                    await process.wait()
        except _WorkerScopeChanged:
            raise
        except asyncio.CancelledError:
            if process and process.returncode is None:
                await _abort_oneshot_process(process)
            raise
        except Exception as exc:
            model_errors.append(str(exc))
        finally:
            if process is not None:
                _clear_oneshot_process(
                    task.project_id,
                    self.id,
                    process,
                    board_id=task.board_id,
                    execution_id=_task_execution_id(task),
                    execution_kind=_task_execution_kind(task),
                )

        # Pi can emit a complete workflow report and then add a short epilogue
        # in a second assistant message. Selecting only the final message loses
        # the named handoff fields and Status contract, causing a false failure
        # and unnecessary provider escalation. Preserve the bounded sequence of
        # assistant messages; raw JSON/tool logs remain in execution events.
        output = (
            assistant_messages.render()
            or final_assistant
            or assistant_deltas.render()
        ).strip()
        if stop_report:
            return BackendTaskResult(
                False, self.id, "pi_cli",
                error=f"Run INCOMPLETE ({stop_report['run_status']}).", session_id=task.audit_id,
                diagnostics={"incomplete_report": stop_report},
            )
        returncode = process.returncode if process is not None else 1
        report_error = (
            _pi_workflow_report_error(
                output,
                expected_outputs=task.adapter_options.get("expected_outputs"),
            )
            if task.origin == "workflow" or bounded_automation
            else ""
        )
        recoverable_terminal_errors = bool(model_errors) and saw_agent_end and all(
            any(marker in str(item or "").lower() for marker in (
                "stream ended without finish_reason",
                "stream closed",
                "unexpected eof",
                "connection reset",
            ))
            for item in model_errors
        )
        finalized_after_guardrail = False
        needs_terminal_report = bool(
            report_error
            or (task.ticket_id and not output)
            or (bounded_automation and (tool_phase_expired or inspection_budget_exceeded))
            or (checkpointable and tool_phase_expired)
        )
        if (
            (task.origin == "workflow" or task.ticket_id or bounded_automation or checkpointable)
            and task.execution_session_id
            and needs_terminal_report
            and not timed_out
            and (
                inspection_budget_exceeded
                or tool_phase_expired
                or (
                    saw_agent_end
                    and (not model_errors or recoverable_terminal_errors)
                )
            )
        ):
            finalized_output, finalization_errors = await _finalize_pi_workflow_session(
                pi_path=pi_path,
                task=task,
                on_event=on_event,
                prior_error=str(report_error or "") or (
                    "The time budget ran out. Report only what is verifiably done, then list what is left "
                    "under Blockers as 'Remaining: ...' so the next run can continue from this session."
                    if checkpointable and tool_phase_expired else ""
                ),
            )
            if finalized_output:
                output = finalized_output
                report_error = _pi_workflow_report_error(
                    output,
                    expected_outputs=task.adapter_options.get("expected_outputs"),
                )
                if not report_error and (inspection_budget_exceeded or tool_phase_expired):
                    # The guardrail already prevented the extra tool call. A
                    # tool-free terminal report from the same durable session
                    # is the desired bounded recovery, not a reason to discard
                    # all evidence and switch providers.
                    inspection_budget_exceeded = False
                    finalized_after_guardrail = True
            if finalization_errors:
                model_errors.extend(finalization_errors)
        transient_after_report = bool(model_errors) and all(
            any(marker in str(item or "").lower() for marker in (
                "connection error",
                "connection reset",
                "stream closed",
                "stream ended without finish_reason",
                "unexpected eof",
            ))
            for item in model_errors
        )
        ignored_transient_errors = transient_after_report and not report_error
        terminal_event_ok = (
            (saw_agent_end or finalized_after_guardrail)
            and not report_error
            and (not model_errors or ignored_transient_errors)
        )
        if inspection_budget_exceeded:
            error = (
                f"Inspection budget exceeded: model used {inspection_tool_calls} tool calls; "
                f"this step's hard ceiling is {hard_max_inspection_tool_calls if inspection_enforcement == 'soft' else max_inspection_tool_calls}."
            )
        elif timed_out:
            error = (
                f"Pi worker reached its {timing.timeout_seconds}s safety ceiling "
                f"({timing.rationale}); the workflow was stopped cleanly."
            )
        elif checkpointable and tool_phase_expired:
            error = (
                f"Paused near the {timing.timeout_seconds}s time limit and saved its progress. "
                "Say continue to resume from the same session."
            )
        elif model_errors and not ignored_transient_errors:
            error = _preferred_model_error(model_errors)
        elif returncode != 0 and not terminal_event_ok:
            error = _describe_exit("Pi", returncode)
        else:
            error = report_error
        missing_tools_error = _missing_required_tools_error(task)
        if missing_tools_error:
            error = missing_tools_error
        ok = (
            (returncode == 0 or terminal_event_ok)
            and not timed_out
            and (not model_errors or ignored_transient_errors)
            and not error
        )
        if not output and output_capture.render().strip() and not error:
            error = _pi_workflow_report_error("") if task.origin == "workflow" else "Pi returned no assistant text."
            ok = False
        _emit(on_event, {
            "type": "backend_finished",
            "backend": self.id,
            "model": task.model or "auto",
            "elapsed_seconds": round(time.monotonic() - started_at, 1),
            "success": ok,
        })
        return BackendTaskResult(
            ok,
            self.id,
            "pi_cli",
            # Preserve both the opening handoff fields and terminal contract.
            # A hard prefix slice silently removed fields placed at the end of
            # otherwise successful local-model responses and caused false
            # validation failures plus pointless retries.
            output=_compact_cli_output(output, limit=12_000),
            error=error or ("" if ok else last_error),
            session_id=task.audit_id,
        )

    def get_messages(self, project_id: int) -> list[dict[str, Any]]:
        from distr.core.pi_rpc import get_rpc_session

        rpc = get_rpc_session(project_id)
        if not rpc:
            return []
        return rpc.get_messages()

    def get_buffer(self, project_id: int, lines: int = 100) -> str:
        from distr.core.pi_rpc import get_rpc_session

        rpc = get_rpc_session(project_id)
        return rpc.get_buffer(lines) if rpc else ""

    async def restart(self, project_id: int, folder: str) -> BackendTaskResult:
        from distr.core.pi_rpc import get_or_create_rpc_session, kill_rpc_session

        await kill_rpc_session(project_id)
        rpc = await get_or_create_rpc_session(project_id, folder)
        return BackendTaskResult(True, self.id, "pi_rpc", output="", error="" if rpc.is_alive else "Pi session did not start.")


class OneShotCliBackend(ProjectCliBackend):
    executable_candidates: list[str] = []
    command_args: list[str] = []
    structured_jsonl = False
    capabilities = BackendCapabilities(
        steering=True,
        tools=True,
        files=True,
        structured_output=True,
    )

    def steer(self, message: str, **context: Any) -> dict[str, Any]:
        return {
            "success": True,
            "delivered": False,
            "method": "queued",
            "backend_id": self.id,
        }

    def check_availability(self) -> BackendStatus:
        path = _first_executable(self.executable_candidates)
        installed = bool(path)
        return BackendStatus(
            id=self.id,
            name=self.name,
            installed=installed,
            ready=installed,
            state="ready" if installed else "missing",
            message=f"{self.name} is installed and ready." if installed else f"{self.name} command was not found.",
            path=path,
            version=_version_for(path),
            setup_required=not installed,
            setup_instructions=self.setup_instructions,
            supports_rpc=False,
            supports_install=False,
        )

    def _build_command(self, executable: str, task: ProjectTask) -> list[str]:
        return [executable] + self.command_args + [task.instruction]

    def _subprocess_env(self) -> dict[str, str]:
        return {**os.environ, "TERM": "dumb"}

    def _task_subprocess_env(self, task: ProjectTask) -> dict[str, str]:
        return self._subprocess_env()

    def _result_output(self, output: str) -> str:
        """Return the compact result handed to validation and the next step."""
        return _compact_cli_output(output)

    def _terminal_error(self, output: str) -> str:
        return ""

    def _usage_from_output(self, output: str) -> dict[str, Any]:
        """Return normalized usage when a one-shot CLI exposes it."""
        return {}

    def _protocol_events(
        self,
        text: str,
        buffered: str = "",
        *,
        flush: bool = False,
    ) -> tuple[list[dict[str, Any]], str]:
        """Decode complete JSONL protocol records without exposing transport text."""
        payload = buffered + text
        lines = payload.splitlines(keepends=True)
        remainder = ""
        if lines and not lines[-1].endswith(("\n", "\r")) and not flush:
            remainder = lines.pop()
        events: list[dict[str, Any]] = []
        for line in lines:
            try:
                event = json.loads(line.strip())
            except (TypeError, json.JSONDecodeError):
                continue
            if isinstance(event, dict):
                events.append(event)
        return events, remainder

    async def send_task(self, task: ProjectTask, on_event: Optional[EventCallback] = None) -> BackendTaskResult:
        if task.adapter_options.get("proposal_only"):
            return BackendTaskResult(False, self.id, self.id, error="This backend does not support proposal_only.",
                                     diagnostics={"proposal_error": {"stage": "input_validation", "code": "route_unavailable"}})
        status = self.setup_status()
        if not status.ready or not status.path:
            msg = (status.message or status.setup_instructions or f"{self.name} is not ready.").strip()
            return BackendTaskResult(False, self.id, self.id, error=msg, session_id=task.audit_id)

        _emit(on_event, {"type": "agent_start", "backend": self.id})
        _emit(on_event, {"type": "message_start", "message": {"role": "user", "content": task.instruction}})
        _emit(on_event, {"type": "message_end", "message": {"role": "user", "content": task.instruction}})
        _emit(on_event, {"type": "message_update", "assistantMessageEvent": {"type": "start"}})
        _emit(on_event, {"type": "message_update", "assistantMessageEvent": {"type": "text_start"}})

        cmd = self._build_command(status.path, task)
        _emit(on_event, {
            "type": "command_start",
            "backend": self.id,
            "command": cmd[:-1] + ["<instruction>"],
            "cwd": task.folder,
        })
        started_at = time.monotonic()
        watch = await _cli_progress_watch(task, started_at)
        stop_report = None
        try:
            env = self._task_subprocess_env(task)
            task.verify_launch_scope()
            process = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=task.folder,
                # One-shot CLIs get the instruction via argv; never inherit stdin.
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=env,
                start_new_session=True,
            )
            _register_oneshot_process(
                task.project_id,
                self.id,
                process,
                board_id=task.board_id,
                execution_id=_task_execution_id(task),
                execution_kind=_task_execution_kind(task),
            )
            await _confirm_spawned_execution(task, process, on_event)
        except _WorkerScopeChanged:
            raise
        except Exception as exc:
            msg = f"Failed to start {self.name}: {exc}"
            _emit(on_event, {"type": "error", "message": msg})
            _emit(on_event, {"type": "agent_end", "backend": self.id})
            return BackendTaskResult(False, self.id, self.id, error=msg, session_id=task.audit_id)

        output_buffer = _BoundedCliOutput()
        protocol_buffer = ""
        watch_protocol_buffer = ""
        last_heartbeat_at = started_at
        from distr.core.workflow.run_limits import resolve_run_limits

        try:
            safety_ceiling = max(
                1,
                int((task.adapter_options or {}).get("timeout_seconds") or resolve_run_limits().hard_seconds),
            )
        except (TypeError, ValueError):
            safety_ceiling = resolve_run_limits().hard_seconds
        timed_out = False

        def _emit_liveness_heartbeat() -> None:
            nonlocal last_heartbeat_at
            now = time.monotonic()
            elapsed = round(now - started_at, 1)
            _emit(on_event, {
                "type": "heartbeat",
                "backend": self.id,
                "model": task.model or "auto",
                "elapsed_seconds": elapsed,
                "message": f"{self.name} is still running ({int(elapsed)}s)",
            })
            last_heartbeat_at = now

        try:
            assert process.stdout is not None
            while True:
                stop_report = await _check_cli_progress(watch, task, process, on_event)
                if stop_report:
                    rc = process.returncode
                    break
                remaining = safety_ceiling - (time.monotonic() - started_at)
                if watch is None and remaining <= 0:
                    timed_out = True
                    process.terminate()
                    break
                try:
                    chunk = await asyncio.wait_for(
                        process.stdout.read(4096),
                        timeout=watch.read_timeout(time.monotonic()) if watch else min(10.0, max(0.1, remaining)),
                    )
                except asyncio.TimeoutError:
                    if watch is None and time.monotonic() - started_at >= safety_ceiling:
                        timed_out = True
                        process.terminate()
                        break
                    _emit_liveness_heartbeat()
                    continue
                if not chunk:
                    break
                text = chunk.decode("utf-8", errors="replace")
                output_buffer.append(text)
                if self.structured_jsonl:
                    if watch:
                        raw_events, watch_protocol_buffer = OneShotCliBackend._protocol_events(
                            self, text, watch_protocol_buffer,
                        )
                        for raw_event in raw_events:
                            watch.observe(raw_event, time.monotonic())
                    protocol_events, protocol_buffer = self._protocol_events(
                        text,
                        protocol_buffer,
                    )
                    for protocol_event in protocol_events:
                        _emit(on_event, protocol_event)
                else:
                    _emit(on_event, {"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": text}})
                # A chatty CLI can continuously produce output, so the read
                # timeout above never fires. Emit a real heartbeat on elapsed
                # time as well; otherwise Mission Control falsely reports a
                # dead worker while it is actively streaming commands.
                if time.monotonic() - last_heartbeat_at >= 10.0:
                    _emit_liveness_heartbeat()
            try:
                rc = await asyncio.wait_for(process.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                process.kill()
                rc = await process.wait()
        except asyncio.CancelledError:
            # Workflow timeouts and user cancellation must stop the underlying
            # provider process too. Without this, the run can be marked failed
            # while Codex/Pi/Claude continues consuming resources in the background.
            await _abort_oneshot_process(process)
            _emit(on_event, {"type": "error", "message": f"{self.name} execution cancelled."})
            _emit(on_event, {"type": "agent_end", "backend": self.id})
            raise
        except Exception as exc:
            try:
                process.kill()
            except Exception:
                pass
            rc = -1
            output_buffer.append(f"\n{exc}")
        finally:
            _clear_oneshot_process(
                task.project_id,
                self.id,
                process,
                board_id=task.board_id,
                execution_id=_task_execution_id(task),
                execution_kind=_task_execution_kind(task),
            )

        output = output_buffer.render().strip()
        if stop_report:
            usage = self._usage_from_output(output)
            tokens_in, tokens_out = BackendTaskResult.usage_token_totals(usage)
            return BackendTaskResult(
                False, self.id, self.id,
                error=f"Run INCOMPLETE ({stop_report['run_status']}).", session_id=task.audit_id,
                diagnostics={"incomplete_report": stop_report},
                tokens_in=tokens_in, tokens_out=tokens_out, usage=usage,
            )
        if self.structured_jsonl and protocol_buffer:
            protocol_events, _ = self._protocol_events("", protocol_buffer, flush=True)
            for protocol_event in protocol_events:
                _emit(on_event, protocol_event)
        _emit(on_event, {"type": "message_update", "assistantMessageEvent": {"type": "done"}})
        assistant_message: dict[str, Any] = {"role": "assistant", "content": output}
        usage = self._usage_from_output(output)
        tokens_in, tokens_out = BackendTaskResult.usage_token_totals(usage)
        if usage:
            assistant_message["usage"] = usage
        _emit(on_event, {"type": "message_end", "message": assistant_message})
        _emit(on_event, {"type": "agent_end", "backend": self.id})
        compact_output = self._result_output(output)
        if timed_out:
            error = f"{self.name} reached its {safety_ceiling}s safety ceiling and was stopped."
            return BackendTaskResult(
                False,
                self.id,
                self.id,
                output=compact_output,
                error=error,
                session_id=task.audit_id,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                usage=usage,
            )
        terminal_error = self._terminal_error(output)
        if rc == 0 and not terminal_error:
            return BackendTaskResult(
                True,
                self.id,
                self.id,
                output=compact_output,
                session_id=task.audit_id,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                usage=usage,
            )
        return BackendTaskResult(
            False,
            self.id,
            self.id,
            output=compact_output,
            error=terminal_error or compact_output or f"{self.name} exited with code {rc}",
            session_id=task.audit_id,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            usage=usage,
        )


class CursorBackend(OneShotCliBackend):
    id = "cursor"
    name = "Cursor CLI"
    description = "Cursor's project coding CLI backend."
    executable_candidates = ["cursor-agent"]
    # Account/login auth + live stream so Development UI is not stuck on "Waiting".
    # --force allows shell commands unless explicitly denied. Without it a
    # non-interactive run auto-denies every command, so the agent could only
    # report "Shell was blocked" and never do live work.
    command_args = [
        "--trust",
        "--force",
        "-p",
        "--output-format",
        "stream-json",
        "--stream-partial-output",
    ]
    structured_jsonl = True
    setup_instructions = (
        "Install Cursor CLI support from Cursor, then make sure the cursor-agent command is on PATH."
    )

    def _subprocess_env(self) -> dict[str, str]:
        env = super()._subprocess_env()
        # Prefer account login. Only inject API key when explicitly configured.
        key = _cursor_api_key()
        if key:
            env["CURSOR_API_KEY"] = key
        return env

    def _task_subprocess_env(self, task: ProjectTask) -> dict[str, str]:
        env = super()._task_subprocess_env(task)
        if task.workflow_id and task.run_id:
            env["DECISIONS_CALLBACK_URL"] = _with_internal_token(
                f"{_decisions_api_base()}/api/workflows/{int(task.workflow_id)}/runs/"
                f"{int(task.run_id)}/codex-events"
            )
        return env

    def setup_status(self) -> BackendStatus:
        status = super().setup_status()
        status.can_receive_remote_handoff = bool(status.ready)
        status.handoff_method = "one_shot_cli_with_callback"
        status.reporter_path = os.environ.get(
            "DECISIONS_CURSOR_REPORTER",
            os.path.expanduser("~/.cursor/plugins/local/decisions-cursor/scripts/report_decisions_event.py"),
        )
        if status.ready and not _cursor_auth_ready(status.path):
            status.ready = False
            status.state = "auth_required"
            status.message = (
                "Cursor CLI authentication required. Run: cursor-agent login "
                "(account/subscription auth). API key is optional and not preferred."
            )
            status.setup_required = True
            status.can_receive_remote_handoff = False
        return status

    def _callback_instruction(self, task: ProjectTask) -> str:
        if not task.workflow_id or not task.run_id:
            return ""
        api_base = _decisions_api_base()
        reporter = os.environ.get(
            "DECISIONS_CURSOR_REPORTER",
            os.path.expanduser("~/.cursor/plugins/local/decisions-cursor/scripts/report_decisions_event.py"),
        )
        meta = {
            "api_base": api_base,
            "callback_url_env": "DECISIONS_CALLBACK_URL",
            "workflow_id": task.workflow_id,
            "run_id": task.run_id,
            "step_id": task.step_id,
            "ticket_id": task.ticket_id,
            "project_id": task.project_id,
            "execution_session_id": task.execution_session_id,
            "reporter": reporter,
        }
        return (
            "[DECISIONS CURSOR CALLBACK]\n"
            f"{json.dumps(meta, ensure_ascii=False, separators=(',', ':'))}\n"
            "When this work is opened, prompted, steered, paused, interrupted, blocked, completed, "
            "or materially updated, report the event back to DecisionsAI if DecisionsAI is reachable. "
            "Prefer the reporter script when available:\n"
            f"python3 {json.dumps(reporter)} --callback-url \"$DECISIONS_CALLBACK_URL\" "
            "--event-type cursor_prompt_submitted --status observed --message \"<what the human asked or changed>\"\n"
            "Use event_type values: cursor_started, cursor_prompt_submitted, user_steer, cursor_waiting, "
            "cursor_interrupted, cursor_progress, cursor_completed, cursor_failed, cursor_needs_input.\n"
            "Do not wait until the final answer if the human submits another prompt, changes direction, "
            "or adds constraints mid-run.\n"
            + _WORKER_RESULT_CONTRACT +
            "[/DECISIONS CURSOR CALLBACK]\n\n"
        )

    async def send_task(self, task: ProjectTask, on_event: Optional[EventCallback] = None) -> BackendTaskResult:
        installed = _cursor_dev_mcp_install(task)
        try:
            return await super().send_task(task, on_event)
        finally:
            _cursor_dev_mcp_remove(installed)

    def _build_command(self, executable: str, task: ProjectTask) -> list[str]:
        cmd = [executable] + self.command_args
        if os.environ.get(_CURSOR_DEV_MCP_ENV, "").strip().lower() not in {"off", "0", "false"} and _dev_tools_enabled(task):
            cmd += ["--approve-mcps"]
        if task.model and task.model != "auto":
            cmd += ["--model", task.model]
        return cmd + [self._callback_instruction(task) + task.instruction]

    def _usage_from_output(self, output: str) -> dict[str, Any]:
        """Parse cursor-agent stream-json usage so cost is recorded, not guessed."""
        totals = {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}
        observed = False
        for line in str(output or "").splitlines():
            try:
                event = json.loads(line)
            except (TypeError, json.JSONDecodeError):
                continue
            if not isinstance(event, dict) or str(event.get("type") or "").lower() != "result":
                continue
            usage = event.get("usage")
            if not isinstance(usage, dict):
                message = event.get("message")
                usage = message.get("usage") if isinstance(message, dict) else None
            if not isinstance(usage, dict):
                continue
            observed = True
            for target, source in (
                ("input", "input_tokens"),
                ("output", "output_tokens"),
                ("cacheRead", "cache_read_tokens"),
                ("cacheWrite", "cache_write_tokens"),
            ):
                value = usage.get(source)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    totals[target] += int(value)
        if not observed:
            return {}
        totals["totalTokens"] = totals["input"] + totals["output"]
        return totals

    def _protocol_events(
        self,
        text: str,
        buffered: str = "",
        *,
        flush: bool = False,
    ) -> tuple[list[dict[str, Any]], str]:
        """Map Cursor stream-json lines into Decisions turn protocol events."""
        events, remainder = super()._protocol_events(text, buffered, flush=flush)
        mapped: list[dict[str, Any]] = []
        for event in events:
            kind = str(event.get("type") or "").lower()
            subtype = str(event.get("subtype") or "").lower()
            if kind == "assistant":
                message = event.get("message") if isinstance(event.get("message"), dict) else {}
                content = message.get("content") if isinstance(message, dict) else None
                chunks: list[str] = []
                if isinstance(content, list):
                    for part in content:
                        if isinstance(part, dict) and str(part.get("type") or "") == "text":
                            piece = str(part.get("text") or "")
                            if piece:
                                chunks.append(piece)
                elif isinstance(content, str) and content:
                    chunks.append(content)
                for piece in chunks:
                    mapped.append(
                        {
                            "type": "message_update",
                            "assistantMessageEvent": {"type": "text_delta", "delta": piece},
                        }
                    )
                continue
            if kind == "thinking":
                thought = str(event.get("text") or "").strip()
                if subtype == "delta" and thought:
                    mapped.append(
                        {
                            "type": "status",
                            "backend": self.id,
                            "message": thought[:240],
                            "summary": "Thinking…",
                        }
                    )
                elif subtype == "completed":
                    mapped.append(
                        {
                            "type": "status",
                            "backend": self.id,
                            "message": "Finished thinking.",
                            "summary": "Thinking complete",
                        }
                    )
                continue
            if kind == "tool_call" or kind.startswith("tool"):
                tool_name = str(
                    event.get("name")
                    or event.get("tool")
                    or (event.get("toolCall") or {}).get("name")
                    or "tool"
                )
                started = subtype in {"", "started", "start", "begin"} or kind.endswith("start")
                mapped.append(
                    {
                        "type": "tool_execution_start" if started else "tool_execution_end",
                        "toolName": tool_name,
                        "toolCallId": str(event.get("id") or event.get("call_id") or tool_name),
                        "summary": f"{tool_name.replace('_', ' ').title()} {'started' if started else 'finished'}.",
                    }
                )
                continue
            if kind == "result":
                result_text = str(event.get("result") or "").strip()
                if result_text and subtype != "error":
                    mapped.append(
                        {
                            "type": "message_update",
                            "assistantMessageEvent": {"type": "text_delta", "delta": result_text},
                        }
                    )
                if subtype == "error" or event.get("is_error"):
                    mapped.append(
                        {
                            "type": "error",
                            "message": result_text or "Cursor CLI reported an error.",
                        }
                    )
                continue
            if kind in {"system", "user"}:
                continue
            mapped.append(event)
        return mapped, remainder

    def _result_output(self, output: str) -> str:
        """Prefer the final result/assistant text from stream-json over raw wire log."""
        text = str(output or "").strip()
        final = ""
        assistants: list[str] = []
        for line in text.splitlines():
            try:
                event = json.loads(line)
            except (TypeError, json.JSONDecodeError):
                continue
            if not isinstance(event, dict):
                continue
            kind = str(event.get("type") or "").lower()
            if kind == "result" and not event.get("is_error"):
                piece = str(event.get("result") or "").strip()
                if piece:
                    final = piece
            elif kind == "assistant":
                message = event.get("message") if isinstance(event.get("message"), dict) else {}
                content = message.get("content") if isinstance(message, dict) else None
                if isinstance(content, list):
                    chunks = [
                        str(part.get("text") or "")
                        for part in content
                        if isinstance(part, dict) and str(part.get("type") or "") == "text"
                    ]
                    joined = "".join(chunks).strip()
                    if joined:
                        assistants.append(joined)
                elif isinstance(content, str) and content.strip():
                    assistants.append(content.strip())
        if final:
            return _compact_cli_output(final, limit=12_000)
        if assistants:
            return _compact_cli_output(assistants[-1], limit=12_000)
        return super()._result_output(text)



class IdeHandoffBackend(ProjectCliBackend):
    """Hand work to the Cursor/Codex IDE via a visible work packet and plugin bridge."""

    id = ""
    name = ""
    description = ""
    plugin_label = ""
    setup_instructions = (
        "Install Cursor or VS Code with the DecisionsAI plugin, then make sure the cursor or code command is on PATH."
    )
    capabilities = BackendCapabilities(
        persistent_session=True,
        steering=True,
        resume=True,
        tools=True,
        files=True,
        images=True,
    )

    def steer(self, message: str, **context: Any) -> dict[str, Any]:
        return {
            "success": True,
            "delivered": False,
            "method": "queued",
            "backend_id": self.id,
        }

    def check_availability(self) -> BackendStatus:
        from .ide_handoff import _ide_open_command

        path = _ide_open_command(self.id)
        installed = bool(path)
        requirement = "Codex CLI with app support" if self.id == "codex_ide" else "Cursor or VS Code"
        return BackendStatus(
            id=self.id,
            name=self.name,
            installed=installed,
            ready=installed,
            state="ready" if installed else "missing",
            message=f"{self.name} is ready for IDE handoff." if installed else f"{self.name} requires {requirement} on PATH.",
            path=path,
            setup_required=not installed,
            setup_instructions=self.setup_instructions,
            supports_rpc=False,
            supports_install=False,
        )

    def setup_status(self) -> BackendStatus:
        status = self.check_availability()
        status.can_receive_remote_handoff = bool(status.ready)
        status.handoff_method = "ide_work_packet"
        status.reporter_path = os.environ.get(
            "DECISIONS_CODEX_REPORTER" if self.id == "codex_ide" else "DECISIONS_CURSOR_REPORTER",
            os.path.expanduser(
                "~/plugins/decisions-codex/scripts/report_decisions_event.py"
                if self.id == "codex_ide"
                else "~/.cursor/plugins/local/decisions-cursor/scripts/report_decisions_event.py"
            ),
        )
        return status

    async def send_task(self, task: ProjectTask, on_event: Optional[EventCallback] = None) -> BackendTaskResult:
        if task.adapter_options.get("proposal_only"):
            return BackendTaskResult(False, self.id, self.id, error="This backend does not support proposal_only.",
                                     diagnostics={"proposal_error": {"stage": "input_validation", "code": "route_unavailable"}})
        from .ide_handoff import (
            build_ide_callback_meta,
            open_ide_project,
            start_cursor_harness_agent,
            write_ide_work_packet,
            _reporter_path,
        )

        status = self.check_availability()
        if not status.ready:
            return BackendTaskResult(
                False,
                self.id,
                self.id,
                error=status.message,
                session_id=task.audit_id,
            )

        handoff_event_id = getattr(task, "handoff_event_id", None)
        meta = build_ide_callback_meta(task, backend_id=self.id, handoff_event_id=handoff_event_id)
        loop_summary = ""
        extra = getattr(task, "loop_context_summary", "") or ""
        if extra:
            loop_summary = str(extra)
        task.verify_launch_scope()
        try:
            packet_path = write_ide_work_packet(
                task,
                backend_id=self.id,
                meta=meta,
                loop_context_summary=loop_summary,
            )
        except Exception as exc:
            return BackendTaskResult(
                False,
                self.id,
                self.id,
                error=f"Could not write IDE work packet: {exc}",
                session_id=task.audit_id,
            )

        harness: dict[str, Any] = {}
        if self.id == "cursor_ide":
            harness = start_cursor_harness_agent(task, packet_path)

        opened = open_ide_project(task.folder, packet_path, backend_id=self.id)
        _emit(
            on_event,
            {
                "type": "ide_handoff_dispatched",
                "backend": self.id,
                "work_packet": packet_path,
                "opened": opened,
                "harness_started": bool(harness.get("started")),
            },
        )
        output_lines: list[str] = []
        if self.id == "cursor_ide" and harness.get("started"):
            output_lines.append("Started the Cursor harness on your work packet.")
        elif self.id == "cursor_ide":
            reason = str(harness.get("reason") or "not ready").strip()
            output_lines.append(f"Opened Cursor; harness did not auto-start ({reason}).")
        else:
            output_lines.append(f"Opened {self.name} with your work packet.")
        if opened:
            output_lines.append("Project folder is open in the editor.")
        output_lines.extend(
            [
                f"Packet: {packet_path}",
                "",
                "The harness reports back when this step is done.",
                f"Manual reporter: python3 {json.dumps(_reporter_path(self.id))} "
                '--turn-output "Status: completed\\nSummary: ..."',
            ]
        )
        return BackendTaskResult(
            True,
            self.id,
            self.id,
            output="\n".join(output_lines),
            session_id=task.audit_id,
            waits_for_human=True,
            work_packet_path=packet_path,
        )


class CursorIdeBackend(IdeHandoffBackend):
    id = "cursor_ide"
    name = "Cursor IDE"
    description = "Visible Cursor IDE handoff via DecisionsAI work packet and plugin bridge."
    plugin_label = "Cursor"


class CodexIdeBackend(IdeHandoffBackend):
    id = "codex_ide"
    name = "Codex IDE"
    description = "Visible Codex IDE handoff via DecisionsAI work packet and plugin bridge."
    plugin_label = "Codex"
    setup_instructions = "Install and authenticate Codex CLI, then make sure the codex command is on PATH."


class ClaudeCodeBackend(OneShotCliBackend):
    id = "claude_code"
    name = "Claude Code"
    description = "Anthropic Claude Code CLI backend."
    executable_candidates = ["claude"]
    command_args = ["-p"]
    setup_instructions = "Install Claude Code and authenticate it, then make sure the claude command is on PATH."

    def _build_command(self, executable: str, task: ProjectTask) -> list[str]:
        # --mcp-config/--allowedTools are variadic: keep them before -p.
        dev = _claude_dev_mcp_args(task) if _dev_tools_enabled(task) else []
        cmd = [executable] + dev + self.command_args
        if task.model and task.model != "default":
            cmd += ["--model", task.model]
        from distr.core.turn_runtime.anthropic_adapter import FABLE_52_PROGRESS_INSTRUCTION, fable_52_effort, is_fable_52

        if is_fable_52(task.model):
            effort = fable_52_effort(str(task.adapter_options.get("reasoning_effort") or ""))
            cmd += ["--effort", effort, "--append-system-prompt", FABLE_52_PROGRESS_INSTRUCTION]
        return cmd + [task.instruction]


class CodexBackend(OneShotCliBackend):
    id = "codex"
    name = "Codex CLI"
    description = "OpenAI Codex CLI backend for project implementation tasks."
    executable_candidates = ["codex"]
    command_args = ["exec", "--skip-git-repo-check"]
    structured_jsonl = True
    setup_instructions = (
        "Install and authenticate Codex CLI, then make sure the codex command is on PATH."
    )

    def _terminal_error(self, output: str) -> str:
        events, _ = self._protocol_events(output, flush=True)
        for event in reversed(events):
            if event.get("type") == "turn.completed":
                return ""
            if event.get("type") != "turn.failed":
                continue
            error = event.get("error")
            if not isinstance(error, dict):
                return "Codex reported a failed turn."
            message = str(error.get("message") or "").strip()
            try:
                payload = json.loads(message)
            except json.JSONDecodeError:
                payload = None
            provider_error = payload.get("error") if isinstance(payload, dict) else None
            if isinstance(provider_error, dict):
                error = provider_error
                message = str(error.get("message") or message).strip()
            if error.get("code") == "model_not_found":
                message += " Choose a model available to the signed-in Codex account."
            return _compact_cli_output(message.strip() or "Codex reported a failed turn.")
        return ""

    def setup_status(self) -> BackendStatus:
        status = super().setup_status()
        status.can_receive_remote_handoff = bool(status.ready)
        status.handoff_method = "one_shot_cli_with_callback"
        status.reporter_path = os.environ.get(
            "DECISIONS_CODEX_REPORTER",
            os.path.expanduser("~/plugins/decisions-codex/scripts/report_decisions_event.py"),
        )
        return status

    def _callback_instruction(self, task: ProjectTask) -> str:
        if not task.workflow_id or not task.run_id:
            return ""
        api_base = _decisions_api_base()
        reporter = os.environ.get(
            "DECISIONS_CODEX_REPORTER",
            os.path.expanduser("~/plugins/decisions-codex/scripts/report_decisions_event.py"),
        )
        meta = {
            "api_base": api_base,
            "callback_url_env": "DECISIONS_CALLBACK_URL",
            "workflow_id": task.workflow_id,
            "run_id": task.run_id,
            "step_id": task.step_id,
            "ticket_id": task.ticket_id,
            "project_id": task.project_id,
            "execution_session_id": task.execution_session_id,
            "reporter": reporter,
        }
        return (
            "[DECISIONS CODEX CALLBACK]\n"
            f"{json.dumps(meta, ensure_ascii=False, separators=(',', ':'))}\n"
            "When this work is opened, prompted, steered, paused, interrupted, blocked, completed, "
            "or materially updated, report the event back to DecisionsAI if DecisionsAI is reachable. "
            "Prefer the reporter script when available:\n"
            f"python3 {json.dumps(reporter)} --callback-url \"$DECISIONS_CALLBACK_URL\" "
            "--event-type codex_prompt_submitted --status observed --message \"<what the human asked or changed>\"\n"
            "Use event_type values: codex_started, codex_prompt_submitted, user_steer, codex_waiting, codex_interrupted, "
            "codex_progress, codex_completed, codex_failed, codex_needs_input.\n"
            "Callback reporting is best-effort observability only. DecisionsAI captures the final CLI result directly, so "
            "an unavailable reporter or callback must not block the ticket or be listed under Blockers.\n"
            "Do not wait until the final answer if the human submits another prompt, changes direction, "
            "or adds constraints mid-run.\n"
            + _WORKER_RESULT_CONTRACT +
            "[/DECISIONS CODEX CALLBACK]\n\n"
        )

    def _task_subprocess_env(self, task: ProjectTask) -> dict[str, str]:
        env = super()._task_subprocess_env(task)
        if task.workflow_id and task.run_id:
            env["DECISIONS_CALLBACK_URL"] = _with_internal_token(
                f"{_decisions_api_base()}/api/workflows/{int(task.workflow_id)}/runs/"
                f"{int(task.run_id)}/codex-events"
            )
        return env

    def _result_output(self, output: str) -> str:
        """Keep Codex's final contract, not its CLI banner/MCP transcript.

        The raw stream is already durable in ProjectExecutionEvent for Mission
        Control. Passing it into validation and the next model wastes context
        and can bury the actual result under startup warnings.
        """
        text = str(output or "").strip()
        assistant_messages: list[str] = []
        for line in text.splitlines():
            try:
                event = json.loads(line)
            except (TypeError, json.JSONDecodeError):
                continue
            if not isinstance(event, dict) or event.get("type") != "item.completed":
                continue
            item = event.get("item")
            if not isinstance(item, dict) or item.get("type") != "agent_message":
                continue
            message = str(item.get("text") or "").strip()
            if message:
                assistant_messages.append(message)
        if assistant_messages:
            return _compact_cli_output(_strip_sandbox_callback_blockers(assistant_messages[-1]), limit=12_000)
        matches = list(re.finditer(r"(?im)^\s*(?:\*\*)?Status(?:\*\*)?\s*:\s*", text))
        if matches:
            return _compact_cli_output(_strip_sandbox_callback_blockers(text[matches[-1].start():]), limit=12_000)
        return super()._result_output(text)

    def _usage_from_output(self, output: str) -> dict[str, Any]:
        """Normalize Codex JSONL usage without guessing at unavailable cost."""
        totals = {
            "input": 0,
            "output": 0,
            "cacheRead": 0,
            "cacheWrite": 0,
            "reasoningOutput": 0,
        }
        observed = False
        for line in str(output or "").splitlines():
            try:
                event = json.loads(line)
            except (TypeError, json.JSONDecodeError):
                continue
            if not isinstance(event, dict) or event.get("type") != "turn.completed":
                continue
            usage = event.get("usage")
            if not isinstance(usage, dict):
                continue
            observed = True
            for target, source in (
                ("input", "input_tokens"),
                ("output", "output_tokens"),
                ("cacheRead", "cached_input_tokens"),
                ("cacheWrite", "cache_write_input_tokens"),
                ("reasoningOutput", "reasoning_output_tokens"),
            ):
                value = usage.get(source)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    totals[target] += int(value)
        if not observed:
            return {}
        # Codex input_tokens already includes cached input. Keep cache reads as
        # a separate diagnostic and do not double-count them in totalTokens.
        totals["totalTokens"] = totals["input"] + totals["output"]
        return totals

    def _build_command(self, executable: str, task: ProjectTask) -> list[str]:
        cmd = [executable] + self.command_args + ["--json"]
        # Planning and independent-review steps are contracts for observation,
        # not implementation. Enforce that boundary in Codex itself instead of
        # merely detecting writes after the worker has polluted the project.
        # An explicit environment override still controls mutable steps.
        read_only_expected = bool(task.adapter_options.get("read_only_expected"))
        allow_transient_test_writes = bool(
            task.adapter_options.get("allow_transient_test_writes")
        )
        sandbox = (
            "workspace-write"
            if read_only_expected and allow_transient_test_writes
            else "read-only"
            if read_only_expected
            else (os.environ.get("DECISIONSAI_CODEX_SANDBOX") or "workspace-write").strip()
        )
        if sandbox:
            cmd += ["--sandbox", sandbox]
        if task.model and task.model not in ("auto", "default"):
            cmd += ["--model", task.model]
        effort = (task.codex_reasoning_effort or "").strip()
        if effort:
            cmd += ["-c", f'model_reasoning_effort="{effort}"']
        tier = (task.codex_service_tier or "").strip()
        if tier:
            cmd += ["-c", f'service_tier="{tier}"']
        if _dev_tools_enabled(task):
            cmd += _codex_dev_mcp_args(task)
        if sandbox in {"read-only", "workspace-write"}:
            # fix2 (item A): the Codex sandbox blocks loopback networking, so
            # asking the worker to call DecisionsAI only produced false
            # "callback unreachable" blockers. The final message is captured
            # from stdout; tell the worker that instead of widening the sandbox.
            return cmd + [self._callback_instruction(task) + _SANDBOX_RESULT_INSTRUCTION + task.instruction]
        return cmd + [self._callback_instruction(task) + task.instruction]


class HermesAgentBackend(OneShotCliBackend):
    """Optional Nous Hermes Agent CLI (not the Ollama hermes3 model)."""

    id = "hermes_agent"
    name = "Hermes Agent"
    description = "Nous Hermes Agent operator CLI (~/.hermes). Optional; not required for the Orchestrator."
    executable_candidates = ["hermes"]
    command_args = ["chat"]
    setup_instructions = (
        "Install Nous Hermes Agent: NONINTERACTIVE=1 bash scripts/setup_project_clis.sh hermes-agent "
        "then run hermes setup. See docs/nous-hermes-agent.md."
    )

    def _build_command(self, executable: str, task: ProjectTask) -> list[str]:
        cmd = [executable] + self.command_args
        if task.model and task.model not in ("auto", "default"):
            cmd += ["--model", task.model]
        return cmd + [task.instruction]


class OpenCodeBackend(OneShotCliBackend):
    """OpenCode CLI — provider/model via build.nvidia.com, OpenRouter, Kilo, etc."""

    id = "opencode"
    name = "OpenCode"
    description = "OpenCode agent CLI with multi-provider model routing."
    executable_candidates = ["opencode"]
    command_args = ["run"]
    setup_instructions = (
        "Install OpenCode and configure providers with opencode providers login "
        "or NVIDIA_API_KEY / KILO_API_KEY in your shell."
    )

    def _build_command(self, executable: str, task: ProjectTask) -> list[str]:
        cmd = [executable] + self.command_args
        if task.model and task.model not in ("auto", "default", ""):
            model = task.model
            provider = str(task.adapter_options.get("model_provider") or "").strip().lower()
            if provider == "kilocode" and not model.startswith("kilo/"):
                model = f"kilo/{model}"
            cmd += ["--dir", task.folder, "-m", model]
        return cmd + [task.instruction]

    async def send_task(self, task: ProjectTask, on_event: Optional[EventCallback] = None) -> BackendTaskResult:
        result = await super().send_task(task, on_event=on_event)
        if result.success and task.origin == "workflow":
            report_error = _workflow_report_error(result.output, self.name)
            if report_error:
                result.success = False
                result.error = report_error
        return result


class ClineBackend(OneShotCliBackend):
    """Cline terminal CLI (shared agent core with the VS Code extension)."""

    id = "cline"
    name = "Cline"
    description = "Cline CLI backend (~/.cline). Uses act mode with yolo for workflow tasks."
    executable_candidates = ["cline"]
    command_args = ["--yolo", "--act"]
    setup_instructions = (
        "Install Cline CLI: NONINTERACTIVE=1 bash scripts/setup_project_clis.sh cline "
        "then run cline auth to configure your model provider."
    )

    def check_availability(self) -> BackendStatus:
        path = _first_executable(self.executable_candidates)
        installed = bool(path)
        return BackendStatus(
            id=self.id,
            name=self.name,
            installed=installed,
            ready=installed,
            state="ready" if installed else "missing",
            message=f"{self.name} is installed and ready." if installed else f"{self.name} command was not found.",
            path=path,
            version=_version_for(path, ["version"]),
            setup_required=not installed,
            setup_instructions=self.setup_instructions,
            supports_rpc=False,
            supports_install=False,
        )

    def _subprocess_env(self) -> dict[str, str]:
        env = super()._subprocess_env()
        env["FALLOW_AGENT_SOURCE"] = "cline"
        return env

    def _build_command(self, executable: str, task: ProjectTask) -> list[str]:
        cmd = [executable] + self.command_args
        if task.model and task.model not in ("auto", "default", ""):
            cmd += ["--model", task.model]
        return cmd + [task.instruction]


_BACKENDS: dict[str, ProjectCliBackend] = {
    "pi": PiBackend(),
    "cursor": CursorBackend(),
    "cursor_ide": CursorIdeBackend(),
    "claude_code": ClaudeCodeBackend(),
    "codex": CodexBackend(),
    "codex_ide": CodexIdeBackend(),
    "hermes_agent": HermesAgentBackend(),
    "cline": ClineBackend(),
    "opencode": OpenCodeBackend(),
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
    preferred = get_backend(preferred_backend_id) if preferred_backend_id else None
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


def _execution_event_message(event: dict[str, Any]) -> str:
    if not isinstance(event, dict):
        return ""

    def _structured_message(value: Any) -> str:
        if not isinstance(value, dict):
            return str(value or "")[:1000]
        content = value.get("content")
        if isinstance(content, str):
            return content[:1000]
        if isinstance(content, list):
            text_parts: list[str] = []
            has_reasoning = False
            has_tool = False
            for part in content:
                if not isinstance(part, dict):
                    continue
                part_type = str(part.get("type") or "").lower()
                if part_type in {"thinking", "reasoning", "reasoning_details"}:
                    has_reasoning = True
                    continue
                if part_type in {"toolcall", "tool_call", "tool_use"}:
                    has_tool = True
                    continue
                text_value = part.get("text") or part.get("content")
                if isinstance(text_value, str) and text_value.strip():
                    text_parts.append(text_value.strip())
            if text_parts:
                joined = " ".join(text_parts)
                return joined[:1000] if len(joined) <= 500 else "Worker is processing project context."
            if has_tool:
                return "Worker is using a project tool."
            if has_reasoning:
                return "Worker is reasoning over the ticket and project evidence."
        role = str(value.get("role") or "").lower()
        if role == "assistant":
            return "Worker completed a reasoning turn."
        return "Worker reported a structured execution update."

    message = event.get("message")
    if message:
        return _structured_message(message)
    if event.get("role") or isinstance(event.get("content"), list):
        return _structured_message(event)
    if event.get("type") == "command_start" and event.get("command"):
        command = event.get("command")
        if isinstance(command, list):
            return "Command: " + " ".join(str(part) for part in command)
        return "Command: " + str(command)
    assistant_event = event.get("assistantMessageEvent")
    if isinstance(assistant_event, dict):
        if assistant_event.get("type") == "text_delta":
            delta = str(assistant_event.get("delta") or "").strip()
            lines = delta.splitlines()
            lowered = delta.lower()
            if delta.startswith("exec\n") or (" exited " in lowered and " in " in lowered):
                return "Worker ran a project command."
            if "# decisionsai step handoff" in lowered:
                return "Worker received the ticket and step context."
            has_patch_marker = any(
                line.startswith(("@@", "diff --git", "*** Begin Patch"))
                for line in lines
            )
            changed_lines = sum(
                1 for line in lines
                if line.startswith(("+", "-")) and not line.startswith(("+++", "---"))
            )
            if "*** begin patch" in lowered or (has_patch_marker and changed_lines >= 2):
                return "Worker is updating project files."
            if len(delta) > 1000 and ("# " in delta or "---\nname:" in lowered):
                return "Worker loaded project guidance."
            if len(delta) > 500:
                return "Worker is processing project context."
            return delta[:600]
        if assistant_event.get("type"):
            return str(assistant_event.get("type"))[:1000]
    if event.get("type"):
        return str(event.get("type"))[:1000]
    return ""


def _compact_execution_value(value: Any, *, depth: int = 0) -> Any:
    """Bound one CLI event before it reaches any live or durable consumer."""
    if depth >= 5:
        return str(value)[:1000]
    if isinstance(value, dict):
        return {
            str(key): _compact_execution_value(item, depth=depth + 1)
            for key, item in list(value.items())[:40]
            if str(key) not in {"partial", "thinkingSignature"}
        }
    if isinstance(value, (list, tuple)):
        return [_compact_execution_value(item, depth=depth + 1) for item in list(value)[:20]]
    if isinstance(value, str):
        return value[:4000]
    return value



def _live_assistant_text_delta(event: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return a turn-sink copy of a streaming text_delta, or None.

    Development execution records compact and throttle ``message_update``
    events before they reach Mission Control and SQLite. The live
    Development thread still needs the raw delta so cli_harness can emit
    OUTPUT_DELTA mid-turn. Planning proposal mode never uses that wrapper
    and already forwards these events unchanged.
    """
    if not isinstance(event, dict) or str(event.get("type") or "").strip().lower() != "message_update":
        return None
    assistant = event.get("assistantMessageEvent")
    if not isinstance(assistant, dict) or str(assistant.get("type") or "") != "text_delta":
        return None
    delta = str(assistant.get("delta") or "")
    if not delta:
        return None
    live = {
        "type": "message_update",
        "assistantMessageEvent": {"type": "text_delta", "delta": delta},
    }
    session_id = event.get("execution_session_id")
    if session_id is not None:
        live["execution_session_id"] = session_id
    return live


def _compact_execution_event(event: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(event, dict):
        return {"value": str(event)[:4000]}
    if str(event.get("type") or "").strip().lower() == "message_update":
        # Token deltas can split a credential label and its value across
        # different events, making content-aware redaction impossible. The
        # terminal message is persisted on message_end; streaming updates only
        # need a semantic progress marker for Mission Control.
        assistant_event = event.get("assistantMessageEvent")
        update_type = (
            str(assistant_event.get("type") or "")
            if isinstance(assistant_event, dict)
            else ""
        )
        return {
            "type": "message_update",
            "update_type": update_type,
            "summary": _execution_event_message(event),
        }
    compact = _compact_execution_value(event)
    return compact if isinstance(compact, dict) else {"value": str(compact)[:4000]}


def _is_duplicate_progress_event(
    event: dict[str, Any],
    message: str,
    *,
    previous_message: str,
    previous_at: float,
    now: float,
) -> bool:
    """Coalesce bursty CLI deltas before they hit SQLite, WebSocket, and chat.

    Streaming backends often resend the complete assistant message for every
    token.  Comparing only the rendered message misses those growing deltas and
    can create hundreds of database writes and browser updates per second.  A
    human progress surface does not need token cadence, so persist at most one
    changing message per second and suppress an unchanged message for longer.
    Lifecycle, command and tool events are never throttled here.
    """
    if str((event or {}).get("type") or "") != "message_update":
        return False
    elapsed = now - previous_at
    if elapsed < 1.0:
        return True
    return bool(message and message == previous_message and elapsed < 5.0)


def _handoff_callback_metadata(task: ProjectTask) -> dict[str, Any]:
    api_base = _decisions_api_base()
    callback: dict[str, Any] = {"api_base": api_base}
    if task.workflow_id and task.run_id:
        callback.update({
            "continue_url": _with_internal_token(f"{api_base}/api/workflows/{int(task.workflow_id)}/runs/{int(task.run_id)}/continue"),
            "bridge_url": _with_internal_token(f"{api_base}/api/workflows/{int(task.workflow_id)}/runs/{int(task.run_id)}/codex-events"),
        })
    return callback


def _loop_handoff_extra(workflow_id: int | None, run_id: int | None) -> dict[str, Any]:
    """Attach loop contract context to CLI handoff when available."""
    if not run_id:
        return {}
    try:
        from distr.core.db import get_session
        from distr.core.db.workflow import AutoWorkflowRun, AutoWorkflow
        from distr.core.workflow.planning import build_loop_context_summary

        with get_session() as db:
            run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
            if not run:
                return {}
            run_data = json.loads(run.run_data or "{}") or {}
            loop_contract = run_data.get("loop_contract") or {}
            if not loop_contract and workflow_id:
                wf = db.query(AutoWorkflow).filter(AutoWorkflow.id == int(workflow_id)).first()
                if wf and wf.workflow_input:
                    loop_contract = json.loads(wf.workflow_input or "{}") or {}
            if not loop_contract:
                return {}
            iteration = int(run_data.get("loop_iteration") or 0)
            extra: dict[str, Any] = {
                "loop_contract": loop_contract,
                "loop_context_summary": build_loop_context_summary(loop_contract, iteration),
            }
            steering = (run_data.get("run_briefing_steering") or "").strip()
            if steering:
                extra["run_briefing_steering"] = steering
            return extra
    except Exception:
        return {}


def _update_run_handoff_state(
    *,
    run_id: int | None,
    packet: dict[str, Any],
    handoff_event_id: int | None = None,
    state: str = "dispatched",
    result: dict[str, Any] | None = None,
) -> None:
    if not run_id:
        return
    try:
        from distr.core.db import get_session
        from distr.core.workflow.runtime_contract import lock_step_result_run

        with get_session() as db:
            run = lock_step_result_run(db, int(run_id))
            if not run or run.status not in {"running", "waiting"}:
                return
            try:
                run_data = json.loads(run.run_data or "{}") or {}
            except Exception:
                run_data = {}
            completion = run_data.get("early_ide_completion")
            if (state == "waiting_ide" and isinstance(completion, dict)
                    and completion.get("execution_session_id") == packet.get("execution_session_id")):
                return
            handoff = dict(packet or {})
            if handoff_event_id:
                handoff["handoff_event_id"] = int(handoff_event_id)
            handoff["state"] = state
            if result:
                handoff["result"] = result
            history = run_data.get("backend_handoffs") if isinstance(run_data.get("backend_handoffs"), list) else []
            history.append(handoff)
            run_data["backend_handoffs"] = history[-20:]
            run_data["latest_backend_handoff"] = handoff
            run_data["execution_session_id"] = packet.get("execution_session_id") or run_data.get("execution_session_id")
            if state in {"needs_human_input", "human_took_over", "changes_requested"}:
                run_data["human_intervention_state"] = state
            run.run_data = json.dumps(run_data)
            db.commit()
    except Exception:
        pass


async def run_project_task(
    project: Any,
    instruction: str,
    *,
    chat_id: Optional[int] = None,
    audit_id: Optional[int] = None,
    run_id: Optional[int] = None,
    workflow_id: Optional[int] = None,
    step_id: Optional[int] = None,
    on_event: Optional[EventCallback] = None,
    origin: str = "cli",
    ticket_id: Optional[int] = None,
    ticket_complexity: str = "medium",
    backend_id_override: Optional[str] = None,
    model_override: Optional[str] = None,
    codex_reasoning_effort_override: Optional[str] = None,
    codex_service_tier_override: Optional[str] = None,
    board_id_override: Optional[int] = None,
    adapter_options: Optional[dict[str, Any]] = None,
    proactive_candidate_id: Optional[int] = None,
    proactive_scope_error: Optional[Callable[[str, int], str]] = None,
    turn_id: Optional[int] = None,
    cancel_requested: Optional[Callable[[], bool]] = None,
    queued_workflow: bool = False,
) -> BackendTaskResult:
    from distr.core.db.projects import Project
    if isinstance(project, Project) and project.deleted_at is not None:
        return BackendTaskResult(False, "", "project_removed", error="Project has been removed from active work")
    if (adapter_options or {}).get("proposal_only"):
        # This branch precedes snapshots, database execution records, instruction
        # enrichment and normal backend normalization (which defaults unknown IDs
        # to Pi). No project execution context is enriched here. Individual CLIs
        # may still include their own global instructions or skill metadata.
        selected = str(backend_id_override or getattr(project, "coding_backend", "") or "").strip().lower()
        if selected not in {"pi", "codex"}:
            return BackendTaskResult(False, selected, "proposal_rejected",
                                     error="This backend does not support restricted planning proposals.",
                                     diagnostics={"proposal_error": {"stage": "input_validation", "code": "route_unavailable"}})
        task = ProjectTask(project_id=int(project.id), project_name=project.name or "",
                           folder="", instruction=instruction, chat_id=chat_id, audit_id=audit_id,
                           run_id=run_id, workflow_id=workflow_id, step_id=step_id,
                           origin="proposal", ticket_id=ticket_id, board_id=board_id_override,
                           model=str(model_override or ""),
                           adapter_options=dict(adapter_options or {}),
                           required_capabilities=list((adapter_options or {}).get("required_capabilities") or []))
        if selected == "codex":
            from .codex_proposal import send_codex_proposal
            return await send_codex_proposal(task, on_event)
        return await PiBackend().send_task(task, on_event)
    if ticket_id is not None:
        from distr.core.db import get_session
        from distr.core.work_intake.service import ticket_execution_precondition_error
        from distr.core.initiative.pi_write_proposals import execution_freshness_error
        continuation_session_id = (adapter_options or {}).get("_continuation_session_id")
        continuation_owner = None

        def continuation_error(db):
            if continuation_session_id is None:
                return None
            from distr.core.db.kanban import ProjectExecutionSession
            parent = db.get(ProjectExecutionSession, continuation_session_id) if type(continuation_session_id) is int else None
            try:
                packet = json.loads(parent.input_packet or "{}") if parent else {}
            except (TypeError, ValueError):
                packet = {}
            if not isinstance(packet, dict):
                packet = {}
            if (not parent or parent.status != "running" or parent.ticket_id != ticket_id
                    or parent.project_id != int(project.id) or packet.get("chat_id") != chat_id
                    or packet.get("turn_id") != turn_id):
                return "The fallback continuation does not match a live ticket execution."
            return None

        with get_session() as db:
            error = continuation_error(db)
            if error:
                return BackendTaskResult(False, backend_id_override or "", "request_precondition", error=error)
            if continuation_session_id is not None:
                continuation_owner = f"session:{continuation_session_id}"
            error = ticket_execution_precondition_error(db, ticket_id,
                chat_id=chat_id, turn_id=turn_id,
                dispatch_owner=continuation_owner or (f"workflow:{run_id}" if run_id else None))
            if isinstance(error, dict):
                return BackendTaskResult(False, backend_id_override or "", "queued_waiting",
                                         output=error["message"], waits_for_human=True, evidence=error)
        error = error or execution_freshness_error(ticket_id)
        if error:
            return BackendTaskResult(False, backend_id_override or "", "request_precondition", error=error)
    from distr.core.planning.prerequisites import PlanPrerequisiteError, require_plan_prerequisites
    from distr.core.workflow.pmc_contract import is_pmc_project, ticket_preflight
    if is_pmc_project(getattr(project, "name", ""), getattr(project, "folder_location", "")) and not (adapter_options or {}).get("read_only_expected"):
        try:
            from distr.core.db import get_session
            with get_session() as db:
                pmc_preflight = ticket_preflight(db, ticket_id, project.folder_location)
        except (ValueError, OSError) as exc:
            return BackendTaskResult(False, backend_id_override or "", "pmc_preflight", error=str(exc))
        # Keep the normal ticket entry point, but execute actions through checked tools.
        from distr.core.workflow.pmc_contract import execution_root
        from distr.core.turn_runtime.contracts import ModelRoute, TurnRequest, TurnScope
        from distr.core.turn_runtime.service import execute_turn
        options = dict(adapter_options or {})
        request = TurnRequest(
            instruction=instruction, project=project,
            route=ModelRoute(provider=str(options.get("model_provider") or ""),
                             model=str(model_override or getattr(project, "coding_backend_model", "") or ""),
                             backend_id=backend_id_override or get_project_backend_id(project),
                             adapter_options=options),
            scope=TurnScope(chat_id=chat_id or 0, project_id=int(project.id), ticket_id=ticket_id,
                            board_id=board_id_override, turn_id=turn_id,
                            project_folder=str(execution_root(project.folder_location, pmc_preflight))),
            complexity=ticket_complexity,
            metadata={"source": "development", "pmc_source_root": project.folder_location,
                      "pmc_preflight": pmc_preflight, "run_id": run_id, "workflow_id": workflow_id,
                      "step_id": step_id, "audit_id": audit_id,
                      "dispatch_owner": f"workflow:{run_id}" if run_id else None},
        )
        try:
            require_plan_prerequisites(ticket_id, project_id=project.id, board_id=board_id_override,
                                       chat_id=chat_id, run_id=run_id)
            result = await execute_turn(request, runtime_id="native",
                                        on_event=(lambda event: on_event(event.to_dict())) if on_event else None)
        except (ValueError, OSError) as exc:
            return BackendTaskResult(False, request.route.backend_id, "pmc_contract", error=str(exc))
        return BackendTaskResult(result.success, result.backend_id, result.runtime_id,
                                 output=result.output, error=result.error,
                                 execution_session_id=result.execution_session_id,
                                 waits_for_human=result.waits_for_human, evidence=result.evidence)
    try:
        require_plan_prerequisites(ticket_id, project_id=project.id, board_id=board_id_override,
                                   chat_id=chat_id, run_id=run_id)
    except PlanPrerequisiteError as exc:
        return BackendTaskResult(False, backend_id_override or '', 'plan_prerequisites', error=str(exc))
    from distr.core.kanban.project_execution import (
        append_execution_event,
        complete_execution_session,
        create_execution_session,
        execution_session_is_cancelled,
    )
    from distr.core.project_cli_backends.live_sessions import any_live_session_running

    board_id = _normalize_board_id(board_id_override)
    if board_id is None and ticket_id:
        try:
            from distr.core.orchestrator import resolve_board_id_for_ticket

            board_id = resolve_board_id_for_ticket(int(ticket_id))
        except Exception:
            board_id = None

    backend_id = normalize_backend_id(backend_id_override) if backend_id_override else get_project_backend_id(project)
    backend = get_backend(backend_id)
    from .ide_handoff import is_ide_backend, plugin_source_for

    ide_mode = is_ide_backend(backend_id)
    route_type = "ide_bridge" if ide_mode else "project_cli"
    route_backend = plugin_source_for(backend_id) if ide_mode else backend_id
    loop_extra = _loop_handoff_extra(workflow_id, run_id)
    task = ProjectTask(
        project_id=int(project.id),
        project_name=project.name or "",
        folder=project.folder_location or "",
        instruction=instruction,
        chat_id=chat_id,
        audit_id=audit_id,
        run_id=run_id,
        workflow_id=workflow_id,
        step_id=step_id,
        origin=origin,
        model=(model_override if model_override is not None else (getattr(project, "coding_backend_model", "") or "")).strip(),
        ticket_id=ticket_id,
        board_id=board_id,
        ticket_complexity=ticket_complexity,
        codex_reasoning_effort=(codex_reasoning_effort_override or "").strip(),
        codex_service_tier=(codex_service_tier_override or "").strip(),
        adapter_options=adapter_options or {},
        required_capabilities=list((adapter_options or {}).get("required_capabilities") or []),
        turn_id=turn_id,
    )
    selected_model = task.model or "auto"
    selection_reason = "explicit backend override" if backend_id_override else "project backend setting"
    if model_override:
        selection_reason += "; explicit model override"
    elif task.model:
        selection_reason += "; project model setting"
    else:
        selection_reason += "; backend default model"
    routed_reason = str((adapter_options or {}).get("route_selection_reason") or "").strip()
    if routed_reason:
        # fix2: record *why* the workflow chose this route (e.g. the inherited
        # thread composer route), not just that it was passed explicitly.
        selection_reason = routed_reason
    if backend_id == "codex" and task.model in ("", "auto", "default") and not task.adapter_options.get("proposal_only"):
        from .catalog_probe import codex_automatic_model_override

        verified_default = await asyncio.to_thread(codex_automatic_model_override, task.folder)
        if verified_default:
            task.model = selected_model = verified_default
            selection_reason += "; Codex account default replaced an unavailable CLI default"
    git_status_before = _git_status_short(task.folder)
    read_only_expected = bool(task.adapter_options.get("read_only_expected"))
    mutation_expected = bool(task.adapter_options.get("mutation_expected"))
    workspace_contract_enabled = read_only_expected or mutation_expected
    workspace_state_before = (
        _workspace_state_snapshot(task.folder) if workspace_contract_enabled else {}
    )
    runtime_snapshot: dict[str, Any] = {}
    try:
        from distr.core.terminal import get_project_runtime_snapshot

        runtime_snapshot = get_project_runtime_snapshot(task.project_id)
    except Exception:
        runtime_snapshot = {}

    ticket_title = ""
    if ticket_id:
        try:
            from distr.core.db import get_session
            from distr.core.db.kanban import KanbanTicket

            with get_session() as db:
                ticket_row = (
                    db.query(KanbanTicket)
                    .filter(KanbanTicket.id == int(ticket_id))
                    .first()
                )
                if ticket_row and ticket_row.title:
                    ticket_title = str(ticket_row.title).strip()
        except Exception:
            ticket_title = ""

    execution_session_id = create_execution_session(
        project_id=task.project_id,
        ticket_id=ticket_id,
        workflow_id=workflow_id,
        run_id=run_id,
        step_id=step_id,
        audit_id=audit_id,
        route_type=route_type,
        route_backend=route_backend,
        selected_model=selected_model,
        selection_reason=selection_reason,
        complexity=ticket_complexity,
        origin=origin,
        input_packet={
            "project_id": task.project_id,
            **({"chat_id": task.chat_id} if task.chat_id is not None else {}),
            **({"turn_id": turn_id} if turn_id is not None else {}),
            "project_name": task.project_name,
            "folder": task.folder,
            "ticket_id": ticket_id,
            "ticket_title": ticket_title,
            "workflow_id": workflow_id,
            "board_id": board_id,
            "run_id": run_id,
            "step_id": step_id,
            "audit_id": audit_id,
            "backend_id": backend_id,
            "model": selected_model,
            "model_provider": str(task.adapter_options.get("model_provider") or ""),
            "reasoning_effort": task.codex_reasoning_effort,
            "service_tier": task.codex_service_tier,
            "complexity": ticket_complexity,
            "origin": origin,
            **({"proactive_candidate_id": proactive_candidate_id}
               if origin == "proactive_orchestrator" and proactive_candidate_id is not None else {}),
            "instruction": instruction,
            "git_status_before": git_status_before,
            "read_only_expected": read_only_expected,
            "work_mode": task.adapter_options.get("work_mode"),
            "runtime_snapshot": runtime_snapshot,
        },
    )
    task.execution_session_id = execution_session_id
    from distr.core.kanban.canonical_launch import worker_contract_context
    captured_context = worker_contract_context(execution_session_id)
    if captured_context:
        task.canonical_launch = True
        task.instruction = captured_context + "\n\nCurrent execution instruction:\n" + task.instruction

    active_scope_stopped = False

    def verify_queue_scope(*, accepting_result: bool = False, running_worker: bool = False) -> None:
        nonlocal active_scope_stopped
        from distr.core.workflow.dispatcher import _recheck_queued_run_scope

        failure = _recheck_queued_run_scope(
            run_id, claimed_step_id=step_id, accepting_result=accepting_result, running_worker=running_worker,
        )
        if failure:
            active_scope_stopped = running_worker
            reason = "queue_scope_changed"
            message = failure.get("error")
            if failure.get("ignored"):
                if failure.get("status") in ("running", "waiting"):
                    message = "This step is no longer the current queued step."
                    reason = "queue_step_superseded"
                else:
                    message = "The queued run is no longer active."
                    reason = "queue_launch_stopped"
            raise _WorkerScopeChanged(message, reason, queue_outcome=failure)

    if proactive_scope_error is not None or queued_workflow:
        def verify_scope(folder: str) -> None:
            if queued_workflow:
                verify_queue_scope()
            if proactive_scope_error is not None:
                message = proactive_scope_error(folder, execution_session_id)
                if message:
                    raise _WorkerScopeChanged(message, "proactive_scope_changed")

        task.before_launch = verify_scope

    def _normalized_output_packet(raw: Any, **metadata: Any) -> dict[str, Any]:
        from distr.core.project_cli_backends.contracts import normalize_execution_result
        from distr.core.kanban.canonical_packet import result_evidence

        return {
            **normalize_execution_result(
                raw,
                backend_id=backend_id,
                attempt_id=execution_session_id,
            ).to_dict(),
            **result_evidence(raw),
            **metadata,
        }

    def _status_payload(status: Any) -> dict[str, Any]:
        if status is None:
            return {}
        try:
            raw = status.to_dict()
            if isinstance(raw, dict):
                return raw
        except Exception:
            pass
        return {
            "id": getattr(status, "id", backend_id),
            "name": getattr(status, "name", getattr(backend, "name", "") or backend_id),
            "ready": bool(getattr(status, "ready", False)),
            "state": getattr(status, "state", "") or "",
            "message": getattr(status, "message", "") or "",
            "setup_required": bool(getattr(status, "setup_required", False)),
            "setup_instructions": getattr(status, "setup_instructions", "") or "",
        }

    setup_status = backend.setup_status()
    preflight_payload = {
        "backend_id": backend_id,
        "backend_name": getattr(backend, "name", "") or backend_id,
        "route_type": route_type,
        "route_backend": route_backend,
        "model": selected_model,
        "project_id": task.project_id,
        "project_name": task.project_name,
        "folder": task.folder,
        "preflight": _status_payload(setup_status),
    }
    if any_live_session_running(int(project.id), exclude_backend_id=backend_id, board_id=board_id):
        msg = "Another workflow CLI is already processing work for this board. Wait for it to finish before starting a different backend."
        append_execution_event(
            execution_session_id,
            "preflight",
            status="failed",
            message=msg,
            payload={**preflight_payload, "reason": "live_session_conflict"},
        )
        complete_execution_session(
            execution_session_id,
            success=False,
            output_packet=_normalized_output_packet({
                "backend_id": backend_id,
                "engine": backend_id,
                "success": False,
                "error": msg,
            }, preflight=preflight_payload["preflight"]),
            error=msg,
        )
        return BackendTaskResult(
            False,
            backend_id,
            backend_id,
            error=msg,
            execution_session_id=execution_session_id,
        )
    if not setup_status.ready:
        msg = (setup_status.message or setup_status.setup_instructions or f"{backend.name or backend_id} is not ready.").strip()
        append_execution_event(
            execution_session_id,
            "preflight",
            status="failed",
            message=msg,
            payload=preflight_payload,
        )
        complete_execution_session(
            execution_session_id,
            success=False,
            output_packet=_normalized_output_packet({
                "backend_id": backend_id,
                "engine": backend_id,
                "success": False,
                "error": msg,
            }, preflight=preflight_payload["preflight"]),
            error=msg,
        )
        return BackendTaskResult(
            False,
            backend_id,
            backend_id,
            error=msg,
            execution_session_id=execution_session_id,
        )

    # Backstop for direct prompts and any execution path that did not pass
    # through workflow route selection. This probe never invokes a model or
    # spends tokens. Workflow approvals carry an explicit one-run override.
    provider_financial = None
    if not bool(task.adapter_options.get("provider_preflight_override")):
        try:
            from distr.core.project_cli_backends.provider_preflight import preflight_provider_route
            from distr.core.settings import load_settings_from_db

            provider_financial = preflight_provider_route(
                {
                    "backend": backend_id,
                    "model": selected_model,
                    "model_provider": task.adapter_options.get("model_provider") or "",
                },
                settings=load_settings_from_db(),
                complexity=ticket_complexity,
            )
        except Exception:
            logger.warning("Project CLI provider preflight failed unexpectedly", exc_info=True)
    if provider_financial is not None:
        preflight_payload["provider_financial"] = provider_financial.to_dict()
        # Credit/readiness is informational only; never block dispatch or swap harness.
        if provider_financial.ready is False:
            append_execution_event(
                execution_session_id,
                "provider_preflight",
                status="completed",
                message=(
                    f"{provider_financial.message} Continuing on the configured harness "
                    "(budget/readiness no longer gates dispatch)."
                ),
                payload=preflight_payload,
            )

    append_execution_event(
        execution_session_id,
        "preflight",
        status="completed",
        message=f"{getattr(backend, 'name', '') or backend_id} is ready.",
        payload=preflight_payload,
    )
    setattr(task, "loop_context_summary", str(loop_extra.get("loop_context_summary") or ""))
    setattr(task, "run_briefing_steering", str(loop_extra.get("run_briefing_steering") or ""))
    handoff_packet: dict[str, Any] = {}
    handoff_event_id: int | None = None
    try:
        from distr.core.orchestrator import build_backend_handoff_packet, record_backend_handoff

        handoff_packet = build_backend_handoff_packet(
            backend_id=backend_id,
            model=selected_model,
            instruction=instruction,
            project_id=task.project_id,
            project_name=task.project_name,
            project_folder=task.folder,
            workflow_id=workflow_id,
            run_id=run_id,
            step_id=step_id,
            ticket_id=ticket_id,
            board_id=board_id,
            execution_session_id=execution_session_id,
            route_rationale=selection_reason,
            selection_reason=selection_reason,
            origin=origin,
            complexity=ticket_complexity,
            git_status_before=git_status_before,
            runtime_snapshot=runtime_snapshot,
            callback=_handoff_callback_metadata(task),
            extra=loop_extra,
        )
        guarded = task.before_launch is not None
        handoff_event_id = record_backend_handoff(
            packet=handoff_packet,
            status="prepared" if guarded else "dispatched",
            summary=(f"Prepared work for {backend.name or backend_id}." if guarded
                     else f"Sent work to {backend.name or backend_id}."),
        )
        setattr(task, "handoff_event_id", handoff_event_id)
        _update_run_handoff_state(
            run_id=run_id,
            packet=handoff_packet,
            handoff_event_id=handoff_event_id,
            state="prepared" if guarded else "dispatched",
        )
    except Exception:
        pass
    if runtime_snapshot:
        try:
            from distr.core.orchestrator import resolve_board_id_for_ticket
            from distr.core.orchestration_events import emit_orchestration_event

            active_count = int(runtime_snapshot.get("active_terminal_count") or 0)
            urls = runtime_snapshot.get("urls") or []
            url_text = ", ".join(str(item.get("url")) for item in urls if isinstance(item, dict) and item.get("url"))
            emit_orchestration_event(
                source="project_runtime",
                event_type="project_runtime_snapshot",
                status="observed",
                workflow_id=workflow_id,
                run_id=run_id,
                step_id=step_id,
                ticket_id=ticket_id,
                board_id=board_id or resolve_board_id_for_ticket(ticket_id),
                project_id=task.project_id,
                execution_session_id=execution_session_id,
                summary=(
                    f"Observed {active_count} active project runtime terminal(s)"
                    + (f"; app URL candidates: {url_text}" if url_text else ".")
                ),
                payload=runtime_snapshot,
            )
        except Exception:
            pass
    started = append_execution_event(
        execution_session_id,
        "executor_start",
        status="running",
        message=f"Starting {backend.name or backend_id}.",
        payload={
            "backend_id": backend_id,
            "model": selected_model,
            "runtime_snapshot": runtime_snapshot,
            "backend_handoff": handoff_packet or {},
            "handoff_event_id": handoff_event_id,
        },
    )
    if started is False:
        return BackendTaskResult(False, backend_id, backend_id,
                                 error="Execution stopped before the provider started.",
                                 execution_session_id=execution_session_id)
    try:
        from distr.core.project_cli_backends.live_sessions import mark_live_session_presence, set_live_session_running

        mark_live_session_presence(
            task.project_id,
            backend_id,
            workflow_id=task.workflow_id,
            board_id=task.board_id,
            present=True,
        )
        set_live_session_running(task.project_id, backend_id, True, board_id=task.board_id)
    except Exception:
        pass

    progress_state = {"message": "", "at": 0.0}
    worker_started = False

    def _tracked_event(event: dict[str, Any]) -> None:
        nonlocal worker_started
        if event.get("type") == "execution_started" and event.get("pid"):
            worker_started = True
        if active_scope_stopped:
            return
        from distr.core.orchestrator import redact_handoff_payload

        safe_event = redact_handoff_payload(event)
        if not isinstance(safe_event, dict):
            safe_event = {}
        # Forward text deltas to the turn sink before persistence throttling
        # and compacting, which intentionally drop token text.
        live_delta = _live_assistant_text_delta(safe_event)
        if live_delta:
            live_delta["execution_session_id"] = int(execution_session_id)
            _emit(on_event, live_delta)
        message = _execution_event_message(safe_event)
        now = time.monotonic()
        if _is_duplicate_progress_event(
            safe_event,
            message,
            previous_message=str(progress_state["message"]),
            previous_at=float(progress_state["at"]),
            now=now,
        ):
            return
        progress_state["message"] = message
        progress_state["at"] = now
        compact_event = _compact_execution_event(safe_event)
        compact_event["execution_session_id"] = int(execution_session_id)
        saved = append_execution_event(
            execution_session_id,
            str((event or {}).get("type") or "event"),
            status="failed" if safe_event.get("type") == "backend_run_incomplete" else "running",
            message=message,
            payload=compact_event,
        )
        if saved is False:
            return
        try:
            from distr.core.project_cli_backends.live_sessions import publish_live_session_event

            publish_live_session_event(task.project_id, backend_id, compact_event, board_id=task.board_id)
        except Exception:
            pass
        _emit(on_event, compact_event)

    async def run_queued_worker() -> BackendTaskResult:
        worker = asyncio.create_task(backend.send_task(task, on_event=_tracked_event))
        try:
            while not worker.done():
                done, _ = await asyncio.wait((worker,), timeout=_QUEUED_WORKER_SCOPE_INTERVAL)
                if not done:
                    verify_queue_scope(running_worker=True)
            return worker.result()
        finally:
            if not worker.done():
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    from distr.core.turn_runtime.contracts import TurnCancelled

    result_returned = False
    try:
        if cancel_requested is not None and cancel_requested():
            raise TurnCancelled("Turn cancelled by the user.")
        if _task_execution_kind(task) == "development_session":
            _emit(on_event, {
                "type": "executor_start", "message": f"Starting {backend.name or backend_id}.",
                "execution_session_id": execution_session_id,
            })
        task.verify_launch_scope()
        async def send_worker():
            task.verify_launch_scope()
            dispatch_owner = (continuation_owner if ticket_id is not None else None) or (
                f"workflow:{run_id}" if run_id else f"session:{execution_session_id}"
            )
            if ticket_id is not None:
                with get_session() as db:
                    error = ticket_execution_precondition_error(
                        db, ticket_id, claim=True, dispatch_owner=dispatch_owner,
                        chat_id=chat_id, turn_id=turn_id,
                    )
                    error = error or continuation_error(db)
                    error = error or execution_freshness_error(ticket_id)
                    if error:
                        raise ValueError(error)
                    db.commit()
            try:
                return await run_queued_worker() if queued_workflow else await backend.send_task(task, on_event=_tracked_event)
            finally:
                if ticket_id is not None and not worker_started and not continuation_owner:
                    from distr.core.work_intake.service import release_ticket_dispatch
                    with get_session() as db:
                        release_ticket_dispatch(db, ticket_id, dispatch_owner)

        if origin == "workflow" and backend_id == "pi":
            from distr.core.project_cli_backends.model_policy import run_with_retired_model_fallback
            from distr.core.settings import load_settings_from_db

            result = await run_with_retired_model_fallback(task, send_worker, settings=load_settings_from_db())
            selected_model = task.model
        else:
            result = await send_worker()
        result_returned = True
        if cancel_requested is not None and cancel_requested():
            raise TurnCancelled("Turn cancelled by the user.")
        if queued_workflow:
            verify_queue_scope(accepting_result=True)
    except _WorkerScopeChanged as exc:
        message = str(exc)
        event_type = "active_scope_changed" if active_scope_stopped else "result_withheld" if result_returned else "preflight"
        append_execution_event(execution_session_id, event_type, status="failed", message=message,
                               payload={"reason": exc.reason})
        complete_execution_session(
            execution_session_id,
            success=False,
            output_packet=_normalized_output_packet(
                {"success": False, "backend_id": backend_id, "engine": backend_id, "error": message},
                **{exc.reason: True},
            ),
            error=message,
        )
        if handoff_event_id is not None:
            try:
                from distr.core.orchestrator import record_backend_handoff

                record_backend_handoff(
                    packet=handoff_packet, status="failed", event_type="backend_handoff_updated", summary=message,
                )
            except Exception:
                logger.debug("Could not update the stopped handoff", exc_info=True)
        return BackendTaskResult(False, backend_id, backend_id, error=message,
                                 diagnostics={"queue_dispatch_stopped": exc.queue_outcome} if exc.queue_outcome else {},
                                 execution_session_id=execution_session_id)
    except (Exception, asyncio.CancelledError) as exc:
        if isinstance(exc, TurnCancelled) or (cancel_requested is not None and cancel_requested()):
            from distr.core.kanban.project_execution import cancel_execution_session

            cancel_execution_session(execution_session_id)
            if isinstance(exc, TurnCancelled):
                raise
            raise TurnCancelled("Turn cancelled by the user.") from exc
        message = f"{backend.name or backend_id} execution cancelled." if isinstance(exc, asyncio.CancelledError) else str(exc)
        complete_execution_session(
            execution_session_id,
            success=False,
            output_packet=_normalized_output_packet({
                "success": False,
                "backend_id": backend_id,
                "engine": backend_id,
                "error": message,
            }),
            error=message,
        )
        raise
    finally:
        try:
            from distr.core.project_cli_backends.live_sessions import set_live_session_running

            prefix = _oneshot_key(task.project_id, backend_id, task.board_id)[:3]
            with _ONE_SHOT_PROCESS_LOCK:
                sibling_running = active_scope_stopped and any(
                    key[:3] == prefix and process.returncode is None
                    for key, process in _ONE_SHOT_PROCESSES.items()
                )
            if not sibling_running:
                set_live_session_running(task.project_id, backend_id, False, board_id=task.board_id)
        except Exception:
            pass

    if execution_session_is_cancelled(execution_session_id):
        return BackendTaskResult(False, backend_id, result.engine,
                                 error="Execution stopped before the provider result arrived.",
                                 execution_session_id=execution_session_id)

    # The backend result is returned to the workflow dispatcher and therefore
    # must be redacted as well as the durable execution transcript. A worker
    # may quote a secret it inspected even when it was explicitly told not to.
    from distr.core.orchestrator import redact_handoff_payload

    result.output = str(redact_handoff_payload(result.output or ""))
    result.error = str(redact_handoff_payload(result.error or ""))

    # A successful CLI exit is not proof that its task completed. Apply explicit
    # worker blockers before persisting either the session or Development state.
    task_outcome = _normalized_output_packet(result)
    if task_outcome["status"] in {"blocked", "failed"}:
        result.success = False
        result.waits_for_human = bool(task_outcome["waits_for_human"])
        result.error = task_outcome["error"]

    result.execution_session_id = execution_session_id
    git_status_after = _git_status_short(task.folder)
    workspace_state_delta = (
        _workspace_state_delta(
            workspace_state_before,
            _workspace_state_snapshot(task.folder),
        )
        if workspace_contract_enabled
        else {"changed": False, "added": [], "modified": [], "deleted": [], "total_changed": 0, "truncated": False}
    )
    missing_tools_error = _missing_required_tools_error(task)
    if missing_tools_error and result.success and not getattr(result, "waits_for_human", False):
        result.success = False
        result.error = missing_tools_error
    if workspace_contract_enabled:
        normalized_result = _normalized_output_packet(result)
        contract_error = _completion_contract_error(
            result,
            read_only_expected=read_only_expected,
            mutation_expected=mutation_expected,
            workspace_state_delta=workspace_state_delta,
            normalized_result=normalized_result,
            required_tools_error=missing_tools_error,
        )
        if contract_error:
            result.success = False
            result.error = contract_error

    # Expose the normalized evidence on the provider-neutral legacy result so
    # direct-ticket callers apply the exact same completion contract as the
    # durable execution session and workflow dispatcher.
    normalized_result = _normalized_output_packet(result)
    result.artifacts = list(normalized_result.get("artifacts") or [])
    result.evidence = dict(normalized_result.get("evidence") or {})
    result.memory_delta = dict(normalized_result.get("memory_delta") or {})
    result.diagnostics = dict(normalized_result.get("diagnostics") or {})
    result.next_actions = dict(normalized_result.get("next_actions") or {})
    result.workspace_state_delta = dict(workspace_state_delta)
    pending_review = proactive_scope_error is not None
    if getattr(result, "waits_for_human", False) and result.success:
        waiting = append_execution_event(
            execution_session_id,
            "ide_handoff_waiting",
            status="waiting",
            message="Waiting for IDE plugin completion.",
            payload={
                "backend_id": backend_id,
                "work_packet_path": getattr(result, "work_packet_path", "") or "",
                "output": "" if pending_review else (result.output or "")[:4000],
            },
        )
        if pending_review and waiting is False:
            return result
        try:
            from distr.core.orchestrator import record_backend_handoff

            update_packet = {
                **(handoff_packet or {}),
                "git_status_after": git_status_after,
                "work_packet_path": getattr(result, "work_packet_path", "") or "",
            }
            if waiting is not False:
                record_backend_handoff(
                    packet=update_packet,
                    status="waiting",
                    event_type="backend_handoff_updated",
                    summary=f"{backend.name or backend_id} IDE handoff is waiting in the IDE.",
                    evidence={} if pending_review else {"output": (result.output or "")[:4000]},
                )
                _update_run_handoff_state(
                    run_id=run_id,
                    packet=update_packet,
                    handoff_event_id=handoff_event_id,
                    state="waiting_ide",
                    result={
                        "success": True,
                        "engine": result.engine,
                        "output": (result.output or "")[:4000],
                        "work_packet_path": getattr(result, "work_packet_path", "") or "",
                    },
                )
        except Exception:
            pass
        if run_id:
            try:
                from distr.core.db import get_session
                from distr.core.workflow.runtime_contract import lock_step_result_run

                with get_session() as db:
                    run = lock_step_result_run(db, int(run_id))
                    if run and run.status in {"running", "waiting"}:
                        try:
                            run_data = json.loads(run.run_data or "{}") or {}
                        except Exception:
                            run_data = {}
                        run_data["ide_handoff_pending"] = True
                        run_data["latest_ide_handoff"] = {
                            "backend_id": backend_id,
                            "work_packet_path": getattr(result, "work_packet_path", "") or "",
                            "execution_session_id": execution_session_id,
                        }
                        run.run_data = json.dumps(run_data)
                        db.commit()
            except Exception:
                pass
        return result
    try:
        from distr.core.orchestrator import record_backend_handoff

        update_packet = {
            **(handoff_packet or {}),
            "git_status_after": git_status_after,
        }
        record_backend_handoff(
            packet=update_packet,
            status="pending_review" if pending_review else "completed" if result.success else "failed",
            event_type="backend_handoff_updated",
            summary=(
                "The worker returned. Checking the approved scope."
                if pending_review else f"{backend.name or backend_id} completed the handoff."
                if result.success
                else f"{backend.name or backend_id} failed the handoff."
            ),
            evidence={} if pending_review else {
                "output": (result.output or "")[:4000],
                "error": (result.error or "")[:2000],
                "engine": result.engine,
            },
        )
        _update_run_handoff_state(
            run_id=run_id,
            packet=update_packet,
            handoff_event_id=handoff_event_id,
            state="completed" if result.success else "failed",
            result={
                "success": result.success,
                "engine": result.engine,
                "output": (result.output or "")[:4000],
                "error": (result.error or "")[:2000],
            },
        )
    except Exception:
        pass
    complete_execution_session(
        execution_session_id,
        success=result.success,
        status=_normalized_output_packet(result)["status"],
        output_packet=_normalized_output_packet(
            result,
            ticket_id=ticket_id,
            workflow_id=workflow_id,
            run_id=run_id,
            step_id=step_id,
            audit_id=audit_id,
            model=selected_model,
            complexity=ticket_complexity,
            git_status_before=git_status_before,
            git_status_after=git_status_after,
            read_only_expected=read_only_expected,
            read_only_violation=bool(read_only_expected and workspace_state_delta.get("changed")),
            workspace_state_delta=workspace_state_delta,
            runtime_snapshot=runtime_snapshot,
            **({"proactive_result_pending_review": True} if pending_review else {}),
        ),
        error=result.error,
    )
    try:
        from distr.core.project_cli_backends.policy_manager import _counts_as_model_health_failure
        from distr.core.qualification import (
            ProviderCertificationStore,
            record_provider_execution,
        )

        provider_id = str(
            task.adapter_options.get("model_provider") or backend_id
        ).strip().lower()
        capabilities = list(task.required_capabilities or [])
        if not capabilities and not read_only_expected:
            capabilities = ["code", "files"]
        record_provider_execution(
            ProviderCertificationStore(),
            provider=provider_id,
            model=selected_model,
            capabilities=capabilities,
            success=bool(result.success),
            route_failure=(
                not result.success
                and _counts_as_model_health_failure(result.error or result.output or "")
            ),
            evidence={
                "execution_session_id": execution_session_id,
                "backend_id": backend_id,
                "workflow_id": workflow_id,
                "run_id": run_id,
                "step_id": step_id,
                "ticket_id": ticket_id,
                "origin": origin,
                "success": bool(result.success),
                "error": str(result.error or "")[:1000],
            },
        )
    except Exception:
        logger.debug("Could not record provider execution certification", exc_info=True)
    return result
