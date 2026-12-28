"""Phase 3a: Plan-to-Ticket Compiler and One-Shot Contract Export.

Compiles a validated PlanSpec + Page Graph into dependency-ordered,
one-shot executable Ticket Contracts with:
  - scope (exact sections, elements, states, APIs, models)
  - constraints (design tokens, accessibility, file scope boundaries)
  - acceptance_criteria (Given/When/Then + DSL accept lines + state checks)
  - validation_steps (DSL validate commands + default checks)
  - file_targets (exclusive paths for swarm file leases)
  - depends_on (topologically ordered contract keys)
  - routing (complexity tier + provider/model from routing.py)
"""
from __future__ import annotations

import hashlib
import json
import time
from typing import Any

from sqlalchemy.orm import Session as OrmSession

from distr.core.db import Settings, engine as default_engine, get_session
from distr.core.db.kanban import KanbanBoard, KanbanTicket
from distr.core.db.planning_engine import PlanTicketContract, ensure_planning_engine_tables
from distr.core.db.workflow import PlanWorkspace

from .dsl import PageSpec, PlanSpec
from .graph import build_page_graph
from .routing import build_routing_manifest
from .store import load_plan_spec


def _stable_ticket_key(workspace_id: int, contract_key: str) -> str:
    raw = f"plan_engine:{workspace_id}:{contract_key}"
    return "pe-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _default_file_targets_for_page(page: PageSpec) -> list[str]:
    if page.file_targets:
        return list(dict.fromkeys(page.file_targets))
    slug = page.key.replace("-", "_")
    targets = [f"src/pages/{slug}.tsx"]
    if page.behaviour.get("api"):
        targets.append(f"src/api/{slug}.ts")
    return targets


def _build_page_acceptance(page: PageSpec) -> list[str]:
    criteria = list(page.acceptance)
    for st in ("loading", "empty", "error"):
        if st in page.states:
            criteria.append(f"State '{st}' renders: {page.states[st]}")
    if not criteria:
        criteria.append(f"Page '{page.title}' ({page.route}) renders all {sum(len(s.elements) for s in page.sections)} elements with zero console errors.")
    return criteria


def _build_page_validations(page: PageSpec) -> list[str]:
    steps = list(page.validations)
    if not steps:
        steps.append(f"Verify route '{page.route}' renders default, loading, empty, and error states without layout overflow.")
    return steps


def compile_plan_to_contracts(
    spec: PlanSpec,
    *,
    workspace_id: int = 0,
    revision: int = 1,
    settings_row: Any | None = None,
) -> dict[str, Any]:
    """Compile a PlanSpec into dependency-ordered one-shot Ticket Contracts + Routing Manifest."""
    t0 = time.perf_counter()
    graph = build_page_graph(spec)
    page_map = spec.page_map()
    contracts: list[dict[str, Any]] = []
    foundation_keys: list[str] = []

    # Wave 0: Foundation contracts for Data Models, Capabilities, and Integrations
    if spec.models:
        ckey = "foundation:data-models"
        foundation_keys.append(ckey)
        model_names = [m.name for m in spec.models]
        contracts.append({
            "contract_key": ckey,
            "page_key": None,
            "kind": "foundation",
            "title": f"Data models & schema ({', '.join(model_names[:4])})",
            "scope": {
                "models": [m.as_dict() for m in spec.models],
                "element_count": 0,
                "auth": any("user" in m.name.lower() or "role" in m.fields for m in spec.models),
            },
            "constraints": [
                "Use additive, idempotent migrations; never break existing tables.",
                "Export typed schemas/models matching declared fields exactly.",
            ],
            "acceptance_criteria": [
                f"Model '{m.name}' persisted with fields: {', '.join(m.fields.keys())}."
                for m in spec.models
            ],
            "validation_steps": ["Run schema migration and model unit tests."],
            "file_targets": ["src/models/schema.py"],
            "depends_on": [],
            "wave_index": 0,
            "plan_revision": revision,
        })

    cap_contract_by_key: dict[str, str] = {}
    for cap in spec.capabilities:
        ckey = f"capability:{cap.key}"
        cap_contract_by_key[cap.key] = ckey
        foundation_keys.append(ckey)
        contracts.append({
            "contract_key": ckey,
            "page_key": None,
            "kind": "capability",
            "title": f"Capability: {cap.key}",
            "scope": {
                "capability": cap.as_dict(),
                "auth": "auth" in cap.key.lower(),
                "element_count": 0,
            },
            "constraints": [
                "Expose clean reusable middleware/service boundary for downstream pages.",
            ],
            "acceptance_criteria": [f"Capability '{cap.key}' ({cap.description}) passes unit and security checks."],
            "validation_steps": [f"Run tests for capability '{cap.key}'."],
            "file_targets": [f"src/capabilities/{cap.key}.py"],
            "depends_on": ["foundation:data-models"] if spec.models else [],
            "wave_index": 0 if not spec.models else 1,
            "plan_revision": revision,
        })

    integ_contract_by_key: dict[str, str] = {}
    for integ in spec.integrations:
        ckey = f"integration:{integ.key}"
        integ_contract_by_key[integ.key] = ckey
        contracts.append({
            "contract_key": ckey,
            "page_key": None,
            "kind": "integration",
            "title": f"Integration: {integ.key}",
            "scope": {
                "integration": integ.as_dict(),
                "auth": bool(integ.auth),
                "element_count": 0,
            },
            "constraints": [
                "Keep external secrets out of source code; handle timeouts and retries gracefully.",
            ],
            "acceptance_criteria": [
                f"Integration '{integ.key}' ({integ.endpoint or integ.description}) handles success and error responses."
            ],
            "validation_steps": [f"Run mocked integration contract tests for '{integ.key}'."],
            "file_targets": [f"src/integrations/{integ.key}.py"],
            "depends_on": ["foundation:data-models"] if spec.models else [],
            "wave_index": 0 if not spec.models else 1,
            "plan_revision": revision,
        })

    base_page_wave = 0
    if contracts:
        base_page_wave = max(c["wave_index"] for c in contracts) + 1

    # Page contracts ordered by Page Graph topological waves
    node_wave = {n["id"]: int(n["wave_index"]) for n in graph["nodes"]}
    # Build edge-based upstream dependencies for pages
    page_upstream: dict[str, set[str]] = {p.key: set() for p in spec.pages}
    for p in spec.pages:
        if p.parent and p.parent in page_map:
            page_upstream[p.key].add(p.parent)
        for dep in p.depends_on:
            if dep in page_map:
                page_upstream[p.key].add(dep)
    for edge in graph["edges"]:
        if edge["kind"] in {"dependency", "data_flow"}:
            page_upstream[edge["target"]].add(edge["source"])

    ordered_pages = sorted(spec.pages, key=lambda p: (node_wave.get(p.key, 0), p.key))
    for page in ordered_pages:
        ckey = f"page:{page.key}"
        deps: list[str] = []
        # Link to foundation models if page references a model
        if spec.models and page.behaviour.get("model"):
            deps.append("foundation:data-models")
        # Link to auth capability if page requires auth
        if page.auth:
            for cap_k, cap_ckey in cap_contract_by_key.items():
                if "auth" in cap_k.lower() and cap_ckey not in deps:
                    deps.append(cap_ckey)
        # Link to referenced integrations
        beh_text = json.dumps(page.behaviour).lower()
        for ik, ickey in integ_contract_by_key.items():
            if ik.lower() in beh_text and ickey not in deps:
                deps.append(ickey)
        # Link to upstream pages
        for up in sorted(page_upstream.get(page.key, ())):
            up_ckey = f"page:{up}"
            if up_ckey not in deps:
                deps.append(up_ckey)

        merged_tokens = dict(spec.tokens)
        merged_tokens.update(page.tokens_override)
        el_count = sum(len(s.elements) for s in page.sections)

        contracts.append({
            "contract_key": ckey,
            "page_key": page.key,
            "kind": "page",
            "title": f"Page: {page.title} ({page.route})",
            "scope": {
                "page_key": page.key,
                "route": page.route,
                "title": page.title,
                "layout": page.layout,
                "auth": bool(page.auth),
                "sections": [s.as_dict() for s in page.sections],
                "element_count": el_count,
                "states": dict(page.states),
                "behaviour": dict(page.behaviour),
                "tokens": merged_tokens,
            },
            "constraints": [
                f"Match project design tokens (bg={merged_tokens.get('bg')}, accent={merged_tokens.get('accent')}, font={merged_tokens.get('font')}).",
                "Implement all declared sections, elements, and loading/empty/error states.",
                "Do not break existing routes, Kanban, or Development thread APIs.",
            ],
            "acceptance_criteria": _build_page_acceptance(page),
            "validation_steps": _build_page_validations(page),
            "file_targets": _default_file_targets_for_page(page),
            "depends_on": deps,
            "wave_index": base_page_wave + node_wave.get(page.key, 0),
            "plan_revision": revision,
        })

    # Compute routing manifest (mutates each contract with complexity + routing)
    routing_manifest = build_routing_manifest(
        contracts,
        budget=spec.budget,
        settings_row=settings_row,
    )

    # Group waves cleanly
    wave_buckets: dict[int, list[str]] = {}
    for c in contracts:
        wave_buckets.setdefault(int(c["wave_index"]), []).append(c["contract_key"])
    waves = [{"wave": w, "contracts": wave_buckets[w]} for w in sorted(wave_buckets)]

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
    return {
        "workspace_id": workspace_id,
        "plan_revision": revision,
        "contracts": contracts,
        "waves": waves,
        "routing_manifest": routing_manifest,
        "graph_summary": {
            "page_count": len(spec.pages),
            "edge_count": len(graph["edges"]),
            "has_cycle": graph["has_cycle"],
            "readiness": graph["readiness"],
        },
        "elapsed_ms": elapsed_ms,
    }


def format_contract_markdown(contract: dict[str, Any], workspace_id: int) -> str:
    """Render a one-shot ticket contract as structured markdown for KanbanTicket.description."""
    routing = contract.get("routing") or {}
    deps = contract.get("depends_on") or []
    files = contract.get("file_targets") or []
    criteria = contract.get("acceptance_criteria") or []
    validations = contract.get("validation_steps") or []
    constraints = contract.get("constraints") or []

    lines = [
        f"<!-- plan_contract_ref: workspace={workspace_id} contract={contract['contract_key']} rev={contract.get('plan_revision', 1)} wave={contract.get('wave_index', 0)} -->",
        f"## One-Shot Plan Contract: `{contract['contract_key']}`",
        f"- **Complexity / Tier**: `{contract.get('complexity', 'medium')}` -> `{routing.get('backend', '')}/{routing.get('model', '')}`",
        f"- **Wave**: {contract.get('wave_index', 0)}",
        f"- **Depends On**: {', '.join(f'`{d}`' for d in deps) if deps else 'None (ready immediately)'}",
        f"- **File Targets**: {', '.join(f'`{f}`' for f in files) if files else 'Inferred'}",
        "",
        "### Constraints",
        *[f"- {c}" for c in constraints],
        "",
        "### Acceptance Criteria",
        *[f"- [ ] {ac}" for ac in criteria],
        "",
        "### Validation Steps",
        *[f"- `{v}`" for v in validations],
    ]
    return "\n".join(lines)


def persist_and_commit_contracts(
    workspace_id: int,
    *,
    commit_to_kanban: bool = False,
    session: OrmSession | None = None,
) -> dict[str, Any]:
    """Compile the workspace's saved PlanSpec, persist contracts, and optionally commit to Kanban."""
    spec, revision, _ = load_plan_spec(workspace_id, session=session)
    if spec is None:
        raise LookupError(f"No planning engine spec exists for workspace {workspace_id}.")

    def _run(db: OrmSession) -> dict[str, Any]:
        settings_row = db.query(Settings).first()
        compiled = compile_plan_to_contracts(
            spec,
            workspace_id=int(workspace_id),
            revision=revision,
            settings_row=settings_row,
        )

        # Upsert PlanTicketContract rows
        existing_rows = {
            row.contract_key: row
            for row in db.query(PlanTicketContract)
            .filter(PlanTicketContract.workspace_id == int(workspace_id))
            .all()
        }
        active_keys: set[str] = set()
        persisted_rows: dict[str, PlanTicketContract] = {}

        for contract in compiled["contracts"]:
            ckey = contract["contract_key"]
            active_keys.add(ckey)
            row = existing_rows.get(ckey)
            if row is None:
                row = PlanTicketContract(
                    workspace_id=int(workspace_id),
                    contract_key=ckey,
                )
                db.add(row)
            row.plan_revision = revision
            row.page_key = contract.get("page_key")
            row.kind = contract.get("kind", "page")
            row.title = contract["title"]
            row.scope_json = json.dumps(contract["scope"], ensure_ascii=False, sort_keys=True)
            row.constraints_json = json.dumps(contract["constraints"], ensure_ascii=False)
            row.acceptance_criteria_json = json.dumps(contract["acceptance_criteria"], ensure_ascii=False)
            row.validation_steps_json = json.dumps(contract["validation_steps"], ensure_ascii=False)
            row.file_targets_json = json.dumps(contract["file_targets"], ensure_ascii=False)
            row.depends_on_json = json.dumps(contract["depends_on"], ensure_ascii=False)
            row.wave_index = int(contract["wave_index"])
            row.complexity = str(contract.get("complexity") or "medium")
            row.routing_json = json.dumps(contract.get("routing") or {}, ensure_ascii=False, sort_keys=True)
            if row.status not in {"committed", "queued", "running", "completed"}:
                row.status = "compiled"
            persisted_rows[ckey] = row

        # Remove stale compiled contracts that are no longer in the plan
        for stale_key, stale_row in existing_rows.items():
            if stale_key not in active_keys and stale_row.kind != "milestone":
                db.delete(stale_row)
        db.flush()

        committed_tickets: list[dict[str, Any]] = []
        if commit_to_kanban:
            ws = db.get(PlanWorkspace, int(workspace_id))
            if ws is None:
                raise LookupError(f"Plan workspace {workspace_id} not found.")
            if ws.board_provider != "decisions":
                raise ValueError("Committing tickets supports local Decisions boards only.")
            try:
                board_id = int(str(ws.board_key).split(":", 1)[1])
            except (IndexError, ValueError) as exc:
                raise ValueError("Plan workspace is not linked to a local Decisions board.") from exc
            board = db.get(KanbanBoard, board_id)
            if board is None or board.archived:
                raise LookupError("Linked Kanban board not found.")
            lane = next((ln for ln in board.lanes if ln.name.lower() == "backlog"), None) or next(iter(board.lanes), None)
            if lane is None:
                raise ValueError("Linked Kanban board has no lanes.")

            for contract in compiled["contracts"]:
                ckey = contract["contract_key"]
                ext_id = _stable_ticket_key(int(workspace_id), ckey)
                ticket = (
                    db.query(KanbanTicket)
                    .filter(
                        KanbanTicket.source_provider == "plan_engine",
                        KanbanTicket.source_external_id == ext_id,
                    )
                    .first()
                )
                desc = format_contract_markdown(contract, int(workspace_id))
                if ticket is None:
                    ticket = KanbanTicket(
                        lane_id=lane.id,
                        title=contract["title"],
                        description=desc,
                        priority="high" if contract["complexity"] == "high" else "medium",
                        complexity=contract["complexity"],
                        position=len(lane.tickets),
                        linked_project_id=board.default_project_id or ws.project_id,
                        source_provider="plan_engine",
                        source_external_id=ext_id,
                        source_label=f"plan:{ws.board_name}",
                        context_notes=json.dumps({
                            "plan_workspace_id": int(workspace_id),
                            "contract_key": ckey,
                            "plan_revision": revision,
                            "wave_index": contract["wave_index"],
                            "depends_on": contract["depends_on"],
                        }, sort_keys=True),
                    )
                    db.add(ticket)
                    db.flush()
                    action = "created"
                else:
                    ticket.title = contract["title"]
                    ticket.description = desc
                    ticket.complexity = contract["complexity"]
                    action = "updated"

                prow = persisted_rows[ckey]
                prow.kanban_ticket_id = int(ticket.id)
                prow.status = "committed"
                contract["kanban_ticket_id"] = int(ticket.id)
                committed_tickets.append({
                    "contract_key": ckey,
                    "kanban_ticket_id": int(ticket.id),
                    "action": action,
                    "depends_on": contract["depends_on"],
                })

        compiled["committed"] = bool(commit_to_kanban)
        compiled["committed_tickets"] = committed_tickets
        return compiled

    if session is not None:
        result = _run(session)
        session.flush()
        return result

    ensure_planning_engine_tables(default_engine)
    with get_session() as db:
        result = _run(db)
        db.commit()
        return result
