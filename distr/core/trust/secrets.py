"""Capability-scoped secret broker for tool integrations."""
from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Any, Callable

from .capabilities import CapabilityDenied, require_capability
from .context import get_current_capability_token


def get_secret(
    secret_ref: str,
    *,
    token: Any = None,
    loader: Callable[[str], Any] | None = None,
    approved: bool = False,
    entry_point: str = "trust.secrets.get_secret",
) -> Any:
    """Return one declared secret after checking the capability token.

    ``loader`` fetches the actual value from the secret store; by default the
    process environment is used. The secret value is never included in errors.
    """
    ref = str(secret_ref or "").strip()
    if not ref:
        raise CapabilityDenied("secret", ["A secret_ref is required."])
    active = token if token is not None else get_current_capability_token()
    require_capability(active, "secret", secret_ref=ref, approved=approved)
    try:
        from distr.core.workflow.queue_metrics import record_event

        record_event(
            "trust_secret_accessed",
            secret_ref=ref,
            token_id=str(getattr(active, "token_id", "") or ""),
            contract_id=str(getattr(active, "contract_id", "") or ""),
            entry_point=entry_point,
        )
    except Exception:
        pass
    if loader is not None:
        return loader(ref)
    return os.environ.get(ref)


def secret_available(secret_ref: str, *, token: Any = None, approved: bool = False) -> bool:
    """Check secret capability without reading the secret value."""
    active = token if token is not None else get_current_capability_token()
    require_capability(active, "secret", secret_ref=str(secret_ref or "").strip(), approved=approved)
    return True


@dataclass
class SecretLease:
    """Short-lived, revocable access to one declared secret value."""
    secret_ref: str
    value: Any
    issued_at: float
    expires_at: float
    revoked: bool = False

    def get(self, *, now: float | None = None) -> Any:
        moment = time.monotonic() if now is None else float(now)
        if self.revoked:
            raise CapabilityDenied("secret", [f"Secret lease revoked: {self.secret_ref}"])
        if moment >= self.expires_at:
            self.revoked = True
            raise CapabilityDenied("secret", [f"Secret lease expired: {self.secret_ref}"])
        return self.value

    def revoke(self) -> None:
        self.revoked = True
        self.value = None


def issue_secret_lease(
    secret_ref: str,
    *,
    token: Any = None,
    ttl_seconds: float = 300.0,
    loader: Callable[[str], Any] | None = None,
    approved: bool = False,
    clock: Callable[[], float] | None = None,
) -> SecretLease:
    """Broker a short-lived secret lease; the value is never logged."""
    ref = str(secret_ref or "").strip()
    if not ref:
        raise CapabilityDenied("secret", ["A secret_ref is required."])
    value = get_secret(ref, token=token, loader=loader, approved=approved, entry_point="trust.secrets.issue_secret_lease")
    now = (clock or time.monotonic)()
    lease = SecretLease(
        secret_ref=ref, value=value, issued_at=float(now),
        expires_at=float(now) + max(0.0, float(ttl_seconds)),
    )
    try:
        from distr.core.workflow.queue_metrics import record_event

        record_event(
            "trust_secret_lease_issued",
            secret_ref=ref,
            ttl_seconds=lease.expires_at - lease.issued_at,
            token_id=str(getattr(token, "token_id", "") or ""),
        )
    except Exception:
        pass
    return lease
