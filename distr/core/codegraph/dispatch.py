"""Dynamic-dispatch boundary heuristics for the code graph."""

from __future__ import annotations

from typing import Any

from .store import GraphStore


def dynamic_summary(store: GraphStore, ws: str) -> dict[str, Any]:
    """Count dynamically resolved edges and the files that rely on dispatch tables/strings."""
    dynamic_edges = int(store.conn.execute(
        "SELECT COUNT(*) FROM edges WHERE workspace=? AND dynamic=1", (ws,)).fetchone()[0])
    dynamic_call_rows = int(store.conn.execute(
        "SELECT COUNT(*) FROM calls WHERE workspace=? AND kind='dynamic'", (ws,)).fetchone()[0])
    files = [
        row["path"]
        for row in store.conn.execute(
            "SELECT DISTINCT path FROM edges WHERE workspace=? AND dynamic=1 ORDER BY path", (ws,)
        ).fetchall()
    ]
    return {"dynamic_edges": dynamic_edges, "dynamic_call_rows": dynamic_call_rows, "files": files}


def unresolved_calls_for(store: GraphStore, ws: str, name: str) -> int:
    """Calls to ``name`` that could not be resolved to any symbol."""
    row = store.conn.execute(
        "SELECT COUNT(*) FROM calls c WHERE c.workspace=? AND lower(c.name)=lower(?)"
        " AND NOT EXISTS (SELECT 1 FROM edges e WHERE e.workspace=c.workspace AND e.path=c.path"
        " AND e.line=c.line AND e.kind IN ('call','dynamic','inherit'))",
        (ws, str(name)),
    ).fetchone()
    return int(row[0]) if row else 0
