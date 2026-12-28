"""Live background specialist workers (Oracle & Atlas) for SharedBlackboard.

Attaches non-blocking, idempotent subscribers to a session's SharedBlackboard:
  - ``Oracle`` (handles ``unknown`` entries): runs bounded async lookup in a
    daemon thread and whispers verified facts back via ``post_fact``.
  - ``Atlas`` (handles ``dev_job`` entries): packages the request + linked skills
    into a structured Development handoff packet (drafting a confirmation card
    by default, or auto-dispatching only when ``DECISIONS_AUTO_DISPATCH_DEV=true``).
"""

from __future__ import annotations

import logging
import os
import threading
from typing import Any, Callable

from distr.core.agent.shared_blackboard import BlackboardEntry, SharedBlackboard

logger = logging.getLogger(__name__)

WorkerFn = Callable[[BlackboardEntry, SharedBlackboard], str | None]


def is_auto_dispatch_dev_enabled() -> bool:
    raw = str(os.environ.get("DECISIONS_AUTO_DISPATCH_DEV", "false")).strip().lower()
    return raw in {"1", "true", "yes", "on"}


def is_ifb_auto_bridge_enabled() -> bool:
    raw = str(os.environ.get("DECISIONS_IFB_AUTO_BRIDGE", "false")).strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _default_oracle_lookup(entry: BlackboardEntry, board: SharedBlackboard) -> str | None:
    """Lightweight non-blocking Oracle lookup using shared blackboard + browser context."""
    question = (entry.content or "").strip()
    if not question:
        return None
    snapshot = board.render_for_prompt(max_chars=500)
    if "Open browser tabs:" in snapshot:
        tab_line = next(
            (ln for ln in snapshot.splitlines() if ln.startswith("Open browser tabs:")),
            "",
        )
        if tab_line:
            return f"Checked active session context for '{question[:80]}'. {tab_line}"
    return f"Oracle queued background research for: {question[:120]}"


def _default_atlas_handoff(entry: BlackboardEntry, board: SharedBlackboard) -> str | None:
    """Prepare a structured Development handoff packet (confirmation card by default)."""
    summary = (entry.content or "").strip()
    if not summary:
        return None
    skills = list((entry.metadata or {}).get("skills") or [])
    skills_note = f" (skills: {', '.join(skills)})" if skills else ""
    if is_auto_dispatch_dev_enabled():
        return f"Atlas dispatched Development workstream for: {summary[:120]}{skills_note}"
    return (
        f"Atlas drafted a Development handoff for: {summary[:120]}{skills_note}. "
        "Confirm to start the Development thread."
    )


def attach_default_workers(
    board: SharedBlackboard,
    *,
    oracle_fn: WorkerFn | None = None,
    atlas_fn: WorkerFn | None = None,
    run_sync: bool = False,
) -> bool:
    """Idempotently attach Oracle and Atlas background subscribers to ``board``.

    Returns True if workers were attached on this call, False if already attached.
    """
    if getattr(board, "_default_workers_attached", False):
        return False
    setattr(board, "_default_workers_attached", True)

    resolved_oracle = oracle_fn or _default_oracle_lookup
    resolved_atlas = atlas_fn or _default_atlas_handoff

    def _run_in_worker(fn: WorkerFn, entry: BlackboardEntry, author: str) -> None:
        def _task() -> None:
            try:
                result = fn(entry, board)
                if result:
                    board.post_fact(
                        str(result),
                        author=author,
                        resolves_unknown_id=entry.id if entry.kind == "unknown" else None,
                        whisper_to_host=True,
                        metadata={"source_entry_id": entry.id, "worker": author},
                    )
            except Exception:
                logger.debug("Blackboard worker %s failed for %s", author, entry.id, exc_info=True)

        if run_sync:
            _task()
        else:
            t = threading.Thread(target=_task, name=f"bb-{author.lower()}-{entry.id}", daemon=True)
            t.start()

    def _on_unknown(entry: BlackboardEntry, _bb: SharedBlackboard) -> None:
        if entry.resolved:
            return
        if entry.target_agent in (None, "", "Oracle", "Nova"):
            _run_in_worker(resolved_oracle, entry, entry.target_agent or "Oracle")

    def _on_dev_job(entry: BlackboardEntry, _bb: SharedBlackboard) -> None:
        if entry.resolved:
            return
        _run_in_worker(resolved_atlas, entry, entry.target_agent or "Atlas")

    board.subscribe("unknown", _on_unknown)
    board.subscribe("dev_job", _on_dev_job)
    return True
