"""Design conformance rules and deterministic outline linter for Planning AI.

Enforces project tokens, ui-ux-system density/taste rules, Chrome modern-web-guidance
semantic/accessibility standards, and sitemap change_state tracking (new / updating).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any


_SLOP_PATTERNS = (
    (re.compile(r"\blorem ipsum\b", re.I), "Placeholder 'lorem ipsum' copy found; use real domain copy."),
    (re.compile(r"\bmanage your \w+ with ease\b", re.I), "Generic AI brochure copy found; use literal operational copy."),
    (re.compile(r"\bwelcome back\b", re.I), "Avoid decorative 'Welcome back' banners in operational UI."),
    (re.compile(r"\b(tbd|todo|placeholder text)\b", re.I), "Unfinished placeholder text found in outline."),
)

_SCREEN_RE = re.compile(r"^\s*screen\b(.*)$", re.I)
_INTERACTIVE_RE = re.compile(r"^\s*(button|input|select|textarea)\b(.*)$", re.I)


def discover_project_token_hints(project_root: str | None) -> list[str]:
    """Return a short list of existing token/theme files found in the project."""
    if not project_root:
        return []
    root = Path(project_root)
    if not root.exists() or not root.is_dir():
        return []
    candidates = [
        "DESIGN.md",
        "tailwind.config.js",
        "tailwind.config.ts",
        "tailwind.config.cjs",
        "src/app/globals.css",
        "app/globals.css",
        "static/css/tokens.css",
    ]
    found = []
    for rel in candidates:
        if (root / rel).is_file():
            found.append(rel)
    return found[:6]


def design_conformance_prompt_block(project_root: str | None = None) -> str:
    """Prompt contract injected into Planning AI for page outlines and wireframes."""
    token_files = discover_project_token_hints(project_root)
    token_note = (
        f"Adopt existing project tokens from: {', '.join(token_files)}. "
        if token_files
        else "Adopt the project's existing CSS variables, brand font, and color tokens before inventing new ones. "
    )
    return (
        "\n\nDesign & Conformance Gate (mandatory for every page outline / wireframe):\n"
        f"- Tokens & Templates: {token_note}Reuse existing base templates and shared shells.\n"
        "- Grid & Density (ui-ux-system): Use 8/12/16px rhythm, compact operational density, "
        "no dead vertical space, one primary action top-right, and aligned Desktop + Phone layouts.\n"
        "- Real Content (no AI slop): Never use lorem ipsum, brochure copy, duplicate page+card titles, "
        "or decorative welcome banners/stat cards that restate a table.\n"
        "- Strict CRUD Page Separation: Every CRUD resource must have its own dedicated List/Read table page, "
        "dedicated Add page, and dedicated Edit page (never mashed together into one screen or hidden in ad-hoc modals). "
        "Deletes always use a confirmation pop-up dialog naming the record.\n"
        "- Enhanced UI Polish (standard): Include inline button spinners on save, clean loading/empty/error states, "
        "top-center snackbars on add/edit/delete, and subtle purposeful transitions/row highlights.\n"
        "- Chrome Modern Web Guidance: Prefer native semantic HTML (<main>, <nav>, <button>, <dialog>, <details>, <label>), "
        "explicit accessible labels on every control, keyboard operability, and WCAG contrast.\n"
        "- Sitemap Change State: Mark newly proposed pages with change_state=\"new\" (green border) and "
        "existing pages being modified with change_state=\"updating\" (yellow border). Leave unchanged pages untouched.\n"
    )


def audit_outline_conformance(content: str) -> dict[str, Any]:
    """Run deterministic conformance checks on a .wire page outline."""
    text = str(content or "")
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    if not text.strip():
        errors.append({"rule": "empty_outline", "line": 1, "message": "Page outline is empty."})
        return {"passed": False, "errors": errors, "warnings": warnings}

    lines = text.splitlines()
    screen_count = 0
    for idx, line in enumerate(lines, start=1):
        for pattern, message in _SLOP_PATTERNS:
            if pattern.search(line):
                warnings.append({"rule": "no_ai_slop", "line": idx, "message": message})

        screen_match = _SCREEN_RE.match(line)
        if screen_match:
            screen_count += 1
            rest = screen_match.group(1) or ""
            if "route=" not in rest:
                warnings.append({
                    "rule": "screen_route_required",
                    "line": idx,
                    "message": "Screen is missing a route=\"/...\" attribute for sitemap diffing.",
                })

        ctrl_match = _INTERACTIVE_RE.match(line)
        if ctrl_match:
            rest = (ctrl_match.group(2) or "").strip()
            if '"' not in rest and "'" not in rest and "label=" not in rest:
                warnings.append({
                    "rule": "accessible_label",
                    "line": idx,
                    "message": f"{ctrl_match.group(1)} control should have an explicit visible or accessible label.",
                })

    if screen_count == 0:
        warnings.append({
            "rule": "missing_screen",
            "line": 1,
            "message": "Outline has no top-level screen definition.",
        })

    return {
        "passed": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "screen_count": screen_count,
    }
