"""Escalate long or bulk main-chat tool jobs off the inline Flash loop.

Main chat stays on the cheap fast model for conversation and routing. Flash is
weak at long inline jobs such as creating 942 calendar events across 13 weekly
batches: it stops partway, promises to continue, or re-asks for parameters.

When a request is a bulk/multi-step mutation, this module hands it to a durable
runner instead of the inline chat loop. The runner:

- keeps the user's remembered parameters
- records the configured high-tier route (``project_cli_high_*``)
- executes known bulk mutations with a requested-vs-completed receipt
- reports progress back to the chat

Development/workflow runs are the wrong vehicle here: they are ticket-scoped
coding jobs, and a calendar batch is a chat mutation. The high tier may also be
an Antigravity CLI model that cannot serve chat completions, so the durable
path executes the mutation tools directly and only uses the high-tier chat
model when that route is chat-capable.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from distr.core.agent.tool_outcome import classify_tool_outcome
from distr.core.agent.user_parameter_memory import (
    collect_parameters_from_messages,
    extract_user_parameters,
    format_user_parameters_block,
    merge_user_parameters,
)

logger = logging.getLogger(__name__)

BULK_ITEM_THRESHOLD = 20
BULK_ROUND_THRESHOLD = 4

_BULK_CALENDAR_RE = re.compile(
    r"(?i)\b(?:"
    r"calendar|events?|protocol|schedule"
    r")\b.{0,80}\b(?:"
    r"batch|batches|protocol|90[\s-]?day|thirteen|13\s+week|all\s+\d+\s+week|"
    r"hundreds|942|bulk|every\s+day|loop"
    r")\b"
    r"|"
    r"\b(?:batch|batches|protocol|90[\s-]?day).{0,80}\b(?:calendar|events?)\b"
)
_ITEM_COUNT_RE = re.compile(
    r"\b(\d{2,5})\s+(?:calendar\s+)?(?:events?|items?|batches|weeks)\b",
    re.IGNORECASE,
)
_EVENTS_FILE_RE = re.compile(
    r"(?P<path>(?:/|~/|\./)[^\s\"']+\.json)",
    re.IGNORECASE,
)
_LIGHT_MODEL_RE = re.compile(r"(?:flash|mini|lite|nano|haiku|-fast)", re.IGNORECASE)
_SLEEP_CALL_RE = re.compile(
    r"""(?:time|asyncio)\.sleep\(\s*([0-9]*\.?[0-9]+)\s*\)""",
    re.IGNORECASE,
)


def looks_like_long_execute_code(code: str, *, chat_timeout_s: float) -> bool:
    """True when a chat snippet declares work that should not block the turn."""
    text = str(code or "")
    if not text.strip():
        return False
    for match in _SLEEP_CALL_RE.finditer(text):
        try:
            if float(match.group(1)) >= float(chat_timeout_s):
                return True
        except (TypeError, ValueError):
            continue
    return False


def enqueue_execute_code_job(
    code: str,
    *,
    description: str = "",
    extras: dict[str, Any] | None = None,
    event_queue: Any = None,
    chat_id: int | None = None,
) -> str:
    """Run a long execute_code snippet on the background job queue.

    Returns a queued receipt. The chat turn does not wait for the job.
    """
    from distr.core.agent.job_queue import get_agent_job_queue
    from distr.core.agent.tools.system.execute_code_runner import (
        DEFAULT_EXECUTE_CODE_TIMEOUT_S,
        run_code_in_subprocess,
    )

    extras = extras or {}
    title = (description or "Background code run").strip()[:100]

    def _run() -> dict[str, Any]:
        ran = run_code_in_subprocess(
            code,
            timeout_s=DEFAULT_EXECUTE_CODE_TIMEOUT_S,
            extras=extras,
        )
        if ran.get("returncode"):
            error = (ran.get("stderr") or ran.get("stdout") or "code execution failed").strip()
            return {"success": False, "error": error, "summary": error}
        parts = []
        if ran.get("stdout"):
            parts.append(str(ran.get("stdout")).strip())
        if ran.get("result") is not None:
            parts.append(f"Result: {ran.get('result')}")
        summary = "\n".join(part for part in parts if part) or "Code executed successfully (no output)"
        return {"success": True, "summary": summary}

    job = get_agent_job_queue().enqueue(
        title,
        _run,
        kind="task",
        chat_id=chat_id,
        event_queue=event_queue,
    )
    return (
        f"Queued background code job (#{job.job_id}). "
        "This snippet is longer than the chat execute_code bound, so it is not blocking the turn."
    )


@dataclass
class HighTierRoute:
    backend: str = ""
    model: str = ""
    provider: str = ""

    def label(self) -> str:
        parts = [part for part in (self.backend, self.provider, self.model) if part]
        return "/".join(parts) if parts else "unconfigured-high-tier"


@dataclass
class BulkJobReceipt:
    requested: int = 0
    completed: int = 0
    failed: int = 0
    status: str = "completed"
    detail: str = ""
    high_tier: str = ""
    parameters: dict[str, str] = field(default_factory=dict)
    progress: list[str] = field(default_factory=list)

    def summary(self) -> str:
        param_block = format_user_parameters_block(self.parameters)
        lines = [
            f"Durable job finished on the high-tier route ({self.high_tier or 'configured high tier'}).",
            f"Requested {self.requested}, completed {self.completed}, failed {self.failed}.",
        ]
        if self.status != "completed":
            lines.append(f"Status: {self.status}.")
        if self.detail:
            lines.append(self.detail.strip())
        if param_block:
            lines.append(param_block)
        return "\n".join(lines)


def resolve_high_tier_route(settings: dict[str, Any] | None = None) -> HighTierRoute:
    """Read the project's configured high tier. Nothing is hardcoded."""
    cfg = settings
    if cfg is None:
        try:
            from distr.core.settings import load_settings_from_db

            cfg = dict(load_settings_from_db() or {})
        except Exception:
            cfg = {}
    return HighTierRoute(
        backend=str(cfg.get("project_cli_high_backend") or "").strip(),
        model=str(cfg.get("project_cli_high_model") or "").strip(),
        provider=str(
            cfg.get("project_cli_high_model_provider")
            or cfg.get("project_cli_high_provider")
            or ""
        ).strip(),
    )


def is_light_chat_model(model_name: str | None) -> bool:
    return bool(_LIGHT_MODEL_RE.search(str(model_name or "")))


def detect_bulk_job(
    user_text: str,
    *,
    tool_rounds: int = 0,
    premature_promise: bool = False,
    item_count: int | None = None,
) -> str:
    """Return a non-empty reason when this turn should leave the inline Flash loop."""
    text = str(user_text or "")
    if premature_promise:
        return "premature_promise"
    if tool_rounds >= BULK_ROUND_THRESHOLD:
        return "tool_rounds"
    if item_count is not None and item_count >= BULK_ITEM_THRESHOLD:
        return "item_count"
    count_match = _ITEM_COUNT_RE.search(text)
    if count_match and int(count_match.group(1)) >= BULK_ITEM_THRESHOLD:
        return "item_count"
    if _BULK_CALENDAR_RE.search(text):
        return "bulk_calendar"
    if "events_file" in text.lower() or _EVENTS_FILE_RE.search(text):
        if re.search(r"(?i)\b(?:calendar|events?)\b", text):
            return "events_file"
    return ""


def find_events_file(user_text: str, service: Any = None) -> str:
    explicit = str(getattr(service, "_bulk_job_events_file", "") or "").strip()
    if explicit and Path(explicit).expanduser().is_file():
        return str(Path(explicit).expanduser())
    match = _EVENTS_FILE_RE.search(str(user_text or ""))
    if match:
        path = Path(match.group("path")).expanduser()
        if path.is_file():
            return str(path)
    content = str(user_text or "")
    file_marker = re.search(r"\[Clipboard file:\s*([^\]]+)\]", content)
    if file_marker:
        path = Path(file_marker.group(1).strip()).expanduser()
        if path.is_file() and path.suffix.lower() == ".json":
            return str(path)
    return ""


def _count_events_file(path: str) -> int:
    try:
        loaded = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return 0
    if isinstance(loaded, dict) and isinstance(loaded.get("events"), list):
        loaded = loaded["events"]
    if isinstance(loaded, list) and loaded and all(isinstance(item, list) for item in loaded):
        return sum(len(chunk) for chunk in loaded)
    if isinstance(loaded, list):
        return len(loaded)
    return 0


def _google_workspace_tool(service: Any) -> Any:
    tools = getattr(service, "_tools_dict", None) or {}
    tool = tools.get("google_workspace")
    if tool is not None:
        return tool
    factory = getattr(service, "_bulk_job_tool_factory", None)
    if callable(factory):
        return factory()
    from distr.core.agent.tools.integrations.google_workspace_tool import GoogleWorkspaceTool

    return GoogleWorkspaceTool()


def _emit_progress(service: Any, chat_id: int | None, message: str, receipt: BulkJobReceipt) -> None:
    receipt.progress.append(message)
    queue = getattr(service, "event_queue", None)
    if queue is not None:
        try:
            queue.put(
                (
                    "chat_stream_token",
                    {"token": message + "\n", "chat_id": chat_id},
                ),
                block=False,
            )
        except Exception:
            logger.debug("bulk job progress emit failed", exc_info=True)


def execute_calendar_bulk_job(
    service: Any,
    user_text: str,
    *,
    chat_id: int | None = None,
    settings: dict[str, Any] | None = None,
    tool_runner: Callable[..., str] | None = None,
) -> BulkJobReceipt:
    """Create the prepared calendar events and return a requested-vs-completed receipt."""
    route = resolve_high_tier_route(settings or getattr(service, "_bulk_job_settings", None))
    params = merge_user_parameters(
        dict(getattr(service, "_remembered_user_parameters", {}) or {}),
        collect_parameters_from_messages(getattr(service, "_messages", None)),
    )
    params = merge_user_parameters(params, extract_user_parameters(user_text))
    setattr(service, "_remembered_user_parameters", params)

    receipt = BulkJobReceipt(high_tier=route.label(), parameters=params)
    events_file = find_events_file(user_text, service)
    if not events_file:
        receipt.status = "failed"
        receipt.detail = (
            "Durable calendar path needs a prepared events JSON file "
            "(events_file) before it can create the batch."
        )
        return receipt

    requested = _count_events_file(events_file)
    receipt.requested = requested
    _emit_progress(
        service,
        chat_id,
        f"Escalating bulk calendar job to durable execution ({route.label()}). "
        f"Requested {requested} event(s).",
        receipt,
    )

    runner = tool_runner
    if runner is None:
        tool = _google_workspace_tool(service)

        def runner(**kwargs):
            return tool._run(**kwargs)

    result = str(
        runner(
            action="create_calendar_events_batch",
            params={"events_file": events_file, "chat_id": chat_id},
            events_file=events_file,
        )
        or ""
    )
    outcome = classify_tool_outcome(result, tool_name="google_workspace")
    receipt.completed = int(outcome.succeeded or 0)
    receipt.failed = int(outcome.failed or max(0, requested - receipt.completed))
    if outcome.requested:
        receipt.requested = int(outcome.requested)
    receipt.status = outcome.status
    receipt.detail = result
    _emit_progress(
        service,
        chat_id,
        f"Calendar batch receipt: requested {receipt.requested}, "
        f"completed {receipt.completed}, failed {receipt.failed}.",
        receipt,
    )
    return receipt


def format_escalation_reply(receipt: BulkJobReceipt) -> str:
    if receipt.status == "completed" and receipt.requested and receipt.completed == receipt.requested:
        headline = (
            f"Created all {receipt.completed} of {receipt.requested} requested calendar events."
        )
    elif receipt.completed:
        headline = (
            f"PARTIAL: created {receipt.completed} of {receipt.requested} requested calendar events."
        )
    else:
        headline = "The durable calendar job did not create the requested events."
    return headline + "\n" + receipt.summary()


async def maybe_escalate_main_chat_bulk_job(
    service: Any,
    user_text: str,
    *,
    chat_id: int | None = None,
    tool_rounds: int = 0,
    premature_promise: bool = False,
) -> str:
    """Run the durable path when this main-chat turn is a bulk job.

    Returns the chat receipt text when handled, otherwise "".
    Flash remains responsible for ordinary conversation.
    """
    if getattr(service, "_is_telegram_request", False):
        # Telegram stays on the existing delivery path; this escalation is for
        # main chat, where Flash is the deliberate default.
        surface = str(getattr(service, "_external_surface", "") or "")
        if surface in {"", "telegram"}:
            return ""
    model_name = str(getattr(service, "_model_name", "") or "")
    reason = detect_bulk_job(
        user_text,
        tool_rounds=tool_rounds,
        premature_promise=premature_promise,
    )
    if not reason:
        return ""
    # Only escalate light/default chat models. A chat already on a high-tier
    # model can keep the inline loop.
    if model_name and not is_light_chat_model(model_name) and reason != "premature_promise":
        return ""

    receipt = execute_calendar_bulk_job(service, user_text, chat_id=chat_id)
    reply = format_escalation_reply(receipt)
    setattr(service, "_last_bulk_job_receipt", receipt)
    setattr(service, "_last_bulk_job_reason", reason)
    return reply
