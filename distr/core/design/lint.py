"""DESIGN.md linter: schema, token references, section order, WCAG contrast, studio contract."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .tokens import (
    META_KEYS,
    SECTION_ORDER,
    TOKEN_GROUPS,
    contrast_ratio,
    is_colour,
    missing_references,
    parse_design_md,
    resolve_references,
    split_frontmatter,
)

ALLOWED_COMPONENT_PROPS = {"backgroundColor", "textColor", "typography", "rounded", "padding", "size",
                           "height", "width"}


def _finding(severity: str, path: str, message: str, code: str) -> dict[str, Any]:
    return {"severity": severity, "path": path, "message": message, "code": code}


def lint_text(text: str) -> dict[str, Any]:
    """Lint DESIGN.md text; returns structured JSON findings + summary."""
    findings: list[dict[str, Any]] = []
    front, body, error = split_frontmatter(text)
    if error:
        findings.append(_finding("error", "frontmatter", error, "frontmatter_error"))
        front = {}

    if not str((front or {}).get("name") or "").strip():
        findings.append(_finding("error", "name", "DESIGN.md must declare a name", "missing_name"))

    for key in (front or {}):
        if key not in TOKEN_GROUPS and key not in META_KEYS and key not in {"$schema"}:
            findings.append(_finding("warning", str(key), f"unknown top-level key {key!r}", "unknown_group"))

    # colours validity
    colours = (front or {}).get("colors") if isinstance((front or {}).get("colors"), dict) else {}
    for name, value in colours.items():
        if isinstance(value, dict):
            for sub, sub_value in value.items():
                if not is_colour(sub_value):
                    findings.append(_finding("error", f"colors.{name}.{sub}", f"invalid colour value {sub_value!r}", "invalid_colour"))
        elif not is_colour(value):
            findings.append(_finding("error", f"colors.{name}", f"invalid colour value {value!r}", "invalid_colour"))

    # dimension checks
    for group in ("rounded", "spacing"):
        values = (front or {}).get(group) if isinstance((front or {}).get(group), dict) else {}
        for name, value in values.items():
            if isinstance(value, dict):
                findings.append(_finding("warning", f"{group}.{name}", "nested group without dimensions", "nested_dimension"))
                continue
            text_value = str(value).strip()
            if group == "spacing" and text_value.replace(".", "", 1).isdigit():
                continue  # bare numbers allowed for spacing per spec
            if not any(text_value.endswith(unit) for unit in ("px", "rem", "em")):
                findings.append(_finding("error", f"{group}.{name}", f"dimension {value!r} needs a px/rem/em unit", "invalid_dimension"))

    # typography checks
    typography = (front or {}).get("typography") if isinstance((front or {}).get("typography"), dict) else {}
    for name, value in typography.items():
        if not isinstance(value, dict):
            findings.append(_finding("error", f"typography.{name}", "typography token must be an object", "invalid_typography"))
            continue
        if not str(value.get("fontFamily") or "").strip():
            findings.append(_finding("error", f"typography.{name}.fontFamily", "fontFamily is required", "missing_font_family"))

    # motion checks
    motion = (front or {}).get("motion") if isinstance((front or {}).get("motion"), dict) else {}
    for name, value in motion.items():
        if not isinstance(value, dict):
            findings.append(_finding("warning", f"motion.{name}", "motion token should be an object", "invalid_motion"))
            continue
        duration = str(value.get("duration") or "").strip()
        if duration and not duration.endswith("ms"):
            findings.append(_finding("error", f"motion.{name}.duration", f"duration {duration!r} must be in ms", "invalid_duration"))

    # component tokens: references, properties, contrast
    components = (front or {}).get("components") if isinstance((front or {}).get("components"), dict) else {}
    for comp_path, ref in missing_references(front or {}):
        findings.append(_finding("error", comp_path, f"unresolved token reference {{{ref}}}", "broken_token_reference"))
    for comp_name, comp in components.items():
        if not isinstance(comp, dict):
            findings.append(_finding("warning", f"components.{comp_name}", "component must be an object", "invalid_component"))
            continue
        for prop in comp:
            if prop not in ALLOWED_COMPONENT_PROPS:
                findings.append(_finding("warning", f"components.{comp_name}.{prop}", f"unknown component property {prop!r}", "unknown_component_property"))
        resolved = resolve_references(comp, front or {})
        bg = resolved.get("backgroundColor")
        fg = resolved.get("textColor")
        if bg is not None and fg is not None and is_colour(bg) and is_colour(fg):
            ratio = contrast_ratio(fg, bg, backdrop=str(colours.get("panel") or "#1b2140"))
            if ratio is not None and ratio < 4.5:
                findings.append(_finding(
                    "error", f"components.{comp_name}",
                    f"textColor ({fg}) on backgroundColor ({bg}) has contrast ratio {ratio}:1 — fails WCAG AA 4.5:1",
                    "contrast_below_aa"))

    # body sections: order + missing
    parsed = parse_design_md(text)
    order = [s for s in parsed["order"]]
    omitted_norm = {str(x).strip().lower() for x in ((front or {}).get("omitted") or [])}
    positions = []
    for name in order:
        canonical = name
        if canonical not in SECTION_ORDER:
            findings.append(_finding("warning", f"sections.{canonical}", f"unknown section {canonical!r}", "unknown_section"))
            continue
        positions.append((SECTION_ORDER.index(canonical), canonical))
    for previous, current in zip(positions, positions[1:]):
        if current[0] < previous[0]:
            findings.append(_finding("error", f"sections.{current[1]}",
                                     f"section {current[1]!r} appears after {previous[1]!r}; expected the canonical order",
                                     "section_order"))
    if not body.strip():
        findings.append(_finding("warning", "body", "DESIGN.md has no prose body", "missing_body"))
    for required_prose in ("Overview", "Colors"):
        if required_prose.lower() not in omitted_norm and required_prose not in order:
            findings.append(_finding("warning", f"sections.{required_prose}", f"missing section {required_prose!r}", "missing_section"))

    counts = {"errors": sum(1 for f in findings if f["severity"] == "error"),
              "warnings": sum(1 for f in findings if f["severity"] == "warning"),
              "infos": sum(1 for f in findings if f["severity"] == "info")}
    return {"findings": findings, "summary": counts, "ok": counts["errors"] == 0}


def lint_design_md(path: str | Path) -> dict[str, Any]:
    text = Path(path).read_text(encoding="utf-8")
    result = lint_text(text)
    result["file"] = str(path)
    return result


def studio_contract_findings(
    root: str | Path,
    design_md_path: str | Path | None = None,
    *,
    extra_files: list[str | Path] | None = None,
) -> list[dict[str, Any]]:
    """CI gate: every ``--studio-*`` declaration must be recorded in DESIGN.md's studio map."""
    from .tokens import extract_studio_tokens

    base = Path(root).expanduser().resolve()
    design_path = Path(design_md_path) if design_md_path else base / "design" / "DESIGN.md"
    if not design_path.is_absolute():
        design_path = base / design_path
    front, _body, error = split_frontmatter(design_path.read_text(encoding="utf-8")) if design_path.is_file() else (None, "", "missing")
    if error or not front:
        return [_finding("error", "design/DESIGN.md", f"DESIGN.md unavailable: {error}", "design_md_unavailable")]
    studio = front.get("studio") if isinstance(front.get("studio"), dict) else {}
    studio_norm = {str(k): " ".join(str(v).split()) for k, v in studio.items()}

    sources = [base / "design-system.html"]
    for extra in extra_files or []:
        sources.append(Path(extra))
    findings: list[dict[str, Any]] = []
    for source in sources:
        if not source.is_file():
            continue
        tokens = extract_studio_tokens(source.read_text(encoding="utf-8", errors="replace"))
        rel = source.name if source.parent == base else str(source)
        for name, value in tokens.items():
            if name not in studio_norm:
                findings.append(_finding("error", f"{rel}:{name}",
                                         f"{name} is declared in {rel} but missing from DESIGN.md studio map",
                                         "studio_token_outside_design_md"))
            elif " ".join(studio_norm[name].split()).lower() != value.strip().lower():
                findings.append(_finding("error", f"{rel}:{name}",
                                         f"{name} value {value!r} differs from DESIGN.md ({studio_norm[name]!r})",
                                         "studio_token_value_drift"))
    return findings
