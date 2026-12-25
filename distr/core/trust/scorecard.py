"""Human-readable Trust Scorecard derived from WorkItem state + signed receipts."""
from __future__ import annotations

from typing import Any

from .contract import compile_trust_contract
from .evidence import acceptance_coverage, evidence_from_state, evidence_summary, is_passing_evidence
from .verifier import check_scope_drift


def _required_claims(work_item: dict[str, Any]) -> list[str]:
    acceptance = [str(item).strip() for item in (work_item.get("acceptance") or []) if str(item).strip()]
    if acceptance:
        return acceptance
    claims: list[str] = []
    for chunk in work_item.get("chunks") or []:
        if not isinstance(chunk, dict):
            continue
        for item in chunk.get("evidence_required") or chunk.get("checks") or []:
            text = str(item).strip()
            if text and text not in claims:
                claims.append(text)
    return claims


def _chunk_card(chunk: dict[str, Any]) -> dict[str, Any]:
    independent = chunk.get("independent_verification") if isinstance(chunk.get("independent_verification"), dict) else None
    review = chunk.get("review") if isinstance(chunk.get("review"), dict) else None
    result = chunk.get("result") if isinstance(chunk.get("result"), dict) else {}
    verification = result.get("verification") if isinstance(result.get("verification"), dict) else {}
    return {
        "id": str(chunk.get("id") or ""),
        "title": str(chunk.get("title") or chunk.get("goal") or "Chunk"),
        "status": str(chunk.get("status") or "pending"),
        "depth": str(chunk.get("depth") or ""),
        "risk": str(chunk.get("risk") or ""),
        "allowed_paths": list(chunk.get("allowed_paths") or []),
        "changed_paths": list(chunk.get("changed_paths") or []),
        "review": review,
        "review_passed": review.get("passed") if isinstance(review, dict) else None,
        "reviewer": review.get("reviewer") if isinstance(review, dict) else "",
        "reviewer_model": review.get("model") if isinstance(review, dict) else "",
        "dissent": bool(review.get("dissent")) if isinstance(review, dict) else False,
        "independent_verification": independent,
        "verification_status": (
            independent.get("status") if isinstance(independent, dict)
            else str(verification.get("status") or "")
        ),
        "checks": list(independent.get("checks") or []) if isinstance(independent, dict) else list(verification.get("checks") or []),
        "evidence_count": len(chunk.get("evidence_items") or []),
        "trust_receipt_id": chunk.get("trust_receipt_id") or "",
        "repair_attempts": int(chunk.get("repair_attempts") or 0),
        "speculation": chunk.get("speculation") if isinstance(chunk.get("speculation"), dict) else None,
    }


def build_trust_scorecard(
    work_item: dict[str, Any] | None,
    *,
    receipts: list[dict[str, Any]] | None = None,
    chain: dict[str, Any] | None = None,
    states: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build one scorecard with status, requirement coverage, checks, scope and proof."""
    item = work_item if isinstance(work_item, dict) else {}
    receipts = [row for row in (receipts or []) if isinstance(row, dict)]
    chain = chain if isinstance(chain, dict) else {"ok": True, "count": len(receipts), "errors": [], "head": ""}
    contract = item.get("trust_contract") if isinstance(item.get("trust_contract"), dict) else {}
    if not contract and item:
        try:
            contract = compile_trust_contract(item)
        except Exception:
            contract = {}
    chunks = item.get("chunks") if isinstance(item.get("chunks"), list) else []
    chunk_cards = [_chunk_card(c) for c in chunks if isinstance(c, dict)]
    work_receipts = [row for row in receipts if str(row.get("work_item_id") or "") == str(item.get("id") or "")]
    latest = work_receipts[-1] if work_receipts else None
    latest_payload = latest.get("payload") if isinstance(latest, dict) and isinstance(latest.get("payload"), dict) else {}
    typed: list[dict[str, Any]] = []
    seen: set[str] = set()
    for chunk in chunks:
        if not isinstance(chunk, dict):
            continue
        for evidence in chunk.get("evidence_items") or []:
            if isinstance(evidence, dict) and evidence.get("id") not in seen:
                seen.add(evidence.get("id"))
                typed.append(evidence)
    for evidence in latest_payload.get("evidence") or []:
        if isinstance(evidence, dict) and evidence.get("id") not in seen:
            seen.add(evidence.get("id"))
            typed.append(evidence)
    for evidence in evidence_from_state(states or []):
        if evidence.get("id") not in seen:
            seen.add(evidence.get("id"))
            typed.append(evidence)
    claims = _required_claims(item)
    coverage = acceptance_coverage(claims, typed)
    chunk_by_claim: dict[str, list[dict[str, Any]]] = {}
    for evidence in typed:
        claim = str(evidence.get("claim") or "").strip().casefold()
        if claim:
            chunk_by_claim.setdefault(claim, []).append({
                "id": evidence.get("id"), "kind": evidence.get("kind"), "command": evidence.get("command"),
                "passed": bool(evidence.get("passed")), "captured": bool(evidence.get("captured")),
                "verifier": evidence.get("verifier"), "output_hash": evidence.get("output_hash"),
            })
    requirement_map = [
        {
            "requirement": claim,
            "covered": bool(chunk_by_claim.get(claim.casefold()) and any(row["passed"] and row["captured"] for row in chunk_by_claim[claim.casefold()])),
            "evidence": chunk_by_claim.get(claim.casefold(), []),
        }
        for claim in claims
    ]
    changed_paths: list[str] = []
    for card in chunk_cards:
        for path in card.get("changed_paths") or []:
            if str(path) and str(path) not in changed_paths:
                changed_paths.append(str(path))
    if not changed_paths and isinstance(latest_payload.get("changed_paths"), list):
        changed_paths = [str(path) for path in latest_payload.get("changed_paths") if str(path)]
    allowed_union: list[str] = []
    for chunk in chunks:
        if isinstance(chunk, dict):
            for path in chunk.get("allowed_paths") or []:
                if str(path) and str(path) not in allowed_union:
                    allowed_union.append(str(path))
    scope_drift = check_scope_drift(item, {"allowed_paths": allowed_union}, changed_paths)
    missing_reviews = [card["id"] for card in chunk_cards if card.get("review_passed") is False]
    missing_verifications = []
    for card in chunk_cards:
        review = card.get("review") if isinstance(card.get("review"), dict) else None
        independent = card.get("independent_verification") if isinstance(card.get("independent_verification"), dict) else None
        required = bool((review or {}).get("required") or card.get("risk") in {"high", "critical"} or card.get("depth") == "deep")
        if independent is not None and independent.get("passed") is not True:
            missing_verifications.append(card["id"])
        elif required and independent is None and card.get("status") == "passed":
            missing_verifications.append(card["id"])
    state = str(item.get("state") or "").lower()
    latest_event = str(latest.get("event") or "") if latest else ""
    if state in {"blocked", "failed"} or latest_event == "work_item_blocked" or missing_reviews or missing_verifications or not scope_drift.get("ok"):
        status = "blocked"
    elif state in {"done", "completed"} and coverage.get("ok", True) and latest_event == "work_item_completed" and chain.get("ok", True):
        status = "verified"
    else:
        status = "incomplete"
    chunk_receipts = [row for row in work_receipts if row.get("event") in {"chunk_completed", "chunk_failed"}]
    check_rows = []
    for card in chunk_cards:
        for check in card.get("checks") or []:
            if isinstance(check, dict):
                check_rows.append({
                    "chunk_id": card["id"],
                    "command": check.get("command") or check.get("check") or "",
                    "passed": bool(check.get("passed", check.get("status") == "passed")),
                    "exit_code": check.get("exit_code"),
                    "verifier": "independent_verifier" if card.get("independent_verification") else "worker",
                })
    cost = latest_payload.get("cost") if isinstance(latest_payload.get("cost"), dict) else None
    if cost is None:
        try:
            from .provenance import cost_snapshot

            cost = cost_snapshot(project_id=item.get("project_id"))
        except Exception:
            cost = {}
    rollback = item.get("rollback_plan") if isinstance(item.get("rollback_plan"), dict) else {}
    if not rollback:
        for row in reversed(work_receipts):
            payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
            plan = payload.get("plan") if isinstance(payload.get("plan"), dict) else None
            if plan:
                rollback = {
                    "target": plan.get("target"), "environment": plan.get("environment"),
                    "rollback_command": plan.get("rollback_command"),
                    "deploy_status": payload.get("status"),
                    "receipt_id": row.get("receipt_id"),
                }
                break
    return {
        "schema": 1,
        "work_item_id": str(item.get("id") or ""),
        "title": str(item.get("title") or "Work item"),
        "goal": str(item.get("goal") or "")[:1000],
        "status": status,
        "state": state,
        "altitude": item.get("altitude"),
        "depth": item.get("depth"),
        "risk": item.get("risk"),
        "complexity": item.get("complexity"),
        "contract": {
            "id": contract.get("id"), "read_only": contract.get("read_only"),
            "allowed_write_paths": list(contract.get("allowed_write_paths") or []),
            "network_policy": contract.get("network_policy"),
            "risk": contract.get("risk"),
        },
        "acceptance": coverage,
        "requirement_map": requirement_map,
        "evidence": {
            **evidence_summary(typed),
            "items": typed,
            "passing": len([item for item in typed if is_passing_evidence(item)]),
        },
        "chunks": chunk_cards,
        "checks": check_rows,
        "changed_paths": changed_paths,
        "scope_drift": scope_drift,
        "reviews": {
            "required": sum(1 for card in chunk_cards if isinstance(card.get("review"), dict) and card["review"].get("required")),
            "failed": missing_reviews,
            "dissent": [card["id"] for card in chunk_cards if card.get("dissent")],
        },
        "verifications": {
            "missing": missing_verifications,
            "failed": [card["id"] for card in chunk_cards if card.get("verification_status") == "failed"],
        },
        "cost": cost or {},
        "rework_count": int(item.get("rework_count") or 0),
        "rework_history": list(item.get("rework_history") or [])[-10:],
        "blocker": item.get("blocker"),
        "rollback": rollback,
        "proof": {
            "receipt_id": latest.get("receipt_id") if isinstance(latest, dict) else "",
            "event": latest_event,
            "receipt_count": len(work_receipts),
            "chunk_receipt_count": len(chunk_receipts),
            "chain_ok": bool(chain.get("ok", True)),
            "chain_errors": list(chain.get("errors") or []),
            "chain_head": chain.get("head") or "",
            "receipt": latest,
        },
    }


def summarize_scorecards(work_items: list[dict[str, Any]], *, receipts: list[dict[str, Any]] | None = None,
                         chain: dict[str, Any] | None = None) -> dict[str, Any]:
    receipts = receipts or []
    cards = [build_trust_scorecard(item, receipts=receipts, chain=chain) for item in work_items if isinstance(item, dict)]
    active = next((card for card in cards if card.get("status") != "verified"), cards[0] if cards else None)
    return {
        "scorecard": active,
        "work_items": [
            {
                "work_item_id": card["work_item_id"], "title": card["title"],
                "status": card["status"], "state": card["state"],
                "acceptance": {k: card["acceptance"].get(k) for k in ("ok", "required", "covered", "missing")},
                "proof": {"receipt_id": card["proof"]["receipt_id"], "chain_ok": card["proof"]["chain_ok"]},
            }
            for card in cards
        ],
        "chain": chain or {"ok": True, "count": len(receipts), "errors": []},
    }
