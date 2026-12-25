"""PF-5.3 tiered codemod/refactor bot plans and safe Tier-1 applier."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .quality import apply_unused_import_fixes, unused_imports

TIER_1 = 1
TIER_2 = 2
TIER_3 = 3

_TIER_3_PATH_TOKENS = (
    "migrations/",
    "schema",
    "contract",
    "capabilities",
    "routes/",
    "api",
    "trust/gate",
    "trust/contract",
)
_TIER_2_HINTS = (
    "extract service",
    "split module",
    "batch loader",
    "replace polling",
    "tolist",
    "refactor",
)


def classify_change(paths: list[str], patch_text: str = "", metrics: dict[str, Any] | None = None) -> int:
    """Classify a change: Tier 1 safe auto, Tier 2 review, Tier 3 human boundary/API/schema."""
    joined = " ".join(str(path).replace("\\", "/").lower() for path in paths)
    if any(token in joined for token in _TIER_3_PATH_TOKENS):
        return TIER_3
    lower_patch = str(patch_text or "").lower()
    if any(hint in lower_patch for hint in _TIER_2_HINTS):
        return TIER_2
    metrics = metrics or {}
    if int(metrics.get("lines") or 0) > 1200 or int(metrics.get("branches") or 0) > 250:
        return TIER_2
    if len(paths) > 8:
        return TIER_2
    return TIER_1


def plan_tier1(root: Path | str, paths: list[str] | None = None) -> dict[str, Any]:
    """Build a deterministic Tier-1 cleanup plan (currently unused imports/constants cleanup)."""
    base = Path(root).resolve()
    candidates: list[dict[str, Any]] = []
    selected = list(paths or [])
    if not selected:
        for path in sorted((base / "distr").rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            selected.append(str(path.relative_to(base)))
    for relative in selected:
        target = base / relative
        if not target.is_file() or target.suffix != ".py" or target.name == "__init__.py":
            continue
        source = target.read_text(encoding="utf-8", errors="replace")
        unused = unused_imports(source)
        if not unused:
            continue
        preview = apply_unused_import_fixes(source, only_simple=True)
        candidates.append({
            "path": str(relative).replace("\\", "/"),
            "kind": "unused_imports",
            "unused": unused,
            "removable": preview.get("removed") or [],
            "skipped": preview.get("skipped") or [],
            "safe": True,
        })
    return {"tier": TIER_1, "requires_review": False, "candidates": candidates}


def apply_tier1_plan(plan: dict[str, Any], root: Path | str) -> dict[str, Any]:
    if int(plan.get("tier") or 0) != TIER_1:
        return {"applied": [], "changed_files": [], "removed": [], "refused": "tier_not_safe"}
    base = Path(root).resolve()
    applied: list[dict[str, Any]] = []
    changed_files: list[str] = []
    removed_all: list[str] = []
    for candidate in plan.get("candidates") or []:
        relative = str(candidate.get("path") or "")
        target = base / relative
        if not target.is_file():
            continue
        source = target.read_text(encoding="utf-8", errors="replace")
        result = apply_unused_import_fixes(source, only_simple=True)
        if not result.get("changed"):
            continue
        target.write_text(result["source"], encoding="utf-8")
        removed = sorted(set(result.get("removed") or []))
        applied.append({"path": relative, "removed": removed, "skipped": result.get("skipped") or []})
        changed_files.append(relative)
        removed_all.extend(removed)
    return {
        "applied": applied,
        "changed_files": sorted(set(changed_files)),
        "removed": sorted(set(removed_all)),
    }


def review_checklist(tier: int) -> list[str]:
    if tier >= TIER_3:
        return [
            "Human owner approval required for API/schema/boundary change.",
            "Migration/rollback plan and compatibility check required.",
            "Independent verification plus Trust Receipt before merge.",
        ]
    if tier == TIER_2:
        return [
            "Run impacted tests and performance benchmark.",
            "Independent reviewer approves extraction/simplification.",
            "Trust Receipt attached with before/after evidence.",
        ]
    return [
        "Automated Tier-1 cleanup: removed unused imports only.",
        "Impacted tests and performance gate passed.",
        "Trust Receipt attached before merge.",
    ]
