"""Group contracts for on-demand instruction handover.

The single source of truth is ``tools/registry/*.yaml`` (``kind: group``); this
module keeps the historical ``groups.py`` API used by the MCP tools.
"""

from __future__ import annotations

from typing import Any

from distr.core.mcp_server.registry import load_registry


def _groups() -> dict[str, dict[str, Any]]:
    return load_registry().groups


def list_groups() -> list[dict[str, Any]]:
    return [
        {"group": name, "title": meta.get("title") or "", "tools": list(meta.get("tools") or [])}
        for name, meta in sorted(_groups().items())
    ]


def instructions_for_group(group: str) -> str | None:
    meta = _groups().get(str(group or "").strip().lower())
    if not meta:
        return None
    return str(meta.get("contract") or "") or None


def group_names() -> list[str]:
    return sorted(_groups())
