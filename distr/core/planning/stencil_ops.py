"""Native node-level stencil patching and deterministic linting for DecisionsAI Plan.

Keeps coding and planning agents from rewriting entire 300-line `.wire` files
when editing a single layer, and flags layout/a11y/spec issues before build.
"""
from __future__ import annotations

import re
from typing import Any

_ATTR_RE = re.compile(r'([A-Za-z_][\w-]*)=(?:"((?:\\.|[^"\\])*)"|([^\s]+))')
_LABEL_RE = re.compile(r'^"((?:\\.|[^"\\])*)"')
_CONTROLS = frozenset({"button", "link", "input", "select", "textarea", "checkbox", "radio"})


def _unescape(val: str) -> str:
    return val.replace('\\"', '"').replace("\\\\", "\\")


def _format_attr(key: str, val: str) -> str:
    if val == "" or re.search(r'[\s"\\]', val):
        escaped = val.replace("\\", "\\\\").replace('"', '\\"')
        return f'{key}="{escaped}"'
    return f"{key}={val}"


def _parse_line(raw: str, line_no: int) -> dict[str, Any] | None:
    stripped = raw.lstrip(" ")
    if not stripped or stripped.startswith("#"):
        return None
    indent = len(raw) - len(stripped)
    parts = stripped.split(None, 1)
    kind = parts[0]
    rest = parts[1].strip() if len(parts) > 1 else ""
    label = ""
    if rest.startswith('"'):
        m = _LABEL_RE.match(rest)
        if m:
            label = _unescape(m.group(1))
            rest = rest[m.end():].strip()
    attrs: dict[str, str] = {}
    for m in _ATTR_RE.finditer(rest):
        attrs[m.group(1)] = _unescape(m.group(2)) if m.group(2) is not None else m.group(3)
    return {
        "line": line_no,
        "indent": indent,
        "type": kind,
        "label": label,
        "attrs": attrs,
    }


def parse_stencil_nodes(source: str) -> list[dict[str, Any]]:
    """Parse a `.wire` document into a flat list of nodes with 1-based line & end_line."""
    lines = str(source or "").splitlines()
    nodes: list[dict[str, Any]] = []
    for idx, raw in enumerate(lines, start=1):
        parsed = _parse_line(raw, idx)
        if parsed is not None:
            nodes.append(parsed)
    for i, node in enumerate(nodes):
        end_line = node["line"]
        for j in range(i + 1, len(nodes)):
            if nodes[j]["indent"] <= node["indent"]:
                break
            end_line = nodes[j]["line"]
        # Include trailing `#|` annotation lines indented under this node.
        while end_line < len(lines):
            nxt = lines[end_line]
            nxt_indent = len(nxt) - len(nxt.lstrip(" "))
            if not nxt.lstrip(" ").startswith("#") or nxt_indent <= node["indent"]:
                break
            end_line += 1
        node["end_line"] = end_line
    return nodes


def patch_stencil_node(
    source: str,
    line: int,
    *,
    label: str | None = None,
    attrs: dict[str, str | None] | None = None,
) -> str:
    """Patch one node's label and/or attributes in place without touching other lines."""
    newline = "\r\n" if "\r\n" in source else "\n"
    lines = source.split(newline)
    idx = int(line) - 1
    if idx < 0 or idx >= len(lines):
        raise ValueError(f"Line {line} is out of range (1..{len(lines)}).")
    parsed = _parse_line(lines[idx], line)
    if parsed is None:
        raise ValueError(f"Line {line} is blank or a comment.")
    next_label = parsed["label"] if label is None else str(label).strip()
    next_attrs = dict(parsed["attrs"])
    if attrs:
        for k, v in attrs.items():
            if v is None or v == "":
                next_attrs.pop(k, None)
            else:
                next_attrs[str(k)] = str(v)
    tokens = [parsed["type"]]
    if next_label:
        escaped = next_label.replace("\\", "\\\\").replace('"', '\\"')
        tokens.append(f'"{escaped}"')
    for k, v in next_attrs.items():
        tokens.append(_format_attr(k, v))
    lines[idx] = (" " * parsed["indent"]) + " ".join(tokens)
    return newline.join(lines)


def insert_stencil_section(source: str, parent_line: int, section_lines: list[str]) -> str:
    """Insert a multi-line stencil block cleanly indented at the end of `parent_line`."""
    nodes = parse_stencil_nodes(source)
    target = next((n for n in nodes if n["line"] == int(parent_line)), None)
    if target is None:
        raise ValueError(f"Parent node at line {parent_line} not found.")
    newline = "\r\n" if "\r\n" in source else "\n"
    lines = source.split(newline)
    pad = " " * (target["indent"] + 2)
    cleaned = [pad + ln.rstrip() for ln in section_lines if ln.strip()]
    if not cleaned:
        return source
    insert_at = target["end_line"]
    lines[insert_at:insert_at] = cleaned
    return newline.join(lines)


def lint_stencil(source: str, *, frac_text: str = "") -> list[dict[str, Any]]:
    """Run deterministic structural, responsive, and a11y lint checks on a `.wire` document."""
    nodes = parse_stencil_nodes(source)
    findings: list[dict[str, Any]] = []
    current_screen = ""
    frac_lower = str(frac_text or "").lower()

    for node in nodes:
        kind = node["type"]
        attrs = node["attrs"]
        label = node["label"] or attrs.get("label") or ""
        line = node["line"]

        if kind == "screen":
            current_screen = label or attrs.get("id") or f"line {line}"
            route = attrs.get("route") or ""
            layer = attrs.get("layer") or ""
            if not route and layer != "guidance":
                findings.append({
                    "severity": "warning",
                    "code": "MISSING_ROUTE",
                    "line": line,
                    "screen": current_screen,
                    "message": f'Screen "{current_screen}" has no route= attribute.',
                })
            elif route and frac_lower and layer not in ("ajax", "guidance"):
                matched = bool(re.search(r"(?<![\w/])/(?![\w/])", frac_lower)) if route == "/" else (route.lower() in frac_lower)
                if not matched:
                    findings.append({
                        "severity": "info",
                        "code": "NO_FRAC_LINK",
                        "line": line,
                        "screen": current_screen,
                        "message": f'Route "{route}" is not referenced in the FRAC document yet.',
                    })
            continue

        if kind in _CONTROLS and not label:
            findings.append({
                "severity": "warning",
                "code": "UNLABELED_CONTROL",
                "line": line,
                "screen": current_screen,
                "message": f"{kind.capitalize()} at line {line} has no visible label.",
            })

        if kind == "grid":
            cols_raw = attrs.get("columns") or ""
            cols = int(cols_raw) if cols_raw.isdigit() else 0
            if cols >= 3 and "at768" not in attrs:
                findings.append({
                    "severity": "warning",
                    "code": "GRID_NO_MOBILE",
                    "line": line,
                    "screen": current_screen,
                    "message": f"{cols}-column grid has no at768 mobile breakpoint override.",
                })

        if attrs.get("pos") in ("abs", "fixed", "sticky"):
            if not any(k in attrs for k in ("top", "bottom", "left", "right")):
                findings.append({
                    "severity": "warning",
                    "code": "POS_NO_ANCHOR",
                    "line": line,
                    "screen": current_screen,
                    "message": f'Positioned {kind} (pos={attrs["pos"]}) has no top/bottom/left/right anchor.',
                })

    return findings


DEFAULT_PLAN_SETUP: dict[str, Any] = {
    "plan_type": "website",
    "development_phase": "spec",
    "db_mode": "ai_derived",
    "notes": "",
}
_VALID_PLAN_TYPES = {"website", "video", "client_app"}
_VALID_PHASES = {"discovery", "spec", "build", "maintenance"}
_VALID_DB_MODES = {"existing", "ai_derived"}


def load_plan_setup(planning_dir: str | Any) -> dict[str, Any]:
    """Read `<planning_dir>/plan-setup.json` with safe defaults."""
    import json
    from pathlib import Path

    out = dict(DEFAULT_PLAN_SETUP)
    if not planning_dir:
        return out
    path = Path(planning_dir) / "plan-setup.json"
    if not path.is_file():
        return out
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return out
    if isinstance(raw, dict):
        if raw.get("plan_type") in _VALID_PLAN_TYPES:
            out["plan_type"] = raw["plan_type"]
        if raw.get("development_phase") in _VALID_PHASES:
            out["development_phase"] = raw["development_phase"]
        if raw.get("db_mode") in _VALID_DB_MODES:
            out["db_mode"] = raw["db_mode"]
        if isinstance(raw.get("notes"), str):
            out["notes"] = raw["notes"][:8000]
    return out


def save_plan_setup(planning_dir: str | Any, payload: dict[str, Any]) -> dict[str, Any]:
    """Validate and persist `<planning_dir>/plan-setup.json`."""
    import json
    from pathlib import Path

    current = load_plan_setup(planning_dir)
    if payload.get("plan_type") in _VALID_PLAN_TYPES:
        current["plan_type"] = payload["plan_type"]
    if payload.get("development_phase") in _VALID_PHASES:
        current["development_phase"] = payload["development_phase"]
    if payload.get("db_mode") in _VALID_DB_MODES:
        current["db_mode"] = payload["db_mode"]
    if "notes" in payload and isinstance(payload["notes"], str):
        current["notes"] = payload["notes"][:8000]
    root = Path(planning_dir)
    root.mkdir(parents=True, exist_ok=True)
    tmp = root / "plan-setup.tmp.json"
    tmp.write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")
    tmp.replace(root / "plan-setup.json")
    return current


def setup_prompt_block(setup: dict[str, Any]) -> str:
    """Format workspace plan_type, development_phase, db_mode, and pinned notes for Plan Chat."""
    ptype = setup.get("plan_type") or "website"
    phase = setup.get("development_phase") or "spec"
    db_mode = setup.get("db_mode") or "ai_derived"
    notes = str(setup.get("notes") or "").strip()
    phase_rules = {
        "discovery": "Phase is DISCOVERY: explore ideas, surface omissions, ask concise clarifying questions before locking schemas.",
        "spec": "Phase is SPEC & ARCHITECTURE: keep Interfaces, ERD/Data, and FRAC tightly aligned; resolve entity bindings and edge cases.",
        "build": "Phase is ACTIVE BUILD: treat existing screens/tables as production baselines, mark new/changed elements with change=add|edit and spec=\"...\", and prefer surgical node_patches over full-file rewrites.",
        "maintenance": "Phase is LIVE / MAINTENANCE: existing live routes, schemas, and production-edited docs are source of truth; make only targeted delta edits and never wipe unchanged pages or tables.",
    }.get(phase, "")
    type_rules = {
        "website": "Plan type is WEBSITE / SITE MAP: organize routes into Public, Auth, App, Admin, and API bands using layout=v2 stencils.",
        "video": "Plan type is VIDEO PRODUCTION / STORYBOARD: treat screens as storyboard shots (/shot/...) inheriting a default environment .blend and global asset vault (character sheets, audio track, palette), with per-shot context overrides and strict continuity.",
        "client_app": "Plan type is CLIENT-SIDE APPLICATION: treat screens as app views, modals, and state flows rather than server-rendered URLs.",
    }.get(ptype, "")
    db_rule = (
        "Data mode is EXISTING LIVE DATABASE: preserve introspected live tables/columns and mark only planned new tables/columns for migration."
        if db_mode == "existing"
        else "Data mode is AI-DERIVED ERD: proactively derive and maintain Mermaid ERD entities, fields, and relations from Interfaces forms/bindings, FRAC rules, and standing notes."
    )
    parts = [f"\nWorkspace Setup: {type_rules} {phase_rules} {db_rule}"]
    if notes:
        parts.append(f"Pinned Decisions & Standing Notes (always honour across phases):\n{notes}")
    return "\n".join(parts) + "\n"
