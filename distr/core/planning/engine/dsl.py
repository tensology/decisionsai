"""Phase 1: Planning DSL parser, AST, validator, and canonical serializer.

Covers all four axes in one compact declarative grammar:
  1. Sitemap / Information Architecture (pages, routes, parents, edges, flows)
  2. Page / Element Layer (sections, typed elements, loading/empty/error states)
  3. Design / Visual System (project & page tokens matching --studio-* contract)
  4. Behaviour / Data / Integrations (models, integrations, capabilities, APIs,
     auth, acceptance criteria, validation commands, file targets, dependencies)
"""
from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field
from typing import Any

VALID_ELEMENT_KINDS: frozenset[str] = frozenset({
    "heading",
    "text",
    "form",
    "field",
    "table",
    "cta",
    "button",
    "card",
    "list",
    "nav",
    "modal",
    "chart",
    "metric",
    "badge",
    "empty_state",
    "tabs",
    "filter_bar",
})

VALID_LAYOUTS: frozenset[str] = frozenset({
    "stack",
    "row",
    "grid",
    "split",
    "sidebar",
    "cards",
})

VALID_STATES: frozenset[str] = frozenset({
    "loading",
    "empty",
    "error",
    "partial",
    "denied",
    "offline",
})

VALID_EDGE_KINDS: frozenset[str] = frozenset({
    "navigation",
    "link",
    "data_flow",
    "auth_gate",
    "dependency",
    "parent",
})

DEFAULT_DESIGN_TOKENS: dict[str, str] = {
    "bg": "#0d1642",
    "panel": "#1b2140",
    "raised": "#202852",
    "accent": "#f97316",
    "text": "#ececf1",
    "muted": "#a5acc5",
    "success": "#22c55e",
    "warning": "#f59e0b",
    "danger": "#ef4444",
    "font": "Quicksand, ui-sans-serif, system-ui, sans-serif",
    "mono": "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace",
    "radius": "12px",
    "spacing": "12px",
}

_IDENT_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
_COLOR_RE = re.compile(r"^(#[0-9a-fA-F]{3,8}|rgba?\([^)]+\)|var\(--[a-zA-Z0-9_-]+\))$")


class DslParseError(ValueError):
    """Raised when Planning DSL source contains a syntax error."""

    def __init__(self, message: str, *, line: int = 0) -> None:
        self.line = line
        prefix = f"Line {line}: " if line else ""
        super().__init__(f"{prefix}{message}")


class PlanValidationError(ValueError):
    """Raised when a parsed PlanSpec fails server-side semantic validation."""

    def __init__(self, issues: list["ValidationIssue"]) -> None:
        self.issues = issues
        summary = "; ".join(f"[{i.code}] {i.message}" for i in issues[:5])
        super().__init__(f"Plan validation failed ({len(issues)} error(s)): {summary}")


@dataclass
class ValidationIssue:
    severity: str  # "error" | "warning"
    axis: str      # "sitemap" | "elements" | "design" | "behaviour"
    code: str
    message: str
    target: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "severity": self.severity,
            "axis": self.axis,
            "code": self.code,
            "message": self.message,
            "target": self.target,
        }


@dataclass
class CapabilitySpec:
    key: str
    description: str
    props: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"key": self.key, "description": self.description, "props": dict(self.props)}


@dataclass
class IntegrationSpec:
    key: str
    description: str
    endpoint: str = ""
    auth: str = ""
    props: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "description": self.description,
            "endpoint": self.endpoint,
            "auth": self.auth,
            "props": dict(self.props),
        }


@dataclass
class DataModelSpec:
    name: str
    fields: dict[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "fields": dict(self.fields)}


@dataclass
class FlowSpec:
    name: str
    steps: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "steps": list(self.steps)}


@dataclass
class ElementSpec:
    key: str
    kind: str
    label: str = ""
    props: dict[str, Any] = field(default_factory=dict)
    states: dict[str, str] = field(default_factory=dict)
    target_route: str = ""
    binding: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "kind": self.kind,
            "label": self.label,
            "props": dict(self.props),
            "states": dict(self.states),
            "target_route": self.target_route,
            "binding": self.binding,
        }


@dataclass
class SectionSpec:
    key: str
    title: str = ""
    layout: str = "stack"
    props: dict[str, Any] = field(default_factory=dict)
    elements: list[ElementSpec] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "title": self.title,
            "layout": self.layout,
            "props": dict(self.props),
            "elements": [el.as_dict() for el in self.elements],
        }


@dataclass
class PageSpec:
    key: str
    route: str
    title: str = ""
    parent: str = ""
    auth: bool = False
    layout: str = "stack"
    tokens_override: dict[str, str] = field(default_factory=dict)
    states: dict[str, str] = field(default_factory=dict)
    behaviour: dict[str, Any] = field(default_factory=dict)
    acceptance: list[str] = field(default_factory=list)
    validations: list[str] = field(default_factory=list)
    depends_on: list[str] = field(default_factory=list)
    file_targets: list[str] = field(default_factory=list)
    sections: list[SectionSpec] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "route": self.route,
            "title": self.title or self.key.replace("_", " ").replace("-", " ").title(),
            "parent": self.parent,
            "auth": bool(self.auth),
            "layout": self.layout,
            "tokens_override": dict(self.tokens_override),
            "states": dict(self.states),
            "behaviour": dict(self.behaviour),
            "acceptance": list(self.acceptance),
            "validations": list(self.validations),
            "depends_on": list(self.depends_on),
            "file_targets": list(self.file_targets),
            "sections": [sec.as_dict() for sec in self.sections],
        }


@dataclass
class EdgeSpec:
    source: str
    target: str
    kind: str = "navigation"
    label: str = ""
    payload: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "target": self.target,
            "kind": self.kind,
            "label": self.label,
            "payload": dict(self.payload),
        }


@dataclass
class PlanSpec:
    name: str = "Untitled Plan"
    tokens: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_DESIGN_TOKENS))
    capabilities: list[CapabilitySpec] = field(default_factory=list)
    integrations: list[IntegrationSpec] = field(default_factory=list)
    models: list[DataModelSpec] = field(default_factory=list)
    flows: list[FlowSpec] = field(default_factory=list)
    budget: dict[str, Any] = field(default_factory=lambda: {
        "max_cost_usd": 5.0,
        "max_high_tier_tickets": 4,
        "prefer_local": True,
        "review_opt_in": False,
    })
    pages: list[PageSpec] = field(default_factory=list)
    edges: list[EdgeSpec] = field(default_factory=list)

    def page_map(self) -> dict[str, PageSpec]:
        return {p.key: p for p in self.pages}

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "tokens": dict(self.tokens),
            "capabilities": [c.as_dict() for c in self.capabilities],
            "integrations": [i.as_dict() for i in self.integrations],
            "models": [m.as_dict() for m in self.models],
            "flows": [f.as_dict() for f in self.flows],
            "budget": dict(self.budget),
            "pages": [p.as_dict() for p in self.pages],
            "edges": [e.as_dict() for e in self.edges],
        }


def _strip_comment(line: str) -> str:
    in_quote = False
    quote_char = ""
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_quote:
            escaped = True
            continue
        if ch in ('"', "'"):
            if not in_quote:
                in_quote = True
                quote_char = ch
            elif ch == quote_char:
                in_quote = False
        elif not in_quote and ch == "#":
            return line[:idx].strip()
        elif not in_quote and ch == "/" and idx + 1 < len(line) and line[idx + 1] == "/":
            return line[:idx].strip()
    return line.strip()


def _parse_kv_braces(text: str, line_no: int) -> dict[str, str]:
    """Parse ``{ k: "v", k2: v2 }`` inline or multi-line key-value pairs."""
    body = text.strip()
    if body.startswith("{") and body.endswith("}"):
        body = body[1:-1].strip()
    if not body:
        return {}
    result: dict[str, str] = {}
    # Split on commas outside quotes
    parts: list[str] = []
    buf: list[str] = []
    in_quote = False
    qchar = ""
    for ch in body:
        if ch in ('"', "'"):
            if not in_quote:
                in_quote = True
                qchar = ch
            elif ch == qchar:
                in_quote = False
            buf.append(ch)
        elif ch == "," and not in_quote:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if buf:
        parts.append("".join(buf).strip())

    for part in parts:
        if not part:
            continue
        if ":" in part:
            k, v = part.split(":", 1)
        elif "=" in part:
            k, v = part.split("=", 1)
        else:
            raise DslParseError(f"Expected key: value pair, got {part!r}", line=line_no)
        key = k.strip()
        val = v.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        if not key:
            raise DslParseError("Empty key in key-value block", line=line_no)
        result[key] = val
    return result


def _split_tokens(text: str, line_no: int) -> list[str]:
    try:
        return shlex.split(text)
    except ValueError as exc:
        raise DslParseError(f"Unclosed quote or invalid token: {exc}", line=line_no) from exc


def _parse_attrs(tokens: list[str]) -> tuple[list[str], dict[str, str]]:
    positional: list[str] = []
    attrs: dict[str, str] = {}
    for tok in tokens:
        if "=" in tok and not tok.startswith("="):
            k, v = tok.split("=", 1)
            attrs[k.strip()] = v.strip()
        else:
            positional.append(tok)
    return positional, attrs


def _coerce_bool(val: str | bool | None) -> bool:
    if isinstance(val, bool):
        return val
    return str(val or "").strip().lower() in {"1", "true", "yes", "on"}


def _coerce_scalar(val: str) -> Any:
    low = val.strip().lower()
    if low in {"true", "false"}:
        return low == "true"
    try:
        if "." in val:
            return float(val)
        return int(val)
    except ValueError:
        return val


def _parse_csv(val: str) -> list[str]:
    return [item.strip() for item in str(val or "").split(",") if item.strip()]


def parse_dsl(source: str) -> PlanSpec:
    """Parse Planning DSL text into a structured PlanSpec AST.

    Raises DslParseError with exact line number on syntax problems.
    """
    if not isinstance(source, str) or not source.strip():
        raise DslParseError("DSL source is empty.", line=1)

    spec = PlanSpec()
    lines = source.splitlines()
    idx = 0
    n = len(lines)

    def collect_brace_block(start_idx: int, header_rest: str) -> tuple[str, int]:
        """Collect content inside ``{ ... }`` starting on start_idx."""
        if "{" not in header_rest:
            raise DslParseError("Expected '{' to open block", line=start_idx + 1)
        after = header_rest.split("{", 1)[1]
        if "}" in after:
            return after.rsplit("}", 1)[0], start_idx + 1
        chunks = [after]
        j = start_idx + 1
        while j < n:
            raw = _strip_comment(lines[j])
            if "}" in raw:
                chunks.append(raw.rsplit("}", 1)[0])
                return ", ".join(c for c in chunks if c.strip()), j + 1
            if raw:
                chunks.append(raw)
            j += 1
        raise DslParseError("Unclosed '{' block", line=start_idx + 1)

    while idx < n:
        line_no = idx + 1
        line = _strip_comment(lines[idx])
        idx += 1
        if not line:
            continue

        if line.startswith("project "):
            opens = line.endswith("{")
            header = line[:-1].strip() if opens else line
            toks = _split_tokens(header[len("project "):], line_no)
            if not toks:
                raise DslParseError("project requires a quoted name", line=line_no)
            spec.name = toks[0]
            if not opens:
                continue
            while idx < n:
                sub_no = idx + 1
                sub = _strip_comment(lines[idx])
                idx += 1
                if not sub:
                    continue
                if sub == "}":
                    break
                if sub.startswith("tokens"):
                    body, idx = collect_brace_block(sub_no - 1, sub)
                    spec.tokens.update(_parse_kv_braces(body, sub_no))
                elif sub.startswith("budget"):
                    body, idx = collect_brace_block(sub_no - 1, sub)
                    kv = _parse_kv_braces(body, sub_no)
                    for bk, bv in kv.items():
                        spec.budget[bk] = _coerce_scalar(bv)
                elif sub.startswith("capability "):
                    pos, attrs = _parse_attrs(_split_tokens(sub[len("capability "):], sub_no))
                    if not pos:
                        raise DslParseError("capability requires a key", line=sub_no)
                    spec.capabilities.append(
                        CapabilitySpec(
                            key=pos[0],
                            description=pos[1] if len(pos) > 1 else pos[0],
                            props=attrs,
                        )
                    )
                elif sub.startswith("integration "):
                    pos, attrs = _parse_attrs(_split_tokens(sub[len("integration "):], sub_no))
                    if not pos:
                        raise DslParseError("integration requires a key", line=sub_no)
                    endpoint = attrs.pop("endpoint", "")
                    auth = attrs.pop("auth", "")
                    spec.integrations.append(
                        IntegrationSpec(
                            key=pos[0],
                            description=pos[1] if len(pos) > 1 else pos[0],
                            endpoint=endpoint,
                            auth=auth,
                            props=attrs,
                        )
                    )
                elif sub.startswith("model "):
                    rest = sub[len("model "):].strip()
                    if "{" not in rest:
                        raise DslParseError("model requires '{ field: type, ... }'", line=sub_no)
                    model_name = rest.split("{", 1)[0].strip()
                    body, idx = collect_brace_block(sub_no - 1, rest)
                    fields = _parse_kv_braces(body, sub_no)
                    spec.models.append(DataModelSpec(name=model_name, fields=fields))
                elif sub.startswith("flow "):
                    rest = sub[len("flow "):].strip()
                    if ":" not in rest:
                        raise DslParseError("flow syntax: flow <name>: page1 -> page2", line=sub_no)
                    fname, chain = rest.split(":", 1)
                    steps = [s.strip() for s in chain.split("->") if s.strip()]
                    if len(steps) < 2:
                        raise DslParseError("flow must link at least 2 pages with '->'", line=sub_no)
                    spec.flows.append(FlowSpec(name=fname.strip(), steps=steps))
                else:
                    raise DslParseError(f"Unknown statement inside project block: {sub!r}", line=sub_no)
            else:
                raise DslParseError("Unclosed project block (missing '}')", line=line_no)

        elif line.startswith("page "):
            opens = line.endswith("{")
            header = line[:-1].strip() if opens else line
            pos, attrs = _parse_attrs(_split_tokens(header[len("page "):], line_no))
            if len(pos) < 2:
                raise DslParseError("page requires <key> and \"<route>\"", line=line_no)
            page = PageSpec(
                key=pos[0],
                route=pos[1],
                title=attrs.get("title") or pos[0].replace("_", " ").replace("-", " ").title(),
                parent=attrs.get("parent", ""),
                auth=_coerce_bool(attrs.get("auth", False)),
                layout=attrs.get("layout", "stack"),
            )
            if opens:
                while idx < n:
                    sub_no = idx + 1
                    sub = _strip_comment(lines[idx])
                    idx += 1
                    if not sub:
                        continue
                    if sub == "}":
                        break
                    if sub.startswith("tokens"):
                        body, idx = collect_brace_block(sub_no - 1, sub)
                        page.tokens_override.update(_parse_kv_braces(body, sub_no))
                    elif sub.startswith("state "):
                        toks = _split_tokens(sub[len("state "):], sub_no)
                        if len(toks) < 2:
                            raise DslParseError("state requires <kind> \"<description>\"", line=sub_no)
                        page.states[toks[0].lower()] = toks[1]
                    elif sub.startswith("behaviour") or sub.startswith("behavior"):
                        body, idx = collect_brace_block(sub_no - 1, sub)
                        kv = _parse_kv_braces(body, sub_no)
                        if "files" in kv:
                            page.file_targets.extend(_parse_csv(kv["files"]))
                        page.behaviour.update(kv)
                    elif sub.startswith("accept "):
                        toks = _split_tokens(sub[len("accept "):], sub_no)
                        if not toks:
                            raise DslParseError("accept requires a quoted criterion", line=sub_no)
                        page.acceptance.append(toks[0])
                    elif sub.startswith("validate "):
                        toks = _split_tokens(sub[len("validate "):], sub_no)
                        if not toks:
                            raise DslParseError("validate requires a quoted command/step", line=sub_no)
                        page.validations.append(toks[0])
                    elif sub.startswith("depends "):
                        toks = _split_tokens(sub[len("depends "):], sub_no)
                        for dep in toks:
                            for d in _parse_csv(dep):
                                if d not in page.depends_on:
                                    page.depends_on.append(d)
                    elif sub.startswith("section "):
                        sec_opens = sub.endswith("{")
                        sec_header = sub[:-1].strip() if sec_opens else sub
                        s_pos, s_attrs = _parse_attrs(_split_tokens(sec_header[len("section "):], sub_no))
                        if not s_pos:
                            raise DslParseError("section requires a key", line=sub_no)
                        sec_layout = s_attrs.pop("layout", "stack")
                        sec = SectionSpec(
                            key=s_pos[0],
                            title=s_pos[1] if len(s_pos) > 1 else s_attrs.pop("title", ""),
                            layout=sec_layout,
                            props=s_attrs,
                        )
                        if sec_opens:
                            el_counter = 0
                            while idx < n:
                                el_no = idx + 1
                                el_line = _strip_comment(lines[idx])
                                idx += 1
                                if not el_line:
                                    continue
                                if el_line == "}":
                                    break
                                el_toks = _split_tokens(el_line, el_no)
                                kind = el_toks[0].lower()
                                e_pos, e_attrs = _parse_attrs(el_toks[1:])
                                el_counter += 1
                                el_key = e_attrs.pop("key", f"{sec.key}_{kind}_{el_counter}")
                                target_route = e_attrs.pop("to", e_attrs.pop("href", ""))
                                binding = e_attrs.pop("bind", "")
                                el_states: dict[str, str] = {}
                                for sk in list(e_attrs.keys()):
                                    if sk.startswith("state_"):
                                        el_states[sk[len("state_"):]] = e_attrs.pop(sk)
                                sec.elements.append(
                                    ElementSpec(
                                        key=el_key,
                                        kind=kind,
                                        label=e_pos[0] if e_pos else "",
                                        props=e_attrs,
                                        states=el_states,
                                        target_route=target_route,
                                        binding=binding,
                                    )
                                )
                            else:
                                raise DslParseError(f"Unclosed section '{sec.key}' (missing '}}')", line=sub_no)
                        page.sections.append(sec)
                    else:
                        raise DslParseError(f"Unknown statement inside page '{page.key}': {sub!r}", line=sub_no)
                else:
                    raise DslParseError(f"Unclosed page '{page.key}' (missing '}}')", line=line_no)
            # Deduplicate file_targets preserving order
            page.file_targets = list(dict.fromkeys(page.file_targets))
            spec.pages.append(page)

        elif line.startswith("edge "):
            rest = line[len("edge "):].strip()
            if "->" not in rest:
                raise DslParseError("edge syntax: edge <source> -> <target> [kind=...] [label=\"...\"]", line=line_no)
            left, right = rest.split("->", 1)
            source_key = left.strip()
            r_pos, r_attrs = _parse_attrs(_split_tokens(right.strip(), line_no))
            if not source_key or not r_pos:
                raise DslParseError("edge requires source and target page keys", line=line_no)
            target_key = r_pos[0]
            kind = r_attrs.pop("kind", "navigation").lower()
            label = r_attrs.pop("label", "")
            spec.edges.append(
                EdgeSpec(
                    source=source_key,
                    target=target_key,
                    kind=kind,
                    label=label,
                    payload=r_attrs,
                )
            )
        else:
            raise DslParseError(f"Unexpected top-level statement: {line!r}", line=line_no)

    return spec


def validate_plan_spec(spec: PlanSpec) -> list[ValidationIssue]:
    """Validate a PlanSpec across all 4 axes.

    Returns a list of ValidationIssue (severity='error' blocks persistence;
    severity='warning' surfaces actionable diagnostics without blocking).
    """
    issues: list[ValidationIssue] = []

    if not spec.pages:
        issues.append(ValidationIssue("error", "sitemap", "no_pages", "Plan must define at least one page."))
        return issues

    seen_keys: set[str] = set()
    seen_routes: dict[str, str] = {}
    for page in spec.pages:
        if not _IDENT_RE.fullmatch(page.key):
            issues.append(ValidationIssue("error", "sitemap", "invalid_page_key", f"Invalid page key {page.key!r}.", page.key))
        if page.key in seen_keys:
            issues.append(ValidationIssue("error", "sitemap", "duplicate_page_key", f"Duplicate page key {page.key!r}.", page.key))
        seen_keys.add(page.key)

        if not page.route.startswith("/"):
            issues.append(ValidationIssue("error", "sitemap", "invalid_route", f"Route {page.route!r} on page {page.key!r} must start with '/'.", page.key))
        elif page.route in seen_routes:
            issues.append(ValidationIssue(
                "error", "sitemap", "duplicate_route",
                f"Route {page.route!r} is defined by both {seen_routes[page.route]!r} and {page.key!r}.",
                page.key,
            ))
        else:
            seen_routes[page.route] = page.key

        if page.layout not in VALID_LAYOUTS:
            issues.append(ValidationIssue("error", "elements", "invalid_layout", f"Invalid page layout {page.layout!r} on {page.key!r}.", page.key))

    # Validate parent links, edges, flows, and sections/elements
    page_keys = {p.key for p in spec.pages}
    route_set = {p.route for p in spec.pages}
    model_names = {m.name for m in spec.models}

    for page in spec.pages:
        if page.parent and page.parent not in page_keys:
            issues.append(ValidationIssue("error", "sitemap", "missing_parent", f"Page {page.key!r} references unknown parent {page.parent!r}.", page.key))
        if page.parent == page.key:
            issues.append(ValidationIssue("error", "sitemap", "self_parent", f"Page {page.key!r} cannot be its own parent.", page.key))
        for dep in page.depends_on:
            if dep not in page_keys:
                issues.append(ValidationIssue("error", "behaviour", "missing_dependency", f"Page {page.key!r} depends on unknown page {dep!r}.", page.key))

        # Axis 2: Sections & Elements
        if not page.sections:
            issues.append(ValidationIssue("warning", "elements", "empty_page", f"Page {page.key!r} has no sections defined.", page.key))
        seen_sections: set[str] = set()
        for sec in page.sections:
            if sec.key in seen_sections:
                issues.append(ValidationIssue("error", "elements", "duplicate_section", f"Duplicate section {sec.key!r} on page {page.key!r}.", page.key))
            seen_sections.add(sec.key)
            if sec.layout not in VALID_LAYOUTS:
                issues.append(ValidationIssue("error", "elements", "invalid_section_layout", f"Invalid layout {sec.layout!r} on section {sec.key!r}.", page.key))
            for el in sec.elements:
                if el.kind not in VALID_ELEMENT_KINDS:
                    issues.append(ValidationIssue("error", "elements", "invalid_element_kind", f"Unknown element kind {el.kind!r} in section {sec.key!r} of {page.key!r}.", page.key))
                if el.target_route and el.target_route.startswith("/") and el.target_route not in route_set:
                    # Allow parameterized routes like /projects/:id when /projects/:id exists
                    issues.append(ValidationIssue(
                        "warning", "sitemap", "unresolved_target_route",
                        f"Element {el.key!r} on page {page.key!r} links to undefined route {el.target_route!r}.",
                        page.key,
                    ))

        # Axis 2: Mandatory states (loading / empty / error)
        missing_states = [st for st in ("loading", "empty", "error") if st not in page.states]
        if missing_states:
            issues.append(ValidationIssue(
                "warning", "elements", "missing_states",
                f"Page {page.key!r} is missing state definitions: {', '.join(missing_states)}.",
                page.key,
            ))
        for st_name in page.states:
            if st_name not in VALID_STATES:
                issues.append(ValidationIssue("error", "elements", "invalid_state", f"Unknown state {st_name!r} on page {page.key!r}.", page.key))

        # Axis 3: Token color checks
        for tk, tv in page.tokens_override.items():
            if tk in {"bg", "panel", "raised", "accent", "text", "muted", "success", "warning", "danger"}:
                if not _COLOR_RE.fullmatch(tv.strip()):
                    issues.append(ValidationIssue("error", "design", "invalid_color_token", f"Invalid color {tv!r} for token {tk!r} on page {page.key!r}.", page.key))

        # Axis 4: Behaviour model references
        ref_model = str(page.behaviour.get("model") or "").strip()
        if ref_model and model_names:
            for mname in _parse_csv(ref_model):
                if mname not in model_names:
                    issues.append(ValidationIssue("warning", "behaviour", "unknown_model", f"Page {page.key!r} references undeclared model {mname!r}.", page.key))

    # Project-level design tokens check
    for tk, tv in spec.tokens.items():
        if tk in {"bg", "panel", "raised", "accent", "text", "muted", "success", "warning", "danger"}:
            if not _COLOR_RE.fullmatch(str(tv).strip()):
                issues.append(ValidationIssue("error", "design", "invalid_color_token", f"Invalid color {tv!r} for project token {tk!r}.", "project"))

    # Edges
    for edge in spec.edges:
        if edge.source not in page_keys:
            issues.append(ValidationIssue("error", "sitemap", "unknown_edge_source", f"Edge source {edge.source!r} is not a defined page.", edge.source))
        if edge.target not in page_keys:
            issues.append(ValidationIssue("error", "sitemap", "unknown_edge_target", f"Edge target {edge.target!r} is not a defined page.", edge.target))
        if edge.kind not in VALID_EDGE_KINDS:
            issues.append(ValidationIssue("error", "sitemap", "invalid_edge_kind", f"Invalid edge kind {edge.kind!r}.", f"{edge.source}->{edge.target}"))

    # Flows
    for flow in spec.flows:
        for step in flow.steps:
            if step not in page_keys:
                issues.append(ValidationIssue("error", "sitemap", "unknown_flow_page", f"Flow {flow.name!r} references unknown page {step!r}.", flow.name))

    # Axis 1: Disconnected stub detection (when >1 page exists)
    if len(spec.pages) > 1:
        connected: set[str] = set()
        for page in spec.pages:
            if page.parent:
                connected.add(page.key)
                connected.add(page.parent)
            for dep in page.depends_on:
                connected.add(page.key)
                connected.add(dep)
            for sec in page.sections:
                for el in sec.elements:
                    if el.target_route and el.target_route in seen_routes:
                        connected.add(page.key)
                        connected.add(seen_routes[el.target_route])
        for edge in spec.edges:
            if edge.source in page_keys and edge.target in page_keys:
                connected.add(edge.source)
                connected.add(edge.target)
        for flow in spec.flows:
            valid_steps = [s for s in flow.steps if s in page_keys]
            if len(valid_steps) >= 2:
                connected.update(valid_steps)
        for page in spec.pages:
            if page.key not in connected:
                issues.append(ValidationIssue(
                    "warning", "sitemap", "disconnected_page",
                    f"Page {page.key!r} ({page.route}) is disconnected from the sitemap graph.",
                    page.key,
                ))

    # Axis 4: Dependency cycle detection (parent + depends_on + dependency/data_flow edges)
    dep_adj: dict[str, set[str]] = {p.key: set() for p in spec.pages}
    for page in spec.pages:
        if page.parent and page.parent in page_keys:
            dep_adj[page.key].add(page.parent)
        for dep in page.depends_on:
            if dep in page_keys:
                dep_adj[page.key].add(dep)
    for edge in spec.edges:
        if edge.kind == "dependency" and edge.source in page_keys and edge.target in page_keys:
            dep_adj[edge.source].add(edge.target)

    color: dict[str, int] = {k: 0 for k in dep_adj}  # 0=white, 1=gray, 2=black
    def _dfs(node: str, stack: list[str]) -> bool:
        color[node] = 1
        stack.append(node)
        for nxt in sorted(dep_adj[node]):
            if color[nxt] == 1:
                cycle = " -> ".join(stack[stack.index(nxt):] + [nxt])
                issues.append(ValidationIssue("error", "behaviour", "dependency_cycle", f"Dependency cycle detected: {cycle}.", node))
                return True
            if color[nxt] == 0 and _dfs(nxt, stack):
                return True
        stack.pop()
        color[node] = 2
        return False

    for k in sorted(dep_adj):
        if color[k] == 0:
            _dfs(k, [])

    return issues


def _quote(val: Any) -> str:
    text = str(val if val is not None else "").replace("\\", "\\\\").replace('"', '\\"')
    return f'"{text}"'


def _format_kv(mapping: dict[str, Any]) -> str:
    return ", ".join(f"{k}: {_quote(v)}" for k, v in mapping.items())


def serialize_dsl(spec: PlanSpec) -> str:
    """Serialize a PlanSpec back to canonical, lossless Planning DSL."""
    out: list[str] = [f"project {_quote(spec.name)} {{"]
    if spec.tokens:
        out.append(f"  tokens {{ {_format_kv(spec.tokens)} }}")
    if spec.budget:
        budget_pairs = ", ".join(
            f"{k}: {str(v).lower() if isinstance(v, bool) else v}"
            for k, v in spec.budget.items()
        )
        out.append(f"  budget {{ {budget_pairs} }}")
    for cap in spec.capabilities:
        attrs = " ".join(f"{k}={_quote(v)}" for k, v in cap.props.items())
        suffix = f" {attrs}" if attrs else ""
        out.append(f"  capability {cap.key} {_quote(cap.description)}{suffix}")
    for integ in spec.integrations:
        parts = [f"integration {integ.key} {_quote(integ.description)}"]
        if integ.endpoint:
            parts.append(f"endpoint={_quote(integ.endpoint)}")
        if integ.auth:
            parts.append(f"auth={_quote(integ.auth)}")
        for k, v in integ.props.items():
            parts.append(f"{k}={_quote(v)}")
        out.append("  " + " ".join(parts))
    for model in spec.models:
        fields_str = ", ".join(f"{fk}: {fv}" for fk, fv in model.fields.items())
        out.append(f"  model {model.name} {{ {fields_str} }}")
    for flow in spec.flows:
        out.append(f"  flow {flow.name}: {' -> '.join(flow.steps)}")
    out.append("}")
    out.append("")

    for page in spec.pages:
        hdr = [f"page {page.key} {_quote(page.route)}"]
        if page.title:
            hdr.append(f"title={_quote(page.title)}")
        if page.parent:
            hdr.append(f"parent={page.parent}")
        if page.auth:
            hdr.append("auth=true")
        if page.layout and page.layout != "stack":
            hdr.append(f"layout={page.layout}")
        out.append(" ".join(hdr) + " {")
        if page.tokens_override:
            out.append(f"  tokens {{ {_format_kv(page.tokens_override)} }}")
        for st_name, st_desc in page.states.items():
            out.append(f"  state {st_name} {_quote(st_desc)}")
        beh = dict(page.behaviour)
        if page.file_targets and "files" not in beh:
            beh["files"] = ", ".join(page.file_targets)
        if beh:
            out.append(f"  behaviour {{ {_format_kv(beh)} }}")
        for dep in page.depends_on:
            out.append(f"  depends {dep}")
        for acc in page.acceptance:
            out.append(f"  accept {_quote(acc)}")
        for val in page.validations:
            out.append(f"  validate {_quote(val)}")
        for sec in page.sections:
            shdr = [f"section {sec.key}"]
            if sec.title:
                shdr.append(_quote(sec.title))
            if sec.layout and sec.layout != "stack":
                shdr.append(f"layout={sec.layout}")
            for pk, pv in sec.props.items():
                shdr.append(f"{pk}={_quote(pv)}")
            out.append("  " + " ".join(shdr) + " {")
            for el in sec.elements:
                eparts = [el.kind]
                if el.label:
                    eparts.append(_quote(el.label))
                if el.key:
                    eparts.append(f"key={el.key}")
                if el.target_route:
                    eparts.append(f"to={_quote(el.target_route)}")
                if el.binding:
                    eparts.append(f"bind={_quote(el.binding)}")
                for pk, pv in el.props.items():
                    eparts.append(f"{pk}={_quote(pv)}")
                for sk, sv in el.states.items():
                    eparts.append(f"state_{sk}={_quote(sv)}")
                out.append("    " + " ".join(eparts))
            out.append("  }")
        out.append("}")
        out.append("")

    for edge in spec.edges:
        eparts = [f"edge {edge.source} -> {edge.target}", f"kind={edge.kind}"]
        if edge.label:
            eparts.append(f"label={_quote(edge.label)}")
        for pk, pv in edge.payload.items():
            eparts.append(f"{pk}={_quote(pv)}")
        out.append(" ".join(eparts))

    return "\n".join(out).rstrip() + "\n"


DEFAULT_STARTER_DSL = """project "DecisionsAI Product Plan" {
  tokens { bg: "#0d1642", panel: "#1b2140", raised: "#202852", accent: "#f97316", text: "#ececf1", muted: "#a5acc5", font: "Quicksand, ui-sans-serif, system-ui, sans-serif", radius: "12px", spacing: "12px" }
  budget { max_cost_usd: 5.0, max_high_tier_tickets: 4, prefer_local: true, review_opt_in: false }
  capability auth "Session authentication and role guards"
  integration api "Internal REST API" endpoint="/api/v1" auth="session"
  model User { id: uuid, email: string, role: enum }
  model Project { id: uuid, name: string, status: enum, owner_id: uuid }
  flow onboarding: home -> dashboard -> project_detail
}

page home "/" title="Overview" {
  state loading "Skeleton header and workspace cards"
  state empty "No workspaces yet with primary Create action"
  state error "Inline error alert with Retry button"
  behaviour { api: "GET /api/v1/overview", model: "Project", files: "src/pages/home.tsx, src/api/overview.ts" }
  accept "Home page renders workspace summary and links to dashboard"
  validate "pytest tests/test_home.py"
  section header layout=row {
    heading "Workspace Overview" level=1
    cta "Open Dashboard" variant=primary to="/dashboard"
  }
  section summary layout=grid cols=3 {
    metric "Active Projects" bind="overview.active_count"
    metric "Open Tickets" bind="overview.ticket_count"
    metric "Pass Rate" bind="overview.pass_rate"
  }
}

page dashboard "/dashboard" title="Dashboard" parent=home auth=true {
  state loading "Table skeleton with 5 rows"
  state empty "No projects match filters with Clear Filters button"
  state error "Alert banner preserving active search filter"
  behaviour { api: "GET /api/v1/projects", model: "Project, User", files: "src/pages/dashboard.tsx, src/api/projects.ts" }
  accept "Authenticated user can filter projects and drill into project detail"
  validate "pytest tests/test_dashboard.py"
  section toolbar layout=row {
    heading "Projects" level=2
    filter_bar "Search projects" bind="filters.query"
    cta "New Project" variant=primary to="/projects/detail"
  }
  section table_area layout=stack {
    table "Project List" columns="Name,Status,Updated,Actions" bind="projects.rows"
  }
}

page project_detail "/projects/detail" title="Project Detail" parent=dashboard auth=true {
  state loading "Detail header and form skeleton"
  state empty "Select a project from the dashboard"
  state error "Error banner with Back to Dashboard link"
  behaviour { api: "GET /api/v1/projects/:id, PATCH /api/v1/projects/:id", model: "Project", files: "src/pages/project_detail.tsx" }
  depends dashboard
  accept "User can edit project fields with inline validation and save feedback"
  validate "pytest tests/test_project_detail.py"
  section header layout=row {
    heading "Project Settings" level=2
    cta "Back" variant=secondary to="/dashboard"
  }
  section editor layout=stack {
    form "Edit Project" bind="project.form"
    field "Project Name" type=text required=true bind="project.name"
    field "Status" type=select bind="project.status"
    cta "Save Project" variant=primary
  }
}

edge home -> dashboard kind=navigation label="Sign in"
edge dashboard -> project_detail kind=data_flow label="project_id"
"""
