"""Project DESIGN.md contract extractor, Double-Sided Side A/B classifier, and validator.

Extracts measured design tokens from captured layout_probe records or DOM element maps,
classifies shared shell chrome (Side A: Base Template) vs. page-owned content (Side B:
Slot Payload), emits a DESIGN.md document conforming to the YAML-front-matter spec, and
checks WCAG AA contrast pairs and required token groups.
"""
from __future__ import annotations

from collections import Counter
from typing import Any


_SHELL_TAGS = frozenset({"header", "nav", "footer"})


def _rgba_to_hex(value: Any) -> str | None:
    if isinstance(value, str):
        text = value.strip().lower()
        if text.startswith("#") and len(text) in (4, 7):
            if len(text) == 4:
                return f"#{text[1]*2}{text[2]*2}{text[3]*2}"
            return text
        return None
    if not isinstance(value, (list, tuple)) or len(value) < 3:
        return None
    if len(value) >= 4:
        try:
            if float(value[3]) <= 0.01:
                return None
        except (TypeError, ValueError):
            return None
    try:
        r = max(0, min(255, int(value[0])))
        g = max(0, min(255, int(value[1])))
        b = max(0, min(255, int(value[2])))
    except (TypeError, ValueError):
        return None
    return f"#{r:02x}{g:02x}{b:02x}"


def _relative_luminance(hex_color: str) -> float:
    h = hex_color.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    rgb = [int(h[i : i + 2], 16) / 255.0 for i in (0, 2, 4)]

    def lin(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (lin(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(fg_hex: str, bg_hex: str) -> float:
    """Return WCAG 2.x contrast ratio between two hex colors."""
    l1 = _relative_luminance(fg_hex)
    l2 = _relative_luminance(bg_hex)
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return round((hi + 0.05) / (lo + 0.05), 2)


def _is_neutral(hex_color: str) -> bool:
    h = hex_color.lstrip("#")
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return max(r, g, b) - min(r, g, b) <= 18


def extract_tokens_from_layout(layout: dict[str, Any]) -> dict[str, Any]:
    """Extract measured color, typography, and radius tokens from layout_probe records."""
    records = layout.get("records") if isinstance(layout, dict) else None
    if not isinstance(records, list):
        records = []

    fg_counts: Counter[str] = Counter()
    bg_counts: Counter[str] = Counter()
    font_sizes: Counter[int] = Counter()
    font_weights: Counter[int] = Counter()
    radii: Counter[int] = Counter()

    for rec in records:
        if not isinstance(rec, dict):
            continue
        for key in ("fg2", "fg"):
            hx = _rgba_to_hex(rec.get(key))
            if hx:
                fg_counts[hx] += 1
        for key in ("bg2", "bg"):
            hx = _rgba_to_hex(rec.get(key))
            if hx:
                bg_counts[hx] += 1
        fz = rec.get("fz")
        if isinstance(fz, (int, float)) and 8 <= fz <= 96:
            font_sizes[int(round(fz))] += 1
        fw = rec.get("fw")
        if isinstance(fw, (int, float)) and 100 <= fw <= 900:
            font_weights[int(round(fw))] += 1
        rad = rec.get("rad")
        if isinstance(rad, (int, float)) and 0 < rad <= 9999:
            radii[int(round(rad))] += 1

    # Select semantic roles from measured frequencies
    surface = "#ffffff" if "#ffffff" in bg_counts else (bg_counts.most_common(1)[0][0] if bg_counts else "#ffffff")
    accent_candidates = [c for c, _ in bg_counts.most_common() if not _is_neutral(c)]
    if not accent_candidates:
        accent_candidates = [c for c, _ in fg_counts.most_common() if not _is_neutral(c)]
    primary_accent = accent_candidates[0] if accent_candidates else "#00adef"

    link_candidates = [
        c for c, _ in fg_counts.most_common()
        if not _is_neutral(c) and c != primary_accent
    ]
    link_color = link_candidates[0] if link_candidates else primary_accent

    dark_surfaces = [
        c for c, _ in bg_counts.most_common()
        if _is_neutral(c) and _relative_luminance(c) < 0.08
    ]
    footer_surface = dark_surfaces[0] if dark_surfaces else "#212121"

    subtle_surfaces = [
        c for c, _ in bg_counts.most_common()
        if c != surface and _relative_luminance(c) > 0.85
    ]
    surface_subtle = subtle_surfaces[0] if subtle_surfaces else "#fafafa"

    text_primary = "#000000" if "#000000" in fg_counts else "#111827"
    muted_candidates = [
        c for c, _ in fg_counts.most_common()
        if _is_neutral(c) and 0.05 < _relative_luminance(c) < 0.45
    ]
    text_muted = muted_candidates[0] if muted_candidates else "#616161"

    sorted_sizes = sorted(font_sizes.keys())
    sorted_weights = sorted(font_weights.keys())
    sorted_radii = sorted(r for r in radii.keys() if r <= 64)

    return {
        "colors": {
            "primary": primary_accent,
            "link": link_color,
            "surface": surface,
            "surface-subtle": surface_subtle,
            "footer-surface": footer_surface,
            "text": text_primary,
            "text-muted": text_muted,
        },
        "typography": {
            "sizes_px": sorted_sizes,
            "weights": sorted_weights,
            "body_px": 14 if 14 in font_sizes else (16 if 16 in font_sizes else (sorted_sizes[0] if sorted_sizes else 14)),
            "heading_px": max((s for s in sorted_sizes if s <= 32), default=24),
        },
        "rounded": {
            "sm": f"{sorted_radii[0]}px" if sorted_radii else "4px",
            "md": f"{sorted_radii[min(2, len(sorted_radii) - 1)]}px" if sorted_radii else "8px",
            "pill": "9999px",
        },
        "measured": {
            "viewport": [layout.get("vw", 0), layout.get("vh", 0)],
            "record_count": len(records),
            "fg_top": fg_counts.most_common(8),
            "bg_top": bg_counts.most_common(8),
        },
    }


def split_template_and_content(
    layout: dict[str, Any],
    *,
    template_name: str | None = "site-shell",
) -> dict[str, Any]:
    """Classify captured layout records into Side A (Base Template) vs. Side B (Page Content).

    When ``template_name`` is None or ``"none"``, all visible records belong to Side B
    (standalone page with no shared base template).
    """
    records = layout.get("records") if isinstance(layout, dict) else None
    if not isinstance(records, list):
        records = []

    use_template = bool(template_name and str(template_name).strip().lower() != "none")
    by_key = {r["k"]: r for r in records if isinstance(r, dict) and "k" in r}

    shell_roots: set[int] = set()
    if use_template:
        for r in records:
            if isinstance(r, dict) and r.get("t") in _SHELL_TAGS and "k" in r:
                shell_roots.add(r["k"])

    def _in_shell(rec: dict[str, Any]) -> bool:
        if not use_template:
            return False
        cur = rec.get("k")
        seen: set[int] = set()
        while cur in by_key and cur not in seen:
            seen.add(cur)
            if cur in shell_roots:
                return True
            cur = by_key[cur].get("p")
        return False

    side_a: list[dict[str, Any]] = []
    side_b: list[dict[str, Any]] = []
    for r in records:
        if not isinstance(r, dict):
            continue
        tag = r.get("t")
        if tag == "body":
            continue
        entry = {
            "k": r.get("k"),
            "tag": tag,
            "rect": r.get("r"),
            "label": (r.get("label") or r.get("tx") or "")[:80],
            "change": "existing",
        }
        if _in_shell(r):
            side_a.append(entry)
        else:
            side_b.append(entry)

    return {
        "template": str(template_name) if use_template else "none",
        "slots": ["main"] if use_template else [],
        "side_a_count": len(side_a),
        "side_b_count": len(side_b),
        "side_a": side_a,
        "side_b": side_b,
    }


def validate_design_contract(tokens: dict[str, Any]) -> dict[str, Any]:
    """Validate required token sections and WCAG AA contrast ratios."""
    findings: list[dict[str, str]] = []
    colors = tokens.get("colors") if isinstance(tokens, dict) else None
    if not isinstance(colors, dict) or not colors:
        findings.append({"severity": "error", "path": "colors", "message": "Missing colors section."})
        return {"ok": False, "findings": findings}

    for required in ("primary", "surface", "text"):
        if not colors.get(required):
            findings.append({
                "severity": "error",
                "path": f"colors.{required}",
                "message": f"Missing required color token '{required}'.",
            })

    surface = colors.get("surface")
    text = colors.get("text")
    text_muted = colors.get("text-muted")
    link = colors.get("link")
    if surface and text:
        ratio = contrast_ratio(text, surface)
        if ratio < 4.5:
            findings.append({
                "severity": "error",
                "path": "colors.text",
                "message": f"Primary text {text} on {surface} fails WCAG AA ({ratio}:1 < 4.5:1).",
            })
    if surface and text_muted:
        ratio = contrast_ratio(text_muted, surface)
        if ratio < 4.5:
            findings.append({
                "severity": "warning",
                "path": "colors.text-muted",
                "message": f"Muted text {text_muted} on {surface} is below 4.5:1 ({ratio}:1).",
            })
    if surface and link:
        ratio = contrast_ratio(link, surface)
        if ratio < 4.5:
            findings.append({
                "severity": "warning",
                "path": "colors.link",
                "message": f"Link color {link} on {surface} is below 4.5:1 ({ratio}:1).",
            })

    errors = [f for f in findings if f["severity"] == "error"]
    return {"ok": len(errors) == 0, "findings": findings}


def emit_design_md(
    project_name: str,
    tokens: dict[str, Any],
    *,
    template_name: str = "site-shell",
    reference_route: str = "/",
    notes: list[str] | None = None,
) -> str:
    """Emit a DESIGN.md document with YAML front matter and human-readable rationale."""
    c = tokens.get("colors") or {}
    t = tokens.get("typography") or {}
    r = tokens.get("rounded") or {}
    body_px = t.get("body_px", 14)
    heading_px = t.get("heading_px", 24)
    sizes = t.get("sizes_px") or [12, 14, 16, 24]
    weights = t.get("weights") or [400, 600, 700]

    lines = [
        "---",
        'version: "alpha"',
        f"name: {project_name}",
        f'description: "Measured design contract extracted from {reference_route}"',
        "colors:",
        f'  primary: "{c.get("primary", "#00adef")}"',
        f'  link: "{c.get("link", "#075985")}"',
        f'  surface: "{c.get("surface", "#ffffff")}"',
        f'  surface-subtle: "{c.get("surface-subtle", "#fafafa")}"',
        f'  footer-surface: "{c.get("footer-surface", "#212121")}"',
        f'  text: "{c.get("text", "#000000")}"',
        f'  text-muted: "{c.get("text-muted", "#616161")}"',
        "typography:",
        "  body:",
        f'    fontSize: "{body_px}px"',
        "    fontWeight: 400",
        "  heading:",
        f'    fontSize: "{heading_px}px"',
        "    fontWeight: 700",
        f"  scalePx: [{', '.join(str(s) for s in sizes)}]",
        f"  weights: [{', '.join(str(w) for w in weights)}]",
        "rounded:",
        f'  sm: "{r.get("sm", "4px")}"',
        f'  md: "{r.get("md", "8px")}"',
        f'  pill: "{r.get("pill", "9999px")}"',
        "spacing:",
        '  xs: "4px"',
        '  sm: "8px"',
        '  md: "12px"',
        '  lg: "16px"',
        '  xl: "24px"',
        "doubleSided:",
        f'  defaultTemplate: "{template_name}"',
        '  slots: ["main"]',
        "---",
        "",
        f"# {project_name} DESIGN.md",
        "",
        "## Overview",
        f"Measured visual contract for {project_name}, anchored to `{reference_route}`.",
        "Every Open Pencil page, Sketch-to-Pencil composition, and AI build ticket must conform to these tokens.",
        "",
        "## Double-Sided Separation",
        f"- **Side A (Base Template: `{template_name}`):** Shared utility strip, brand header, global search, and dark site footer (plus mobile bottom bar on 390px). Locked by default during page editing.",
        "- **Side B (Page Content: `slot name=\"main\"`):** Page-owned heading, controls, tables, forms, empty/loading/error states, and local instance overrides.",
        "",
        "## Provenance & Change Rules",
        "- `existing`: preserve verbatim in source code.",
        "- `add`: implement using only the tokens above and `ui-ux-system` rules.",
        "- `edit`: apply exact property delta only; preserve siblings and shared template.",
        "- `remove`: delete cleanly along with unused handlers.",
    ]
    if notes:
        lines.extend(["", "## Project Notes", *[f"- {n}" for n in notes]])
    return "\n".join(lines) + "\n"
