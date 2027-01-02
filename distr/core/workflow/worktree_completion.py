"""Require isolated workflow worktrees to land on the project main tree.

A run cannot be reported completed while its worktree is unmerged. Failed or
skipped merges end in ``blocked`` with a needs_merge reason. Reconciliation
demotes existing completed runs whose worktree never landed.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

APPLIED_STATUSES = frozenset({"applied", "applied_empty", "removed_on_retry"})
UNMERGED_STATUSES = frozenset({"", "active", "conflict", "conflict_kept", "needs_merge", "skipped"})


def _run_data(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    try:
        payload = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def worktree_needs_merge(run_data: dict[str, Any] | None) -> bool:
    """True when this run used an isolated worktree that has not landed on main."""
    data = run_data or {}
    path = str(data.get("worktree_path") or "").strip()
    status = str(data.get("worktree_status") or "").strip().lower()
    isolated = bool(data.get("worktree_isolated") or path)
    if not isolated:
        return False
    if status in APPLIED_STATUSES:
        return False
    return True


def merge_run_worktree(run_data: dict[str, Any]) -> dict[str, Any]:
    """Apply the run worktree onto main. Never reports success when merge is skipped."""
    data = dict(run_data or {})
    path = str(data.get("worktree_path") or "").strip()
    source = str(data.get("worktree_source_folder") or "").strip()
    status = str(data.get("worktree_status") or "").strip().lower()
    if status in APPLIED_STATUSES:
        return {"ok": True, "run_data": data, "merged": True, "reason": ""}
    if not path and not data.get("worktree_isolated"):
        return {"ok": True, "run_data": data, "merged": True, "reason": ""}
    if not path or not source:
        reason = "needs_merge: isolated worktree is missing its path or source folder, so changes were not merged."
        data["worktree_status"] = "needs_merge"
        data["worktree_apply_error"] = reason
        data["terminal_warning"] = reason
        return {"ok": False, "run_data": data, "merged": False, "reason": reason}
    if status and status not in UNMERGED_STATUSES and status not in APPLIED_STATUSES:
        reason = f"needs_merge: worktree status {status!r} is not a successful merge."
        data["worktree_status"] = "needs_merge"
        data["terminal_warning"] = reason
        return {"ok": False, "run_data": data, "merged": False, "reason": reason}

    from distr.core.workflow.run_worktree import apply_run_worktree_to_main

    apply_res = apply_run_worktree_to_main(
        source,
        path,
        base_sha=data.get("worktree_base_sha"),
    )
    if apply_res.get("ok"):
        data["worktree_status"] = "applied_empty" if apply_res.get("empty") else "applied"
        data["worktree_applied_files"] = list(apply_res.get("files") or [])
        data["worktree_applied_summary"] = str(apply_res.get("summary") or "")
        data["worktree_apply_method"] = str(apply_res.get("method") or "none")
        return {"ok": True, "run_data": data, "merged": True, "reason": "", "apply": apply_res}

    reason = (
        "needs_merge: could not apply worktree changes back to main "
        f"({apply_res.get('error') or 'conflict'}). The run is blocked until the worktree is merged."
    )
    data["worktree_status"] = "needs_merge" if not apply_res.get("conflict") else "conflict_kept"
    data["worktree_apply_error"] = str(apply_res.get("error") or "Apply conflict")
    data["terminal_warning"] = reason
    return {"ok": False, "run_data": data, "merged": False, "reason": reason, "apply": apply_res}


def completion_status_for_worktree(requested_status: str, run_data: dict[str, Any]) -> tuple[str, dict[str, Any], str]:
    """If completion was requested, merge first. Unmerged work cannot stay completed."""
    status = str(requested_status or "").strip().lower()
    data = dict(run_data or {})
    if status != "completed":
        return status, data, ""
    if not worktree_needs_merge(data):
        return status, data, ""
    result = merge_run_worktree(data)
    data = result["run_data"]
    if result["ok"] and not worktree_needs_merge(data):
        return "completed", data, ""
    return "blocked", data, result.get("reason") or "needs_merge: worktree changes were not merged to main."


def reconcile_unmerged_completed_runs(*, db=None) -> dict[str, Any]:
    """Demote completed runs whose worktree never landed. Never reports them done."""
    from distr.core.db.workflow import AutoWorkflowRun

    close = False
    if db is None:
        from distr.core.db import get_session

        ctx = get_session()
        db = ctx.__enter__()
        close = True
    changed = 0
    examined = 0
    try:
        runs = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.status == "completed").all()
        for run in runs:
            examined += 1
            data = _run_data(run.run_data)
            if not worktree_needs_merge(data):
                continue
            reason = (
                "needs_merge: run was marked completed while worktree changes "
                "were not merged to the project's main branch."
            )
            data["worktree_status"] = "needs_merge"
            data["terminal_warning"] = reason
            data["reconciled_unmerged_worktree"] = True
            run.status = "blocked"
            run.run_data = json.dumps(data)
            if run.ticket_id:
                try:
                    from distr.core.db.kanban import KanbanTicket

                    ticket = db.query(KanbanTicket).filter(KanbanTicket.id == int(run.ticket_id)).first()
                    if ticket is not None and str(ticket.workflow_status or "") == "completed":
                        ticket.workflow_status = "blocked"
                except Exception:
                    logger.debug("Could not demote ticket for unmerged run %s", run.id, exc_info=True)
            changed += 1
            logger.warning("Reconciled unmerged worktree on completed run %s", run.id)
        db.commit()
    finally:
        if close:
            ctx.__exit__(None, None, None)
    return {"examined": examined, "demoted": changed, "executed": False}
