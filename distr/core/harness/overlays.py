"""Harness-specific component overlays: map the harness tree onto each harness's surfaces.

Only product-owned files are written (never vendor config files beyond the additive MCP config
that the substrate installer owns). Paths derive from root/home so tests and evidence are hermetic.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .tree import DEFAULT_TREE, Tree

MARKER = "<!-- decisions-harness:managed -->"
BEGIN = "<!-- BEGIN decisions-harness -->"
END = "<!-- END decisions-harness -->"

OVERLAY_SURFACES: dict[str, dict[str, Any]] = {
    "cursor": {"scope": "project", "rel": ".cursor/rules/decisions-harness.mdc",
               "label": "Cursor rule"},
    "claude-code": {"scope": "project", "rel": ".claude/decisions-harness.md",
                    "label": "Claude Code memory fragment"},
    "codex": {"scope": "home", "rel": ".codex/decisions-harness.md",
              "label": "Codex memory fragment"},
    "gemini": {"scope": "project", "rel": ".gemini/decisions-harness.md",
               "label": "Gemini context file"},
}


def overlay_path(harness: str, root: str | Path, home: str | Path | None = None) -> Path:
    spec = OVERLAY_SURFACES[harness]
    base = Path(home).expanduser().resolve() if spec["scope"] == "home" and home else Path(root).expanduser().resolve()
    if spec["scope"] == "home" and not home:
        base = Path.home()
    return base / spec["rel"]


def render_overlay(harness: str, tree: Tree | None = None) -> str:
    t = tree or DEFAULT_TREE
    guidance = t.get("tool_guidance") or {}
    skills = t.get("skills") or {}
    memory = t.get("memory") or {}
    guard = t.get("guardrails") or {}
    spec = OVERLAY_SURFACES.get(harness, {"label": harness})
    lines = [
        MARKER,
        f"# DecisionsAI Harness Overlay — {spec.get('label', harness)}",
        "",
        "This file is managed by `decisions substrate install`; edits are refreshed on reinstall.",
        "",
        "## Recursion capability",
        "- Run `decisions harness run --task-id <id> --mode parallel|sequential --k N --json`",
        "  or call the MCP tool `decisions_harness_improve` to improve the harness for a task.",
        "- Adopted lessons are stored in `.decisions/harness/library/<domain>/` (shared across harnesses).",
        "- Before risky actions call `decisions_policy_check`; route tasks with `decisions_route_skills`;",
        "  answer codebase questions with `decisions_explore` before grep.",
        "",
        "## Active harness components",
        f"- router_engine: {guidance.get('router_engine', 'hybrid')}",
        f"- normalize_queries: {bool(guidance.get('normalize_queries', False))}",
        f"- context_index: {bool(memory.get('context_index', True))}",
        f"- negative_triggers: {bool(skills.get('negative_triggers', True))}",
        f"- guardrails: policy={guard.get('policy', 'propose_confirm')}, "
        f"deny_destructive={bool(guard.get('deny_destructive', True))}",
        "",
        END,
    ]
    return "\n".join(lines) + "\n"


def apply_overlay(harness: str, tree: Tree | None, root: str | Path,
                  home: str | Path | None = None) -> dict[str, Any]:
    path = overlay_path(harness, root, home)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = render_overlay(harness, tree)
    existing = path.read_text(encoding="utf-8") if path.is_file() else ""
    if BEGIN in existing and END in existing:
        pre = existing.split(BEGIN, 1)[0]
        post = existing.split(END, 1)[1]
        body = text.replace(MARKER, BEGIN, 1)
        new_text = pre + body.rstrip("\n") + "\n" + post.lstrip("\n")
        # keep marker line for simple verification
        new_text = new_text.replace(BEGIN, BEGIN + "\n" + MARKER, 1)
    else:
        new_text = text
    path.write_text(new_text, encoding="utf-8")
    return {"harness": harness, "path": str(path), "written": True,
            "label": OVERLAY_SURFACES.get(harness, {}).get("label", harness)}


def verify_overlay(harness: str, root: str | Path, home: str | Path | None = None) -> dict[str, Any]:
    path = overlay_path(harness, root, home)
    ok = path.is_file()
    detail = ""
    if ok:
        text = path.read_text(encoding="utf-8")
        ok = MARKER in text and "decisions_harness_improve" in text and "decisions_harness" in text
        if not ok:
            detail = "overlay missing managed marker or recursion capability section"
    else:
        detail = "overlay missing"
    return {"ok": ok, "path": str(path), "detail": detail}


def overlay_summary(tree: Tree | None = None) -> dict[str, Any]:
    return {"harnesses": sorted(OVERLAY_SURFACES), "components": sorted((tree or DEFAULT_TREE))}
