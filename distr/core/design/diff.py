"""Token-level DESIGN.md diff with regression flag."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

from .lint import lint_text
from .tokens import SECTION_ORDER, TOKEN_GROUPS, split_frontmatter


def _diff_group(before: Any, after: Any) -> dict[str, list[str]]:
    b = before if isinstance(before, dict) else {}
    a = after if isinstance(after, dict) else {}
    added = sorted(k for k in a if k not in b)
    removed = sorted(k for k in b if k not in a)
    modified = sorted(k for k in a if k in b and a[k] != b[k])
    return {"added": added, "removed": removed, "modified": modified}


def diff_design_md(before_text: str, after_text: str) -> dict[str, Any]:
    """Compare two DESIGN.md documents: token diff + lint findings delta + regression flag."""
    b_front, _b_body, _e1 = split_frontmatter(before_text)
    a_front, _a_body, _e2 = split_frontmatter(after_text)
    b_front = b_front or {}
    a_front = a_front or {}
    tokens: dict[str, dict[str, list[str]]] = {}
    for group in TOKEN_GROUPS:
        tokens[group] = _diff_group(b_front.get(group), a_front.get(group))
    changes: list[dict[str, Any]] = []
    for group in TOKEN_GROUPS:
        b_group = b_front.get(group) if isinstance(b_front.get(group), dict) else {}
        a_group = a_front.get(group) if isinstance(a_front.get(group), dict) else {}
        for name in tokens[group]["modified"]:
            changes.append({"group": group, "token": name, "before": copy.deepcopy(b_group.get(name)),
                            "after": copy.deepcopy(a_group.get(name))})
    before_lint = lint_text(before_text)
    after_lint = lint_text(after_text)
    delta = {
        "errors": after_lint["summary"]["errors"] - before_lint["summary"]["errors"],
        "warnings": after_lint["summary"]["warnings"] - before_lint["summary"]["warnings"],
        "infos": after_lint["summary"]["infos"] - before_lint["summary"]["infos"],
    }
    # regression = more lint errors than before, OR a token was removed/modified while still referenced
    regression = delta["errors"] > 0
    removed_or_modified = set()
    for group in TOKEN_GROUPS:
        removed_or_modified.update(f"{group}.{n}" for n in tokens[group]["removed"])
        removed_or_modified.update(f"{group}.{n}" for n in tokens[group]["modified"])
    if removed_or_modified:
        # a removed/modified token that leaves the after document with a broken reference is regression
        if any(f.get("code") == "broken_token_reference" for f in after_lint["findings"]):
            regression = True
        if tokens.get("colors", {}).get("removed") and any(
            f.get("message", "").startswith("textColor") or "backgroundColor" in f.get("path", "")
            for f in after_lint["findings"]
        ):
            regression = True
    return {
        "schema": 1,
        "tokens": tokens,
        "changes": changes,
        "findings": {
            "before": before_lint["summary"],
            "after": after_lint["summary"],
            "delta": delta,
            "after_findings": after_lint["findings"],
        },
        "regression": bool(regression),
    }


def diff_files(before_path: str | Path, after_path: str | Path) -> dict[str, Any]:
    return diff_design_md(Path(before_path).read_text(encoding="utf-8"),
                          Path(after_path).read_text(encoding="utf-8"))
