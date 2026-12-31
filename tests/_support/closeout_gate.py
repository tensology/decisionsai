"""Proof-Carrying Ticket Closeout Gate.

Enforces that no ticket or work item can transition to "Done" on bare prose:
every closeout claim must be backed by a verified Proof Bundle checker, and
unproven claims fail closed and render visibly as UNPROVEN.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from distr.core.trust.proof import (
    build_proof_bundle,
    proof_coverage,
    render_completion_text,
    verify_proof_bundle,
)


def evaluate_ticket_closeout(
    *,
    ticket_id: int | str,
    summary: str,
    root: str | Path,
    claims: list[dict[str, Any]],
    execute: bool = True,
) -> dict[str, Any]:
    """Build and verify a Proof Bundle for ticket closeout. Fails closed on missing/unproven claims."""
    base = Path(root).expanduser().resolve()
    if not claims:
        return {
            "allowed": False,
            "ticket_id": ticket_id,
            "reason": "no_claims_provided",
            "coverage": 0.0,
            "verified_count": 0,
            "unproven_count": 1,
            "rendered_text": f"[UNPROVEN] Ticket #{ticket_id}: {summary} (no verifiable evidence attached)",
            "bundle_hash": None,
        }

    bundle = build_proof_bundle(
        f"ticket-{ticket_id}",
        claims,
        root=base,
        work_item_id=str(ticket_id),
        register=False,
    )
    verdict = verify_proof_bundle(bundle, execute=execute)
    rendered = render_completion_text(verdict)
    claim_results = verdict.get("claims") or []
    verified_count = sum(1 for c in claim_results if c.get("verified"))
    unproven_count = sum(1 for c in claim_results if not c.get("verified"))
    cov = round(verified_count / max(1, len(claim_results)), 4)
    allowed = bool(verdict.get("ok")) and unproven_count == 0

    return {
        "allowed": allowed,
        "ticket_id": ticket_id,
        "reason": "verified" if allowed else "unproven_claims",
        "coverage": cov,
        "verified_count": verified_count,
        "unproven_count": unproven_count,
        "rendered_text": rendered,
        "bundle_hash": bundle.get("bundle_sha256") or bundle.get("checksum"),
        "verdict": verdict,
    }
