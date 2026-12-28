"""Planning-to-Kanban Executable Blueprint Compiler (Relay Engine Phase 3).

Converts Planning sections (Interfaces, Data, Documents, or structured blueprint
items) into a dependency-ordered Kanban ticket DAG with unresolved edges retained for scheduler validation:
- ``file_scope`` (exclusive target files/directories for BoardLeaseScheduler)
- ``depends_on`` (upstream ticket dependencies: Data -> Backend -> UI)
- ``interface_contract`` (compact contract summary for SwarmBlackboard)
- ``acceptance_checks`` (machine-checkable criteria for Blind Verifier)
- ``execution_tier`` (initial Laya T0-T4 tier via ``classify_with_calibration``)
- ``complexity_kind`` (``"scaffold" | "logic" | "critical"``)
"""

from __future__ import annotations

import re
from typing import Any, Sequence

from distr.core.laya_calibration import classify_with_calibration
from distr.core.workflow.durable_scheduler import canonical_path, dependencies

_STAGE_BY_TYPE: dict[str, int] = {
    # Stage 0: Data, schemas, architecture foundations
    "erd": 0,
    "architecture": 0,
    "diagram": 0,
    "schema": 0,
    "data": 0,
    "model": 0,
    # Stage 1: Backend logic, APIs, requirements
    "api": 1,
    "backend": 1,
    "prd": 1,
    "frac": 1,
    "requirements_pack": 1,
    "decision": 1,
    "document": 1,
    "brief": 1,
    "file_structure": 1,
    # Stage 2: User-facing interfaces & flows
    "wireframe": 2,
    "flows": 2,
    "screen": 2,
    "ui": 2,
    "interface": 2,
    "interfaces": 2,
}

_SENSITIVE_TERMS = (
    "auth",
    "oauth",
    "jwt",
    "session",
    "password",
    "secret",
    "token",
    "payment",
    "billing",
    "stripe",
    "invoice",
    "migration",
    "permission",
    "rbac",
    "security",
    "acl",
)

_PATH_TOKEN_RE = re.compile(
    r"(?:`([A-Za-z0-9_./-]+\.[A-Za-z0-9]{1,8}|[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+)`)"
    r"|(?<![A-Za-z0-9_./-])((?:distr|src|app|web|static|templates|tests|api|ui|db|scripts)/[A-Za-z0-9_./-]+)"
)

_CHECKBOX_RE = re.compile(r"^\s*[-*]\s*\[[ xX]\]\s*(.+?)\s*$")


def _slugify(text: str, fallback: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(text or "").strip().lower()).strip("-")
    return slug[:48] or fallback


def _extract_file_scope(item: dict[str, Any], *, stage: int, slug: str) -> list[str]:
    explicit = next((item[k] for k in ("file_scope", "owned_paths", "files") if k in item), None)
    if explicit is not None and not isinstance(explicit, (tuple, list, set)):
        raise ValueError("expected scope list")
    if isinstance(explicit, (list, tuple, set)):
        return list(dict.fromkeys(canonical_path(p) for p in explicit))

    content = f"{item.get('title', '')}\n{item.get('content', '')}"
    found: list[str] = []
    for m in _PATH_TOKEN_RE.finditer(content):
        candidate = (m.group(1) or m.group(2) or "").strip().rstrip(".,:;)")
        if candidate and not candidate.startswith("http") and "/" in candidate:
            found.append(canonical_path(candidate))
    if found:
        return list(dict.fromkeys(found))

    return []


def _extract_acceptance_checks(item: dict[str, Any], *, stage: int, title: str) -> list[str]:
    explicit = item.get("acceptance_checks") or item.get("acceptance_criteria")
    if isinstance(explicit, (list, tuple)):
        cleaned = [str(c).strip() for c in explicit if str(c).strip()]
        if cleaned:
            return cleaned

    checks: list[str] = []
    for line in str(item.get("content") or "").splitlines():
        m = _CHECKBOX_RE.match(line)
        if m:
            checks.append(m.group(1).strip())
    if checks:
        return checks[:8]

    if stage == 0:
        return [f"Schema and data contract for '{title}' passes unit/migration checks."]
    if stage == 2:
        return [
            f"UI flow for '{title}' renders cleanly with zero console or layout errors.",
            "Matches project DESIGN.md tokens and responsive layout rules.",
        ]
    return [f"Unit and integration tests verify '{title}' contract with zero regressions."]


def _extract_interface_contract(item: dict[str, Any], *, title: str) -> str:
    explicit = str(item.get("interface_contract") or "").strip()
    if explicit:
        return explicit[:400]
    lines = [
        ln.strip()
        for ln in str(item.get("content") or "").splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    summary = " ".join(lines)[:280].strip()
    return summary or f"Deliver {title} honoring upstream contracts."


def _is_sensitive_item(title: str, content: str, file_scope: Sequence[str]) -> bool:
    haystack = " ".join([title, content, *file_scope]).lower()
    return any(term in haystack for term in _SENSITIVE_TERMS)


def _flatten_blueprint_sections(
    blueprint_sections: dict[str, Any] | Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    if isinstance(blueprint_sections, dict):
        sections_map = blueprint_sections.get("sections")
        if isinstance(sections_map, dict):
            flat: list[dict[str, Any]] = []
            for sec_key, sec_val in sections_map.items():
                items = (sec_val or {}).get("items") if isinstance(sec_val, dict) else []
                for it in items or []:
                    if isinstance(it, dict):
                        copy = dict(it)
                        copy.setdefault("section_key", str(sec_key))
                        flat.append(copy)
            return flat
        # Allow direct {section_key: [items]} dict
        flat = []
        for sec_key, val in blueprint_sections.items():
            if isinstance(val, list):
                for it in val:
                    if isinstance(it, dict):
                        copy = dict(it)
                        copy.setdefault("section_key", str(sec_key))
                        flat.append(copy)
        return flat
    return [dict(it) for it in (blueprint_sections or []) if isinstance(it, dict)]


def _topological_order(tickets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Order resolvable items first, retaining blocked edges for the scheduler."""
    ordered: list[dict[str, Any]] = []
    placed: set[str] = set()
    remaining = list(tickets)

    while remaining:
        progressed = False
        next_remaining: list[dict[str, Any]] = []
        for t in remaining:
            deps = t["depends_on"]
            if all(d in placed for d in deps):
                ordered.append(t)
                placed.add(str(t["id"]))
                progressed = True
            else:
                next_remaining.append(t)
        if not progressed:
            ordered.extend(next_remaining)
            break
        remaining = next_remaining
    return ordered


def compile_blueprint_to_ticket_dag(
    blueprint_sections: dict[str, Any] | Sequence[dict[str, Any]],
    *,
    project_key: str = "",
    autonomy_db_path: str | None = None,
) -> list[dict[str, Any]]:
    """Compile Planning sections into a dependency-ordered Kanban ticket DAG."""
    raw_items = _flatten_blueprint_sections(blueprint_sections)
    if not raw_items:
        return []

    compiled: list[dict[str, Any]] = []
    source_ids = {}
    seen_ids: set[str] = set()
    stage_ticket_ids: dict[int, list[str]] = {0: [], 1: [], 2: []}

    for idx, item in enumerate(raw_items, start=1):
        item_type = str(item.get("type") or item.get("item_type") or item.get("section_key") or "document").strip().lower()
        section_key = str(item.get("section_key") or "").strip().lower()
        stage = _STAGE_BY_TYPE.get(item_type, _STAGE_BY_TYPE.get(section_key, 1))
        title = str(item.get("title") or f"{item_type.title()} #{idx}").strip()
        base_id = str(item.get("id") or "").strip()
        if not base_id or base_id.isdigit():
            slug = _slugify(title, f"item-{idx}")
            ticket_id = f"bp-{stage}-{slug}"
        else:
            slug = _slugify(base_id, f"item-{idx}")
            ticket_id = base_id

        if base_id and base_id in source_ids:
            raise ValueError(f"duplicate ticket {base_id}")
        # Guarantee unique ticket IDs
        unique_id = ticket_id
        suffix = 2
        while unique_id in seen_ids:
            unique_id = f"{ticket_id}-{suffix}"
            suffix += 1
        seen_ids.add(unique_id)
        if base_id:
            source_ids[base_id] = unique_id

        content = str(item.get("content") or "").strip()
        file_scope = _extract_file_scope(item, stage=stage, slug=slug)
        acceptance_checks = _extract_acceptance_checks(item, stage=stage, title=title)
        interface_contract = _extract_interface_contract(item, title=title)
        is_sensitive = bool(item.get("is_sensitive")) or _is_sensitive_item(title, content, file_scope)

        if is_sensitive or stage == 0:
            complexity_kind = "critical" if is_sensitive else "logic"
            base_difficulty = 2.1 if is_sensitive else 1.4
            base_complexity = "high" if is_sensitive else "medium"
        elif stage == 1:
            complexity_kind = "logic"
            base_difficulty = 1.35
            base_complexity = "medium"
        else:
            complexity_kind = "scaffold"
            base_difficulty = 0.85
            base_complexity = "low"

        tier_info = classify_with_calibration(
            {"difficulty": base_difficulty, "complexity": base_complexity},
            project_key=project_key or "default",
            file_count_hint=len(file_scope),
            is_sensitive=is_sensitive,
            autonomy_db_path=autonomy_db_path,
        )

        explicit_deps = dependencies(item)
        ticket = {
            "id": unique_id,
            "title": title,
            "description": content[:1200] if content else f"Implement {title}.",
            "section_key": section_key or ({0: "data", 1: "documents", 2: "interfaces"}[stage]),
            "item_type": item_type,
            "stage": stage,
            "file_scope": file_scope,
            "scope_unresolved": not file_scope,
            "depends_on": explicit_deps,
            "interface_contract": interface_contract,
            "acceptance_checks": acceptance_checks,
            "is_sensitive": is_sensitive,
            "complexity_kind": complexity_kind,
            "execution_tier": tier_info.get("tier", "T2"),
            "tier_detail": tier_info,
        }
        compiled.append(ticket)
        stage_ticket_ids[stage].append(unique_id)

    # Wire implicit stage dependencies (Stage 1 -> Stage 0; Stage 2 -> Stage 1 or Stage 0)
    # only for tickets that did not declare explicit depends_on.
    for ticket in compiled:
        if ticket["depends_on"]:
            ticket["depends_on"] = [source_ids.get(d, d) for d in ticket["depends_on"]]
            continue
        stage = int(ticket["stage"])
        if stage == 1 and stage_ticket_ids[0]:
            ticket["depends_on"] = list(stage_ticket_ids[0])
        elif stage == 2:
            if stage_ticket_ids[1]:
                ticket["depends_on"] = list(stage_ticket_ids[1])
            elif stage_ticket_ids[0]:
                ticket["depends_on"] = list(stage_ticket_ids[0])

    return _topological_order(compiled)


def compile_project_plan_to_waves(
    project_id: int,
    *,
    project_key: str = "",
    autonomy_db_path: str | None = None,
) -> dict[str, Any]:
    """Read saved Planning sections for *project_id*, compile to a ticket DAG, and schedule waves."""
    from distr.core.planning.sections import plan_sections
    from distr.core.workflow.board_scheduler import plan_board_waves

    sections_payload = plan_sections(project_id)
    tickets = compile_blueprint_to_ticket_dag(
        sections_payload,
        project_key=project_key or str(project_id),
        autonomy_db_path=autonomy_db_path,
    )
    blocked = {}
    waves = plan_board_waves(tickets, blocked=blocked)
    return {
        "project_id": int(project_id),
        "ticket_count": len(tickets),
        "wave_count": len(waves),
        "tickets": tickets,
        "waves": waves,
        "blocked": blocked,
    }


def compile_milestone_outcomes(documents, root):
    """Parse approved structured Planning items. Prose is never a write grant.

    Each requirement has an id and either an observable outcome or a list of
    outcomes with stable ids. Dependencies reference an id or an id/outcome.
    """
    from distr.core.workflow.durable_scheduler import dependency_error, identity, sequence
    from distr.core.workflow.ticket_contract import milestone_contract

    rows, groups, rules = {}, {}, {}

    def identifier(value):
        key = identity(value)
        if "/" in key:
            raise ValueError("requirement and outcome IDs cannot contain /")
        return key

    for source, document in documents:
        for req in sequence(document["requirements"]):
            rid = identifier(req.get("id"))
            if rid in groups:
                raise ValueError(f"duplicate requirement {rid}")
            groups[rid] = []
            parts = req.get("outcomes", [dict(id=req.get("outcome_id", "main"))])
            if not parts:
                raise ValueError(f"{rid} needs an outcome")
            for part in sequence(parts):
                key = rid + "/" + identifier(part.get("id"))
                if key in rows:
                    raise ValueError(f"duplicate outcome {key}")
                item = {**req, **part}
                for field in ("constraints", "exclusions", "preconditions", "depends_on", "consumes"):
                    item[field] = list(sequence(req.get(field, []))) + list(sequence(part.get(field, [])))
                outcome = str(item.get("outcome") or "").strip()
                title = str(part.get("title") or outcome or req.get("title") or key).strip()
                hints = _extract_file_scope({"title": title, "content": item.get("description", "")},
                                            stage=1, slug=key)
                contract = milestone_contract(item, root, sensitive=_is_sensitive_item(
                    title, str(item.get("description", "")), item.get("file_scope", [])))
                issues = []
                if not outcome:
                    issues.append("define observable outcome")
                if contract["actor"].casefold() in {"", "?", "unknown", "tbd", "unresolved"}:
                    issues.append("identify responsible actor")
                if item.get("needs_clarification"):
                    issues.append(item.get("question") or "resolve owner decision")
                if contract["permission_required"] and contract["permission"] not in ("allow", "deny"):
                    issues.append("decide permission rule")
                overlap = set(contract["constraints"]) & set(contract["exclusions"])
                if overlap:
                    issues.append(f"{key} requires and excludes {sorted(overlap)}")
                if item.get("rule") and contract["permission"] in ("allow", "deny"):
                    rule = (contract["actor"], identity(item["rule"]), tuple(sorted(contract["preconditions"])))
                    rules.setdefault(rule, {}).setdefault(contract["permission"], []).append(key)
                groups[rid].append(key)
                rows[key] = dict(source=source, requirement=rid, outcome=outcome, title=title,
                                 description=item.get("description") or outcome, contract=contract,
                                 suggested_paths=hints if not contract["file_scope"] else [],
                                 requested_ticket=item.get("ticket_id"), issues=issues,
                                 refs=dependencies(item) + [identity(v) for v in item["consumes"]])
    for (_, rule, _), values in rules.items():
        if len(values) > 1:
            path = " -> ".join(values["allow"] + [rule] + values["deny"])
            for key in values["allow"] + values["deny"]:
                rows[key]["issues"].append("contradictory permission: " + path)
    graph = {}
    for key, row in rows.items():
        graph[key] = row["dependencies"] = list(dict.fromkeys(
            dep for ref in row.pop("refs") for dep in groups.get(ref, [ref])))
    for key, row in rows.items():
        error = dependency_error(key, graph, set())
        if error:
            row["issues"].append(error)
    return rows
