"""DOM-to-OpenPencil scene compiler, persistence helpers, and scene diff engine.

Compiles captured DOM element maps (planning/<screen_id>.elements.json) into
structured OpenPencil-compatible .pen JSON scenes, persists them alongside a
baseline snapshot in planning/scenes/, and computes structured visual diffs
with file:line source provenance for the Plan Agent.

Note: This module is intentionally separate from distr/core/open_pencil/reader.py
so the read-only fail-closed @open-pencil/cli inspection bridge remains untouched.
"""
from __future__ import annotations

import copy
import hashlib
import html as _html
import json
import os
import re
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from distr.core.planning.dom_inspector import (
    _clean_source_hint,
    enrich_element_sources,
    normalize_element_map,
)

_SCREEN_RE = re.compile(r"^[A-Za-z][\w-]{0,63}$")
_PX_RE = re.compile(r"(-?\d+(?:\.\d+)?)px", re.IGNORECASE)
_RGB_RE = re.compile(
    r"rgba?\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})(?:\s*,\s*([0-9.]+))?\s*\)",
    re.IGNORECASE,
)
_HEX_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")

_CONTAINER_TAGS = {
    "header", "nav", "main", "section", "form", "article", "aside", "footer",
    "div", "ul", "ol", "table", "fieldset", "dialog",
}
_TEXT_TAGS = {
    "h1", "h2", "h3", "h4", "h5", "h6", "p", "a", "label", "span",
    "li", "small", "strong", "em", "code", "th", "td", "figcaption",
    "blockquote", "legend",
}
_COMPONENT_TAGS = {"button", "input", "select", "textarea"}
_COMPONENT_ROLES = {"button", "tab", "checkbox", "radio", "switch", "textbox", "combobox", "searchbox"}
_MEDIA_TAGS = {"img", "svg", "video", "canvas", "picture"}
_UNSUPPORTED_TAGS = {"canvas", "iframe", "object", "embed"}
_ROUTE_META_RE = re.compile(
    r"^(?:route\s*:\s*/|page\s*:\s*|generated from decisionsai|screen_id\s*:|role\s*=\s*)",
    re.IGNORECASE,
)

_MOVE_RESIZE_THRESHOLD_PX = 2.0


def _is_route_metadata_element(el: dict[str, Any]) -> bool:
    """Exclude route-metadata banners/labels from artwork nodes."""
    if not isinstance(el, dict):
        return False
    if el.get("route_metadata") is True or str(el.get("kind") or "").lower() == "route_metadata":
        return True
    role = str(el.get("role") or "").lower()
    if role == "route-metadata":
        return True
    text = str(el.get("text") or "").strip()
    if text and _ROUTE_META_RE.match(text):
        return True
    return False


def _detect_flattened_image_scene(top_nodes: list[dict[str, Any]], vp: dict[str, Any]) -> dict[str, Any] | None:
    """Reject a screen flattened to a single full-viewport image by emitting an explicit repair item."""
    if len(top_nodes) != 1:
        return None
    only = top_nodes[0]
    if only.get("children"):
        return None
    tag = str((only.get("provenance") or {}).get("tag") or "").lower()
    is_img = tag in {"img", "picture", "canvas"} or bool(only.get("src") or only.get("imageUrl"))
    if not is_img:
        return None
    vw = max(1.0, float(vp.get("width") or 1280))
    vh = max(1.0, float(vp.get("height") or 720))
    area_ratio = (float(only.get("width") or 0) * float(only.get("height") or 0)) / (vw * vh)
    if area_ratio >= 0.85:
        return {
            "id": str(only.get("id") or "root-image"),
            "status": "repair_required",
            "reason": "flattened_screen_image_forbidden",
        }
    return None


def _validate_screen_id(screen_id: str) -> str:
    sid = str(screen_id or "").strip()
    if not _SCREEN_RE.fullmatch(sid):
        raise ValueError("Invalid screen_id.")
    return sid


def _parse_px(value: Any, default: float = 0.0) -> float:
    text = str(value or "").strip()
    if not text:
        return default
    m = _PX_RE.search(text)
    if m:
        try:
            return round(float(m.group(1)), 2)
        except ValueError:
            return default
    try:
        return round(float(text), 2)
    except ValueError:
        return default


def _parse_padding(value: Any) -> dict[str, float]:
    text = str(value or "").strip()
    if not text:
        return {"top": 0.0, "right": 0.0, "bottom": 0.0, "left": 0.0}
    nums = [round(float(m.group(1)), 2) for m in _PX_RE.finditer(text)]
    if not nums:
        return {"top": 0.0, "right": 0.0, "bottom": 0.0, "left": 0.0}
    if len(nums) == 1:
        t = r = b = l = nums[0]
    elif len(nums) == 2:
        t = b = nums[0]
        r = l = nums[1]
    elif len(nums) == 3:
        t, r, b = nums[0], nums[1], nums[2]
        l = r
    else:
        t, r, b, l = nums[0], nums[1], nums[2], nums[3]
    return {"top": t, "right": r, "bottom": b, "left": l}


def _normalize_color(value: Any) -> str:
    """Normalize CSS color to hex (#rrggbb) or rgba(...) string; empty if transparent."""
    text = str(value or "").strip()
    if not text or text.lower() in {"transparent", "none", "initial", "inherit", "currentcolor"}:
        return ""
    if _HEX_RE.fullmatch(text):
        low = text.lower()
        if len(low) == 4:
            return f"#{low[1]*2}{low[2]*2}{low[3]*2}"
        return low
    m = _RGB_RE.fullmatch(text)
    if m:
        r = max(0, min(255, int(m.group(1))))
        g = max(0, min(255, int(m.group(2))))
        b = max(0, min(255, int(m.group(3))))
        alpha_raw = m.group(4)
        if alpha_raw is not None:
            try:
                alpha = float(alpha_raw)
            except ValueError:
                alpha = 1.0
            if alpha <= 0.01:
                return ""
            if alpha < 0.99:
                return f"rgba({r}, {g}, {b}, {round(alpha, 2)})"
        return f"#{r:02x}{g:02x}{b:02x}"
    return text[:40]


def _make_fills(color_raw: Any) -> list[dict[str, Any]]:
    color = _normalize_color(color_raw)
    if not color:
        return []
    return [{"type": "SOLID", "color": color}]


def _rect_contains(outer: dict[str, float], inner: dict[str, float], tol: float = 2.0) -> bool:
    return (
        outer["x"] - tol <= inner["x"]
        and outer["y"] - tol <= inner["y"]
        and outer["x"] + outer["w"] + tol >= inner["x"] + inner["w"]
        and outer["y"] + outer["h"] + tol >= inner["y"] + inner["h"]
    )


def _infer_layout_mode(
    tag: str,
    display: str,
    children_rects: list[dict[str, float]],
) -> str:
    disp = str(display or "").lower()
    if len(children_rects) >= 2:
        xs = [r["x"] for r in children_rects]
        ys = [r["y"] for r in children_rects]
        span_x = max(xs) - min(xs)
        span_y = max(ys) - min(ys)
        if "flex" in disp or "grid" in disp:
            return "HORIZONTAL" if span_x > span_y else "VERTICAL"
        if span_x > span_y and span_y <= 16:
            return "HORIZONTAL"
        if span_y > 4:
            return "VERTICAL"
    if "flex" in disp or "grid" in disp:
        if tag in {"nav", "header"}:
            return "HORIZONTAL"
        return "VERTICAL"
    if tag in {"nav", "header"} and children_rects:
        return "HORIZONTAL"
    if children_rects:
        return "VERTICAL"
    return "NONE"


def _node_display_name(tag: str, text: str, role: str, index: int) -> str:
    label_tag = (role or tag or "node").upper()
    snippet = re.sub(r"\s+", " ", str(text or "")).strip()[:36]
    if snippet:
        return f"{label_tag}: {snippet}"
    return f"{label_tag} #{index}"


def _classify_node_type(tag: str, role: str, has_children: bool) -> str:
    if has_children or tag in _CONTAINER_TAGS:
        return "FRAME"
    if tag in _COMPONENT_TAGS or role in _COMPONENT_ROLES:
        return "COMPONENT"
    if tag in _MEDIA_TAGS:
        return "RECTANGLE"
    if tag in _TEXT_TAGS:
        return "TEXT"
    return "RECTANGLE"


def _collect_design_tokens(elements: list[dict[str, Any]]) -> dict[str, list[str]]:
    colors_seen: list[str] = []
    colors_set: set[str] = set()
    font_sizes: set[float] = set()
    spacings: set[float] = set()
    radii: set[float] = set()

    for el in elements:
        st = el.get("styles") if isinstance(el.get("styles"), dict) else {}
        for key in ("color", "bg"):
            col = _normalize_color(st.get(key))
            if col and col not in colors_set:
                colors_set.add(col)
                colors_seen.append(col)
        fs = _parse_px(st.get("fontSize"), 0.0)
        if fs > 0:
            font_sizes.add(fs)
        gap = _parse_px(st.get("gap"), 0.0)
        if gap > 0:
            spacings.add(gap)
        pad = _parse_padding(st.get("padding"))
        for val in pad.values():
            if val > 0:
                spacings.add(val)
        rad = _parse_px(st.get("radius"), 0.0)
        if rad > 0:
            radii.add(rad)

    def _fmt_px(val: float) -> str:
        return f"{int(val)}px" if float(val).is_integer() else f"{val}px"

    return {
        "colors": colors_seen[:32],
        "font_sizes": [_fmt_px(v) for v in sorted(font_sizes)][:24],
        "spacing": [_fmt_px(v) for v in sorted(spacings)][:24],
        "radii": [_fmt_px(v) for v in sorted(radii)][:16],
    }


def _count_nodes(node: dict[str, Any]) -> int:
    total = 1
    for child in node.get("children") or []:
        if isinstance(child, dict):
            total += _count_nodes(child)
    return total


def compile_dom_to_pen_scene(
    element_map: dict[str, Any] | None,
    *,
    screen_id: str,
    label: str = "",
    route: str = "",
    source_file: str = "",
    state: str = "populated",
    permissions: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compile a captured DOM elements map into an OpenPencil-compatible .pen scene document."""
    sid = re.sub(r"[^A-Za-z0-9_-]", "", str(screen_id or "screen"))[:64] or "screen"
    raw_elements = (element_map or {}).get("elements") if isinstance(element_map, dict) else []
    raw_by_idx: dict[int, dict[str, Any]] = {}
    filtered_raw: list[dict[str, Any]] = []
    if isinstance(raw_elements, list):
        for raw_el in raw_elements:
            if not isinstance(raw_el, dict) or _is_route_metadata_element(raw_el):
                continue
            raw_by_idx[len(filtered_raw)] = raw_el
            filtered_raw.append(raw_el)
    clean_map = dict(element_map) if isinstance(element_map, dict) else {}
    clean_map["elements"] = filtered_raw
    norm = normalize_element_map(clean_map, source_file=source_file)
    vp = norm["viewport"]
    elements = norm["elements"]
    resolved_source = str(source_file or norm.get("source_file") or "").strip()
    page_name = str(label or sid).strip()
    repair_items: list[dict[str, Any]] = []

    # Build containment tree using bounding boxes + original DOM z-order.
    # Each item tracks its original index, rect, and area.
    indexed: list[dict[str, Any]] = []
    for idx, el in enumerate(elements):
        rect = el["rect"]
        area = float(rect["w"]) * float(rect["h"])
        indexed.append({
            "idx": idx,
            "el": el,
            "rect": rect,
            "area": area,
            "is_container_tag": el["tag"] in _CONTAINER_TAGS,
        })

    children_by_parent: dict[int | None, list[int]] = {None: []}
    for i in range(len(indexed)):
        children_by_parent[i] = []

    for child_i, child in enumerate(indexed):
        best_parent: int | None = None
        best_area = float("inf")
        for cand_i, cand in enumerate(indexed):
            if cand_i == child_i:
                continue
            if not cand["is_container_tag"]:
                continue
            if not _rect_contains(cand["rect"], child["rect"]):
                continue
            # Strictly larger area, or equal area with earlier DOM order when child is not a container.
            if cand["area"] > child["area"] or (
                cand["area"] == child["area"]
                and cand["idx"] < child["idx"]
                and not child["is_container_tag"]
            ):
                if cand["area"] < best_area or (
                    cand["area"] == best_area
                    and best_parent is not None
                    and cand["idx"] > indexed[best_parent]["idx"]
                ):
                    best_area = cand["area"]
                    best_parent = cand_i
        children_by_parent[best_parent].append(child_i)

    used_ids: set[str] = {f"frame-{sid}"}

    def _unique_id(raw_id: str, fallback_idx: int) -> str:
        base = re.sub(r"[^A-Za-z0-9_-]", "", str(raw_id or f"el-{fallback_idx + 1}"))[:48] or f"el-{fallback_idx + 1}"
        cand = base
        suffix = 2
        while cand in used_ids:
            cand = f"{base}-{suffix}"
            suffix += 1
        used_ids.add(cand)
        return cand

    def _build_node(item_idx: int, parent_x: float = 0.0, parent_y: float = 0.0) -> dict[str, Any]:
        info = indexed[item_idx]
        el = info["el"]
        raw_el = raw_by_idx.get(info["idx"], {})
        rect = info["rect"]
        st = el.get("styles") if isinstance(el.get("styles"), dict) else {}
        child_indices = sorted(children_by_parent.get(item_idx, []), key=lambda i: indexed[i]["idx"])
        child_nodes = [_build_node(ci, rect["x"], rect["y"]) for ci in child_indices]
        tag = str(el.get("tag") or "div").lower()
        role = str(el.get("role") or "").lower()
        node_type = _classify_node_type(tag, role, has_children=bool(child_nodes))
        node_id = _unique_id(el.get("id") or "", info["idx"])
        provenance = {
            "selector": str(el.get("selector") or tag),
            "tag": tag,
            "role": role,
            "source_hint": _clean_source_hint(el.get("source_hint")),
        }

        node: dict[str, Any] = {
            "id": node_id,
            "name": _node_display_name(tag, el.get("text") or raw_el.get("placeholder") or "", role, info["idx"] + 1),
            "type": node_type,
            "x": round(rect["x"] - parent_x, 2),
            "y": round(rect["y"] - parent_y, 2),
            "width": rect["w"],
            "height": rect["h"],
            "provenance": provenance,
        }
        # Preserve rich interactive/semantic metadata without flattening.
        for raw_key, out_key in (
            ("placeholder", "placeholder"),
            ("href", "href"),
            ("route", "targetRoute"),
            ("icon", "icon"),
            ("sharedComponent", "sharedComponent"),
            ("componentRef", "sharedComponent"),
            ("binding", "binding"),
            ("src", "src"),
            ("ariaLabel", "ariaLabel"),
        ):
            val = raw_el.get(raw_key)
            if isinstance(val, str) and val.strip():
                node[out_key] = val.strip()
        if raw_el.get("repeat") is not None:
            node["repeat"] = raw_el["repeat"]
        if isinstance(raw_el.get("permissions"), dict):
            node["permissions"] = dict(raw_el["permissions"])

        unsupported_reason = ""
        if raw_el.get("unsupported"):
            unsupported_reason = str(raw_el.get("unsupported") if isinstance(raw_el.get("unsupported"), str) else "unsupported_widget")
        elif tag in _UNSUPPORTED_TAGS and not child_nodes:
            unsupported_reason = f"unsupported_{tag}"
        if unsupported_reason:
            repair = {"status": "repair_required", "reason": unsupported_reason}
            node["repairState"] = repair
            repair_items.append({"id": node_id, "name": node["name"], **repair})

        radius = _parse_px(st.get("radius"), 0.0)
        padding = _parse_padding(st.get("padding"))
        gap = _parse_px(st.get("gap"), 0.0)
        font_size = _parse_px(st.get("fontSize"), 0.0)
        font_weight = str(st.get("fontWeight") or "").strip()

        if node_type == "FRAME":
            child_rects = [indexed[ci]["rect"] for ci in child_indices]
            node["layoutMode"] = _infer_layout_mode(tag, st.get("display") or "", child_rects)
            node["itemSpacing"] = gap
            node["padding"] = padding
            node["fills"] = _make_fills(st.get("bg"))
            node["cornerRadius"] = radius
            node["children"] = child_nodes
            if not child_nodes and el.get("text"):
                node["characters"] = str(el.get("text") or "")
                if font_size > 0:
                    node["fontSize"] = font_size
                if font_weight:
                    node["fontWeight"] = font_weight
        elif node_type == "TEXT":
            node["characters"] = str(el.get("text") or "")
            node["fontSize"] = font_size or 14.0
            node["fontWeight"] = font_weight or "400"
            node["fills"] = _make_fills(st.get("color"))
        else:
            # COMPONENT or RECTANGLE
            fills = _make_fills(st.get("bg")) or _make_fills(st.get("color"))
            node["fills"] = fills
            node["cornerRadius"] = radius
            node["padding"] = padding
            if el.get("text"):
                node["characters"] = str(el.get("text") or "")
            if font_size > 0:
                node["fontSize"] = font_size
            if font_weight:
                node["fontWeight"] = font_weight
            if node_type == "COMPONENT":
                node["componentKind"] = role or tag

        return node

    top_indices = sorted(children_by_parent[None], key=lambda i: indexed[i]["idx"])
    top_nodes = [_build_node(i) for i in top_indices]
    flattened_issue = _detect_flattened_image_scene(top_nodes, vp)
    if flattened_issue:
        top_nodes[0]["repairState"] = {"status": "repair_required", "reason": flattened_issue["reason"]}
        repair_items.append(flattened_issue)

    root_frame: dict[str, Any] = {
        "id": f"frame-{sid}",
        "name": page_name,
        "type": "FRAME",
        "x": 0.0,
        "y": 0.0,
        "width": float(vp["width"]),
        "height": float(vp["height"]),
        "layoutMode": "VERTICAL" if top_nodes else "NONE",
        "itemSpacing": 0.0,
        "padding": {"top": 0.0, "right": 0.0, "bottom": 0.0, "left": 0.0},
        "fills": [{"type": "SOLID", "color": "#ffffff"}],
        "cornerRadius": 0.0,
        "provenance": {
            "selector": "body",
            "tag": "body",
            "role": "document",
            "source_hint": {"file": resolved_source, "line": 1, "match_kind": "page"} if resolved_source else {},
        },
        "children": top_nodes,
    }

    design_tokens = _collect_design_tokens(elements)
    exported_at = datetime.now(timezone.utc).isoformat()
    state_name = str(state or "populated").strip().lower() or "populated"

    doc_payload: dict[str, Any] = {
        "id": f"doc-{sid}",
        "name": page_name,
        "screen_id": sid,
        "route": str(route or "").strip(),
        "source_file": resolved_source,
        "viewport": {"width": int(vp["width"]), "height": int(vp["height"])},
        "states": [state_name],
        "viewports": [int(vp["width"])],
        "pages": [
            {
                "id": f"page-{sid}",
                "name": page_name,
                "state": state_name,
                "viewport": int(vp["width"]),
                "frames": [root_frame],
            }
        ],
        "design_tokens": design_tokens,
        "repair_items": repair_items,
    }
    if isinstance(permissions, dict) and permissions:
        doc_payload["permissions"] = dict(permissions)

    return {
        "format": "open-pencil-scene",
        "version": "1.0",
        "exported_at": exported_at,
        "document": doc_payload,
    }


def compile_multi_state_pen_scene(
    variants: list[dict[str, Any]],
    *,
    screen_id: str,
    label: str = "",
    route: str = "",
    source_file: str = "",
    permissions: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compile multiple (state, viewport) DOM captures into one structured .pen scene."""
    if not variants:
        return compile_dom_to_pen_scene(
            None, screen_id=screen_id, label=label, route=route, source_file=source_file, permissions=permissions
        )
    sid = re.sub(r"[^A-Za-z0-9_-]", "", str(screen_id or "screen"))[:64] or "screen"
    pages: list[dict[str, Any]] = []
    states_seen: list[str] = []
    viewports_seen: list[int] = []
    all_repairs: list[dict[str, Any]] = []
    merged_tokens: dict[str, list[str]] = {"colors": [], "font_sizes": [], "spacing": [], "radii": []}
    primary_vp = {"width": 1280, "height": 900}

    for idx, var in enumerate(variants):
        v_state = str(var.get("state") or "populated").strip().lower() or "populated"
        em = var.get("element_map") if isinstance(var.get("element_map"), dict) else {}
        compiled = compile_dom_to_pen_scene(
            em,
            screen_id=f"{sid}-{v_state}-{int((em.get('viewport') or {}).get('width') or 1280)}" if idx > 0 else sid,
            label=f"{label or sid} ({v_state})" if idx > 0 else (label or sid),
            route=route,
            source_file=source_file,
            state=v_state,
            permissions=permissions,
        )
        doc = compiled["document"]
        v_width = int((doc.get("viewport") or {}).get("width") or 1280)
        if idx == 0:
            primary_vp = dict(doc["viewport"])
        if v_state not in states_seen:
            states_seen.append(v_state)
        if v_width not in viewports_seen:
            viewports_seen.append(v_width)
        for p in doc.get("pages") or []:
            p["id"] = f"page-{sid}-{v_state}-{v_width}"
            p["state"] = v_state
            p["viewport"] = v_width
            pages.append(p)
        for item in doc.get("repair_items") or []:
            all_repairs.append({**item, "state": v_state, "viewport": v_width})
        for tk_key in merged_tokens:
            for val in (doc.get("design_tokens") or {}).get(tk_key) or []:
                if val not in merged_tokens[tk_key]:
                    merged_tokens[tk_key].append(val)

    doc_payload: dict[str, Any] = {
        "id": f"doc-{sid}",
        "name": str(label or sid).strip(),
        "screen_id": sid,
        "route": str(route or "").strip(),
        "source_file": str(source_file or "").strip(),
        "viewport": primary_vp,
        "states": states_seen,
        "viewports": viewports_seen,
        "pages": pages,
        "design_tokens": merged_tokens,
        "repair_items": all_repairs,
    }
    if isinstance(permissions, dict) and permissions:
        doc_payload["permissions"] = dict(permissions)
    return {
        "format": "open-pencil-scene",
        "version": "1.0",
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "document": doc_payload,
    }


def _atomic_write_json(path: Path, payload: dict[str, Any], prefix: str = ".pen-") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=False) + "\n"
    staged = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=prefix, delete=False
        ) as stream:
            staged = Path(stream.name)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staged, path)
        staged = None
    finally:
        if staged is not None and staged.exists():
            staged.unlink()


def _scenes_dir(project_root: str | Path) -> Path:
    root = Path(project_root).expanduser().resolve()
    return root / "planning" / "scenes"


def _load_elements_for_project(
    project_root: Path,
    screen_id: str,
    *,
    planning_dir: Path | None = None,
) -> dict[str, Any] | None:
    candidates: list[Path] = [
        project_root / "planning" / f"{screen_id}.elements.json",
        project_root / ".planning" / f"{screen_id}.elements.json",
    ]
    if planning_dir is not None:
        candidates.insert(0, Path(planning_dir) / f"{screen_id}.elements.json")
    for path in candidates:
        if not path.is_file():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeError):
            continue
        if isinstance(raw, dict):
            return raw
    return None


def _count_tokens(design_tokens: dict[str, Any] | None) -> int:
    if not isinstance(design_tokens, dict):
        return 0
    return sum(
        len(v) for v in design_tokens.values() if isinstance(v, list)
    )


def _root_frame_of(scene: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(scene, dict):
        return None
    doc = scene.get("document") if isinstance(scene.get("document"), dict) else {}
    pages = doc.get("pages") if isinstance(doc.get("pages"), list) else []
    if not pages or not isinstance(pages[0], dict):
        return None
    frames = pages[0].get("frames") if isinstance(pages[0].get("frames"), list) else []
    if not frames or not isinstance(frames[0], dict):
        return None
    return frames[0]


def export_screen_scene(
    project_root: str | Path,
    screen_id: str,
    *,
    label: str = "",
    route: str = "",
    source_file: str = "",
    planning_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Compile and atomically write planning/scenes/<screen_id>.pen and .baseline.pen."""
    sid = _validate_screen_id(screen_id)
    root = Path(project_root).expanduser().resolve()
    raw_elements = _load_elements_for_project(
        root,
        sid,
        planning_dir=Path(planning_dir) if planning_dir else None,
    )
    if raw_elements is not None:
        norm = normalize_element_map(raw_elements, source_file=source_file)
        if root.is_dir():
            norm = enrich_element_sources(norm, root)
    else:
        norm = None

    scene = compile_dom_to_pen_scene(
        norm,
        screen_id=sid,
        label=label,
        route=route,
        source_file=source_file,
    )
    scene["revision"] = 1

    scenes_dir = _scenes_dir(root)
    scene_path = scenes_dir / f"{sid}.pen"
    baseline_path = scenes_dir / f"{sid}.baseline.pen"
    _atomic_write_json(scene_path, scene, prefix=".pen-scene-")
    _atomic_write_json(baseline_path, scene, prefix=".pen-base-")

    root_frame = _root_frame_of(scene)
    node_count = _count_nodes(root_frame) if root_frame else 0
    tokens = (scene.get("document") or {}).get("design_tokens") or {}
    token_count = _count_tokens(tokens)
    exported_at = str(scene.get("exported_at") or "")

    _atomic_write_json(_history_path(scenes_dir, sid), {"undo": [], "redo": []}, prefix=".pen-hist-")
    _invalidate_scene_thumbnails(root, sid)
    envelope = scene_revision_envelope(scene, screen_id=sid, scene_path=scene_path.relative_to(root).as_posix())

    return {
        "scene_path": envelope["scene_path"],
        "baseline_path": baseline_path.relative_to(root).as_posix(),
        "node_count": node_count,
        "token_count": token_count,
        "exported_at": exported_at,
        "revision": envelope["revision"],
        "digest": envelope["digest"],
        "layer_ids": envelope["layer_ids"],
        "scene": scene,
    }


def _read_pen_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise LookupError(f"OpenPencil scene not found: {path.name}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeError) as exc:
        raise ValueError(f"Could not parse OpenPencil scene JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError("OpenPencil scene file must contain a JSON object.")
    return raw


def load_screen_scene_status(project_root: str | Path, screen_id: str) -> dict[str, Any]:
    """Return status, design tokens, and compiled root frame for a screen's .pen scene."""
    sid = _validate_screen_id(screen_id)
    root = Path(project_root).expanduser().resolve()
    scenes_dir = _scenes_dir(root)
    scene_path = scenes_dir / f"{sid}.pen"
    baseline_path = scenes_dir / f"{sid}.baseline.pen"
    rel_scene = scene_path.relative_to(root).as_posix()

    if not scene_path.is_file():
        return {
            "exists": False,
            "scene_path": rel_scene,
            "exported_at": "",
            "node_count": 0,
            "token_count": 0,
            "has_unsynced_changes": False,
            "revision": 0,
            "can_undo": False,
            "can_redo": False,
            "design_tokens": {"colors": [], "font_sizes": [], "spacing": [], "radii": []},
            "root_frame": None,
        }

    scene = _read_pen_json(scene_path)
    root_frame = _root_frame_of(scene)
    doc = scene.get("document") if isinstance(scene.get("document"), dict) else {}
    tokens = doc.get("design_tokens") if isinstance(doc.get("design_tokens"), dict) else {}
    has_unsynced = False
    if baseline_path.is_file():
        try:
            baseline = _read_pen_json(baseline_path)
            has_unsynced = bool(diff_open_pencil_scenes(baseline, scene).get("has_changes"))
        except (LookupError, ValueError):
            has_unsynced = False

    history = _load_history(scenes_dir, sid)
    return {
        "exists": True,
        "scene_path": rel_scene,
        "exported_at": str(scene.get("exported_at") or ""),
        "node_count": _count_nodes(root_frame) if root_frame else 0,
        "token_count": _count_tokens(tokens),
        "has_unsynced_changes": has_unsynced,
        "revision": _scene_revision(scene),
        "can_undo": bool(history.get("undo")),
        "can_redo": bool(history.get("redo")),
        "design_tokens": {
            "colors": list(tokens.get("colors") or []),
            "font_sizes": list(tokens.get("font_sizes") or []),
            "spacing": list(tokens.get("spacing") or []),
            "radii": list(tokens.get("radii") or []),
        },
        "root_frame": root_frame,
    }


# ---------------------------------------------------------------------------
# Scene Editing: revision-checked save, history (undo/redo) and HTML re-render
# ---------------------------------------------------------------------------

_SCENE_HISTORY_LIMIT = 60
_SCENE_LOCKS: dict[str, threading.Lock] = {}
_SCENE_LOCKS_GUARD = threading.Lock()


class SceneRevisionConflict(ValueError):
    """Raised when a scene save carries a stale expected_revision."""

    def __init__(self, current_revision: int, expected_revision: int | None = None):
        detail = f"Scene revision conflict: expected {expected_revision}, current is {current_revision}."
        super().__init__(detail)
        self.current_revision = current_revision
        self.expected_revision = expected_revision


def _scene_revision(scene: dict[str, Any] | None) -> int:
    if not isinstance(scene, dict):
        return 0
    try:
        return max(0, int(scene.get("revision") or 1))
    except (TypeError, ValueError):
        return 1


def scene_digest(scene: dict[str, Any] | None) -> str:
    """Deterministic SHA-256 content digest for a .pen scene document."""
    canonical = json.dumps(scene if isinstance(scene, dict) else {}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


def scene_layer_ids(scene: dict[str, Any] | None) -> list[str]:
    """Stable ordered list of layer IDs present in a .pen scene."""
    seen: set[str] = set()
    ordered: list[str] = []
    for node in _iter_scene_nodes(scene):
        nid = str(node.get("id") or "").strip()
        if nid and nid not in seen:
            seen.add(nid)
            ordered.append(nid)
    return ordered


def scene_revision_envelope(
    scene: dict[str, Any] | None,
    *,
    screen_id: str,
    scene_path: str = "",
) -> dict[str, Any]:
    """Canonical revision identity binding card, editor, compare, and build input."""
    return {
        "screen_id": str(screen_id or "").strip(),
        "revision": _scene_revision(scene),
        "digest": scene_digest(scene),
        "scene_path": str(scene_path or ""),
        "layer_ids": scene_layer_ids(scene),
    }


def _invalidate_scene_thumbnails(project_root: Path, screen_id: str) -> None:
    """Remove cached derived Pencil thumbnails so the sitemap card reflects the latest scene revision."""
    for base in (project_root / ".planning", project_root / "planning"):
        for suffix in (".pencil-thumb.svg", ".pencil-thumb.json"):
            candidate = base / f"{screen_id}{suffix}"
            try:
                if candidate.is_file():
                    candidate.unlink()
            except OSError:
                pass


def _history_path(scenes_dir: Path, sid: str) -> Path:
    return scenes_dir / f"{sid}.history.json"


def _scene_lock(path: Path) -> threading.Lock:
    key = str(path)
    with _SCENE_LOCKS_GUARD:
        lock = _SCENE_LOCKS.get(key)
        if lock is None:
            lock = _SCENE_LOCKS[key] = threading.Lock()
        return lock


def _load_history(scenes_dir: Path, sid: str) -> dict[str, list[dict[str, Any]]]:
    path = _history_path(scenes_dir, sid)
    if not path.is_file():
        return {"undo": [], "redo": []}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeError):
        return {"undo": [], "redo": []}
    if not isinstance(raw, dict):
        return {"undo": [], "redo": []}
    undo = [s for s in raw.get("undo") or [] if isinstance(s, dict)]
    redo = [s for s in raw.get("redo") or [] if isinstance(s, dict)]
    return {"undo": undo[-_SCENE_HISTORY_LIMIT:], "redo": redo[-_SCENE_HISTORY_LIMIT:]}


def _validate_scene_document(scene: Any) -> dict[str, Any]:
    if not isinstance(scene, dict):
        raise ValueError("Scene must be a JSON object.")
    doc = scene.get("document")
    if not isinstance(doc, dict) or not isinstance(doc.get("pages"), list):
        raise ValueError("Scene must contain document.pages.")
    if _root_frame_of(scene) is None:
        raise ValueError("Scene must contain at least one frame.")
    return scene


def save_screen_scene(
    project_root: str | Path,
    screen_id: str,
    scene: dict[str, Any],
    *,
    expected_revision: int | None,
) -> dict[str, Any]:
    """Revision-checked save of a screen's .pen scene with undo/redo history."""
    sid = _validate_screen_id(screen_id)
    _validate_scene_document(scene)
    root = Path(project_root).expanduser().resolve()
    scenes_dir = _scenes_dir(root)
    scene_path = scenes_dir / f"{sid}.pen"
    with _scene_lock(scene_path):
        if not scene_path.is_file():
            raise LookupError(f"No .pen scene found for screen '{sid}'. Export .pen first.")
        current = _read_pen_json(scene_path)
        current_rev = _scene_revision(current)
        try:
            expected = int(expected_revision) if expected_revision is not None else None
        except (TypeError, ValueError):
            expected = None
        if expected is None or expected != current_rev:
            raise SceneRevisionConflict(current_rev, expected)
        next_rev = current_rev + 1
        history = _load_history(scenes_dir, sid)
        history["undo"].append(copy.deepcopy(current))
        history["undo"] = history["undo"][-_SCENE_HISTORY_LIMIT:]
        history["redo"] = []
        next_scene = copy.deepcopy(scene)
        next_scene["revision"] = next_rev
        _atomic_write_json(scene_path, next_scene, prefix=".pen-scene-")
        _atomic_write_json(_history_path(scenes_dir, sid), history, prefix=".pen-hist-")
        _invalidate_scene_thumbnails(root, sid)
    envelope = scene_revision_envelope(next_scene, screen_id=sid, scene_path=scene_path.relative_to(root).as_posix())
    return {
        "screen_id": sid,
        "scene_path": envelope["scene_path"],
        "revision": next_rev,
        "digest": envelope["digest"],
        "layer_ids": envelope["layer_ids"],
        "scene": next_scene,
        "can_undo": bool(history["undo"]),
        "can_redo": False,
    }


def _step_screen_scene(project_root: str | Path, screen_id: str, direction: str) -> dict[str, Any]:
    sid = _validate_screen_id(screen_id)
    root = Path(project_root).expanduser().resolve()
    scenes_dir = _scenes_dir(root)
    scene_path = scenes_dir / f"{sid}.pen"
    source_key, target_key = ("undo", "redo") if direction == "undo" else ("redo", "undo")
    with _scene_lock(scene_path):
        if not scene_path.is_file():
            raise LookupError(f"No .pen scene found for screen '{sid}'. Export .pen first.")
        history = _load_history(scenes_dir, sid)
        if not history[source_key]:
            raise ValueError(f"Nothing to {direction}.")
        current = _read_pen_json(scene_path)
        target = history[source_key].pop()
        history[target_key].append(copy.deepcopy(current))
        history[target_key] = history[target_key][-_SCENE_HISTORY_LIMIT:]
        next_rev = _scene_revision(current) + 1
        restored = copy.deepcopy(target)
        restored["revision"] = next_rev
        _atomic_write_json(scene_path, restored, prefix=".pen-scene-")
        _atomic_write_json(_history_path(scenes_dir, sid), history, prefix=".pen-hist-")
        _invalidate_scene_thumbnails(root, sid)
    envelope = scene_revision_envelope(restored, screen_id=sid, scene_path=scene_path.relative_to(root).as_posix())
    return {
        "screen_id": sid,
        "scene_path": envelope["scene_path"],
        "revision": next_rev,
        "digest": envelope["digest"],
        "layer_ids": envelope["layer_ids"],
        "scene": restored,
        "can_undo": bool(history["undo"]),
        "can_redo": bool(history["redo"]),
    }


def undo_screen_scene(project_root: str | Path, screen_id: str) -> dict[str, Any]:
    return _step_screen_scene(project_root, screen_id, "undo")


def redo_screen_scene(project_root: str | Path, screen_id: str) -> dict[str, Any]:
    return _step_screen_scene(project_root, screen_id, "redo")


_CHAT_LAYER_ALLOWED_FIELDS = {
    "characters", "text", "placeholder", "fill", "fontSize", "fontWeight", "x", "y", "width", "height",
}


def apply_chat_scene_layer_edit(
    project_root: str | Path,
    screen_id: str,
    *,
    layer_id: str,
    patch: dict[str, Any],
    expected_revision: int | None,
    tool_name: str = "edit_scene_layer",
    authorized_tools: set[str] | list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Apply a single targeted chat edit to one scene layer with auth, validation, and revision checks."""
    if authorized_tools is not None and tool_name not in set(authorized_tools):
        raise PermissionError(f"Tool {tool_name!r} is not authorised for this surface.")
    target_id = str(layer_id or "").strip()
    if not target_id:
        raise ValueError("layer_id is required.")
    if not isinstance(patch, dict) or not patch:
        raise ValueError("patch must be a non-empty object.")
    bad_keys = sorted(set(patch.keys()) - _CHAT_LAYER_ALLOWED_FIELDS)
    if bad_keys:
        raise ValueError(f"Unsupported layer patch fields: {', '.join(bad_keys)}")

    sid = _validate_screen_id(screen_id)
    root = Path(project_root).expanduser().resolve()
    scene_path = _scenes_dir(root) / f"{sid}.pen"
    current = _read_pen_json(scene_path)
    updated = copy.deepcopy(current)
    target = next((n for n in _iter_scene_nodes(updated) if str(n.get("id") or "") == target_id), None)
    if target is None:
        raise LookupError(f"Layer {target_id!r} not found in screen {sid!r}.")

    if "text" in patch or "characters" in patch:
        val = str(patch.get("characters") if "characters" in patch else patch.get("text") or "").strip()
        if not val:
            raise ValueError("Text value cannot be empty.")
        target["characters"] = val
    if "placeholder" in patch:
        target["placeholder"] = str(patch["placeholder"] or "").strip()
    if "fill" in patch:
        color = _normalize_color(patch["fill"])
        if not color:
            raise ValueError("Invalid fill colour.")
        target["fills"] = [{"type": "SOLID", "color": color}]
    for num_key in ("fontSize", "x", "y", "width", "height"):
        if num_key in patch:
            try:
                target[num_key] = round(float(patch[num_key]), 2)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Invalid numeric value for {num_key}.") from exc
    if "fontWeight" in patch:
        target["fontWeight"] = str(patch["fontWeight"]).strip()

    saved = save_screen_scene(root, sid, updated, expected_revision=expected_revision)
    return {**saved, "edited_layer_id": target_id}


def _scene_color(fills: Any, fallback: str = "transparent") -> str:
    if not isinstance(fills, list):
        return fallback
    for fill in fills:
        if isinstance(fill, dict) and fill.get("color"):
            return str(fill["color"])
    return fallback


def _resolve_project_theme_tokens(
    project_root: str | Path | None = None,
    project_id: int | None = None,
) -> tuple[dict[str, str], str]:
    """Resolve real project tokens and CSS variables from BaseTemplate + project_theme."""
    from distr.core.planning import base_template, project_theme

    bt = base_template.load(project_id) if project_id is not None else base_template.default_base()
    tokens = dict(bt.tokens)
    if project_root:
        derived = project_theme.derive_base_template(project_root)
        if isinstance(derived, dict):
            derived_tokens = (derived.get("config") or {}).get("tokens")
            if isinstance(derived_tokens, dict):
                tokens.update({str(k): str(v) for k, v in derived_tokens.items() if v})
    merged = base_template.BaseTemplate(
        name=bt.name,
        tokens=tokens,
        contracts=dict(bt.contracts),
        grid=dict(bt.grid),
    )
    return tokens, base_template.to_css(merged)


def _semantic_tag_for_node(node: dict[str, Any], *, top: bool = False) -> str:
    if top:
        return "main"
    prov = node.get("provenance") if isinstance(node.get("provenance"), dict) else {}
    tag = str(prov.get("tag") or node.get("tag") or "").strip().lower()
    if tag in {"header", "nav", "main", "footer", "aside", "section", "article", "form"}:
        return tag
    name = str(node.get("name") or "").strip().lower()
    if name.startswith("header:") or "site header" in name or name == "header":
        return "header"
    if name.startswith("nav:") or name == "nav":
        return "nav"
    if name.startswith("footer:") or "site footer" in name or name == "footer":
        return "footer"
    return "div"


def _resolve_asset_url(raw_url: str, asset_base_url: str = "") -> str:
    url = str(raw_url or "").strip()
    if not url:
        return ""
    if re.match(r"^(?:https?:|data:image/)", url, re.IGNORECASE):
        return url
    if asset_base_url and url.startswith("/"):
        return asset_base_url.rstrip("/") + url
    return url


def _select_root_frame(
    scene: dict[str, Any],
    *,
    state: str | None = None,
    viewport: int | None = None,
) -> dict[str, Any] | None:
    doc = scene.get("document") if isinstance(scene.get("document"), dict) else {}
    pages = doc.get("pages") if isinstance(doc.get("pages"), list) else []
    if state or viewport:
        want_state = str(state or "").strip().lower()
        for page in pages:
            if not isinstance(page, dict):
                continue
            p_state = str(page.get("state") or "").strip().lower()
            p_vp = int(page.get("viewport") or 0)
            if want_state and p_state != want_state:
                continue
            if viewport and p_vp and p_vp != int(viewport):
                continue
            frames = page.get("frames") if isinstance(page.get("frames"), list) else []
            if frames and isinstance(frames[0], dict):
                return frames[0]
    return _root_frame_of(scene)


def render_scene_to_html(
    scene: dict[str, Any],
    *,
    project_root: str | Path | None = None,
    project_id: int | None = None,
    asset_base_url: str = "",
    state: str | None = None,
    viewport: int | None = None,
) -> str:
    """Re-render a .pen scene to static HTML using the project's shell, fonts, tokens, assets and responsive rules."""
    doc = scene.get("document") if isinstance(scene.get("document"), dict) else {}
    root = _select_root_frame(scene, state=state, viewport=viewport)
    if doc.get("renderer") == "measured-v1":
        from .measured_scene import render
        if not root or (viewport and root["width"] != viewport) or (state and not any(
            page["state"] == state and root in page["frames"] for page in doc["pages"]
        )):
            raise ValueError("No matching captured state and viewport")
        return render(root)
    title = _html.escape(str(doc.get("name") or "Page"))
    rev = _scene_revision(scene)
    dig = scene_digest(scene)
    theme_tokens, theme_css = _resolve_project_theme_tokens(project_root=project_root, project_id=project_id)
    font_family = theme_tokens.get("font.family", "Inter, system-ui, sans-serif")
    page_bg = theme_tokens.get("color.surface", "#ffffff")
    ink = theme_tokens.get("color.ink", "#1f2430")
    accent = theme_tokens.get("color.accent", "#3b6ef5")
    base_tag = f'<base href="{_html.escape(asset_base_url.rstrip("/") + "/", quote=True)}">' if asset_base_url else ""
    parts: list[str] = [
        "<!doctype html>",
        '<html lang="en"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1.0">',
        base_tag,
        f"<title>{title}</title>",
        f"<style>{theme_css}\n"
        f":root{{--scene-font:{font_family};--scene-bg:{page_bg};--scene-ink:{ink};--scene-accent:{accent};}}\n"
        "body{margin:0;font-family:var(--wf-font-family,var(--scene-font));background:var(--wf-color-surface,var(--scene-bg));color:var(--wf-color-ink,var(--scene-ink))}\n"
        ".scene-frame{position:relative;overflow:hidden;margin:0 auto;max-width:100%}\n"
        ".scene-node{position:absolute;box-sizing:border-box;overflow:hidden}\n"
        ".scene-node img{display:block;width:100%;height:100%;object-fit:contain}\n"
        ".scene-input{width:100%;height:100%;box-sizing:border-box;padding:6px 10px;border:1px solid var(--wf-color-line,#d9dee8);border-radius:inherit;font:inherit;color:inherit;background:inherit}\n"
        ".scene-repair{border:2px dashed var(--wf-color-danger,#c0392b);background:rgba(192,57,43,0.08);display:flex;align-items:center;justify-content:center;font-size:12px;color:var(--wf-color-danger,#c0392b)}\n"
        "@media (max-width:768px){"
        ".scene-frame{width:100% !important;height:auto !important;min-height:100vh;display:flex;flex-direction:column;gap:var(--wf-space-2,8px);padding:var(--wf-space-2,8px);box-sizing:border-box}"
        ".scene-frame>.scene-node{position:relative !important;left:0 !important;top:0 !important;width:100% !important;height:auto !important;min-height:32px}"
        "}\n"
        "</style></head><body>",
    ]

    def _num(value: Any) -> float:
        try:
            return round(float(value or 0), 2)
        except (TypeError, ValueError):
            return 0.0

    def _render(node: dict[str, Any], top: bool = False) -> str:
        nid = _html.escape(str(node.get("id") or ""))
        width = _num(node.get("width", node.get("w")))
        height = _num(node.get("height", node.get("h")))
        x = 0.0 if top else _num(node.get("x"))
        y = 0.0 if top else _num(node.get("y"))
        fill = _scene_color(node.get("fills"), page_bg if top else "transparent")
        radius = _num(node.get("cornerRadius"))
        style = [
            f"left:{x}px", f"top:{y}px", f"width:{width}px", f"height:{height}px",
            f"background:{_html.escape(fill)}",
        ]
        if radius:
            style.append(f"border-radius:{radius}px")
        font_size = _num(node.get("fontSize"))
        if font_size:
            style.append(f"font-size:{font_size}px")
        weight = str(node.get("fontWeight") or "").strip()
        if weight:
            style.append(f"font-weight:{_html.escape(weight)}")
        tag = _semantic_tag_for_node(node, top=top)
        prov = node.get("provenance") if isinstance(node.get("provenance"), dict) else {}
        prov_tag = str(prov.get("tag") or "").lower()
        comp_kind = str(node.get("componentKind") or "").lower()
        asset_src = _resolve_asset_url(
            str(node.get("src") or node.get("imageUrl") or prov.get("src") or ""),
            asset_base_url=asset_base_url,
        )
        repair_state = node.get("repairState") if isinstance(node.get("repairState"), dict) else None
        extra_attrs = f' data-scene-revision="{rev}" data-scene-digest="{_html.escape(dig)}"' if top else ""
        if node.get("binding"):
            extra_attrs += f' data-binding="{_html.escape(str(node["binding"]), quote=True)}"'
        if node.get("sharedComponent"):
            extra_attrs += f' data-shared-component="{_html.escape(str(node["sharedComponent"]), quote=True)}"'
        if node.get("icon"):
            extra_attrs += f' data-icon="{_html.escape(str(node["icon"]), quote=True)}"'
        if repair_state:
            extra_attrs += f' data-repair-state="{_html.escape(str(repair_state.get("status") or "repair_required"), quote=True)}"'

        cls = "scene-node scene-frame" if top else "scene-node"
        if repair_state:
            cls += " scene-repair"
            reason = _html.escape(str(repair_state.get("reason") or "unsupported_content"))
            return f'<{tag} class="{cls}" data-node-id="{nid}" data-layer-id="{nid}"{extra_attrs} style="{_html.escape(";".join(style), quote=True)}">Repair required: {reason}</{tag}>'

        if prov_tag == "input" or comp_kind in {"input", "textbox", "searchbox"} or node.get("placeholder"):
            placeholder = _html.escape(str(node.get("placeholder") or node.get("characters") or ""), quote=True)
            aria = _html.escape(str(node.get("ariaLabel") or node.get("placeholder") or node.get("name") or ""), quote=True)
            itype = "search" if comp_kind == "searchbox" or "search" in placeholder.lower() else "text"
            return (
                f'<div class="{cls}" data-node-id="{nid}" data-layer-id="{nid}"{extra_attrs} style="{_html.escape(";".join(style), quote=True)}">'
                f'<input class="scene-input" type="{itype}" placeholder="{placeholder}" aria-label="{aria}">'
                f'</div>'
            )

        if (prov_tag == "a" or node.get("href")) and not node.get("children"):
            href = _html.escape(str(node.get("href") or node.get("targetRoute") or "#"), quote=True)
            text = _html.escape(str(node.get("characters") or node.get("name") or ""))
            return f'<a class="{cls}" href="{href}" data-node-id="{nid}" data-layer-id="{nid}"{extra_attrs} style="{_html.escape(";".join(style), quote=True)}">{text}</a>'

        if (prov_tag == "button" or comp_kind == "button") and not node.get("children"):
            aria = _html.escape(str(node.get("ariaLabel") or node.get("characters") or node.get("name") or ""), quote=True)
            text = _html.escape(str(node.get("characters") or ""))
            return f'<button type="button" class="{cls}" aria-label="{aria}" data-node-id="{nid}" data-layer-id="{nid}"{extra_attrs} style="{_html.escape(";".join(style), quote=True)}">{text}</button>'

        if node.get("type") == "TEXT":
            style.append(f"color:{_html.escape(fill)}")
            style.append("background:transparent")
            text = _html.escape(str(node.get("characters") or ""))
            children_html = text
        elif asset_src:
            alt = _html.escape(str(node.get("name") or node.get("characters") or ""))
            children_html = f'<img src="{_html.escape(asset_src, quote=True)}" alt="{alt}">'
        else:
            children_html = "".join(_render(child) for child in node.get("children") or [] if isinstance(child, dict))
            if node.get("characters"):
                children_html = _html.escape(str(node.get("characters"))) + children_html
        return f'<{tag} class="{cls}" data-node-id="{nid}" data-layer-id="{nid}"{extra_attrs} style="{_html.escape(";".join(style), quote=True)}">{children_html}</{tag}>'

    if root is not None:
        parts.append(_render(root, top=True))
    parts.append("</body></html>")
    return "".join(parts)


# ---------------------------------------------------------------------------
# Scene Diff Engine
# ---------------------------------------------------------------------------

def _iter_scene_nodes(scene: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(scene, dict):
        return []
    doc = scene.get("document") if isinstance(scene.get("document"), dict) else scene
    pages = doc.get("pages") if isinstance(doc.get("pages"), list) else []
    collected: list[dict[str, Any]] = []

    def _walk(node: Any) -> None:
        if not isinstance(node, dict):
            return
        collected.append(node)
        for child in node.get("children") or []:
            _walk(child)

    for page in pages:
        if not isinstance(page, dict):
            continue
        for frame in page.get("frames") or []:
            _walk(frame)
    return collected


def _node_rect(node: dict[str, Any]) -> dict[str, float]:
    def _num(val: Any) -> float:
        try:
            return round(float(val), 2)
        except (TypeError, ValueError):
            return 0.0

    return {
        "x": _num(node.get("x")),
        "y": _num(node.get("y")),
        "w": _num(node.get("width", node.get("w"))),
        "h": _num(node.get("height", node.get("h"))),
    }


def _node_provenance(node: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    prov = node.get("provenance") if isinstance(node.get("provenance"), dict) else {}
    selector = str(prov.get("selector") or "").strip()
    source_hint = _clean_source_hint(prov.get("source_hint"))
    return selector, source_hint


def _style_snapshot(node: dict[str, Any]) -> dict[str, Any]:
    snap: dict[str, Any] = {}
    for key in ("fills", "color", "fontSize", "fontWeight", "padding", "itemSpacing", "cornerRadius"):
        if key in node:
            snap[key] = node.get(key)
    return snap


def diff_open_pencil_scenes(baseline: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """Diff two OpenPencil scene documents and classify structural, layout, text, and style edits."""
    base_nodes = _iter_scene_nodes(baseline)
    curr_nodes = _iter_scene_nodes(current)

    base_by_id: dict[str, dict[str, Any]] = {}
    base_by_sel: dict[str, dict[str, Any]] = {}
    for node in base_nodes:
        nid = str(node.get("id") or "").strip()
        sel, _ = _node_provenance(node)
        if nid and nid not in base_by_id:
            base_by_id[nid] = node
        if sel and sel not in base_by_sel:
            base_by_sel[sel] = node

    matched_base_ids: set[int] = set()
    added: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    moved_or_resized: list[dict[str, Any]] = []
    text_edits: list[dict[str, Any]] = []
    style_edits: list[dict[str, Any]] = []

    for curr in curr_nodes:
        nid = str(curr.get("id") or "").strip()
        sel, curr_hint = _node_provenance(curr)
        base = base_by_id.get(nid) if nid else None
        if base is None and sel:
            cand = base_by_sel.get(sel)
            if cand is not None and id(cand) not in matched_base_ids:
                base = cand

        if base is None:
            added.append({
                "id": nid,
                "name": str(curr.get("name") or nid or "Node"),
                "type": str(curr.get("type") or "RECTANGLE"),
                "rect": _node_rect(curr),
                "text": str(curr.get("characters") or ""),
            })
            continue

        matched_base_ids.add(id(base))
        base_sel, base_hint = _node_provenance(base)
        eff_sel = sel or base_sel
        eff_hint = curr_hint or base_hint
        node_name = str(curr.get("name") or base.get("name") or nid)

        # 1. Moved or resized (> 2px delta)
        b_rect = _node_rect(base)
        c_rect = _node_rect(curr)
        dx = round(c_rect["x"] - b_rect["x"], 2)
        dy = round(c_rect["y"] - b_rect["y"], 2)
        dw = round(c_rect["w"] - b_rect["w"], 2)
        dh = round(c_rect["h"] - b_rect["h"], 2)
        if any(abs(d) > _MOVE_RESIZE_THRESHOLD_PX for d in (dx, dy, dw, dh)):
            moved_or_resized.append({
                "id": nid or str(base.get("id") or ""),
                "name": node_name,
                "selector": eff_sel,
                "before_rect": b_rect,
                "after_rect": c_rect,
                "delta": {"dx": dx, "dy": dy, "dw": dw, "dh": dh},
                "source_hint": eff_hint,
            })

        # 2. Text edits
        b_text = str(base.get("characters") or "")
        c_text = str(curr.get("characters") or "")
        if ("characters" in base or "characters" in curr) and b_text != c_text:
            text_edits.append({
                "id": nid or str(base.get("id") or ""),
                "name": node_name,
                "before": b_text,
                "after": c_text,
                "selector": eff_sel,
                "source_hint": eff_hint,
            })

        # 3. Style edits
        b_style = _style_snapshot(base)
        c_style = _style_snapshot(curr)
        changes: dict[str, dict[str, Any]] = {}
        for prop in sorted(set(b_style.keys()) | set(c_style.keys())):
            if b_style.get(prop) != c_style.get(prop):
                changes[prop] = {"before": b_style.get(prop), "after": c_style.get(prop)}
        if changes:
            style_edits.append({
                "id": nid or str(base.get("id") or ""),
                "name": node_name,
                "changes": changes,
                "selector": eff_sel,
                "source_hint": eff_hint,
            })

    for base in base_nodes:
        if id(base) in matched_base_ids:
            continue
        base_sel, base_hint = _node_provenance(base)
        removed.append({
            "id": str(base.get("id") or ""),
            "name": str(base.get("name") or base.get("id") or "Node"),
            "type": str(base.get("type") or "RECTANGLE"),
            "selector": base_sel,
            "source_hint": base_hint,
        })

    total_changes = (
        len(added)
        + len(removed)
        + len(moved_or_resized)
        + len(text_edits)
        + len(style_edits)
    )
    parts: list[str] = []
    if added:
        parts.append(f"{len(added)} added")
    if removed:
        parts.append(f"{len(removed)} removed")
    if moved_or_resized:
        parts.append(f"{len(moved_or_resized)} moved/resized")
    if text_edits:
        parts.append(f"{len(text_edits)} text edit{'s' if len(text_edits) != 1 else ''}")
    if style_edits:
        parts.append(f"{len(style_edits)} style edit{'s' if len(style_edits) != 1 else ''}")
    summary = ", ".join(parts) if parts else "No edits detected"

    return {
        "has_changes": total_changes > 0,
        "total_changes": total_changes,
        "added": added,
        "removed": removed,
        "moved_or_resized": moved_or_resized,
        "text_edits": text_edits,
        "style_edits": style_edits,
        "summary": summary,
    }


def _fmt_source_hint(hint: Any) -> str:
    clean = _clean_source_hint(hint)
    if clean.get("file"):
        return f"source={clean['file']}:{clean['line']}"
    return ""


def format_scene_diff_for_agent(
    diff: dict[str, Any] | None,
    *,
    screen_id: str = "",
    route: str = "",
) -> str:
    """Format a structured OpenPencil scene diff into a concise markdown brief for the Plan Agent."""
    if not isinstance(diff, dict) or not diff.get("has_changes"):
        return ""

    header_parts = ["## OpenPencil Visual Diff"]
    meta_parts = []
    if screen_id:
        meta_parts.append(f"screen={screen_id}")
    if route:
        meta_parts.append(f"route={route}")
    meta_parts.append(f"changes={int(diff.get('total_changes') or 0)} ({diff.get('summary') or ''})")
    lines = [" ".join(header_parts), " | ".join(meta_parts)]

    added = diff.get("added") or []
    if added:
        lines.append("### Added Nodes")
        for item in added[:20]:
            r = item.get("rect") or {}
            rect_str = f"{int(r.get('w', 0))}x{int(r.get('h', 0))}@{int(r.get('x', 0))},{int(r.get('y', 0))}"
            txt = f' | text="{item["text"]}"' if item.get("text") else ""
            lines.append(f"- [{item.get('type', 'NODE')}] {item.get('name', '')} | box={rect_str}{txt}")

    removed = diff.get("removed") or []
    if removed:
        lines.append("### Removed Nodes")
        for item in removed[:20]:
            parts = [item.get("name", "")]
            if item.get("selector"):
                parts.append(f"selector=`{item['selector']}`")
            src = _fmt_source_hint(item.get("source_hint"))
            if src:
                parts.append(src)
            lines.append("- " + " | ".join(p for p in parts if p))

    moved = diff.get("moved_or_resized") or []
    if moved:
        lines.append("### Moved / Resized")
        for item in moved[:20]:
            b = item.get("before_rect") or {}
            a = item.get("after_rect") or {}
            parts = [
                item.get("name", ""),
                f"before={int(b.get('w', 0))}x{int(b.get('h', 0))}@{int(b.get('x', 0))},{int(b.get('y', 0))}",
                f"after={int(a.get('w', 0))}x{int(a.get('h', 0))}@{int(a.get('x', 0))},{int(a.get('y', 0))}",
            ]
            if item.get("selector"):
                parts.append(f"selector=`{item['selector']}`")
            src = _fmt_source_hint(item.get("source_hint"))
            if src:
                parts.append(src)
            lines.append("- " + " | ".join(p for p in parts if p))

    text_edits = diff.get("text_edits") or []
    if text_edits:
        lines.append("### Text Edits")
        for item in text_edits[:20]:
            parts = [
                item.get("name", ""),
                f'"{item.get("before", "")}" -> "{item.get("after", "")}"',
            ]
            if item.get("selector"):
                parts.append(f"selector=`{item['selector']}`")
            src = _fmt_source_hint(item.get("source_hint"))
            if src:
                parts.append(src)
            lines.append("- " + " | ".join(p for p in parts if p))

    style_edits = diff.get("style_edits") or []
    if style_edits:
        lines.append("### Style Edits")
        for item in style_edits[:20]:
            chg = item.get("changes") if isinstance(item.get("changes"), dict) else {}
            chg_summary = ", ".join(
                f"{k}: {v.get('before')} -> {v.get('after')}"
                for k, v in list(chg.items())[:6]
            )
            parts = [item.get("name", ""), chg_summary]
            if item.get("selector"):
                parts.append(f"selector=`{item['selector']}`")
            src = _fmt_source_hint(item.get("source_hint"))
            if src:
                parts.append(src)
            lines.append("- " + " | ".join(p for p in parts if p))

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Workspace-scoped service wrappers for HTTP routes
# ---------------------------------------------------------------------------

def _resolve_safe_scene_override(project_root: Path, raw_scene_path: str) -> Path:
    """Validate an optional user-supplied .pen path override strictly inside project_root."""
    text = str(raw_scene_path or "").strip()
    if not text:
        raise ValueError("Empty scene_path override.")
    if any(ch in text for ch in ("\x00", "\r", "\n")):
        raise ValueError("Invalid characters in scene_path.")
    if "://" in text or text.lower().startswith(("http:", "https:", "file:", "data:")):
        raise ValueError("Remote URLs are not allowed for scene_path.")
    raw_path = Path(text)
    if ".." in raw_path.parts:
        raise PermissionError("Path traversal is not allowed for scene_path.")
    candidate = (raw_path if raw_path.is_absolute() else (project_root / raw_path)).resolve()
    root_resolved = project_root.resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError as exc:
        raise PermissionError("scene_path must stay inside the linked project folder.") from exc
    if candidate.suffix.lower() != ".pen":
        raise ValueError("scene_path must point to a .pen file.")
    if not candidate.is_file():
        raise LookupError(f"OpenPencil scene file not found: {candidate.name}")
    return candidate


def _screen_meta_from_workspace(workspace: dict[str, Any], screen_id: str) -> tuple[str, str, str]:
    sitemap = workspace.get("sitemap") if isinstance(workspace.get("sitemap"), dict) else {}
    for node in sitemap.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        if str(node.get("id") or "") == screen_id or str(node.get("screen_id") or "") == screen_id:
            label = str(node.get("label") or node.get("name") or "").strip()
            route = str(node.get("route") or "").strip()
            source_file = str(node.get("source_file") or node.get("template") or node.get("file") or "").strip()
            return label, route, source_file
    return "", "", ""


def workspace_export_scene(
    workspace_id: int,
    screen_id: str,
    *,
    label: str = "",
    route: str = "",
    source_file: str = "",
) -> dict[str, Any]:
    """Export one workspace screen's DOM map to planning/scenes/<screen_id>.pen."""
    from distr.core.planning.iface_shots import _load

    sid = _validate_screen_id(screen_id)
    workspace, project = _load(workspace_id)
    folder = str(project.folder_location or "").strip()
    if not folder:
        raise ValueError("Project has no local folder configured.")
    ws_label, ws_route, ws_source = _screen_meta_from_workspace(workspace, sid)
    root_path = str(workspace.get("root_path") or "").strip()
    return export_screen_scene(
        folder,
        sid,
        label=label or ws_label,
        route=route or ws_route,
        source_file=source_file or ws_source,
        planning_dir=root_path or None,
    )


def _workspace_project_root(workspace_id: int) -> tuple[Path, str]:
    from distr.core.planning.iface_shots import _load

    _workspace, project = _load(workspace_id)
    folder = str(project.folder_location or "").strip()
    if not folder:
        raise ValueError("Project has no local folder configured.")
    return Path(folder).expanduser().resolve(), str(_workspace.get("root_path") or "").strip()


def workspace_scene_document(workspace_id: int, screen_id: str) -> dict[str, Any]:
    """Return the full saved .pen scene for the visual page editor."""
    sid = _validate_screen_id(screen_id)
    root, _planning_dir = _workspace_project_root(workspace_id)
    scene_path = _scenes_dir(root) / f"{sid}.pen"
    if not scene_path.is_file():
        raise LookupError(f"No .pen scene found for screen '{sid}'. Export .pen first.")
    scene = _read_pen_json(scene_path)
    envelope = scene_revision_envelope(scene, screen_id=sid, scene_path=scene_path.relative_to(root).as_posix())
    return {
        "screen_id": sid,
        "scene_path": envelope["scene_path"],
        "revision": envelope["revision"],
        "digest": envelope["digest"],
        "layer_ids": envelope["layer_ids"],
        "scene": scene,
    }


def workspace_scene_save(
    workspace_id: int,
    screen_id: str,
    scene: dict[str, Any],
    *,
    expected_revision: int | None,
) -> dict[str, Any]:
    """Revision-checked scene save bound to a workspace screen."""
    root, _planning_dir = _workspace_project_root(workspace_id)
    return save_screen_scene(root, screen_id, scene, expected_revision=expected_revision)


def workspace_scene_undo(workspace_id: int, screen_id: str) -> dict[str, Any]:
    root, _planning_dir = _workspace_project_root(workspace_id)
    return undo_screen_scene(root, screen_id)


def workspace_scene_redo(workspace_id: int, screen_id: str) -> dict[str, Any]:
    root, _planning_dir = _workspace_project_root(workspace_id)
    return redo_screen_scene(root, screen_id)


def workspace_scene_html(workspace_id: int, screen_id: str, state=None, viewport=None) -> dict[str, Any]:
    """Re-render the saved screen scene to HTML using project tokens, shell, and responsive rules."""
    from distr.core.planning.iface_shots import _load

    sid = _validate_screen_id(screen_id)
    _workspace, project = _load(workspace_id)
    folder = str(project.folder_location or "").strip()
    if not folder:
        raise ValueError("Project has no local folder configured.")
    root = Path(folder).expanduser().resolve()
    scene_path = _scenes_dir(root) / f"{sid}.pen"
    scene = _read_pen_json(scene_path)
    project_id = getattr(project, "id", None)
    asset_base_url = str(getattr(project, "url", "") or getattr(project, "dev_url", "") or "").strip()
    if scene.get("document", {}).get("renderer") == "measured-v1":
        theme_tokens = {}
    else:
        theme_tokens, _ = _resolve_project_theme_tokens(project_root=root, project_id=project_id)
    envelope = scene_revision_envelope(scene, screen_id=sid, scene_path=scene_path.relative_to(root).as_posix())
    result = {}
    if scene.get("document", {}).get("comparison") == "local-v1":
        from .scene_comparison import check_comparison
        result["comparison_issue"] = check_comparison(workspace_id, sid, envelope["digest"], viewport, state)
        result["widths"] = sorted({p["viewport"] for p in scene["document"]["pages"] if p.get("state") == "populated"}, reverse=True)
    return {
        **result,
        "screen_id": sid,
        "revision": envelope["revision"],
        "digest": envelope["digest"],
        "layer_ids": envelope["layer_ids"],
        "scene_path": envelope["scene_path"],
        "theme_tokens": theme_tokens,
        "height": (_select_root_frame(scene, state=state, viewport=viewport) or {}).get("height"),
        "html": render_scene_to_html(
            scene,
            project_root=root,
            project_id=project_id,
            asset_base_url=asset_base_url, state=state, viewport=viewport,
        ),
    }


def workspace_scene_status(workspace_id: int, screen_id: str) -> dict[str, Any]:
    """Return .pen scene status, tokens, and compiled tree for one workspace screen."""
    from distr.core.planning.iface_shots import _load

    sid = _validate_screen_id(screen_id)
    _workspace, project = _load(workspace_id)
    folder = str(project.folder_location or "").strip()
    if not folder:
        raise ValueError("Project has no local folder configured.")
    return load_screen_scene_status(folder, sid)


def workspace_scene_diff(
    workspace_id: int,
    screen_id: str,
    *,
    scene_path: str = "",
) -> dict[str, Any]:
    """Diff a screen's current .pen scene (or safe local override) against its .baseline.pen."""
    from distr.core.planning.iface_shots import _load

    sid = _validate_screen_id(screen_id)
    workspace, project = _load(workspace_id)
    folder = str(project.folder_location or "").strip()
    if not folder:
        raise ValueError("Project has no local folder configured.")
    root = Path(folder).expanduser().resolve()
    scenes_dir = _scenes_dir(root)
    baseline_path = scenes_dir / f"{sid}.baseline.pen"
    if not baseline_path.is_file():
        raise LookupError(f"No exported .pen baseline found for screen '{sid}'. Export .pen first.")

    if str(scene_path or "").strip():
        target_path = _resolve_safe_scene_override(root, scene_path)
    else:
        target_path = scenes_dir / f"{sid}.pen"
        if not target_path.is_file():
            raise LookupError(f"No .pen scene found for screen '{sid}'. Export .pen first.")

    baseline_doc = _read_pen_json(baseline_path)
    current_doc = _read_pen_json(target_path)
    diff = diff_open_pencil_scenes(baseline_doc, current_doc)
    _label, ws_route, _source = _screen_meta_from_workspace(workspace, sid)
    route = ws_route or str((current_doc.get("document") or {}).get("route") or "")
    agent_prompt = format_scene_diff_for_agent(diff, screen_id=sid, route=route)

    return {
        "screen_id": sid,
        "scene_path": target_path.relative_to(root).as_posix(),
        "baseline_path": baseline_path.relative_to(root).as_posix(),
        "has_changes": diff["has_changes"],
        "total_changes": diff["total_changes"],
        "summary": diff["summary"],
        "diff": diff,
        "agent_prompt": agent_prompt,
    }

# Native Pencil 2.8 documents for captured states. Keep the older DOM interchange
# format above intact for existing planning clients.
def scene_hash(value):
    from hashlib import sha256
    return sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def outline_nodes(scene):
    stack = list(reversed(scene["children"]))
    while stack:
        node = stack.pop()
        yield node
        stack.extend(reversed(node.get("children", [])))


def compile_outline(layout, page_id):
    """Absolute positioning within local frames preserves grid, stack and scroll geometry."""
    from collections import Counter, defaultdict
    if layout.get("truncated") or not layout["records"]:
        raise ValueError("Incomplete layout")
    width, height = layout["vw"], layout["ph"]
    root = dict(type="frame", id="p"+scene_hash(page_id)[:16], name="Page", layout="none",
                x=0, y=0, width=width, height=height, fill="#FFFFFF", clip=True, children=[])
    children = defaultdict(list)
    for r in layout["records"]:
        children[r["p"]].append(r)
    anchors, unsupported = {}, []
    stroke = dict(align="inside", thickness=1, fill="#A3AEBA")
    inputs = {"input","textarea","select"}

    def light_text(record):
        return record.get("lines") and min(record.get("fg2",[0,0,0])[:3]) >= 235

    def visit(parent, key, ox, oy, grid=False, muted=False):
        counts = Counter()
        layers = []
        for r in children[key]:
            x,y,w,h = r["r"]
            tag = r["t"]
            if w <= 0 or h <= 0:
                visit(parent,r["k"],ox,oy,grid,muted)
                continue
            kind = r.get("kind",tag)
            if grid and tag not in inputs and w>70 and h>50:
                kind = "card"
            if r.get("gtc"):
                kind = "grid"
            if tag=="nav" and h>2*w:
                kind = "category sidebar"
            anchor = (kind,r.get("it",""))
            counts[anchor] += 1
            uid = "n"+scene_hash([parent["id"], anchor, counts[anchor]])[:18]
            label = r.get("label","")
            frame = dict(type="frame", id=uid, name=(kind.title()+" "+label).strip(),
                         layout="none", x=x-ox, y=y-oy, width=w, height=h, children=[],
                         clip=bool(r.get("ov") and "visible" not in r["ov"]))
            anchors[uid] = dict(source=r["k"], tag=tag, kind=kind, order=len(anchors),
                                relativeWidth=round(w/parent["width"],5),
                                layout={k:r[k] for k in ("gtc","gtr","d","fd","rg","cg","jc","ai","pad",
                                                          "mar","scroll","z","ps","fz","fw","lh") if k in r})
            if r.get("unsupported"):
                unsupported.append(dict(id=uid, reason=r["unsupported"]))
            if kind in {"header","navigation","nav","card","form","table","button","category sidebar"}:
                frame["reusable"] = True
            dark = muted
            if "bg" in r:
                red,green,blue,alpha = r["bg"]
                lum = .2126*red+.7152*green+.0722*blue
                dark = lum < 145 and alpha > .45
                frame["fill"] = "#405167" if dark else "#EFF3F7" if lum<248 else "#FFFFFF"
                if alpha < 1:
                    frame["fill"] += f"{round(255*alpha):02X}"
            if r.get("bd") or kind in inputs or kind=="card":
                frame["stroke"] = stroke
            if r.get("rad"):
                frame["cornerRadius"] = min(r["rad"],w/2,h/2)
            if r.get("bi") and not r.get("media") and min(r.get("fg2",[0,0,0])[:3]) >= 235:
                dark = True
                frame["fill"] = "#405167"
            if r.get("media") or r.get("bi") and not r.get("lines") and not dark:
                frame["fill"] = "#D6DFE9" if min(w,h)>40 else "#92A1B3"
                frame["name"] = "Media / "+kind
                dark = False
                if ((tag == "canvas" and w >= width and h >= 300 and any(
                        y <= c["r"][1] < y+h and light_text(c) for c in layout["records"]))
                        or r.get("bi") and any(light_text(c) or c["t"] == "h1" and
                            any(light_text(g) for g in children[c["k"]]) for c in children[r["k"]])):
                    frame["fill"] = "#405167"
                    dark = True
                if min(w,h)>60 and r.get("media"):
                    for i,(dx,dy) in enumerate(((32,24),(12,8))):
                        frame["children"].append(dict(type="rectangle",id=uid+"m"+str(i),
                            name="Media placeholder",x=(w-dx)/2,y=(h-dy)/2,width=dx,height=dy,
                            cornerRadius=3,fill="#98A9BC" if not i else "#D6DFE9"))
            if kind in inputs:
                frame.update(fill="#FFFFFF",name="Input / "+(label or r.get("it",kind)))
                dark = False
            lines = r.get("lines",[])
            if tag in inputs and label and w>50 and h>=16:
                lines = [(x+8,y+(h-16)/2,w-16,16,label)]
            # Hero text often sits in a sibling of the image and scrim.
            if lines and min(r.get("fg2",[0,0,0])[:3]) >= 235 and not r.get("bg") and tag not in inputs:
                dark = True
            for i,(tx,ty,tw,th,copy) in enumerate(lines):
                if tw<2 or th<2:
                    continue
                element = dict(id=uid+"t"+str(i), name="Label" if copy else "Text line",
                               x=tx-x,y=ty-y,width=tw,height=th)
                if copy:
                    size = min(r.get("fz",14),th*.88,tw/(len(copy)*.58))
                    element.update(type="text",content=copy,fontFamily="Inter",fontSize=max(1,round(size,1)),
                                   fontWeight="600" if r.get("fb") else "400",textGrowth="fixed-width-height",
                                   fill="#FFFFFF" if dark else "#243449")
                else:
                    element["width"] = max(1,tw-min(4,tw*.07))
                    band = max(1,round(th*.45))
                    element.update(type="rectangle", y=ty-y+(th-band)/2, height=band,
                                   cornerRadius=min(3,band/2),fill="#E4EBF2" if dark else
                                   "#50647A" if r.get("fb") or th>=22 else "#9DADBF")
                frame["children"].append(element)
            visit(frame,r["k"],x,y,kind=="grid",dark)
            layers.append((r.get("z",0),frame))
        parent["children"].extend(f for _,f in sorted(layers,key=lambda pair:pair[0]))

    visit(root,0,0,0)
    if not anchors:
        raise ValueError("No visible objects")
    return dict(version="2.8",children=[root]), anchors, unsupported


def merge_outline(base, working, incoming):
    """Three-way merge by layer identity. Never resolve an ambiguous edit by position."""
    conflicts = []
    absent = object()

    def merge(a,b,c,path):
        if a == b:
            return c
        if a == c or b == c:
            return b
        if all(isinstance(v,dict) for v in (a,b,c)):
            out = {}
            for field in sorted(a.keys() | b.keys() | c.keys()):
                value = merge(a.get(field,absent), b.get(field,absent), c.get(field,absent), path+[field])
                if value is not absent:
                    out[field] = value
            return out
        if path[-1:] == ["children"] and all(isinstance(v,list) for v in (a,b,c)):
            old, local, new = [{n["id"]:n for n in v} for v in (a,b,c)]
            order = merge(list(old),list(local),list(new),path+["order"])
            result = []
            for uid in dict.fromkeys(order+list(old)+list(local)+list(new)):
                value = merge(old.get(uid,absent),local.get(uid,absent),new.get(uid,absent),path+[uid])
                if value is not absent:
                    result.append(value)
            return result
        conflicts.append("/".join(path))
        return b

    candidate = merge(base,working,incoming,[])
    return (working if conflicts else candidate), conflicts


def outline_svg(scene, viewport_height):
    """Render only the editor's object tree. Escape text and restrict all SVG attributes."""
    from html import escape
    import math

    def number(x):
        v = float(x)
        if not math.isfinite(v):
            raise ValueError("Non-finite geometry")
        return f"{v:g}"

    def paint(x):
        if not re.fullmatch(r"#[a-fA-F0-9]{6}(?:[a-fA-F0-9]{2})?",x):
            raise ValueError("Unsupported paint")
        return x

    root = scene["children"][0]
    width, height = number(root["width"]),number(viewport_height)
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
             f'viewBox="0 0 {width} {height}" data-scene="{scene_hash(scene)}">']

    def draw(n):
        x,y,w,h = [number(n[k]) for k in ("x","y","width","height")]
        parts.append(f'<g transform="translate({x} {y})">')
        fill = paint(n["fill"]) if "fill" in n else "none"
        if n["type"] == "text":
            size = number(n["fontSize"])
            weight = number(n.get("fontWeight",400))
            parts.append(f'<text y="{size}" font-family="Inter,Arial,sans-serif" font-size="{size}" '
                         f'font-weight="{weight}" fill="{fill}">{escape(n["content"])}</text>')
        elif n["type"] in {"frame","rectangle"}:
            radius = number(n.get("cornerRadius",0))
            rect = f'<rect width="{w}" height="{h}" rx="{radius}"'
            if n.get("clip"):
                clip_id = "c"+str(len(parts))
                parts.append(f'<clipPath id="{clip_id}">{rect}/></clipPath><g clip-path="url(#{clip_id})">')
            if fill!="none" or n.get("stroke"):
                stroke = paint(n["stroke"]["fill"]) if n.get("stroke") else "none"
                parts.append(f'{rect} fill="{fill}" stroke="{stroke}"/>')
            for child in n.get("children",[]):
                draw(child)
            if n.get("clip"):
                parts.append('</g>')
        else:
            raise ValueError("Unsupported working layer")
        parts.append('</g>')

    draw(root)
    return "".join(parts)+"</svg>"


def staged_outlines(project_id, folder=None):
    """Only explicitly reviewed scene digests may replace map previews."""
    if type(project_id) is not int or project_id < 1:
        return {}
    folder = folder or Path.home()/".decisions/evidence/pencil-phase4"/str(project_id)
    if not (folder/"reviewed.json").is_file() or not (folder/"history.json").is_file():
        return {}
    history = _read_pen_json_list(folder/"history.json")
    if not history or not re.fullmatch(r"[0-9a-f]{64}",str(history[-1])):
        return {}
    report = json.loads((folder/(history[-1]+".json")).read_text())
    if report["project"]!=project_id or scene_hash(report)!=history[-1]:
        return {}
    approved = json.loads((folder/"reviewed.json").read_text())
    matches = folder/(history[-1]+".matches.json")
    withheld = set(_read_pen_json_list(matches)) if matches.is_file() else set()
    result = {}
    for item in report["scenes"]:
        if item["viewport"]!="desktop" or item["role"]!="guest":
            continue
        uid, route = item["id"],item["route"]
        if approved.get(route)!=uid:
            continue
        state = {"status":"missing"}
        result[route] = state
        scene = item["scene"]
        if item["status"]!="candidate" or item["unsupported"] or not re.fullmatch("[0-9a-f]{64}",scene):
            continue
        if uid in withheld or approved.get(uid)!=scene:
            continue
        state.update(status="verified",scene=scene,preview=item["preview"])
    for route in approved:
        if route.startswith("/"):
            result.setdefault(route,{"status":"missing"})
    return result


def _read_pen_json_list(path):
    data = json.loads(path.read_text())
    return data if isinstance(data,list) else []


def _outline_number(value, default=0.0):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return float(default)
    if number != number or number in (float("inf"), float("-inf")):
        return float(default)
    return number


def _outline_colour(value):
    text = str(value or "").strip()
    if re.fullmatch(r"#[0-9a-fA-F]{3}", text):
        return "#" + "".join(ch * 2 for ch in text[1:])
    if re.fullmatch(r"#[0-9a-fA-F]{6}(?:[0-9a-fA-F]{2})?", text):
        return text[:7]
    match = re.fullmatch(r"rgba?\(([^)]+)\)", text)
    if match:
        parts = [part.strip() for part in match.group(1).split(",")[:3]]
        try:
            channels = [max(0, min(255, int(round(float(part))))) for part in parts]
        except ValueError:
            channels = []
        if len(channels) == 3:
            return "#" + "".join(f"{channel:02x}" for channel in channels)
    return ""


def outline_scene_from_pen(scene):
    """Map a Pencil 2.8 or exported .pen scene onto the shape outline_svg draws."""
    if not isinstance(scene, dict):
        raise ValueError("Pencil scene must be an object")
    native = isinstance(scene.get("children"), list) and bool(scene.get("children"))
    root = scene["children"][0] if native else _root_frame_of(scene)
    if not isinstance(root, dict):
        raise ValueError("Pencil scene has no root frame")
    viewport = ((scene.get("document") or {}).get("viewport") if isinstance(scene.get("document"), dict) else None) or {}
    root_width = _outline_number(root.get("width"), _outline_number(viewport.get("width"), 1440.0))
    root_height = _outline_number(root.get("height"), _outline_number(viewport.get("height"), 900.0))
    if root_width <= 0:
        root_width = _outline_number(viewport.get("width"), 1440.0) or 1440.0
    if root_height <= 0:
        root_height = _outline_number(viewport.get("height"), 900.0) or 900.0

    def colour(node, fallback=None):
        values = []
        fills = node.get("fills")
        if isinstance(fills, list):
            for fill in fills:
                if isinstance(fill, dict):
                    values.append(fill.get("color"))
                    values.append(fill.get("fill"))
                else:
                    values.append(fill)
        values.extend([node.get("fill"), node.get("backgroundColor")])
        for value in values:
            colour_value = _outline_colour(value)
            if colour_value:
                return colour_value
        return fallback

    def convert(node, origin=(0.0, 0.0), absolute=False):
        kind = str(node.get("type") or "FRAME").upper()
        width = _outline_number(node.get("width"), 0.0)
        height = _outline_number(node.get("height"), 0.0)
        x = _outline_number(node.get("x"), 0.0)
        y = _outline_number(node.get("y"), 0.0)
        if absolute and node is not root:
            x -= origin[0]
            y -= origin[1]
        out = {
            "type": "text" if kind == "TEXT" else ("rectangle" if kind in {"RECTANGLE", "COMPONENT", "IMAGE", "ELLIPSE"} else "frame"),
            "x": x,
            "y": y,
            "width": max(0.0, width),
            "height": max(0.0, height),
            "children": [],
        }
        if kind == "TEXT":
            style = node.get("style") if isinstance(node.get("style"), dict) else {}
            out["content"] = str(node.get("content") or node.get("characters") or node.get("text") or "")
            font_size = _outline_number(node.get("fontSize") or style.get("fontSize"), 14.0) or 14.0
            out["fontSize"] = max(1.0, font_size)
            weight = node.get("fontWeight") or style.get("fontWeight") or 400
            if isinstance(weight, str):
                weight = {"normal": 400, "medium": 500, "semibold": 600, "bold": 700}.get(weight.lower(), 400)
            out["fontWeight"] = weight
            out["fill"] = colour(node, "#243449")
        else:
            fill = colour(node)
            if fill:
                out["fill"] = fill
            radius = _outline_number(node.get("cornerRadius"), 0.0)
            if radius > 0:
                out["cornerRadius"] = radius
        if node is root:
            out["width"] = root_width
            out["height"] = root_height
            out["clip"] = True
        base_origin = (x + origin[0], y + origin[1]) if absolute and node is not root else (node.get("x", 0.0), node.get("y", 0.0))
        if absolute:
            base_origin = (_outline_number(node.get("x"), 0.0), _outline_number(node.get("y"), 0.0))
        out["children"] = [convert(child, base_origin, absolute) for child in node.get("children") or [] if isinstance(child, dict)]
        return out

    return {"version": "2.8", "children": [convert(root, absolute=not native)]}


def pen_scene_outline_svg(scene):
    """Render a Pencil 2.8 or exported .pen scene through the outline SVG renderer."""
    if scene.get("document", {}).get("renderer") == "measured-v1":
        from .measured_scene import render
        return render(_root_frame_of(scene), svg=True)
    outline = outline_scene_from_pen(scene)
    root = outline["children"][0]
    return outline_svg(outline, float(root.get("height") or 900))


def outline_image(project_id, scene):
    from hashlib import sha256
    preview = next((r for r in staged_outlines(project_id).values() if r.get("scene")==scene), None)
    if not preview or not scene:
        raise LookupError("No reviewed outline")
    path = Path.home()/".decisions/evidence/pencil-phase4"/str(project_id)/"objects"/(scene+".svg")
    if not path.is_file() or sha256(path.read_bytes()).hexdigest()!=preview["preview"]:
        raise LookupError("Preview missing or changed")
    return path


_SIDE_A_SHELL_TAGS = frozenset({"header", "nav", "footer"})


def _annotate_double_sided_subtree(
    node: dict[str, Any],
    *,
    owner: str,
    change: str = "existing",
) -> dict[str, Any]:
    copy = dict(node)
    copy["owner"] = owner
    copy.setdefault("change", change)
    copy.setdefault("layer_id", str(copy.get("id") or ""))
    copy.setdefault("responsive", {})
    if isinstance(copy.get("children"), list):
        copy["children"] = [
            _annotate_double_sided_subtree(ch, owner=owner, change=change)
            for ch in copy["children"]
            if isinstance(ch, dict)
        ]
    return copy


def _is_shell_node(node: dict[str, Any]) -> bool:
    prov = node.get("provenance") if isinstance(node.get("provenance"), dict) else {}
    tag = str(prov.get("tag") or "").lower()
    role = str(prov.get("role") or "").lower()
    return tag in _SIDE_A_SHELL_TAGS or role in {"banner", "navigation", "contentinfo"}


def compile_double_sided_scene(
    element_map: dict[str, Any] | None,
    *,
    screen_id: str,
    label: str = "",
    route: str = "",
    source_file: str = "",
    template_name: str | None = "site-shell",
    design_tokens: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compile a DOM element map into a Double-Sided Open Pencil scene (Side A template + Side B content).

    When ``template_name`` is None or ``"none"``, Side A is empty and all nodes belong to Side B
    (standalone page with no shared base template).
    """
    base = compile_dom_to_pen_scene(
        element_map,
        screen_id=screen_id,
        label=label,
        route=route,
        source_file=source_file,
    )
    use_template = bool(template_name and str(template_name).strip().lower() != "none")
    root = _root_frame_of(base) or {"children": []}
    raw_children = root.get("children") if isinstance(root.get("children"), list) else []

    side_a_children: list[dict[str, Any]] = []
    side_b_children: list[dict[str, Any]] = []
    for ch in raw_children:
        if not isinstance(ch, dict):
            continue
        if use_template and _is_shell_node(ch):
            side_a_children.append(_annotate_double_sided_subtree(ch, owner="template"))
        else:
            side_b_children.append(_annotate_double_sided_subtree(ch, owner="page"))

    base["double_sided"] = {
        "version": 1,
        "side_a": {
            "template": str(template_name).strip() if use_template else "none",
            "locked": use_template,
            "slots": ["main"] if use_template else [],
            "children": side_a_children,
            "node_count": sum(_count_nodes(c) for c in side_a_children),
        },
        "side_b": {
            "slot": "main" if use_template else None,
            "children": side_b_children,
            "node_count": sum(_count_nodes(c) for c in side_b_children),
        },
    }
    if isinstance(design_tokens, dict):
        base["design_contract"] = design_tokens
    return base


def _flatten_by_layer_id(nodes: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}

    def walk(items: list[dict[str, Any]]) -> None:
        for item in items:
            if not isinstance(item, dict):
                continue
            lid = str(item.get("layer_id") or item.get("id") or "")
            if lid:
                out[lid] = item
            if isinstance(item.get("children"), list):
                walk(item["children"])

    walk(nodes)
    return out


def diff_double_sided_scenes(
    baseline: dict[str, Any],
    current: dict[str, Any],
) -> dict[str, Any]:
    """Compute a 4-state diff (existing/add/edit/remove) separated by Side A vs. Side B."""
    def _diff_side(base_nodes: list[dict[str, Any]], cur_nodes: list[dict[str, Any]]) -> dict[str, Any]:
        bmap = _flatten_by_layer_id(base_nodes)
        cmap = _flatten_by_layer_id(cur_nodes)
        preserved, added, edited, removed = [], [], [], []
        for lid, cur in cmap.items():
            if lid not in bmap or cur.get("change") == "add":
                added.append({"layer_id": lid, "name": cur.get("name", ""), "change": "add"})
                continue
            if cur.get("change") == "remove":
                removed.append({"layer_id": lid, "name": cur.get("name", ""), "change": "remove"})
                continue
            prev = bmap[lid]
            deltas: dict[str, Any] = {}
            for field in ("name", "characters", "x", "y", "width", "height", "fills", "cornerRadius", "erd", "state"):
                if prev.get(field) != cur.get(field):
                    deltas[field] = {"before": prev.get(field), "after": cur.get(field)}
            if deltas or cur.get("change") == "edit":
                edited.append({
                    "layer_id": lid,
                    "name": cur.get("name", ""),
                    "change": "edit",
                    "deltas": deltas,
                    "source_hint": cur.get("provenance", {}).get("source_hint") if isinstance(cur.get("provenance"), dict) else None,
                })
            else:
                preserved.append(lid)
        for lid, prev in bmap.items():
            if lid not in cmap:
                removed.append({"layer_id": lid, "name": prev.get("name", ""), "change": "remove"})
        return {
            "existing_preserved": preserved,
            "added": added,
            "edited": edited,
            "removed": removed,
        }

    b_ds = baseline.get("double_sided") if isinstance(baseline.get("double_sided"), dict) else {}
    c_ds = current.get("double_sided") if isinstance(current.get("double_sided"), dict) else {}
    side_a_diff = _diff_side(
        (b_ds.get("side_a") or {}).get("children") or [],
        (c_ds.get("side_a") or {}).get("children") or [],
    )
    side_b_diff = _diff_side(
        (b_ds.get("side_b") or {}).get("children") or [],
        (c_ds.get("side_b") or {}).get("children") or [],
    )
    side_a_changed = bool(side_a_diff["added"] or side_a_diff["edited"] or side_a_diff["removed"])
    return {
        "template": (c_ds.get("side_a") or {}).get("template", "none"),
        "template_blast_radius": side_a_changed,
        "side_a": side_a_diff,
        "side_b": side_b_diff,
    }
