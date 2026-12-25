"""Product action: improve the harness for a task (shared by CLI, MCP and the app command)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .library import Library, library_enabled, library_root_for
from .recursion import ModelRoutingAdapter, record_reflection, run_recursion


def _project_root(root: str | Path | None) -> Path:
    if root:
        return Path(root).expanduser().resolve()
    import os

    env = (os.environ.get("DECISIONS_PROJECT_DIR") or "").strip()
    if env:
        return Path(env).expanduser().resolve()
    return Path.cwd()


def run_harness_action(params: dict[str, Any] | None = None, *,
                       adapter: Any | None = None) -> dict[str, Any]:
    """Run model-backed recursion for one task and record the adopted lesson in the library.

    Default path: `ModelRoutingAdapter` -> DecisionsAI llm_factory -> real provider/model.
    Tests can pass a deterministic adapter object at this boundary.
    """
    params = dict(params or {})
    root = _project_root(params.get("root"))
    task_id = str(params.get("task_id") or "noisy-code-review")
    mode = str(params.get("mode") or "parallel")
    k = int(params.get("k") or 1)
    workers = int(params.get("workers") or 2)
    if mode not in ("parallel", "sequential"):
        raise ValueError(f"unknown mode {mode}; expected parallel or sequential")
    if k < 1:
        raise ValueError("k must be >= 1")

    adapter = adapter or ModelRoutingAdapter()
    task = next((t for t in adapter.tasks() if t.task_id == task_id), None)
    if task is None:
        task = adapter.tasks()[0]

    runs_root = Path(params.get("runs_root") or (root / ".decisions" / "harness" / "runs"))
    resolved_library = Path(params["library_root"]) if params.get("library_root") else library_root_for(root)
    library_root = resolved_library if resolved_library is not None else root / ".decisions" / "harness" / "library"
    slug = f"{mode}-k{k}-{task.task_id}"
    result = run_recursion(adapter, task=task, mode=mode, k=k, workers=workers,
                           drop_root=runs_root / slug)
    if library_enabled() and resolved_library is not None:
        reflection = record_reflection(result, library_root, run_id=slug)
    else:
        reflection = {"recorded": False, "reason": "library_disabled", "path": "", "index": ""}
    summary = {
        "ok": bool(result.get("ok")),
        "task_id": result.get("task_id"),
        "domain": result.get("domain"),
        "mode": mode,
        "k": k,
        "score_before": result.get("score_before"),
        "score_after": result.get("score_after"),
        "chosen_edits": result.get("chosen_edits") or [],
        "ledger": result.get("ledger"),
        "usd": result.get("usd"),
        "proposer": result.get("proposer"),
        "proposer_calls": result.get("proposer_calls") or [],
        "adopted_tree_fingerprint": result.get("adopted_tree_fingerprint"),
        "library": reflection,
        "library_root": str(library_root),
        "library_enabled": library_enabled(),
        "runs_root": str(runs_root / slug),
    }
    return summary
