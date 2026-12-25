"""Typed trust contracts for Development work, turns and WorkItem chunks."""
from __future__ import annotations

import copy
import fnmatch
import hashlib
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

CONTRACT_SCHEMA = 1
VALID_MODES = frozenset({"off", "shadow", "enforce"})
VALID_ACTIONS = frozenset({
    "start", "start_turn", "start_work_item", "start_chunk", "start_workflow", "record_chunk_result",
    "complete_chunk", "read", "write", "delete", "command", "network", "secret",
    "deploy", "production_mutation", "external_send", "merge_chunks",
})
_ROOT_MARKERS = {"", ".", "./"}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _clean(value: Any, limit: int = 4000) -> str:
    return " ".join(str(value or "").split())[:limit]


def _list(value: Any, limit: int = 120) -> list[str]:
    if value in (None, ""):
        return []
    raw = value if isinstance(value, (list, tuple, set)) else [value]
    out: list[str] = []
    for item in raw:
        text = _clean(item, 500)
        if text and text not in out:
            out.append(text)
        if len(out) >= limit:
            break
    return out


def _stable_id(prefix: str, *parts: Any) -> str:
    raw = "\x1f".join(str(part or "") for part in parts)
    return f"{prefix}-{hashlib.sha1(raw.encode('utf-8')).hexdigest()[:12]}"


def normalize_path(value: Any, project_root: Any = None) -> str:
    """Normalize a project-relative path; reject absolute paths and traversal.

    ``project_root`` allows callers holding an absolute path inside the project
    to convert it to a relative path. The root itself is represented as ``"."``.
    """
    text = str(value or "").strip().replace("\\", "/")
    if text in _ROOT_MARKERS:
        return "."
    if Path(text).is_absolute() or (len(text) > 1 and text[1] == ":"):
        if project_root:
            try:
                root = Path(project_root).expanduser().resolve()
                candidate = Path(text).expanduser().resolve()
                relative = candidate.relative_to(root)
                text = str(relative).replace("\\", "/")
                if text in _ROOT_MARKERS:
                    return "."
            except (OSError, ValueError):
                raise ValueError(f"Path is outside the project root: {value}")
        else:
            raise ValueError(f"Absolute paths are not allowed in a trust contract: {value}")
    parts: list[str] = []
    for part in text.split("/"):
        if part in {"", "."}:
            continue
        if part == "..":
            raise ValueError(f"Path traversal is not allowed in a trust contract: {value}")
        parts.append(part)
    return "/".join(parts) if parts else "."


def _normalize_path_list(values: Iterable[Any] | None, *, field: str) -> list[str]:
    out: list[str] = []
    for value in values or []:
        normalized = normalize_path(value)
        if normalized not in out:
            out.append(normalized)
    return out


def path_allowed(allowed_paths: Iterable[str] | None, requested: str, *, project_root: Any = None) -> bool:
    """Return True when ``requested`` is covered by at least one allowed path."""
    try:
        path = normalize_path(requested, project_root=project_root)
    except ValueError:
        return False
    for raw in allowed_paths or []:
        try:
            pattern = normalize_path(raw)
        except ValueError:
            continue
        if pattern == ".":
            return True
        if any(char in pattern for char in "*?["):
            if fnmatch.fnmatch(path, pattern) or fnmatch.fnmatch(path, pattern.rstrip("/") + "/**"):
                return True
            continue
        if path == pattern or path.startswith(pattern + "/"):
            return True
    return False


def _work_item_read_only(work_item: dict[str, Any], override: bool | None = None) -> bool:
    if override is not None:
        return bool(override)
    if bool(work_item.get("read_only")):
        return True
    if str(work_item.get("work_mode") or "").strip().lower() == "audit":
        return True
    if str(work_item.get("autonomy_level") or work_item.get("autonomy") or "").strip().lower() == "plan":
        return True
    contract = work_item.get("trust_contract")
    if isinstance(contract, dict) and contract.get("read_only") is True:
        return True
    return False


def compile_trust_contract(
    work_item: dict[str, Any],
    *,
    read_only: bool | None = None,
    autonomy_level: str = "",
    source: str = "",
    allowed_write_paths: Iterable[Any] | None = None,
    allowed_read_paths: Iterable[Any] | None = None,
    forbidden_actions: Iterable[Any] | None = None,
    network_policy: str | None = None,
    secret_refs: Iterable[Any] | None = None,
    approvals: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compile a deterministic TrustContract from a WorkItem (or prompt-shaped item)."""
    if not isinstance(work_item, dict):
        raise TypeError("A WorkItem dictionary is required to compile a trust contract.")
    goal = _clean(work_item.get("goal") or work_item.get("title") or "")
    if not goal:
        raise ValueError("A trust contract needs a goal.")
    is_read_only = _work_item_read_only(work_item, read_only)
    if is_read_only:
        resolved_autonomy = str(work_item.get("autonomy_level") or work_item.get("autonomy") or "plan").strip().lower()
    else:
        resolved_autonomy = str(
            autonomy_level or work_item.get("autonomy_level") or work_item.get("autonomy") or "full"
        ).strip().lower() or "full"

    chunks = [chunk for chunk in (work_item.get("chunks") or []) if isinstance(chunk, dict)]
    chunk_write_paths = [
        str(path).strip()
        for chunk in chunks
        for path in (chunk.get("allowed_paths") or [])
        if str(path).strip()
    ]
    if is_read_only:
        write_paths: list[str] = []
    elif allowed_write_paths is not None:
        write_paths = _normalize_path_list(allowed_write_paths, field="allowed_write_paths")
    elif isinstance(work_item.get("allowed_write_paths"), (list, tuple)):
        write_paths = _normalize_path_list(work_item.get("allowed_write_paths"), field="allowed_write_paths")
    elif chunk_write_paths:
        write_paths = _normalize_path_list(chunk_write_paths, field="allowed_write_paths")
    else:
        # An unspecified surface retains the existing project-scope behaviour.
        # Explicit path scopes are enforced strictly; Phase 3 tightens this.
        write_paths = ["."]

    if allowed_read_paths is not None:
        read_paths = _normalize_path_list(allowed_read_paths, field="allowed_read_paths")
    else:
        read_paths = _normalize_path_list(work_item.get("allowed_read_paths") or [".", *write_paths], field="allowed_read_paths")

    forbidden = _list(forbidden_actions or work_item.get("forbidden_actions") or [])
    if is_read_only:
        for action in ("write", "delete", "deploy", "production_mutation", "external_send"):
            if action not in forbidden:
                forbidden.append(action)
    network = str(network_policy or work_item.get("network_policy") or "deny").strip().lower()
    if network not in {"deny", "allowlist", "allow"}:
        network = "deny"
    allowed_hosts = _list(work_item.get("allowed_hosts") or [])
    secret_list = _list(secret_refs if secret_refs is not None else work_item.get("secret_refs") or [])
    acceptance = _list(work_item.get("acceptance") or [], limit=80)
    checks = _list(work_item.get("test_commands") or [], limit=80)
    evidence_requirements: list[str] = []
    for chunk in chunks:
        for claim in chunk.get("evidence_required") or chunk.get("checks") or []:
            text = _clean(claim, 500)
            if text and text not in evidence_requirements:
                evidence_requirements.append(text)
    for claim in acceptance:
        if claim and claim not in evidence_requirements:
            evidence_requirements.append(claim)
    work_item_id = str(work_item.get("id") or "")
    contract_id = _stable_id(
        "tc", work_item_id, source or work_item.get("source"), work_item.get("thread_id"),
        work_item.get("project_id"), work_item.get("ticket_id"), goal,
        "read_only" if is_read_only else "mutating",
    )
    compiled = {
        "schema": CONTRACT_SCHEMA,
        "id": contract_id,
        "work_item_id": work_item_id or None,
        "thread_id": work_item.get("thread_id"),
        "project_id": work_item.get("project_id"),
        "ticket_id": work_item.get("ticket_id"),
        "source": _clean(source or work_item.get("source") or "development_turn", 60),
        "source_ref": _clean(work_item.get("source_ref") or "", 200),
        "goal": goal,
        "title": _clean(work_item.get("title") or goal.splitlines()[0], 160),
        "acceptance": acceptance,
        "altitude": str(work_item.get("altitude") or "outcome").strip().lower(),
        "depth": str(work_item.get("depth") or "bounded").strip().lower(),
        "risk": str(work_item.get("risk") or "low").strip().lower(),
        "complexity": str(work_item.get("complexity") or "standard").strip().lower(),
        "autonomy_level": resolved_autonomy,
        "read_only": bool(is_read_only),
        "allowed_read_paths": read_paths,
        "allowed_write_paths": write_paths,
        "allowed_commands": _list(work_item.get("allowed_commands") or ["*"]),
        "forbidden_actions": forbidden,
        "network_policy": network,
        "allowed_hosts": allowed_hosts,
        "secret_refs": secret_list,
        "evidence_requirements": evidence_requirements,
        "test_commands": checks,
        "budget": dict(work_item.get("budget") or {}) if isinstance(work_item.get("budget"), dict) else {},
        "reversibility": dict(work_item.get("reversibility") or {}) if isinstance(work_item.get("reversibility"), dict) else {},
        "approvals": dict(approvals or work_item.get("approvals") or {}) if isinstance(approvals or work_item.get("approvals"), dict) else {},
        "created_at": _utc_now_iso(),
    }
    try:
        from .policy_packs import apply_project_policy

        apply_project_policy(compiled, compiled.get("project_id"))
    except Exception:
        pass
    return compiled


def compile_turn_contract(
    *,
    chat_id: int,
    prompt: str,
    project_id: int | None = None,
    ticket_id: int | None = None,
    metadata: dict[str, Any] | None = None,
    read_only: bool = False,
    autonomy_level: str = "full",
    source: str = "development_turn",
) -> dict[str, Any]:
    """Compile a TrustContract for a direct Development turn."""
    metadata = metadata if isinstance(metadata, dict) else {}
    existing = metadata.get("work_item") if isinstance(metadata.get("work_item"), dict) else None
    is_read_only = bool(read_only or str(autonomy_level or "").strip().lower() == "plan")
    if existing is not None:
        existing_contract = existing.get("trust_contract") if isinstance(existing.get("trust_contract"), dict) else None
        if existing_contract and bool(existing_contract.get("read_only")) == is_read_only:
            return copy.deepcopy(existing_contract)
        return compile_trust_contract(
            {**existing, "thread_id": existing.get("thread_id") or chat_id,
             "project_id": existing.get("project_id") or project_id,
             "ticket_id": existing.get("ticket_id") or ticket_id},
            read_only=is_read_only,
            autonomy_level=autonomy_level,
            source=source,
        )
    try:
        from distr.core.workflow.altitude import normalize_request

        normalized = normalize_request(prompt, actionable=True)
    except Exception:
        normalized = {}
    item = {
        "id": _stable_id("turn", chat_id, project_id, ticket_id, prompt),
        "goal": prompt,
        "title": _clean(prompt.splitlines()[0] if prompt else "", 160),
        "source": source,
        "thread_id": chat_id,
        "project_id": project_id,
        "ticket_id": ticket_id,
        "acceptance": normalized.get("acceptance") or [],
        "altitude": normalized.get("altitude") or "outcome",
        "depth": normalized.get("depth") or "bounded",
        "risk": normalized.get("risk") or "low",
        "complexity": normalized.get("complexity") or "standard",
        "test_commands": normalized.get("test_commands") or [],
        "autonomy_level": autonomy_level,
        "read_only": is_read_only,
    }
    return compile_trust_contract(item, read_only=is_read_only, autonomy_level=autonomy_level, source=source)


def compile_workflow_contract(
    *,
    workflow_id: int,
    context: str = "",
    workflow_name: str = "",
    project_id: int | None = None,
    thread_id: int | None = None,
    ticket_id: int | None = None,
    source: str = "workflow",
    source_ref: str = "",
    metadata: dict[str, Any] | None = None,
    risk: str = "low",
) -> dict[str, Any]:
    """Compile (or validate) the TrustContract for a workflow run."""
    metadata = metadata if isinstance(metadata, dict) else {}
    supplied = metadata.get("trust_contract")
    if isinstance(supplied, dict):
        return copy.deepcopy(supplied)
    policy = metadata.get("requested_execution_policy") if isinstance(metadata.get("requested_execution_policy"), dict) else {}
    read_only = bool(
        metadata.get("read_only")
        or policy.get("read_only")
        or str(metadata.get("work_mode") or "").strip().lower() == "audit"
        or str(metadata.get("autonomy_level") or "").strip().lower() == "plan"
    )
    goal = (
        str(context or "").strip()
        or str(metadata.get("ticket_workflow_brief") or "").strip()
        or str(metadata.get("ticket_title") or "").strip()
        or str(workflow_name or "").strip()
        or f"Workflow #{int(workflow_id)}"
    )
    risk_profile = metadata.get("risk_profile") if isinstance(metadata.get("risk_profile"), dict) else {}
    item = {
        "id": _stable_id("workflow", workflow_id, project_id, ticket_id, thread_id, goal[:200]),
        "goal": goal[:12000],
        "title": str(metadata.get("ticket_title") or workflow_name or goal.splitlines()[0])[:160],
        "source": source or "workflow",
        "source_ref": source_ref or metadata.get("source_ref") or "",
        "thread_id": thread_id if thread_id is not None else metadata.get("chat_id"),
        "project_id": project_id if project_id is not None else metadata.get("project_id"),
        "ticket_id": ticket_id if ticket_id is not None else metadata.get("ticket_id"),
        "risk": str(metadata.get("risk") or risk_profile.get("level") or risk or "low").lower(),
        "complexity": str(metadata.get("complexity") or "standard").lower(),
        "test_commands": metadata.get("required_checks") if isinstance(metadata.get("required_checks"), list) else [],
        "allowed_read_paths": metadata.get("allowed_read_paths") if isinstance(metadata.get("allowed_read_paths"), list) else None,
        "allowed_write_paths": metadata.get("allowed_paths") if isinstance(metadata.get("allowed_paths"), list) else None,
        "read_only": read_only,
        "autonomy_level": "plan" if read_only else "full",
        "network_policy": metadata.get("network_policy") or "deny",
        "secret_refs": metadata.get("secret_refs") if isinstance(metadata.get("secret_refs"), list) else [],
    }
    return compile_trust_contract(
        item,
        read_only=read_only,
        autonomy_level="plan" if read_only else "full",
        source=source or "workflow",
    )


def compile_proposal_contract(
    proposal: dict[str, Any],
    *,
    thread_id: int | None = None,
    project_id: int | None = None,
) -> dict[str, Any]:
    """Compile a TrustContract for an accepted Incoming proposal."""
    proposal = proposal if isinstance(proposal, dict) else {}
    title = _clean(proposal.get("title") or "Incoming proposal", 160)
    description = str(proposal.get("description") or "").strip()
    tasks = proposal.get("tasks") if proposal.get("tasks") is not None else proposal.get("actions")
    task_text = ""
    if isinstance(tasks, (list, tuple)):
        lines = []
        for task in tasks:
            if isinstance(task, dict):
                text = _clean(task.get("title") or task.get("name") or task.get("summary") or task.get("description"), 300)
            else:
                text = _clean(task, 300)
            if text:
                lines.append(f"- {text}")
        task_text = "\n".join(lines)
    goal = "\n".join(part for part in (title, description, task_text) if part).strip()
    item = {
        "id": _stable_id("proposal", proposal.get("id"), proposal.get("dedupe_key"), project_id, thread_id, goal[:200]),
        "goal": goal[:12000],
        "title": title,
        "source": "incoming_proposal",
        "source_ref": str(proposal.get("id") or _proposal_key(proposal) or ""),
        "thread_id": thread_id,
        "project_id": project_id if project_id is not None else proposal.get("project_id"),
        "risk": str(proposal.get("risk") or proposal.get("priority") or "low").lower(),
        "complexity": str(proposal.get("complexity") or "standard").lower(),
        "acceptance": [text for text in task_text.splitlines() if text],
        "read_only": bool(proposal.get("read_only")),
    }
    return compile_trust_contract(item, read_only=bool(item["read_only"]), autonomy_level="full", source="incoming_proposal")


def _proposal_key(proposal: dict[str, Any]) -> str:
    return str(
        proposal.get("handoff_key")
        or proposal.get("proposal_key")
        or proposal.get("thread_key")
        or ""
    )


def validate_trust_contract(contract: Any) -> list[str]:
    """Return a list of schema/path errors; empty means the contract is usable."""
    errors: list[str] = []
    if not isinstance(contract, dict):
        return ["A trust contract is required."]
    if contract.get("schema") != CONTRACT_SCHEMA:
        errors.append("Unsupported or missing trust contract schema.")
    if not str(contract.get("id") or "").strip():
        errors.append("Trust contract id is required.")
    if not str(contract.get("goal") or "").strip():
        errors.append("Trust contract goal is required.")
    if not isinstance(contract.get("read_only"), bool):
        errors.append("Trust contract read_only must be a boolean.")
    for field in ("allowed_read_paths", "allowed_write_paths"):
        value = contract.get(field)
        if not isinstance(value, list):
            errors.append(f"Trust contract {field} must be a list.")
            continue
        try:
            _normalize_path_list(value, field=field)
        except ValueError as exc:
            errors.append(str(exc))
    if contract.get("read_only") is True and contract.get("allowed_write_paths"):
        errors.append("A read-only trust contract cannot declare allowed_write_paths.")
    if contract.get("read_only") is True and str(contract.get("autonomy_level") or "").lower() != "plan":
        # A read-only contract may come from an audit turn; autonomy is advisory here.
        pass
    if not isinstance(contract.get("forbidden_actions") or [], list):
        errors.append("Trust contract forbidden_actions must be a list.")
    if str(contract.get("network_policy") or "deny") not in {"deny", "allowlist", "allow"}:
        errors.append("Trust contract network_policy is invalid.")
    return errors
