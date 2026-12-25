"""Per-project Trust policy packs (path/command/network/secret constraints)."""
from __future__ import annotations

import copy
import json
import threading
from pathlib import Path
from typing import Any

from .contract import normalize_path, path_allowed


def policy_dir() -> Path:
    from .receipts import trust_root

    return trust_root() / "policies"


def project_policy_path(project_id: int | str) -> Path:
    return policy_dir() / f"project-{int(project_id)}.json"


def _clean_list(value: Any) -> list[str]:
    raw = value if isinstance(value, (list, tuple, set)) else []
    out: list[str] = []
    for item in raw:
        text = str(item or "").strip()
        if text and text not in out:
            out.append(text)
    return out


def normalize_policy(raw: Any) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    network = str(raw.get("network_policy") or "").strip().lower()
    if network not in {"", "deny", "allowlist", "allow"}:
        network = ""
    thresholds = raw.get("risk_thresholds") if isinstance(raw.get("risk_thresholds"), dict) else {}
    return {
        "schema": 1,
        "project_id": raw.get("project_id"),
        "allowed_read_paths": _clean_list(raw.get("allowed_read_paths")),
        "allowed_write_paths": _clean_list(raw.get("allowed_write_paths")),
        "forbidden_actions": _clean_list(raw.get("forbidden_actions")),
        "allowed_commands": _clean_list(raw.get("allowed_commands")),
        "forbidden_commands": _clean_list(raw.get("forbidden_commands")),
        "network_policy": network,
        "allowed_hosts": _clean_list(raw.get("allowed_hosts")),
        "secret_refs": _clean_list(raw.get("secret_refs")),
        "require_container": bool(raw.get("require_container", False)),
        "risk_thresholds": dict(thresholds),
    }


_policy_cache_lock = threading.RLock()
_policy_cache: dict[tuple, dict[str, Any]] = {}
_policy_cache_hits = 0
_policy_cache_loads = 0


def cache_stats() -> dict[str, int]:
    with _policy_cache_lock:
        return {
            "hits": _policy_cache_hits,
            "loads": _policy_cache_loads,
            "entries": len(_policy_cache),
        }


def invalidate_project_policy_cache(project_id: int | str | None = None) -> None:
    global _policy_cache
    with _policy_cache_lock:
        if project_id in (None, ""):
            _policy_cache = {}
            return
        prefix = str(project_policy_path(project_id))
        for key in list(_policy_cache):
            if key and key[0] == prefix:
                _policy_cache.pop(key, None)


def _policy_file_signature(path: Path) -> tuple:
    try:
        stat = path.stat()
        return (str(path), stat.st_mtime_ns, stat.st_size)
    except OSError:
        return (str(path), 0, 0)


def load_project_policy(project_id: int | str | None) -> dict[str, Any]:
    global _policy_cache_hits, _policy_cache_loads
    if project_id in (None, ""):
        return normalize_policy({})
    path = project_policy_path(project_id)
    if not path.is_file():
        return normalize_policy({})
    key = _policy_file_signature(path)
    with _policy_cache_lock:
        cached = _policy_cache.get(key)
        if cached is not None:
            _policy_cache_hits += 1
            return copy.deepcopy(cached)
    try:
        loaded = normalize_policy(json.loads(path.read_text(encoding="utf-8")))
    except Exception:
        return normalize_policy({})
    with _policy_cache_lock:
        _policy_cache_loads += 1
        _policy_cache[key] = copy.deepcopy(loaded)
    return copy.deepcopy(loaded)


def save_project_policy(project_id: int | str, policy: dict[str, Any]) -> dict[str, Any]:
    normalized = normalize_policy({**policy, "project_id": int(project_id)})
    for field in ("allowed_read_paths", "allowed_write_paths"):
        normalized[field] = [normalize_path(path) for path in normalized[field]]
    path = project_policy_path(project_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(normalized, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    invalidate_project_policy_cache(project_id)
    return normalized


def _intersect_paths(contract_paths: list[str], policy_paths: list[str]) -> list[str]:
    if not policy_paths:
        return list(contract_paths)
    if not contract_paths:
        return list(policy_paths)
    result: list[str] = []
    for current in contract_paths:
        for policy in policy_paths:
            if current == ".":
                chosen = policy
            elif policy == ".":
                chosen = current
            elif current == policy or current.startswith(policy.rstrip("/") + "/"):
                chosen = current
            elif policy.startswith(current.rstrip("/") + "/"):
                chosen = policy
            else:
                continue
            if chosen not in result:
                result.append(chosen)
    return result


def apply_project_policy(contract: dict[str, Any], project_id: int | str | None = None) -> dict[str, Any]:
    """Apply a project's policy pack by narrowing an existing contract in place."""
    if not isinstance(contract, dict):
        return contract
    pid = project_id if project_id is not None else contract.get("project_id")
    policy = load_project_policy(pid)
    if not any(policy.get(field) for field in (
        "allowed_read_paths", "allowed_write_paths", "forbidden_actions",
        "allowed_commands", "forbidden_commands", "allowed_hosts", "secret_refs",
    )) and not policy.get("require_container") and not policy.get("network_policy"):
        return contract
    if policy.get("allowed_read_paths"):
        contract["allowed_read_paths"] = _intersect_paths(
            list(contract.get("allowed_read_paths") or ["."]), policy["allowed_read_paths"]
        )
    if not contract.get("read_only") and policy.get("allowed_write_paths"):
        contract["allowed_write_paths"] = _intersect_paths(
            list(contract.get("allowed_write_paths") or ["."]), policy["allowed_write_paths"]
        )
    forbidden = list(contract.get("forbidden_actions") or [])
    for action in policy.get("forbidden_actions") or []:
        if action not in forbidden:
            forbidden.append(action)
    contract["forbidden_actions"] = forbidden
    if policy.get("forbidden_commands"):
        existing_commands = [str(x) for x in (contract.get("forbidden_commands") or [])]
        for command in policy["forbidden_commands"]:
            if command not in existing_commands:
                existing_commands.append(command)
        contract["forbidden_commands"] = existing_commands
    if policy.get("allowed_commands"):
        contract_allowed = [str(x) for x in (contract.get("allowed_commands") or ["*"])]
        if "*" in contract_allowed:
            contract["allowed_commands"] = list(policy["allowed_commands"])
        else:
            contract["allowed_commands"] = [cmd for cmd in contract_allowed if cmd in policy["allowed_commands"]]
    if policy.get("network_policy"):
        current_network = str(contract.get("network_policy") or "deny")
        if policy["network_policy"] == "deny":
            contract["network_policy"] = "deny"
        elif current_network == "deny":
            contract["network_policy"] = policy["network_policy"]
        else:
            contract["network_policy"] = policy["network_policy"]
    if policy.get("allowed_hosts"):
        current_hosts = [str(x) for x in (contract.get("allowed_hosts") or [])]
        if not current_hosts:
            contract["allowed_hosts"] = list(policy["allowed_hosts"])
        else:
            contract["allowed_hosts"] = [host for host in current_hosts if host in policy["allowed_hosts"]]
    if policy.get("secret_refs"):
        current_secrets = [str(x) for x in (contract.get("secret_refs") or [])]
        contract["secret_refs"] = (
            [ref for ref in current_secrets if ref in policy["secret_refs"]]
            if current_secrets else list(policy["secret_refs"])
        )
    contract["policy_pack"] = {
        "project_id": int(pid) if str(pid or "").isdigit() else pid,
        "require_container": bool(policy.get("require_container")),
    }
    return contract
