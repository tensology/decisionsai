"""Chunk scheduler state machine over a WorkItem contract.

The scheduler owns which chunk may run next, records results, and refuses to
merge/complete a WorkItem until every chunk has passed and all required
evidence claims are backed by passed workspace evidence.
"""
from __future__ import annotations

import json
import os
from typing import Any

TERMINAL_CHUNK_STATES = frozenset({"passed", "failed", "blocked", "skipped"})
PASSED_CHUNK_STATES = frozenset({"passed", "skipped"})


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _chunk_metrics_fields(work_item: dict[str, Any], chunk: dict[str, Any]) -> dict[str, Any]:
    route = chunk.get("route") if isinstance(chunk.get("route"), dict) else {}
    selected = route.get("selected") if isinstance(route.get("selected"), dict) else {}
    return {
        "work_item_id": work_item.get("id"),
        "chunk_id": chunk.get("id"),
        "chunk_title": chunk.get("title"),
        "complexity": chunk.get("complexity") or work_item.get("complexity"),
        "risk": chunk.get("risk") or work_item.get("risk"),
        "tier": route.get("tier") or "",
        "backend": selected.get("backend") or "",
        "provider": selected.get("provider") or selected.get("model_provider") or "",
        "model": selected.get("model") or "",
    }


def _chunks(work_item: dict[str, Any]) -> list[dict[str, Any]]:
    return [chunk for chunk in (work_item.get("chunks") or []) if isinstance(chunk, dict)]


def _require_scheduler_gate(work_item: dict[str, Any], *, action: str, entry_point: str) -> dict[str, Any] | None:
    """Run the mandatory Execution Gate before a chunk can be claimed."""
    from distr.core.trust.gate import PolicyDenied
    from distr.core.workflow.canonical_execution import authorize_work_item

    try:
        return authorize_work_item(work_item, action=action, entry_point=entry_point)["gate"]
    except PolicyDenied as exc:
        work_item["state"] = "blocked"
        work_item["blocked_reason"] = str(exc)
        work_item["last_gate_decision"] = exc.decision
        return None


def _trust_result_error(work_item: dict[str, Any], chunk: dict[str, Any], *, passed: bool,
                        changed_paths: list[str]) -> str:
    """Enforce contract/capabilities when recording a chunk result."""
    try:
        from distr.core.trust.capabilities import CapabilityDenied, require_capability
        from distr.core.trust.gate import PolicyDenied, trust_kernel_mode
        from distr.core.workflow.canonical_execution import authorize_work_item

        mode = trust_kernel_mode()
        if mode == "off":
            return ""
        try:
            gate = authorize_work_item(
                work_item, action="record_chunk_result",
                entry_point="chunk_scheduler.record_chunk_result",
            )["gate"]
        except PolicyDenied as exc:
            work_item["state"] = "blocked"
            work_item["blocked_reason"] = str(exc)
            work_item["last_gate_decision"] = exc.decision
            return str(exc)
        if mode == "enforce" and passed and changed_paths:
            token = gate.get("token")
            for path in changed_paths:
                try:
                    require_capability(token, "write", path=path)
                except CapabilityDenied as exc:
                    return str(exc)
        return ""
    except Exception:
        return ""


def _telemetry_identity(work_item: dict[str, Any]) -> dict[str, Any]:
    """Common segmentation fields for WorkItem lifecycle telemetry."""
    route_tier = ""
    model = ""
    for chunk in _chunks(work_item):
        route = chunk.get("route") if isinstance(chunk.get("route"), dict) else {}
        selected = route.get("selected") if isinstance(route.get("selected"), dict) else {}
        route_tier = route_tier or str(route.get("tier") or "")
        model = model or str(selected.get("model") or "")
    return {
        "work_item_id": work_item.get("id"),
        "altitude": work_item.get("altitude") or "unknown",
        "depth": work_item.get("depth") or "unknown",
        "route_tier": route_tier or "unknown",
        "model": model or "unknown",
        "project_id": work_item.get("project_id"),
        "thread_id": work_item.get("thread_id"),
    }


def _record_work_item_started(work_item: dict[str, Any]) -> None:
    if work_item.get("_telemetry_started_recorded"):
        return
    work_item["_telemetry_started_recorded"] = True
    try:
        from distr.core.workflow.queue_metrics import record_event

        record_event("work_item_started", chunks=len(_chunks(work_item)), **_telemetry_identity(work_item))
    except Exception:
        pass


def find_chunk(work_item: dict[str, Any], chunk_id: str) -> dict[str, Any] | None:
    for chunk in _chunks(work_item):
        if str(chunk.get("id") or "") == str(chunk_id):
            return chunk
    return None


def _lease_chunk(chunk: dict[str, Any], worker_id: str = "", *, lease_seconds: int = 3600) -> None:
    from datetime import datetime, timedelta, timezone as _tz
    import uuid

    now = datetime.now(_tz.utc)
    chunk["attempts"] = int(chunk.get("attempts") or 0) + 1
    chunk["lease_id"] = f"lease-{uuid.uuid4().hex[:12]}"
    chunk["leased_at"] = now.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    chunk["lease_expires_at"] = (now + timedelta(seconds=max(60, int(lease_seconds)))).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    chunk["lease_worker"] = str(worker_id or "")[:80]


def expire_stale_leases(
    work_item: dict[str, Any],
    *,
    now: str | None = None,
    max_attempts: int = 3,
) -> list[dict[str, Any]]:
    """Requeue or dead-letter chunks whose worker lease expired."""
    from datetime import datetime, timezone as _tz

    try:
        moment = datetime.fromisoformat(str(now).replace("Z", "+00:00")) if now else datetime.now(_tz.utc)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=_tz.utc)
    except ValueError:
        moment = datetime.now(_tz.utc)
    expired: list[dict[str, Any]] = []
    for chunk in _chunks(work_item):
        if str(chunk.get("status") or "") != "running":
            continue
        lease_until = chunk.get("lease_expires_at")
        if not lease_until:
            continue
        try:
            deadline = datetime.fromisoformat(str(lease_until).replace("Z", "+00:00"))
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=_tz.utc)
        except ValueError:
            continue
        if moment < deadline:
            continue
        event = {
            "chunk_id": str(chunk.get("id") or ""),
            "lease_id": str(chunk.get("lease_id") or ""),
            "worker_id": str(chunk.get("worker_id") or ""),
            "attempts": int(chunk.get("attempts") or 0),
            "expired_at": moment.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        }
        for key in ("lease_id", "leased_at", "lease_expires_at", "lease_worker"):
            chunk.pop(key, None)
        if int(chunk.get("attempts") or 0) >= max(1, int(max_attempts)):
            chunk["status"] = "failed"
            chunk["error"] = "worker lease expired; dead-lettered after max attempts"
            chunk["dead_letter"] = True
            work_item.setdefault("dead_letter", []).append({**event, "reason": "lease_expired_max_attempts"})
            work_item["state"] = "blocked"
            expired.append({**event, "action": "dead_letter"})
            try:
                from distr.core.workflow.queue_metrics import record_event

                record_event("chunk_dead_lettered", work_item_id=work_item.get("id"), **event)
            except Exception:
                pass
        else:
            chunk["status"] = "pending"
            chunk.pop("worker_id", None)
            expired.append({**event, "action": "requeued"})
            try:
                from distr.core.workflow.queue_metrics import record_event

                record_event("chunk_lease_expired", work_item_id=work_item.get("id"), action="requeued", **event)
            except Exception:
                pass
    return expired


def claim_next_chunk(work_item: dict[str, Any], *, worker_id: str = "") -> dict[str, Any] | None:
    """Mark the first ready pending chunk running and return it, or None."""
    chunks = _chunks(work_item)
    by_id = {str(chunk.get("id") or ""): chunk for chunk in chunks}
    if any(str(chunk.get("status") or "") in {"failed", "blocked"} for chunk in chunks):
        work_item["state"] = "blocked"
        return None
    gate = _require_scheduler_gate(work_item, action="start_chunk", entry_point="chunk_scheduler.claim_next_chunk")
    if gate is None:
        return None
    try:
        from distr.core.trust.budget import budget_status

        budget = budget_status(work_item)
        if budget.get("exhausted"):
            work_item["state"] = "blocked"
            work_item["blocked_reason"] = "budget_exhausted"
            work_item["budget_blocked"] = budget
            return None
    except Exception:
        pass
    try:
        expire_stale_leases(work_item)
    except Exception:
        pass
    if work_item.get("state") == "blocked":
        return None
    running_chunks = [c for c in chunks if str(c.get("status") or "") == "running"]
    if any(not _chunk_paths(c) for c in running_chunks):
        return None
    occupied: list[set[str]] = [_chunk_paths(c) for c in running_chunks]
    for chunk in chunks:
        if str(chunk.get("status") or "pending") != "pending":
            continue
        deps = [str(dep) for dep in (chunk.get("depends_on") or []) if str(dep)]
        if any(str((by_id.get(dep) or {}).get("status") or "") not in PASSED_CHUNK_STATES for dep in deps):
            continue
        if occupied:
            paths = _chunk_paths(chunk)
            if not paths or any(_paths_overlap(paths, other) for other in occupied):
                continue
        chunk["status"] = "running"
        chunk["started_at"] = _now_iso()
        if worker_id:
            chunk["worker_id"] = str(worker_id)[:80]
        _lease_chunk(chunk, worker_id)
        work_item["state"] = "running"
        _record_work_item_started(work_item)
        return chunk
    return None



def _chunk_paths(chunk: dict[str, Any]) -> set[str]:
    return {
        str(path).strip().rstrip("/")
        for path in (chunk.get("allowed_paths") or [])
        if str(path).strip()
    }


def _paths_overlap(left: set[str], right: set[str]) -> bool:
    for a in left:
        for b in right:
            if a == b or a.startswith(b + "/") or b.startswith(a + "/"):
                return True
    return False


def ready_parallel_chunks(
    work_item: dict[str, Any],
    *,
    max_workers: int = 2,
) -> list[dict[str, Any]]:
    """Ready pending chunks whose explicit allowed_paths are pairwise disjoint (read-only)."""
    chunks = _chunks(work_item)
    if any(str(chunk.get("status") or "") in {"failed", "blocked"} for chunk in chunks):
        return []
    by_id = {str(chunk.get("id") or ""): chunk for chunk in chunks}
    occupied: list[set[str]] = [
        _chunk_paths(chunk)
        for chunk in chunks
        if str(chunk.get("status") or "") == "running" and _chunk_paths(chunk)
    ]
    selected: list[dict[str, Any]] = []
    for chunk in chunks:
        if len(selected) >= max(1, int(max_workers)):
            break
        if str(chunk.get("status") or "pending") != "pending":
            continue
        deps = [str(dep) for dep in (chunk.get("depends_on") or []) if str(dep)]
        if any(str((by_id.get(dep) or {}).get("status") or "") not in PASSED_CHUNK_STATES for dep in deps):
            continue
        paths = _chunk_paths(chunk)
        if not paths:
            continue  # unknown write surface: keep on the serial path
        if any(_paths_overlap(paths, other) for other in occupied):
            continue
        occupied.append(paths)
        selected.append(chunk)
    return selected


def claim_parallel_chunks(
    work_item: dict[str, Any],
    *,
    worker_id: str = "",
    max_workers: int = 2,
) -> list[dict[str, Any]]:
    """Claim ready chunks whose explicit allowed_paths are pairwise disjoint."""
    chunks = _chunks(work_item)
    if any(str(chunk.get("status") or "") in {"failed", "blocked"} for chunk in chunks):
        work_item["state"] = "blocked"
        return []
    gate = _require_scheduler_gate(work_item, action="start_chunk", entry_point="chunk_scheduler.claim_parallel_chunks")
    if gate is None:
        return []
    try:
        from distr.core.trust.budget import budget_status

        budget = budget_status(work_item)
        if budget.get("exhausted"):
            work_item["state"] = "blocked"
            work_item["blocked_reason"] = "budget_exhausted"
            work_item["budget_blocked"] = budget
            return []
    except Exception:
        pass
    try:
        expire_stale_leases(work_item)
    except Exception:
        pass
    if work_item.get("state") == "blocked":
        return []
    selected = ready_parallel_chunks(work_item, max_workers=max_workers)
    for chunk in selected:
        chunk["status"] = "running"
        if not chunk.get("started_at"):
            chunk["started_at"] = _now_iso()
        if worker_id:
            chunk["worker_id"] = str(worker_id)[:80]
        _lease_chunk(chunk, worker_id)
    if selected:
        work_item["state"] = "running"
        _record_work_item_started(work_item)
    return selected

def record_chunk_result(
    work_item: dict[str, Any],
    chunk_id: str,
    *,
    passed: bool,
    summary: str = "",
    error: str = "",
    evidence: list[dict[str, Any]] | None = None,
    verification: dict[str, Any] | None = None,
    changed_paths: list[str] | None = None,
) -> dict[str, Any]:
    """Record one chunk result; failures/review rejections block the WorkItem."""
    chunk = find_chunk(work_item, chunk_id)
    if chunk is None:
        raise ValueError(f"Unknown chunk: {chunk_id}")
    prior_state = str(work_item.get("state") or "").strip().lower()
    if prior_state in {"done", "completed"}:
        try:
            from distr.core.trust.provenance import record_rework

            record_rework(
                work_item, trigger="chunk_after_done", chunk_id=chunk_id,
                reason=str(error or summary or "chunk result after done")[:500],
            )
        except Exception:
            pass
    if changed_paths is not None:
        chunk["changed_paths"] = [str(path) for path in changed_paths if str(path).strip()]
    gate_error = _trust_result_error(
        work_item, chunk, passed=bool(passed),
        changed_paths=list(chunk.get("changed_paths") or []),
    )
    if gate_error and passed:
        passed = False
        error = "; ".join(part for part in (str(error or "").strip(), gate_error) if part)[:2000]
        chunk["trust_gate_error"] = gate_error
    chunk["result"] = {
        "passed": bool(passed),
        "summary": str(summary or "")[:2000],
        "error": str(error or "")[:2000],
        "evidence": [dict(item) for item in (evidence or []) if isinstance(item, dict)],
    }
    if isinstance(verification, dict):
        chunk["result"]["verification"] = verification
    if isinstance(verification, dict) and not chunk.get("evidence_items"):
        try:
            from distr.core.trust.evidence import evidence_from_verification

            typed = evidence_from_verification(
                verification,
                claims=chunk.get("evidence_required") or [],
                verifier="chunk_verification",
                cwd=str(chunk.get("cwd") or work_item.get("project_folder") or ""),
            )
            if typed:
                chunk["evidence_items"] = typed
        except Exception:
            pass
    independent_verification = None
    try:
        from distr.core.trust.verifier import resolve_project_root, run_independent_verification, verifier_active

        if verifier_active() and passed:
            existing = chunk.get("independent_verification")
            if isinstance(existing, dict):
                independent_verification = existing
            else:
                independent_verification = run_independent_verification(
                    work_item, chunk,
                    project_root=resolve_project_root(work_item, chunk),
                    changed_paths=chunk.get("changed_paths"),
                )
                chunk["independent_verification"] = independent_verification
            for item in independent_verification.get("evidence") or []:
                if isinstance(item, dict) and item.get("id") not in {row.get("id") for row in chunk.get("evidence_items") or []}:
                    chunk.setdefault("evidence_items", []).append(item)
            if independent_verification.get("passed") is False:
                passed = False
                defects = list(independent_verification.get("defects") or ["independent verification failed"])
                error = "; ".join(part for part in (str(error or "").strip(), *defects) if part)[:2000]
                chunk["result"]["passed"] = False
                chunk["result"]["error"] = error
                chunk["independent_verification_error"] = "; ".join(defects)[:1000]
    except Exception:
        independent_verification = None
    review = None
    try:
        from distr.core.workflow.adversarial_review import review_chunk, reviewer_required

        if passed and reviewer_required(work_item, chunk):
            review = review_chunk(
                work_item, chunk,
                result=chunk["result"],
                verification=verification,
                evidence=evidence,
                changed_paths=chunk.get("changed_paths"),
                independent_verification=independent_verification,
                reviewer="independent_verifier+deterministic" if isinstance(independent_verification, dict) else "deterministic",
            )
            chunk["review"] = review
            if not review.get("passed"):
                chunk["review_error"] = "; ".join(review.get("defects") or [])[:1000]
    except Exception:
        review = None
    effective_passed = bool(passed and (review is None or review.get("passed")))
    chunk["status"] = "passed" if effective_passed else "failed"
    for key in ("lease_id", "leased_at", "lease_expires_at", "lease_worker"):
        chunk.pop(key, None)
    if isinstance(chunk.get("route"), dict):
        chunk["route"]["outcome"] = "passed" if effective_passed else "failed"
    try:
        from distr.core.workflow.queue_metrics import record_event, seconds_since

        fields = _chunk_metrics_fields(work_item, chunk)
        record_event(
            "chunk_completed",
            passed=bool(effective_passed),
            duration_seconds=seconds_since(chunk.get("started_at")),
            evidence_count=len(evidence or []),
            **fields,
        )
        if effective_passed and not work_item.get("first_verified_at"):
            work_item["first_verified_at"] = _now_iso()
            record_event(
                "chunk_first_verified",
                seconds=seconds_since(work_item.get("created_at")),
                **fields,
            )
    except Exception:
        pass
    if effective_passed:
        if all(str(item.get("status") or "") in PASSED_CHUNK_STATES for item in _chunks(work_item)):
            work_item["state"] = "ready_to_merge"
        else:
            work_item["state"] = "running"
    else:
        work_item["state"] = "blocked"
        work_item["had_failed_chunk"] = True
    try:
        from distr.core.trust.provenance import cost_snapshot, record_recon_hit
        from distr.core.trust.receipts import receipts_enabled, record_chunk_receipt

        provenance = {
            "changed_paths": list(chunk.get("changed_paths") or []),
            "committed_paths": list(chunk.get("committed_paths") or []),
            "git_head": str(chunk.get("git_head") or ""),
            "branch": str(chunk.get("branch") or ""),
        }
        provenance["recon_hit"] = record_recon_hit(work_item, provenance["changed_paths"])
        chunk["provenance"] = provenance
        cost = cost_snapshot(project_id=work_item.get("project_id")) if receipts_enabled() else {}
        record_chunk_receipt(
            work_item, chunk, passed=bool(effective_passed),
            evidence=chunk.get("evidence_items") or evidence or [],
            verification=verification,
            provenance=provenance,
            cost=cost,
        )
    except Exception:
        pass
    return chunk


def required_evidence(work_item: dict[str, Any]) -> list[str]:
    claims: list[str] = []
    for chunk in _chunks(work_item):
        for claim in chunk.get("evidence_required") or []:
            text = " ".join(str(claim or "").split())
            if text and text not in claims:
                claims.append(text)
    return claims


def _evidence_states(work_item: dict[str, Any], *, entity_type: str | None = None,
                     entity_id: int | str | None = None) -> list[dict[str, Any]]:
    from distr.core.workspace_memory.state import load_state

    states: list[dict[str, Any]] = []
    if entity_type and entity_id is not None:
        states.append(load_state(entity_type, entity_id))
    else:
        if work_item.get("ticket_id") is not None:
            states.append(load_state("tickets", work_item["ticket_id"]))
        if work_item.get("project_id") is not None:
            states.append(load_state("projects", work_item["project_id"]))
    return states


def evaluate_merge_gate(
    work_item: dict[str, Any],
    *,
    entity_type: str | None = None,
    entity_id: int | str | None = None,
) -> dict[str, Any]:
    """Merge only when every chunk passed and required evidence claims passed."""
    from distr.core.workspace_memory.state import is_claim_verified

    chunks = _chunks(work_item)
    missing_chunks = [
        {
            "id": str(chunk.get("id") or ""),
            "title": str(chunk.get("title") or ""),
            "status": str(chunk.get("status") or "pending"),
        }
        for chunk in chunks
        if str(chunk.get("status") or "pending") not in PASSED_CHUNK_STATES
    ]
    states = _evidence_states(work_item, entity_type=entity_type, entity_id=entity_id)
    claims = required_evidence(work_item)
    missing_evidence = [
        claim for claim in claims
        if not any(is_claim_verified(state, claim) for state in states)
    ]
    missing_reviews: list[dict[str, Any]] = []
    try:
        from distr.core.workflow.adversarial_review import review_chunk, reviewer_required

        for chunk in chunks:
            if not reviewer_required(work_item, chunk):
                continue
            receipt = chunk.get("review") if isinstance(chunk.get("review"), dict) else None
            if receipt is None and str(chunk.get("status") or "") == "passed":
                receipt = review_chunk(
                    work_item, chunk,
                    result=chunk.get("result") if isinstance(chunk.get("result"), dict) else {},
                    verification=(chunk.get("result") or {}).get("verification") if isinstance(chunk.get("result"), dict) else None,
                    evidence=(chunk.get("result") or {}).get("evidence") if isinstance(chunk.get("result"), dict) else None,
                    changed_paths=chunk.get("changed_paths"),
                )
                chunk["review"] = receipt
            if receipt is not None and not receipt.get("passed"):
                missing_reviews.append({
                    "id": str(chunk.get("id") or ""),
                    "title": str(chunk.get("title") or ""),
                    "defects": list(receipt.get("defects") or []),
                })
    except Exception:
        missing_reviews = []
    missing_verifications: list[dict[str, Any]] = []
    try:
        from distr.core.trust.verifier import verifier_active

        if verifier_active():
            from distr.core.workflow.adversarial_review import reviewer_required

            for chunk in chunks:
                if not reviewer_required(work_item, chunk):
                    continue
                independent = chunk.get("independent_verification") if isinstance(chunk.get("independent_verification"), dict) else None
                if independent is None or independent.get("passed") is not True:
                    missing_verifications.append({
                        "id": str(chunk.get("id") or ""),
                        "title": str(chunk.get("title") or ""),
                        "status": (independent or {}).get("status") or "missing",
                        "defects": list((independent or {}).get("defects") or ["independent verification missing"]),
                    })
    except Exception:
        missing_verifications = []
    missing_acceptance: list[str] = []
    coverage: dict[str, Any] = {"ok": True, "required": [], "covered": [], "missing": [], "evidence_ids": [], "passing_count": 0}
    typed_evidence: list[dict[str, Any]] = []
    try:
        from distr.core.trust.evidence import acceptance_coverage, evidence_from_state

        for chunk in chunks:
            for item in chunk.get("evidence_items") or []:
                if isinstance(item, dict) and item.get("id") not in {row.get("id") for row in typed_evidence}:
                    typed_evidence.append(item)
        for item in evidence_from_state(states):
            if item.get("id") not in {row.get("id") for row in typed_evidence}:
                typed_evidence.append(item)
        acceptance = [str(item).strip() for item in (work_item.get("acceptance") or []) if str(item).strip()]
        if acceptance:
            coverage = acceptance_coverage(acceptance, typed_evidence)
            missing_acceptance = list(coverage.get("missing") or [])
    except Exception:
        pass
    ok = not missing_chunks and not missing_evidence and not missing_reviews and not missing_acceptance and not missing_verifications
    if ok:
        work_item["state"] = "done"
    elif any(str(chunk.get("status") or "") in {"failed", "blocked"} for chunk in chunks) or missing_reviews or missing_verifications:
        work_item["state"] = "blocked"
    elif not missing_chunks:
        work_item["state"] = "waiting_evidence"
    if ok and not work_item.get("_trust_receipt_recorded"):
        try:
            from distr.core.trust.provenance import cost_snapshot
            from distr.core.trust.receipts import receipts_enabled, record_work_item_receipt

            actual_paths: list[str] = []
            for chunk in chunks:
                for path in chunk.get("changed_paths") or []:
                    if str(path) and str(path) not in actual_paths:
                        actual_paths.append(str(path))
            receipt = record_work_item_receipt(
                work_item,
                states=states,
                evidence_items=typed_evidence,
                provenance={
                    "changed_paths": actual_paths,
                    "recon_hit": work_item.get("recon_hit"),
                    "contract_id": str((work_item.get("trust_contract") or {}).get("id") or ""),
                },
                cost=cost_snapshot(project_id=work_item.get("project_id")) if receipts_enabled() else {},
            )
            if receipt is not None:
                work_item["_trust_receipt_recorded"] = True
        except Exception:
            pass
    try:
        from distr.core.workflow.queue_metrics import record_event, seconds_since

        if ok and not work_item.get("_telemetry_done_recorded"):
            work_item["_telemetry_done_recorded"] = True
            identity = _telemetry_identity(work_item)
            first_pass = not bool(work_item.get("had_failed_chunk")) and not bool(work_item.get("rework_count"))
            work_item["first_pass"] = first_pass
            record_event(
                "work_item_done",
                chunks=len(chunks),
                evidence_claims=len(claims),
                duration_seconds=seconds_since(work_item.get("created_at")),
                first_pass=first_pass,
                trust_receipt_id=work_item.get("trust_receipt_id"),
                **identity,
            )
            record_event(
                "work_item_first_pass",
                first_pass=first_pass,
                chunks=len(chunks),
                evidence_claims=len(claims),
                duration_seconds=seconds_since(work_item.get("created_at")),
                **identity,
            )
        elif (not ok and work_item["state"] == "blocked"
              and not work_item.get("_telemetry_blocked_recorded")):
            work_item["_telemetry_blocked_recorded"] = True
            record_event(
                "work_item_blocked",
                work_item_id=work_item.get("id"),
                chunks=len(chunks),
                missing_chunks=len(missing_chunks),
                missing_evidence=len(missing_evidence),
            )
    except Exception:
        pass
    return {
        "ok": ok,
        "missing_chunks": missing_chunks,
        "missing_evidence": missing_evidence,
        "missing_reviews": missing_reviews,
        "missing_acceptance": missing_acceptance,
        "missing_verifications": missing_verifications,
        "acceptance_coverage": coverage,
        "required_evidence": claims,
        "trust_receipt_id": work_item.get("trust_receipt_id"),
    }


def save_work_item(command_id: int, work_item: dict[str, Any]) -> dict[str, Any]:
    """Persist the updated WorkItem on its DevelopmentCommand metadata."""
    from distr.core.db import get_session
    from distr.core.db.workflow import DevelopmentCommand
    from distr.core.workflow.development_control import _json

    with get_session() as db:
        row = db.get(DevelopmentCommand, int(command_id))
        if row is None:
            raise LookupError("Queued Development instruction not found.")
        metadata = _json(row.metadata_json, {})
        metadata = dict(metadata) if isinstance(metadata, dict) else {}
        metadata["work_item"] = work_item
        row.metadata_json = json.dumps(metadata, ensure_ascii=False, default=str)
        db.commit()
    try:
        from distr.core.workflow.thread_state import invalidate_thread_state_cache

        invalidate_thread_state_cache(work_item.get("thread_id"))
    except Exception:
        pass
    return work_item


def load_work_item(command_id: int) -> dict[str, Any] | None:
    from distr.core.workflow.development_control import list_commands_for_id

    command = list_commands_for_id(int(command_id))
    if not command:
        return None
    metadata = command.get("metadata") if isinstance(command.get("metadata"), dict) else {}
    item = metadata.get("work_item") if isinstance(metadata, dict) else None
    return item if isinstance(item, dict) else None


def chunk_prompt(work_item: dict[str, Any], chunk: dict[str, Any]) -> str:
    """Prompt for one chunk: overall title, this step, acceptance and context."""
    chunks = _chunks(work_item)
    if len(chunks) == 1:
        lines = [str(work_item.get("goal") or chunk.get("goal") or "").strip()]
    else:
        lines = [
            str(work_item.get("title") or "Work item").strip(),
            "",
            f"Step: {str(chunk.get('title') or chunk.get('goal') or '').strip()}",
            f"Goal: {str(chunk.get('goal') or chunk.get('title') or '').strip()}",
        ]
    checks = [str(item) for item in (chunk.get("checks") or []) if str(item).strip()]
    if checks:
        lines.extend(["", "Acceptance checks:"] + [f"- {item}" for item in checks])
    non_goals = [str(item) for item in (work_item.get("non_goals") or chunk.get("non_goals") or []) if str(item).strip()]
    if non_goals:
        lines.extend(["", "Non-goals:"] + [f"- {item}" for item in non_goals])
    invariants = [str(item) for item in (work_item.get("invariants") or chunk.get("invariants") or []) if str(item).strip()]
    if invariants:
        lines.extend(["", "Invariants:"] + [f"- {item}" for item in invariants])
    context = str(chunk.get("context_summary") or "").strip()
    if context:
        lines.extend(["", context])
    return "\n".join(lines).strip()


def _evidence_targets(work_item: dict[str, Any]) -> list[tuple[str, int | str]]:
    targets: list[tuple[str, int | str]] = []
    if work_item.get("ticket_id") is not None:
        targets.append(("tickets", work_item["ticket_id"]))
    if work_item.get("project_id") is not None:
        targets.append(("projects", work_item["project_id"]))
    return targets


def record_chunk_evidence(
    work_item: dict[str, Any],
    chunk: dict[str, Any],
    *,
    passed: bool,
    verification: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Record passed evidence for chunk claims when verification actually passed."""
    if not passed:
        return []
    claims = [str(claim).strip() for claim in (chunk.get("evidence_required") or []) if str(claim).strip()]
    if not claims:
        return []
    verification = verification if isinstance(verification, dict) else {}
    checks = verification.get("checks") if isinstance(verification.get("checks"), list) else []
    passed_checks = [
        str(row.get("check") or "").strip()
        for row in checks
        if isinstance(row, dict) and str(row.get("status") or "").lower() == "passed" and str(row.get("check") or "").strip()
    ]
    status = str(verification.get("status") or "").strip().lower()
    if not passed_checks and status != "passed":
        return []  # never fabricate evidence when no verification passed
    command = "; ".join(dict.fromkeys(passed_checks)) or "development turn verification"
    from distr.core.workspace_memory.state import record_evidence

    try:
        from distr.core.trust.evidence import evidence_from_verification

        typed = evidence_from_verification(
            verification, claims=claims, verifier="chunk_evidence",
            cwd=str(work_item.get("project_folder") or ""),
        )
        if typed:
            chunk["evidence_items"] = typed
    except Exception:
        pass
    recorded: list[dict[str, Any]] = []
    for entity_type, entity_id in _evidence_targets(work_item):
        for claim in claims:
            entry = record_evidence(
                entity_type, entity_id, claim=claim, command=command, result="passed",
            )
            recorded.append({"entity_type": entity_type, "entity_id": entity_id, "claim": claim, "id": entry.get("id")})
    return recorded


def _queued_command_id_for_turn(chat_id: int, turn_id: int | None) -> int | None:
    if turn_id is None:
        return None
    try:
        from distr.core.chat import _chat_params
        from distr.core.db import Chat, get_session

        with get_session() as db:
            turn = db.get(Chat, int(turn_id))
            if turn is None:
                return None
            params = _chat_params(turn.params)
            metadata = params.get("development_turn") if isinstance(params, dict) else {}
            command_id = (metadata or {}).get("queued_command_id") if isinstance(metadata, dict) else None
            return int(command_id) if str(command_id or "").isdigit() else None
    except Exception:
        return None


def _maybe_queue_repair(work_item: dict[str, Any], chunk: dict[str, Any], *, chat_id: int, command_id: int) -> dict[str, Any] | None:
    try:
        from distr.core.trust.repair import auto_repair_enabled, auto_repair_max_attempts, prepare_repair_retry
        from distr.core.trust.gate import trust_kernel_mode
        from distr.core.workflow.development_control import enqueue_command

        if not auto_repair_enabled():
            return None
        if trust_kernel_mode() == "off" and os.environ.get("DECISIONS_AUTO_REPAIR", "").strip().lower() not in {"1", "true", "yes", "on"}:
            return None
        repair = prepare_repair_retry(work_item, chunk, max_attempts=auto_repair_max_attempts())
        if not repair.get("queued"):
            save_work_item(command_id, work_item)
            return {
                "advanced": False,
                "chunk_id": str(chunk.get("id") or ""),
                "state": work_item.get("state"),
                "repair": repair,
                "escalated": True,
                "evidence_recorded": 0,
            }
        next_chunk = claim_next_chunk(work_item)
        save_work_item(command_id, work_item)
        if next_chunk is None:
            return {"advanced": False, "chunk_id": str(chunk.get("id") or ""), "repair": repair, "state": work_item.get("state")}
        next_command = enqueue_command(
            int(chat_id),
            str(repair.get("prompt") or chunk_prompt(work_item, next_chunk)),
            source="work_item_scheduler",
            source_ref=str(work_item.get("id") or ""),
            command_type="followup",
            metadata={"work_item": work_item, "work_item_chunk_id": next_chunk["id"]},
        )
        return {
            "advanced": True,
            "repair": repair,
            "chunk_id": str(chunk.get("id") or ""),
            "next_chunk_id": next_chunk["id"],
            "next_command_id": int(next_command["id"]),
            "evidence_recorded": 0,
        }
    except Exception:
        return None


def advance_work_item_after_turn(
    chat_id: int,
    turn_id: int | None,
    *,
    passed: bool,
    summary: str = "",
    error: str = "",
    verification: dict[str, Any] | None = None,
    changed_paths: list[str] | None = None,
) -> dict[str, Any] | None:
    """Advance a queued multi-chunk WorkItem after one direct Development turn.

    Records the chunk result/evidence, enqueues the next ready chunk, or applies
    the evidence-gated merge when every chunk has finished.
    """
    from distr.core.workflow.development_control import enqueue_command, list_commands_for_id

    command_id = _queued_command_id_for_turn(int(chat_id), turn_id)
    if command_id is None:
        return None
    command = list_commands_for_id(command_id) or {}
    metadata = command.get("metadata") if isinstance(command.get("metadata"), dict) else {}
    work_item = metadata.get("work_item") if isinstance(metadata.get("work_item"), dict) else None
    if not isinstance(work_item, dict):
        return None
    chunk_id = str(metadata.get("work_item_chunk_id") or "")
    chunk = find_chunk(work_item, chunk_id) if chunk_id else None
    if chunk is None:
        chunk = next((item for item in _chunks(work_item) if str(item.get("status") or "") in {"running", "pending"}), None)
    if chunk is None:
        return None
    chunk_id = str(chunk.get("id") or "")
    evidence = record_chunk_evidence(work_item, chunk, passed=passed, verification=verification)
    record_chunk_result(
        work_item, chunk_id, passed=passed, summary=summary, error=error,
        evidence=evidence, verification=verification, changed_paths=changed_paths,
    )
    save_work_item(command_id, work_item)
    if chunk.get("status") != "passed":
        repair_result = _maybe_queue_repair(work_item, chunk, chat_id=int(chat_id), command_id=command_id)
        if repair_result is not None:
            return repair_result
    if chunk.get("status") == "passed":
        parallel = None
        try:
            from distr.core.workflow.chunk_worker import run_ready_parallel_chunks

            parallel = run_ready_parallel_chunks(work_item, chat_id=int(chat_id), command_id=command_id)
        except Exception:
            parallel = None
        if parallel is not None and parallel.get("ran"):
            next_chunk = claim_next_chunk(work_item)
            save_work_item(command_id, work_item)
            if next_chunk is not None:
                next_command = enqueue_command(
                    int(chat_id),
                    chunk_prompt(work_item, next_chunk),
                    source="work_item_scheduler",
                    source_ref=str(work_item.get("id") or ""),
                    command_type="followup",
                    metadata={"work_item": work_item, "work_item_chunk_id": next_chunk["id"]},
                )
                return {
                    "advanced": True,
                    "parallel": parallel,
                    "chunk_id": chunk_id,
                    "next_chunk_id": next_chunk["id"],
                    "next_command_id": int(next_command["id"]),
                    "evidence_recorded": len(evidence),
                }
            gate = evaluate_merge_gate(work_item)
            save_work_item(command_id, work_item)
            return {"advanced": False, "parallel": parallel, "chunk_id": chunk_id,
                    "merge_gate": gate, "evidence_recorded": len(evidence)}
        next_chunk = claim_next_chunk(work_item)
        if next_chunk is not None:
            save_work_item(command_id, work_item)
            next_command = enqueue_command(
                int(chat_id),
                chunk_prompt(work_item, next_chunk),
                source="work_item_scheduler",
                source_ref=str(work_item.get("id") or ""),
                command_type="followup",
                metadata={"work_item": work_item, "work_item_chunk_id": next_chunk["id"]},
            )
            return {
                "advanced": True,
                "chunk_id": chunk_id,
                "next_chunk_id": next_chunk["id"],
                "next_command_id": int(next_command["id"]),
                "evidence_recorded": len(evidence),
            }
        gate = evaluate_merge_gate(work_item)
        save_work_item(command_id, work_item)
        return {"advanced": False, "chunk_id": chunk_id, "merge_gate": gate, "evidence_recorded": len(evidence)}
    return {"advanced": False, "chunk_id": chunk_id, "state": work_item.get("state"), "evidence_recorded": 0}


def _workflow_step_outputs(run_id: int) -> list[str]:
    try:
        from distr.core.db import get_session
        from distr.core.db.workflow import AutoWorkflowStepResult

        with get_session() as db:
            rows = (
                db.query(AutoWorkflowStepResult)
                .filter(AutoWorkflowStepResult.run_id == int(run_id))
                .order_by(AutoWorkflowStepResult.created_at, AutoWorkflowStepResult.id)
                .all()
            )
            return [str(row.agent_response or "") for row in rows]
    except Exception:
        return []


def workflow_tests_run(run_id: int) -> list[str]:
    """Structured Tests run values from workflow step reports (none/n/a ignored)."""
    from distr.core.workflow.step_iteration import parse_harness_step_report

    values: list[str] = []
    for output in _workflow_step_outputs(run_id):
        parsed = parse_harness_step_report(output) or {}
        tests_run = str(parsed.get("tests_run") or "").strip()
        if tests_run and tests_run.lower() not in {"none", "n/a", "na", "-", "nil"}:
            if tests_run not in values:
                values.append(tests_run[:500])
    return values


def record_workflow_chunk_evidence(
    work_item: dict[str, Any],
    chunk: dict[str, Any],
    *,
    run_id: int,
    status: str,
) -> list[dict[str, Any]]:
    """Record passed evidence for a workflow chunk from structured step reports."""
    if str(status or "").lower() != "completed":
        return []
    claims = [str(claim).strip() for claim in (chunk.get("evidence_required") or []) if str(claim).strip()]
    if not claims:
        return []
    tests_runs = workflow_tests_run(run_id)
    if not tests_runs:
        return []
    joined = " ".join(tests_runs).lower()
    if any(token in joined for token in ("fail", "error", "broken")):
        return []
    if not any(token in joined for token in ("pass", "ok", "green", "success")):
        return []
    command = "; ".join(tests_runs)
    from distr.core.workspace_memory.state import record_evidence

    recorded: list[dict[str, Any]] = []
    for entity_type, entity_id in _evidence_targets(work_item):
        for claim in claims:
            entry = record_evidence(
                entity_type, entity_id, claim=claim, command=command, result="passed",
            )
            recorded.append({"entity_type": entity_type, "entity_id": entity_id, "claim": claim, "id": entry.get("id")})
    return recorded


def advance_work_item_after_workflow(
    run_id: int,
    *,
    status: str,
    summary: str = "",
    error: str = "",
    chat_id: int | None = None,
) -> dict[str, Any] | None:
    """Advance a queued multi-chunk WorkItem after a workflow run finishes."""
    import json

    from distr.core.db import Chat, get_session
    from distr.core.db.workflow import AutoWorkflowRun
    from distr.core.workflow.development_control import enqueue_command, list_commands_for_id

    with get_session() as db:
        run = db.get(AutoWorkflowRun, int(run_id))
        if run is None:
            return None
        run_data = {}
        try:
            run_data = json.loads(run.run_data or "{}") or {}
        except (TypeError, ValueError):
            run_data = {}
        if not isinstance(run_data, dict):
            run_data = {}
        chat_id = chat_id if chat_id is not None else (int(run.chat_id) if run.chat_id else None)
    command_id = run_data.get("work_item_command_id")
    if not str(command_id or "").isdigit():
        return None
    command_id = int(command_id)
    command = list_commands_for_id(command_id) or {}
    metadata = command.get("metadata") if isinstance(command.get("metadata"), dict) else {}
    work_item = metadata.get("work_item") if isinstance(metadata.get("work_item"), dict) else None
    if not isinstance(work_item, dict):
        return None
    chunk_id = str(run_data.get("work_item_chunk_id") or metadata.get("work_item_chunk_id") or "")
    chunk = find_chunk(work_item, chunk_id) if chunk_id else None
    if chunk is None:
        chunk = next((item for item in _chunks(work_item) if str(item.get("status") or "") in {"running", "pending"}), None)
        if chunk is None:
            return None
        chunk_id = str(chunk.get("id") or "")
    status_l = str(status or "").lower()
    passed = status_l == "completed"
    route_receipt = run_data.get("route_receipt") if isinstance(run_data.get("route_receipt"), dict) else None
    if route_receipt is None and isinstance(run_data.get("execution_route"), dict):
        route = run_data["execution_route"]
        route_receipt = {"selected": {
            key: route.get(key) for key in ("backend", "provider", "model_provider", "model") if route.get(key)
        }}
    if route_receipt:
        from distr.core.workflow.chunk_routing import record_chunk_route

        record_chunk_route(work_item, chunk_id, route_receipt)
    evidence = record_workflow_chunk_evidence(work_item, chunk, run_id=int(run_id), status=status_l)
    tests_runs = workflow_tests_run(int(run_id)) if passed else []
    verification = {
        "status": "passed" if tests_runs else "not_run",
        "checks": [{"check": value, "status": "passed"} for value in tests_runs],
    }
    record_chunk_result(
        work_item, chunk_id, passed=passed,
        summary=summary[:2000], error=error[:2000], evidence=evidence,
        verification=verification,
    )
    save_work_item(command_id, work_item)
    if chunk.get("status") != "passed" and chat_id is not None:
        repair_result = _maybe_queue_repair(work_item, chunk, chat_id=int(chat_id), command_id=command_id)
        if repair_result is not None:
            return repair_result
    if chunk.get("status") == "passed":
        parallel = None
        if chat_id is not None:
            try:
                from distr.core.workflow.chunk_worker import run_ready_parallel_chunks

                parallel = run_ready_parallel_chunks(work_item, chat_id=int(chat_id), command_id=command_id)
            except Exception:
                parallel = None
        if parallel is not None and parallel.get("ran"):
            next_chunk = claim_next_chunk(work_item)
            save_work_item(command_id, work_item)
            if next_chunk is not None:
                if chat_id is None:
                    return {"advanced": False, "parallel": parallel, "chunk_id": chunk_id,
                            "next_chunk_id": next_chunk["id"], "blocked": "no_chat_id",
                            "evidence_recorded": len(evidence)}
                next_command = enqueue_command(
                    int(chat_id),
                    chunk_prompt(work_item, next_chunk),
                    source="work_item_scheduler",
                    source_ref=str(work_item.get("id") or ""),
                    command_type="followup",
                    metadata={"work_item": work_item, "work_item_chunk_id": next_chunk["id"]},
                )
                return {"advanced": True, "parallel": parallel, "chunk_id": chunk_id,
                        "next_chunk_id": next_chunk["id"], "next_command_id": int(next_command["id"]),
                        "evidence_recorded": len(evidence)}
            gate = evaluate_merge_gate(work_item)
            save_work_item(command_id, work_item)
            return {"advanced": False, "parallel": parallel, "chunk_id": chunk_id,
                    "merge_gate": gate, "evidence_recorded": len(evidence)}
        next_chunk = claim_next_chunk(work_item)
        if next_chunk is not None:
            save_work_item(command_id, work_item)
            if chat_id is None:
                return {"advanced": False, "chunk_id": chunk_id, "next_chunk_id": next_chunk["id"],
                        "blocked": "no_chat_id", "evidence_recorded": len(evidence)}
            next_command = enqueue_command(
                int(chat_id),
                chunk_prompt(work_item, next_chunk),
                source="work_item_scheduler",
                source_ref=str(work_item.get("id") or ""),
                command_type="followup",
                metadata={"work_item": work_item, "work_item_chunk_id": next_chunk["id"]},
            )
            return {
                "advanced": True,
                "chunk_id": chunk_id,
                "next_chunk_id": next_chunk["id"],
                "next_command_id": int(next_command["id"]),
                "evidence_recorded": len(evidence),
            }
        gate = evaluate_merge_gate(work_item)
        save_work_item(command_id, work_item)
        return {"advanced": False, "chunk_id": chunk_id, "merge_gate": gate, "evidence_recorded": len(evidence)}
    return {"advanced": False, "chunk_id": chunk_id, "state": work_item.get("state"), "evidence_recorded": 0}


def _work_item_progress_score(item: dict[str, Any]) -> int:
    chunks = _chunks(item)
    score = sum(
        3 if str(chunk.get("status") or "") in {"passed", "skipped"} else
        2 if str(chunk.get("status") or "") in {"failed", "blocked"} else
        1 if str(chunk.get("status") or "") == "running" else 0
        for chunk in chunks
    )
    state = str(item.get("state") or "").lower()
    if state in {"done", "completed"}:
        score += 100
    elif state == "waiting_evidence":
        score += 50
    return score


def list_thread_work_items(chat_id: int, *, limit: int = 6) -> list[dict[str, Any]]:
    """Latest compiled WorkItems (with chunks/statuses) attached to a Development thread."""
    try:
        from distr.core.workflow.development_control import list_commands

        commands = list_commands(int(chat_id), include_terminal=True, limit=200)
    except Exception:
        return []
    from distr.core.workflow.altitude import normalize_work_item

    chosen: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for command in commands:
        metadata = command.get("metadata") if isinstance(command.get("metadata"), dict) else {}
        item = metadata.get("work_item") if isinstance(metadata.get("work_item"), dict) else None
        if not isinstance(item, dict) or not item.get("id"):
            continue
        item_id = str(item["id"])
        if item_id not in order:
            order.append(item_id)
        previous = chosen.get(item_id)
        if previous is None or _work_item_progress_score(item) >= _work_item_progress_score(previous):
            enriched = normalize_work_item(item)
            enriched["command_id"] = command.get("id")
            enriched["command_status"] = command.get("status")
            chosen[item_id] = enriched
    return [chosen[item_id] for item_id in reversed(order)][:max(1, int(limit))]
