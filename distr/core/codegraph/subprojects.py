"""Workspace and sub-project resolution for multi-project repositories."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

MARKER = Path(".decisions") / "graph.json"


def marker_path(root: str | Path) -> Path:
    return Path(root) / MARKER


def has_marker(root: str | Path) -> bool:
    return marker_path(root).is_file()


def read_marker(root: str | Path) -> dict[str, Any]:
    path = marker_path(root)
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def resolve_workspace(path: str | Path | None = None) -> Path:
    """Resolve the workspace root for a query path.

    A directory is its own workspace root (even when it sits inside a marked
    parent repo — fixtures and sub-projects must not leak into the parent).
    A file path resolves to its parent directory.
    """
    start = Path(path or ".").expanduser().resolve()
    if start.is_file():
        start = start.parent
    return start


def discover_subprojects(root: str | Path) -> list[dict[str, Any]]:
    """Find nested graph-marked sub-projects (depth <= 3)."""
    base = Path(root).expanduser().resolve()
    found: list[dict[str, Any]] = []
    skipped = {".git", "node_modules", "__pycache__", "db", "tmp", "references", ".venv", "venv"}
    for current, dirs, _files in __import__("os").walk(base):
        depth = len(Path(current).relative_to(base).parts)
        dirs[:] = [d for d in dirs if d not in skipped and not d.startswith(".")]
        if depth >= 3:
            dirs[:] = []
        if current != str(base) and marker_path(current).is_file():
            found.append({"root": str(current), "relative": str(Path(current).relative_to(base))})
    return sorted(found, key=lambda item: item["relative"])
