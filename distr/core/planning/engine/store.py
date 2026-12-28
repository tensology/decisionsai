"""Phase 1: Server-side validated persistence for the Planning Engine.

All plan edits pass through ``save_plan_dsl`` or ``apply_plan_patch`` so every
change is parsed, validated across all 4 axes, and persisted atomically to the
normalized relational schema (never bypassing the model).
"""
from __future__ import annotations

import json
import time
from contextlib import contextmanager
from typing import Any, Iterator

from sqlalchemy.orm import Session as OrmSession

from distr.core.db import engine as default_engine, get_session
from distr.core.db.planning_engine import (
    PlanElementNode,
    PlanPageEdge,
    PlanPageNode,
    PlanProjectSpec,
    PlanSectionNode,
    ensure_planning_engine_tables,
)
from distr.core.db.workflow import PlanWorkspace

from .dsl import (
    DEFAULT_DESIGN_TOKENS,
    CapabilitySpec,
    DataModelSpec,
    EdgeSpec,
    ElementSpec,
    FlowSpec,
    IntegrationSpec,
    PageSpec,
    PlanSpec,
    PlanValidationError,
    SectionSpec,
    ValidationIssue,
    parse_dsl,
    serialize_dsl,
    validate_plan_spec,
)


class PlanRevisionConflictError(ValueError):
    """Raised when expected_revision does not match the persisted revision."""


@contextmanager
def _session_scope(session: OrmSession | None = None) -> Iterator[OrmSession]:
    if session is not None:
        yield session
        return
    ensure_planning_engine_tables(default_engine)
    with get_session() as db:
        yield db


def _compute_altitudes(spec: PlanSpec) -> dict[str, int]:
    """Compute hierarchy altitude (0=root, 1=child, 2=grandchild, ...)."""
    parents = {p.key: p.parent for p in spec.pages}
    altitudes: dict[str, int] = {}

    def depth(key: str, seen: set[str]) -> int:
        if key in altitudes:
            return altitudes[key]
        parent = parents.get(key, "")
        if not parent or parent not in parents or parent in seen:
            altitudes[key] = 0
            return 0
        seen.add(key)
        d = depth(parent, seen) + 1
        altitudes[key] = d
        return d

    for p in spec.pages:
        depth(p.key, set())
    return altitudes


def _jload(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        val = json.loads(raw)
        return val if isinstance(val, type(default)) else default
    except Exception:
        return default


def _jdump(val: Any) -> str:
    return json.dumps(val, ensure_ascii=False, sort_keys=True)


def load_plan_spec(
    workspace_id: int,
    *,
    session: OrmSession | None = None,
) -> tuple[PlanSpec | None, int, str]:
    """Reconstruct a PlanSpec from normalized DB tables.

    Returns ``(spec, revision, dsl_source)``. Returns ``(None, 0, "")`` if no
    engine spec has been persisted for the workspace yet.
    """
    with _session_scope(session) as db:
        row = (
            db.query(PlanProjectSpec)
            .filter(PlanProjectSpec.workspace_id == int(workspace_id))
            .first()
        )
        if row is None:
            return None, 0, ""

        tokens = dict(DEFAULT_DESIGN_TOKENS)
        tokens.update(_jload(row.tokens_json, {}))

        capabilities = [
            CapabilitySpec(
                key=str(c.get("key") or ""),
                description=str(c.get("description") or ""),
                props=dict(c.get("props") or {}),
            )
            for c in _jload(row.capabilities_json, [])
            if isinstance(c, dict)
        ]
        integrations = [
            IntegrationSpec(
                key=str(i.get("key") or ""),
                description=str(i.get("description") or ""),
                endpoint=str(i.get("endpoint") or ""),
                auth=str(i.get("auth") or ""),
                props=dict(i.get("props") or {}),
            )
            for i in _jload(row.integrations_json, [])
            if isinstance(i, dict)
        ]
        models = [
            DataModelSpec(
                name=str(m.get("name") or ""),
                fields=dict(m.get("fields") or {}),
            )
            for m in _jload(row.models_json, [])
            if isinstance(m, dict)
        ]
        flows = [
            FlowSpec(
                name=str(f.get("name") or ""),
                steps=[str(s) for s in (f.get("steps") or [])],
            )
            for f in _jload(row.flows_json, [])
            if isinstance(f, dict)
        ]

        pages: list[PageSpec] = []
        for prow in sorted(row.pages, key=lambda p: (p.sort_order, p.id)):
            sections: list[SectionSpec] = []
            for srow in sorted(prow.sections, key=lambda s: (s.sort_order, s.id)):
                elements = [
                    ElementSpec(
                        key=erow.element_key,
                        kind=erow.kind,
                        label=erow.label or "",
                        props=_jload(erow.props_json, {}),
                        states=_jload(erow.states_json, {}),
                        target_route=erow.target_route or "",
                        binding=erow.binding or "",
                    )
                    for erow in sorted(srow.elements, key=lambda e: (e.sort_order, e.id))
                ]
                sections.append(
                    SectionSpec(
                        key=srow.section_key,
                        title=srow.title or "",
                        layout=srow.layout or "stack",
                        props=_jload(srow.props_json, {}),
                        elements=elements,
                    )
                )
            pages.append(
                PageSpec(
                    key=prow.page_key,
                    route=prow.route or "/",
                    title=prow.title or prow.page_key,
                    parent=prow.parent_page_key or "",
                    auth=bool(prow.auth_required),
                    layout=prow.layout or "stack",
                    tokens_override=_jload(prow.tokens_override_json, {}),
                    states=_jload(prow.states_json, {}),
                    behaviour=_jload(prow.behaviour_json, {}),
                    acceptance=_jload(prow.acceptance_json, []),
                    validations=_jload(prow.validation_json, []),
                    depends_on=_jload(prow.depends_on_json, []),
                    file_targets=_jload(prow.file_targets_json, []),
                    sections=sections,
                )
            )

        edges = [
            EdgeSpec(
                source=erow.source_page_key,
                target=erow.target_page_key,
                kind=erow.edge_kind or "navigation",
                label=erow.label or "",
                payload=_jload(erow.payload_json, {}),
            )
            for erow in sorted(row.edges, key=lambda e: e.id)
        ]

        spec = PlanSpec(
            name=row.name or "Untitled Plan",
            tokens=tokens,
            capabilities=capabilities,
            integrations=integrations,
            models=models,
            flows=flows,
            budget=_jload(row.budget_json, {}),
            pages=pages,
            edges=edges,
        )
        return spec, int(row.revision or 1), row.dsl_source or serialize_dsl(spec)


def save_plan_dsl(
    workspace_id: int,
    dsl_source: str,
    *,
    expected_revision: int | None = None,
    dry_run: bool = False,
    session: OrmSession | None = None,
) -> dict[str, Any]:
    """Parse, validate, and atomically persist Planning DSL for a workspace.

    Raises:
      LookupError: workspace does not exist
      DslParseError: DSL syntax error
      PlanValidationError: one or more severity='error' validation issues
      PlanRevisionConflictError: optimistic lock mismatch
    """
    t0 = time.perf_counter()
    spec = parse_dsl(dsl_source)
    issues = validate_plan_spec(spec)
    errors = [i for i in issues if i.severity == "error"]
    if errors:
        raise PlanValidationError(errors)

    canonical_dsl = serialize_dsl(spec)
    altitudes = _compute_altitudes(spec)

    if dry_run:
        return {
            "workspace_id": int(workspace_id),
            "dry_run": True,
            "valid": True,
            "spec": spec.as_dict(),
            "dsl_source": canonical_dsl,
            "issues": [i.as_dict() for i in issues],
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
        }

    with _session_scope(session) as db:
        ws = db.get(PlanWorkspace, int(workspace_id))
        if ws is None:
            raise LookupError(f"Plan workspace {workspace_id} not found.")

        row = (
            db.query(PlanProjectSpec)
            .filter(PlanProjectSpec.workspace_id == int(workspace_id))
            .first()
        )
        if row is None:
            if expected_revision is not None and expected_revision != 0:
                raise PlanRevisionConflictError(
                    f"Expected revision {expected_revision}, but plan has not been initialized."
                )
            row = PlanProjectSpec(workspace_id=int(workspace_id), revision=1)
            db.add(row)
            db.flush()
        else:
            if expected_revision is not None and int(row.revision) != int(expected_revision):
                raise PlanRevisionConflictError(
                    f"Revision conflict: expected {expected_revision}, current is {row.revision}."
                )
            row.revision = int(row.revision or 0) + 1
            # Clear children cleanly before inserting validated replacement
            row.pages.clear()
            row.edges.clear()
            db.flush()

        row.name = spec.name
        row.dsl_source = canonical_dsl
        row.tokens_json = _jdump(spec.tokens)
        row.capabilities_json = _jdump([c.as_dict() for c in spec.capabilities])
        row.integrations_json = _jdump([i.as_dict() for i in spec.integrations])
        row.models_json = _jdump([m.as_dict() for m in spec.models])
        row.flows_json = _jdump([f.as_dict() for f in spec.flows])
        row.budget_json = _jdump(spec.budget)

        for p_idx, page in enumerate(spec.pages):
            pnode = PlanPageNode(
                project_spec_id=row.id,
                workspace_id=int(workspace_id),
                page_key=page.key,
                title=page.title or page.key,
                route=page.route,
                parent_page_key=page.parent or None,
                altitude=altitudes.get(page.key, 0),
                auth_required=bool(page.auth),
                layout=page.layout or "stack",
                tokens_override_json=_jdump(page.tokens_override),
                behaviour_json=_jdump(page.behaviour),
                states_json=_jdump(page.states),
                acceptance_json=_jdump(page.acceptance),
                validation_json=_jdump(page.validations),
                depends_on_json=_jdump(page.depends_on),
                file_targets_json=_jdump(page.file_targets),
                sort_order=p_idx,
            )
            for s_idx, sec in enumerate(page.sections):
                snode = PlanSectionNode(
                    section_key=sec.key,
                    title=sec.title or "",
                    layout=sec.layout or "stack",
                    props_json=_jdump(sec.props),
                    sort_order=s_idx,
                )
                for e_idx, el in enumerate(sec.elements):
                    snode.elements.append(
                        PlanElementNode(
                            element_key=el.key,
                            kind=el.kind,
                            label=el.label or "",
                            props_json=_jdump(el.props),
                            states_json=_jdump(el.states),
                            target_route=el.target_route or None,
                            binding=el.binding or None,
                            sort_order=e_idx,
                        )
                    )
                pnode.sections.append(snode)
            row.pages.append(pnode)

        for edge in spec.edges:
            row.edges.append(
                PlanPageEdge(
                    project_spec_id=row.id,
                    workspace_id=int(workspace_id),
                    source_page_key=edge.source,
                    target_page_key=edge.target,
                    edge_kind=edge.kind,
                    label=edge.label or "",
                    payload_json=_jdump(edge.payload),
                )
            )

        elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
        telemetry = _jload(row.telemetry_json, {})
        telemetry["last_save_ms"] = elapsed_ms
        telemetry["page_count"] = len(spec.pages)
        telemetry["edge_count"] = len(spec.edges)
        telemetry["warning_count"] = sum(1 for i in issues if i.severity == "warning")
        row.telemetry_json = _jdump(telemetry)

        if session is None:
            db.commit()
        else:
            db.flush()

        return {
            "workspace_id": int(workspace_id),
            "revision": int(row.revision),
            "dry_run": False,
            "valid": True,
            "spec": spec.as_dict(),
            "dsl_source": canonical_dsl,
            "issues": [i.as_dict() for i in issues],
            "elapsed_ms": elapsed_ms,
        }


def apply_plan_patch(
    workspace_id: int,
    mutation: dict[str, Any],
    *,
    expected_revision: int | None = None,
    session: OrmSession | None = None,
) -> dict[str, Any]:
    """Apply a structured server-side mutation through the DSL validation gate.

    Supported actions:
      - ``set_tokens``: ``{tokens: {...}}``
      - ``upsert_page``: ``{page: {...}}``
      - ``remove_page``: ``{page_key: "..."}``
      - ``add_edge``: ``{source, target, kind, label?}``
      - ``remove_edge``: ``{source, target, kind?}``
      - ``set_budget``: ``{budget: {...}}``
    """
    spec, rev, _ = load_plan_spec(workspace_id, session=session)
    if spec is None:
        raise LookupError(f"No planning engine spec exists for workspace {workspace_id}.")
    if expected_revision is not None and rev != expected_revision:
        raise PlanRevisionConflictError(f"Revision conflict: expected {expected_revision}, current is {rev}.")

    action = str(mutation.get("action") or "").strip().lower()
    if action == "set_tokens":
        spec.tokens.update({str(k): str(v) for k, v in (mutation.get("tokens") or {}).items()})
    elif action == "set_budget":
        spec.budget.update(dict(mutation.get("budget") or {}))
    elif action == "upsert_page":
        pdata = mutation.get("page") or {}
        key = str(pdata.get("key") or "").strip()
        route = str(pdata.get("route") or "").strip()
        new_page = PageSpec(
            key=key,
            route=route,
            title=str(pdata.get("title") or key),
            parent=str(pdata.get("parent") or ""),
            auth=bool(pdata.get("auth", False)),
            layout=str(pdata.get("layout") or "stack"),
            tokens_override=dict(pdata.get("tokens_override") or {}),
            states=dict(pdata.get("states") or {}),
            behaviour=dict(pdata.get("behaviour") or {}),
            acceptance=list(pdata.get("acceptance") or []),
            validations=list(pdata.get("validations") or []),
            depends_on=list(pdata.get("depends_on") or []),
            file_targets=list(pdata.get("file_targets") or []),
            sections=[
                SectionSpec(
                    key=str(s.get("key") or f"sec_{i}"),
                    title=str(s.get("title") or ""),
                    layout=str(s.get("layout") or "stack"),
                    props=dict(s.get("props") or {}),
                    elements=[
                        ElementSpec(
                            key=str(e.get("key") or f"el_{j}"),
                            kind=str(e.get("kind") or "text"),
                            label=str(e.get("label") or ""),
                            props=dict(e.get("props") or {}),
                            states=dict(e.get("states") or {}),
                            target_route=str(e.get("target_route") or ""),
                            binding=str(e.get("binding") or ""),
                        )
                        for j, e in enumerate(s.get("elements") or [], start=1)
                    ],
                )
                for i, s in enumerate(pdata.get("sections") or [], start=1)
            ],
        )
        replaced = False
        for idx, existing in enumerate(spec.pages):
            if existing.key == key:
                spec.pages[idx] = new_page
                replaced = True
                break
        if not replaced:
            spec.pages.append(new_page)
    elif action == "remove_page":
        key = str(mutation.get("page_key") or "").strip()
        spec.pages = [p for p in spec.pages if p.key != key]
        spec.edges = [e for e in spec.edges if e.source != key and e.target != key]
    elif action == "add_edge":
        spec.edges.append(
            EdgeSpec(
                source=str(mutation.get("source") or ""),
                target=str(mutation.get("target") or ""),
                kind=str(mutation.get("kind") or "navigation"),
                label=str(mutation.get("label") or ""),
                payload=dict(mutation.get("payload") or {}),
            )
        )
    elif action == "remove_edge":
        src = str(mutation.get("source") or "")
        tgt = str(mutation.get("target") or "")
        kind = str(mutation.get("kind") or "")
        spec.edges = [
            e for e in spec.edges
            if not (e.source == src and e.target == tgt and (not kind or e.kind == kind))
        ]
    else:
        raise ValueError(f"Unsupported plan patch action: {action!r}")

    return save_plan_dsl(
        workspace_id,
        serialize_dsl(spec),
        expected_revision=rev,
        session=session,
    )
