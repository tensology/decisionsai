"""WorkItem / Chunk contract for Development work.

A WorkItem is created only after the user's request has passed an existing
actionability boundary (an explicit Development tool call, WorkIntake
CREATE_TICKET/RUN_WORKFLOW, an approved proposal, or a workflow ticket). Plain
conversation, questions and status checks never reach this module.

The contract turns a request into an inspectable plan: one or more chunks with
goal, inputs, allowed paths, acceptance checks, required evidence, dependencies,
complexity and risk. The scheduler/steprunner can execute chunks independently
and merge only on passed evidence.
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from typing import Any, Iterable

from distr.core.workflow.altitude import depth_checklist, normalize_request
from distr.core.workflow.phases import classify
from distr.core.workflow.risk_and_audit import infer_risk_profile

_CHECKBOX_RE = re.compile(r"^\s*(?:[-*]\s*)?\[[ xX]\]\s*(.+)$")
_BULLET_RE = re.compile(r"^\s*(?:[-*]|\d+[.)])\s+(.+)$")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _clean(value: Any, limit: int = 12000) -> str:
    return " ".join(str(value or "").split())[:limit]


def _stable_id(prefix: str, *parts: Any) -> str:
    raw = "\x1f".join(str(part or "") for part in parts)
    return f"{prefix}-{hashlib.sha1(raw.encode('utf-8')).hexdigest()[:12]}"


def _str_items(value: Any, limit: int = 40) -> list[str]:
    if value in (None, ""):
        return []
    raw = value if isinstance(value, (list, tuple, set)) else [value]
    out: list[str] = []
    for item in raw:
        clean = _clean(item, 500)
        if clean and clean not in out:
            out.append(clean)
        if len(out) >= limit:
            break
    return out


def _task_details(task: Any) -> dict[str, Any]:
    """Normalize one task entry (title, checks, allowed_paths, inputs, deps)."""
    if isinstance(task, dict):
        title = _clean(task.get("title") or task.get("name") or task.get("summary") or task.get("instruction"), 300)
        raw_checks = task.get("checks") or task.get("acceptance") or task.get("acceptance_criteria") or []
        return {
            "title": title,
            "checks": _str_items(raw_checks),
            "allowed_paths": _str_items(task.get("allowed_paths")),
            "inputs": _str_items(task.get("inputs")),
            "has_depends": "depends_on" in task,
            "depends_on": _str_items(task.get("depends_on")),
            "parallel": bool(task.get("parallel", False)),
        }
    return {"title": _clean(task, 300), "checks": [], "allowed_paths": [], "inputs": [],
            "has_depends": False, "depends_on": [], "parallel": False}


def _acceptance_list(acceptance: Iterable[Any] | None, goal: str) -> list[str]:
    items = []
    if acceptance is not None:
        raw = acceptance if isinstance(acceptance, (list, tuple, set)) else [acceptance]
        items.extend(_clean(item, 500) for item in raw)
    for line in str(goal or "").splitlines():
        match = _CHECKBOX_RE.match(line)
        if match:
            items.append(_clean(match.group(1), 500))
    out: list[str] = []
    for item in items:
        if item and item not in out:
            out.append(item)
    return out[:40]


def _goal_lines_tasks(goal: str) -> list[str]:
    lines = []
    for line in str(goal or "").splitlines():
        if _CHECKBOX_RE.match(line):
            continue
        match = _BULLET_RE.match(line)
        if match:
            lines.append(match.group(1))
    return [_clean(line, 300) for line in lines if _clean(line, 300)] if len(lines) > 1 else []


def compile_work_item(
    *,
    goal: str,
    source: str = "orchestrator",
    source_ref: str = "",
    thread_id: int | None = None,
    project_id: int | None = None,
    ticket_id: int | None = None,
    title: str = "",
    tasks: Iterable[Any] | None = None,
    acceptance: Iterable[Any] | None = None,
    complexity: str | None = None,
    risk: str | None = None,
    altitude: str | None = None,
    depth: str | None = None,
    non_goals: Iterable[Any] | None = None,
    constraints: Iterable[Any] | None = None,
    invariants: Iterable[Any] | None = None,
    affected_surfaces: Iterable[Any] | None = None,
    test_commands: Iterable[Any] | None = None,
    open_questions: Iterable[Any] | None = None,
    assumptions: Iterable[Any] | None = None,
    response_policy: str | None = None,
    source_turn_id: int | None = None,
    parent_turn_id: int | None = None,
    readiness: dict[str, Any] | None = None,
    read_only: bool | None = None,
    autonomy_level: str = "",
) -> dict[str, Any]:
    """Compile an actionable request into a WorkItem + chunk contracts."""
    clean_goal = str(goal or "").strip()[:12000]
    if not clean_goal:
        raise ValueError("A WorkItem needs a goal.")
    first_line = next((line.strip() for line in clean_goal.splitlines() if line.strip()), "Work request")
    clean_title = _clean(title, 160) or _clean(first_line, 120) or "Work request"
    risk_profile = infer_risk_profile(f"{clean_title}\n{clean_goal}")
    risk_level = _clean(risk or risk_profile.get("level") or "low", 20).lower()
    complexity_key = _clean(complexity or "", 20).lower()
    if complexity_key not in {"light", "standard", "heavy", "critical"}:
        complexity_key = classify(f"{clean_title}\n{clean_goal}", has_repo_target=True)
    acceptance_items = _acceptance_list(acceptance, clean_goal)
    normalized = normalize_request(
        clean_goal,
        tasks=tasks,
        acceptance=acceptance_items,
        non_goals=non_goals,
        constraints=constraints,
        invariants=invariants,
        affected_surfaces=affected_surfaces,
        test_commands=test_commands,
        open_questions=open_questions,
        assumptions=assumptions,
        complexity=complexity_key,
        risk=risk_level,
        actionable=True,
    )
    acceptance_items = list(normalized.get("acceptance") or acceptance_items)
    resolved_altitude = _clean(altitude or normalized.get("altitude") or "outcome", 20).lower()
    if resolved_altitude not in {"outcome", "plan", "execution"}:
        resolved_altitude = "outcome"
    resolved_depth = _clean(depth or normalized.get("depth") or "bounded", 20).lower()
    if resolved_depth not in {"surface", "bounded", "deep"}:
        resolved_depth = "bounded"

    task_entries: list[dict[str, Any]] = []
    if tasks is not None:
        raw_tasks = tasks if isinstance(tasks, (list, tuple)) else [tasks]
        task_entries = [entry for entry in (_task_details(task) for task in raw_tasks) if entry["title"]]
    if not task_entries:
        goal_tasks = _goal_lines_tasks(clean_goal)
        task_entries = [{"title": line, "checks": [], "allowed_paths": [], "inputs": [],
                         "has_depends": False, "depends_on": [], "parallel": False}
                        for line in goal_tasks]

    chunks: list[dict[str, Any]] = []
    if len(task_entries) > 1:
        any_explicit_deps = any(entry.get("has_depends") for entry in task_entries)
        ids_by_title: dict[str, str] = {}
        pending_chunks: list[tuple[dict[str, Any], dict[str, Any]]] = []
        previous = None
        for index, entry in enumerate(task_entries, start=1):
            chunk_id = _stable_id("chunk", clean_goal, index, entry["title"])[:18]
            chunk = {
                "id": chunk_id,
                "title": entry["title"],
                "goal": entry["title"],
                "inputs": list(entry.get("inputs") or []),
                "allowed_paths": list(entry.get("allowed_paths") or []),
                "checks": list(entry.get("checks") or acceptance_items),
                "evidence_required": list(entry.get("checks") or acceptance_items),
                "depends_on": [],
                "complexity": complexity_key,
                "risk": risk_level,
                "depth": resolved_depth,
                "non_goals": list(normalized.get("non_goals") or []),
                "invariants": list(normalized.get("invariants") or []),
                "depth_checklist": depth_checklist(resolved_depth),
                "context_packet_ref": None,
                "reviewer_required": resolved_depth == "deep" or risk_level in {"high", "critical"},
                "status": "pending",
                "budget": {},
            }
            chunks.append(chunk)
            pending_chunks.append((chunk, entry))
            ids_by_title[_clean(entry["title"]).lower()] = chunk_id
            if not any_explicit_deps and not entry.get("parallel") and previous:
                chunk["depends_on"] = [previous]
            previous = chunk_id
        if any_explicit_deps:
            chunk_positions = {chunk["id"]: index for index, chunk in enumerate(chunks)}
            for chunk, entry in pending_chunks:
                raw_deps = list(entry.get("depends_on") or [])
                resolved: list[str] = []
                for dep in raw_deps:
                    key = _clean(dep)
                    if key.lower() in ids_by_title:
                        resolved.append(ids_by_title[key.lower()])
                    elif key.isdigit():
                        pos = int(key) - 1
                        if 0 <= pos < len(chunks):
                            resolved.append(chunks[pos]["id"])
                    elif key in chunk_positions:
                        resolved.append(key)
                chunk["depends_on"] = [dep for dep in resolved if dep != chunk["id"]]
    else:
        single_task = task_entries[0] if task_entries else {}
        single_checks = list(single_task.get("checks") or acceptance_items)
        chunks.append({
            "id": _stable_id("chunk", clean_goal, 1)[:18],
            "title": single_task.get("title") or clean_title,
            "goal": clean_goal,
            "inputs": list(single_task.get("inputs") or []),
            "allowed_paths": list(single_task.get("allowed_paths") or []),
            "checks": single_checks,
            "evidence_required": single_checks,
            "depends_on": [],
            "complexity": complexity_key,
            "risk": risk_level,
            "depth": resolved_depth,
            "non_goals": list(normalized.get("non_goals") or []),
            "invariants": list(normalized.get("invariants") or []),
            "depth_checklist": depth_checklist(resolved_depth),
            "context_packet_ref": None,
            "reviewer_required": resolved_depth == "deep" or risk_level in {"high", "critical"},
            "status": "pending",
            "budget": {},
        })

    work_item_id = _stable_id("wi", source, source_ref, thread_id, ticket_id, clean_goal)
    item = {
        "schema": 2,
        "id": work_item_id,
        "source": _clean(source or "orchestrator", 40),
        "source_ref": _clean(source_ref, 200),
        "thread_id": int(thread_id) if thread_id is not None else None,
        "project_id": int(project_id) if project_id is not None else None,
        "ticket_id": int(ticket_id) if ticket_id is not None else None,
        "title": clean_title,
        "goal": clean_goal[:4000],
        "acceptance": acceptance_items,
        "non_goals": list(normalized.get("non_goals") or []),
        "constraints": list(normalized.get("constraints") or []),
        "invariants": list(normalized.get("invariants") or []),
        "affected_surfaces": list(normalized.get("affected_surfaces") or []),
        "test_commands": list(normalized.get("test_commands") or []),
        "open_questions": list(normalized.get("open_questions") or []),
        "assumptions": list(normalized.get("assumptions") or []),
        "altitude": resolved_altitude,
        "depth": resolved_depth,
        "response_policy": _clean(response_policy or normalized.get("response_policy") or "ack_then_final", 40),
        "readiness": dict(readiness) if isinstance(readiness, dict) else dict(normalized.get("readiness") or {}),
        "source_turn_id": int(source_turn_id) if source_turn_id is not None else None,
        "parent_turn_id": int(parent_turn_id) if parent_turn_id is not None else None,
        "complexity": complexity_key,
        "risk": risk_level,
        "state": "queued",
        "chunks": chunks,
        "created_at": _utc_now_iso(),
        **({"read_only": True} if read_only is True else {}),
        **({"autonomy_level": _clean(autonomy_level, 40)} if autonomy_level else {}),
    }
    try:
        from distr.core.trust.contract import compile_trust_contract

        item["trust_contract"] = compile_trust_contract(
            item,
            read_only=read_only,
            autonomy_level=autonomy_level or ("plan" if read_only else "full"),
            source="work_item",
        )
    except Exception:
        item.pop("trust_contract", None)
    return item
