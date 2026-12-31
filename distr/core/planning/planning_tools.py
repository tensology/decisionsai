"""Planning tools for the plan chat.

The chat model may request the same tools workflow steps use (``plan_tools.TOOL_SCHEMAS``).
Execution produces a compact card that is safe to persist in the chat turn; the raw tool
result is attached only as a temporary ``result`` key so the conversation can feed it to the
follow-up model turn and then remove it before anything is stored or size-checked.
"""
from __future__ import annotations

import json
import time
from typing import Any

from distr.core.planning import plan_tools

TOOL_KIND = "planning_tool"
CARD_KEYS = ("kind", "tool", "title", "status", "ok", "summary", "duration_ms", "arguments")
MAX_TOOL_CALLS_PER_TURN = 8
MAX_TOOL_ROUNDS = 4
SUMMARY_LIMIT = 500
ARGUMENTS_LIMIT = 6000

# Exposed for tests/tools that patch the registry; normally the live plan_tools registry is used.
TOOL_SCHEMAS = plan_tools.TOOL_SCHEMAS
DISPATCH = plan_tools.DISPATCH
_BASE_TOOL_SCHEMAS = plan_tools.TOOL_SCHEMAS
_BASE_DISPATCH = plan_tools.DISPATCH

_TITLES = {
    "plan_snapshot": "Plan snapshot",
    "plan_scan_project": "Scan project",
    "plan_write_artifacts": "Write plan artifacts",
    "plan_derive_from_design": "Derive from design",
    "plan_requirements_pack": "Requirements pack",
    "plan_build_tickets": "Build tickets",
    "plan_blueprint": "Project blueprint",
    "plan_page_ticket": "Page ticket draft",
    "cutroom_inspect": "Inspect storyboard",
    "cutroom_sync": "Storyboard sync",
    "cutroom_cinetic": "Cinetic review",
    "cutroom_director": "Director review",
    "cutroom_flow": "Flow review",
    "cutroom_edit_ops": "Storyboard edit",
}


def _schemas() -> dict[str, Any]:
    if TOOL_SCHEMAS is not _BASE_TOOL_SCHEMAS:
        return TOOL_SCHEMAS
    return plan_tools.TOOL_SCHEMAS


def _dispatch() -> dict[str, Any]:
    if DISPATCH is not _BASE_DISPATCH:
        return DISPATCH
    return plan_tools.DISPATCH


def available_tools() -> dict[str, Any]:
    """The plan tool schemas available to the chat."""
    return dict(_schemas())


def prompt_block() -> str:
    """System-prompt block describing the available planning tools."""
    blocks = []
    for name, schema in _schemas().items():
        parameters = schema.get("parameters") or {}
        blocks.append(json.dumps({
            "tool": name,
            "description": schema.get("description") or "",
            "parameters": parameters,
        }, ensure_ascii=False))
    if not blocks:
        return ""
    return (
        "\n\nPLANNING TOOLS: You may call the project's real planning tools when the request needs "
        "live plan state or a planning action. Return \"tools\":[{\"tool\":string,\"arguments\":{...}}] "
        "and keep \"edits\":[] and \"tasks\":[]; never mix tool calls with edits, tasks or questions. "
        "You will receive the tool results in a follow-up turn, then return the normal JSON reply. "
        "Do not invent tool results. Available tools:\n" + "\n".join(blocks)
    )


def _safe_arguments(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    # Drop routing overrides; the chat pins the project folder itself.
    cleaned = {str(key): item for key, item in value.items() if key not in {"project_folder", "workspace_id"}}
    try:
        text = json.dumps(cleaned, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return {}
    if len(text) > ARGUMENTS_LIMIT:
        text = text[:ARGUMENTS_LIMIT] + "…"
        return {"_truncated": text}
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {}


def _title(name: str) -> str:
    return _TITLES.get(name) or str(name or "Planning tool").replace("_", " ").capitalize()


def compact_card(card: dict[str, Any]) -> dict[str, Any]:
    """Strict persisted card shape; never include raw tool result keys."""
    return {key: card.get(key) for key in CARD_KEYS}


def _summary(value: str) -> str:
    text = " ".join(str(value or "").split())
    return text[:SUMMARY_LIMIT]


def run_tool(name: str, arguments: Any = None, *, project_folder: str | None = None,
             dispatch: dict[str, Any] | None = None) -> dict[str, Any]:
    """Execute one planning tool and return a compact card plus a temporary raw ``result``."""
    started = time.monotonic()
    args = _safe_arguments(arguments)
    ok = False
    summary = ""
    result: dict[str, Any] = {}
    tool = str(name or "").strip()
    try:
        schemas = _schemas()
        if not tool or tool not in schemas:
            raise LookupError("Unknown planning tool.")
        registry = dispatch if dispatch is not None else _dispatch()
        fn = registry.get(tool)
        if fn is None:
            raise LookupError("Planning tool is not available.")
        value = fn(project_folder=project_folder, **args)
        if isinstance(value, dict):
            result = value
            ok = bool(value.get("ok", True))
            summary = _summary(value.get("summary") or ("" if ok else "Planning tool failed."))
        else:
            ok = True
            summary = _summary(str(value))
            result = {"ok": True, "summary": summary}
    except Exception as exc:  # Tool errors become a compact failed card, never a chat crash.
        ok = False
        summary = _summary(str(exc) or type(exc).__name__)
        result = {"ok": False, "tool": tool, "summary": summary}
    elapsed = int(round((time.monotonic() - started) * 1000))
    card = {
        "kind": TOOL_KIND,
        "tool": tool,
        "title": _title(tool),
        "status": "ok" if ok else "error",
        "ok": ok,
        "summary": summary or ("Done." if ok else "Planning tool failed."),
        "duration_ms": elapsed,
        "arguments": args,
    }
    card = compact_card(card)
    # Temporary raw payload for the model follow-up; pop_results removes it before persistence.
    card["result"] = result
    return card


def execute(calls: Any, *, project_folder: str | None = None,
            dispatch: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Execute model-requested planning tool calls in order, bounded per turn."""
    cards: list[dict[str, Any]] = []
    for call in list(calls or [])[:MAX_TOOL_CALLS_PER_TURN]:
        if not isinstance(call, dict):
            continue
        name = call.get("tool") or call.get("name") or ""
        arguments = call.get("arguments", call.get("args", {}))
        cards.append(run_tool(name, arguments, project_folder=project_folder, dispatch=dispatch))
    return cards


def pop_results(cards: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[Any]]:
    """Remove raw tool results from cards, leaving strictly compact persisted cards."""
    results: list[Any] = []
    for card in cards:
        results.append(card.pop("result", None))
    return cards, results
