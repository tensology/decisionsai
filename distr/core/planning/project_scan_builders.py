"""Brief, FRAC, ERD, and flows builders extracted from project_scan.py."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Iterable


def build_brief(
    *,
    project_name: str,
    project_root: Path,
    routes: list[dict[str, str]],
    models: list[dict[str, Any]],
    cues: dict[str, dict[str, Any]] | None = None,
) -> str:
    from distr.core.planning.project_scan import _readme_excerpt, _source_cues
    cues = _source_cues(cues)
    groups: dict[str, list[str]] = {}
    for row in routes:
        groups.setdefault(row["group"], []).append(f"`{row['url']}` ({row['title']})")
    apps = sorted({row["app"] for row in models})
    readme = _readme_excerpt(project_root)
    top_models = sorted(models, key=lambda row: (-len(row.get("fields") or []), row["name"]))[:12]
    lines = [
        "# Outcome brief",
        "",
        "## Outcome",
        "",
        f"Operate and evolve **{project_name}** from the linked codebase at `{project_root}`.",
        "",
        "## Product surfaces observed",
        "",
    ]
    if groups:
        for group, items in groups.items():
            lines.append(f"### {group}")
            lines.extend(f"- {item}" for item in items[:14])
            lines.append("")
    else:
        lines.extend(["- No route table was detected in this project yet.", ""])
    lines.extend(
        [
            "## Domain models observed",
            "",
            f"- {len(models)} model classes across: {', '.join(f'`{app}`' for app in apps) or 'none detected'}",
            "",
        ]
    )
    if top_models and any(row.get("fields") for row in top_models):
        lines.append("### Key entities")
        for entity in top_models:
            if not entity.get("fields"):
                continue
            field_names = ", ".join(f"`{field['name']}`" for field in entity["fields"][:6])
            lines.append(f"- `{entity['name']}` (`{entity['app']}`): {field_names}")
        lines.append("")
    if cues:
        lines.extend(
            [
                "## UI surfaces inspected",
                "",
                f"- {len(cues)} route {'page' if len(cues) == 1 else 'pages'} resolved to source with observed headings, controls or links",
                "",
            ]
        )
    lines.extend(
        [
            "## Boundaries",
            "",
            "- In scope: journeys and domain objects present in first-party routes and models",
            "- Out of scope for this scan: inventing features, vendor dumps, and generated assets",
            "",
        ]
    )
    if readme:
        lines.extend(["## Project notes", "", readme, ""])
    return "\n".join(lines).rstrip() + "\n"


def build_prd(*, project_name: str, routes: list[dict[str, str]], models: list[dict[str, Any]] | None = None) -> str:
    from distr.core.planning.project_scan import _primary_routes
    lines = [
        "# Product requirements",
        "",
        "## Outcome",
        "",
        f"Deliver the live journeys for **{project_name}** as defined by the current application routes and domain models.",
        "",
        "## Users",
        "",
        "- Actors and permissions are not established by a route/model scan. Confirm who uses each journey and what they may do.",
        "",
        "## Requirements",
        "",
    ]
    for index, row in enumerate(_primary_routes(routes, limit=45), start=1):
        lines.append(f"- FR-{index:03d}: Support `{row['url']}` ({row['title']}, {row['group']})")
    if not routes:
        lines.append("No page routes were discovered. Confirm the primary user journeys before drafting requirements.")
    if models:
        domain_lines = []
        for entity in sorted(models, key=lambda row: row["name"])[:20]:
            fields = entity.get("fields") or []
            if not fields:
                continue
            required = ", ".join(f"`{field['name']}`" for field in fields[:5])
            domain_lines.append(f"- Observed `{entity['name']}` fields include {required}. Confirm their intended constraints before approval.")
        if domain_lines:
            lines.extend(["", "## Domain constraints", ""])
            lines.extend(domain_lines)
    lines.extend(["", "## Open questions", "", "- Which routes are deprecated vs actively used?", ""])
    return "\n".join(lines)


def build_frac(
    *,
    routes: list[dict[str, str]],
    models: list[dict[str, Any]] | None = None,
    cues: dict[str, dict[str, Any]] | None = None,
) -> str:
    from distr.core.planning.project_scan import _bind_field, _primary_routes, _source_cues, _title
    primary = _primary_routes(routes, limit=14)
    lines = ["# Functional requirements and acceptance criteria", ""]
    guidance = [
        "## Global UX and UI acceptance gate",
        "",
        "Interface source of truth: global `ui-ux-principles` skill > `UX Principles` and `UI Principles`.",
        "Completion source of truth: global `completion-protocol` skill.",
        "",
        "Every user-facing screen must include all applicable Given / When / Then criteria from the canonical FRAC template and pass the global Pre-ship Check. The feature is incomplete until they pass.",
        "Every affected surface must appear in the completion coverage ledger with fresh evidence or an explicitly approved exclusion. Negative-space checks and complete end-to-end journeys are mandatory before a complete verdict.",
        "",
        "- UI-AC-001: Given the feature includes an entity list on desktop, when the list loads, then a table provides search, filters, sorting, pagination, and relevant bulk actions.",
        "- UI-AC-002: Given the feature includes an entity list on mobile, when the mobile breakpoint is reached, then the table becomes cards without losing actions or state.",
        "- UI-AC-003: Given the feature includes create and edit, when either action opens, then both use the same form component with record-specific initial values.",
        "- UI-AC-004: Given a form has five or fewer fields and no nested data, when it opens, then it uses a modal.",
        "- UI-AC-005: Given a form has more than five fields without complex related data, when it opens, then it uses a page or side drawer, and a chosen drawer becomes a full-screen sheet on mobile.",
        "- UI-AC-006: Given a record has tabs, nested items, or related lists, when it opens for editing, then it uses a full page.",
        "- UI-AC-007: Given an entity list is empty, when it loads, then it explains what belongs there and offers the single primary action.",
        "- UI-AC-008: Given a list or record is loading, when data is pending, then skeletons preserve the page layout.",
        "- UI-AC-009: Given a list or record fails to load, when the error appears, then it remains visible with a retry action.",
        "- UI-AC-010: Given filters, sort, page, or the open record changes, when the URL is copied or refreshed, then the same state is restored.",
        "- UI-AC-011: Given a save succeeds, when the form closes, then the user returns to the originating view with the changed record visible and briefly highlighted.",
        "- UI-AC-012: Given a reversible single-record delete succeeds, when feedback appears, then the record is soft deleted and an automatically disappearing Undo toast is available.",
        "- UI-AC-013: Given an irreversible or bulk delete is initiated, when confirmation appears, then it names the consequence and destructive styling is used.",
        "- UI-AC-014: Given a destructive action is at scale, when the typed record name does not match, then execution remains blocked.",
        "- UI-AC-015: Given the feature includes a modal, when it opens, then it was user-triggered for a focused short task rather than information that can live on the page, and no second modal can open from it.",
        "- UI-AC-016: Given the page first loads, when no user action has occurred, then no popup or modal opens.",
        "- UI-AC-017: Given a modal has no unsaved changes, when Escape is pressed or the user clicks outside, then it closes.",
        "- UI-AC-018: Given a modal has unsaved changes, when Escape is pressed or the user clicks outside, then a warning appears and the modal remains open.",
        "- UI-AC-019: Given a modal is open, when the user navigates by keyboard, then focus stays inside it.",
        "- UI-AC-020: Given a modal closes, when focus is restored, then it returns to the triggering element.",
        "- UI-AC-021: Given a modal presents actions, when it renders, then Cancel is on the left, a specific primary verb is on the right, and labels such as OK and Yes are absent.",
        "- UI-AC-022: Given an action succeeds, when feedback appears, then it is an automatically disappearing success toast.",
        "- UI-AC-023: Given an error occurs, when feedback appears, then it remains visible until dismissed or fixed and browser alert and confirm dialogs are absent.",
        "- UI-AC-024: Given a page renders, when its header is visible, then it shows the title and at most one primary action in the top right.",
        "- UI-AC-025: Given a view is styled, when its computed values are inspected, then spacing, color, type, and radius use design tokens.",
        "- UI-AC-026: Given permissions are evaluated, when the view renders, then unauthorized actions are hidden and temporarily unavailable actions are disabled with an explanatory tooltip.",
        "- UI-AC-027: Given a table contains numbers, currency, dates, or times, when cells render, then numbers and currency are right-aligned and dates and times use the application format.",
        "- UI-AC-028: Given a keyboard-only user traverses the view, when controls receive focus, then every labelled control is reachable, focus is visible, and contrast meets WCAG AA.",
        "- UI-AC-029: Given the same action is repeated from the same state, when it completes, then it produces the same result in the same place without surprise navigation or layout shift.",
        "- UI-AC-030: Given a screen is defined, when its purpose is reviewed, then it performs one job and does not merge list, create, edit, and detail views.",
        "- UI-AC-031: Given a CRUD screen is implemented, when its controls are inspected, then forms are not embedded in lists and edit-in-place or expanding-row forms are absent unless explicitly required.",
        "- UI-AC-032: Given a user completes an action, when the result appears, then location, available actions, and outcome feedback are clear.",
        "- UI-AC-033: Given a task can be completed safely in fewer steps, when the flow is reviewed, then unnecessary clicks are removed.",
        "- UI-AC-034: Given a tab, page, or modal title is visible, when its content renders, then the same label is not repeated in headings, breadcrumbs, cards, body copy, or button text.",
        "- UI-AC-035: Given information and actions render in a view, when the screen is inspected, then counts, summaries, subtitles, and primary actions are not duplicated.",
        "- UI-AC-036: Given a screen is complete, when every visual element is reviewed, then generic heroes, gratuitous icons, gradient cards, stock illustrations, emoji, and welcome copy are absent unless explicitly required.",
        "- UI-AC-037: Given content is grouped, when containment is inspected, then it uses one wrapper level unless another is structurally necessary.",
        "- UI-AC-038: Given labels and supporting text render, when copy is reviewed, then it is short and functional without placeholder marketing or repeated helper text.",
        "- UI-AC-039: Given the requirements do not request analytics, when the view renders, then unsolicited dashboards, statistics widgets, and charts are absent.",
        "- UI-AC-040: Given whitespace is visible, when spacing is inspected, then it comes from design tokens rather than accumulated padding.",
        "- UI-AC-041: Given the screen is ready to ship, when the global Pre-ship Check is run, then every yes answer is fixed before completion.",
        "- COMPLETE-AC-001: Given the requested outcome spans multiple surfaces, states, data sources, or journeys, when planning finishes, then every reasonably affected item appears in the scope inventory rather than only the examples named in the request.",
        "- COMPLETE-AC-002: Given implementation is ready for review, when coverage is reconciled, then every inventory item is verified with fresh evidence or explicitly excluded with user approval and a reason.",
        "- COMPLETE-AC-003: Given review begins, when the negative-space audit runs, then it searches for omitted routes, records, states, content sources, integrations, outputs, and legacy behavior relevant to the requested outcome.",
        "- COMPLETE-AC-004: Given the feature crosses a user or system boundary, when end-to-end verification runs, then the complete journey passes across every affected boundary rather than only isolated components.",
        "- COMPLETE-AC-005: Given any inventory item is blocked, unverified, or excluded without approval, when completion is evaluated, then the manifest verdict is incomplete and names the remaining work.",
        "",
    ]
    if not primary:
        lines.extend(["No page routes were discovered. Review the project route inventory or add the requirements from a reviewed plan.", ""])
        return "\n".join([*lines, *guidance])
    models = models or []
    cues = _source_cues(cues)
    numbered = list(enumerate(primary, start=1))
    # Keep the route's requirement ID while bringing sections with control evidence forward.
    numbered.sort(key=lambda pair: not _has_control_evidence(cues.get(pair[1]["url"], {})))
    for index, row in numbered:
        cue = cues.get(row["url"]) or {}
        lines.extend(
            [
                f"## FR-{index:03d} {row['title']}",
                "",
                f"Route `{row['url']}`",
                "",
            ]
        )
        paths = cue.get('paths') or ([cue['path']] if cue.get('path') else [])
        if paths:
            lines.extend(['Observed controls: ' + ', '.join(f'`{path}`' for path in paths), ''])
        if cue.get('evidence_conflicts'):
            lines.extend(['Source observations disagree on ' + ', '.join(cue['evidence_conflicts']) + '. Confirm the intended controls before approval.', ''])
        if not _has_control_evidence(cue):
            lines.extend(["No form fields or actions were observed for this route.", ""])
        field_count, action_count = len(cue.get('fields') or []), len(cue.get('buttons') or [])
        if field_count > 4 or action_count > 2:
            lines.extend([f'This draft shows {min(4, field_count)} of {field_count} recorded fields and {min(2, action_count)} of {action_count} recorded actions. Review the remaining controls in the cited sources.', ''])
        lines.append(f"- AC-{index:03d}.1: Given the intended actor and access rules are confirmed, when `{row['url']}` is opened within those rules, then the {row['title']} experience is available without a server error.")
        ac = 2
        for field in (cue.get("fields") or [])[:4]:
            bind = _bind_field(field, models, route_name=row["name"])
            detail = f" (suggested binding: `{bind}`; confirm before approval)" if bind else ""
            lines.append(
                f"- AC-{index:03d}.{ac}: Given the {row['title']} form, when the user provides a valid `{_title(field)}`{detail}, then the value is accepted by the page."
            )
            ac += 1
        if cue.get("fields"):
            lines.extend(
                [
                    f"- AC-{index:03d}.{ac}: Given the {row['title']} form contains an invalid value, when the field loses focus or the form is submitted, then an inline error appears beside the field and the user's input remains.",
                    f"- AC-{index:03d}.{ac + 1}: Given the {row['title']} form has unsaved changes, when the user closes it or navigates away, then an unsaved-changes warning appears and the form remains open until the user explicitly saves or discards.",
                    f"- AC-{index:03d}.{ac + 2}: Given create and edit are available for {row['title']}, when either action opens, then both use the same form component and the container follows the global `ui-ux-principles` skill's Fixed CRUD flow.",
                    f"- AC-{index:03d}.{ac + 3}: Given the {row['title']} form is presented in a modal, when it opens and closes, then focus is trapped while open and returns to the triggering element on close, with no stacked modal.",
                    f"- AC-{index:03d}.{ac + 4}: Given a {row['title']} save succeeds, when the form closes, then the user returns to the originating view with the changed record visible and briefly highlighted.",
                ]
            )
            ac += 5
        for button in (cue.get("buttons") or [])[:2]:
            lines.append(
                f"- AC-{index:03d}.{ac}: Given the {row['title']} page, when the user activates `{button}`, then the expected navigation or submit action runs."
            )
            ac += 1
        lines.append("")
    lines.extend(["## Discovery scope", "",
                  f"Draft from source discovery. This draft covers {len(primary)} of {len(routes)} routes included in the scan. "
                  "These observations need product review before approval.", ""])
    return "\n".join([*lines, *guidance])


def _has_control_evidence(cue: dict[str, Any]) -> bool:
    return bool(cue.get("fields") or cue.get("buttons"))


def _project_acceptance_criteria(frac: str) -> list[str]:
    return re.findall(r"(?m)^- AC-\d+\.(\d+):", frac)


def build_erd(models: list[dict[str, Any]]) -> str:
    from distr.core.planning.project_scan import _MAX_ERD_CHARS
    if not models:
        return (
            "erDiagram\n"
            "    NO_MODELS_DETECTED {\n"
            "        string note\n"
            "    }\n"
        )
    lines = ["erDiagram\n"]
    remaining = _MAX_ERD_CHARS - len(lines[0]) - 200  # Reserve room for the coverage comment and sidecar envelope.
    names = {row["name"]: re.sub(r"[^A-Za-z0-9_]", "", row["name"]) or "Entity" for row in models}
    included = set()
    table_metadata = {}
    for entity in sorted(models, key=lambda row: (row["app"], row["name"])):
        name = entity["name"]
        fields, field_metadata = [], {}
        for field in entity.get("fields") or []:
            field_name = re.sub(r"[^A-Za-z0-9_]", "", field["name"]) or "field"
            keys = " PK" if field.get("primary_key") is True else " UK" if field.get("unique") is True else ""
            fields.append(f"        {field['mermaid']} {field_name}{keys}\n")
            if type(field.get("nullable")) is bool:
                field_metadata[field_name] = {"nullable": field["nullable"]}
        block = f"    {names[name]} {{\n{''.join(fields)}    }}\n" if fields else f"    {names[name]} {{}}\n"
        metadata = {names[name]: {"fields": field_metadata}} if field_metadata else {}
        size = len(block) + (len(json.dumps(metadata, separators=(",", ":"))) if metadata else 0)
        if size <= remaining:
            lines.append(block)
            remaining -= size
            included.add(name)
            table_metadata.update(metadata)
    edges: dict[str, tuple[str, str]] = {}
    for entity in models:
        owner = entity["name"]
        for rel in entity["relations"]:
            target = rel["target"]
            if target not in names:
                continue
            kind = rel["kind"]
            field = re.sub(r"[^A-Za-z0-9_]", "", rel["field"]) or "rel"
            target_cardinality = "o|" if rel.get("nullable") is True else "||"
            if kind == "ManyToManyField":
                edge = f"    {names[owner]} }}o--o{{ {names[target]} : {field}\n"
            elif kind == "OneToOneField":
                edge = f"    {names[owner]} ||--{target_cardinality} {names[target]} : {field}\n"
            else:
                edge = f"    {names[owner]} }}o--{target_cardinality} {names[target]} : {field}\n"
            edges[edge] = (owner, target)
    displayed_edges = 0
    for edge, (owner, target) in sorted(edges.items()):
        if owner in included and target in included and len(edge) <= remaining:
            lines.append(edge)
            remaining -= len(edge)
            displayed_edges += 1
    if len(included) < len(models) or displayed_edges < len(edges):
        lines.insert(1, f"    %% Diagram size limit: showing {len(included)} of {len(models)} discovered models "
                        f"and {displayed_edges} of {len(edges)} relationships between them.\n")
    if table_metadata:
        sidecar = json.dumps({"v": 1, "tables": table_metadata}, separators=(",", ":"), sort_keys=True)
        lines.append(f"    %% decisions-erd: {sidecar}\n")
    return "".join(lines)


def _emit_links(screen: list[str], links: list[dict[str, str]]) -> None:
    from distr.core.planning.project_scan import _quote, _wire_route
    for link in links[:4]:
        label = _quote(link.get("label") or "")
        route = _wire_route(str(link.get("route") or "")) or ""
        if route.startswith("/") and "*" not in route:
            screen.append(f'    link "{label}" route="{_quote(route)}"')
        elif label:
            screen.append(f'    link "{label}"')


def _screen_lines(
    row: dict[str, str],
    *,
    models: list[dict[str, Any]],
    cues: dict[str, dict[str, Any]],
    fr_id: str | None,
) -> list[str]:
    """One route screen from that route's own template cues.

    Missing cues stay an empty state. Sibling routes are not borrowed, and
    synthetic model fields are not drawn as if they were the page.
    """
    from distr.core.planning.project_scan import _bind_field, _quote, _wire_route
    cue = dict(cues.get(row["url"]) or {})
    if cue.get("synthetic"):
        cue = {}
    title = _quote(row["title"])
    route = _wire_route(row["url"])
    screen = [
        f'screen "{title}" device=desktop' + (f' route="{_quote(route)}"' if route else ""),
        "  stack",
    ]
    regions = cue.get("regions") or {}
    # Every landmark the cue found belongs in the stencil, not just header/hero:
    # a page whose only cue was a <section> or <nav> rendered as an empty box.
    for landmark in ("header", "nav", "hero", "main", "aside", "section"):
        if regions.get(landmark):
            # The wire DSL calls an <aside> a sidebar; "aside" fails the whole flows document.
            component = "sidebar" if landmark == "aside" else landmark
            screen.append(f'    {component} "{_quote(str(regions[landmark])[:48])}"')
    screen.append(f'    heading "{title}"')
    fields = list(cue.get("fields") or [])[:6]
    buttons = list(cue.get("buttons") or [])[:3]
    headings: list[str] = []
    for heading in cue.get("headings") or []:
        if heading.lower() == str(row["title"]).lower():
            continue
        headings.append(heading)
        if len(headings) >= 6:
            break
    types = cue.get("types") or {}
    links = list(cue.get("links") or [])
    button_routes = cue.get("button_routes") or {}
    def emit_button(button: str, index: int, indent: str) -> None:
        req = f" requirement={fr_id}" if fr_id and index == 0 else ""
        variant = " variant=primary" if index == 0 else ""
        target = _wire_route(button_routes.get(button, ""))
        destination = f' route="{_quote(target)}"' if target else ""
        screen.append(f'{indent}button "{_quote(button)}"{variant}{req}{destination}')

    if fields:
        screen.append(f'    form "{title}"')
        for field in fields:
            bind = _bind_field(field, models, route_name=row["name"])
            kind = types.get(field) or ""
            extra = f" type={kind}" if kind else ""
            bind_attr = f" bind={bind}" if bind else ""
            screen.append(f'      input "{_quote(field)}"{extra}{bind_attr}')
        for index, button in enumerate(buttons):
            emit_button(button, index, "      ")
        _emit_links(screen, links)
    else:
        for heading in headings:
            screen.append(f'    section "{_quote(heading)}"')
        # A table is a component: its column headers are the cue. Without this a
        # data page had a cue and still rendered as an empty box.
        columns = [str(c) for c in (cue.get("columns") or [])][:6]
        if columns:
            screen.append("    table")
            for column in columns:
                screen.append(f'      column "{_quote(column)}"')
        for index, button in enumerate(buttons):
            emit_button(button, index, "    ")
        _emit_links(screen, links)
        if not headings and not buttons and not links and not columns and not regions:
            screen.append('    text "No fields or sections were found in this route\'s own template."')
    if regions.get("footer"):
        screen.append(f'    footer "{_quote(str(regions["footer"])[:48])}"')
    return screen


def build_flows(
    routes: list[dict[str, str]],
    *,
    project_name: str,
    models: list[dict[str, Any]] | None = None,
    cues: dict[str, dict[str, Any]] | None = None,
    layouts: dict[str, dict[str, list[str]]] | None = None,
    extra_screens: list[list[str]] | None = None,
) -> str:
    """Wire DSL: overview map plus one screen per route.

    A route with a captured layout is drawn from it (layout v2: the real page's regions,
    columns, gaps and widths); any other route is drawn from its cues.
    """
    from distr.core.planning.project_scan import _MAX_WIRE_CHARS, _layout_screen_lines, _primary_routes, _quote, _wire_route, captured_for
    models = models or []
    cues = cues or {}
    layouts = layouts or {}
    if not routes:
        return (
            'screen "No routes found" device=desktop layer=guidance\n'
            "  stack\n"
            '    heading "No route table detected"\n'
            '    text "No supported first-party page routes were discovered. Dynamic registration may need explicit planning."\n'
        )
    groups: dict[str, list[dict[str, str]]] = {}
    for row in routes:
        groups.setdefault(row["group"], []).append(row)

    chunks: list[str] = []
    overview = [
        f'screen "Overview · {_quote(project_name)}" device=desktop layer=guidance',
        "  stack",
        f'    heading "{_quote(project_name)} journey map"',
        f'    text "{len(routes)} routes observed from the project route table."',
    ]
    for group, items in groups.items():
        overview.append(f'    heading "{_quote(group)}"')
        for row in items[:12]:
            route = _wire_route(row["url"])
            overview.append(f'    link "{_quote(row["title"])}"' + (f' route="{_quote(route)}"' if route else ""))
    chunks.append("\n".join(overview))
    # The flow map and the base template stencil sit right after the overview.
    for extra in extra_screens or []:
        if extra:
            chunks.append("\n".join(extra))

    fr_by_url = {}
    primary = _primary_routes(routes, limit=14)
    for index, row in enumerate(primary, start=1):
        fr_by_url[row["url"]] = f"FR-{index:03d}"

    head_chunks = list(chunks)
    route_urls = [row["url"] for row in routes]

    def _chunks_for(tier: str | None, limit_layouts: int) -> list[str]:
        out = list(head_chunks)
        used = 0
        for row in routes[:55]:
            captured = (captured_for(layouts, row["url"], route_urls) or {}) if tier is not None and used < limit_layouts else {}
            lines = None
            if captured:
                choices = [t for t in sorted(captured, key=int, reverse=True) if int(t) <= int(tier)]
                lines = captured[choices[0]] if choices else None
            if lines:
                used += 1
                screen = _layout_screen_lines(row, lines, models=models, fr_id=fr_by_url.get(row["url"]))
            else:
                screen = _screen_lines(row, models=models, cues=cues, fr_id=fr_by_url.get(row["url"]))
            out.append("\n".join(screen))
        return out

    # The wire is one document with a size limit: use the richest layout tier that fits.
    chunks = _chunks_for(None, 0)
    if layouts:
        for tier, limit in (("300", 999), ("150", 999), ("80", 999), ("40", 999), ("20", 999), ("20", 40), ("20", 20), ("20", 10), ("20", 0)):
            candidate = _chunks_for(tier, limit)
            chunks = candidate
            if len("\n\n".join(candidate) + "\n") <= _MAX_WIRE_CHARS:
                break
    text_out = "\n\n".join(chunks) + "\n"
    if len(text_out) > _MAX_WIRE_CHARS:
        # ponytail: drop trailing screens first if wire DSL nears validator limit
        while len(chunks) > 8 and len("\n\n".join(chunks) + "\n") > _MAX_WIRE_CHARS:
            chunks.pop()
        text_out = "\n\n".join(chunks) + "\n"
    return text_out
