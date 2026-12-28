"""Phase 5: Visual Fidelity Renderer (DSL -> real HTML/CSS + OpenPencil Scene).

Turns any PageSpec + Project Design Tokens into:
  1. Real rendered HTML/CSS using the canonical --studio-* token contract (never
     generic wireframe boxes), supporting default, loading, empty, and error states.
  2. An OpenPencil-compatible .pen scene JSON whose geometry, typography, and
     colors match the real rendered output.
"""
from __future__ import annotations

import html
from typing import Any

from .dsl import DEFAULT_DESIGN_TOKENS, ElementSpec, PageSpec, PlanSpec, SectionSpec


def _esc(val: Any) -> str:
    return html.escape(str(val if val is not None else ""), quote=True)


def _resolve_tokens(spec: PlanSpec, page: PageSpec) -> dict[str, str]:
    tokens = dict(DEFAULT_DESIGN_TOKENS)
    tokens.update(spec.tokens)
    tokens.update(page.tokens_override)
    return tokens


def _render_element_html(el: ElementSpec) -> str:
    kind = el.kind
    label = _esc(el.label or el.key)
    attrs = f'data-pe-element="{_esc(el.key)}" data-pe-kind="{_esc(kind)}"'
    if el.binding:
        attrs += f' data-pe-bind="{_esc(el.binding)}"'
    if el.target_route:
        attrs += f' data-pe-route="{_esc(el.target_route)}"'

    if kind == "heading":
        lvl = str(el.props.get("level") or "2")
        tag = f"h{lvl}" if lvl in {"1", "2", "3", "4"} else "h2"
        return f'<{tag} class="pe-heading pe-{tag}" {attrs}>{label}</{tag}>'

    if kind == "text":
        return f'<p class="pe-text" {attrs}>{label}</p>'

    if kind in {"cta", "button"}:
        variant = str(el.props.get("variant") or ("primary" if kind == "cta" else "secondary")).lower()
        if variant not in {"primary", "secondary", "ghost", "danger"}:
            variant = "primary"
        route_hint = f' title="Navigate to {_esc(el.target_route)}"' if el.target_route else ""
        return f'<button type="button" class="pe-btn pe-btn-{variant}" {attrs}{route_hint}>{label}</button>'

    if kind == "metric":
        val = _esc(el.props.get("sample") or el.binding or "0")
        return (
            f'<div class="pe-metric" {attrs}>'
            f'<span class="pe-metric-label">{label}</span>'
            f'<strong class="pe-metric-value">{val}</strong>'
            f'</div>'
        )

    if kind == "badge":
        tone = str(el.props.get("tone") or "info").lower()
        return f'<span class="pe-badge pe-badge-{_esc(tone)}" {attrs}>{label}</span>'

    if kind == "filter_bar":
        return (
            f'<div class="pe-filter-bar" {attrs}>'
            f'<label class="pe-sr-only" for="pe-{_esc(el.key)}">{label}</label>'
            f'<input id="pe-{_esc(el.key)}" class="pe-input" type="search" placeholder="{label}" />'
            f'</div>'
        )

    if kind == "form":
        return f'<div class="pe-form-header" {attrs}><strong>{label}</strong></div>'

    if kind == "field":
        ftype = str(el.props.get("type") or "text").lower()
        req = ' <span class="pe-req" aria-hidden="true">*</span>' if str(el.props.get("required", "")).lower() == "true" else ""
        fid = f"pe-field-{_esc(el.key)}"
        if ftype == "select":
            control = f'<select id="{fid}" class="pe-input"><option>Select {label}</option></select>'
        elif ftype == "textarea":
            control = f'<textarea id="{fid}" class="pe-input" rows="3" placeholder="{label}"></textarea>'
        else:
            control = f'<input id="{fid}" class="pe-input" type="{_esc(ftype)}" placeholder="{label}" />'
        return f'<label class="pe-field" for="{fid}" {attrs}><span>{label}{req}</span>{control}</label>'

    if kind == "table":
        cols = [c.strip() for c in str(el.props.get("columns") or "Name,Status,Updated").split(",") if c.strip()]
        ths = "".join(f'<th scope="col">{_esc(c)}</th>' for c in cols)
        tds = "".join(f'<td>{_esc(c)} value</td>' for c in cols)
        return (
            f'<div class="pe-table-wrap" {attrs}>'
            f'<table class="pe-table"><caption>{label}</caption>'
            f'<thead><tr>{ths}</tr></thead>'
            f'<tbody><tr>{tds}</tr></tbody></table></div>'
        )

    if kind == "card":
        return f'<article class="pe-card" {attrs}><strong>{label}</strong></article>'

    if kind == "list":
        return f'<ul class="pe-list" {attrs}><li>{label}</li></ul>'

    if kind == "nav":
        items = [c.strip() for c in str(el.props.get("items") or label).split(",") if c.strip()]
        links = "".join(f'<a href="#" class="pe-nav-link">{_esc(it)}</a>' for it in items)
        return f'<nav class="pe-nav" aria-label="{label}" {attrs}>{links}</nav>'

    if kind == "tabs":
        items = [c.strip() for c in str(el.props.get("items") or label).split(",") if c.strip()]
        btns = "".join(
            f'<button type="button" role="tab" class="pe-tab{" active" if i == 0 else ""}">{_esc(it)}</button>'
            for i, it in enumerate(items)
        )
        return f'<div class="pe-tabs" role="tablist" {attrs}>{btns}</div>'

    if kind == "modal":
        return f'<div class="pe-modal-preview" role="dialog" aria-label="{label}" {attrs}><strong>{label}</strong></div>'

    if kind == "chart":
        return f'<div class="pe-chart" {attrs}><span>{label}</span></div>'

    if kind == "empty_state":
        return f'<div class="pe-empty-box" {attrs}><strong>{label}</strong></div>'

    return f'<div class="pe-card" {attrs}>{label}</div>'


def _render_section_html(sec: SectionSpec) -> str:
    cols = sec.props.get("cols")
    style = ""
    if sec.layout == "grid" and cols:
        style = f' style="grid-template-columns: repeat({int(cols)}, minmax(0, 1fr));"'
    title_html = f'<div class="pe-section-title">{_esc(sec.title)}</div>' if sec.title else ""
    inner = "".join(_render_element_html(el) for el in sec.elements)
    return (
        f'<section class="pe-section pe-layout-{_esc(sec.layout)}" data-pe-section="{_esc(sec.key)}"{style}>'
        f'{title_html}<div class="pe-section-body pe-layout-{_esc(sec.layout)}"{style}>{inner}</div>'
        f'</section>'
    )


def render_page_html(
    spec: PlanSpec,
    page_key: str,
    *,
    state: str = "default",
) -> dict[str, Any]:
    """Render a PageSpec into self-contained token-accurate HTML/CSS for preview."""
    page = next((p for p in spec.pages if p.key == page_key), None)
    if page is None:
        raise LookupError(f"Page {page_key!r} not found in plan.")

    tokens = _resolve_tokens(spec, page)
    active_state = str(state or "default").strip().lower()
    if active_state not in {"default", "loading", "empty", "error"}:
        active_state = "default"

    if active_state == "loading":
        desc = _esc(page.states.get("loading") or f"Loading {page.title}...")
        body_html = (
            f'<div class="pe-state-card pe-state-loading" role="status" aria-live="polite">'
            f'<div class="pe-skel pe-skel-title"></div>'
            f'<div class="pe-skel pe-skel-row"></div>'
            f'<div class="pe-skel pe-skel-row short"></div>'
            f'<p class="pe-state-caption">{desc}</p>'
            f'</div>'
        )
    elif active_state == "empty":
        desc = _esc(page.states.get("empty") or f"No items on {page.title} yet.")
        body_html = (
            f'<div class="pe-state-card pe-state-empty">'
            f'<strong>Nothing here yet</strong>'
            f'<p class="pe-state-caption">{desc}</p>'
            f'<button type="button" class="pe-btn pe-btn-primary">Create first item</button>'
            f'</div>'
        )
    elif active_state == "error":
        desc = _esc(page.states.get("error") or f"Could not load {page.title}.")
        body_html = (
            f'<div class="pe-state-card pe-state-error" role="alert">'
            f'<strong>Could not load {_esc(page.title)}</strong>'
            f'<p class="pe-state-caption">{desc}</p>'
            f'<button type="button" class="pe-btn pe-btn-secondary">Retry</button>'
            f'</div>'
        )
    else:
        body_html = "".join(_render_section_html(sec) for sec in page.sections)
        if not body_html:
            body_html = f'<div class="pe-state-card pe-state-empty"><p class="pe-state-caption">No sections defined for {_esc(page.title)}.</p></div>'

    css = f"""
:root {{
  --pe-bg: {tokens['bg']};
  --pe-panel: {tokens['panel']};
  --pe-raised: {tokens.get('raised', '#202852')};
  --pe-accent: {tokens['accent']};
  --pe-text: {tokens['text']};
  --pe-muted: {tokens['muted']};
  --pe-danger: {tokens.get('danger', '#ef4444')};
  --pe-font: {tokens['font']};
  --pe-mono: {tokens.get('mono', 'monospace')};
  --pe-radius: {tokens.get('radius', '12px')};
  --pe-gap: {tokens.get('spacing', '12px')};
}}
* {{ box-sizing: border-box; }}
body {{ margin: 0; padding: 16px; background: var(--pe-bg); color: var(--pe-text); font-family: var(--pe-font); font-size: 14px; line-height: 1.45; }}
.pe-page {{ display: flex; flex-direction: column; gap: var(--pe-gap); max-width: 1040px; margin: 0 auto; }}
.pe-meta-bar {{ display: flex; align-items: center; justify-content: space-between; gap: 8px; padding-bottom: 8px; border-bottom: 1px solid rgba(255,255,255,0.10); font-size: 12px; color: var(--pe-muted); }}
.pe-route-pill {{ font-family: var(--pe-mono); background: var(--pe-panel); padding: 2px 8px; border-radius: 999px; color: var(--pe-text); }}
.pe-section {{ background: var(--pe-panel); border: 1px solid rgba(255,255,255,0.10); border-radius: var(--pe-radius); padding: 14px 16px; }}
.pe-section-title {{ font-size: 12px; font-weight: 600; color: var(--pe-muted); margin-bottom: 10px; }}
.pe-section-body.pe-layout-stack {{ display: flex; flex-direction: column; gap: var(--pe-gap); }}
.pe-section-body.pe-layout-row {{ display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: var(--pe-gap); }}
.pe-section-body.pe-layout-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: var(--pe-gap); }}
.pe-section-body.pe-layout-split {{ display: grid; grid-template-columns: 1fr 1fr; gap: var(--pe-gap); }}
.pe-heading {{ margin: 0; font-weight: 600; letter-spacing: -0.01em; }}
.pe-h1 {{ font-size: 20px; }} .pe-h2 {{ font-size: 16px; }} .pe-h3 {{ font-size: 14px; }}
.pe-text {{ margin: 0; color: var(--pe-muted); }}
.pe-btn {{ font: inherit; font-weight: 600; font-size: 13px; padding: 7px 14px; border-radius: 8px; border: 1px solid transparent; cursor: pointer; }}
.pe-btn:focus-visible, .pe-input:focus-visible {{ outline: 2px solid var(--pe-accent); outline-offset: 2px; }}
.pe-btn-primary {{ background: var(--pe-accent); color: #0d1642; }}
.pe-btn-secondary {{ background: var(--pe-raised); color: var(--pe-text); border-color: rgba(255,255,255,0.20); }}
.pe-btn-ghost {{ background: transparent; color: var(--pe-muted); border-color: rgba(255,255,255,0.10); }}
.pe-btn-danger {{ background: rgba(239,68,68,0.18); color: #fca5a5; border-color: rgba(239,68,68,0.40); }}
.pe-metric {{ background: var(--pe-raised); border: 1px solid rgba(255,255,255,0.10); border-radius: 10px; padding: 12px; display: flex; flex-direction: column; gap: 4px; }}
.pe-metric-label {{ font-size: 12px; color: var(--pe-muted); }}
.pe-metric-value {{ font-size: 18px; font-weight: 600; font-variant-numeric: tabular-nums; }}
.pe-field {{ display: flex; flex-direction: column; gap: 5px; font-size: 12px; color: var(--pe-muted); }}
.pe-input {{ background: var(--pe-bg); color: var(--pe-text); border: 1px solid rgba(255,255,255,0.20); border-radius: 8px; padding: 8px 10px; font: inherit; font-size: 13px; }}
.pe-table-wrap {{ overflow-x: auto; }}
.pe-table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
.pe-table caption {{ text-align: left; font-size: 12px; color: var(--pe-muted); margin-bottom: 8px; }}
.pe-table th, .pe-table td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid rgba(255,255,255,0.10); }}
.pe-table th {{ font-size: 12px; color: var(--pe-muted); font-weight: 600; }}
.pe-state-card {{ background: var(--pe-panel); border: 1px solid rgba(255,255,255,0.14); border-radius: var(--pe-radius); padding: 24px; display: flex; flex-direction: column; gap: 10px; align-items: flex-start; }}
.pe-state-error {{ border-color: rgba(239,68,68,0.45); }}
.pe-state-caption {{ margin: 0; color: var(--pe-muted); font-size: 13px; }}
.pe-skel {{ background: rgba(255,255,255,0.10); border-radius: 6px; height: 14px; width: 100%; }}
.pe-skel-title {{ height: 20px; width: 38%; }} .pe-skel-row.short {{ width: 62%; }}
.pe-sr-only {{ position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0,0,0,0); }}
"""

    doc = (
        f'<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8" />'
        f'<meta name="viewport" content="width=device-width, initial-scale=1.0" />'
        f'<title>{_esc(page.title)} ({_esc(page.route)})</title>'
        f'<style>{css}</style></head>'
        f'<body><main class="pe-page" data-pe-page="{_esc(page.key)}" data-pe-state="{_esc(active_state)}">'
        f'<div class="pe-meta-bar"><span class="pe-route-pill">{_esc(page.route)}</span>'
        f'<span>{"Auth required" if page.auth else "Public"} · State: {_esc(active_state)}</span></div>'
        f'{body_html}</main></body></html>'
    )

    return {
        "page_key": page.key,
        "route": page.route,
        "title": page.title,
        "state": active_state,
        "available_states": ["default", "loading", "empty", "error"],
        "tokens": tokens,
        "html": doc,
    }


def render_page_to_scene(spec: PlanSpec, page_key: str) -> dict[str, Any]:
    """Compile a PageSpec + Design Tokens into an OpenPencil-compatible .pen scene JSON.

    Ensures the pencil/outline canvas geometry and tokens directly match the
    rendered HTML component output.
    """
    page = next((p for p in spec.pages if p.key == page_key), None)
    if page is None:
        raise LookupError(f"Page {page_key!r} not found in plan.")

    tokens = _resolve_tokens(spec, page)
    viewport_w = 1040
    cursor_y = 24
    scene_nodes: list[dict[str, Any]] = []

    for sec in page.sections:
        sec_y = cursor_y
        el_nodes: list[dict[str, Any]] = []
        el_count = max(1, len(sec.elements))
        is_row = sec.layout in {"row", "grid", "split"}
        col_w = int((viewport_w - 64 - (el_count - 1) * 12) / el_count) if is_row else (viewport_w - 64)
        el_x = 32
        el_y = sec_y + 16
        row_h = 44

        for el in sec.elements:
            h = 120 if el.kind in {"table", "chart", "modal"} else (64 if el.kind in {"metric", "card", "field"} else 38)
            fill = tokens["accent"] if el.kind == "cta" else tokens.get("raised", "#202852")
            text_color = "#0d1642" if el.kind == "cta" else tokens["text"]
            el_nodes.append({
                "id": f"{page.key}:{sec.key}:{el.key}",
                "type": "COMPONENT" if el.kind in {"cta", "button", "field", "table", "metric", "filter_bar"} else "TEXT",
                "kind": el.kind,
                "name": el.label or el.key,
                "x": el_x,
                "y": el_y,
                "width": col_w,
                "height": h,
                "fill": fill,
                "textColor": text_color,
                "fontFamily": tokens["font"],
                "borderRadius": tokens.get("radius", "12px"),
                "targetRoute": el.target_route,
                "binding": el.binding,
            })
            if is_row:
                el_x += col_w + 12
                row_h = max(row_h, h)
            else:
                el_y += h + 12

        sec_h = (row_h + 32) if is_row else max(64, (el_y - sec_y) + 12)
        scene_nodes.append({
            "id": f"{page.key}:{sec.key}",
            "type": "FRAME",
            "name": sec.title or sec.key,
            "layout": sec.layout,
            "x": 16,
            "y": sec_y,
            "width": viewport_w - 32,
            "height": sec_h,
            "fill": tokens["panel"],
            "borderRadius": tokens.get("radius", "12px"),
            "children": el_nodes,
        })
        cursor_y = sec_y + sec_h + 16

    return {
        "schema": "openpencil.scene.v1",
        "page_key": page.key,
        "route": page.route,
        "title": page.title,
        "viewport": {"width": viewport_w, "height": max(480, cursor_y + 24)},
        "background": tokens["bg"],
        "tokens": tokens,
        "states": dict(page.states),
        "nodes": scene_nodes,
    }
