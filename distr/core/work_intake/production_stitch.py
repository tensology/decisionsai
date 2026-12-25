"""Canonical End-to-End Production Stitch Runner (Stage S3).

Connects every single DecisionsAI reliability, security, performance, and depth
layer into one unbroken production pipeline:
  Incoming (Gmail/WhatsApp/Jira)
    -> F2 Intake Firewall & Taint Tagging
    -> F5 Project Invariants & Earned Autonomy
    -> F1 Pre-Flight Acceptance Contract
    -> S2 Deep Root-Cause Dossier
    -> W1 SQLite WAL Ledger & W3 Signed Capability Lease
    -> F3 Pre-Warmed Pooled Worktree
    -> S1 Bite-Sized Micro-Checkpointed Slices (with per-slice rollback + retry)
    -> F1 Blind Adversarial Verifier + F4 Shadow Replay & 1-Click Rollback Proof
    -> W5 Source-Native Reply Draft + Zero-Noise Telegram Card
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Callable

from distr.core.trust.earned_autonomy import EarnedAutonomyStore
from distr.core.trust.shadow_replay import build_shadow_and_rollback_proof
from distr.core.trust.blind_verifier import verify_patch_blindly
from distr.core.trust.worktree_pool import WarmWorktreePool
from distr.core.work_intake.deep_dossier import build_deep_dossier
from distr.core.work_intake.engine_v2 import (
    prepare_frontier_work_item,
    record_execution_started,
    record_needs_you,
    record_verified_draft_ready,
)
from distr.core.work_intake.micro_stitcher import (
    WorkSlice,
    decompose_into_slices,
    execute_stitched_slices,
)

_FORBIDDEN_TELEGRAM_NOISE_RE = re.compile(
    r"(?:\[handoff:|\[last cycle|desktop:|fetched items? available for review|/Users/|distr/core/)",
    re.I,
)


def validate_telegram_zero_noise(message: str) -> dict[str, Any]:
    """Enforce the production Zero-Noise Telegram Output Contract."""
    text = str(message or "").strip()
    if not text:
        return {"clean": False, "reason": "empty_telegram_message"}
    hit = _FORBIDDEN_TELEGRAM_NOISE_RE.search(text)
    if hit:
        return {"clean": False, "reason": f"forbidden_internal_noise:{hit.group(0)}"}
    return {"clean": True, "reason": "clean"}


def run_production_work_item(
    *,
    ticket_id: int,
    project_key: str,
    repo_root: str | Path,
    raw_request: str,
    source_channel: str,
    recipient: str,
    slice_executor: Callable[[WorkSlice, Path, int, bool], dict[str, Any]],
    task_class: str = "general",
    audit_only: bool = False,
    reply_body: str = "",
    shadow_probe: Callable[[Path], dict[str, Any]] | None = None,
    ledger_db: str | Path | None = None,
    invariants_db: str | Path | None = None,
    trust_db: str | Path | None = None,
    pool_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Execute one complete production work item end-to-end across all stitched stages."""
    prep = prepare_frontier_work_item(
        ticket_id=ticket_id,
        project_key=project_key,
        task_class=task_class,
        raw_request=raw_request,
        source_channel=source_channel,
        sender=recipient,
        audit_only=audit_only,
        db_path=ledger_db,
        invariants_db=invariants_db,
        trust_db=trust_db,
    )
    contract = prep["contract"]
    if contract.needs_clarification:
        card = contract.clarification_question
        return {
            "status": "needs_clarification",
            "approved_for_qa": False,
            "telegram_message": card,
            "telegram_clean": validate_telegram_zero_noise(card)["clean"],
            "prep": prep,
        }

    dossier = build_deep_dossier(
        repo_root,
        project_key=project_key,
        prompt=prep["firewall"]["clean_text"],
        target_hints=contract.target_hints,
        invariants=prep["invariants"],
        trust_profile=prep["trust_profile"],
    )
    slices = decompose_into_slices(contract, audit_only=audit_only)
    record_execution_started(ticket_id=ticket_id, dispatch_owner="production-stitch", db_path=ledger_db)

    pool = WarmWorktreePool(repo_root, pool_size=1, base_dir=pool_dir)
    try:
        pool.warm()
        acq = pool.acquire()
        wt_path = acq["path"]
        stitch = execute_stitched_slices(
            wt_path,
            slices,
            slice_executor,
            max_retries_per_slice=1,
            audit_only=audit_only,
        )
        if not stitch["all_passed"]:
            failed = stitch["failed_slice"] or {}
            record_needs_you(
                ticket_id=ticket_id,
                reason="slice_failed",
                details=failed,
                db_path=ledger_db,
            )
            with EarnedAutonomyStore(trust_db) as trust:
                trust.record_outcome(project_key, task_class, passed=False)
            card = (
                f"Ticket #{ticket_id} paused on {failed.get('kind', 'execution')}: "
                f"{failed.get('error', 'verification failed')}. "
                f"Earlier progress is saved; reply 'retry {ticket_id}' to continue."
            )
            return {
                "status": "blocked",
                "approved_for_qa": False,
                "dossier": dossier,
                "stitch": stitch,
                "telegram_message": card,
                "telegram_clean": validate_telegram_zero_noise(card)["clean"],
            }

        shadow = build_shadow_and_rollback_proof(
            wt_path,
            base_ref=stitch["base_sha"],
            shadow_probe=shadow_probe,
        )
        blind = verify_patch_blindly(
            original_request=prep["firewall"]["clean_text"],
            contract=contract,
            git_diff=shadow["rollback_patch"],
            test_passed=True,
            audit_only=audit_only,
        )
        approved = bool(blind["approved_for_qa"] and shadow["ready_to_land"])
        with EarnedAutonomyStore(trust_db) as trust:
            trust.record_outcome(
                project_key,
                task_class,
                passed=approved,
                blind_caught=not bool(blind["approved_for_qa"]),
            )
        if not approved:
            record_needs_you(
                ticket_id=ticket_id,
                reason="blind_verifier_blocked",
                details={"findings": blind["findings"]},
                db_path=ledger_db,
            )
            reason_text = "; ".join(blind["findings"] or ["rollback proof failed"])
            card = f"Ticket #{ticket_id} was held back before QA: {reason_text}."
            return {
                "status": "blocked",
                "approved_for_qa": False,
                "dossier": dossier,
                "stitch": stitch,
                "shadow_replay": shadow,
                "blind_verifier": blind,
                "telegram_message": card,
                "telegram_clean": validate_telegram_zero_noise(card)["clean"],
            }

        final_body = reply_body.strip() or (
            f"Hi, your request for ticket #{ticket_id} has been completed and verified."
        )
        draft_res = record_verified_draft_ready(
            ticket_id=ticket_id,
            source_channel=source_channel,
            recipient=recipient,
            body_text=final_body,
            proof_verified=True,
            db_path=ledger_db,
        )
        card = str(draft_res.get("telegram_approval_card") or "")
        return {
            "status": "draft_ready",
            "approved_for_qa": True,
            "dossier": dossier,
            "stitch": stitch,
            "shadow_replay": shadow,
            "blind_verifier": blind,
            "draft": draft_res.get("draft"),
            "telegram_message": card,
            "telegram_clean": validate_telegram_zero_noise(card)["clean"],
        }
    finally:
        pool.shutdown()
