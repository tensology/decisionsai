"""Deterministic policy decisions for TrustContracts."""
from __future__ import annotations

import fnmatch
import re
from typing import Any

from .contract import normalize_path, path_allowed, validate_trust_contract

_MUTATING_COMMAND_RE = re.compile(
    r"(?i)(?:^|[;&|]\s*|\bsudo\s+)(?:rm|rmdir|mv|cp|touch|mkdir|chmod|chown|tee|truncate|dd|"
    r"apply|patch|sed\s+-i|perl\s+-pi|pip\s+install|npm\s+(?:install|i|add|update)|"
    r"yarn\s+add|pnpm\s+add|git\s+(?:apply|commit|reset|checkout|switch|merge|rebase|am|cherry-pick|clean))\b"
)
_REDIRECT_RE = re.compile(r"(?:^|[^>])>>?(?!&)")
_PROD_MUTATION_RE = re.compile(
    r"(?i)\b(?:deploy|production|prod\b|rotate\s+(?:secrets?|keys?|credentials?)|drop\s+table|"
    r"delete\s+production|send\s+(?:client|customer)|publish)\b"
)


def decision(action: str, *, reasons: list[str] | None = None, capabilities: list[str] | None = None) -> dict[str, Any]:
    return {
        "action": action,
        "allowed": action == "allow",
        "reasons": list(reasons or []),
        "capabilities": list(capabilities or []),
    }


def _capabilities(contract: dict[str, Any]) -> list[str]:
    forbidden = set(str(x).lower() for x in (contract.get("forbidden_actions") or []))
    caps = ["read", "command"]
    if not contract.get("read_only"):
        caps.extend(["write", "delete"])
    if contract.get("read_only"):
        if "external_send" not in forbidden:
            caps.append("external_send")
    if contract.get("network_policy") != "deny":
        caps.append("network")
    if contract.get("secret_refs"):
        caps.append("secret")
    if not contract.get("read_only") and "deploy" not in forbidden:
        caps.append("deploy")
    return [cap for cap in caps if cap not in forbidden or cap == "read"]


def _command_allowed(contract: dict[str, Any], command: str) -> tuple[bool, str]:
    text = str(command or "").strip()
    if not text:
        return False, "Command is required."
    forbidden = [str(x) for x in (contract.get("forbidden_commands") or []) if str(x).strip()]
    for pattern in forbidden:
        if fnmatch.fnmatch(text.lower(), pattern.lower()) or pattern.lower() in text.lower():
            return False, f"Command is forbidden by the contract: {pattern}"
    if contract.get("read_only") and (_MUTATING_COMMAND_RE.search(text) or _REDIRECT_RE.search(text)):
        return False, "A read-only trust contract cannot run a mutating shell command."
    allowed = [str(x) for x in (contract.get("allowed_commands") or ["*"]) if str(x).strip()]
    if allowed and "*" not in allowed:
        if not any(fnmatch.fnmatch(text.lower(), pattern.lower()) or text.lower().startswith(pattern.lower()) for pattern in allowed):
            return False, "Command is not in the contract's allowed_commands."
    return True, ""


def evaluate_policy(
    contract: Any,
    *,
    action: str = "start",
    requested_path: Any = None,
    command: str | None = None,
    network_host: str | None = None,
    secret_ref: str | None = None,
    approved: bool = False,
    project_root: Any = None,
) -> dict[str, Any]:
    """Return allow/require_approval/deny for one requested action."""
    errors = validate_trust_contract(contract)
    if errors:
        return decision("deny", reasons=errors)
    action_key = str(action or "start").strip().lower()
    contract = contract if isinstance(contract, dict) else {}
    read_only = bool(contract.get("read_only"))
    forbidden = {str(x).strip().lower() for x in (contract.get("forbidden_actions") or [])}
    caps = _capabilities(contract)

    if action_key in {"start", "start_turn", "start_work_item", "start_chunk", "start_workflow", "record_chunk_result", "complete_chunk", "merge_chunks"}:
        if action_key in forbidden:
            return decision("deny", reasons=[f"Action {action_key} is forbidden by the contract."])
        return decision("allow", capabilities=caps)

    if action_key in {"read", "write", "delete"}:
        if action_key == "write" and read_only:
            return decision("deny", reasons=["A read-only trust contract cannot write files."])
        if action_key == "delete" and read_only:
            return decision("deny", reasons=["A read-only trust contract cannot delete files."])
        if action_key in forbidden:
            return decision("deny", reasons=[f"Action {action_key} is forbidden by the contract."])
        if requested_path in (None, ""):
            return decision("deny", reasons=[f"A path is required for the {action_key} capability check."])
        try:
            normalize_path(requested_path, project_root=project_root)
        except ValueError as exc:
            return decision("deny", reasons=[str(exc)])
        allowed = contract.get("allowed_read_paths") if action_key == "read" else contract.get("allowed_write_paths")
        if not path_allowed(allowed or [], requested_path, project_root=project_root):
            return decision("deny", reasons=[f"Path is outside the contract's allowed {action_key} paths: {requested_path}"])
        return decision("allow", capabilities=caps)

    if action_key == "command":
        if "command" in forbidden:
            return decision("deny", reasons=["Command execution is forbidden by the contract."])
        ok, reason = _command_allowed(contract, command or "")
        if not ok:
            return decision("deny", reasons=[reason])
        return decision("allow", capabilities=caps)

    if action_key == "network":
        if "network" in forbidden or contract.get("network_policy") == "deny":
            return decision("deny", reasons=["Network access is denied by the contract."])
        if contract.get("network_policy") == "allowlist":
            hosts = [str(host).lower() for host in (contract.get("allowed_hosts") or []) if str(host).strip()]
            host = str(network_host or "").lower().split(":", 1)[0]
            if not host or not any(fnmatch.fnmatch(host, pattern) for pattern in hosts):
                return decision("deny", reasons=[f"Network host is not allowlisted: {network_host or '(none)'}"])
        return decision("allow", capabilities=caps)

    if action_key == "secret":
        declared = {str(ref) for ref in (contract.get("secret_refs") or [])}
        if not secret_ref or secret_ref not in declared:
            return decision("deny", reasons=[f"Secret is not declared by the contract: {secret_ref or '(none)'}"])
        if not approved and contract.get("risk") in {"high", "critical"}:
            return decision("require_approval", reasons=["High-risk secret access requires approval."], capabilities=caps)
        return decision("allow", capabilities=caps)

    if action_key in {"deploy", "production_mutation"}:
        if action_key in forbidden or ("deploy" in forbidden and action_key == "deploy"):
            return decision("deny", reasons=[f"Action {action_key} is forbidden by the contract."])
        if read_only:
            return decision("deny", reasons=[f"A read-only trust contract cannot {action_key}."])
        if not approved and (contract.get("risk") in {"high", "critical"} or _PROD_MUTATION_RE.search(str(contract.get("goal") or ""))):
            return decision("require_approval", reasons=["Production mutation requires explicit approval."], capabilities=caps)
        return decision("allow", capabilities=caps)

    if action_key == "external_send":
        if "external_send" in forbidden:
            return decision("deny", reasons=["External sending is forbidden by the contract."])
        if not approved:
            return decision("require_approval", reasons=["Sending externally requires explicit approval."], capabilities=caps)
        return decision("allow", capabilities=caps)

    return decision("deny", reasons=[f"Unknown trust action: {action_key}"])
