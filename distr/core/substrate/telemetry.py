"""Substrate telemetry summary: tool calls made through the shared MCP surface."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def _receipts_path() -> Path:
    import os

    override = (os.environ.get("DECISIONS_MW_RECEIPTS") or "").strip()
    if override:
        return Path(override)
    try:
        from distr.core.paths import TMP_DIR

        base = Path(TMP_DIR)
    except Exception:
        import tempfile

        base = Path(tempfile.gettempdir())
    return base / "middleware_receipts.jsonl"


def substrate_telemetry_summary(*, limit: int = 500) -> dict[str, Any]:
    """Aggregate the middleware receipts written by any harness using the decisions MCP server."""
    path = _receipts_path()
    rows: list[dict[str, Any]] = []
    if path.is_file():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                rows.append(row)
    by_tool: dict[str, int] = {}
    for row in rows:
        tool = str(row.get("tool") or "unknown")
        by_tool[tool] = by_tool.get(tool, 0) + 1
    return {
        "receipts_path": str(path),
        "events": len(rows),
        "tools": dict(sorted(by_tool.items(), key=lambda kv: kv[1], reverse=True)),
        "truncated": sum(1 for r in rows if r.get("truncated")),
        "redacted": sum(1 for r in rows if r.get("redacted")),
        "errors": sum(1 for r in rows if r.get("ok") is False),
        "total_bytes": sum(int(r.get("bytes") or 0) for r in rows),
    }
