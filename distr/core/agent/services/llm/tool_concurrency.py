"""Read-safe concurrent tool DAG scheduler (WS-3).

Classifies tool invocations into side-effect-free ``CONCURRENT_READ`` operations
versus serialized mutating / desktop-actuating steps, partitioning a round's
tool calls into deterministic execution waves so independent read calls run
concurrently via ``asyncio.gather`` while preserving strict wire ordering.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

# Pure read-only tools with zero external mutation or desktop-pointer side effects.
PURE_READ_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "computer_use_context",
        "find_element",
        "get_project_details",
        "get_window_tree",
        "laya_submission_status",
        "list_projects",
        "memory_read",
        "memory_search",
        "planning",
        "query_current_project",
        "read_conversation",
        "system_info",
        "terminal_overview",
        "transcription_doctor",
    }
)

# Multi-action tools that are read-safe ONLY when their action parameter is a read/query verb.
_ACTION_SCOPED_READ_VERBS: dict[str, frozenset[str]] = {
    "development_control": frozenset(
        {
            "get",
            "list",
            "list_dismissed",
            "list_proposals",
            "list_runs",
            "list_threads",
            "list_workflows",
            "overview",
            "read",
            "reports",
            "status",
        }
    ),
    "file_operations": frozenset(
        {"exists", "find", "get_info", "info", "list", "read", "search", "stat"}
    ),
    "git_operations": frozenset(
        {"branch", "diff", "log", "show", "status"}
    ),
    "google_workspace": frozenset(
        {
            "calendar_get",
            "calendar_list",
            "docs_get",
            "drive_list",
            "drive_search",
            "get",
            "gmail_get",
            "gmail_list",
            "gmail_read",
            "gmail_search",
            "gmail_thread",
            "list",
            "read",
            "search",
        }
    ),
    "kanban_ticket": frozenset(
        {"get", "get_ticket", "list", "list_tickets", "read", "search", "status"}
    ),
    "tensology_workspace": frozenset(
        {"get", "inbox", "list", "mail_get", "mail_list", "mail_read", "mail_search", "read", "search", "thread"}
    ),
    "whatsapp_toolkit": frozenset(
        {"chats", "contacts", "get", "history", "list", "list_chats", "list_messages", "messages", "read", "search", "status"}
    ),
}


def _is_readonly_base_jump_check(args: dict[str, Any]) -> bool:
    """Return True only when every ``base_jump_act`` line is a read-only ``check`` query."""
    lines = args.get("commands") or args.get("lines")
    if isinstance(lines, str):
        raw_lines = [ln.strip() for ln in lines.splitlines() if ln.strip()]
    elif isinstance(lines, (list, tuple)):
        raw_lines = [str(ln).strip() for ln in lines if str(ln).strip()]
    else:
        cmd = str(args.get("command") or args.get("action") or "").strip()
        raw_lines = [cmd] if cmd else []
    if not raw_lines:
        return False
    return all(ln.lower().startswith("check ") or ln.lower() == "check" for ln in raw_lines)


def is_concurrent_read_safe(
    tool_name: str,
    func_args: dict[str, Any] | None = None,
    tool_obj: Any = None,
) -> bool:
    """Return True when *tool_name* with *func_args* is side-effect-free and safe to parallelize."""
    explicit = getattr(tool_obj, "concurrent_read_safe", None)
    if isinstance(explicit, bool):
        return explicit

    name = str(tool_name or "").strip()
    if not name:
        return False
    if name in PURE_READ_TOOL_NAMES:
        return True

    args = func_args if isinstance(func_args, dict) else {}
    if name == "base_jump_act":
        return _is_readonly_base_jump_check(args)

    allowed_verbs = _ACTION_SCOPED_READ_VERBS.get(name)
    if allowed_verbs is not None:
        verb = str(
            args.get("action")
            or args.get("operation")
            or args.get("command")
            or args.get("subcommand")
            or ""
        ).strip().lower()
        return verb in allowed_verbs

    return False


@dataclass(frozen=True)
class ToolWaveItem:
    index: int
    payload: Any
    tool_name: str
    read_safe: bool


def partition_into_execution_waves(items: Sequence[ToolWaveItem]) -> list[list[ToolWaveItem]]:
    """Group consecutive ``read_safe=True`` items into concurrent waves; keep mutators single."""
    waves: list[list[ToolWaveItem]] = []
    current_read_wave: list[ToolWaveItem] = []

    for item in items:
        if item.read_safe:
            current_read_wave.append(item)
        else:
            if current_read_wave:
                waves.append(current_read_wave)
                current_read_wave = []
            waves.append([item])

    if current_read_wave:
        waves.append(current_read_wave)
    return waves
