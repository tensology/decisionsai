"""Glanceable receipts: system-collected proof for repo mutations and run completion gates."""

from __future__ import annotations

import json
import logging
import re
import subprocess
from pathlib import Path
from typing import Any

from distr.core.db.time import utc_now_naive

logger = logging.getLogger(__name__)

_COMMIT_CLAIM_RE = re.compile(
    r"\b(?:committed|created\s+commit|new\s+commit|commit\s+[0-9a-f]{7,40})\b",
    re.IGNORECASE,
)
_PUSH_CLAIM_RE = re.compile(
    r"\b(?:pushed\s+to|pushed\s+(?:origin|main|master|branch|changes|commits?)|git\s+push\s+succeeded)\b",
    re.IGNORECASE,
)
_SHA_CLAIM_RE = re.compile(r"\bcommit\s+([0-9a-f]{7,40})\b", re.IGNORECASE)


def _run_git(repo_path: Path, args: list[str], *, timeout: float = 5.0) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo_path),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, (proc.stdout or "").strip()
    except Exception as exc:
        logger.debug("git %s failed in %s: %s", args, repo_path, exc)
        return 1, ""


def capture_git_snapshot(repo_path: str | Path) -> dict[str, Any]:
    """Capture lightweight git state before or after a step (no full-tree walk)."""
    path = Path(repo_path)
    if not path.exists():
        return {"is_git_repo": False, "repo_path": str(path)}

    rc, inside = _run_git(path, ["rev-parse", "--is-inside-work-tree"])
    if rc != 0 or inside.lower() != "true":
        return {"is_git_repo": False, "repo_path": str(path)}

    _, head = _run_git(path, ["rev-parse", "HEAD"])
    _, branch = _run_git(path, ["rev-parse", "--abbrev-ref", "HEAD"])
    rc_u, upstream_sha = _run_git(path, ["rev-parse", "@{u}"])
    rc_uref, upstream_ref = _run_git(path, ["rev-parse", "--abbrev-ref", "@{u}"])
    _, porcelain = _run_git(path, ["status", "--porcelain"])
    dirty_lines = [line for line in porcelain.splitlines() if line.strip()]

    return {
        "is_git_repo": True,
        "repo_path": str(path),
        "head": head,
        "branch": branch,
        "upstream": upstream_sha if rc_u == 0 else "",
        "upstream_ref": upstream_ref if rc_uref == 0 else "",
        "dirty_count": len(dirty_lines),
    }


def _parse_shortstat(stat_text: str) -> dict[str, int]:
    files_changed = 0
    insertions = 0
    deletions = 0
    m_files = re.search(r"(\d+)\s+files?\s+changed", stat_text)
    if m_files:
        files_changed = int(m_files.group(1))
    m_ins = re.search(r"(\d+)\s+insertions?\(\+\)", stat_text)
    if m_ins:
        insertions = int(m_ins.group(1))
    m_del = re.search(r"(\d+)\s+deletions?\(-\)", stat_text)
    if m_del:
        deletions = int(m_del.group(1))
    return {"files_changed": files_changed, "insertions": insertions, "deletions": deletions}


def _ls_remote_head(repo_path: Path, branch: str, *, timeout: float = 3.0) -> str:
    if not branch or branch == "HEAD":
        return ""
    rc, out = _run_git(repo_path, ["ls-remote", "origin", f"refs/heads/{branch}"], timeout=timeout)
    if rc != 0 or not out:
        return ""
    return out.split()[0].strip()


def collect_git_receipts(
    before: dict[str, Any],
    after: dict[str, Any],
    repo_path: str | Path,
    *,
    check_remote: bool = False,
) -> list[dict[str, Any]]:
    """Compute system-verified commit, push, and working-tree receipts from before/after snapshots."""
    if not before.get("is_git_repo") or not after.get("is_git_repo"):
        return []

    path = Path(repo_path)
    receipts: list[dict[str, Any]] = []
    before_head = str(before.get("head") or "")
    after_head = str(after.get("head") or "")
    branch = str(after.get("branch") or before.get("branch") or "")

    # 1. Commit receipt
    if after_head and after_head != before_head:
        rev_range = f"{before_head}..{after_head}" if before_head else after_head
        _, log_out = _run_git(path, ["log", "--format=%H|%an|%aI", rev_range])
        commits = []
        for line in log_out.splitlines():
            parts = line.split("|", 2)
            if parts and parts[0]:
                commits.append(
                    {
                        "sha": parts[0],
                        "author": parts[1] if len(parts) > 1 else "",
                        "timestamp": parts[2] if len(parts) > 2 else "",
                    }
                )
        shas = [c["sha"] for c in commits] or [after_head]
        _, stat_out = _run_git(path, ["diff", "--shortstat", before_head, after_head]) if before_head else (0, "")
        stats = _parse_shortstat(stat_out)
        short_sha = after_head[:8]
        summary = (
            f"{short_sha} · {stats['files_changed']} files · "
            f"+{stats['insertions']} -{stats['deletions']} · {branch}"
        )
        receipts.append(
            {
                "action": "commit",
                "target": branch or str(path.name),
                "status": "verified",
                "summary": summary,
                "proof": {
                    "before_head": before_head,
                    "after_head": after_head,
                    "shas": shas,
                    "commits": commits,
                    "branch": branch,
                    **stats,
                },
            }
        )

    # 2. Push receipt
    before_up = str(before.get("upstream") or "")
    after_up = str(after.get("upstream") or "")
    upstream_ref = str(after.get("upstream_ref") or before.get("upstream_ref") or f"origin/{branch}")

    if check_remote and after_head and after_up != after_head:
        remote_sha = _ls_remote_head(path, branch)
        if remote_sha:
            after_up = remote_sha

    if after_up and after_up != before_up:
        in_sync = bool(after_head and after_head == after_up)
        sync_label = "in sync" if in_sync else "diverged"
        range_str = f"{before_up[:8]}..{after_up[:8]}" if before_up else after_up[:8]
        receipts.append(
            {
                "action": "push",
                "target": upstream_ref,
                "status": "verified" if in_sync else "unverified",
                "summary": f"{upstream_ref} {range_str} · {sync_label}",
                "proof": {
                    "upstream_ref": upstream_ref,
                    "before_upstream": before_up,
                    "after_upstream": after_up,
                    "after_head": after_head,
                    "in_sync": in_sync,
                },
            }
        )
    elif after_head and after_head != before_head and after_up and after_head != after_up:
        # Local committed but upstream did not advance to match HEAD
        receipts.append(
            {
                "action": "push",
                "target": upstream_ref,
                "status": "failed",
                "summary": f"{upstream_ref} · local ahead ({after_head[:8]} not pushed)",
                "proof": {
                    "upstream_ref": upstream_ref,
                    "before_upstream": before_up,
                    "after_upstream": after_up,
                    "after_head": after_head,
                    "in_sync": False,
                },
            }
        )

    # 3. Working tree receipt
    dirty_count = int(after.get("dirty_count") or 0)
    tree_summary = "tree clean" if dirty_count == 0 else f"tree dirty · {dirty_count} files"
    receipts.append(
        {
            "action": "working_tree",
            "target": str(path.name),
            "status": "verified",
            "summary": tree_summary,
            "proof": {"dirty_count": dirty_count},
        }
    )

    return receipts


def format_receipt_footer(receipts: list[dict[str, Any]]) -> str:
    """Format a compact one-line footer summarizing receipts."""
    if not receipts:
        return ""
    verified = sum(1 for r in receipts if r.get("status") == "verified")
    unverified = sum(1 for r in receipts if r.get("status") == "unverified")
    failed = sum(1 for r in receipts if r.get("status") == "failed")
    parts = [f"{len(receipts)} actions", f"{verified} verified"]
    if unverified:
        parts.append(f"{unverified} unverified")
    if failed:
        parts.append(f"{failed} failed")
    return " · ".join(parts)


def verify_step_receipts(
    *,
    receipts: list[dict[str, Any]],
    step_contract: dict[str, Any] | None = None,
    worker_output: str = "",
) -> dict[str, Any]:
    """Gate run/step completion by comparing expected/claimed actions against verified receipts."""
    contract = step_contract or {}
    text = str(worker_output or "")
    reasons: list[str] = []

    requires_commit = bool(contract.get("requires_commit"))
    requires_push = bool(contract.get("requires_push"))
    claims_commit = bool(_COMMIT_CLAIM_RE.search(text))
    claims_push = bool(_PUSH_CLAIM_RE.search(text))

    verified_commits = [r for r in receipts if r.get("action") == "commit" and r.get("status") == "verified"]
    verified_pushes = [r for r in receipts if r.get("action") == "push" and r.get("status") == "verified"]

    if (requires_commit or claims_commit) and not verified_commits:
        source = "step contract requires a commit" if requires_commit else "worker claimed a commit"
        reasons.append(f"{source}, but no verified commit receipt was collected")

    if (requires_push or claims_push) and not verified_pushes:
        source = "step contract requires a push" if requires_push else "worker claimed a push"
        reasons.append(f"{source}, but no verified push receipt was collected")

    # Verify any explicit SHA claimed by the worker against collected commit SHAs
    claimed_shas = [m.group(1).lower() for m in _SHA_CLAIM_RE.finditer(text)]
    if claimed_shas:
        collected_shas: list[str] = []
        for rec in verified_commits:
            proof = rec.get("proof") or {}
            collected_shas.extend(str(s).lower() for s in (proof.get("shas") or []))
            if proof.get("after_head"):
                collected_shas.append(str(proof["after_head"]).lower())
        for claimed in claimed_shas:
            if not any(s.startswith(claimed) for s in collected_shas):
                reasons.append(f"worker claimed commit {claimed}, which was not found in verified git receipts")

    passed = len(reasons) == 0
    counts = {
        "total": len(receipts),
        "verified": sum(1 for r in receipts if r.get("status") == "verified"),
        "unverified": sum(1 for r in receipts if r.get("status") == "unverified"),
        "failed": sum(1 for r in receipts if r.get("status") == "failed"),
    }
    return {
        "passed": passed,
        "status": "verified" if passed else "unverified",
        "reasons": reasons,
        "counts": counts,
        "footer": format_receipt_footer(receipts),
    }


def record_receipts(
    receipts: list[dict[str, Any]],
    *,
    run_id: int | None = None,
    execution_session_id: int | None = None,
    step_id: int | None = None,
    project_id: int | None = None,
    ticket_id: int | None = None,
    db=None,
    emit_events: bool = True,
) -> list[dict[str, Any]]:
    """Persist receipts to the receipts table and emit orchestration ledger events."""
    if not receipts:
        return []

    from distr.core.db.receipts import ActionReceipt

    saved: list[dict[str, Any]] = []
    now = utc_now_naive()

    def _write(session) -> None:
        for rec in receipts:
            row = ActionReceipt(
                run_id=run_id,
                execution_session_id=execution_session_id,
                step_id=step_id,
                project_id=project_id,
                ticket_id=ticket_id,
                action=str(rec.get("action") or "unknown"),
                target=str(rec.get("target") or ""),
                status=str(rec.get("status") or "verified"),
                summary=str(rec.get("summary") or ""),
                proof_json=json.dumps(rec.get("proof") or {}),
                ts=now,
            )
            session.add(row)
            session.flush()
            saved.append(
                {
                    "id": row.id,
                    "run_id": run_id,
                    "execution_session_id": execution_session_id,
                    "step_id": step_id,
                    "project_id": project_id,
                    "ticket_id": ticket_id,
                    "action": row.action,
                    "target": row.target,
                    "status": row.status,
                    "summary": row.summary,
                    "proof": rec.get("proof") or {},
                    "ts": now.isoformat(),
                }
            )

    if db is not None:
        _write(db)
    else:
        from distr.core.db import get_session

        with get_session() as session:
            _write(session)
            session.commit()

    if emit_events:
        try:
            from distr.core.orchestration_events import emit_orchestration_event

            for rec in saved:
                emit_orchestration_event(
                    source="receipts",
                    event_type="receipt",
                    status=rec["status"],
                    run_id=run_id,
                    step_id=step_id,
                    ticket_id=ticket_id,
                    project_id=project_id,
                    execution_session_id=execution_session_id,
                    summary=rec["summary"] or f"{rec['action']}: {rec['status']}",
                    payload={"receipt": rec},
                    evidence=rec["proof"],
                )
        except Exception:
            logger.debug("Could not emit receipt orchestration event", exc_info=True)

    return saved


def get_run_receipts(
    *,
    run_id: int | None = None,
    execution_session_id: int | None = None,
    db=None,
) -> list[dict[str, Any]]:
    """Load persisted receipts for a workflow run or execution session."""
    if not run_id and not execution_session_id:
        return []
    from distr.core.db.receipts import ActionReceipt

    def _query(session) -> list[dict[str, Any]]:
        q = session.query(ActionReceipt)
        if run_id:
            q = q.filter(ActionReceipt.run_id == int(run_id))
        elif execution_session_id:
            q = q.filter(ActionReceipt.execution_session_id == int(execution_session_id))
        rows = q.order_by(ActionReceipt.id.asc()).all()
        out = []
        for row in rows:
            try:
                proof = json.loads(row.proof_json or "{}")
            except Exception:
                proof = {}
            out.append(
                {
                    "id": row.id,
                    "action": row.action,
                    "target": row.target,
                    "status": row.status,
                    "summary": row.summary,
                    "proof": proof,
                }
            )
        return out

    if db is not None:
        return _query(db)
    try:
        from distr.core.db import get_session

        with get_session() as session:
            return _query(session)
    except Exception:
        logger.debug("Could not load receipts for run=%s session=%s", run_id, execution_session_id, exc_info=True)
        return []


def get_run_receipt_footer(
    *,
    run_id: int | None = None,
    execution_session_id: int | None = None,
    db=None,
) -> str:
    """Return a formatted one-line receipt footer for a run or execution session."""
    return format_receipt_footer(
        get_run_receipts(run_id=run_id, execution_session_id=execution_session_id, db=db)
    )
