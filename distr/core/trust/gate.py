"""Single Execution Gate for all Development work."""
from __future__ import annotations

import logging
import os
from typing import Any

from .capabilities import issue_capability_token
from .contract import VALID_MODES, compile_trust_contract, validate_trust_contract
from .policy import evaluate_policy

logger = logging.getLogger(__name__)


class PolicyDenied(RuntimeError):
    """The Execution Gate refused an action in enforce mode."""

    def __init__(self, action: str, reasons: list[str] | None = None, *, decision: dict[str, Any] | None = None,
                 entry_point: str = "", contract_id: str = ""):
        self.action = action
        self.reasons = list(reasons or ["The Execution Gate refused this action."])
        self.decision = dict(decision or {"action": "deny", "allowed": False, "reasons": self.reasons})
        self.entry_point = entry_point
        self.contract_id = contract_id
        super().__init__(
            f"Execution Gate denied {action}"
            + (f" at {entry_point}" if entry_point else "")
            + f": {'; '.join(self.reasons)}"
        )


def normalize_trust_kernel_mode(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text in {"1", "true", "yes", "on", "enforce", "enforced"}:
        return "enforce"
    if text in {"0", "false", "no", "off", "disabled", "disable"}:
        return "off"
    if text in VALID_MODES:
        return text
    return "off"


def trust_kernel_mode() -> str:
    env = os.environ.get("DECISIONS_TRUST_KERNEL", "").strip()
    if env:
        return normalize_trust_kernel_mode(env)
    try:
        from distr.core.settings import load_settings_from_db

        configured = (load_settings_from_db() or {}).get("trust_kernel_mode")
        if configured is not None:
            return normalize_trust_kernel_mode(configured)
    except Exception:
        pass
    return "off"


def _record_gate_event(*, mode: str, entry_point: str, action: str, contract_id: str,
                       work_item_id: str, decision: dict[str, Any], would_deny: bool,
                       shadow_denied: bool, blocked: bool) -> None:
    try:
        from distr.core.workflow.queue_metrics import record_event

        record_event(
            "trust_gate_evaluated",
            mode=mode,
            entry_point=entry_point,
            action=action,
            contract_id=contract_id,
            work_item_id=work_item_id,
            decision=decision.get("action"),
            reasons=list(decision.get("reasons") or []),
            would_deny=bool(would_deny),
            shadow_denied=bool(shadow_denied),
            blocked=bool(blocked),
        )
    except Exception:
        pass


def authorize_execution(
    contract: Any,
    *,
    action: str = "start",
    entry_point: str = "",
    mode: str | None = None,
    requested_path: Any = None,
    command: str | None = None,
    network_host: str | None = None,
    secret_ref: str | None = None,
    approved: bool = False,
    project_root: Any = None,
) -> dict[str, Any]:
    """Evaluate policy and issue a capability token, honouring off/shadow/enforce."""
    resolved_mode = normalize_trust_kernel_mode(mode) if mode is not None else trust_kernel_mode()
    decision = evaluate_policy(
        contract,
        action=action,
        requested_path=requested_path,
        command=command,
        network_host=network_host,
        secret_ref=secret_ref,
        approved=approved,
        project_root=project_root,
    )
    contract_id = str(contract.get("id") or "") if isinstance(contract, dict) else ""
    work_item_id = str(contract.get("work_item_id") or "") if isinstance(contract, dict) else ""
    denied = decision.get("action") == "deny" or not decision.get("allowed")
    would_deny = denied
    shadow_denied = False
    allowed = not denied
    if resolved_mode == "off":
        allowed = True
        token = issue_capability_token(contract, decision) if isinstance(contract, dict) and not validate_trust_contract(contract) else None
    elif resolved_mode == "shadow":
        allowed = True  # shadow records but never blocks
        shadow_denied = denied
        token = issue_capability_token(contract, decision, shadow_denied=shadow_denied) if isinstance(contract, dict) and not validate_trust_contract(contract) else None
    else:
        token = issue_capability_token(contract, decision) if allowed else None
    if resolved_mode != "off":
        _record_gate_event(
            mode=resolved_mode,
            entry_point=entry_point,
            action=action,
            contract_id=contract_id,
            work_item_id=work_item_id,
            decision=decision,
            would_deny=would_deny,
            shadow_denied=shadow_denied,
            blocked=bool(denied and resolved_mode == "enforce"),
        )
    return {
        "mode": resolved_mode,
        "action": action,
        "allowed": bool(allowed),
        "would_deny": bool(would_deny),
        "shadow_denied": bool(shadow_denied),
        "decision": decision,
        "token": token,
        "contract_id": contract_id,
        "work_item_id": work_item_id,
        "entry_point": entry_point,
    }


def require_execution_gate(contract: Any, **kwargs: Any) -> dict[str, Any]:
    """Return the gate result or raise PolicyDenied in enforce mode."""
    result = authorize_execution(contract, **kwargs)
    if not result["allowed"]:
        raise PolicyDenied(
            str(kwargs.get("action") or "start"),
            list((result.get("decision") or {}).get("reasons") or []),
            decision=result.get("decision"),
            entry_point=str(kwargs.get("entry_point") or ""),
            contract_id=str(result.get("contract_id") or ""),
        )
    return result


def require_work_item_gate(work_item: Any, *, action: str = "start_work_item", entry_point: str = "", **kwargs: Any) -> dict[str, Any]:
    """Gate a WorkItem using its embedded TrustContract (uncontracted work fails closed)."""
    contract = work_item.get("trust_contract") if isinstance(work_item, dict) else None
    if not isinstance(contract, dict) and contract is not None:
        contract = None
    return require_execution_gate(contract, action=action, entry_point=entry_point, **kwargs)


def execution_gate_health() -> dict[str, Any]:
    """Small diagnostics view used by settings/health checks."""
    return {
        "mode": trust_kernel_mode(),
        "env_override": os.environ.get("DECISIONS_TRUST_KERNEL", ""),
        "contract_schema": 1,
        "actions": ["start", "read", "write", "delete", "command", "network", "secret", "deploy", "external_send"],
    }


def enforce_design_gate(
    changed_text: str,
    design_md_path: str = "design/DESIGN.md",
    *,
    project_root: Any = None,
    changed_path: str = "changed-ui",
    work_item_id: str = "",
) -> dict[str, Any]:
    """UI completion gate: block completion when a change invents tokens outside DESIGN.md.

    Findings come from the DESIGN.md lint (contrast, schema, references), the studio
    contract check and the off-contract colour check. A blocked result raises PolicyDenied
    with reasons that cite the lint codes; the gate evidence item is attached to the receipt.
    """
    from distr.core.design.gate import evaluate_design_gate

    result = evaluate_design_gate(
        changed_text,
        design_md_path,
        project_root=project_root,
        changed_path=changed_path,
        work_item_id=work_item_id,
    )
    if not result["ok"]:
        raise PolicyDenied(
            "design_gate",
            result["reasons"],
            decision={"action": "deny", "allowed": False, "reasons": result["reasons"],
                      "findings": [f for f in result["findings"] if f.get("severity") == "error"][:10]},
            entry_point="design_gate",
            contract_id=str(result.get("receipt_id") or ""),
        )
    return result
