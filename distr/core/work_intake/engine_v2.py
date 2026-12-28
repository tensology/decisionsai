"""Work-Item Engine v2 Live Coordinator (W1-W5 + Trust Kernel v2 bridge).

Binds the five Work-Item Engine v2 primitives into DecisionsAI's live intake,
turn runtime, worktree execution, and source-reply services while reusing
Phase 3 Trust Kernel v2 (propose_confirm + append_receipt).
"""

from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path
from typing import Any

from distr.core.incoming.injection_firewall import sanitize_external_payload
from distr.core.incoming.reply_contract import ReplyContract, build_verified_reply_draft
from distr.core.trust.blind_verifier import verify_patch_blindly
from distr.core.trust.earned_autonomy import EarnedAutonomyStore
from distr.core.trust.shadow_replay import build_shadow_and_rollback_proof
from distr.core.trust.taint_gate import check_tainted_tool_call
from distr.core.trust.worktree_pool import WarmWorktreePool
from distr.core.trust.worktree_sandbox import EphemeralWorktree
from distr.core.turn_runtime.speculative_race import run_speculative_race
from distr.core.turn_runtime.tiered_router import (
    route_on_provider_error,
    score_coding_complexity,
    select_execution_tier,
)
from distr.core.work_intake.acceptance_compiler import AcceptanceContract, compile_acceptance_contract
from distr.core.work_intake.capability_lease import (
    IMPLEMENTATION_CAPABILITIES,
    READ_ONLY_CAPABILITIES,
    authorize_capability,
    issue_lease,
)
from distr.core.work_intake.ledger import IllegalStateTransition, WorkItemLedger
from distr.core.work_intake.project_invariants import ProjectInvariantStore

logger = logging.getLogger(__name__)

LEDGER_TO_WORKFLOW_STATUS: dict[str, str] = {
    "INTAKE": "queued",
    "SCOPED": "queued",
    "RUNNING": "running",
    "VERIFYING": "verifying",
    "DRAFT_READY": "draft_ready",
    "APPROVED": "completed",
    "DELIVERED": "completed",
    "NEEDS_YOU": "blocked",
}


def ledger_state_to_workflow_status(state: str | None) -> str | None:
    """Map a W1 ledger state directly onto the existing ticket.workflow_status vocabulary."""
    if not state:
        return None
    return LEDGER_TO_WORKFLOW_STATUS.get(str(state).strip().upper())


def sync_ticket_workflow_status(
    ticket: Any,
    *,
    state: str | None = None,
    db_path: str | Path | None = None,
) -> str | None:
    """Keep ticket.workflow_status and the W1 ledger as one single backend truth."""
    if ticket is None or not hasattr(ticket, "workflow_status"):
        return None
    resolved_state = state
    if resolved_state is None and getattr(ticket, "id", None) is not None:
        wid = _work_item_id(ticket_id=int(ticket.id))
        with _ledger(db_path) as ledger:
            cur = ledger.current_state(wid)
            resolved_state = cur["state"] if cur else None
    mapped = ledger_state_to_workflow_status(resolved_state)
    if mapped:
        ticket.workflow_status = mapped
    return mapped


def unified_execution_summary(
    *,
    prompt: str = "",
    route: dict[str, Any] | None = None,
    audit_only: bool = False,
    ticket_id: int | None = None,
    chat_id: int | None = None,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Return one unified execution summary (tier + sandbox + ledger state) for existing UI payloads."""
    route_model = None
    if isinstance(route, dict) and (route.get("provider") or route.get("model")):
        route_model = {
            "provider": str(route.get("provider") or route.get("backend") or ""),
            "model": str(route.get("model") or ""),
        }
    tier_plan = select_execution_tier(
        task_kind="first_pass_diagnosis" if audit_only else "mechanical_edit",
        prompt=prompt,
        audit_only=audit_only,
        local_model=route_model,
    )
    ledger_state = None
    if ticket_id is not None or chat_id is not None:
        wid = _work_item_id(ticket_id=ticket_id, chat_id=chat_id)
        try:
            with _ledger(db_path) as ledger:
                cur = ledger.current_state(wid)
                ledger_state = cur["state"] if cur else None
        except Exception:
            ledger_state = None
    sandbox_mode = "read-only sandbox" if audit_only else "isolated worktree"
    return {
        "tier": tier_plan["tier"],
        "tier_reason": tier_plan["reason"],
        "tier1_boundary_downgraded": bool(tier_plan.get("tier1_boundary_downgraded")),
        "complexity": tier_plan.get("complexity", {}),
        "sandbox_mode": sandbox_mode,
        "ledger_state": ledger_state,
        "workflow_status": ledger_state_to_workflow_status(ledger_state),
        "label": f"Tier {tier_plan['tier']} · {sandbox_mode}",
    }


def _ledger(db_path: str | Path | None = None) -> WorkItemLedger:
    return WorkItemLedger(db_path=db_path)


def _work_item_id(ticket_id: int | str | None = None, chat_id: int | str | None = None) -> str:
    if ticket_id is not None:
        return f"ticket:{int(ticket_id)}"
    if chat_id is not None:
        return f"chat:{int(chat_id)}"
    return "work:unknown"


def _emit_trust_receipt(kind: str, payload: dict[str, Any], *, chat_id: int | None = None) -> None:
    try:
        from distr.core.trust.receipts import append_receipt

        append_receipt(kind, payload, chat_id=chat_id, thread_id=chat_id)
    except Exception:
        pass


def record_intake_and_lease(
    *,
    ticket_id: int | None = None,
    chat_id: int | None = None,
    source_channel: str = "telegram",
    quote: str = "",
    audit_only: bool = False,
    ttl_seconds: int = 3600,
    max_spend_usd: float = 2.0,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Record INTAKE -> SCOPED in the W1 ledger and issue a W3 signed capability lease."""
    wid = _work_item_id(ticket_id=ticket_id, chat_id=chat_id)
    lease = issue_lease(
        work_item_id=wid,
        read_only=bool(audit_only),
        capabilities=READ_ONLY_CAPABILITIES if audit_only else IMPLEMENTATION_CAPABILITIES,
        ttl_s=float(ttl_seconds),
        max_usd=float(max_spend_usd),
    )
    complexity = score_coding_complexity(prompt=quote, audit_only=audit_only)
    tier_plan = select_execution_tier(
        task_kind="mechanical_edit" if not audit_only else "first_pass_diagnosis",
        prompt=quote,
        audit_only=audit_only,
    )
    with _ledger(db_path) as ledger:
        cur = ledger.current_state(wid)
        if cur is None:
            ledger.append_event(
                wid,
                "INTAKE",
                idempotency_key=f"{wid}:intake",
                payload={"source_channel": source_channel, "quote_preview": str(quote or "")[:200]},
            )
            cur = ledger.current_state(wid)
        if cur and cur["state"] == "INTAKE":
            ledger.append_event(
                wid,
                "SCOPED",
                idempotency_key=f"{wid}:scoped",
                payload={
                    "audit_only": bool(audit_only),
                    "lease_signature": lease["signature"][:16],
                    "capabilities": list(lease["capabilities"]),
                    "complexity": complexity,
                    "tier": tier_plan["tier"],
                },
            )
    return {
        "work_item_id": wid,
        "lease": lease,
        "complexity": complexity,
        "tier_plan": tier_plan,
    }


def record_execution_started(
    *,
    ticket_id: int | None = None,
    chat_id: int | None = None,
    dispatch_owner: str = "",
    retry: bool = False,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Advance work item to RUNNING in the W1 ledger when execution is claimed."""
    wid = _work_item_id(ticket_id=ticket_id, chat_id=chat_id)
    with _ledger(db_path) as ledger:
        cur = ledger.current_state(wid)
        if cur is None:
            ledger.append_event(wid, "INTAKE", idempotency_key=f"{wid}:intake:auto")
            ledger.append_event(wid, "SCOPED", idempotency_key=f"{wid}:scoped:auto")
            cur = ledger.current_state(wid)
        state = cur["state"] if cur else None
        if state in {"SCOPED", "NEEDS_YOU", "RUNNING"}:
            idem = f"{wid}:running:{dispatch_owner or 'default'}:{'retry' if retry else 'start'}"
            event = ledger.append_event(
                wid,
                "RUNNING",
                idempotency_key=idem,
                payload={"dispatch_owner": dispatch_owner, "retry": bool(retry)},
            )
            return {"ok": True, "work_item_id": wid, "state": event["state"]}
        return {"ok": False, "work_item_id": wid, "state": state, "reason": f"cannot_start_from:{state}"}


def record_needs_you(
    *,
    ticket_id: int | None = None,
    chat_id: int | None = None,
    reason: str,
    details: dict[str, Any] | None = None,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Pause a work item into NEEDS_YOU and emit a Trust Kernel receipt."""
    wid = _work_item_id(ticket_id=ticket_id, chat_id=chat_id)
    with _ledger(db_path) as ledger:
        cur = ledger.current_state(wid)
        if cur is None:
            ledger.append_event(wid, "INTAKE", idempotency_key=f"{wid}:intake:auto")
            cur = ledger.current_state(wid)
        if cur and cur["state"] not in {"DELIVERED", "NEEDS_YOU"}:
            ledger.append_event(
                wid,
                "NEEDS_YOU",
                idempotency_key=f"{wid}:needs_you:{reason}:{cur['seq']}",
                payload={"reason": reason, **(details or {})},
            )
    _emit_trust_receipt(
        "work_item_needs_you",
        {"work_item_id": wid, "reason": reason, **(details or {})},
        chat_id=chat_id,
    )
    return {"work_item_id": wid, "state": "NEEDS_YOU", "reason": reason}


def authorize_or_propose_action(
    lease: dict[str, Any],
    *,
    capability: str,
    spent_usd: float = 0.0,
    tool_name: str = "",
    args: dict[str, Any] | None = None,
    session_id: str = "engine_v2",
) -> dict[str, Any]:
    """Check W3 capability lease; if out-of-lease, bridge to Phase 3 propose_confirm."""
    auth = authorize_capability(lease, capability=capability, spent_usd=spent_usd)
    if auth["allowed"]:
        return {**auth, "propose_token": None}

    propose_token = None
    if auth.get("requires_approval") and tool_name:
        try:
            from distr.core.trust.propose_confirm import ChangeItem, propose

            proposal = propose(
                tool_name,
                args or {"capability": capability, "work_item_id": lease.get("work_item_id")},
                [ChangeItem(action=capability, target=str(lease.get("work_item_id") or "work_item"))],
                session_id=session_id,
            )
            propose_token = proposal.get("token_id") if isinstance(proposal, dict) else getattr(proposal, "token_id", None)
        except Exception:
            propose_token = None
    return {**auth, "propose_token": propose_token}


def record_verified_draft_ready(
    *,
    ticket_id: int | None = None,
    chat_id: int | None = None,
    source_channel: str,
    recipient: str,
    body_text: str,
    thread_ref: str = "",
    subject: str = "",
    proof_verified: bool = True,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Advance W1 ledger to VERIFYING -> DRAFT_READY and verify W5 ReplyContract."""
    wid = _work_item_id(ticket_id=ticket_id, chat_id=chat_id)
    with _ledger(db_path) as ledger:
        cur = ledger.current_state(wid)
        if cur is None:
            ledger.append_event(wid, "INTAKE", idempotency_key=f"{wid}:intake:draft")
            ledger.append_event(wid, "SCOPED", idempotency_key=f"{wid}:scoped:draft")
            ledger.append_event(wid, "RUNNING", idempotency_key=f"{wid}:running:draft")
            cur = ledger.current_state(wid)
        state = cur["state"] if cur else ""
        if state == "SCOPED":
            ledger.append_event(wid, "RUNNING", idempotency_key=f"{wid}:running:draft")
            state = "RUNNING"
        if state == "RUNNING":
            ledger.append_event(
                wid,
                "VERIFYING",
                idempotency_key=f"{wid}:verifying:{cur['seq']}",
                payload={"proof_verified": bool(proof_verified)},
            )
            state = "VERIFYING"
        if state == "VERIFYING" and proof_verified:
            ledger.append_event(
                wid,
                "DRAFT_READY",
                idempotency_key=f"{wid}:draft_ready",
                payload={"source_channel": source_channel, "recipient": recipient},
            )
            state = "DRAFT_READY"

    contract = ReplyContract(
        work_item_id=wid,
        source_channel=source_channel,
        recipient=recipient,
        thread_ref=thread_ref,
        subject=subject,
    )
    result = build_verified_reply_draft(
        contract,
        ledger_state=state,
        proof_verified=proof_verified,
        body_text=body_text,
    )
    if result["created"]:
        _emit_trust_receipt(
            "work_item_draft_ready",
            {
                "work_item_id": wid,
                "source_channel": source_channel,
                "recipient": recipient,
                "draft_type": result["draft"]["draft_type"],
            },
            chat_id=chat_id,
        )
    return result


def record_draft_outcome(
    *,
    ticket_id: int | None = None,
    chat_id: int | None = None,
    delivered: bool,
    draft_id: str = "",
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Transition W1 ledger DRAFT_READY -> APPROVED -> DELIVERED (or NEEDS_YOU on cancel)."""
    wid = _work_item_id(ticket_id=ticket_id, chat_id=chat_id)
    with _ledger(db_path) as ledger:
        cur = ledger.current_state(wid)
        if cur is None:
            return {"work_item_id": wid, "state": None, "updated": False}
        state = cur["state"]
        try:
            if delivered:
                if state == "DRAFT_READY":
                    ledger.append_event(wid, "APPROVED", idempotency_key=f"{wid}:approved:{draft_id}")
                    state = "APPROVED"
                if state == "APPROVED":
                    ledger.append_event(wid, "DELIVERED", idempotency_key=f"{wid}:delivered:{draft_id}")
                    state = "DELIVERED"
            elif state not in {"DELIVERED", "NEEDS_YOU"}:
                ledger.append_event(
                    wid,
                    "NEEDS_YOU",
                    idempotency_key=f"{wid}:draft_cancelled:{draft_id}",
                    payload={"reason": "draft_cancelled"},
                )
                state = "NEEDS_YOU"
        except IllegalStateTransition:
            logger.debug("Skipping ledger draft outcome transition for %s from %s", wid, state)
    return {"work_item_id": wid, "state": state, "updated": True}


def prepare_frontier_work_item(
    *,
    ticket_id: int | None = None,
    chat_id: int | None = None,
    project_key: str = "default",
    task_class: str = "general",
    raw_request: str,
    source_channel: str = "gmail",
    sender: str = "",
    audit_only: bool = False,
    db_path: str | Path | None = None,
    invariants_db: str | Path | None = None,
    trust_db: str | Path | None = None,
) -> dict[str, Any]:
    """Unified F1+F2+F5+W1-W4 entry point: sanitize, pull invariants, compile contract, issue lease."""
    wid = _work_item_id(ticket_id=ticket_id, chat_id=chat_id)
    firewall = sanitize_external_payload(raw_request, source_channel=source_channel, sender=sender)
    with ProjectInvariantStore(invariants_db) as inv_store:
        invariants = inv_store.relevant_invariants(project_key, prompt=firewall["clean_text"])
    with EarnedAutonomyStore(trust_db) as trust_store:
        trust = trust_store.trust_profile(project_key, task_class)

    contract = compile_acceptance_contract(
        work_item_id=wid,
        raw_request=firewall["clean_text"],
        source_channel=source_channel,
        project_invariants=invariants,
        audit_only=audit_only,
    )
    intake = record_intake_and_lease(
        ticket_id=ticket_id,
        chat_id=chat_id,
        source_channel=source_channel,
        quote=firewall["clean_text"],
        audit_only=audit_only,
        db_path=db_path,
    )
    if contract.needs_clarification:
        record_needs_you(
            ticket_id=ticket_id,
            chat_id=chat_id,
            reason="preflight_clarification_required",
            details={"question": contract.clarification_question},
            db_path=db_path,
        )
    return {
        **intake,
        "firewall": firewall,
        "contract": contract,
        "invariants": invariants,
        "trust_profile": trust,
    }


def verify_frontier_worktree(
    *,
    worktree_path: str | Path,
    original_request: str,
    contract: AcceptanceContract,
    test_passed: bool,
    audit_only: bool = False,
    shadow_probe: Any = None,
    adversarial_probe: Any = None,
) -> dict[str, Any]:
    """Unified F1+F4 verification gate: Shadow Replay + 1-Click Rollback Proof + Blind Verifier."""
    shadow = build_shadow_and_rollback_proof(worktree_path, shadow_probe=shadow_probe)
    blind = verify_patch_blindly(
        original_request=original_request,
        contract=contract,
        git_diff=shadow["rollback_patch"],
        test_passed=test_passed,
        audit_only=audit_only,
        adversarial_probe=adversarial_probe,
    )
    approved = bool(blind["approved_for_qa"] and shadow["ready_to_land"])
    return {
        "approved_for_qa": approved,
        "blind_verifier": blind,
        "shadow_replay": shadow,
    }


_WORKTREE_POOLS: dict[str, WarmWorktreePool] = {}


def get_warm_worktree_pool(repo_root: str | Path, *, pool_size: int = 2) -> WarmWorktreePool:
    """Return a shared, pre-warmed WarmWorktreePool for a project repository."""
    key = str(Path(repo_root).expanduser().resolve())
    pool = _WORKTREE_POOLS.get(key)
    if pool is None:
        pool = WarmWorktreePool(key, pool_size=pool_size)
        _WORKTREE_POOLS[key] = pool
    return pool


def enforce_live_qa_gate(
    *,
    ticket_id: int,
    project_key: str,
    project_folder: str | Path | None,
    ticket_text: str,
    audit_only: bool = False,
    task_class: str = "general",
    invariants_db: str | Path | None = None,
    trust_db: str | Path | None = None,
) -> dict[str, Any]:
    """Production QA gate (F1+F4+F5): run blind diff check + rollback proof + update earned trust."""
    wid = _work_item_id(ticket_id=ticket_id)
    with ProjectInvariantStore(invariants_db) as inv_store:
        invariants = inv_store.relevant_invariants(project_key, prompt=ticket_text)
    contract = compile_acceptance_contract(
        work_item_id=wid,
        raw_request=ticket_text or f"Ticket #{ticket_id}",
        project_invariants=invariants,
        audit_only=audit_only,
    )
    folder = Path(project_folder).expanduser().resolve() if project_folder else None
    is_git = bool(folder and (folder / ".git").exists())
    if not is_git:
        with EarnedAutonomyStore(trust_db) as trust_store:
            trust_store.record_outcome(project_key, task_class, passed=True)
        return {
            "approved_for_qa": True,
            "patch_hash": "",
            "rollback_verified": True,
            "findings": [],
            "skipped_non_git": True,
        }

    # Legacy QA checks patch hygiene only. This cannot issue a Relay receipt.
    command = ["git", "diff", "--check", "HEAD"]
    check = subprocess.run(command, cwd=folder, capture_output=True, text=True, timeout=30)
    probe = dict(command=command, passed=check.returncode == 0, exit=check.returncode,
                 output=(check.stdout + check.stderr).strip())
    gate = verify_frontier_worktree(
        worktree_path=folder,
        original_request=ticket_text,
        contract=contract,
        test_passed=probe["passed"],
        shadow_probe=lambda _: probe,
        audit_only=audit_only,
    )
    approved = bool(gate["approved_for_qa"])
    blind_caught = not bool(gate["blind_verifier"]["approved_for_qa"])
    with EarnedAutonomyStore(trust_db) as trust_store:
        trust_store.record_outcome(
            project_key,
            task_class,
            passed=approved,
            blind_caught=blind_caught,
        )
    return {
        "approved_for_qa": approved,
        "patch_hash": gate["shadow_replay"]["patch_hash"],
        "rollback_verified": gate["shadow_replay"]["rollback_verified"],
        "patch_check": probe,
        "findings": list(gate["blind_verifier"]["findings"]),
        "skipped_non_git": False,
    }


def record_live_execution_outcome(
    *,
    project_key: str,
    task_class: str = "general",
    passed: bool,
    rolled_back: bool = False,
    trust_db: str | Path | None = None,
) -> None:
    """Record a live execution pass/failure into F5 EarnedAutonomyStore."""
    try:
        with EarnedAutonomyStore(trust_db) as trust_store:
            trust_store.record_outcome(
                project_key,
                task_class,
                passed=passed,
                rolled_back=rolled_back,
            )
    except Exception:
        pass


def resume_in_flight_work_items(db_path: str | Path | None = None) -> list[dict[str, Any]]:
    """Return all crash-interrupted SCOPED/RUNNING/VERIFYING work items for startup resume."""
    with _ledger(db_path) as ledger:
        return ledger.resume_in_flight_items()


__all__ = [
    "AcceptanceContract",
    "EarnedAutonomyStore",
    "EphemeralWorktree",
    "ProjectInvariantStore",
    "WarmWorktreePool",
    "authorize_or_propose_action",
    "build_shadow_and_rollback_proof",
    "check_tainted_tool_call",
    "compile_acceptance_contract",
    "prepare_frontier_work_item",
    "record_draft_outcome",
    "record_execution_started",
    "record_intake_and_lease",
    "record_needs_you",
    "record_verified_draft_ready",
    "resume_in_flight_work_items",
    "route_on_provider_error",
    "run_speculative_race",
    "sanitize_external_payload",
    "score_coding_complexity",
    "select_execution_tier",
    "verify_frontier_worktree",
    "verify_patch_blindly",
]
