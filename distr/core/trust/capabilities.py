"""Capability tokens and tool-boundary checks for TrustContracts."""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any


class CapabilityDenied(RuntimeError):
    """The granted capability token does not allow the requested action."""

    def __init__(self, action: str, reasons: list[str] | None = None, *, token: "CapabilityToken | None" = None):
        self.action = action
        self.reasons = list(reasons or ["Capability denied."])
        self.token = token
        super().__init__(f"Capability denied for {action}: {'; '.join(self.reasons)}")


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class CapabilityToken:
    token_id: str
    contract_id: str
    work_item_id: str
    project_id: int | None
    read_only: bool
    actions: tuple[str, ...] = field(default_factory=tuple)
    allowed_read_paths: tuple[str, ...] = field(default_factory=tuple)
    allowed_write_paths: tuple[str, ...] = field(default_factory=tuple)
    allowed_commands: tuple[str, ...] = field(default_factory=tuple)
    forbidden_actions: tuple[str, ...] = field(default_factory=tuple)
    network_policy: str = "deny"
    allowed_hosts: tuple[str, ...] = field(default_factory=tuple)
    secret_refs: tuple[str, ...] = field(default_factory=tuple)
    risk: str = "low"
    goal: str = ""
    issued_at: str = field(default_factory=_now_iso)
    shadow_denied: bool = False

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["actions"] = list(self.actions)
        payload["allowed_read_paths"] = list(self.allowed_read_paths)
        payload["allowed_write_paths"] = list(self.allowed_write_paths)
        payload["allowed_commands"] = list(self.allowed_commands)
        payload["forbidden_actions"] = list(self.forbidden_actions)
        payload["allowed_hosts"] = list(self.allowed_hosts)
        payload["secret_refs"] = list(self.secret_refs)
        return payload

    def as_contract(self) -> dict[str, Any]:
        return {
            "schema": 1,
            "id": self.contract_id,
            "work_item_id": self.work_item_id or None,
            "project_id": self.project_id,
            "goal": self.goal,
            "risk": self.risk,
            "read_only": self.read_only,
            "allowed_read_paths": list(self.allowed_read_paths),
            "allowed_write_paths": list(self.allowed_write_paths),
            "allowed_commands": list(self.allowed_commands),
            "forbidden_actions": list(self.forbidden_actions),
            "network_policy": self.network_policy,
            "allowed_hosts": list(self.allowed_hosts),
            "secret_refs": list(self.secret_refs),
        }


def issue_capability_token(
    contract: dict[str, Any],
    policy_decision: dict[str, Any] | None = None,
    *,
    shadow_denied: bool = False,
) -> CapabilityToken:
    """Create an immutable capability token from a contract and policy decision."""
    capabilities = tuple(
        str(action)
        for action in ((policy_decision or {}).get("capabilities") or [])
        if str(action)
    )
    base = {
        "contract_id": str(contract.get("id") or ""),
        "work_item_id": str(contract.get("work_item_id") or ""),
        "project_id": contract.get("project_id"),
        "read_only": bool(contract.get("read_only")),
        "actions": list(capabilities),
        "allowed_write_paths": list(contract.get("allowed_write_paths") or []),
        "network_policy": str(contract.get("network_policy") or "deny"),
        "issued_at": _now_iso(),
    }
    token_id = "cap-" + hashlib.sha256(json.dumps(base, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:24]
    return CapabilityToken(
        token_id=token_id,
        contract_id=base["contract_id"],
        work_item_id=base["work_item_id"],
        project_id=base["project_id"],
        read_only=base["read_only"],
        actions=capabilities,
        allowed_read_paths=tuple(str(x) for x in (contract.get("allowed_read_paths") or [])),
        allowed_write_paths=tuple(str(x) for x in (contract.get("allowed_write_paths") or [])),
        allowed_commands=tuple(str(x) for x in (contract.get("allowed_commands") or [])),
        forbidden_actions=tuple(str(x) for x in (contract.get("forbidden_actions") or [])),
        network_policy=base["network_policy"],
        allowed_hosts=tuple(str(x) for x in (contract.get("allowed_hosts") or [])),
        secret_refs=tuple(str(x) for x in (contract.get("secret_refs") or [])),
        risk=str(contract.get("risk") or "low"),
        goal=str(contract.get("goal") or ""),
        issued_at=base["issued_at"],
        shadow_denied=bool(shadow_denied),
    )


def _coerce_token(token: Any) -> CapabilityToken | None:
    if isinstance(token, CapabilityToken):
        return token
    if isinstance(token, dict):
        try:
            fields = {key: token.get(key) for key in CapabilityToken.__dataclass_fields__}
            fields["actions"] = tuple(token.get("actions") or ())
            fields["allowed_read_paths"] = tuple(token.get("allowed_read_paths") or ())
            fields["allowed_write_paths"] = tuple(token.get("allowed_write_paths") or ())
            fields["allowed_commands"] = tuple(token.get("allowed_commands") or ())
            fields["forbidden_actions"] = tuple(token.get("forbidden_actions") or ())
            fields["allowed_hosts"] = tuple(token.get("allowed_hosts") or ())
            fields["secret_refs"] = tuple(token.get("secret_refs") or ())
            return CapabilityToken(**fields)
        except TypeError:
            return None
    return None


def check_capability(
    token: Any,
    action: str,
    *,
    path: Any = None,
    command: str | None = None,
    network_host: str | None = None,
    secret_ref: str | None = None,
    approved: bool = False,
    project_root: Any = None,
) -> tuple[bool, list[str]]:
    """Return (allowed, reasons) for one tool action under a capability token."""
    from .policy import evaluate_policy

    resolved = _coerce_token(token)
    if resolved is None:
        return False, ["A valid capability token is required."]
    if resolved.shadow_denied:
        return True, []
    action_key = str(action or "").strip().lower()
    result = evaluate_policy(
        resolved.as_contract(),
        action=action_key,
        requested_path=path,
        command=command,
        network_host=network_host,
        secret_ref=secret_ref,
        approved=approved,
        project_root=project_root,
    )
    if not result.get("allowed"):
        return False, list(result.get("reasons") or [])
    if action_key in {"read", "write", "delete", "command", "network", "secret", "deploy", "production_mutation"}:
        if action_key != "read" and action_key not in resolved.actions:
            return False, [f"Capability token does not grant {action_key}."]
    return True, []


def require_capability(token: Any, action: str, **kwargs: Any) -> bool:
    """Raise CapabilityDenied unless the token allows the requested tool action."""
    resolved = _coerce_token(token)
    allowed, reasons = check_capability(token, action, **kwargs)
    if not allowed:
        raise CapabilityDenied(action, reasons, token=resolved)
    return True
