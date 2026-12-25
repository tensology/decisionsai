"""Blast-radius context for ticket intake from the shared code graph.

Attached to intake results when the workspace carries a ``.decisions/graph.json``
marker and is indexed. Never raises: any graph problem degrades to ``None`` so
intake keeps working on unindexed repositories.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any


def graph_context_for_text(text: str, *, workspace: str | Path | None = None) -> dict[str, Any] | None:
    """Return a compact blast-radius summary for the intake text, or None."""
    try:
        from distr.core.codegraph.query import explore
        from distr.core.codegraph.store import GraphStore, workspace_key
        from distr.core.codegraph.subprojects import has_marker, resolve_workspace

        root = resolve_workspace(
            workspace or os.environ.get("DECISIONS_PROJECT_DIR") or os.getcwd()
        )
        if not has_marker(root):
            return None
        ws = workspace_key(root)
        store = GraphStore()
        try:
            files = int(store.conn.execute(
                "SELECT COUNT(*) FROM files WHERE workspace=?", (ws,)).fetchone()[0])
            if not files:
                return None
        finally:
            store.close()
        result = explore(root, str(text or ""), limit=3)
        if result.get("error"):
            return None
        resolved = result.get("resolved") or []
        if not resolved:
            return {"available": True, "workspace": ws, "primary": None,
                    "index_hash": (result.get("workspace") or {}).get("index_hash") or ""}
        primary = resolved[0]
        blast = result.get("blast_radius") or {}
        return {
            "available": True,
            "workspace": ws,
            "index_hash": (result.get("workspace") or {}).get("index_hash") or "",
            "primary": {
                "qualified_name": primary.get("qualified_name"),
                "kind": primary.get("kind"),
                "path": primary.get("path"),
                "start_line": primary.get("start_line"),
                "confidence": result.get("confidence"),
            },
            "blast_radius": {
                "total_dependents": blast.get("total_dependents", 0),
                "by_file": dict(list((blast.get("by_file") or {}).items())[:5]),
                "dynamic_dispatch_files": blast.get("dynamic_dispatch_files", 0),
            },
            "call_paths": len(result.get("call_paths") or []),
        }
    except Exception:
        return None
