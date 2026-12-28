"""Turn-level receipt collection and draft scheduling for Development harness."""
from __future__ import annotations

import logging
import threading
from typing import Any

from distr.core.db import Chat

from ._runtime import dh as _dh

logger = logging.getLogger("distr.core.workflow.development_harness")


def _schedule_direct_proposal_reply_draft(chat_id: int, response_id: int) -> None:
    """When a direct proposal thread completes, auto-draft its client reply asynchronously (draft-only)."""
    try:
        from distr.core.incoming.source_reply import has_reply_source, maybe_auto_draft_direct_reply

        with _dh().get_session() as db:
            root = db.get(Chat, int(chat_id))
            if root is None or root.parent_id is not None or not has_reply_source(root):
                return
    except Exception:
        return

    def _worker() -> None:
        try:
            maybe_auto_draft_direct_reply(int(chat_id), int(response_id))
        except Exception:
            logger.debug("Background direct proposal reply auto-draft failed for chat %s", chat_id, exc_info=True)

    threading.Thread(
        target=_worker,
        name=f"proposal-reply-draft-{chat_id}-{response_id}",
        daemon=True,
    ).start()


def collect_turn_action_receipts(
    *,
    repo_dir: str,
    receipt_git_before: dict[str, Any],
    turn_output: str,
    step_contract: dict[str, Any],
    turn_writer_state: dict[str, Any],
    result: Any,
    project: Any,
    ticket_id: int | None,
    chat_id: int,
    turn_id: int | None,
) -> list[dict[str, Any]]:
    """Collect and persist one turn's git/action receipts."""
    from distr.core.receipts import (
        capture_git_snapshot,
        collect_git_receipts,
        output_claims_push,
        record_receipts,
    )

    receipt_git_after = capture_git_snapshot(repo_dir) if receipt_git_before.get("is_git_repo") else {}
    check_remote = bool(step_contract.get("requires_push") or output_claims_push(turn_output))
    collected = collect_git_receipts(
        receipt_git_before,
        receipt_git_after,
        repo_dir,
        check_remote=check_remote,
        shared_tree=bool(turn_writer_state.get("shared_tree")),
        external_writers=list(turn_writer_state.get("external_writers") or []),
    )
    if collected:
        record_receipts(
            collected,
            execution_session_id=result.execution_session_id,
            project_id=getattr(project, "id", None),
            ticket_id=ticket_id,
        )
        try:
            from distr.core.receipts import format_receipt_footer
            from distr.core.workflow.chat_trace import record_chat_workflow_event

            footer = format_receipt_footer(collected)
            details = "; ".join(row["summary"] for row in collected if row.get("summary"))
            card_status = "failed" if any(row.get("status") == "failed" for row in collected) else "completed"
            record_chat_workflow_event(
                int(chat_id),
                "receipt",
                status=card_status,
                summary=f"{footer} | {details}" if details else footer,
                turn_id=turn_id,
            )
        except Exception:
            logger.debug("Could not record receipt chat_trace card", exc_info=True)
    return collected


def record_turn_trust_receipt(
    *,
    trust_contract: dict[str, Any] | None,
    verification: dict[str, Any] | None,
    repo_state_before: dict[str, Any],
    project_folder: str,
    chat_id: int,
    turn_id: int | None,
    state: dict[str, Any] | None,
    success: bool,
    status: str,
    response: str,
    error: str,
) -> None:
    """Write the signed Trust Receipt for one direct Development turn."""
    try:
        from distr.core.trust.evidence import evidence_from_verification
        from distr.core.trust.provenance import diff_since
        from distr.core.trust.receipts import record_turn_receipt

        claims = list((trust_contract or {}).get("evidence_requirements") or []) if isinstance(trust_contract, dict) else []
        typed = evidence_from_verification(verification, claims=claims, verifier="development_turn") if claims else []
        repo_diff = diff_since(project_folder, repo_state_before)
        record_turn_receipt(
            chat_id=int(chat_id),
            turn_id=(state or {}).get("turn_id") if isinstance(state, dict) else turn_id,
            contract=trust_contract if isinstance(trust_contract, dict) else None,
            passed=bool(success and status in {"completed", "completed_noop"}),
            summary=response[:2000],
            error=error[:2000],
            evidence=typed,
            provenance=repo_diff,
        )
    except Exception:
        logger.debug("Turn trust receipt failed for chat %s", chat_id, exc_info=True)


def evaluate_turn_blind_trust(
    *,
    original_request: str,
    project_name: str,
    project_folder: str,
    task_class: str = "general",
    trust_contract: dict[str, Any] | None = None,
    test_passed: bool = True,
    audit_only: bool = False,
    rolled_back: bool = False,
    git_diff: str | None = None,
    trust_mode: str | None = None,
    autonomy_db_path: str | None = None,
) -> dict[str, Any]:
    """Run Blind Adversarial Verification and update EarnedAutonomyStore for a completed turn.

    In ``enforce`` mode, a ``broken`` blind verdict marks ``blocked=True`` so callers
    can hold QA promotion or escalate. In ``shadow`` / ``off`` mode, findings are
    recorded for observability and trust scoring without blocking completion.
    """
    import subprocess
    from distr.core.trust.blind_verifier import verify_patch_blindly
    from distr.core.trust.earned_autonomy import EarnedAutonomyStore
    from distr.core.trust.gate import trust_kernel_mode
    from distr.core.work_intake.acceptance_compiler import AcceptanceContract

    mode = str(trust_mode if trust_mode is not None else trust_kernel_mode() or "off").strip().lower()
    diff_text = git_diff
    if diff_text is None and project_folder:
        try:
            proc = subprocess.run(
                ["git", "-C", str(project_folder), "diff", "HEAD"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            diff_text = proc.stdout if proc.returncode == 0 else ""
        except Exception:
            diff_text = ""
    diff_text = str(diff_text or "")

    forbidden = tuple(
        str(p).strip()
        for p in ((trust_contract or {}).get("forbidden_paths") or (".env", ".git/", "~/.ssh"))
        if str(p).strip()
    )
    import hashlib
    req_summary = str(original_request or "")[:240]
    contract = AcceptanceContract(
        work_item_id=str((trust_contract or {}).get("work_item_id") or project_name or "dev-turn"),
        source_channel="development",
        assertions=(req_summary,) if req_summary else (),
        forbidden_paths=forbidden,
        needs_clarification=False,
        contract_hash=hashlib.sha256(req_summary.encode("utf-8")).hexdigest()[:16],
    )
    verdict_info = verify_patch_blindly(
        original_request=str(original_request or ""),
        contract=contract,
        git_diff=diff_text,
        test_passed=bool(test_passed),
        audit_only=bool(audit_only),
    )
    blind_caught = verdict_info["verdict"] == "broken"

    profile: dict[str, Any] = {}
    project_key = str(project_name or project_folder or "default").strip()
    try:
        with EarnedAutonomyStore(db_path=autonomy_db_path) as store:
            store.record_outcome(
                project_key,
                str(task_class or "general"),
                passed=bool(test_passed and not blind_caught and not rolled_back),
                rolled_back=bool(rolled_back),
                blind_caught=blind_caught,
            )
            profile = store.trust_profile(project_key, str(task_class or "general"))
    except Exception:
        logger.debug("EarnedAutonomyStore update failed for %s", project_key, exc_info=True)

    return {
        "mode": mode,
        "verdict": verdict_info["verdict"],
        "approved_for_qa": verdict_info["approved_for_qa"],
        "findings": list(verdict_info["findings"]),
        "evidence_hash": verdict_info["evidence_hash"],
        "blind_caught": blind_caught,
        "blocked": bool(mode == "enforce" and blind_caught),
        "trust_profile": profile,
    }
