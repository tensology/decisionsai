"""Phase 2: Page Graph, altitude layers, topological waves, and node drill-down.

Projects a validated PlanSpec into a directed Page Graph where:
  - nodes = pages with altitude (hierarchy depth), state coverage, and layout coords
  - edges = navigation, link, data_flow, auth_gate, dependency, and parent links
  - waves = dependency-ordered execution waves for parallel/gated execution
"""
from __future__ import annotations

from collections import defaultdict, deque
from typing import Any

from .dsl import PageSpec, PlanSpec, validate_plan_spec

NODE_WIDTH = 228
NODE_HEIGHT = 128
GAP_X = 64
GAP_Y = 72


def _compute_altitudes(pages: list[PageSpec]) -> dict[str, int]:
    parents = {p.key: p.parent for p in pages}
    memo: dict[str, int] = {}

    def depth(key: str, seen: set[str]) -> int:
        if key in memo:
            return memo[key]
        parent = parents.get(key, "")
        if not parent or parent not in parents or parent in seen:
            memo[key] = 0
            return 0
        seen.add(key)
        d = depth(parent, seen) + 1
        memo[key] = d
        return d

    for p in pages:
        depth(p.key, set())
    return memo


def _collect_edges(spec: PlanSpec) -> list[dict[str, Any]]:
    """Merge explicit edges, parent hierarchy, element links, flows, and depends_on."""
    page_keys = {p.key for p in spec.pages}
    route_to_key = {p.route: p.key for p in spec.pages if p.route}
    seen: set[tuple[str, str, str]] = set()
    edges: list[dict[str, Any]] = []

    def add_edge(source: str, target: str, kind: str, label: str = "", payload: dict[str, Any] | None = None, implicit: bool = False) -> None:
        if source not in page_keys or target not in page_keys or source == target:
            return
        sig = (source, target, kind)
        if sig in seen:
            return
        seen.add(sig)
        edges.append({
            "id": f"{source}--{kind}-->{target}",
            "source": source,
            "target": target,
            "kind": kind,
            "label": label,
            "payload": dict(payload or {}),
            "implicit": implicit,
        })

    # 1. Explicit edges
    for e in spec.edges:
        add_edge(e.source, e.target, e.kind, e.label, e.payload, implicit=False)

    # 2. Parent hierarchy edges
    for p in spec.pages:
        if p.parent and p.parent in page_keys:
            add_edge(p.parent, p.key, "parent", "child", implicit=True)

    # 3. Element target_route links
    for p in spec.pages:
        for sec in p.sections:
            for el in sec.elements:
                if el.target_route and el.target_route in route_to_key:
                    target_key = route_to_key[el.target_route]
                    add_edge(p.key, target_key, "link", el.label or el.kind, {"element": el.key}, implicit=True)

    # 4. Cross-page flows
    for flow in spec.flows:
        for a, b in zip(flow.steps, flow.steps[1:]):
            add_edge(a, b, "navigation", f"flow:{flow.name}", {"flow": flow.name}, implicit=True)

    # 5. Explicit page dependencies (dep -> page means dep must complete before page)
    for p in spec.pages:
        for dep in p.depends_on:
            add_edge(dep, p.key, "dependency", "requires", implicit=True)

    return edges


def _compute_dependency_waves(pages: list[PageSpec], edges: list[dict[str, Any]]) -> tuple[dict[str, int], list[list[str]], bool]:
    """Kahn's topological sort producing parallel execution waves.

    Returns ``(page_wave_map, waves_list, has_cycle)``.
    """
    keys = [p.key for p in pages]
    key_set = set(keys)
    prereqs: dict[str, set[str]] = {k: set() for k in keys}
    dependents: dict[str, set[str]] = {k: set() for k in keys}

    for p in pages:
        if p.parent and p.parent in key_set and p.parent != p.key:
            prereqs[p.key].add(p.parent)
            dependents[p.parent].add(p.key)
        for dep in p.depends_on:
            if dep in key_set and dep != p.key:
                prereqs[p.key].add(dep)
                dependents[dep].add(p.key)

    for e in edges:
        if e["kind"] in {"dependency", "data_flow"}:
            src, tgt = e["source"], e["target"]
            if src in key_set and tgt in key_set and src != tgt:
                prereqs[tgt].add(src)
                dependents[src].add(tgt)

    indegree = {k: len(prereqs[k]) for k in keys}
    queue = deque([k for k in keys if indegree[k] == 0])
    wave_of: dict[str, int] = {}
    waves: list[list[str]] = []

    while queue:
        wave_idx = len(waves)
        current_wave: list[str] = []
        for _ in range(len(queue)):
            node = queue.popleft()
            wave_of[node] = wave_idx
            current_wave.append(node)
        waves.append(current_wave)
        next_ready: list[str] = []
        for node in current_wave:
            for nxt in sorted(dependents[node]):
                indegree[nxt] -= 1
                if indegree[nxt] == 0:
                    next_ready.append(nxt)
        for nr in next_ready:
            queue.append(nr)

    has_cycle = len(wave_of) < len(keys)
    if has_cycle:
        fallback_wave = len(waves)
        remaining = [k for k in keys if k not in wave_of]
        for k in remaining:
            wave_of[k] = fallback_wave
        waves.append(remaining)

    return wave_of, waves, has_cycle


def _axis_readiness(spec: PlanSpec, edges: list[dict[str, Any]]) -> dict[str, int]:
    """Compute 0-100 readiness scores for each of the four axes."""
    total_pages = max(1, len(spec.pages))

    # Axis 1: Sitemap connectivity
    if len(spec.pages) <= 1:
        sitemap_score = 100 if spec.pages else 0
    else:
        connected = {e["source"] for e in edges} | {e["target"] for e in edges}
        sitemap_score = round((len(connected) / total_pages) * 100)

    # Axis 2: Page / Element layer (sections + loading/empty/error states)
    el_points = 0.0
    for p in spec.pages:
        sec_part = 0.5 if p.sections and any(s.elements for s in p.sections) else 0.0
        state_hits = sum(1 for s in ("loading", "empty", "error") if s in p.states)
        el_points += sec_part + (state_hits / 3.0) * 0.5
    elements_score = round((el_points / total_pages) * 100)

    # Axis 3: Design / Visual system
    required_tokens = ("bg", "panel", "accent", "text", "font", "radius")
    token_hits = sum(1 for t in required_tokens if spec.tokens.get(t))
    design_score = round((token_hits / len(required_tokens)) * 100)

    # Axis 4: Behaviour / Data / Integrations / Acceptance
    beh_points = 0.0
    for p in spec.pages:
        has_api_or_model = 0.4 if (p.behaviour.get("api") or p.behaviour.get("model")) else 0.0
        has_accept = 0.3 if p.acceptance else 0.0
        has_validate = 0.3 if p.validations else 0.0
        beh_points += has_api_or_model + has_accept + has_validate
    behaviour_score = round((beh_points / total_pages) * 100)

    return {
        "sitemap": sitemap_score,
        "elements": elements_score,
        "design": design_score,
        "behaviour": behaviour_score,
        "overall": round((sitemap_score + elements_score + design_score + behaviour_score) / 4),
    }


def build_page_graph(spec: PlanSpec) -> dict[str, Any]:
    """Build the complete Page Graph with altitude layers, layout, waves, and diagnostics."""
    altitudes = _compute_altitudes(spec.pages)
    edges = _collect_edges(spec)
    wave_of, waves, has_cycle = _compute_dependency_waves(spec.pages, edges)
    issues = validate_plan_spec(spec)

    # Group pages by altitude for clean top-down overview map layout
    by_altitude: dict[int, list[PageSpec]] = defaultdict(list)
    for page in spec.pages:
        by_altitude[altitudes.get(page.key, 0)].append(page)

    nodes: list[dict[str, Any]] = []
    max_width = 0
    max_height = 0
    for alt in sorted(by_altitude):
        row_pages = by_altitude[alt]
        for col_idx, page in enumerate(row_pages):
            x = 40 + col_idx * (NODE_WIDTH + GAP_X)
            y = 40 + alt * (NODE_HEIGHT + GAP_Y)
            max_width = max(max_width, x + NODE_WIDTH + 40)
            max_height = max(max_height, y + NODE_HEIGHT + 40)
            element_count = sum(len(sec.elements) for sec in page.sections)
            missing_states = [s for s in ("loading", "empty", "error") if s not in page.states]
            nodes.append({
                "id": page.key,
                "title": page.title or page.key,
                "route": page.route,
                "parent": page.parent,
                "altitude": alt,
                "wave_index": wave_of.get(page.key, 0),
                "auth": bool(page.auth),
                "layout": page.layout,
                "section_count": len(page.sections),
                "element_count": element_count,
                "states_defined": sorted(page.states.keys()),
                "missing_states": missing_states,
                "has_behaviour": bool(page.behaviour),
                "has_acceptance": bool(page.acceptance),
                "depends_on": list(page.depends_on),
                "file_targets": list(page.file_targets),
                "x": x,
                "y": y,
                "width": NODE_WIDTH,
                "height": NODE_HEIGHT,
            })

    alt_levels = sorted(by_altitude.keys())
    return {
        "project_name": spec.name,
        "nodes": nodes,
        "edges": edges,
        "waves": [{"wave": idx, "pages": w} for idx, w in enumerate(waves)],
        "altitudes": [
            {"altitude": alt, "label": "Root" if alt == 0 else f"Level {alt}", "count": len(by_altitude[alt])}
            for alt in alt_levels
        ],
        "has_cycle": has_cycle,
        "canvas": {"width": max(640, max_width), "height": max(320, max_height)},
        "readiness": _axis_readiness(spec, edges),
        "diagnostics": [i.as_dict() for i in issues],
        "flows": [f.as_dict() for f in spec.flows],
    }


def drill_down_node(spec: PlanSpec, page_key: str) -> dict[str, Any]:
    """Return deep drill-down details for a single page in the Page Graph."""
    page = next((p for p in spec.pages if p.key == page_key), None)
    if page is None:
        raise LookupError(f"Page {page_key!r} not found in plan.")

    graph = build_page_graph(spec)
    node_meta = next(n for n in graph["nodes"] if n["id"] == page_key)
    incoming = [e for e in graph["edges"] if e["target"] == page_key]
    outgoing = [e for e in graph["edges"] if e["source"] == page_key]
    merged_tokens = dict(spec.tokens)
    merged_tokens.update(page.tokens_override)

    ref_models = [
        m.as_dict()
        for m in spec.models
        if m.name.lower() in str(page.behaviour.get("model") or "").lower()
    ]

    return {
        "node": node_meta,
        "page": page.as_dict(),
        "resolved_tokens": merged_tokens,
        "incoming_edges": incoming,
        "outgoing_edges": outgoing,
        "linked_models": ref_models,
        "capabilities": [c.as_dict() for c in spec.capabilities],
        "integrations": [i.as_dict() for i in spec.integrations],
    }
