"""Signed Capability Leases (Stage W3).

Zero-popup autonomy inside the lease; fail-closed cryptographic approval outside it.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from typing import Any, Iterable

READ_ONLY_CAPABILITIES = frozenset({"read_repo", "run_tests", "create_reply_draft"})
IMPLEMENTATION_CAPABILITIES = frozenset({"read_repo", "write_worktree", "run_tests", "create_reply_draft"})
EXTERNAL_GATED_CAPABILITIES = frozenset({"send_external", "deploy_prod", "access_credentials"})


def _lease_secret(explicit: str | None = None) -> bytes:
    raw = explicit or os.environ.get("DECISIONS_LEASE_SECRET") or "decisionsai-local-lease-key"
    return raw.encode("utf-8")


def _sign(body: dict[str, Any], secret: bytes) -> str:
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hmac.new(secret, canonical, hashlib.sha256).hexdigest()


def issue_lease(
    work_item_id: str,
    *,
    read_only: bool = False,
    capabilities: Iterable[str] | None = None,
    max_usd: float = 0.50,
    ttl_s: float = 3600.0,
    now_ts: float | None = None,
    secret: str | None = None,
) -> dict[str, Any]:
    """Issue an HMAC-sealed CapabilityLease for a work item."""
    now = float(now_ts if now_ts is not None else time.time())
    caps = sorted(
        set(capabilities)
        if capabilities is not None
        else (READ_ONLY_CAPABILITIES if read_only else IMPLEMENTATION_CAPABILITIES)
    )
    body = {
        "work_item_id": str(work_item_id),
        "read_only": bool(read_only),
        "capabilities": caps,
        "max_usd": round(float(max_usd), 4),
        "issued_at": round(now, 3),
        "expires_at": round(now + max(1.0, float(ttl_s)), 3),
    }
    return {**body, "signature": _sign(body, _lease_secret(secret))}


def authorize_capability(
    lease: dict[str, Any],
    capability: str,
    *,
    spent_usd: float = 0.0,
    now_ts: float | None = None,
    secret: str | None = None,
) -> dict[str, Any]:
    """Verify lease signature, expiry, spend cap, and capability membership."""
    now = float(now_ts if now_ts is not None else time.time())
    sig = str(lease.get("signature") or "")
    body = {k: v for k, v in lease.items() if k != "signature"}
    expected = _sign(body, _lease_secret(secret))
    if not sig or not hmac.compare_digest(sig, expected):
        return {"allowed": False, "requires_approval": True, "reason": "lease_tampered"}

    if now > float(body.get("expires_at") or 0.0):
        return {"allowed": False, "requires_approval": True, "reason": "lease_expired"}

    if float(spent_usd) > float(body.get("max_usd") or 0.0):
        return {"allowed": False, "requires_approval": True, "reason": "budget_exceeded"}

    cap = str(capability or "").strip()
    if cap not in set(body.get("capabilities") or ()):
        return {
            "allowed": False,
            "requires_approval": True,
            "reason": f"outside_lease:{cap}",
            "message": f"Action {cap!r} is outside the active capability lease and requires explicit owner approval.",
        }

    return {"allowed": True, "requires_approval": False, "reason": "in_lease"}
