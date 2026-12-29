"""Sketch / Drawing-to-Pencil AI Composer (Phase 4).

Converts rough sketch regions or structured vision descriptions into editable,
Double-Sided Open Pencil Side B layers (Wireframe DSL v2 + .pen nodes) snapped
strictly to the project's DESIGN.md tokens, reusable component primitives,
ui-ux-system mandatory states, and proposed ERD bindings.
"""
from __future__ import annotations

import re
from typing import Any


_SAFE_TYPES = frozenset({
    "heading", "text", "input", "button", "link", "table", "card", "row", "stack", "image", "box",
})


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", str(text or "page").lower()).strip("-")
    return (s if s and s[0].isalpha() else f"p-{s or 'page'}")[:48]


def _quote(text: str) -> str:
    clean = str(text or "").replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ").strip()
    return f'"{clean[:140]}"'


def _propose_erd_binding(label: str, erd_tables: dict[str, list[str]] | None) -> str:
    """Match a sketch control label against real ERD table/column names."""
    if not isinstance(erd_tables, dict) or not label:
        return ""
    low = label.lower()
    for table, cols in erd_tables.items():
        t_low = str(table).lower()
        t_singular = t_low[:-1] if t_low.endswith("s") and len(t_low) > 2 else t_low
        for col in cols or []:
            c_low = str(col).lower()
            if c_low in low and (t_low in low or t_singular in low or len(erd_tables) == 1):
                return f"{table}.{col}"
        if t_low in low or t_singular in low:
            first_col = (cols or ["id"])[0]
            return f"{table}.{first_col}"
    return ""


def compose_sketch_to_pencil(
    *,
    title: str,
    route: str = "",
    template_name: str | None = "site-shell",
    regions: list[dict[str, Any]] | None = None,
    design_tokens: dict[str, Any] | None = None,
    erd_tables: dict[str, list[str]] | None = None,
    sketch_ref: str = "",
) -> dict[str, Any]:
    """Compose a Double-Sided Wireframe DSL v2 + Side B Open Pencil layer list from sketch regions.

    Every composed layer is marked ``change=add`` so the coding agent knows it is newly authored
    content while preserving Side A (Base Template) untouched.
    """
    page_title = str(title or "New Page").strip()[:80] or "New Page"
    page_id = _slug(page_title)
    resolved_route = str(route or f"/{page_id}").strip()
    if not resolved_route.startswith("/"):
        resolved_route = f"/{resolved_route}"

    use_template = bool(template_name and str(template_name).strip().lower() != "none")
    uses_attr = f"uses={_quote(str(template_name).strip())}" if use_template else "uses=none"

    items = regions if isinstance(regions, list) and regions else [
        {"type": "heading", "label": page_title},
        {"type": "card", "label": "Main content", "children": [
            {"type": "text", "label": "Describe the primary content here"},
        ]},
    ]

    dsl_lines: list[str] = [
        f"screen {_quote(page_title)} id={page_id} route={resolved_route} layout=v2 {uses_attr}",
    ]
    indent_base = "  "
    if use_template:
        dsl_lines.append('  content "main"')
        indent_base = "    "

    proposed_bindings: list[dict[str, str]] = []
    pen_nodes: list[dict[str, Any]] = []
    has_data_view = False
    has_empty_state = False

    def _emit(item: dict[str, Any], depth: int) -> dict[str, Any]:
        nonlocal has_data_view, has_empty_state
        raw_type = str(item.get("type") or "text").lower().strip()
        wtype = raw_type if raw_type in _SAFE_TYPES else "box"
        label = str(item.get("label") or wtype.title()).strip()[:120]
        if wtype == "table":
            has_data_view = True
        state = str(item.get("state") or "").strip().lower()
        if state == "empty":
            has_empty_state = True

        erd = str(item.get("erd") or "").strip() or _propose_erd_binding(label, erd_tables)
        if erd:
            proposed_bindings.append({"label": label, "erd": erd})

        attrs = ['change=add']
        if wtype == "button":
            attrs.append(f"variant={item.get('variant') or 'primary'}")
        if wtype in ("card", "stack", "row"):
            attrs.append("w=fill")
        if wtype == "card":
            attrs.extend(['pad="16"', "radius=8", "fill=white"])
        if erd:
            attrs.append(f"erd={_quote(erd)}")
        if state in ("empty", "loading", "error", "denied"):
            attrs.append(f"state={state}")
        if item.get("spec"):
            attrs.append(f"spec={_quote(str(item['spec']))}")

        prefix = indent_base + ("  " * depth)
        dsl_lines.append(f"{prefix}{wtype} {_quote(label)} {' '.join(attrs)}")

        children_raw = item.get("children") if isinstance(item.get("children"), list) else []
        child_nodes = [_emit(ch, depth + 1) for ch in children_raw if isinstance(ch, dict)]
        node_dict: dict[str, Any] = {
            "id": f"sk-{page_id}-{len(pen_nodes) + 1}",
            "type": wtype,
            "name": label,
            "owner": "page",
            "change": "add",
            "erd": erd or None,
            "state": state or "populated",
        }
        if child_nodes:
            node_dict["children"] = child_nodes
        return node_dict

    for entry in items:
        if isinstance(entry, dict):
            pen_nodes.append(_emit(entry, 0))

    # ui-ux-system mandatory state gate: auto-add an editable empty state for tables if missing.
    if has_data_view and not has_empty_state:
        dsl_lines.append(f'{indent_base}text "No items yet" state=empty change=add')
        pen_nodes.append({
            "id": f"sk-{page_id}-empty",
            "type": "text",
            "name": "No items yet",
            "owner": "page",
            "change": "add",
            "state": "empty",
        })

    return {
        "page_id": page_id,
        "title": page_title,
        "route": resolved_route,
        "template": str(template_name).strip() if use_template else "none",
        "sketch_ref": sketch_ref,
        "dsl": "\n".join(dsl_lines) + "\n",
        "side_b_nodes": pen_nodes,
        "proposed_bindings": proposed_bindings,
        "design_contract": design_tokens or {},
    }
